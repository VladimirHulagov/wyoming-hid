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

## Remaining

1. Docs/config (plan Task 7, not started): README "Activation" section,
   `config.yaml.example` (`activation`, `ptt_key`), `install.sh` — require
   `Xlib` when the config sets `activation: ptt`. The local `config.yaml`
   already has `activation: ptt`.
2. Final code review of the whole branch, then finish/merge the branch.
3. Hardening from the Task 5 review: cancel the in-flight key task in the
   connection cleanup (`KeyDispatcher.cancel_key_task()`).
4. LLM formatter rejects noisy ASR lines (~1 rejection per 4 utterances) and
   types raw. Reverted experiment: 087ca95/3246313 (relaxed `looks_faithful`
   broke safety tests). Better fix: a two-pass prompt (fix ASR noise first,
   format second) or keep raw typing.
5. Server-side options (needs stt-bridge/streaming-asr changes): emit a
   `transcript` when the server closes a segment on a pause (would remove the
   need for client resets); the client already types late finals.
6. Overlay on non-composited desktops renders as a solid dark box
   (`composited=False`); make the fallback lighter or document it.

## Known limitations

- The server streams hypothesis deltas and splits words across chunks
  («ре шить»); spaced by design, usually fixed by the LLM.
- A word spoken after a sub-second hesitation can still be dropped by the
  server's internal segmentation (client keeps the segment alive with resets at
  the phrase boundary only — aggressive resets lose already-spoken words).
- `idle_timeout` is read but not used by the pause logic.
