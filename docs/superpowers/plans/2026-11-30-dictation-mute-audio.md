# Dictation Mute Audio Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use the specified execution mode skill (from brainstorming). Steps use checkbox (`- [ ]`) syntax for tracking.

**Execution Mode:** subagent-driven

**Goal:** While a dictation session is active, mute the system's default sink via `pactl`; restore the previous mute state when the session ends. Config option `mute_audio`, default `true`.

**Architecture:** Two module-level helpers (`sink_muted()`, `set_sink_mute()`) wrap `pactl`; `Typist.on_state_change` — the existing central state-transition point — performs mute on entering `DICTATING` and restore on entering `IDLE`. Connection-loss and shutdown cleanup already drive the state machine to `IDLE` through `stt.abort()`, so no new lifecycle hooks are needed.

**Tech Stack:** Python 3.12 asyncio, unittest via `python3 -m pytest`, `pactl` (PipeWire/PulseAudio CLI), stdlib `unittest.mock.patch`.

**Spec:** `docs/superpowers/specs/2026-11-30-dictation-mute-audio-design.md`

## Repo conventions (from AGENTS.md — read it first)

- TDD: failing test first, watch it fail, then minimal implementation.
- No code comments anywhere.
- Run tests with `python3 -m pytest tests/ -q` from the repo root.
- NEVER read, print or commit `config.yaml` (real credentials). Only `config.yaml.example`.
- Tests must be hermetic: never invoke real `pactl` or `xdotool`. Patch at module level.
- Pre-existing noise, do not fix: `audioop` DeprecationWarning, ruff F401 (`json`)/E402/F811 in `wyoming-hid.py`.
- Frequent small commits; commit after each task.
- Current branch: `main`, working tree must be clean before starting.

## Current code you will modify (exact fragments)

`wyoming-hid.py` — `type_text` ends like this (insert helpers right after this function, before `class Typist`):

```python
    except FileNotFoundError:
        log.error("Typing tool '%s' not found", method)
    except subprocess.TimeoutExpired:
        log.error("Typing timed out")
    except subprocess.CalledProcessError as e:
        log.error("Typing failed: %s", e)


class Typist:
```

`Typist.__init__`:

```python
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
```

`Typist.on_state_change`:

```python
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
```

`main()` constructs the Typist:

```python
    typing = Typist(typing_method, overlay, gate_while_listening=ptt)
```

`tests/test_entry.py` — `fake_entry_io`:

```python
@contextlib.contextmanager
def fake_entry_io(module):
    fake_pyaudio = SimpleNamespace(PyAudio=FakePyAudio, paInt16=8)
    with patch.object(module, "StreamingSTT", FakeStreamingSTT), patch.object(
        module, "pyaudio", fake_pyaudio
    ), patch.object(module.websockets, "connect", FakeConnect()):
        yield
```

---

### Task 1: Sink helpers, Typist mute/restore, hermetic run_streaming tests

**Files:**
- Modify: `wyoming-hid.py` (helpers after `type_text`, `Typist.__init__`, `Typist.on_state_change`)
- Modify: `tests/test_entry.py` (new `TestDictationMute` class; `fake_entry_io` pactl no-op patch)
- Test: `tests/test_entry.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_entry.py`, add this class right after the `TestTypistGate` class (before `class TestKeyDispatcher`):

```python
class TestDictationMute(unittest.IsolatedAsyncioTestCase):
    async def test_dictating_mutes_and_idle_restores(self):
        module = load_entry_module()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="Mute: no\n")

        typing = module.Typist("xdotool", None)
        with patch.object(module.subprocess, "run", side_effect=fake_run):
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            self.assertEqual(
                calls,
                [
                    ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
                    ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"],
                ],
            )
            calls.clear()
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
            self.assertEqual(calls, [["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"]])

    async def test_already_muted_sink_is_left_alone(self):
        module = load_entry_module()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="Mute: yes\n")

        typing = module.Typist("xdotool", None)
        with patch.object(module.subprocess, "run", side_effect=fake_run):
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            self.assertEqual(calls, [["pactl", "get-sink-mute", "@DEFAULT_SINK@"]])
            calls.clear()
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
            self.assertEqual(calls, [])

    async def test_mute_disabled_skips_pactl(self):
        module = load_entry_module()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="Mute: no\n")

        typing = module.Typist("xdotool", None, mute_audio=False)
        with patch.object(module.subprocess, "run", side_effect=fake_run):
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(calls, [])

    async def test_pactl_failure_skips_muting(self):
        module = load_entry_module()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            raise FileNotFoundError("pactl")

        typing = module.Typist("xdotool", None)
        with patch.object(module.subprocess, "run", side_effect=fake_run):
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(calls, [["pactl", "get-sink-mute", "@DEFAULT_SINK@"]])
```

