# Push-to-Talk Activation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use the subagent-driven-development skill (from brainstorming). Steps use checkbox (`- [ ]`) syntax for tracking.

**Execution Mode:** subagent-driven (set during brainstorming)

**Goal:** Dictate by holding the right Alt: the microphone is sent only while the key is held and the text is typed after the release. Voice activation stays available as a mode.

**Architecture:** A new `hotkey.py` polls the key through Xlib and reports press and release. `StreamingSTT` gets `press()`, `release()` and `abort()` for the `ptt` activation. `Typist` holds typed text back while a session is open. `wyoming-hid.py` sends audio only while the key is held, dispatches key events to the event loop and validates the startup.

**Tech Stack:** Python 3.12.3, asyncio, websockets, python-xlib 0.33, unittest (run through `python3 -m pytest`, pytest 9.0.3), xdotool.

**Repo facts:** `/home/lacitis/CONFIGURATION/TOOLS/wyoming-hid`. The work happens on a new branch `feature/ptt-activation`, created from the current head of `feature/llm-formatting` (the spec is commit `97d7b1f`). No worktree: the repo is small and clean. Spec: `docs/superpowers/specs/2026-11-26-ptt-activation-design.md`.

**Rules for every task:**
- Work in the repo root; run all commands from there.
- TDD is mandatory: write the failing test first, run it and see it fail, implement, run it and see it pass, commit.
- No code comments, no features beyond the task.
- `config.yaml` holds credentials: never read it, print it or modify it, except the explicit step in Task 7. Never print its content.
- Commit only the files listed in the task.
- If a command fails or a test does not behave as the plan says, stop and report instead of improvising.
- The code blocks of this plan were executed task by task in a scratch copy of the repo. The test counts in "Expected" are the observed ones; timings vary.

---

### Task 1: Key monitor

**Files:**
- Create: `hotkey.py`
- Create: `tests/test_hotkey.py`

- [ ] **Step 1: Create the branch**

Run:
```bash
git checkout -b feature/ptt-activation
```
Expected: `Switched to a new branch 'feature/ptt-activation'`

- [ ] **Step 2: Write the failing tests**

Create `tests/test_hotkey.py`:
```python
import threading
import time
import unittest
from unittest.mock import patch

from hotkey import KeyMonitor, KeyMonitorError, is_down


def keymap_with(keycode):
    keymap = [0] * 32
    keymap[keycode // 8] = 1 << (keycode % 8)
    return keymap


class FakeReader:
    def __init__(self, states):
        self.states = list(states)

    def __call__(self):
        if len(self.states) > 1:
            return self.states.pop(0)
        return self.states[0]


def collect_changes(reader, count, timeout=2.0):
    changes = []
    finished = threading.Event()
    monitor = KeyMonitor(read_pressed=reader, poll_interval=0.001)

    def on_change(pressed):
        changes.append(pressed)
        if len(changes) == count:
            monitor.stop()
            finished.set()

    monitor.start(on_change)
    finished.wait(timeout)
    monitor.stop()
    return changes


class FakeDisplay:
    def __init__(self, keycode):
        self.keycode = keycode

    def keysym_to_keycode(self, keysym):
        return self.keycode

    def close(self):
        pass


class TestIsDown(unittest.TestCase):
    def test_reads_the_bit_of_the_keycode(self):
        self.assertTrue(is_down(keymap_with(108), 108))

    def test_other_keycodes_are_up(self):
        self.assertFalse(is_down(keymap_with(108), 107))
        self.assertFalse(is_down([0] * 32, 108))


class TestKeyMonitor(unittest.TestCase):
    def test_press_and_release_are_reported_once(self):
        reader = FakeReader([False, False, True, True, False, False, True, False])
        self.assertEqual(collect_changes(reader, 3), [True, False, True])

    def test_key_down_at_the_first_poll_is_a_press(self):
        reader = FakeReader([True, True, False])
        self.assertEqual(collect_changes(reader, 2), [True, False])

    def test_unchanged_state_is_not_reported(self):
        self.assertEqual(collect_changes(FakeReader([False]), 1, timeout=0.1), [])

    def test_read_error_reports_release_and_stops(self):
        release = threading.Event()
        entered = threading.Event()
        calls = []
        changes = []

        def reader():
            calls.append(1)
            if len(calls) == 1:
                return True
            entered.set()
            release.wait(2)
            raise OSError("connection lost")

        monitor = KeyMonitor(read_pressed=reader, poll_interval=0.001)
        monitor.start(changes.append)
        self.assertTrue(entered.wait(2))
        release.set()
        monitor.stop()
        self.assertEqual(changes, [True, False])
        self.assertFalse(monitor.pressed)

    def test_stop_ends_polling(self):
        reader = FakeReader([False])
        changes = []
        monitor = KeyMonitor(read_pressed=reader, poll_interval=0.001)
        monitor.start(changes.append)
        monitor.stop()
        reader.states = [True]
        time.sleep(0.05)
        self.assertEqual(changes, [])


class TestStartValidation(unittest.TestCase):
    def test_display_error_is_reported(self):
        with patch("Xlib.display.Display", side_effect=Exception("no display")):
            with self.assertRaisesRegex(KeyMonitorError, "cannot open the X display"):
                KeyMonitor("Alt_R").start(lambda pressed: None)

    def test_unknown_keysym_is_reported(self):
        display = FakeDisplay(108)
        with patch("Xlib.display.Display", return_value=display), patch(
            "Xlib.XK.string_to_keysym", return_value=0
        ):
            with self.assertRaisesRegex(KeyMonitorError, "unknown keysym"):
                KeyMonitor("Nope").start(lambda pressed: None)

    def test_missing_keycode_is_reported(self):
        display = FakeDisplay(0)
        with patch("Xlib.display.Display", return_value=display), patch(
            "Xlib.XK.string_to_keysym", return_value=0xFFEA
        ):
            with self.assertRaisesRegex(KeyMonitorError, "no keycode is mapped"):
                KeyMonitor("Alt_R").start(lambda pressed: None)


if __name__ == "__main__":
    unittest.main()
```

Run: `python3 -m pytest tests/test_hotkey.py -q`
Expected: `1 error`, the last line contains `ModuleNotFoundError: No module named 'hotkey'`

- [ ] **Step 3: Write the monitor**

Create `hotkey.py`:
```python
#!/usr/bin/env python3
"""Poll a key through Xlib and report its press and release."""

import logging
import threading

log = logging.getLogger("wyoming-hid")


class KeyMonitorError(Exception):
    pass


def is_down(keymap, keycode: int) -> bool:
    return bool(keymap[keycode // 8] & (1 << (keycode % 8)))


def _open_xlib_reader(keycode: int):
    from Xlib import display

    d = display.Display()

    def read_pressed() -> bool:
        return is_down(d.query_keymap(), keycode)

    return read_pressed


class KeyMonitor:
    def __init__(self, keysym: str = "Alt_R", poll_interval: float = 0.02, read_pressed=None):
        self.keysym = keysym
        self.poll_interval = poll_interval
        self.pressed = False
        self._read_pressed = read_pressed
        self._keycode = 0
        self._stop = threading.Event()
        self._thread = None
        self._on_change = None

    def start(self, on_change):
        self._on_change = on_change
        if self._read_pressed is None:
            self._keycode = self._validate()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)

    def _validate(self) -> int:
        try:
            from Xlib import XK, display
        except ImportError as e:
            raise KeyMonitorError("python-xlib is not installed") from e

        try:
            d = display.Display()
        except Exception as e:
            raise KeyMonitorError(f"cannot open the X display: {e}") from e
        try:
            keysym = XK.string_to_keysym(self.keysym)
            if not keysym:
                raise KeyMonitorError(f"unknown keysym '{self.keysym}'")
            keycode = d.keysym_to_keycode(keysym)
            if not keycode:
                raise KeyMonitorError(f"no keycode is mapped to '{self.keysym}'")
            return keycode
        finally:
            d.close()

    def _run(self):
        try:
            if self._read_pressed is None:
                self._read_pressed = _open_xlib_reader(self._keycode)
            self._poll()
        except Exception as e:
            log.error("Key monitor stopped: %s", e)
            if self.pressed:
                self.pressed = False
                self._on_change(False)

    def _poll(self):
        while not self._stop.is_set():
            self._poll_once()
            self._stop.wait(self.poll_interval)

    def _poll_once(self):
        pressed = self._read_pressed()
        if pressed != self.pressed:
            self.pressed = pressed
            self._on_change(pressed)
```

Run: `python3 -m pytest tests/test_hotkey.py -q`
Expected: `10 passed`

- [ ] **Step 4: Check the monitor against the real X display**

Run:
```bash
python3 -c "
import time
from hotkey import KeyMonitor
monitor = KeyMonitor('Alt_R')
monitor.start(lambda pressed: print('pressed' if pressed else 'released'))
time.sleep(0.3)
monitor.stop()
print('keycode', monitor._keycode)
"
```
Expected: `keycode 108`, no error line. (`pressed` or `released` lines are fine too: they mean the key was used during the check.)

- [ ] **Step 5: Run everything**

Run: `python3 -m pytest tests -q`
Expected: `100 passed, 1 warning, 16 subtests passed`

- [ ] **Step 6: Commit**

```bash
git add hotkey.py tests/test_hotkey.py
git commit -m "feat: poll the push-to-talk key through Xlib"
```

