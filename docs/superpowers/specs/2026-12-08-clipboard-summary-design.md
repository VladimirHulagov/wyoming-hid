# Design: «Пересказать из буфера обмена (LLM)» — clipboard summary action

Date: 2026-12-08
Status: approved (approach A, same pattern as the buffer summary)

## Problem

The tray already summarizes the app buffer («Скопировать пересказ (LLM)»). The
user wants to run the same LLM retelling over arbitrary text they copied
anywhere — the system clipboard becomes the source.

## Requirements (from user)

- Result goes to BOTH: system clipboard (replacing the source text) and the app
  buffer as a new entry — same as the existing action.
- Separate menu item, placed right after «Скопировать пересказ (LLM)».
- Empty clipboard gets its own status: «Буфер обмена пуст».

## Approach

Reuse the entire summary machinery (LLMClient.summarize, OrderedFormatter
request_summary marshal, set_summary_result/summary_failed, statuses, shared
summary_in_progress gate). Only the SOURCE differs: instead of a buffer
snapshot, the text comes from the GTK clipboard, read asynchronously in the
GTK thread.

## Menu behavior

- New item «Пересказать из буфера обмена (LLM)» in the LLM group, immediately
  after «Скопировать пересказ (LLM)», built only when has_formatter.
- Sensitive when: `has_formatter and not summary_in_progress` — NO app-buffer
  emptiness requirement (unlike `can_copy_summary`). New predicate
  `can_clipboard_summary` exposed via `menu_state`.
- While any summary is in flight, both items are insensitive (shared
  `summary_in_progress` gate).
- Status mechanics unchanged: «Пересказываю…» while running, «Пересказ
  скопирован» / «Пересказ не удался» on completion, cleared by the next buffer
  change or toggle; plus the new «Буфер обмена пуст».

## Data flow

1. Click → `TrayIndicator._on_clipboard_summary` → `Clipboard.request_text`
   (async; the callback runs in the GTK thread). The clipboard read is behind
   a small `_read_clipboard(callback)` seam so tests inject canned text.
2. Callback: empty/whitespace text → `controller.clipboard_empty()` (status
   «Буфер обмена пуст», `_changed`, no dispatch). Otherwise
   `controller.request_clipboard_summary(text)`.
3. `TrayController.request_clipboard_summary(text)`: same dispatch contract as
   `request_summary` (gate → dispatch via the SAME `on_summary_request(text)`
   callback → falsy/raised → rollback with «Пересказ не удался»), but no
   snapshot and NO generation capture — the text is already in hand, and app
   buffer changes before the click are irrelevant.
4. From here the existing pipeline runs unchanged: `request_summary(text,
   typing, loop_holder)` marshal → loop task → `OrderedFormatter.summarize` →
   `set_summary_result` (clipboard + formatted buffer entry) / `summary_failed`.

## Boundaries

- Empty clipboard → status only; no dispatch, no state changes beyond status.
- The generation guard is not armed by the clipboard flow: the source is not
  the app buffer, so clearing the buffer during the request does NOT drop the
  result (the retelling still lands on the clipboard and as a buffer entry).
- Very large clipboard text: same timeout and max_tokens as the buffer
  summary; `finish_reason=length` surfaces as «Пересказ не удался».
- Without an LLM formatter the item is not built; without a live loop the
  existing dispatch rollback applies.
- No config changes, no new dependencies.

## Tests (~10 new, suite ≈ 256 passed + 16 subtests)

- `TrayController`: `can_clipboard_summary` gate (formatter, in-progress; no
  buffer requirement), `request_clipboard_summary` accepted dispatch shares
  `on_summary_request` and sets «Пересказываю…», rejection/exception rollback,
  `clipboard_empty()` status, menu_state key.
- `TrayIndicator`: item presence/placement, sensitivity from menu_state, click
  → `_read_clipboard` → dispatch, empty text → status, `_read_clipboard` seam
  behavior (hermetic fake).
- wyoming-hid.py: no new tests (the marshal is already covered; the clipboard
  text enters the same `request_summary` entry point).

## Non-goals

- No clipboard polling/auto-refresh, no format hint, no persistent
  clipboard history, no prompt changes.
