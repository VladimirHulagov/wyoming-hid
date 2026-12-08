# AGENTS.md — wyoming-hid

Voice dictation tool: captures microphone audio, streams it over a WebSocket to a
self-hosted streaming STT server, and types the recognized text with `xdotool`.
Two activation modes: push-to-talk (hold `ptt_key`, default right Alt) and voice
(wake/stop phrases). Runs as a user process on X11 (Python 3.12, asyncio).

## Files

- `wyoming-hid.py` — entry point: config, overlay, `Typist` (typing + gate +
  sink muting), `KeyDispatcher` (key events → event loop), `run_streaming`
  (connection, audio pump, cleanup). `Typist.__call__` types; while a ptt
  session is open the gate defers typing until IDLE so xdotool never runs with
  the key held.
- `streaming.py` — `StreamingSTT`, the protocol state machine (IDLE/DICTATING),
  `activation="voice" | "ptt"`. ptt API: `press()`, `release(drain=…)`,
  `abort()`, `accepts_audio`. Accumulates server chunk-deltas into
  `_accumulated`; pause-finalize after 2 silent ticks (3 s) while held, with a
  server segment reset (`start`); mic audio stops at the release (`release()`
  fires `on_release` first), then after the tail delay it sends
  `{"type": "stop"}` and types the server `transcript` (fallback: accumulated
  text).
- `hotkey.py` — `KeyMonitor`: polls one X keysym via `XQueryKeymap` (no grab),
  callbacks from its daemon thread; Xlib imported lazily.
- `overlay.py` — GTK3 floating partials window (daemon thread + `GLib.idle_add`).
- `tray.py` — `PhraseBuffer`/`TrayController` (pure buffer state, thread-safe)
  and `TrayIndicator` (Ayatana shell built in the overlay's GTK thread);
  «Форматировать сейчас» marshals to the asyncio loop via
  `request_format`/`loop_holder`; the summary state (`request_summary`,
  `request_clipboard_summary`/`clipboard_empty`, `set_summary_result`,
  `summary_failed`) drops stale/empty results by generation guard (the
  clipboard flow passes `None` and disarms it, so buffer clears do not drop
  its result), `on_summary_done` marshals the clipboard to the GTK thread.
- `llm_formatter.py` — optional LLM formatting (`OrderedFormatter`, worker
  threads) with `looks_faithful` validation; rejects → raw typing (nothing
  lost). `SUMMARY_SYSTEM_PROMPT`/`LLMClient.summarize` produce whole-buffer
  summaries that skip the `looks_faithful` validation.
- `tests/` — stdlib `unittest` run through `python3 -m pytest`.

## Server protocol (stt-bridge → wyoming-streaming-asr)

The bridge (`/mnt/services/wyoming-stt/stt-bridge/server.py` on
stt.example.com) maps our WS JSON to Wyoming events:

- `{"type": "start"}` → closes the old Wyoming connection, opens a new one
  (`Transcribe` + `AudioStart`). A reset re-opens the server segment.
- binary frames → `AudioChunk`.
- `{"type": "stop"}` → `AudioStop` → the ASR pads 0.7 s of silence, finishes the
  stream and emits the full `Transcript`, then closes the handler.
- `TranscriptChunk` → `partial` (deltas of the stable hypothesis; the last word
  is always unstable until `AudioStop`, so chunks can split mid-word), 
  `Transcript` → `transcript` (full text, only after `stop`).

Client constants (`streaming.py`): `RELEASE_TAIL_S` (mic stays open after
release), `RELEASE_DRAIN_S` (quiet wait after `stop`), `RELEASE_CAP_S`,
`LATE_WINDOW_S` (accept a late `transcript` after IDLE and type its suffix).

## Rules for agents

- TDD: failing test first, then implementation; keep expected test counts.
- No code comments; nothing beyond the task; frequent small commits.
- `config.yaml` holds credentials — never read, print or commit it.
- Voice mode must stay behaviorally unchanged; ptt changes go through tests.
- Test conventions: fakes inject state (`read_pressed`, `recv_timeout`), thread
  events over sleeps where possible; `make_stt`/`FakeWS` in test_streaming.
- Pre-existing noise, do not "fix" casually: `audioop` DeprecationWarning,
  ruff F401 (`json`), E402, F811 in `wyoming-hid.py`, overlay `composited=False`
  black box on non-composited desktops.