Added during execution: the code quality review required four guard tests, committed as
`7f62d34 test: pin the key monitor guards` on top of this task. They pin that the error path
logs `Key monitor stopped`, that the polling thread is a daemon, that a missing python-xlib
raises `KeyMonitorError("python-xlib is not installed")` and that `hotkey` imports at module
level without python-xlib. The full-suite counts in the tasks below include those four tests.

---

### Task 2: Voice mode pinned with tests, double typing fixed

The ptt mode reuses the pause finalize of the voice mode. That path has a bug: after a server final it types the pending partial a second time. Pin the current voice behavior first, then fix the bug.

**Files:**
- Modify: `tests/test_streaming.py` (whole file)
- Modify: `streaming.py:28-46` (`__init__`), `streaming.py:75` (`result_reader`), `streaming.py:197-236` (`_handle_final`)

- [ ] **Step 1: Write the characterization tests**

Replace the whole content of `tests/test_streaming.py` with:
```python
import asyncio
import unittest

from streaming import State, StreamingSTT


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        await asyncio.sleep(3600)


def make_stt(partials=None, finals=None, states=None, activation=None):
    ptt = activation == "ptt"
    options = {"activation": activation} if activation else {}
    return StreamingSTT(
        FakeWS(),
        wake_phrase="" if ptt else "голосовой ввод",
        stop_phrase="" if ptt else "стоп ввод",
        on_partial=partials.append if partials is not None else None,
        on_final=finals.append if finals is not None else None,
        on_state_change=(lambda old, new: states.append(new)) if states is not None else None,
        **options,
    )


async def run_idle_ticks(stt, seconds=0.1):
    stt.recv_timeout = 0.01
    task = asyncio.create_task(stt.result_reader())
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class TestDeferOverlayHide(unittest.IsolatedAsyncioTestCase):
    async def test_final_hides_overlay_by_default(self):
        partials = []
        stt = StreamingSTT(FakeWS(), wake_phrase="голосовой ввод", stop_phrase="", on_partial=partials.append)
        stt.state = State.DICTATING
        stt._last_partial_text = "привет"
        await stt._finalize_utterance()
        self.assertEqual(partials, [""])

    async def test_final_keeps_overlay_with_defer_flag(self):
        partials = []
        finals = []
        stt = StreamingSTT(
            FakeWS(),
            wake_phrase="голосовой ввод",
            stop_phrase="",
            on_partial=partials.append,
            on_final=finals.append,
            defer_overlay_hide=True,
        )
        stt.state = State.DICTATING
        stt._last_partial_text = "привет"
        await stt._finalize_utterance()
        stt._last_partial_text = "как дела"
        await stt._handle_final("как дела")
        self.assertEqual(finals, ["привет", " как дела"])
        self.assertEqual(partials, [])


class TestVoiceMode(unittest.IsolatedAsyncioTestCase):
    async def test_wake_phrase_starts_dictation(self):
        partials = []
        finals = []
        stt = make_stt(partials, finals)
        await stt._handle_partial("скажи голосовой ввод")
        self.assertEqual(stt.state, State.DICTATING)
        self.assertEqual(partials, ["🎤 ..."])
        self.assertEqual(finals, [])

    async def test_wake_phrase_across_two_partials(self):
        stt = make_stt()
        await stt._handle_partial("голосовой")
        await stt._handle_partial("ввод")
        self.assertEqual(stt.state, State.DICTATING)

    async def test_partial_without_wake_phrase_is_ignored(self):
        partials = []
        stt = make_stt(partials)
        await stt._handle_partial("привет")
        self.assertEqual(stt.state, State.IDLE)
        self.assertEqual(partials, [])

    async def test_wake_phrase_in_final_starts_dictation(self):
        states = []
        stt = make_stt(states=states)
        await stt._handle_final("голосовой ввод")
        self.assertEqual(states, [State.DICTATING])

    async def test_grace_period_shows_partial_without_storing_it(self):
        partials = []
        finals = []
        stt = make_stt(partials, finals)
        await stt._handle_partial("голосовой ввод")
        await stt._handle_partial("привет")
        self.assertEqual(partials, ["🎤 ...", "🎤 привет"])
        await stt._finalize_utterance()
        self.assertEqual(finals, [])

    async def test_wake_remnant_is_skipped_after_grace(self):
        partials = []
        finals = []
        stt = make_stt(partials, finals)
        await stt._handle_partial("голосовой ввод")
        stt._wake_time -= 10
        await stt._handle_partial("голосовой ввод привет")
        self.assertEqual(partials, ["🎤 ..."])
        await stt._finalize_utterance()
        self.assertEqual(finals, [])

    async def test_speech_after_grace_is_finalized(self):
        partials = []
        finals = []
        stt = make_stt(partials, finals)
        await stt._handle_partial("голосовой ввод")
        stt._wake_time -= 10
        await stt._handle_partial("привет")
        await stt._finalize_utterance()
        self.assertEqual(partials, ["🎤 ...", "привет", ""])
        self.assertEqual(finals, ["привет"])

    async def test_second_utterance_gets_a_leading_space(self):
        finals = []
        stt = make_stt(finals=finals)
        await stt._handle_partial("голосовой ввод")
        stt._wake_time -= 10
        await stt._handle_partial("привет")
        await stt._finalize_utterance()
        await stt._handle_partial("как дела")
        await stt._finalize_utterance()
        self.assertEqual(finals, ["привет", " как дела"])

    async def test_stop_phrase_types_the_phrase_and_returns_to_idle(self):
        finals = []
        states = []
        stt = make_stt(finals=finals, states=states)
        await stt._handle_partial("голосовой ввод")
        stt._wake_time -= 10
        await stt._handle_partial("привет")
        await stt._handle_partial("стоп ввод")
        self.assertEqual(states, [State.DICTATING, State.IDLE])
        self.assertEqual(finals, ["привет"])

    async def test_server_final_types_and_restarts_the_session(self):
        finals = []
        stt = make_stt(finals=finals)
        stt.state = State.DICTATING
        await stt._handle_final("привет")
        self.assertEqual(finals, ["привет"])
        self.assertEqual(stt.ws.sent, ['{"type": "start"}'])

    async def test_pause_types_the_phrase_and_silence_returns_to_idle(self):
        finals = []
        states = []
        stt = make_stt(finals=finals, states=states)
        await stt._handle_partial("голосовой ввод")
        stt._wake_time -= 10
        await stt._handle_partial("привет")
        await run_idle_ticks(stt)
        self.assertEqual(finals, ["привет"])
        self.assertEqual(states, [State.DICTATING, State.IDLE])

    async def test_server_final_followed_by_pause_types_once(self):
        finals = []
        stt = make_stt(finals=finals)
        stt.state = State.DICTATING
        await stt._handle_partial("привет")
        await stt._handle_final("привет")
        await run_idle_ticks(stt)
        self.assertEqual(finals, ["привет"])

    async def test_finalize_after_server_final_types_nothing(self):
        finals = []
        stt = make_stt(finals=finals)
        stt.state = State.DICTATING
        await stt._handle_partial("привет")
        await stt._handle_final("привет")
        await stt._finalize_utterance()
        self.assertEqual(finals, ["привет"])


if __name__ == "__main__":
    unittest.main()
```

Run: `python3 -m pytest tests/test_streaming.py -q -k "TestVoiceMode and not pause_types and not followed_by_pause and not finalize_after_server_final"`
Expected: `10 passed, 5 deselected`

These ten tests describe the current behavior and pass on the current code. Do not change the code to make any of them pass.

- [ ] **Step 2: See the bug**

Run: `python3 -m pytest tests/test_streaming.py -q -k "finalize_after_server_final"`
Expected: `1 failed, 14 deselected`, the assertion shows `['привет', ' привет'] != ['привет']`

- [ ] **Step 3: Make the idle tick testable**

In `streaming.py`, in `__init__`, add one line after `self._idle_counter = 0`:
```python
        self._idle_counter = 0
        self.recv_timeout = 1.5
        self._has_typed = False
```

In `result_reader`, replace `timeout=1.5` with the attribute:
```python
                    raw = await asyncio.wait_for(self.ws.recv(), timeout=self.recv_timeout)
```

Run: `python3 -m pytest tests/test_streaming.py -q -k "silence_returns_to_idle"`
Expected: `1 passed, 14 deselected`

Run: `python3 -m pytest tests/test_streaming.py -q -k "followed_by_pause or finalize_after_server_final"`
Expected: `2 failed, 13 deselected`. `test_server_final_followed_by_pause_types_once` is the bug seen through the real idle tick.

- [ ] **Step 4: Fix the bug**

In `streaming.py`, replace the whole `_handle_final` method with:
```python
    async def _handle_final(self, text: str):
        norm = self._normalize(text)

        if self.state == State.IDLE:
            if self.wake_norm in norm:
                self._set_state(State.DICTATING)
                self._idle_counter = 0
                self._has_typed = False
                self._dictated_texts.clear()
            return

        if self.state == State.DICTATING:
            self._idle_counter = 0

            if self.stop_norm and self.stop_norm in norm:
                self._set_state(State.IDLE)
                self._dictated_texts.clear()
                self._recent_partials.clear()
                return

            if self._is_wake_remnant(text):
                return

            if norm in self._dictated_texts:
                return

            self._dictated_texts.add(norm)

            typed_text = text
            if self._has_typed:
                typed_text = " " + typed_text
            if self._on_final:
                self._on_final(typed_text)
            self._has_typed = True
            self._last_partial_text = ""
            self._last_partial_norm = ""

            if self._on_partial and not self._defer_overlay_hide:
                self._on_partial("")

            log.info("Final (from server): '%s'", text)
            await self.ws.send(json.dumps({"type": "start"}))
```
The change is the two lines after `self._has_typed = True`.

