# TODO

## Done (push-to-talk feature, branch `feature/ptt-activation`)

- Key monitor: `hotkey.py`, Xlib polling, no grab; press/release + typing guard
  not needed (gate holds typing instead).
- `StreamingSTT`: `activation="ptt"`; chunk-delta accumulation; pause-finalize
  at 3 s of silence while held (with a server segment reset); release → audio
  tail 1.5 s → `stop` → server `Transcript` typed (fallback: accumulated text);
  late-`transcript` window (6 s) types the suffix; `abort()` on connection loss.
- `Typist` gate: no xdotool while the key is held; deferred texts typed in
  order at IDLE.
- `KeyDispatcher`: serialized key tasks (release observes a completed press);
  audio dropped while `accepts_audio` is false.
- `main()`: `activation` validation, `KeyMonitor` lifecycle, startup errors.
- Live-tested end-to-end against stt.example.com; the last word is no
  longer lost (server finalizes on `stop`).
- Overlay fallback for non-composited desktops (solid panel, border, white
  text) and positioning on the monitor under the pointer.
- Docs and installer: README "Activation" + push-to-talk sections,
  `config.yaml.example` (`activation`, `ptt_key`), `install.sh` requires
  `Xlib` when `activation: ptt` (and checks the `yaml` module, not `pyyaml`).
- Connection cleanup cancels the in-flight key task
  (`KeyDispatcher.cancel_key_task()`).
- Idle-connection survival: WebSocket keep-alive pings (`ping_interval`,
  30 s default), `result_reader` propagates connection errors, the audio pump
  supervises the reader task so a dead connection reconnects with backoff
  instead of silently losing every subsequent PTT press.
- Dictation silence: system audio (music, notifications) is muted via
  `pactl` while dictating (`mute_audio`, on by default) and restored the
  moment the ptt key is released (voice mode: when the session ends).
- Mic audio stops at the ptt release (no tail audio), so the unmuted music
  cannot leak into the final transcript; drain/stop timing is unchanged.
- Reconnect cleanup no longer segfaults in libasound: the mic reader thread
  is stopped and joined before the PortAudio stream is closed and terminated
  (it used to race a blocking `stream.read()` from another thread).
- Tray buffer output (`output: buffer` by default): phrases accumulate in an
  Ayatana tray menu with copy-all/last, clear, an on-the-fly buffer/typing
  toggle and LLM timing (`llm_timing: immediate|manual`, whole-buffer
  «Форматировать сейчас» replaces pending entries in place). No tray →
  automatic fallback to typing.
- Tray menu action «Скопировать пересказ (LLM)»: whole-buffer LLM summary to
  clipboard + buffer entry, with running/done/failed header status.
- Tray menu action «Пересказать из буфера обмена (LLM)»: LLM retelling of the
  system clipboard text → clipboard + buffer entry; empty-clipboard status;
  buffer clears do not drop it.

## Remaining

1. Final code review of the whole branch, then finish/merge the branch.
2. LLM formatter rejects noisy ASR lines (~1 rejection per 4 utterances) and
   types raw. Reverted experiment: 087ca95/3246313 (relaxed `looks_faithful`
   broke safety tests). Better fix: a two-pass prompt (fix ASR noise first,
   format second) or keep raw typing.
3. Server-side options (needs stt-bridge/streaming-asr changes): emit a
   `transcript` when the server closes a segment on a pause (would remove the
   need for client resets); the client already types late finals.

## Known limitations

- The server streams hypothesis deltas and splits words across chunks
  («ре шить»); spaced by design, usually fixed by the LLM.
- A word spoken after a sub-second hesitation can still be dropped by the
  server's internal segmentation (client keeps the segment alive with resets at
  the phrase boundary only — aggressive resets lose already-spoken words).
- `idle_timeout` is read but not used by the pause logic.
