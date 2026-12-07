# Tray LLM Summary Action Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use the specified execution mode skill (from brainstorming). Steps use checkbox (`- [ ]`) syntax for tracking.

**Execution Mode:** subagent-driven

**Goal:** Add a tray menu action «Скопировать пересказ (LLM)» that summarizes the whole phrase buffer with the LLM and delivers the result to the system clipboard and the app buffer.

**Architecture:** Dedicated summary path separate from the faithful-paraphrase machinery: `LLMClient.summarize` (shared `_chat` transport, no `looks_faithful` validation), `TrayController` gate/status state mirroring the `format_now` dispatch contract, GTK-thread clipboard via `GLib.idle_add`, asyncio marshal through `loop_holder` (mirror of `request_format`).

**Tech Stack:** Python 3.12 stdlib unittest (run via `python3 -m pytest`), aiohttp TestServer harness (already in `tests/test_llm_formatter.py`), GTK3/AyatanaAppIndicator3 (faked in tests).

**Spec:** `docs/superpowers/specs/2026-12-07-llm-summary-copy-design.md`

**Baseline:** branch `feature/tray-buffer` (stacked PR), suite 219 passed + 16 subtests, ruff clean except documented pre-existing findings (wyoming-hid.py F401 `json`/E402/F811 `pyaudio`, overlay.py E402).

## Repo Conventions (binding)

- TDD: watch each new test fail first, then implement.
- No code comments anywhere. Nothing beyond the spec. Frequent small commits.
- NEVER read or print `config.yaml` (only `config.yaml.example`).
- Tests are hermetic: no real GTK/pactl/xdotool/network (aiohttp TestServer is the exception and already used).
- House test style: fakes inject state, thread events over sleeps, `load_entry_module()` for wyoming-hid.py.
- Commits: imperative mood, lowercase type prefix (`feat:`, `fix:`, `docs:`).

---

### Task 1: LLM summary backend (`llm_formatter.py`)

**Files:**
- Modify: `llm_formatter.py`
- Test: `tests/test_llm_formatter.py`

- [ ] **Step 1: Write failing tests**

In `tests/test_llm_formatter.py` extend the existing import block (it already imports `LLMClient`, `LLMError`, `OrderedFormatter`, `SYSTEM_PROMPT`, `build_messages`, ...) with `SUMMARY_SYSTEM_PROMPT` and `build_summary_messages`. Add:

```python
class TestBuildSummaryMessages(unittest.TestCase):
    def test_summary_messages_shape(self):
        messages = build_summary_messages("  раз\nдва  ")
        self.assertEqual(
            messages,
            [
                {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
                {"role": "user", "content": "раз\nдва"},
            ],
        )
```

Inside the existing `TestLLMClient` class (it has `self.state`, `self.server`, `self.client`, `self.calls`, `ok_body` helpers) add:

```python
    async def test_summarize_success(self):
        self.assertEqual(await self.client.summarize("раз\nдва"), "Привет.")
        body, _ = self.calls[0]
        self.assertEqual(body["max_tokens"], 1024)
        self.assertEqual(body["temperature"], 0.2)
        self.assertEqual(body["stream"], False)
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(
            body["messages"][0], {"role": "system", "content": SUMMARY_SYSTEM_PROMPT}
        )
        self.assertEqual(body["messages"][1], {"role": "user", "content": "раз\nдва"})

    async def test_summarize_http_error(self):
        self.state.update(status=500, body="boom")
        with self.assertRaises(LLMError) as ctx:
            await self.client.summarize("раз")
        self.assertIn("HTTP 500", str(ctx.exception))

    async def test_summarize_empty_content(self):
        self.state["body"] = ok_body("   ")
        with self.assertRaises(LLMError) as ctx:
            await self.client.summarize("раз")
        self.assertEqual(str(ctx.exception), "empty content")

    async def test_summarize_not_started(self):
        client = LLMClient(str(self.server.make_url("")), "secret", "m")
        with self.assertRaises(LLMError) as ctx:
            await client.summarize("раз")
        self.assertEqual(str(ctx.exception), "client is not started")
```