- [ ] **Step 5: Run everything**

Run: `python3 -m pytest tests -q`
Expected: `117 passed, 1 warning, 16 subtests passed`

- [ ] **Step 6: Commit**

```bash
git add streaming.py tests/test_streaming.py
git commit -m "fix: stop typing a server final twice on the next pause"
```

---

### Task 3: PTT session control in the state machine

**Files:**
- Modify: `tests/test_streaming.py` (add a class)
- Modify: `streaming.py` (whole file)

- [ ] **Step 1: Write the failing tests**

In `tests/test_streaming.py`, add `import time` after `import asyncio`, so the first three lines are:
```python
import asyncio
import time
import unittest
```

Append this class before the `if __name__ == "__main__":` block:
```python
class TestPushToTalk(unittest.IsolatedAsyncioTestCase):
    async def wait_for_idle(self, stt, timeout=2.0):
        deadline = time.monotonic() + timeout
        while stt.state == State.DICTATING and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        self.assertEqual(stt.state, State.IDLE)

    async def test_press_starts_session_and_opens_audio(self):
        stt = make_stt(activation="ptt")
        self.assertFalse(stt.accepts_audio)
        await stt.press()
        self.assertEqual(stt.ws.sent, ['{"type": "start"}'])
        self.assertEqual(stt.state, State.DICTATING)
        self.assertTrue(stt.accepts_audio)

    async def test_release_closes_audio_at_once_and_finalizes_after_the_drain(self):
        finals = []
        states = []
        stt = make_stt(finals=finals, states=states, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await stt.release(drain=0.05)
        self.assertFalse(stt.accepts_audio)
        self.assertEqual(finals, [])
        self.assertEqual(stt.state, State.DICTATING)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["привет"])
        self.assertEqual(states, [State.DICTATING, State.IDLE])

    async def test_empty_press_types_nothing(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, [])

    async def test_wake_and_stop_phrases_are_dictation(self):
        partials = []
        finals = []
        stt = make_stt(partials, finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("голосовой")
        await stt._handle_partial("голосовой ввод")
        await stt._handle_partial("стоп ввод")
        self.assertEqual(stt.state, State.DICTATING)
        self.assertEqual(partials, ["голосовой", "голосовой ввод", "стоп ввод"])
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["стоп ввод"])

    async def test_partial_arriving_in_idle_is_ignored(self):
        partials = []
        stt = make_stt(partials, activation="ptt")
        await stt._handle_partial("привет")
        self.assertEqual(stt.state, State.IDLE)
        self.assertEqual(partials, [])

    async def test_pause_while_held_finalizes_and_keeps_the_session(self):
        finals = []
        states = []
        stt = make_stt(finals=finals, states=states, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await run_idle_ticks(stt)
        self.assertEqual(finals, ["привет"])
        self.assertEqual(states, [State.DICTATING])
        self.assertTrue(stt.accepts_audio)

    async def test_silence_while_held_keeps_the_session(self):
        states = []
        stt = make_stt(states=states, activation="ptt")
        await stt.press()
        await run_idle_ticks(stt)
        self.assertEqual(states, [State.DICTATING])
        self.assertTrue(stt.accepts_audio)

    async def test_press_during_drain_finalizes_the_previous_phrase(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("первая")
        await stt.release(drain=0.05)
        await stt.press()
        self.assertEqual(finals, ["первая"])
        self.assertEqual(stt.state, State.DICTATING)
        self.assertTrue(stt.accepts_audio)
        await stt._handle_partial("вторая")
        await asyncio.sleep(0.1)
        self.assertEqual(stt.state, State.DICTATING)
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["первая", "вторая"])
        self.assertEqual(stt.ws.sent, ['{"type": "start"}', '{"type": "start"}'])

    async def test_server_final_during_drain_types_once(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await stt.release(drain=0.05)
        await stt._handle_final("привет")
        self.assertEqual(finals, ["привет"])
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["привет"])

    async def test_late_final_after_idle_is_ignored(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        await stt._handle_final("привет")
        self.assertEqual(finals, ["привет"])
        self.assertEqual(stt.ws.sent, ['{"type": "start"}'])

    async def test_partial_already_typed_is_skipped(self):
        partials = []
        finals = []
        stt = make_stt(partials, finals, activation="ptt")
        await stt.press()
        await stt._handle_final("привет")
        await stt._handle_partial("привет")
        self.assertEqual(partials, [""])
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["привет"])

    async def test_abort_types_the_phrase_in_progress(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await stt.abort()
        self.assertEqual(finals, ["привет"])
        self.assertEqual(stt.state, State.IDLE)
        self.assertFalse(stt.accepts_audio)
```

Also carry over three review-driven additions to the existing voice-mode tests (they were
verified against both the pre-rewrite and the rewritten `streaming.py`):

1. In `TestVoiceMode`, replace `test_stop_phrase_types_the_phrase_and_returns_to_idle` with:
```python
    async def test_stop_phrase_types_the_phrase_and_returns_to_idle(self):
        partials = []
        finals = []
        states = []
        stt = make_stt(partials, finals=finals, states=states)
        await stt._handle_partial("голосовой ввод")
        stt._wake_time -= 10
        await stt._handle_partial("привет")
        await stt._handle_partial("стоп ввод")
        self.assertEqual(states, [State.DICTATING, State.IDLE])
        self.assertEqual(partials, ["🎤 ...", "привет", ""])
        self.assertEqual(finals, ["привет"])
```

2. Append to `TestVoiceMode`:
```python
    async def test_result_reader_dispatches_partial_and_final(self):
        partials = []
        finals = []
        stt = make_stt(partials=partials, finals=finals)
        stt.recv_timeout = 0.05
        stt.state = State.DICTATING
        messages = [
            '{"not json at all',
            '{"type": "partial"}',
            '{"type": "partial", "text": "при"}',
            '{"type": "transcript", "text": "при"}',
            '{"type": "transcript", "text": "привет", "is_final": false}',
            '{"type": "transcript", "text": "привет"}',
            '{"type": "transcript", "text": "привет", "is_final": true}',
        ]

        class ScriptedWS:
            def __init__(self):
                self.sent = []
                self.index = 0

            async def send(self, data):
                self.sent.append(data)

            async def recv(self):
                if self.index < len(messages):
                    message = messages[self.index]
                    self.index += 1
                    return message
                await asyncio.sleep(3600)

        stt.ws = ScriptedWS()
        task = asyncio.create_task(stt.result_reader())
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self.assertEqual(partials, ["при", "", "привет", ""])
        self.assertEqual(finals, ["при", " привет"])
        self.assertEqual(stt.ws.sent, ['{"type": "start"}', '{"type": "start"}'])
```

3. Append to `TestVoiceMode`. This pins the deliberate behavior chosen in the Task 2 review:
a server final shorter than the pending partial types the final and drops the remainder
instead of re-typing the stale partial.
```python
    async def test_shorter_server_final_drops_the_pending_remainder(self):
        finals = []
        stt = make_stt(finals=finals)
        stt.state = State.DICTATING
        await stt._handle_partial("привет мир как")
        await stt._handle_final("привет")
        self.assertEqual(finals, ["привет"])
        await run_idle_ticks(stt)
        self.assertEqual(finals, ["привет"])
        self.assertEqual(stt.state, State.IDLE)
```

Run: `python3 -m pytest tests/test_streaming.py -q -k TestPushToTalk`
Expected: `12 failed, 17 deselected`, the errors mention `unexpected keyword argument 'activation'`

- [ ] **Step 2: Implement the ptt mode**

