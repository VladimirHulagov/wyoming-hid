# Tray Buffer Output Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use the specified execution mode skill (from brainstorming). Steps use checkbox (`- [ ]`) syntax for tracking.

**Execution Mode:** subagent-driven

**Goal:** Recognized text goes into an in-app phrase buffer reachable from an Ayatana tray icon (copy all/last, clear, output-mode toggle) with a second toggle for LLM timing (immediate vs format-the-buffer-on-request).

**Architecture:** Pure `PhraseBuffer` + `TrayController` (state, thread-safe by lock, no GTK) in a new `tray.py`; thin GTK shell `TrayIndicator` built inside the overlay's existing GTK thread via a new `overlay.start(on_ready=...)` hook — one GTK main loop, no cross-thread GTK. `Typist` routes finals/`__call__` by `output_mode`/`llm_timing`; «Форматировать сейчас» marshals from the GTK thread to the asyncio loop (`loop.call_soon_threadsafe`) and submits pending raw entries to the existing `OrderedFormatter`; `on_text` results replace pending entries by index.

**Tech Stack:** Python 3.12, Gtk 3 + AyatanaAppIndicator3 (typelib present), stdlib unittest via pytest.

**Spec:** `docs/superpowers/specs/2026-12-03-tray-buffer-output-design.md`

## Repo conventions (AGENTS.md — read it first)

- TDD: failing test first, watch it fail, minimal code, watch it pass.
- No code comments anywhere.
- `python3 -m pytest tests/ -q` from the repo root; keep the suite hermetic (no real GTK tray, no real pactl/xdotool, no network).
- NEVER read/print/commit `config.yaml`; only `config.yaml.example`.
- Pre-existing noise, do not fix: audioop DeprecationWarning, ruff F401 (`json`)/E402/F811 in `wyoming-hid.py`.
- One commit per task, exact messages given.
- Branch `feature/tray-buffer` off `main` (create before Task 1).

## Key facts about existing code

- `OrderedFormatter.submit(raw)` (llm_formatter.py:306) **requires a running asyncio loop** (`asyncio.get_running_loop()` / `create_task`) and invokes `on_text` (which is `Typist.__call__`) via `asyncio.to_thread` — so `Typist.__call__` for formatter results runs in a **worker thread**; anything it touches must be thread-safe.
- Current `Typist.on_final` (wyoming-hid.py):

```python
    def on_final(self, text: str):
        self.live_partial = False
        self.listening = False
        if self.formatter:
            self.formatter.submit(text)
        elif not self._gate.is_set():
            self._deferred.append(text)
        else:
            self(text)
```

- Current `Typist.__call__` (wyoming-hid.py):

```python
    def __call__(self, text: str):
        if not self._gate.is_set():
            log.debug("Typing waits for the session to end: %r", text)
        self._gate.wait()
        type_text(text, self.method)
        self.hide_if_idle()
```

- Current `Typist.__init__` signature: `(self, method, overlay, gate_while_listening=False, mute_audio=True)`.
- `main()` reads config near `mute_audio = bool(cfg.get("mute_audio", True))` and builds `typing = Typist(typing_method, overlay, gate_while_listening=ptt, mute_audio=mute_audio)`, then `formatter = build_formatter(cfg.get("llm"), typing)` and `typing.formatter = formatter`.
- `run_streaming(...)` sets `loop = asyncio.get_running_loop()` and `key_dispatcher.loop = loop` near the top; its `finally` clears `key_dispatcher.loop = None`.
- `overlay.py`: `start()` spawns a daemon thread running `_run_gtk()` ending in `Gtk.main()`.
- `tests/test_entry.py` has `FakeFormatter` (submit/reset/close/pending_count recording into an events list), `FakeOverlay`, `fake_entry_io(module)`, `restored_signals()`, `TestMain.run_main(text, extra_patches=(), expect_exit=False)` returning `(module, seen, logs)` where `seen["args"][2]` is the Typist.
- Current test totals: 178 passed + 16 subtests.

---

### Task 1: PhraseBuffer and TrayController (pure logic)

**Files:**
- Create: `tray.py`
- Test: `tests/test_entry.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`, add `import tray` next to `import hotkey` at the top, and two test classes after `TestDictationMute`:

```python
class TestPhraseBuffer(unittest.TestCase):
    def test_append_all_last_clear(self):
        buf = tray.PhraseBuffer()
        self.assertIsNone(buf.last_text())
        self.assertEqual(buf.all_text(), "")
        buf.append("первая")
        buf.append("вторая")
        self.assertEqual(buf.size(), 2)
        self.assertEqual(buf.all_text(), "первая\nвторая")
        self.assertEqual(buf.last_text(), "вторая")
        buf.clear()
        self.assertEqual(buf.size(), 0)
        self.assertIsNone(buf.last_text())

    def test_blank_append_is_ignored(self):
        buf = tray.PhraseBuffer()
        buf.append("   ")
        self.assertEqual(buf.size(), 0)

    def test_format_replaces_only_pending_in_order(self):
        buf = tray.PhraseBuffer()
        buf.append("раз")
        buf.append("два")
        self.assertEqual(buf.begin_format(), ["раз", "два"])
        buf.append("три")
        buf.replace_oldest_pending("раз!")
        buf.replace_oldest_pending("два!")
        buf.replace_oldest_pending("лишнее")
        self.assertEqual(buf.all_text(), "раз!\nдва!\nтри")
        self.assertTrue(buf.has_unformatted())
        self.assertEqual(buf.begin_format(), ["три"])

    def test_replacement_marks_formatted_and_extra_is_ignored(self):
        buf = tray.PhraseBuffer()
        buf.append("раз")
        buf.begin_format()
        buf.replace_oldest_pending("раз!")
        buf.replace_oldest_pending("ничего")
        self.assertEqual(buf.all_text(), "раз!")
        self.assertFalse(buf.has_unformatted())


class TestTrayController(unittest.TestCase):
    def test_toggles_call_back_and_are_reflected(self):
        seen = []
        controller = tray.TrayController(on_output_mode=lambda t: seen.append(("out", t)))
        controller.set_output_type(True)
        controller.set_llm_immediate(False)
        self.assertEqual(seen, [("out", True)])
        self.assertTrue(controller.menu_state()["type_mode"])
        self.assertFalse(controller.menu_state()["llm_immediate"])

    def test_format_now_gates_and_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True, on_format_request=dispatched.append
        )
        self.assertIsNone(controller.format_now())
        controller.set_llm_immediate(False)
        self.assertIsNone(controller.format_now())
        controller.append("раз")
        self.assertEqual(controller.format_now(), ["раз"])
        self.assertEqual(dispatched, [["раз"]])
        self.assertFalse(controller.menu_state()["can_format_now"])
        controller.replace_oldest_pending("раз!")
        self.assertFalse(controller.menu_state()["can_format_now"])

    def test_format_now_without_formatter_is_disabled(self):
        controller = tray.TrayController()
        controller.set_llm_immediate(False)
        controller.append("раз")
        self.assertIsNone(controller.format_now())

    def test_copy_returns_text(self):
        controller = tray.TrayController()
        self.assertIsNone(controller.copy_last_text())
        controller.append("раз")
        controller.append("два")
        self.assertEqual(controller.copy_all_text(), "раз\nдва")
        self.assertEqual(controller.copy_last_text(), "два")
        controller.clear()
        self.assertIsNone(controller.copy_last_text())
        self.assertEqual(controller.copy_all_text(), "")

    def test_changes_notify_on_change(self):
        ticks = []
        controller = tray.TrayController(on_change=lambda: ticks.append(1))
        controller.append("раз")
        controller.clear()
        controller.set_output_type(False)
        self.assertEqual(len(ticks), 3)
```

- [ ] **Step 2: Run the tests, verify they fail**

Run: `python3 -m pytest tests/test_entry.py -k "PhraseBuffer or TrayController" -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'tray'`.

- [ ] **Step 3: Implement tray.py**

Create `tray.py`:

```python
#!/usr/bin/env python3
"""Tray icon state: phrase buffer, copy actions and mode toggles."""

import threading


class PhraseBuffer:
    def __init__(self):
        self._lock = threading.Lock()
        self._entries = []
        self._pending = []

    def append(self, text, formatted=False):
        if not text.strip():
            return
        with self._lock:
            self._entries.append({"text": text, "formatted": formatted})

    def begin_format(self):
        with self._lock:
            self._pending = [
                index for index, entry in enumerate(self._entries)
                if not entry["formatted"]
            ]
            return [self._entries[index]["text"] for index in self._pending]

    def replace_oldest_pending(self, text):
        with self._lock:
            if self._pending:
                index = self._pending.pop(0)
                self._entries[index] = {"text": text, "formatted": True}

    def all_text(self):
        with self._lock:
            return "\n".join(entry["text"] for entry in self._entries)

    def last_text(self):
        with self._lock:
            if not self._entries:
                return None
            return self._entries[-1]["text"]

    def clear(self):
        with self._lock:
            self._entries = []
            self._pending = []

    def size(self):
        with self._lock:
            return len(self._entries)

    def has_unformatted(self):
        with self._lock:
            return any(not entry["formatted"] for entry in self._entries)


class TrayController:
    def __init__(
        self,
        has_formatter=False,
        on_output_mode=None,
        on_format_request=None,
        on_change=None,
    ):
        self.buffer = PhraseBuffer()
        self.output_type_mode = False
        self.llm_immediate = True
        self.has_formatter = has_formatter
        self._on_output_mode = on_output_mode
        self._on_format_request = on_format_request
        self._on_change = on_change

    def append(self, text):
        self.buffer.append(text)
        self._changed()

    def replace_oldest_pending(self, text):
        self.buffer.replace_oldest_pending(text)
        self._changed()

    def copy_all_text(self):
        text = self.buffer.all_text()
        self._changed()
        return text

    def copy_last_text(self):
        text = self.buffer.last_text()
        self._changed()
        return text

    def clear(self):
        self.buffer.clear()
        self._changed()

    def set_output_type(self, type_mode):
        self.output_type_mode = bool(type_mode)
        if self._on_output_mode:
            self._on_output_mode(self.output_type_mode)
        self._changed()

    def set_llm_immediate(self, immediate):
        self.llm_immediate = bool(immediate)
        self._changed()

    def format_now(self):
        raws = None
        if self.can_format_now():
            raws = self.buffer.begin_format()
            if self._on_format_request:
                self._on_format_request(raws)
        self._changed()
        return raws

    def can_format_now(self):
        return (
            self.has_formatter
            and not self.llm_immediate
            and self.buffer.has_unformatted()
        )

    def menu_state(self):
        return {
            "count": self.buffer.size(),
            "has_entries": self.buffer.size() > 0,
            "has_unformatted": self.buffer.has_unformatted(),
            "can_format_now": self.can_format_now(),
            "type_mode": self.output_type_mode,
            "llm_immediate": self.llm_immediate,
        }

    def _changed(self):
        if self._on_change:
            self._on_change()
```

- [ ] **Step 4: Run the tests, verify everything passes**

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: all pass (178 + 9 new = 187).

- [ ] **Step 5: Commit**

```bash
git add tray.py tests/test_entry.py
git commit -m "feat: phrase buffer and tray controller"
```

---

### Task 2: Typist output modes

**Files:**
- Modify: `wyoming-hid.py` (`Typist.__init__`, `Typist.on_final`, `Typist.__call__`)
- Modify: `wyoming-hid.py` (module imports: `from tray import TrayController` is NOT needed in wyoming-hid — the Typist takes the controller object; no import changes)
- Test: `tests/test_entry.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`, add after `TestTrayController`:

```python
class TestTypistBuffer(unittest.IsolatedAsyncioTestCase):
    def test_buffer_immediate_formats_into_tray(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True)
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        typing.formatter = FakeFormatter(events)
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            events.clear()
            typing.on_final("привет")
            self.assertEqual(events, [("submit", "привет")])
            typing.formatter.pending.clear()
            typing("Привет.")
            self.assertEqual(controller.buffer.all_text(), "Привет.")
        run.assert_not_called()

    def test_buffer_manual_appends_raw_and_formats_on_request(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True, llm_immediate=False)
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="buffer", llm_timing="manual"
        )
        typing.formatter = FakeFormatter(events)
        with patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            events.clear()
            typing.on_final("привет")
            self.assertEqual(controller.buffer.all_text(), "привет")
            self.assertEqual(events, [])
            raws = controller.format_now()
            self.assertEqual(raws, ["привет"])
            typing("Привет.")
            self.assertEqual(controller.buffer.all_text(), "Привет.")
            self.assertFalse(controller.buffer.has_unformatted())
        run.assert_not_called()

    def test_type_mode_keeps_llm_immediate(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True)
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="type", llm_timing="manual"
        )
        typing.formatter = FakeFormatter(events)
        with patch.object(module.subprocess, "run") as run:
            typing.on_final("привет")
            self.assertEqual(events, [("submit", "привет")])
            self.assertEqual(controller.buffer.size(), 0)
            typing.formatter.pending.clear()
            typing("Привет.")
        run.assert_called_once()

    def test_buffer_without_formatter_appends_raw(self):
        module = load_entry_module()
        controller = tray.TrayController()
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        with patch.object(module.subprocess, "run") as run:
            typing.on_final("привет")
            self.assertEqual(controller.buffer.all_text(), "привет")
        run.assert_not_called()
```