Add a formatter-level test near the existing `OrderedFormatter` tests:

```python
class RecordingSummaryClient:
    def __init__(self):
        self.started = False
        self.calls = []

    def start(self):
        self.started = True

    async def summarize(self, text):
        self.calls.append(text)
        return "Пересказ"

    async def close(self):
        pass


class TestFormatterSummarize(unittest.IsolatedAsyncioTestCase):
    async def test_summarize_starts_client_and_returns_text(self):
        client = RecordingSummaryClient()
        formatter = OrderedFormatter(client, lambda text: None)
        self.assertEqual(await formatter.summarize("раз\nдва"), "Пересказ")
        self.assertTrue(client.started)
        self.assertEqual(client.calls, ["раз\nдва"])
```

- [ ] **Step 2: Run tests, verify all 6 fail**

Run: `python3 -m pytest tests/test_llm_formatter.py -q`
Expected: FAIL — `ImportError: cannot import name 'SUMMARY_SYSTEM_PROMPT'`; after fixing the import locally during RED (not allowed — skip straight to implementation), the failures are `AttributeError`/`TypeError` for `summarize`.

- [ ] **Step 3: Implement**

In `llm_formatter.py`:

After `build_messages` add:

```python
SUMMARY_SYSTEM_PROMPT = (
    "Ты — редактор голосовых заметок. На входе — последовательность фраз, распознанных из речи, "
    "по одной в строке. Составь краткий связный пересказ: сохрани все факты, имена, числа и порядок "
    "событий, убери слова-паразиты, повторы и оговорки. Не придумывай ничего нового. Отвечай "
    "по-русски. Выведи только текст пересказа, без вступлений, кавычек и разметки."
)


def build_summary_messages(text: str) -> list[dict]:
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": text.strip()},
    ]
```

Refactor `LLMClient.format` into a shared transport and add `summarize` (replace the current `format` body):

```python
    async def _chat(self, messages: list[dict], max_tokens: int) -> str:
        if self._session is None:
            raise LLMError("client is not started")
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "stream": False,
            "thinking": {"type": "disabled"},
        }
        try:
            async with self._session.post(self.base_url + "/chat/completions", json=body) as resp:
                if resp.status != 200:
                    raise LLMError(
                        f"HTTP {resp.status}: {(await resp.text(errors='replace'))[:200]}"
                    )
                payload = await resp.read()
        except asyncio.TimeoutError as e:
            raise LLMError(f"timeout after {self.timeout:.1f}s") from e
        except LLMError:
            raise
        except Exception as e:
            raise LLMError(str(e)) from e
        try:
            data = json.loads(payload)
        except ValueError as e:
            raise LLMError(f"malformed JSON in response: {e}") from e
        return _extract_content(data)

    async def format(self, raw: str, context: Sequence[str]) -> str:
        return await self._chat(build_messages(raw, context), 512)

    async def summarize(self, text: str) -> str:
        return await self._chat(build_summary_messages(text), 1024)
```

In `OrderedFormatter` add (near `submit`):

```python
    async def summarize(self, text: str) -> str:
        self.client.start()
        return await asyncio.wait_for(self.client.summarize(text), self.timeout)
```

- [ ] **Step 4: Verify**

Run: `python3 -m pytest tests/test_llm_formatter.py tests/test_entry.py tests/test_streaming.py -q`
Expected: 225 passed + 16 subtests (219 + 6 new), zero regressions (the `_chat` refactor keeps every existing client test green).