Replace the whole content of `streaming.py` with:
```python
#!/usr/bin/env python3
"""Wyoming streaming STT protocol handler with state machine."""

import asyncio
import json
import logging
import time
from enum import Enum, auto
from typing import Optional

log = logging.getLogger("wyoming-hid")

RELEASE_DRAIN_S = 0.5


class State(Enum):
    IDLE = auto()
    DICTATING = auto()


def log_task_exception(task) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error("Task failed: %s", e)


class StreamingSTT:
    def __init__(
        self,
        ws,
        wake_phrase: str,
        stop_phrase: str,
        on_partial=None,
        on_final=None,
        on_state_change=None,
        defer_overlay_hide: bool = False,
        activation: str = "voice",
    ):
        self.ws = ws
        self.wake_norm = self._normalize(wake_phrase)
        self.wake_words = set(self.wake_norm.split())
        self.stop_norm = self._normalize(stop_phrase) if stop_phrase else None
        self.activation = activation
        self.state = State.IDLE
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_state_change = on_state_change
        self._defer_overlay_hide = defer_overlay_hide
        self._idle_counter = 0
        self.recv_timeout = 1.5
        self._has_typed = False
        self._running = True
        self._recent_partials = []
        self._max_partials = 5
        self._last_partial_text = ""
        self._last_partial_norm = ""
        self._dictated_texts = set()
        self._wake_time = 0
        self._held = False
        self._release_task: Optional[asyncio.Task] = None

    @property
    def accepts_audio(self) -> bool:
        return self.activation != "ptt" or (self._held and self.state == State.DICTATING)

    @staticmethod
    def _normalize(text: str) -> str:
        return text.lower().replace("ё", "е").strip()

    def _is_wake_remnant(self, text: str) -> bool:
        words = set(text.split())
        return bool(words & self.wake_words) or self.wake_norm in text

    def _set_state(self, new_state: State):
        if self.state != new_state:
            old = self.state
            self.state = new_state
            log.info("State: %s -> %s", old.name, new_state.name)
            if self._on_state_change:
                self._on_state_change(old, new_state)

    async def send_audio(self, chunk: bytes):
        await self.ws.send(chunk)

    async def start_session(self):
        await self.ws.send(json.dumps({"type": "start"}))

    async def press(self):
        self._cancel_release()
        if self.state == State.DICTATING:
            await self._end_session()
        await self.ws.send(json.dumps({"type": "start"}))
        self._begin_session()

    async def release(self, drain: float = RELEASE_DRAIN_S):
        if self.state != State.DICTATING:
            return
        self._held = False
        self._release_task = asyncio.create_task(self._drain_and_end(drain))
        self._release_task.add_done_callback(log_task_exception)

    async def abort(self):
        self._cancel_release()
        if self.state == State.DICTATING:
            await self._end_session()

    def _cancel_release(self):
        if self._release_task is not None:
            self._release_task.cancel()
            self._release_task = None

    async def _drain_and_end(self, drain: float):
        await asyncio.sleep(drain)
        await self._end_session()

    def _begin_session(self):
        self._idle_counter = 0
        self._has_typed = False
        self._last_partial_text = ""
        self._last_partial_norm = ""
        self._dictated_texts.clear()
        self._recent_partials.clear()
        self._held = True
        self._set_state(State.DICTATING)

    async def _end_session(self):
        if self.state != State.DICTATING:
            return
        self._held = False
        await self._finalize_utterance()
        self._dictated_texts.clear()
        self._set_state(State.IDLE)

    async def result_reader(self, idle_timeout_chunks: int = 6):
        finalize_chunks = 1
        try:
            while self._running:
                try:
                    raw = await asyncio.wait_for(self.ws.recv(), timeout=self.recv_timeout)
                except asyncio.TimeoutError:
                    if self.state == State.DICTATING:
                        self._idle_counter += 1
                        if self._idle_counter >= finalize_chunks:
                            in_grace = (
                                self.activation != "ptt"
                                and time.monotonic() - self._wake_time < 3.0
                            )
                            if self._last_partial_text and not in_grace:
                                await self._finalize_utterance()
                            elif not self._last_partial_text and self.activation != "ptt":
                                self._set_state(State.IDLE)
                                self._dictated_texts.clear()
                            self._idle_counter = 0
                    continue

                try:
                    result = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                msg_type = result.get("type", "")
                text = result.get("text", "").strip()
                if not text:
                    continue

                if msg_type == "partial":
                    await self._handle_partial(text)
                elif msg_type == "transcript":
                    is_final = result.get("is_final", True)
                    if not is_final:
                        await self._handle_partial(text)
                    else:
                        await self._handle_final(text)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error("result_reader error: %s", e)

    async def _handle_partial(self, text: str):
        norm = self._normalize(text)
        ptt = self.activation == "ptt"

        self._recent_partials.append(norm)
        if len(self._recent_partials) > self._max_partials:
            self._recent_partials.pop(0)
        combined = " ".join(self._recent_partials)

        if self.state == State.IDLE:
            if ptt:
                log.debug("Ignored partial in idle: '%s'", text)
                return
            if self.wake_norm in norm or self.wake_norm in combined:
                self._set_state(State.DICTATING)
                self._idle_counter = 0
                self._has_typed = False
                self._last_partial_text = ""
                self._last_partial_norm = ""
                self._dictated_texts.clear()
                self._recent_partials.clear()
                self._wake_time = time.monotonic()
                log.info("Wake detected: '%s' (combined: '%s')", text, combined)
                if self._on_partial:
                    self._on_partial("🎤 ...")
                return
            else:
                log.debug("Ignored partial: '%s'", text)
                return

        if self.state == State.DICTATING:
            if norm == self._last_partial_norm:
                return

            self._idle_counter = 0

            if not ptt:
                if self.stop_norm and (self.stop_norm in norm or self.stop_norm in combined):
                    if self._last_partial_text and not self._is_wake_remnant(self._last_partial_text):
                        await self._finalize_utterance()
                    self._set_state(State.IDLE)
                    self._dictated_texts.clear()
                    self._recent_partials.clear()
                    return

                in_grace = time.monotonic() - self._wake_time < 3.0
                if in_grace:
                    if self._on_partial:
                        self._on_partial("🎤 " + text)
                    return

                if self._is_wake_remnant(text):
                    log.debug("Skipping wake remnant: '%s'", text)
                    return

            if norm in self._dictated_texts:
                log.debug("Skipping already typed: '%s'", text)
                return

            self._last_partial_text = text
            self._last_partial_norm = norm

            if self._on_partial:
                self._on_partial(text)

    async def _finalize_utterance(self):
        if not self._last_partial_text:
            return
        if self.activation != "ptt" and self._is_wake_remnant(self._last_partial_text):
            self._last_partial_text = ""
            return

        text = self._last_partial_text
        self._dictated_texts.add(self._last_partial_norm)
        self._last_partial_text = ""
        self._last_partial_norm = ""

        typed_text = text
        if self._has_typed:
            typed_text = " " + typed_text
        if self._on_final:
            self._on_final(typed_text)
        self._has_typed = True

        if self._on_partial and not self._defer_overlay_hide:
            self._on_partial("")

        log.info("Finalized: '%s'", text)

    async def _handle_final(self, text: str):
        norm = self._normalize(text)
        ptt = self.activation == "ptt"

        if self.state == State.IDLE:
            if not ptt and self.wake_norm in norm:
                self._set_state(State.DICTATING)
                self._idle_counter = 0
                self._has_typed = False
                self._dictated_texts.clear()
            return

        if self.state == State.DICTATING:
            self._idle_counter = 0

            if not ptt:
                if self.stop_norm and self.stop_norm in norm:
                    self._set_state(State.IDLE)
                    self._dictated_texts.clear()
                    self._recent_partials.clear()
                    return

                if self._is_wake_remnant(text):
                    return

            if norm in self._dictated_texts:
                return

            self._dictated_texts.add(norm)

            typed_text = text
            if self._has_typed:
                typed_text = " " + typed_text
            if self._on_final:
                self._on_final(typed_text)
            self._has_typed = True
            self._last_partial_text = ""
            self._last_partial_norm = ""

            if self._on_partial and not self._defer_overlay_hide:
                self._on_partial("")

            log.info("Final (from server): '%s'", text)
            await self.ws.send(json.dumps({"type": "start"}))

    def stop(self):
        self._running = False
```

Run: `python3 -m pytest tests/test_streaming.py -q`
Expected: `29 passed`

- [ ] **Step 3: Run everything**

Run: `python3 -m pytest tests -q`
Expected: `131 passed, 1 warning, 16 subtests passed`

- [ ] **Step 4: Commit**

```bash
git add streaming.py tests/test_streaming.py
git commit -m "feat: open and close dictation sessions from a held key"
```

Added during execution: the code quality review approved the task and asked for two follow-ups,
committed as `7fda3ba fix: cancel a superseded release drain, log task tracebacks`:
`release()` now cancels a superseded drain first (pinned by
`test_second_release_replaces_the_pending_drain`) and `log_task_exception` logs with
`exc_info=True`. The review also found a release-during-press race; its fix (serializing key
tasks) is part of Task 5 below. Full-suite counts below include both follow-ups.

---

### Task 4: Typist holds text back while a session is open

While the key is held, xdotool must not run: with `--clearmodifiers` it would release the held Alt, type, and press it back even if the user let it go in the meantime, which leaves the key stuck down. Raw texts finalized during a session are typed after the IDLE transition, in order.

**Files:**
- Modify: `tests/test_entry.py` (add a class and an import)
- Modify: `wyoming-hid.py:93-148` (`Typist`)

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`, add `import threading` after `import sys`:
```python
import sys
import threading
import time
```

Append this class at the end of the file:
```python
class TestTypistGate(unittest.IsolatedAsyncioTestCase):
    def make(self, gate):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay, gate_while_listening=gate)
        return module, overlay, typing

    def typed(self, run):
        return [call.args[0] for call in run.call_args_list]

    async def test_raw_text_is_typed_after_idle_in_order(self):
        module, overlay, typing = self.make(True)
        with patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("привет")
            typing.on_final(" как дела")
            run.assert_not_called()
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(self.typed(run), [
            ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", "привет"],
            ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", " как дела"],
        ])
        self.assertEqual(overlay.calls[-1], ("hide",))

    async def test_raw_text_is_typed_at_once_without_the_gate(self):
        module, overlay, typing = self.make(False)
        with patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("привет")
        self.assertEqual(len(self.typed(run)), 1)

    async def test_formatted_text_waits_for_idle(self):
        module, overlay, typing = self.make(True)
        worker = threading.Thread(target=lambda: typing("Привет."))
        with patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            worker.start()
            await asyncio.sleep(0.05)
            run.assert_not_called()
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
            worker.join(2)
        self.assertEqual(len(self.typed(run)), 1)
        self.assertFalse(worker.is_alive())

    async def test_open_gate_types_deferred_text(self):
        module, overlay, typing = self.make(True)
        with patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("привет")
            typing.open_gate()
        self.assertEqual(len(self.typed(run)), 1)
