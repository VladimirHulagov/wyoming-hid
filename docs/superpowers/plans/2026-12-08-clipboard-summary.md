# Clipboard Summary Action Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use the specified execution mode skill (from brainstorming). Steps use checkbox (`- [ ]`) syntax for tracking.

**Execution Mode:** subagent-driven

**Goal:** Add a tray action «Пересказать из буфера обмена (LLM)» that runs the same LLM retelling over the system clipboard text and delivers the result to the clipboard and the app buffer.

**Architecture:** Reuse the entire summary pipeline (dispatch contract, marshal, statuses, shared `summary_in_progress` gate). Only the source differs: GTK clipboard text read asynchronously in the GTK thread behind a `_read_clipboard` seam. The clipboard flow must NOT arm the generation guard (the app buffer is not the source; clearing the buffer mid-flight must not drop the result).

**Tech Stack:** Python 3.12 stdlib unittest (run via `python3 -m pytest`), GTK3 clipboard (`Clipboard.request_text`) behind fakes.

**Spec:** `docs/superpowers/specs/2026-12-08-clipboard-summary-design.md`

**Baseline:** branch `feature/llm-summary` (stacked PR), suite 246 passed + 16 subtests, ruff clean except documented pre-existing findings (wyoming-hid.py F401 `json`/E402/F811 `pyaudio`, overlay.py E402, scripts/llm_smoke.py E402).

## Repo Conventions (binding)

- TDD: watch each new test fail first, then implement.
- No code comments anywhere. Nothing beyond the task. Frequent small commits.
- NEVER read or print `config.yaml` (only `config.yaml.example`).
- Tests are hermetic: no real GTK/pactl/xdotool/network.
- House test style: fakes inject state, `load_entry_module()` for wyoming-hid.py.
- Commits: imperative mood, lowercase type prefix (`feat:`, `fix:`, `docs:`).

---

### Task 1: TrayController clipboard-summary state (`tray.py`)

**Files:**
- Modify: `tray.py`
- Test: `tests/test_entry.py` (class `TestTrayController`)

- [ ] **Step 1: Write failing tests**

In `tests/test_entry.py`, class `TestTrayController`, add:

```python
    def test_clipboard_summary_gates_and_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: dispatched.append(text) or True,
        )
        self.assertFalse(controller.menu_state()["can_clipboard_summary"])
        self.assertIsNone(controller.request_clipboard_summary("текст"))
        controller.append("раз")
        self.assertTrue(controller.menu_state()["can_clipboard_summary"])
        self.assertIs(controller.request_clipboard_summary("текст"), "текст")
        self.assertEqual(dispatched, ["текст"])
        state = controller.menu_state()
        self.assertFalse(state["can_clipboard_summary"])
        self.assertEqual(state["status"], "Пересказываю…")
        self.assertFalse(controller.menu_state()["can_copy_summary"])
        self.assertIsNone(controller.request_clipboard_summary("текст"))
        self.assertEqual(dispatched, ["текст"])

    def test_clipboard_summary_rolls_back_on_rejection(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: False
        )
        self.assertIsNone(controller.request_clipboard_summary("текст"))
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")

    def test_clipboard_empty_sets_its_status(self):
        controller = tray.TrayController(has_formatter=True)
        controller.append("раз")
        controller.clipboard_empty()
        self.assertEqual(controller.menu_state()["status"], "Буфер обмена пуст")
        self.assertFalse(controller.summary_in_progress)
        controller.append("два")
        self.assertIsNone(controller.menu_state()["status"])

    def test_clipboard_result_survives_buffer_changes(self):
        done = []
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.on_summary_done = done.append
        controller.request_clipboard_summary("текст")
        controller.clear()
        controller.append("новая")
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.buffer.all_text(), "новая\nИтог.")
        self.assertEqual(done, ["Итог."])
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
```

- [ ] **Step 2: Run, verify 4 fail**

Run: `python3 -m pytest tests/test_entry.py::TestTrayController -q`
Expected: FAIL — `AttributeError: 'TrayController' object has no attribute 'request_clipboard_summary'`.

- [ ] **Step 3: Implement**

`TrayController`: extract the shared dispatch body from `request_summary` and add the clipboard variants. Replace the current `request_summary` with:

```python
    def request_summary(self) -> str | None:
        if not self.can_copy_summary():
            self._changed()
            return None
        return self._dispatch_summary(self.buffer.all_text(), self.buffer.generation())

    def request_clipboard_summary(self, text: str) -> str | None:
        if not self.can_clipboard_summary():
            self._changed()
            return None
        return self._dispatch_summary(text, None)

    def _dispatch_summary(self, text: str, generation: int | None) -> str | None:
        self._summary_generation = generation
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

    def can_clipboard_summary(self) -> bool:
        return self.has_formatter and not self.summary_in_progress

    def clipboard_empty(self) -> None:
        self.status = "Буфер обмена пуст"
        self._changed()
```

The generation semantics: `_summary_generation is None` means "no stale check" (clipboard flow and the initial state); an int arms the check (buffer flow). Adjust the stale guards in `set_summary_result` and `summary_failed` to skip the check when disarmed — from:

```python
        if self._summary_generation != self.buffer.generation():
```

to:

```python
        if (
            self._summary_generation is not None
            and self._summary_generation != self.buffer.generation()
        )
```

(Keep each branch's existing body: warning/silent reset, `summary_in_progress = False`, status reset, `_changed()`, return.)

`menu_state()` gains one key:

```python
            "can_clipboard_summary": self.can_clipboard_summary(),
```

- [ ] **Step 4: Verify**

Run: `python3 -m pytest tests/ -q`
Expected: 250 passed + 16 subtests (246 + 4), zero regressions — in particular the existing `test_summary_result_after_clear_is_dropped` must stay green (buffer flow still arms the guard).

Run: `ruff check tray.py tests/test_entry.py`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add tray.py tests/test_entry.py
git commit -m "feat: clipboard summary state in the tray controller"
```

---

### Task 2: TrayIndicator clipboard item (`tray.py`)

**Files:**
- Modify: `tray.py`
- Test: `tests/test_entry.py` (class `TestTrayIndicator`)

- [ ] **Step 1: Write failing tests**

In `tests/test_entry.py`, class `TestTrayIndicator`, add:

```python
    def test_clipboard_summary_click_reads_and_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: dispatched.append(text) or True,
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {"clipboard_summary": FakeItem()})
        with patch.object(
            indicator, "_read_clipboard", side_effect=lambda cb: cb(None, "текст", None)
        ):
            indicator._on_clipboard_summary(None)
        self.assertEqual(dispatched, ["текст"])

    def test_clipboard_summary_empty_text_sets_status(self):
        controller = tray.TrayController(has_formatter=True)
        indicator = self.make_indicator(controller, {})
        for text in (None, "", "   "):
            with patch.object(
                indicator,
                "_read_clipboard",
                side_effect=lambda cb, t=text: cb(None, t, None),
            ):
                indicator._on_clipboard_summary(None)
        state = controller.menu_state()
        self.assertEqual(state["status"], "Буфер обмена пуст")
        self.assertFalse(controller.summary_in_progress)

    def test_refresh_updates_clipboard_summary_sensitivity(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        items = {
            name: FakeItem()
            for name in ("header", "copy_summary", "clipboard_summary")
        }
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["clipboard_summary"].calls[-1], ("sensitive", True))
        controller.request_summary()
        indicator._refresh()
        self.assertEqual(items["clipboard_summary"].calls[-1], ("sensitive", False))
```

- [ ] **Step 2: Run, verify 3 fail**

Run: `python3 -m pytest tests/test_entry.py::TestTrayIndicator -q`
Expected: FAIL — `AttributeError: 'TrayIndicator' object has no attribute '_on_clipboard_summary'` (the sensitivity assertions fail first).

- [ ] **Step 3: Implement**

`_build_menu`, inside the `if self._controller.has_formatter:` block, after the `copy_summary` item:

```python
            clipboard_summary = Gtk.MenuItem(label="Пересказать из буфера обмена (LLM)")
            clipboard_summary.connect("activate", self._on_clipboard_summary)
            llm_items.append(clipboard_summary)
            self._items["clipboard_summary"] = clipboard_summary
```

`_refresh`, next to the `copy_summary` line:

```python
        if "clipboard_summary" in self._items:
            self._items["clipboard_summary"].set_sensitive(
                state["can_clipboard_summary"]
            )