- [ ] **Step 2: Run the tests, verify they fail**

Run: `python3 -m pytest tests/test_entry.py::TestTypistBuffer -q`
Expected: FAIL — `TypeError: Typist.__init__() got an unexpected keyword argument 'tray'`.

- [ ] **Step 3: Implement the Typist changes**

In `wyoming-hid.py`, change `Typist.__init__` to:

```python
    def __init__(
        self, method: str, overlay, gate_while_listening: bool = False,
        mute_audio: bool = True, tray=None, output_mode: str = "buffer",
        llm_timing: str = "immediate",
    ):
        self.method = method
        self.overlay = overlay
        self.gate_while_listening = gate_while_listening
        self.mute_audio = mute_audio
        self.tray = tray
        self.output_mode = output_mode
        self.llm_timing = llm_timing
        self._muted_by_dictation = False
        self.formatter = None
        self.live_partial = False
        self.listening = False
        self._gate = threading.Event()
        self._gate.set()
        self._deferred: list[str] = []
```

Change `Typist.on_final` to:

```python
    def on_final(self, text: str):
        self.live_partial = False
        self.listening = False
        if self.formatter and (self.output_mode == "type" or self.llm_timing == "immediate"):
            self.formatter.submit(text)
        elif self.output_mode == "buffer" and self.tray:
            self.tray.append(text)
        elif not self._gate.is_set():
            self._deferred.append(text)
        else:
            self(text)
```

Change `Typist.__call__` to:

```python
    def __call__(self, text: str):
        if self.output_mode == "buffer" and self.tray:
            if self.llm_timing == "manual":
                self.tray.replace_oldest_pending(text)
            else:
                self.tray.append(text, formatted=True)
            self.hide_if_idle()
            return
        if not self._gate.is_set():
            log.debug("Typing waits for the session to end: %r", text)
        self._gate.wait()
        type_text(text, self.method)
        self.hide_if_idle()
```

- [ ] **Step 4: Run the tests, verify everything passes**

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: all pass (187 + 4 = 191).

- [ ] **Step 5: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: buffer output mode and llm timing in Typist"
```

---

### Task 3: main() wiring, config options, fallback

**Files:**
- Modify: `wyoming-hid.py` (imports, `request_format`, `main()`, `run_streaming` signature)
- Test: `tests/test_entry.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`, inside `class TestMain` (after `test_mute_audio_comes_from_config`), add:

```python
    def test_output_and_llm_timing_comes_from_config(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\noutput: type\nllm_timing: manual\n"
        )
        self.assertEqual(seen["args"][2].output_mode, "type")
        self.assertEqual(seen["args"][2].llm_timing, "manual")
        self.assertIsInstance(seen["loop_holder"], dict)
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertEqual(seen["args"][2].output_mode, "buffer")
        self.assertEqual(seen["args"][2].llm_timing, "immediate")

    def test_invalid_output_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\noutput: speech\n", expect_exit=True
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertIn("Invalid output", logs.output[0])

    def test_invalid_llm_timing_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\nllm_timing: sometime\n", expect_exit=True
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertIn("Invalid llm_timing", logs.output[0])

    def test_tray_fallback_types_at_cursor(self):
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertEqual(seen["args"][2].output_mode, "type")
        self.assertTrue(any("Tray is unavailable" in line for line in logs.output))