```

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: `4 failed, 10 passed`. The four `TestTypistGate` tests fail with `TypeError` or `AttributeError`.

- [ ] **Step 2: Implement the gate**

In `wyoming-hid.py`, replace the whole `Typist` class (from `class Typist:` up to the line before `async def run_streaming(`) with:
```python
class Typist:
    LISTENING_MARK = "🎤 ..."

    def __init__(self, method: str, overlay, gate_while_listening: bool = False):
        self.method = method
        self.overlay = overlay
        self.gate_while_listening = gate_while_listening
        self.formatter = None
        self.live_partial = False
        self.listening = False
        self._gate = threading.Event()
        self._gate.set()
        self._deferred: list[str] = []

    def on_partial(self, text: str):
        if text and not text.startswith("🎤"):
            self.live_partial = True
        elif not text:
            self.live_partial = False
        if self.overlay:
            if text:
                self.overlay.update(text)
                self.overlay.show(text)
            else:
                self.overlay.hide()

    def on_final(self, text: str):
        self.live_partial = False
        self.listening = False
        if self.formatter:
            self.formatter.submit(text)
        elif not self._gate.is_set():
            self._deferred.append(text)
        else:
            self(text)

    def on_state_change(self, old: State, new_state: State):
        if new_state == State.DICTATING:
            self.listening = True
            if self.gate_while_listening:
                self._gate.clear()
        elif new_state == State.IDLE:
            self.listening = False
            self.live_partial = False
        if self.overlay and new_state == State.DICTATING:
            self.overlay.show(self.LISTENING_MARK)
        if new_state == State.IDLE:
            self.open_gate()
        if self.formatter and new_state == State.DICTATING:
            self.formatter.reset()

    def open_gate(self):
        self._gate.set()
        deferred, self._deferred = self._deferred, []
        for text in deferred:
            self(text)
        self.hide_if_idle()

    def hide_if_idle(self):
        if (
            self.overlay
            and not self.listening
            and not self.live_partial
            and (self.formatter is None or self.formatter.pending_count == 0)
        ):
            self.overlay.hide()

    def __call__(self, text: str):
        self._gate.wait()
        type_text(text, self.method)
        self.hide_if_idle()
```

- [ ] **Step 3: Run everything**

Run: `python3 -m pytest tests -q`
Expected: `136 passed, 1 warning, 16 subtests passed`

- [ ] **Step 4: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: type the texts of a held session after the release"
```

---

### Task 5: Key dispatch and audio gating

**Files:**
- Modify: `tests/test_entry.py` (remove one test, add imports and classes)
- Modify: `wyoming-hid.py` (import line, new `KeyDispatcher`, `run_streaming`)

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`:

1. Add `import contextlib` after `import asyncio` and `import websockets` with the `State`
   import after `from unittest.mock import patch`:
```python
import asyncio
import contextlib
import importlib.util
```
and later in the import section:
```python
from unittest.mock import patch

import websockets
from streaming import State
```

2. Delete the whole method `test_shutdown_types_pending_and_closes_formatter` from `TestTypist` (from its `async def` line up to the line before `class TestTypistGate`). Keep exactly one blank line between the two classes. The test moves to `TestRunStreaming` below, rewritten for the new behavior.

3. Append this block before the `if __name__ == "__main__":` block:
```python
class TestKeyDispatcher(unittest.IsolatedAsyncioTestCase):
    async def wait_until(self, condition):
        for _ in range(300):
            if condition():
                return
            await asyncio.sleep(0.01)

    async def test_key_events_reach_the_session_in_order(self):
        module = load_entry_module()
        calls = []

        class FakeSession:
            async def press(self):
                calls.append("press")

            async def release(self):
                calls.append("release")

        dispatcher = module.KeyDispatcher()
        dispatcher.loop = asyncio.get_running_loop()
        dispatcher.stt = FakeSession()
        dispatcher.on_change(True)
        dispatcher.on_change(False)
        await self.wait_until(lambda: len(calls) == 2)
        self.assertEqual(calls, ["press", "release"])

    async def test_release_waits_for_the_in_flight_press(self):
        module = load_entry_module()
        calls = []
        release_gate = threading.Event()

        class SlowPressSession:
            async def press(self):
                calls.append("press-start")
                await asyncio.to_thread(release_gate.wait, 2)
                calls.append("press-end")

            async def release(self):
                calls.append("release")

        dispatcher = module.KeyDispatcher()
        dispatcher.loop = asyncio.get_running_loop()
        dispatcher.stt = SlowPressSession()
        dispatcher.on_change(True)
        dispatcher.on_change(False)
        await asyncio.sleep(0.05)
        self.assertEqual(calls, ["press-start"])
        release_gate.set()
        for _ in range(300):
            if calls == ["press-start", "press-end", "release"]:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(calls, ["press-start", "press-end", "release"])

    async def test_key_event_without_a_session_is_ignored(self):
        module = load_entry_module()
        dispatcher = module.KeyDispatcher()
        dispatcher.loop = asyncio.get_running_loop()
        dispatcher.on_change(True)
        await asyncio.sleep(0.02)

    async def test_key_event_before_the_loop_runs_is_ignored(self):
        module = load_entry_module()
        dispatcher = module.KeyDispatcher()
        dispatcher.on_change(True)

    async def test_failing_key_task_is_logged(self):
        module = load_entry_module()

        class FailingSession:
            async def press(self):
                raise ConnectionError("closed")

        with self.assertLogs("wyoming-hid", level="ERROR") as logs:
            dispatcher = module.KeyDispatcher()
            dispatcher.loop = asyncio.get_running_loop()
            dispatcher.stt = FailingSession()
            dispatcher.on_change(True)
            await self.wait_until(lambda: logs.output)
        self.assertIn("closed", logs.output[0])


class FakeStream:
    def read(self, n, exception_on_overflow=False):
        time.sleep(0.005)
        return b"\x00" * n

    def stop_stream(self):
        pass

    def close(self):
        pass


class FakePyAudio:
    def open(self, **kwargs):
        return FakeStream()

    def terminate(self):
        pass


class FakeWSContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


class FakeConnect:
    def __call__(self, url, **kwargs):
        return FakeWSContext()


class FakeStreamingSTT:
    instances = []
    default_accepts = True

    def __init__(
        self, ws, wake_phrase, stop_phrase, on_partial, on_final, on_state_change,
        defer_overlay_hide=False, activation="voice",
    ):
        self.activation = activation
        self.wake_phrase = wake_phrase
        self.stop_phrase = stop_phrase
        self.defer = defer_overlay_hide
        self.accepts_audio = FakeStreamingSTT.default_accepts
        self.starts = 0
        self.presses = 0
        self.aborts = 0
        self.sent = []
        self.on_final = on_final
        self.on_state_change = on_state_change
        self.fail_next_send = False
        self.open = False
        FakeStreamingSTT.instances.append(self)

    async def start_session(self):
        self.starts += 1

    async def press(self):
        self.presses += 1
        self.open = True
        self.on_state_change(State.IDLE, State.DICTATING)

    async def abort(self):
        self.aborts += 1
        if self.open:
            self.open = False
            self.on_state_change(State.DICTATING, State.IDLE)

    async def result_reader(self, idle_timeout_chunks=6):
        await asyncio.sleep(3600)

    async def send_audio(self, data):
        if self.fail_next_send:
            self.fail_next_send = False
            raise websockets.ConnectionClosed(None, None)
        self.sent.append(data)


@contextlib.contextmanager
def fake_entry_io(module):
    fake_pyaudio = SimpleNamespace(PyAudio=FakePyAudio, paInt16=8)
    with patch.object(module, "StreamingSTT", FakeStreamingSTT), patch.object(
        module, "pyaudio", fake_pyaudio
    ), patch.object(module.websockets, "connect", FakeConnect()):
        yield


@contextlib.contextmanager
def restored_signals():
    original = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, original)
        signal.signal(signal.SIGTERM, original_term)


