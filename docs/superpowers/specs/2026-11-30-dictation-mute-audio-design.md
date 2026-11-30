# Mute system audio while dictating — design

Date: 2026-11-30
Status: approved (design), pending implementation

## Problem

While dictating (PTT held or wake phrase active), audio played on the PC —
music in headphones, system sounds, notifications — leaks into the USB
microphone and gets transcribed (lyrics typed as dictation). Music playing
also makes dictating difficult for the user. Dictation needs silence.

## Decision

Mute the default sink while a dictation session is active and restore the
previous mute state when the session ends. Config option `mute_audio`,
**enabled by default** (`true`).

Note: with the default on, this intentionally changes voice-mode behavior too
(audio is muted during wake-phrase dictation). Requested by the user; the
"voice mode must stay behaviorally unchanged" rule is waived by this decision.

## Behavior

- Entering `DICTATING` (ptt press or wake phrase): read
  `pactl get-sink-mute @DEFAULT_SINK@`. If the sink is not muted, run
  `pactl set-sink-mute @DEFAULT_SINK@ 1` and remember "muted by dictation".
  If the sink was already muted by the user, do nothing and remember nothing.
- Returning to `IDLE` (ptt release, stop phrase, pause finalize, `abort()` on
  connection loss, shutdown while held): if dictation muted the sink, run
  `pactl set-sink-mute @DEFAULT_SINK@ 0`. Only dictation's own mute is
  undone; a user-set mute is left as is.
- If the default sink changed between mute and restore (BT headphones
  reconnected), the restore applies to the current default sink. Restoring
  onto a different sink than the one muted is accepted.
- If the current mute state cannot be read, muting is skipped entirely for
  that session: muting without knowing how to restore would silence the user
  indefinitely.
- `pactl` missing, failing or timing out: log a warning and continue. Muting
  never breaks or delays dictation beyond the subprocess timeout.

## Implementation

- `wyoming-hid.py`: helpers `sink_muted()` and `set_sink_mute(muted)` next to
  `type_text()`, using `subprocess.run(["pactl", ...], timeout=2)` in the
  style of `type_text()`. Failures log a warning and return.
- `Typist(method, overlay, gate_while_listening, mute_audio=True)`:
  `Typist.on_state_change` — the existing central state-transition point —
  performs the mute on `DICTATING` and the restore on `IDLE`. No new
  lifecycle hooks: connection-loss and shutdown cleanup already call
  `stt.abort()`, which drives the state machine to `IDLE` and thus restores
  audio.
- `main()` reads `mute_audio` from config (default `True`) and passes it to
  `Typist`.
- Docs: `config.yaml.example` and README config snippet gain `mute_audio: true`.

## Tests (`tests/test_entry.py`, patch `module.subprocess.run`)

- Mute on `DICTATING`, unmute on `IDLE` (default `Typist`).
- Sink already muted before dictating: no mute calls, no unmute call.
- `mute_audio=False`: no pactl calls at all.
- `pactl` failure (FileNotFoundError / CalledProcessError / timeout) does not
  raise and dictation state handling continues.
- Shutdown while held goes through `abort()` and restores audio.

## Out of scope

- MPRIS player pause (`playerctl`), per-application routing, PipeWire echo
  cancellation, RNNoise noise suppression, per-sink device selection.