Inside `class TestRunStreaming`, add (after `test_connection_loss_while_held_types_the_deferred_text`):

```python
    async def test_shutdown_while_held_restores_audio(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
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
                module.set_sink_mute_mock.assert_called_once_with(True)
                module.set_sink_mute_mock.reset_mock()
                await self.stop(task)
            module.set_sink_mute_mock.assert_called_once_with(False)
```

Then make `fake_entry_io` hermetic (the run_streaming tests press/abort sessions and must never run real `pactl`). Replace the whole `fake_entry_io` with:

```python
@contextlib.contextmanager
def fake_entry_io(module):
    fake_pyaudio = SimpleNamespace(PyAudio=FakePyAudio, paInt16=8)
    with patch.object(module, "StreamingSTT", FakeStreamingSTT), patch.object(
        module, "pyaudio", fake_pyaudio
    ), patch.object(module.websockets, "connect", FakeConnect()), patch.object(
        module, "sink_muted", lambda: False
    ), patch.object(module, "set_sink_mute") as mute_mock:
        module.set_sink_mute_mock = mute_mock
        yield
```

- [ ] **Step 2: Run the new tests, verify they fail**

Run: `python3 -m pytest tests/test_entry.py::TestDictationMute tests/test_entry.py::TestRunStreaming::test_shutdown_while_held_restores_audio -q`
Expected: FAIL — `TypeError: Typist.__init__() got an unexpected keyword argument 'mute_audio'` (test_mute_disabled_skips_pactl) and assert failures on pactl calls in the others; `test_shutdown_while_held_restores_audio` fails with `AttributeError` entering `fake_entry_io` (`module has no attribute 'sink_muted'`). Also run `python3 -m pytest tests/test_entry.py -q` and confirm every `fake_entry_io` test fails the same way — this proves the hermeticity patch targets real missing names.

- [ ] **Step 3: Implement the helpers and Typist wiring**

In `wyoming-hid.py`, insert right after the `type_text` function (before `class Typist:`):

```python
def sink_muted() -> bool | None:
    try:
        result = subprocess.run(
            ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except Exception as e:
        log.warning("pactl get-sink-mute failed: %s", e)
        return None
    if result.returncode != 0:
        log.warning("pactl get-sink-mute failed: %s", result.stderr.strip())
        return None
    return "yes" in result.stdout


def set_sink_mute(muted: bool) -> None:
    try:
        subprocess.run(
            ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if muted else "0"],
            check=True,
            timeout=2,
        )
    except Exception as e:
        log.warning("pactl set-sink-mute failed: %s", e)
```

Change `Typist.__init__` to:

```python
    def __init__(
        self, method: str, overlay, gate_while_listening: bool = False,
        mute_audio: bool = True,
    ):
        self.method = method
        self.overlay = overlay
        self.gate_while_listening = gate_while_listening
        self.mute_audio = mute_audio
        self._muted_by_dictation = False
        self.formatter = None
        self.live_partial = False
        self.listening = False
        self._gate = threading.Event()
        self._gate.set()
        self._deferred: list[str] = []
```

Change `Typist.on_state_change` to:

```python
    def on_state_change(self, old: State, new_state: State):
        if new_state == State.DICTATING:
            self.listening = True
            if self.gate_while_listening:
                self._gate.clear()
            self._mute_for_dictation()
        elif new_state == State.IDLE:
            self.listening = False
            self.live_partial = False
            self._restore_audio()
        if self.overlay and new_state == State.DICTATING:
            self.overlay.show(self.LISTENING_MARK)
        if new_state == State.IDLE:
            self.open_gate()
        if self.formatter and new_state == State.DICTATING:
            self.formatter.reset()

    def _mute_for_dictation(self):
        if not self.mute_audio or self._muted_by_dictation:
            return
        if sink_muted() is not False:
            return
        set_sink_mute(True)
        self._muted_by_dictation = True

    def _restore_audio(self):
        if not self._muted_by_dictation:
            return
        self._muted_by_dictation = False
        set_sink_mute(False)
```