class TestRunStreaming(unittest.IsolatedAsyncioTestCase):
    async def start(self, module, typing=None, **kwargs):
        FakeStreamingSTT.instances = []
        if typing is None:
            typing = module.Typist("xdotool", None)
        task = asyncio.ensure_future(module.run_streaming(
            "ws://x/stt", "", typing, wake_phrase="w", stop_phrase="s",
            idle_timeout=15, **kwargs,
        ))
        for _ in range(300):
            if FakeStreamingSTT.instances:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(FakeStreamingSTT.instances)
        return task, FakeStreamingSTT.instances[0]

    async def stop(self, task):
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        await asyncio.wait_for(task, timeout=10)

    async def test_shutdown_types_pending_and_closes_formatter(self):
        module = load_entry_module()
        events = []
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeFormatter(events)
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(module, typing=typing)
            try:
                self.assertTrue(stt.defer)
                self.assertEqual(stt.starts, 1)
                self.assertEqual(stt.aborts, 0)
            finally:
                await self.stop(task)
        self.assertEqual(events, [("close",)])

    async def test_audio_is_sent_only_while_accepted(self):
        module = load_entry_module()
        self.addCleanup(setattr, FakeStreamingSTT, "default_accepts", True)
        FakeStreamingSTT.default_accepts = False
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(module)
            try:
                await asyncio.sleep(0.1)
                self.assertEqual(stt.sent, [])
                stt.accepts_audio = True
                for _ in range(300):
                    if len(stt.sent) >= 3:
                        break
                    await asyncio.sleep(0.01)
                self.assertGreaterEqual(len(stt.sent), 3)
                stt.accepts_audio = False
                count = len(stt.sent)
                await asyncio.sleep(0.1)
                self.assertEqual(len(stt.sent), count)
            finally:
                await self.stop(task)
        self.assertEqual({len(data) for data in stt.sent}, {3200})

    async def test_held_key_after_connect_starts_a_session(self):
        module = load_entry_module()
        monitor = SimpleNamespace(pressed=True)
        dispatcher = module.KeyDispatcher()
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(
                module, activation="ptt", key_monitor=monitor, key_dispatcher=dispatcher
            )
            try:
                self.assertEqual(stt.presses, 1)
                self.assertEqual(stt.starts, 0)
                self.assertIs(dispatcher.stt, stt)
            finally:
                await self.stop(task)
        self.assertEqual(stt.aborts, 1)
        self.assertIsNone(dispatcher.stt)
        self.assertIsNone(dispatcher.loop)

    async def test_released_key_after_connect_waits_for_a_press(self):
        module = load_entry_module()
        monitor = SimpleNamespace(pressed=False)
        dispatcher = module.KeyDispatcher()
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(
                module, activation="ptt", key_monitor=monitor, key_dispatcher=dispatcher
            )
            try:
                self.assertEqual(stt.presses, 0)
                self.assertEqual(stt.starts, 0)
            finally:
                await self.stop(task)

    async def test_connection_loss_while_held_types_the_deferred_text(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None, gate_while_listening=True)
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(
                module,
                typing=typing,
                activation="ptt",
                key_monitor=SimpleNamespace(pressed=True),
                key_dispatcher=module.KeyDispatcher(),
            )
            try:
                for _ in range(300):
                    if stt.presses == 1:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(stt.presses, 1)
                with patch.object(module.subprocess, "run") as run:
                    stt.on_final("привет")
                    await asyncio.sleep(0.05)
                    self.assertEqual(run.call_args_list, [])
                    stt.fail_next_send = True
                    for _ in range(300):
                        if len(run.call_args_list) == 1:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(run.call_args_list), 1)
                    self.assertIn("привет", run.call_args_list[0].args[0])
            finally:
                await self.stop(task)
        self.assertEqual(stt.aborts, 1)

    async def test_shutdown_while_held_opens_the_gate(self):
        module = load_entry_module()
        events = []
        typing = module.Typist("xdotool", None, gate_while_listening=True)
        typing.formatter = FakeFormatter(events)
        worker = threading.Thread(target=lambda: typing("Застрявший текст"))
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(
                module,
                typing=typing,
                activation="ptt",
                key_monitor=SimpleNamespace(pressed=True),
                key_dispatcher=module.KeyDispatcher(),
            )
            try:
                for _ in range(300):
                    if stt.presses == 1:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(stt.presses, 1)
                with patch.object(module.subprocess, "run") as run:
                    worker.start()
                    await asyncio.sleep(0.05)
                    self.assertEqual(run.call_args_list, [])
                    await self.stop(task)
                    worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["Застрявший текст"])
            finally:
                typing.open_gate()
                worker.join(2)
        self.assertEqual(events, [("reset",), ("close",)])
        self.assertEqual(stt.aborts, 1)
```

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: `10 failed, 15 passed`. The five `TestKeyDispatcher` tests and four `TestRunStreaming` tests fail; `test_shutdown_types_pending_and_closes_formatter` passes.

Also two review-driven additions:

1. Append to `TestTypistGate` (a regression net for repeated holds):
```python
    async def test_gate_closes_again_on_the_next_hold(self):
        module, overlay, typing = self.make(True)
        with patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("первая")
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
            self.assertEqual(len(self.typed(run)), 1)
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("вторая")
            self.assertEqual(len(self.typed(run)), 1)
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(len(self.typed(run)), 2)
```

2. In `wyoming-hid.py`, change `Typist.__call__` so a blocked gate is visible in the log:
```python
    def __call__(self, text: str):
        if not self._gate.is_set():
            log.debug("Typing waits for the session to end: %r", text)
        self._gate.wait()
        type_text(text, self.method)
        self.hide_if_idle()
```

- [ ] **Step 2: Dispatch key events**

In `wyoming-hid.py`, change the import from `streaming`:
```python
from streaming import State, StreamingSTT, log_task_exception
```

Insert this class between the `Typist` class and `run_streaming`:
```python
class KeyDispatcher:
    def __init__(self):
        self.loop = None
        self.stt = None
        self._key_task = None

    def on_change(self, pressed: bool):
        if self.loop is None:
            return
        self.loop.call_soon_threadsafe(self._dispatch, pressed)

    def _dispatch(self, pressed: bool):
        if self.stt is None:
            return
        previous = self._key_task
        task = asyncio.create_task(self._run_key_event(previous, pressed))
        self._key_task = task
        task.add_done_callback(log_task_exception)

    async def _run_key_event(self, previous, pressed):
        if previous is not None:
            try:
                await previous
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if self.stt is None:
            return
        if pressed:
            await self.stt.press()
        else:
            await self.stt.release()
```

The tasks are serialized on purpose: `press()` has one suspension point in `ws.send`, and a
release event dispatched while a press is still suspended in that send would find the state
still IDLE and be dropped silently, leaving an open session with the key up (found in the
Task 3 review). Each key task awaits the previous one, so a release always observes the
completed press.

- [ ] **Step 3: Gate the audio, end the session on cleanup**

Replace the whole `run_streaming` function (from `async def run_streaming(` up to the line before `def main():`) with:
```python
async def run_streaming(
    ws_url: str,
    auth_header: str,
    typing: Typist,
    wake_phrase: str,
    stop_phrase: str,
    idle_timeout: float,
    activation: str = "voice",
    key_monitor=None,
    key_dispatcher=None,
):
    extra_headers = {"Proxy-Authorization": auth_header} if auth_header else {}

    backoff = 1
    max_backoff = 30
    shutting_down = False

    def _signal_handler(sig, frame):
        nonlocal shutting_down
        shutting_down = True
        log.info("Shutting down...")

    import signal
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    loop = asyncio.get_running_loop()
    if key_dispatcher is not None:
        key_dispatcher.loop = loop

    try:
        while not shutting_down:
            try:
                async with websockets.connect(
                    ws_url,
                    extra_headers=extra_headers,
                    ping_interval=None,
                    max_size=None,
                    compression=None,
                ) as ws:
                    log.info("Connected to %s", ws_url)
                    backoff = 1

                    _dn = open(os.devnull, "w")
                    _oe = os.dup(2)
                    os.dup2(_dn.fileno(), 2)
                    pa = pyaudio.PyAudio()
                    stream = pa.open(
                        format=pyaudio.paInt16,
                        channels=CHANNELS,
                        rate=NATIVE_RATE,
                        input=True,
                        frames_per_buffer=NATIVE_CHUNK,
                    )
                    os.dup2(_oe, 2)
                    os.close(_oe)
                    _dn.close()
                    log.info("Mic: %dHz -> %dHz", NATIVE_RATE, TARGET_RATE)

                    stt = StreamingSTT(
                        ws,
                        wake_phrase=wake_phrase,
                        stop_phrase=stop_phrase,
                        on_partial=typing.on_partial,
                        on_final=typing.on_final,
                        on_state_change=typing.on_state_change,
                        defer_overlay_hide=typing.formatter is not None,
                        activation=activation,
                    )
                    if key_dispatcher is not None:
                        key_dispatcher.stt = stt

                    if activation == "ptt":
                        if key_monitor.pressed:
                            await stt.press()
                    else:
                        await stt.start_session()

                    audio_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=120)
                    mic_stop = threading.Event()

                    resample_state = None
                    audio_buffer = bytearray()

                    def mic_reader():
                        nonlocal resample_state
                        try:
                            while not mic_stop.is_set():
                                raw = stream.read(NATIVE_CHUNK, exception_on_overflow=False)
                                resampled, resample_state = audioop.ratecv(
                                    raw, SAMPLE_WIDTH, CHANNELS,
                                    NATIVE_RATE, TARGET_RATE, resample_state,
                                )
                                if not audio_queue.full():
                                    loop.call_soon_threadsafe(
                                        audio_queue.put_nowait, resampled
                                    )
                        except Exception as e:
                            log.error("mic_reader: %s", e)

                    mic_thread = threading.Thread(target=mic_reader, daemon=True)
                    mic_thread.start()

                    result_task = asyncio.create_task(stt.result_reader(
                        idle_timeout_chunks=max(1, int(idle_timeout / 2))
                    ))

                    try:
                        while not shutting_down:
                            try:
                                chunk = await asyncio.wait_for(audio_queue.get(), timeout=1.0)
                            except asyncio.TimeoutError:
                                continue
                            if not stt.accepts_audio:
                                audio_buffer.clear()
                                continue
                            audio_buffer.extend(chunk)
                            while len(audio_buffer) >= SEND_BYTES:
                                send_data = bytes(audio_buffer[:SEND_BYTES])
                                audio_buffer = audio_buffer[SEND_BYTES:]
                                await stt.send_audio(send_data)
                    except websockets.ConnectionClosed:
                        log.warning("Disconnected")
                    except asyncio.CancelledError:
                        pass
                    finally:
                        result_task.cancel()
                        try:
                            await result_task
                        except asyncio.CancelledError:
                            pass
                        if key_dispatcher is not None:
                            key_dispatcher.stt = None
                            await stt.abort()
                        stream.stop_stream()
                        stream.close()
                        mic_stop.set()
                        pa.terminate()
                        if typing.overlay:
                            typing.overlay.hide()

            except (websockets.ConnectionClosed, ConnectionError, OSError) as e:
                if shutting_down:
                    break
                log.warning("Connection error: %s, retrying in %ds", e, backoff)
                if typing.overlay:
                    typing.overlay.show(f"⚠ Reconnecting ({backoff}s)...")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)
            except KeyboardInterrupt:
                shutting_down = True
    finally:
        if key_dispatcher is not None:
            key_dispatcher.loop = None
        if typing.formatter:
            typing.open_gate()
            await typing.formatter.close()