Run: `ruff check llm_formatter.py`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add llm_formatter.py tests/test_llm_formatter.py
git commit -m "feat: llm summary backend"
```

---

### Task 2: TrayController summary state (`tray.py`)

**Files:**
- Modify: `tray.py`
- Test: `tests/test_entry.py` (class `TestTrayController`)

- [ ] **Step 1: Write failing tests**

In `tests/test_entry.py`, class `TestTrayController`, add:

```python
    def test_summary_request_gates_and_dispatches(self):
        dispatched = []

        def dispatch(text):
            dispatched.append(text)
            return True

        controller = tray.TrayController(has_formatter=True, on_summary_request=dispatch)
        self.assertFalse(controller.menu_state()["can_copy_summary"])
        self.assertIsNone(controller.request_summary())
        controller.append("раз")
        controller.append("два", formatted=True)
        self.assertTrue(controller.menu_state()["can_copy_summary"])
        self.assertEqual(controller.request_summary(), "раз\nдва")
        self.assertEqual(dispatched, ["раз\nдва"])
        state = controller.menu_state()
        self.assertFalse(state["can_copy_summary"])
        self.assertEqual(state["status"], "Пересказываю…")
        self.assertIsNone(controller.request_summary())
        self.assertEqual(dispatched, ["раз\nдва"])

    def test_summary_result_appends_formatted_entry(self):
        done = []
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.on_summary_done = done.append
        controller.request_summary()
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.buffer.all_text(), "раз\nИтог.")
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
        self.assertFalse(controller.summary_in_progress)
        self.assertFalse(controller.menu_state()["has_unformatted"])
        self.assertEqual(done, ["Итог."])

    def test_summary_failure_sets_failed_status(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.request_summary()
        controller.summary_failed()
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.buffer.size(), 1)

    def test_summary_dispatch_rejection_rolls_back(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: False
        )
        controller.append("раз")
        self.assertIsNone(controller.request_summary())
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertEqual(controller.buffer.all_text(), "раз")

    def test_summary_dispatch_exception_rolls_back(self):
        def boom(text):
            raise RuntimeError("loop closed")

        controller = tray.TrayController(has_formatter=True, on_summary_request=boom)
        controller.append("раз")
        self.assertIsNone(controller.request_summary())
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")

    def test_buffer_change_clears_the_status(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.request_summary()
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
        controller.append("два")
        self.assertIsNone(controller.menu_state()["status"])

    def test_summary_without_formatter_is_disabled(self):
        controller = tray.TrayController()
        controller.append("раз")
        self.assertFalse(controller.menu_state()["can_copy_summary"])
        self.assertIsNone(controller.request_summary())
```

- [ ] **Step 2: Run, verify 7 fail**

Run: `python3 -m pytest tests/test_entry.py::TestTrayController -q`
Expected: FAIL — `TypeError: TrayController() got an unexpected keyword argument 'on_summary_request'`.

- [ ] **Step 3: Implement**

`TrayController.__init__`: add parameter `on_summary_request=None` (after `on_format_request`), store `self._on_summary_request = on_summary_request`, and add attributes:

```python
        self.on_summary_done = None
        self.summary_in_progress = False
        self.status = None
```

Clear the status on buffer changes/toggles — in `append`, `clear`, `replace_oldest_pending`, `set_output_type`, `set_llm_immediate` add `self.status = None` as the first statement. (`set_summary_result` below calls `buffer.append` directly, so it does not clear its own status.)

Add methods (after `format_now` / `can_format_now`):

```python
    def request_summary(self):
        if not self.can_copy_summary():
            self._changed()
            return None
        text = self.buffer.all_text()
        self.summary_in_progress = True
        self.status = "Пересказываю…"
        accepted = True
        if self._on_summary_request:
            try:
                accepted = bool(self._on_summary_request(text))
            except Exception:
                log.exception("Summary dispatch failed")
                accepted = False
        if not accepted:
            self.summary_in_progress = False
            self.status = "Пересказ не удался"
        self._changed()
        return text if accepted else None

    def set_summary_result(self, text: str) -> None:
        text = text.strip()
        self.summary_in_progress = False
        self.status = "Пересказ скопирован"
        self.buffer.append(text, formatted=True)
        self._changed()
        callback = self.on_summary_done
        if callback:
            try:
                callback(text)
            except Exception:
                log.exception("Summary done callback failed")

    def summary_failed(self) -> None:
        self.summary_in_progress = False
        self.status = "Пересказ не удался"
        self._changed()

    def can_copy_summary(self) -> bool:
        return (
            self.has_formatter
            and self.buffer.size() > 0
            and not self.summary_in_progress
        )
```

`menu_state()` gains two keys:

```python
            "can_copy_summary": self.can_copy_summary(),
            "status": self.status,
```

- [ ] **Step 4: Verify**

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: 226 passed + 16 subtests (219 + 7), zero regressions.

Run: `ruff check tray.py tests/test_entry.py`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add tray.py tests/test_entry.py
git commit -m "feat: tray summary request state"
```

---

### Task 3: TrayIndicator menu item, header status, clipboard (`tray.py`)

**Files:**
- Modify: `tray.py`
- Test: `tests/test_entry.py` (class `TestTrayIndicator`)

- [ ] **Step 1: Write failing tests**

In `tests/test_entry.py`, class `TestTrayIndicator`, add:

```python
    def test_summary_done_puts_text_into_clipboard(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {})
        copied = []
        with patch.object(indicator, "_set_clipboard", side_effect=copied.append):
            controller.set_summary_result("Итог.")
        self.assertEqual(copied, ["Итог."])

    def test_summary_click_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: dispatched.append(text) or True,
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {"copy_summary": FakeItem()})
        indicator._on_copy_summary(None)
        self.assertEqual(dispatched, ["раз"])

    def test_refresh_updates_summary_sensitivity_and_header_status(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        items = {
            name: FakeItem()
            for name in ("header", "copy_all", "copy_last", "clear", "copy_summary")
        }
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["copy_summary"].calls[-1], ("sensitive", True))
        controller.request_summary()
        indicator._refresh()
        self.assertEqual(items["copy_summary"].calls[-1], ("sensitive", False))
        self.assertEqual(
            items["header"].calls[-1], ("label", "🎤 Буфер: 1 фраз — Пересказываю…")
        )
        controller.set_summary_result("Итог.")
        indicator._refresh()
        self.assertEqual(
            items["header"].calls[-1], ("label", "🎤 Буфер: 2 фраз — Пересказ скопирован")
        )
```

- [ ] **Step 2: Run, verify 3 fail**

Run: `python3 -m pytest tests/test_entry.py::TestTrayIndicator -q`
Expected: FAIL — `AttributeError: 'TrayIndicator' object has no attribute '_on_copy_summary'` (and header-label assertions fail first).

- [ ] **Step 3: Implement**

`TrayIndicator.__init__`, after `controller._on_change = self.request_refresh`, add:

```python
        controller.on_summary_done = self._on_summary_done
```

`_build_menu`, inside the `if self._controller.has_formatter:` block, after the `format_now` item:

```python
            copy_summary = Gtk.MenuItem(label="Скопировать пересказ (LLM)")
            copy_summary.connect("activate", self._on_copy_summary)
            llm_items.append(copy_summary)
            self._items["copy_summary"] = copy_summary
```

`_refresh`: replace the header update and add the summary sensitivity line (keep the existing copy/format lines):

```python
        if "header" in self._items:
            label = f"🎤 Буфер: {state['count']} фраз"
            if state["status"]:
                label += f" — {state['status']}"
            self._items["header"].set_label(label)
```

```python
        if "copy_summary" in self._items:
            self._items["copy_summary"].set_sensitive(state["can_copy_summary"])
```

Add handlers (near `_on_format_now`):

```python
    def _on_copy_summary(self, item):
        self._controller.request_summary()

    def _on_summary_done(self, text):
        if self._glib is None:
            self._set_clipboard(text)
            return
        self._glib.idle_add(self._set_clipboard, text)
```

- [ ] **Step 4: Verify**

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: 229 passed + 16 subtests (226 + 3), zero regressions.

Run: `ruff check tray.py`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add tray.py tests/test_entry.py
git commit -m "feat: tray summary menu action"
```

---

### Task 4: `request_summary` and main wiring (`wyoming-hid.py`)

**Files:**
- Modify: `wyoming-hid.py`
- Test: `tests/test_entry.py` (`TestRequestSummary`, `TestMain`)

- [ ] **Step 1: Write failing tests**

In `tests/test_entry.py`, near `FakeFormatter` (line ~51), add a fake:

```python
class FakeSummaryFormatter:
    def __init__(self, result="Итог.", error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def summarize(self, text):
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.result
```

Import `LLMError` from `llm_formatter` alongside the existing imports of the test module. Add a new test class after `TestRequestFormat`:

```python
class TestRequestSummary(unittest.IsolatedAsyncioTestCase):
    async def test_request_summary_stores_result_in_tray_and_callback(self):
        module = load_entry_module()
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        typing.formatter = FakeSummaryFormatter(result="Итог.")
        done = []
        controller.on_summary_done = done.append
        holder = {"loop": asyncio.get_running_loop()}
        self.assertTrue(module.request_summary("раз", typing, holder))
        await asyncio.sleep(0.05)
        self.assertEqual(typing.formatter.calls, ["раз"])
        self.assertEqual(controller.buffer.all_text(), "раз\nИтог.")
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
        self.assertEqual(done, ["Итог."])

    async def test_request_summary_failure_marks_the_tray(self):
        module = load_entry_module()
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        typing.formatter = FakeSummaryFormatter(error=LLMError("boom"))
        holder = {"loop": asyncio.get_running_loop()}
        self.assertTrue(module.request_summary("раз", typing, holder))
        await asyncio.sleep(0.05)
        self.assertEqual(controller.buffer.size(), 1)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertFalse(controller.summary_in_progress)

    def test_request_summary_without_loop_is_rejected(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeSummaryFormatter()
        self.assertFalse(module.request_summary("раз", typing, {}))
```

In `TestMain` (it has the `run_main`, `FakeGTKOverlay`, `SimpleNamespace`, `contextlib` patterns used by `test_tray_wiring_restores_buffer_mode`), add:

```python
    def test_tray_wiring_passes_summary_request(self):
        module = load_entry_module()
        import tray as tray_module
        import overlay as overlay_module
        FakeGTKOverlay.started = {}
        fake_indicator = SimpleNamespace(request_refresh=lambda: None, build=lambda: None)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(overlay_module, "GTKOverlay", FakeGTKOverlay))
            stack.enter_context(
                patch.object(tray_module, "tray_available", lambda: True)
            )
            stack.enter_context(
                patch.object(
                    tray_module, "TrayIndicator", lambda controller: fake_indicator
                )
            )
            module, seen, logs = self.run_main("url: ws://x/stt\n")
        controller = seen["args"][2].tray
        self.assertIsNotNone(controller)
        controller.append("раз")
        self.assertIsNone(controller.request_summary())
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
```

(The discriminator: `run_main` mocks `run_streaming`, so `loop_holder` stays empty — the wired `on_summary_request` must return False and roll back. Without the wiring, `request_summary` would return the snapshot and the status would stay «Пересказываю…».)

- [ ] **Step 2: Run, verify 4 fail**

Run: `python3 -m pytest tests/test_entry.py::TestRequestSummary tests/test_entry.py::TestMain::test_tray_wiring_passes_summary_request -q`
Expected: FAIL — `AttributeError: module ... has no attribute 'request_summary'`.

- [ ] **Step 3: Implement**

In `wyoming-hid.py`, after `request_format` add:

```python
def request_summary(text, typing, loop_holder) -> bool:
    loop = loop_holder.get("loop")
    if loop is None or not text.strip():
        if text.strip():
            log.warning("Summary request dropped: the loop is not running")
        return False

    def summarize():
        formatter = typing.formatter
        tray = typing.tray
        if formatter is None or tray is None:
            return
        task = loop.create_task(formatter.summarize(text))

        def done(task):
            try:
                summary = task.result()
            except Exception:
                log.exception("llm: summary failed")
                tray.summary_failed()
                return
            tray.set_summary_result(summary)

        task.add_done_callback(done)

    loop.call_soon_threadsafe(summarize)
    return True
```

In `main()`, extend the `TrayController(...)` construction with:

```python
                    on_summary_request=lambda text: request_summary(text, typing, loop_holder),
```

- [ ] **Step 4: Verify**

Run: `python3 -m pytest tests/ -q`
Expected: 233 passed + 16 subtests (229 + 4), zero regressions.

Run: `ruff check wyoming-hid.py tests/test_entry.py`
Expected: only the documented pre-existing findings (wyoming-hid.py F401/E402/F811).

- [ ] **Step 5: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: wire the tray summary request to the llm"
```

---

### Task 5: Docs

**Files:**
- Modify: `README.md`, `TODO.md`, `AGENTS.md`

- [ ] **Step 1: README.md**

In the «Tray buffer» section, add the item to the menu enumeration (keep the existing wording style) and one behavior line:

```markdown
- «Скопировать пересказ (LLM)» — LLM summarises the whole buffer and the result
  goes to the system clipboard and into the buffer as a new (already formatted)
  entry; the header shows «Пересказываю…» / «Пересказ скопирован» / «Пересказ не
  удался» until the next buffer change. The item is hidden when LLM formatting
  is off.
```

- [ ] **Step 2: TODO.md**

Add to the Done list:

```markdown
- Tray menu action «Скопировать пересказ (LLM)»: whole-buffer LLM summary to
  clipboard + buffer entry, with running/done/failed header status.
```

- [ ] **Step 3: AGENTS.md**

Update the `tray.py` bullet to mention the summary state (`request_summary`,
`set_summary_result`, `summary_failed`, `on_summary_done` clipboard marshal)
and the `llm_formatter.py` bullet to mention `SUMMARY_SYSTEM_PROMPT` /
`LLMClient.summarize` (no faithfulness validation on summaries).

- [ ] **Step 4: Verify + commit**

Run: `python3 -m pytest tests/ -q && ruff check wyoming-hid.py tray.py streaming.py overlay.py tests/`
Expected: 233 passed + 16 subtests; ruff = documented pre-existing only.

```bash
git add README.md TODO.md AGENTS.md
git commit -m "docs: tray llm summary action"
```

---

## Self-Review Notes

- Spec coverage: summary prompt/backend → Task 1; controller gate/status/rollback → Task 2; menu item, header suffix, GTK clipboard marshal → Task 3; loop marshal + main wiring + failure path → Task 4; docs → Task 5. Hidden-without-LLM follows from the existing `llm_items` conditional (item built inside it).
- Type consistency: `request_summary(text, typing, loop_holder) -> bool`; `TrayController.on_summary_request` ctor param vs `on_summary_done` attribute installed by `TrayIndicator` — matches the spec's distinction (dispatch wired by main, done-callback installed by the indicator).
- Test-count ledger: Task 1 +6 → 225+16; Task 2 +7 → 232+16; Task 3 +3 → 235+16; Task 4 +4 → 239+16; Task 5 +0 → 239+16.

## Actual Counts (post-implementation sync)

Review fixes and plan-drift corrections shifted the ledger from the original
estimate: Task 1 +8 (227+16), Task 2 +10 (237+16), Task 3 +4 (241+16), Task 4
+5 (246+16). Final: 246 passed + 16 subtests. Notable plan corrections: the
Task 2 has_unformatted assertion was reversed (summaries must not change
format-now availability); stale/empty summary results are dropped; Task 4's
async tests go through the real production path because the generation guard
drops direct calls; the wiring test needed a hermetic llm config to make
has_formatter real.
