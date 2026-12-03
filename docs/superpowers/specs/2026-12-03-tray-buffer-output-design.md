# Tray buffer output with LLM timing — design

Date: 2026-12-03
Status: approved (design), pending implementation

## Problem

Dictated text is typed at the cursor. The user wants recognized text to
accumulate in an application buffer reachable from a tray icon in the
GNOME panel/dock, with copy actions, and control over when LLM
paraphrasing happens: immediately per utterance, or on demand for the
whole buffer.

## Environment

GNOME Shell 46 with `gnome-shell-extension-appindicator`;
`gir1.2-ayatanaappindicator3-0.1` installed (`AyatanaAppIndicator3`
importable; legacy `AppIndicator3` is not). `overlay.py` already runs a
GTK3 main loop in a daemon thread; its public methods marshal through
`GLib.idle_add`.

## Decision

- The tray indicator (AyatanaAppIndicator3) is built **in the overlay's
  GTK thread** via an `on_ready` hook executed before `Gtk.main()` — one
  GTK main loop, clipboard and menu operations in that thread. A second
  GTK thread was rejected: cross-thread GTK (clipboard) is the same
  crash class as the mic-reader/libasound race fixed in `bdc16aa`.
- Output modes: `buffer` (each finalized utterance lands in the tray
  buffer) and `type` (current behavior — typed at the cursor). Switched
  on the fly by a menu check item; initial value from config `output`
  (default `buffer`).
- LLM timing modes: `immediate` (current behavior — every finalized
  utterance is submitted to `OrderedFormatter`) and `manual` (raw ASR
  text lands in the buffer; a menu item formats all unformatted entries
  in place). Switched by a second menu check item; initial value from
  config `llm_timing` (default `immediate`). In `type` output mode the
  LLM always runs immediately — the manual flow applies to the buffer
  only.
- The buffer and both toggles live in process memory only: a restart
  clears the buffer, modes come from config.
- Without `AyatanaAppIndicator3` (or on build failure): warning in the
  log, tray disabled, output forced to `type` — a buffer with no way to
  retrieve text is useless. Everything else works as before.

## Menu

Icon: `audio-input-microphone`; click opens the menu (GNOME appindicator
behavior — there is no separate left-click action):

```
🎤 Буфер: N фраз              (insensitive header, live count)
──────────────
Копировать всё                (entries joined with "\n" → CLIPBOARD)
Копировать последнюю          (last entry → CLIPBOARD)
──────────────
✓ Форматировать LLM сразу     (CheckMenuItem, the llm_timing toggle)
Форматировать сейчас (LLM)    (manual mode + unformatted entries + formatter)
──────────────
✓ Печатать под курсором       (CheckMenuItem, active = type output mode)
──────────────
Очистить буфер
```

- Copy/clear do not auto-clear the buffer; only «Очистить буфер» does.
- Copy and clear items are insensitive while the buffer is empty.
- Without an `llm` config section both LLM items are hidden. In
  immediate mode (or in type output mode) «Форматировать сейчас» is
  insensitive.

## Data flow

- `Typist` gains `output_mode` ("buffer" | "type"), `llm_timing`
  ("immediate" | "manual") and a tray reference.
- `on_final`: immediate → `formatter.submit()` as today; manual (with
  buffer output) → the raw ASR text is appended to the buffer at once,
  no LLM worker is involved.
- `Typist.__call__` (formatter `on_text` / deferred raw path): type mode
  → `type_text()` as today; buffer + immediate → `tray.append()`;
  buffer + manual → `tray.replace_oldest_pending()`.
- «Форматировать сейчас» is clicked in the GTK thread and marshalled to
  the asyncio loop (`loop.call_soon_threadsafe`): it marks all
  unformatted entries pending and submits each raw text to
  `OrderedFormatter` in buffer order. `on_text` replaces the oldest
  pending entry **by index** (marks it formatted; a rejected utterance
  arrives back as the same raw text and is still marked — nothing is
  lost). Utterances dictated while formatting is in flight append as
  fresh entries and are not touched.
- `PhraseBuffer` (pure, no GTK): entries `[{text, formatted}]`,
  `append()`, `begin_format()` → pending index list, `replace_pending()`,
  `all_text()`, `last_text()`, `clear()`, `has_unformatted()`.
  `tray.py` holds `TrayIndicator`, a thin GTK shell (indicator + menu +
  clipboard) owning a `PhraseBuffer`; `Typist` talks to thread-safe tray
  methods (`GLib.idle_add`, same pattern as overlay).

## Config

- `output: buffer` (`buffer` | `type`) — initial output mode.
- `llm_timing: immediate` (`immediate` | `manual`) — initial LLM timing.

Both are documented in `config.yaml.example` and the README snippet.

## Failure handling

- Missing typelib or indicator build failure: warning, `tray=None`,
  output forced to `type`, no menu; the rest behaves as before.
- Formatter absent: LLM menu items hidden; manual append still works
  (raw text only, no formatting available).

## Tests (hermetic — no real GTK tray in tests)

- `PhraseBuffer`: append/all/last/clear; `begin_format()` captures
  pending indices; `replace_pending()` fills the oldest pending entry
  and marks it formatted; entries appended mid-format are untouched;
  same-text replacement (rejected by validation) marks formatted.
- `Typist`: buffer+immediate (submit → append of the formatted text),
  buffer+manual (raw append; format handler submits; `on_text` replaces
  pending), type mode unchanged (subprocess patched), `llm_timing`
  ignored in type mode.
- `TrayIndicator` with a fake GTK shell/clipboard: menu actions drive the
  buffer ops; sensitivity rules; clipboard text for both copy items.
- `TestMain`: `output` and `llm_timing` from config with defaults; tray
  fallback forces `type` (AyatanaAppIndicator3 import patched to fail).
- Conventions: fake injection per existing test patterns
  (`FakeFormatter`, `patch.object(module.subprocess, "run")`), no
  comments, stdlib unittest via pytest.

## Out of scope

- Persisting the buffer or toggle states to disk.
- PRIMARY (middle-click) selection; per-entry editing in the UI.
- An icon badge with the phrase count (the header line shows it).
- Wayland support (already out of scope for the whole project).
