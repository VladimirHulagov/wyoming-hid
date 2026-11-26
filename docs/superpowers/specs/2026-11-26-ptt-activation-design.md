# Push-to-Talk Activation Design

Dictation starts when a held key (right Alt by default) is pressed and ends when it is released.
Voice activation (wake and stop phrases) stays available as a mode. In `ptt` mode the microphone
is sent to the server only while the key is held, and nothing is typed until the key is released.
Existing configurations keep working: without an `activation` key the tool behaves as before.

Checked on this machine: X11 session, `Alt_R` is keycode 108, `python-xlib` is installed.

## Usage

Idle: the microphone is read and the audio is dropped. Nothing is sent, the overlay is hidden.

Press: the client sends `start`, the state becomes DICTATING, the overlay shows the listening
mark and the audio starts flowing. Speech from before the press is not recognized (the mic chunk
in flight at the press, at most 100 ms, is still sent).

Held: partial results are shown in the overlay. Everything said is dictation: no wake or stop
phrase, no grace period. A server final finalizes the phrase as today. A pause of about 1.5 s
also finalizes the pending phrase, but the session stays open: only the release closes it.

Release: the audio stops at once, the client waits 0.5 s for results still in flight, then the
last phrase is finalized. The phrases of the session are typed in order: raw text when no LLM
formatter is configured, otherwise each phrase as soon as it is formatted. The overlay hides.
A late server final arrives in IDLE and is ignored. A new press during the 0.5 s finalizes the
previous phrase at once and starts a new session.

## Architecture

```
KeyMonitor thread: XQueryKeymap every 20 ms, on_change(pressed) on a state change
        |
        | loop.call_soon_threadsafe -> create_task(stt.press() / stt.release())
        v
StreamingSTT(activation="ptt")          IDLE <-> DICTATING
   press:    send {"type": "start"}, held = True, accepts_audio = True
   held:     partials shown; pause and server finals finalize phrases
   release:  held = False, accepts_audio = False, 0.5 s drain, finalize, IDLE
        |
        | on_final(raw) / on_text(formatted)
        v
Typist: gate closed while DICTATING; texts typed in order after IDLE
        |
        v
xdotool / ydotool + overlay.hide()
```

The key is polled, not grabbed, so it keeps working for other applications.

## Components

### `hotkey.py` (new): `KeyMonitor`

- `KeyMonitor(keysym="Alt_R", poll_interval=0.02, read_pressed=None)`.
- `start(on_change)` validates on the calling thread with a short-lived X connection: the keysym
  name is resolved with `XK.string_to_keysym`, the keycode with `keysym_to_keycode`. It raises
  `KeyMonitorError` when the display cannot be opened, the name is unknown or no keycode is
  mapped to the keysym. Then the monitor thread opens its own connection and polls
  `read_pressed()` every `poll_interval`.
- `on_change(pressed)` is called from the monitor thread only when the state changes. A key that
  is down at the first poll is reported as a press.
- `read_pressed` defaults to the Xlib reader; tests inject a fake.
  `is_down(keymap, keycode)` reads bit `keycode % 8` of byte `keycode // 8`.
- `pressed` is the last reported state. The event loop reads it after a reconnect.
- A read error is logged, reported as a release when the key was down (the open session ends)
  and stops the monitor. The service then needs a restart.
- `stop()` ends the thread.

### `streaming.py`: `StreamingSTT(..., activation="voice")`

- `activation="ptt"`:
  - `press()`: cancels a pending release drain and ends that session first, sends
    `{"type": "start"}`, resets the session bookkeeping (`_idle_counter`, `_has_typed`, the
    pending partial, `_dictated_texts`), sets held and goes to DICTATING.
  - `release()`: clears held at once, then a task waits `RELEASE_DRAIN_S` (0.5 s) and calls
    `_end_session()`. A release outside DICTATING does nothing.
  - `_end_session()`: finalizes the pending partial and goes to IDLE.
  - `abort()`: cancels a pending drain and ends an open session. Called when the connection is
    lost, so the phrase in progress is typed instead of lost.
  - `accepts_audio`: true while held in DICTATING; always true in voice mode.
  - Partials in IDLE are ignored. In DICTATING every partial is dictation: no wake or stop
    phrase, no grace period, no wake remnant. A partial already typed in this session is
    skipped, as in voice mode.
  - The idle tick while held finalizes the pending phrase but never goes to IDLE.
  - A server final in IDLE is ignored (no wake phrase check).
- Both modes, bug fix: `_handle_final` clears the pending partial after typing a server final.
  Today the next pause finalizes that partial a second time (reproduced: a server final "привет"
  followed by the pause finalize types " привет"). Release shares this path.
- Voice mode is otherwise unchanged.

### `wyoming-hid.py`