```

What changed: `activation`, `key_monitor` and `key_dispatcher` parameters; the dispatcher gets the loop; in ptt mode no `start` at connect and a held key starts a session; the main loop drops audio while `accepts_audio` is false; the connection cleanup calls `stt.abort()` in ptt mode; the gate is opened before the formatter closes.

- [ ] **Step 4: Run everything**

Run: `python3 -m pytest tests -q`
Expected: `147 passed, 1 warning, 16 subtests passed`

- [ ] **Step 5: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: send audio only while the key is held and dispatch key events"
```

---

### Task 6: Activation setting and startup

**Files:**
- Modify: `tests/test_entry.py` (add imports and a class)
- Modify: `wyoming-hid.py` (`ACTIVATIONS`, `main`)

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`:

1. Add `import tempfile` after `import sys`:
```python
import sys
import tempfile
import threading
```

2. Add `import hotkey` as a separate block after `from unittest.mock import patch`:
```python
from unittest.mock import patch

import hotkey
```

3. Append this class before the `if __name__ == "__main__":` block:
```python
class TestMain(unittest.TestCase):
    def run_main(self, text, extra_patches=(), expect_exit=False):
        module = load_entry_module()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Path(tmp.name) / "config.yaml"
        config.write_text(text)
        seen = {}

        async def fake_run_streaming(*args, **kwargs):
            seen["args"] = args
            seen.update(kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", ["wyoming-hid.py", "-c", str(config)]))
            stack.enter_context(patch.object(module, "run_streaming", fake_run_streaming))
            for patcher in extra_patches:
                stack.enter_context(patcher)
            logs = stack.enter_context(self.assertLogs("wyoming-hid", level="INFO"))
            if expect_exit:
                with self.assertRaises(SystemExit) as ctx:
                    module.main()
                seen["exit_code"] = ctx.exception.code
            else:
                module.main()
        return module, seen, logs

    def test_voice_mode_keeps_the_voice_settings(self):
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\nwake_phrase: w\n")
        self.assertEqual(seen["activation"], "voice")
        self.assertEqual(seen["wake_phrase"], "w")
        self.assertEqual(seen["stop_phrase"], "стоп ввод")
        self.assertIsNone(seen["key_monitor"])
        self.assertIsNone(seen["key_dispatcher"])
        self.assertFalse(seen["args"][2].gate_while_listening)
        self.assertIn("Activation: voice", logs.output[0])

    def test_ptt_mode_passes_the_key_monitor(self):
        created = []
        started = []
        stopped = []
        monitor = SimpleNamespace(pressed=False, start=started.append, stop=lambda: stopped.append(True))

        def fake_key_monitor(keysym):
            created.append(keysym)
            return monitor

        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\nactivation: ptt\nptt_key: Super_R\n",
            [patch.object(hotkey, "KeyMonitor", fake_key_monitor)],
        )
        self.assertEqual(created, ["Super_R"])
        self.assertEqual(len(started), 1)
        self.assertEqual(stopped, [True])
        self.assertEqual(seen["activation"], "ptt")
        self.assertEqual(seen["wake_phrase"], "")
        self.assertEqual(seen["stop_phrase"], "")
        self.assertIs(seen["key_monitor"], monitor)
        self.assertIsInstance(seen["key_dispatcher"], module.KeyDispatcher)
        self.assertTrue(seen["args"][2].gate_while_listening)
        self.assertIn("Activation: ptt", logs.output[0])

    def test_ptt_without_x_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\nactivation: ptt\n",
            [patch.object(
                hotkey.KeyMonitor, "start",
                side_effect=hotkey.KeyMonitorError("python-xlib is not installed"),
            )],
            expect_exit=True,
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertNotIn("activation", seen)
        self.assertIn("python-xlib is not installed", logs.output[0])

    def test_unknown_activation_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\nactivation: speech\n", expect_exit=True
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertNotIn("activation", seen)
        self.assertIn("Invalid activation", logs.output[0])
```

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: `4 failed, 26 passed`

- [ ] **Step 2: Implement the startup**

In `wyoming-hid.py`, add the constant after `SEND_BYTES = SEND_SAMPLES * SAMPLE_WIDTH`:
```python
SEND_BYTES = SEND_SAMPLES * SAMPLE_WIDTH