Note: `sink_muted()` returns `None` on failure and `True` when the user already muted; both cases must skip muting, hence the `is not False` check.

- [ ] **Step 4: Run the tests, verify everything passes**

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: all pass (33 existing + 5 new = 38).

- [ ] **Step 5: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: mute system audio while dictating"
```

---

### Task 2: Config plumbing

**Files:**
- Modify: `wyoming-hid.py` (`main()`)
- Modify: `tests/test_entry.py` (`TestMain`)

- [ ] **Step 1: Write the failing test**

In `tests/test_entry.py`, inside `class TestMain` (after `test_ping_interval_comes_from_config`), add:

```python
    def test_mute_audio_comes_from_config(self):
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\nmute_audio: false\n")
        self.assertFalse(seen["args"][2].mute_audio)
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertTrue(seen["args"][2].mute_audio)
```

- [ ] **Step 2: Run the new test, verify it fails**

Run: `python3 -m pytest tests/test_entry.py::TestMain::test_mute_audio_comes_from_config -q`
Expected: FAIL — the first `assertFalse` trips because `mute_audio` is always the default `True` (config value ignored). The failure must come from missing config plumbing, not a typo.

- [ ] **Step 3: Implement config plumbing**

In `wyoming-hid.py`, in `main()`, find:

```python
    use_overlay = not args.no_overlay and cfg.get("overlay", True)
```

Insert right after it:

```python
    mute_audio = bool(cfg.get("mute_audio", True))
```

Then change:

```python
    typing = Typist(typing_method, overlay, gate_while_listening=ptt)
```

to:

```python
    typing = Typist(typing_method, overlay, gate_while_listening=ptt, mute_audio=mute_audio)
```

- [ ] **Step 4: Run the tests, verify everything passes**

Run: `python3 -m pytest tests/test_entry.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add wyoming-hid.py tests/test_entry.py
git commit -m "feat: mute_audio config option for dictation muting"
```

---

### Task 3: Docs

**Files:**
- Modify: `config.yaml.example`
- Modify: `README.md`
- Modify: `TODO.md`

- [ ] **Step 1: config.yaml.example**

Find:

```yaml
activation: voice             # ptt: hold ptt_key to dictate | voice: say wake_phrase
ptt_key: Alt_R                # ptt only: the X keysym to hold
```

Add right after:

```yaml
mute_audio: true              # mute system audio while dictating
```

- [ ] **Step 2: README.md config snippet**

Find:

```markdown
activation: voice     # ptt: hold ptt_key to dictate | voice: say wake_phrase
ptt_key: Alt_R        # ptt only: the X keysym to hold
```

Add right after:

```markdown
mute_audio: true      # mute system audio while dictating
```

- [ ] **Step 3: README.md Push-to-talk section**

In the `### Push-to-talk` bullet list (after the bullet about the microphone tail), add:

```markdown
- With `mute_audio: true` (default) system audio is muted while dictating and restored after the session ends; if audio was already muted, it stays muted.
```

- [ ] **Step 4: TODO.md**

In the `## Done` list, add at the end:

```markdown
- Dictation silence: system audio (music, notifications) is muted via
  `pactl` while a session is active (`mute_audio`, on by default) and the
  previous mute state is restored afterwards.
```

- [ ] **Step 5: Verify and commit**

Run: `python3 -m pytest tests/ -q`
Expected: all pass (175 tests: 169 previous + 6 new, plus 16 subtests).

```bash
git add config.yaml.example README.md TODO.md
git commit -m "docs: document mute_audio"
```

---

## Self-review notes

- Spec coverage: Behavior (mute on DICTATING incl. already-muted and unreadable-state cases) → Task 1; restore paths via release/stop/abort/shutdown → Task 1 (`_restore_audio` on IDLE; abort drives IDLE; shutdown-while-held test); config plumbing + default `true` → Task 2; docs → Task 3. Voice-mode muting falls out of the same state-driven path (spec notes this is intentional).
- No placeholders; all code shown in full.
- Names consistent: `sink_muted`, `set_sink_mute`, `mute_audio`, `_muted_by_dictation`, `set_sink_mute_mock`.