- `Typist(method, overlay, gate_while_listening=False)`, the gate is on in ptt mode only:
  - DICTATING closes a `threading.Event`; IDLE opens it and types the texts deferred in the
    event loop, in order;
  - `on_final` without a formatter defers the text while the gate is closed instead of typing;
  - `__call__` (the formatter's `on_text`, a worker thread) waits for the event before typing;
  - `open_gate()` is also called before `formatter.close()` on shutdown, so no text is blocked
    and none is lost.
  - With the gate on, xdotool never runs while the key is held. This avoids the
    `--clearmodifiers` hazard: xdotool releases a held modifier, types and presses it back
    unconditionally, so a key let go during the typing would stay stuck down in X.
- Main loop: every chunk is taken from `audio_queue`. While `accepts_audio` is false the buffer
  is cleared and the chunk is dropped.
- Key events: `on_change` goes through `loop.call_soon_threadsafe` and becomes a task
  `stt.press()` or `stt.release()`. Without a live connection the event is ignored. An
  exception in such a task is logged.
- In ptt mode `start_session()` is not called at connect; `press()` sends `start`. After a
  reconnect a key that is still down starts a new session.
- Connection cleanup in ptt mode calls `stt.abort()`.
- `main()`: `activation` must be `ptt` or `voice`; anything else is a startup error. In ptt mode
  the monitor starts before the event loop, a `KeyMonitorError` is logged and the process exits
  with code 1 (no silent fallback to voice), and the monitor is stopped on shutdown. The startup
  log line gets `Activation: ptt` or `voice`.

### Config

```yaml
activation: ptt        # ptt | voice; missing means voice
ptt_key: Alt_R         # keysym held to dictate
```

- `activation`: `ptt` or `voice`. Missing means `voice`: existing configurations are unchanged.
- `ptt_key`: a keysym name that python-xlib knows (`Alt_R`, `Super_R`, `Menu`); default `Alt_R`.
- `wake_phrase`, `stop_phrase` and `idle_timeout` are used in voice mode only.
- `config.yaml` stays gitignored. `config.yaml.example` and the README get an "Activation"
  section with both modes, the push-to-talk usage, the `python-xlib` requirement and the
  limitations. The local `config.yaml` gets `activation: ptt`.
- `install.sh check` requires `Xlib` when the config has `activation: ptt`.

## Error handling

| Situation | Behaviour |
|---|---|
| Key released | audio stops at once; after 0.5 s the pending phrase is finalized and typed |
| Press and release with nothing said | nothing typed, overlay hides |
| Press during the 0.5 s drain | previous phrase finalized at once, new session starts |
| Server final during the drain | typed once; the finalize finds nothing pending |
| Server final after IDLE | ignored |
| Connection lost while held | open session ended and its phrase typed; after a reconnect a still-held key starts a new session |
| Press during a reconnect | ignored; press again |
| X connection error while running | session ends, error logged, monitor stops; restart needed |
| Xlib missing, unknown keysym, no keycode, unknown `activation` | startup error, exit code 1 |
| Ctrl+C while the key is held | gate opened, pending texts typed, formatter closed as before |

## Testing

`tests/test_hotkey.py` (stdlib `unittest`, fake `read_pressed`): bit decoding; press and release
reported once each, no repeats; a key down at the first poll; a read error reported as a
release; `stop()`.

`tests/test_streaming.py`, voice mode, written first against the current code: wake on a partial,
grace period, stop phrase, pause finalize, IDLE when silent, server final types and sends
`start`. Then the fix: a server final followed by the pause finalize types once.

`tests/test_streaming.py`, ptt mode: `press()` sends `start`, goes to DICTATING and opens audio;
`release()` closes audio at once and finalizes after the drain; an empty press types nothing;
wake and stop phrases are dictation; a pause while held finalizes and stays DICTATING; silence
while held stays DICTATING; press during the drain; server final during the drain; late final
ignored; `abort()` types the phrase in progress.

`tests/test_entry.py`: `Typist` with the gate (deferred raw texts typed in order on IDLE;
`__call__` blocks until IDLE; nothing deferred without the gate); the main loop drops audio while
closed and clears the buffer; key events reach `press()` and `release()` and are ignored without
a session; a held key after a reconnect starts a session; startup error in ptt mode without X.

Manual acceptance:

1. Press: the listening mark appears at once; speak; release: the text is typed within 0.5 s
   (raw) or after the LLM time.
2. Hold through two phrases with a pause: both are typed at release, in order.
3. Right Alt keeps working for other applications.
4. Stay idle for 5 minutes, then press. If the server has closed the idle connection, enable
   WebSocket keep-alive in `websockets.connect` (`ping_interval` from the config, 30 s; it is
   read today but not used) and repeat.
5. Voice mode: wake and stop phrases work as before.

## Risks

- The server may close an idle connection, since no audio is sent while idle (acceptance 4).
- Recognition lagging more than 0.5 s behind the speech loses the tail of the phrase;
  `RELEASE_DRAIN_S` is a module constant.
- Right Alt used as AltGr in another application starts a session and sends the microphone for
  as long as it is held.
- A formatted text of a previous session still in flight is typed at the end of the next hold,
  because typing is gated while the key is held.
- When the key is pressed again during the drain, the previous phrase is finalized at once. A
  result of that phrase arriving after the new `start` is treated as dictation of the new
  session and can be typed a second time.

## Out of scope

- Wayland (evdev), audio pre-roll before the press, a minimum hold time, a configurable drain.
- `idle_timeout` is read but not used by the pause logic (one 1.5 s tick in both modes).
- `wyoming-hid.service`.