```

- [ ] **Step 2: Run the tests, verify they fail**

Run: `python3 -m pytest tests/test_entry.py::TestMain -q`
Expected: FAIL — `KeyError: 'output'` / missing `Invalid output` log / missing `Tray is unavailable` log. Failures must come from missing wiring, not typos.

- [ ] **Step 3: Implement the wiring**

In `wyoming-hid.py`:

3a. Extend the import of streaming's neighbors at the top (after `from overlay import GTKOverlay`):

```python
from overlay import GTKOverlay
from streaming import State, StreamingSTT, log_task_exception
from tray import TrayController, TrayIndicator, tray_available
from llm_formatter import build_formatter
```

3b. Add a module-level helper after `type_text` (next to the pactl helpers). The contract: `on_format_request` must return an accepted bool — `False` makes the controller roll back pending:

```python
def request_format(raws, typing, loop_holder) -> bool:
    loop = loop_holder.get("loop")
    if loop is None or not raws:
        if raws:
            log.warning("Format request dropped: the loop is not running")
        return False

    def submit_all():
        formatter = typing.formatter
        if formatter is None:
            return
        for raw in raws:
            formatter.submit(raw)

    loop.call_soon_threadsafe(submit_all)
    return True
```

3c. In `run_streaming`, add a `loop_holder=None` parameter (after `ping_interval: float = PING_INTERVAL_S,`), set it where the loop is created, and clear it in the outer `finally`:

```python
    key_monitor=None,
    key_dispatcher=None,
    ping_interval: float = PING_INTERVAL_S,
    loop_holder=None,
):
```

```python
    loop = asyncio.get_running_loop()
    if key_dispatcher is not None:
        key_dispatcher.loop = loop
    if loop_holder is not None:
        loop_holder["loop"] = loop
```

and in the outer `finally` (before `if typing.formatter:`):

```python
    finally:
        if key_dispatcher is not None:
            key_dispatcher.loop = None
        if loop_holder is not None:
            loop_holder["loop"] = None
        if typing.formatter:
```

3d-bis. `TrayController` needs the symmetric timing callback so the tray toggle reaches `Typist.llm_timing` (review-mandated). In `tray.py`, add `on_llm_timing=None` to `TrayController.__init__` (store as `self._on_llm_timing`) and call it inside `set_llm_immediate` right after `self.llm_immediate = bool(immediate)`:

```python
    def set_llm_immediate(self, immediate):
        self.llm_immediate = bool(immediate)
        if self._on_llm_timing:
            self._on_llm_timing(self.llm_immediate)
        self._changed()
```

Test addition to `TestTrayController`:

```python
    def test_llm_timing_toggle_calls_back(self):
        seen = []
        controller = tray.TrayController(on_llm_timing=lambda i: seen.append(("llm", i)))
        controller.set_llm_immediate(False)
        self.assertEqual(seen, [("llm", False)])
```

3d. In `main()`, after the `activation` validation block add:

```python
    output_mode = str(cfg.get("output", "buffer")).lower()
    if output_mode not in ("buffer", "type"):
        log.error("Invalid output %r: expected 'buffer' or 'type'", cfg.get("output"))
        sys.exit(1)
    llm_timing = str(cfg.get("llm_timing", "immediate")).lower()
    if llm_timing not in ("immediate", "manual"):
        log.error(
            "Invalid llm_timing %r: expected 'immediate' or 'manual'",
            cfg.get("llm_timing"),
        )
        sys.exit(1)
    loop_holder = {}
```

Change the Typist construction to:

```python
    typing = Typist(
        typing_method, overlay, gate_while_listening=ptt,
        mute_audio=mute_audio, output_mode=output_mode, llm_timing=llm_timing,
    )
```

After `typing.formatter = formatter` **and after the `log.info("URL: ...")` startup line** (the fallback warning must not precede the startup log line — existing tests assert `logs.output[0]`), add:

```python
    tray = None
    if overlay is not None and tray_available():
        controller = TrayController(
            has_formatter=formatter is not None,
            output_type_mode=(output_mode == "type"),
            llm_immediate=(llm_timing == "immediate"),
            on_output_mode=lambda type_mode: setattr(
                typing, "output_mode", "type" if type_mode else "buffer"
            ),
            on_llm_timing=lambda immediate: setattr(
                typing, "llm_timing", "immediate" if immediate else "manual"
            ),
            on_format_request=lambda raws: request_format(raws, typing, loop_holder),
        )
        indicator = TrayIndicator(controller)
        controller._on_change = indicator.request_refresh
        overlay.start(on_ready=indicator.build)
        tray = controller
    if tray is None and typing.output_mode == "buffer":
        log.warning("Tray is unavailable: typing at the cursor")
        typing.output_mode = "type"