ACTIVATIONS = ("ptt", "voice")
```

Replace the whole `main()` function (from `def main():` up to the line before `if __name__ == "__main__":`) with:
```python
def main():
    parser = argparse.ArgumentParser(description="Wyoming HID - Streaming STT to keyboard")
    parser.add_argument("-c", "--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--url")
    parser.add_argument("--user")
    parser.add_argument("--password")
    parser.add_argument("--method", choices=["xdotool", "ydotool"])
    parser.add_argument("--no-overlay", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    cfg = load_config(Path(args.config))

    activation = str(cfg.get("activation", "voice")).lower()
    if activation not in ACTIVATIONS:
        log.error("Invalid activation %r: expected 'ptt' or 'voice'", cfg.get("activation"))
        sys.exit(1)
    ptt = activation == "ptt"

    ws_url = args.url or cfg.get("url", "ws://localhost:8080/stt")
    user = args.user or cfg.get("user", "")
    password = args.password or cfg.get("password", "")
    typing_method = args.method or cfg.get("method", "xdotool")
    wake_phrase = "" if ptt else cfg.get("wake_phrase", "голосовой ввод")
    stop_phrase = "" if ptt else cfg.get("stop_phrase", "стоп ввод")
    idle_timeout = float(cfg.get("idle_timeout", 15))
    use_overlay = not args.no_overlay and cfg.get("overlay", True)
    overlay_opacity = float(cfg.get("overlay_opacity", 0.85))
    overlay_font_size = int(cfg.get("overlay_font_size", 18))

    if user and password:
        auth = f"Basic {base64.b64encode(f'{user}:{password}'.encode()).decode()}"
    else:
        auth = ""

    key_monitor = None
    key_dispatcher = None
    if ptt:
        from hotkey import KeyMonitor, KeyMonitorError

        key_dispatcher = KeyDispatcher()
        key_monitor = KeyMonitor(str(cfg.get("ptt_key", "Alt_R")))
        try:
            key_monitor.start(key_dispatcher.on_change)
        except KeyMonitorError as e:
            log.error("Push-to-talk is unavailable: %s", e)
            sys.exit(1)

    overlay = None
    if use_overlay:
        try:
            overlay = GTKOverlay(opacity=overlay_opacity, font_size=overlay_font_size)
            overlay.start()
            log.info("Overlay started")
        except Exception as e:
            log.warning("Overlay failed, falling back to console: %s", e)
            overlay = None

    typing = Typist(typing_method, overlay, gate_while_listening=ptt)
    formatter = None
    try:
        formatter = build_formatter(cfg.get("llm"), typing)
    except Exception:
        log.exception("LLM formatting is off: invalid llm configuration")
    typing.formatter = formatter

    log.info(
        "URL: %s | Method: %s | Overlay: %s | LLM: %s | Activation: %s",
        ws_url, typing_method, use_overlay, "on" if formatter else "off", activation,
    )

    try:
        asyncio.run(run_streaming(
            ws_url, auth, typing,
            wake_phrase=wake_phrase,
            stop_phrase=stop_phrase,
            idle_timeout=idle_timeout,
            activation=activation,
            key_monitor=key_monitor,
            key_dispatcher=key_dispatcher,
        ))
    except KeyboardInterrupt:
        pass
    finally:
        if key_monitor is not None:
            key_monitor.stop()
```

- [ ] **Step 3: Run everything**

Run: `python3 -m pytest tests -q`
Expected: `151 passed, 1 warning, 16 subtests passed`

Run: `python3 -m py_compile wyoming-hid.py streaming.py hotkey.py && python3 wyoming-hid.py --help`
Expected: the usage text of `wyoming-hid.py` (one `DeprecationWarning` about `audioop` is known).

Run: `ruff check --output-format concise hotkey.py streaming.py tests`
Expected: `All checks passed!`

Run: `ruff check --output-format concise wyoming-hid.py`
Expected: exactly these three old findings and nothing else (they exist before this plan and are not part of it):
```
wyoming-hid.py:8:8: F401 [*] `json` imported but unused
wyoming-hid.py:37:1: E402 Module level import not at top of file
wyoming-hid.py:37:8: F811 [*] Redefinition of unused `pyaudio` from line 20: `pyaudio` redefined here
```

- [ ] **Step 4: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: select the activation mode and start the key monitor"
```

---

### Task 7: Documentation, example config, installer, local config

**Files:**
- Modify: `install.sh`
- Modify: `config.yaml.example`
- Modify: `README.md`
- Modify: `config.yaml` (local file with credentials, not committed)

- [ ] **Step 1: Installer**

In `install.sh`, the dependency loop imports `pyyaml`, but the module is `yaml`, so `./install.sh check` always reports it missing. Fix that name and add the Xlib requirement for push-to-talk.

Replace:
```bash
    for pkg in aiohttp pyaudio PyYAML; do
        if ! python3 -c "import ${pkg,,}" 2>/dev/null; then
            missing+=("python3:$pkg")
        fi
    done
    if [ ${#missing[@]} -gt 0 ]; then
```
with:
```bash
    for pkg in aiohttp pyaudio yaml; do
        if ! python3 -c "import $pkg" 2>/dev/null; then
            missing+=("python3:$pkg")
        fi
    done
    if grep -qiE '^[[:space:]]*activation:[[:space:]]*ptt' "$CONFIG_FILE" 2>/dev/null; then
        if ! python3 -c "import Xlib" 2>/dev/null; then
            missing+=("python3:Xlib")
        fi
    fi
    if [ ${#missing[@]} -gt 0 ]; then
```

Run: `bash -n install.sh && ./install.sh check`
Expected: no output from `bash -n`, then `All dependencies OK`

- [ ] **Step 2: Example config**

In `config.yaml.example`, replace:
```yaml
# Voice activation
wake_phrase: "голосовой ввод"   # say this to start dictation
```
with:
```yaml
# Activation
activation: voice             # ptt: hold ptt_key to dictate | voice: say wake_phrase
ptt_key: Alt_R                # ptt only: the X keysym to hold

# Voice activation (activation: voice)
wake_phrase: "голосовой ввод"   # say this to start dictation
```

- [ ] **Step 3: README**

Apply these six edits to `README.md`.

1. Replace the line
```
Supports wake-word activation and stop-word deactivation for hands-free operation.
```
with:
```
Two activation modes: push-to-talk (hold a key, the right Alt by default) and wake-word activation with a stop phrase for hands-free operation.
```

2. In "How It Works", replace
```
2. Continuously streams audio to a Wyoming STT server via WebSocket
3. State machine: **IDLE** (listening for wake-word) → **LISTENING** → **DICTATING**
```
with:
```
2. Streams audio to a Wyoming STT server via WebSocket
3. State machine: **IDLE** → **DICTATING**
```

3. In the same list, replace
```
6. Deactivates on stop phrase or idle timeout
```
with:
```
6. Session ends on key release (`ptt`) or on stop phrase or idle timeout (`voice`)
```

4. In "Requirements", add a bullet after `- Python packages: `pyaudio`, `websockets`, `pyyaml`, `aiohttp``:
```
- `python-xlib` for push-to-talk (`activation: ptt`)
```
and in the install commands add a second `pip3` line:
```bash
pip3 install websockets pyyaml aiohttp
pip3 install python-xlib   # push-to-talk only
```

5. In the `config.yaml` example, replace
```yaml
# Voice activation
wake_phrase: "голосовой ввод"   # say this to start dictation
```
with:
```yaml
# Activation
activation: voice     # ptt: hold ptt_key to dictate | voice: say wake_phrase
ptt_key: Alt_R        # ptt only: the X keysym to hold

# Voice activation (activation: voice)
wake_phrase: "голосовой ввод"   # say this to start dictation
```

6. Insert this subsection between the config example and `## LLM Formatting`:
````markdown
### Push-to-talk

With `activation: ptt`, hold `ptt_key` (the right Alt by default), speak, and release: the text is typed after the release. While the key is held, the audio is sent to the server and partial results are shown in the overlay. A pause finalizes the phrase but keeps the session open, so a long dictation is typed at once at the end. While the key is up, nothing is sent and nothing is typed.

Requirements and limitations:

- X11 and `python-xlib`. The key is polled, not grabbed, so it keeps working in other applications.
- `ptt_key` must be an X keysym name that python-xlib knows: `Alt_R`, `Super_R`, `Menu` and the like. An unknown name is reported at startup.
- Speech that starts before the press is not recognized.
- Pressing the same key as AltGr in another application starts a session.
````

Run: `python3 -m pytest tests -q`
Expected: `151 passed, 1 warning, 16 subtests passed`

- [ ] **Step 4: Commit**

```bash
git add install.sh config.yaml.example README.md
git commit -m "docs: describe push-to-talk activation"
```

- [ ] **Step 5: Switch the local configuration to push-to-talk**

`config.yaml` holds credentials. Do not open or print it; change it with one command:
```bash
sed -i 's/^method: xdotool$/method: xdotool\nactivation: ptt/' config.yaml
grep -c '^activation: ptt$' config.yaml
```
Expected: `1`

If `grep` prints `0`, stop and report: the `method` line of the local config is not `method: xdotool`.

Run: `./install.sh check`
Expected: `All dependencies OK` (now with `Xlib` checked)

Do not commit `config.yaml`: it is gitignored.

---

### Task 8: Manual acceptance on the real server

This task needs a person at the keyboard. It is run by the main session together with the user, not by a subagent. Nothing is committed unless Step 7 applies.

**Files:**
- Modify (only if Step 7 applies): `streaming.py`, `wyoming-hid.py`, `tests/test_entry.py`

- [ ] **Step 1: Start**

The systemd service is not installed, so nothing else is running. Start the tool in the foreground:
```bash
python3 wyoming-hid.py --verbose
```
Expected in the first log line: `Activation: ptt`, then `Connected to wss://...`. Open a text editor with an empty document and give it the focus.

- [ ] **Step 2: Empty press**

Press and release the right Alt without speaking.
Expected: the overlay shows `🎤 ...` at once and hides. Nothing is typed. Log: `State: IDLE -> DICTATING`, then `State: DICTATING -> IDLE`.

- [ ] **Step 3: One phrase**

Press the right Alt, wait a moment, say a short phrase, release.
Expected: the overlay shows the partial while held; the text is typed after the release, within about 0.5 s plus the LLM time. No `Typing:` line in the log before `State: DICTATING -> IDLE`.

- [ ] **Step 4: Long hold, two phrases, and a quick re-press**

Press, say a phrase, pause for about two seconds, say another phrase, release.
Expected: the log shows `Finalized:` for the first phrase during the pause; both phrases are typed after the release, in order.

Then press, say a phrase, release and press again within half a second, say another phrase, release.
Expected: the first phrase is typed before the second session starts; both are typed once.

- [ ] **Step 5: The key keeps working for other applications**

Tap the right Alt in the text editor and in a browser window.
Expected: only the overlay reacts; no window loses its focus and no menu opens.

- [ ] **Step 6: Report**

Stop the tool with Ctrl+C and report the results of Steps 2-5 to the user. If any step fails, stop there: debug it with the user before going on.

- [ ] **Step 7: Only if the idle connection is dropped**

Start the tool again as in Step 1, leave it alone for five minutes, then press and dictate as in Step 3.
Expected: it works with no `Connection error` line in the log. If the log shows reconnects during the idle time or the first press is lost, apply WebSocket keep-alive:

In `wyoming-hid.py`, in the signature of `run_streaming`, add a parameter after `key_dispatcher=None`:
```python
    key_dispatcher=None,
    ping_interval: float | None = None,
```
In the `websockets.connect(` call replace `ping_interval=None,` with:
```python
                    ping_interval=ping_interval,
```
In `main()`, after `idle_timeout = float(cfg.get("idle_timeout", 15))` add:
```python
    ping_interval = float(cfg.get("ping_interval", 30)) or None
```
and pass `ping_interval=ping_interval,` after `key_dispatcher=key_dispatcher,` in the `run_streaming` call.

In `tests/test_entry.py`, in `TestMain.test_voice_mode_keeps_the_voice_settings` add one assertion:
```python
        self.assertEqual(seen["ping_interval"], 30.0)
```

Run: `python3 -m pytest tests -q` and repeat this step.
Commit:
```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "fix: keep the idle connection to the STT server alive"
```

- [ ] **Step 8: Voice mode regression**

Without touching `config.yaml`, run once in voice mode from a temporary copy:
```bash
cp config.yaml /tmp/wyoming-hid-voice.yaml && sed -i 's/^activation: ptt$/activation: voice/' /tmp/wyoming-hid-voice.yaml && grep -c '^activation: voice$' /tmp/wyoming-hid-voice.yaml
python3 wyoming-hid.py --verbose -c /tmp/wyoming-hid-voice.yaml
```
Expected: `1`, then a startup line with `Activation: voice`. Say `голосовой ввод`, dictate a phrase, wait two seconds, say `стоп ввод`.
Expected: the phrase is typed once; the state returns to IDLE.

Stop the tool and delete the copy:
```bash
rm /tmp/wyoming-hid-voice.yaml
```
