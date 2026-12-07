# Design: «Скопировать пересказ (LLM)» — tray summary action

Date: 2026-12-07
Status: approved (approach A)

## Problem

The tray buffer accumulates dictated text. The user wants a one-click LLM
retelling (summary) of the whole buffer, delivered to the system clipboard and
kept in the buffer itself.

## Requirements (from user)

- Source: the entire buffer (raw unformatted entries included).
- Result goes to BOTH: system clipboard and the app buffer as a new entry.
- The menu item is hidden when no LLM formatter is configured.

## Approach

Dedicated summary path, separate from the faithful-paraphrase machinery:

- New `SUMMARY_SYSTEM_PROMPT` + `build_summary_messages(text)` and
  `LLMClient.summarize(text)` in `llm_formatter.py` (same HTTP call shape,
  `max_tokens=1024`, same timeout). `looks_faithful` validation is NOT applied
  — a retelling is shorter by design.
- `OrderedFormatter.summarize(text)`: `self.client.start()` + one
  `client.summarize` call. Sequencing/context/cooldown machinery untouched.

## Menu behavior (TrayController / TrayIndicator)

- New item «Скопировать пересказ (LLM)» in the LLM group (after «Форматировать
  сейчас (LLM)»), built only when `has_formatter`.
- Sensitive when: `has_formatter and buffer has entries and not
  summary_in_progress` (`menu_state["can_copy_summary"]`).
- Feedback in the header label: «🎤 Буфер: N фраз» plus a status suffix —
  «Пересказываю…» while running, «Пересказ скопирован» on success, «Пересказ
  не удался» on failure. Any subsequent buffer change (append/clear/toggle)
  clears the status suffix.

## Data flow

1. Click → `TrayController.request_summary()`: snapshot `buffer.all_text()`,
   set `summary_in_progress`, set status «Пересказываю…», dispatch via
   `on_summary_request(text)` returning accepted bool. Falsy or raised
   exception → rollback (clear `summary_in_progress`, status «Пересказ не
   удался»), same contract as `format_now`.
2. wyoming-hid.py `request_summary(text, typing, loop_holder)` marshals the
   summarize coroutine onto the asyncio loop via
   `loop_holder["loop"].call_soon_threadsafe` (mirror of `request_format`).
   No loop / dead loop → return False.
3. In the loop: `typing.formatter.summarize(text)`.
   - Success → `tray.set_summary_result(summary)`: append entry
     (formatted=True — «Форматировать сейчас» ignores it; it is included in
     «Копировать всё»), clear `summary_in_progress`, status «Пересказ
     скопирован», then `on_summary_done(summary)` callback.
   - `LLMError`/any exception → `tray.summary_failed()`: clear
     `summary_in_progress`, status «Пересказ не удался».
4. `TrayController` holds an `on_summary_done` attribute (initialized to
   None); `set_summary_result` invokes it after updating state.
   `TrayIndicator` overwrites it at construction (same pattern as
   `_on_change`); the callback marshals to the GTK thread via
   `GLib.idle_add` → `_set_clipboard(text)` + refresh. Clipboard is only
   touched in the GTK thread.

## Boundaries

- Double click impossible while `summary_in_progress`.
- Concurrent «Форматировать сейчас» is allowed — independent paths; the only
  shared state is the lock-guarded buffer.
- The summary snapshot is fixed at click time; entries dictated during the
  request are excluded.
- Shutdown with an in-flight summary: the process exits; no special handling.
- Without a running loop (GTK click before `run_streaming` started the loop
  holder, or after it died) the dispatch returns False → rollback path.
- Fallback environments (no tray/indicator): controller methods exist but are
  never invoked; no behavioral change.

## Tests (~12 new, suite ≈ 231 passed + 16 subtests)

- `TrayController`: `can_copy_summary` gating (formatter/entries/in-progress);
  `request_summary` accepted → in-progress + dispatched snapshot; dispatch
  falsy/raised → rollback + failed status; `set_summary_result` appends
  formatted entry, clears in-progress, sets done status; next append clears
  status; `summary_failed` path.
- `TrayIndicator`: item absent without formatter; sensitivity follows
  `menu_state`; header label shows status suffix; click → `request_summary`;
  summary-done callback stores clipboard in the GTK thread (sync fake idle).
- wyoming-hid.py: `request_summary` marshals via loop holder (fake loop
  records the callback); summarize task success/`LLMError` wiring with a fake
  formatter; `main()` wiring passes `on_summary_request` through to
  `request_summary`.

## Non-goals

- No persistence, no summary caching, no config options, no prompt
  customization.