```

Extend the `asyncio.run(run_streaming(...))` call with `loop_holder=loop_holder,`.

- [ ] **Step 4: Run the tests, verify everything passes**

Run: `python3 -m pytest tests/ -q`
Expected: all pass (191 + 4 = 195).

- [ ] **Step 5: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: tray wiring, output and llm_timing config options"
```

---

### Task 4: TrayIndicator GTK shell and overlay on_ready hook

**Files:**
- Create: additions to `tray.py` (`TrayIndicator`, `tray_available`)
- Modify: `overlay.py` (`start`/`_run_gtk` gain `on_ready`)
- Test: `tests/test_entry.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`, add a `FakeItem` helper before the tray test classes and the test class after `TestTrayController`:

```python
class FakeItem:
    def __init__(self, active=False):
        self.calls = []
        self._active = active

    def set_label(self, value):
        self.calls.append(("label", value))

    def set_sensitive(self, value):
        self.calls.append(("sensitive", value))

    def set_active(self, value):
        self.calls.append(("active", value))
        self._active = value

    def get_active(self):
        return self._active


class TestTrayIndicator(unittest.TestCase):
    def make_indicator(self, controller, items):
        indicator = tray.TrayIndicator(controller)
        indicator._items = items
        return indicator

    def test_refresh_updates_labels_and_sensitivity(self):
        controller = tray.TrayController(has_formatter=True)
        controller.append("раз")
        items = {
            name: FakeItem()
            for name in (
                "header", "copy_all", "copy_last", "clear",
                "format_now", "llm_immediate", "type_mode",
            )
        }
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["header"].calls[0], ("label", "🎤 Буфер: 1 фраз"))
        for name in ("copy_all", "copy_last", "clear"):
            self.assertEqual(items[name].calls[-1], ("sensitive", True))
        self.assertEqual(items["format_now"].calls[-1], ("sensitive", False))
        controller.set_llm_immediate(False)
        indicator._refresh()
        self.assertEqual(items["format_now"].calls[-1], ("sensitive", True))
        self.assertEqual(items["llm_immediate"].calls[-1], ("active", False))

    def test_refresh_skips_missing_llm_items_without_formatter(self):
        controller = tray.TrayController(has_formatter=False)
        items = {"header": FakeItem(), "copy_all": FakeItem()}
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["header"].calls[0], ("label", "🎤 Буфер: 0 фраз"))
        self.assertEqual(items["copy_all"].calls[-1], ("sensitive", False))

    def test_copy_handlers_put_text_into_clipboard(self):
        controller = tray.TrayController()
        controller.append("раз")
        controller.append("два")
        indicator = self.make_indicator(
            controller, {"copy_all": FakeItem(), "copy_last": FakeItem()}
        )
        copied = []
        with patch.object(indicator, "_set_clipboard", side_effect=copied.append):
            indicator._on_copy_all(None)
            indicator._on_copy_last(None)
            controller.clear()
            indicator._on_copy_last(None)
        self.assertEqual(copied, ["раз\nдва", "два"])

    def test_toggles_forward_widget_state(self):
        modes = []
        controller = tray.TrayController(on_output_mode=lambda t: modes.append(t))
        indicator = self.make_indicator(controller, {})
        widget = FakeItem(active=True)
        indicator._on_output_toggled(widget)
        self.assertEqual(modes, [True])
        self.assertTrue(controller.menu_state()["type_mode"])

    def test_format_now_dispatches_via_callback(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_format_request=lambda raws: dispatched.append(raws) or True,
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {"format_now": FakeItem()})
        indicator._on_format_now(None)
        self.assertEqual(dispatched, [["раз"]])
```

- [ ] **Step 2: Run the tests, verify they fail**

Run: `python3 -m pytest tests/test_entry.py::TestTrayIndicator -q`
Expected: FAIL — `AttributeError: module 'tray' has no attribute 'TrayIndicator'`.