```

Add handlers (near `_on_copy_summary`):

```python
    def _on_clipboard_summary(self, item):
        self._read_clipboard(self._on_clipboard_text)

    def _read_clipboard(self, callback):
        clipboard = self._gtk.Clipboard.get(self._gdk.SELECTION_CLIPBOARD)
        clipboard.request_text(callback)

    def _on_clipboard_text(self, clipboard, text, data):
        if not text or not text.strip():
            self._controller.clipboard_empty()
            return
        self._controller.request_clipboard_summary(text)
```

(`_gtk`/`_gdk` are set by `build()`; tests patch `_read_clipboard` so the None case is never hit.)

- [ ] **Step 4: Verify**

Run: `python3 -m pytest tests/ -q`
Expected: 253 passed + 16 subtests (250 + 3), zero regressions.

Run: `ruff check tray.py`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add tray.py tests/test_entry.py
git commit -m "feat: clipboard summary tray action"
```

---

### Task 3: Docs + plan sync

**Files:**
- Modify: `README.md`, `TODO.md`, `AGENTS.md`, `docs/superpowers/plans/2026-12-08-clipboard-summary.md`

- [ ] **Step 1: README.md**

In the Tray buffer section, right after the sentence about «Скопировать пересказ (LLM)», add (match the surrounding sentence style):

```markdown
«Пересказать из буфера обмена (LLM)» does the same for whatever text is on the
system clipboard (empty clipboard shows «Буфер обмена пуст»); the result
replaces the clipboard text and lands in the buffer as a formatted entry.
Clearing the dictation buffer does not cancel a clipboard retelling.
```

- [ ] **Step 2: TODO.md**

Add to the Done list:

```markdown
- Tray menu action «Пересказать из буфера обмена (LLM)»: LLM retelling of the
  system clipboard text → clipboard + buffer entry; empty-clipboard status;
  buffer clears do not drop it.
```

- [ ] **Step 3: AGENTS.md**

Extend the `tray.py` bullet: mention `request_clipboard_summary`/`clipboard_empty` and that the clipboard flow disarms the generation guard. One or two lines, matching current density.

- [ ] **Step 4: Plan sync**

Append at the end of this plan:

```markdown

## Actual Counts (post-implementation sync)

Filled after implementation: Task 1 expected +4, Task 2 expected +3, Task 3
+0. Record the actual numbers and any deviations the reviews force.
```

(then replace those sentences with the real ledger).

- [ ] **Step 5: Verify + commit**

Run: `python3 -m pytest tests/ -q && ruff check wyoming-hid.py tray.py streaming.py overlay.py llm_formatter.py tests/`
Expected: 253 passed + 16 subtests; ruff = documented pre-existing only.

```bash
git add docs/superpowers/plans/2026-12-08-clipboard-summary.md && git commit -m "docs: sync the clipboard summary plan"
git add README.md TODO.md AGENTS.md && git commit -m "docs: clipboard summary action"
```

---

## Self-Review Notes

- Spec coverage: separate item after the buffer-summary item, result → clipboard + formatted buffer entry (existing `set_summary_result`), empty-clipboard status, sensitivity without buffer requirement, shared in-flight gate, generation-guard disarm → Task 1; item/sensitivity/async clipboard read via `_read_clipboard` seam → Task 2; docs → Task 3. The pipeline beyond `on_summary_request` is unchanged and already tested.
- Type consistency: `request_clipboard_summary(text) -> str | None` mirrors `request_summary`; `_dispatch_summary(text, generation)` private helper; `clipboard_empty() -> None`; `menu_state["can_clipboard_summary"]`.
- Test-count ledger: Task 1 +4 → 250+16; Task 2 +3 → 253+16; Task 3 +0 → 253+16.
- Known trap avoided: the generation guard must skip when disarmed (`_summary_generation is None`), otherwise the clipboard flow's results would be dropped as stale.

## Actual Counts (post-implementation sync)

Task 1 landed +5 tests (4 planned + 1 characterization for the disarmed
generation semantics) → 251+16; review fixes then restored the buffer-flow
snapshot order and centralized the stale check (7272c81). Task 2 landed +3 →
254; its polish converted the empty-text loop into subTests, moving subtests
16 → 19 with the test count unchanged (3cb1f8c). Final: 254 passed + 19
subtests. Plan corrections: the gates test's first lines were a copy-paste
artifact contradicting the spec's no-buffer-requirement (implementer followed
the spec); the plan's test ledger is otherwise as written.