- [ ] **Step 3: Implement TrayIndicator, tray_available and the overlay hook**

Append to `tray.py`:

```python
def tray_available() -> bool:
    try:
        import gi

        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as _indicator

        return _indicator is not None
    except (ImportError, ValueError):
        return False


class TrayIndicator:
    def __init__(self, controller):
        self._controller = controller
        self._glib = None
        self._gtk = None
        self._gdk = None
        self._indicator = None
        self._items = {}
        controller._on_change = self.request_refresh

    def build(self):
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3, Gdk, GLib, Gtk

        self._glib = GLib
        self._gtk = Gtk
        self._gdk = Gdk
        self._indicator = AyatanaAppIndicator3.Indicator.new(
            "wyoming-hid",
            "audio-input-microphone",
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self._indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self._indicator.set_menu(self._build_menu(Gtk))
        self._refresh()

    def _build_menu(self, Gtk):
        menu = Gtk.Menu()
        header = Gtk.MenuItem(label="🎤 Буфер: 0 фраз")
        header.set_sensitive(False)
        menu.append(header)
        self._items["header"] = header
        menu.append(Gtk.SeparatorMenuItem())
        for name, label, handler in (
            ("copy_all", "Копировать всё", self._on_copy_all),
            ("copy_last", "Копировать последнюю", self._on_copy_last),
        ):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", handler)
            menu.append(item)
            self._items[name] = item
        menu.append(Gtk.SeparatorMenuItem())
        if self._controller.has_formatter:
            immediate = Gtk.CheckMenuItem(label="Форматировать LLM сразу")
            immediate.set_active(self._controller.llm_immediate)
            immediate.connect("toggled", self._on_llm_toggled)
            menu.append(immediate)
            self._items["llm_immediate"] = immediate
            format_now = Gtk.MenuItem(label="Форматировать сейчас (LLM)")
            format_now.connect("activate", self._on_format_now)
            menu.append(format_now)
            self._items["format_now"] = format_now
        menu.append(Gtk.SeparatorMenuItem())
        type_mode = Gtk.CheckMenuItem(label="Печатать под курсором")
        type_mode.set_active(self._controller.output_type_mode)
        type_mode.connect("toggled", self._on_output_toggled)
        menu.append(type_mode)
        self._items["type_mode"] = type_mode
        menu.append(Gtk.SeparatorMenuItem())
        clear = Gtk.MenuItem(label="Очистить буфер")
        clear.connect("activate", self._on_clear)
        menu.append(clear)
        self._items["clear"] = clear
        menu.show_all()
        return menu

    def request_refresh(self):
        if self._glib is None:
            self._refresh()
        else:
            self._glib.idle_add(self._refresh)

    def _refresh(self):
        state = self._controller.menu_state()
        if "header" in self._items:
            self._items["header"].set_label(f"🎤 Буфер: {state['count']} фраз")
        for name in ("copy_all", "copy_last", "clear"):
            if name in self._items:
                self._items[name].set_sensitive(state["has_entries"])
        if "format_now" in self._items:
            self._items["format_now"].set_sensitive(state["can_format_now"])
        self._sync_check("llm_immediate", state["llm_immediate"])
        self._sync_check("type_mode", state["type_mode"])
        return False

    def _sync_check(self, name, active):
        if name not in self._items:
            return
        item = self._items[name]
        if item.get_active() != active:
            item.set_active(active)

    def _on_copy_all(self, item):
        text = self._controller.copy_all_text()
        if text:
            self._set_clipboard(text)

    def _on_copy_last(self, item):
        text = self._controller.copy_last_text()
        if text:
            self._set_clipboard(text)

    def _set_clipboard(self, text):
        clipboard = self._gtk.Clipboard.get(self._gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        clipboard.store()

    def _on_format_now(self, item):
        self._controller.format_now()

    def _on_clear(self, item):
        self._controller.clear()

    def _on_llm_toggled(self, item):
        self._controller.set_llm_immediate(item.get_active())

    def _on_output_toggled(self, item):
        self._controller.set_output_type(item.get_active())
```

In `overlay.py`, change `start` and `_run_gtk`:

```python
    def start(self, on_ready=None):
        self._thread = threading.Thread(target=self._run_gtk, args=(on_ready,), daemon=True)
        self._thread.start()

    def _run_gtk(self, on_ready=None):
```

and right before `Gtk.main()` at the end of `_run_gtk` insert:

```python
        if on_ready:
            try:
                on_ready()
            except Exception:
                log.exception("Tray indicator failed to build")
```

- [ ] **Step 4: Run the tests, verify everything passes**

Run: `python3 -m pytest tests/ -q`
Expected: all pass (195 + 5 = 200).

- [ ] **Step 5: Commit**

```bash
git add tray.py overlay.py tests/test_entry.py
git commit -m "feat: ayatana tray indicator with buffer menu"
```

---

### Task 5: Docs

**Files:**
- Modify: `config.yaml.example`, `README.md`, `TODO.md`, `AGENTS.md`

- [ ] **Step 1: config.yaml.example** — after the `mute_audio: true` line add:

```yaml
output: buffer                 # buffer: text goes to the tray buffer | type: typed at the cursor
llm_timing: immediate          # immediate: format each utterance as it arrives | manual: raw text, format on request from the tray
```

- [ ] **Step 2: README.md** — in the config snippet after `mute_audio: true` add:

```markdown
output: buffer         # buffer: text goes to the tray buffer | type: typed at the cursor
llm_timing: immediate  # immediate: format each utterance | manual: raw text, format from the tray menu
```

and a new section after `### Push-to-talk` bullets:

```markdown
### Tray buffer

With `output: buffer` (default) recognized phrases are not typed at the cursor but collected in the tray icon's buffer (Ayatana indicator in the GNOME panel). The menu offers «Копировать всё», «Копировать последнюю», «Очистить буфер», a «Печатать под курсором» toggle that switches to the classic typing behavior on the fly, and — with the `llm` section enabled — a «Форматировать LLM сразу» toggle plus «Форматировать сейчас (LLM)» to paraphrase the whole buffer on request (`llm_timing: manual`). The buffer lives in memory: it is empty after a restart. Without the tray (no AyatanaAppIndicator3 or no overlay) the tool falls back to typing at the cursor.
```

- [ ] **Step 3: TODO.md** — append to `## Done`:

```markdown
- Tray buffer output (`output: buffer` by default): phrases accumulate in an
  Ayatana tray menu with copy-all/last, clear, an on-the-fly buffer/typing
  toggle and LLM timing (`llm_timing: immediate|manual`, whole-buffer
  «Форматировать сейчас» replaces pending entries in place). No tray →
  automatic fallback to typing.
```

- [ ] **Step 4: AGENTS.md** — in the Files section, add a line after the overlay line:

```markdown
- `tray.py` — `PhraseBuffer`/`TrayController` (pure buffer state, thread-safe)
  and `TrayIndicator` (Ayatana shell built in the overlay's GTK thread);
  «Форматировать сейчас» marshals to the asyncio loop via
  `request_format`/`loop_holder`.
```

- [ ] **Step 5: Verify and commit**

Run: `python3 -m pytest tests/ -q` → all pass (201).
Run: `ruff check wyoming-hid.py tray.py streaming.py tests/` → only the documented pre-existing findings.

```bash
git add config.yaml.example README.md TODO.md AGENTS.md
git commit -m "docs: tray buffer output and llm timing"
```

---

## Self-review notes

- Spec coverage: buffer/toggles in memory + fallback (Task 3), menu semantics incl. sensitivity and no-formatter hiding (Tasks 1+4), replace-pending-in-place with mid-format dictations (Task 1 tests), Typist routing incl. type-mode-keeps-immediate (Task 2), config defaults and validation (Task 3), docs (Task 5). Clipboard = CLIPBOARD only, join "\n" (Task 1).
- Names consistent: `PhraseBuffer.append/begin_format/replace_oldest_pending/all_text/last_text/clear/size/has_unformatted`, `TrayController.menu_state/format_now/can_format_now`, `TrayIndicator.build/_refresh/request_refresh`, `request_format`, `loop_holder`, `output_mode`, `llm_timing`.
- Deviation from spec letter, recorded: `Typist`→controller calls are guarded by a plain `threading.Lock` inside `PhraseBuffer` instead of `GLib.idle_add` (controller is pure and lock-safe; only indicator refresh uses `idle_add`). Equivalent safety, simpler tests.
