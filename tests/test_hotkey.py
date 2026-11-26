import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hotkey import KeyMonitor, KeyMonitorError, is_down

REPO_ROOT = Path(__file__).resolve().parent.parent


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

    def test_read_error_is_logged(self):
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def reader():
            calls.append(1)
            if len(calls) == 1:
                return True
            entered.set()
            release.wait(2)
            raise OSError("connection lost")

        monitor = KeyMonitor(read_pressed=reader, poll_interval=0.001)
        with self.assertLogs("wyoming-hid", level="ERROR") as logs:
            monitor.start(lambda pressed: None)
            self.assertTrue(entered.wait(2))
            release.set()
            monitor.stop()
        self.assertTrue(any("Key monitor stopped" in message for message in logs.output))

    def test_polling_thread_is_daemon(self):
        monitor = KeyMonitor(read_pressed=FakeReader([False]), poll_interval=0.001)
        try:
            monitor.start(lambda pressed: None)
            self.assertTrue(monitor._thread.daemon)
        finally:
            monitor.stop()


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

    def test_missing_python_xlib_is_key_monitor_error(self):
        monitor = KeyMonitor("Alt_R")
        saved = {name: sys.modules.get(name) for name in ("Xlib", "Xlib.XK", "Xlib.display")}
        try:
            for name in saved:
                sys.modules[name] = None
            with self.assertRaisesRegex(KeyMonitorError, "python-xlib is not installed"):
                monitor.start(lambda pressed: None)
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module


class TestModuleImports(unittest.TestCase):
    def test_module_imports_without_python_xlib(self):
        blocker = (
            "import os, sys\n"
            "class Block:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'Xlib' or name.startswith('Xlib.'):\n"
            "            raise ImportError('blocked')\n"
            "        return None\n"
            "sys.meta_path.insert(0, Block())\n"
            "sys.path.insert(0, os.getcwd())\n"
            "import hotkey\n"
            "print('ok')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", blocker],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            timeout=30,
        )
        self.assertIn("ok", result.stdout, result.stderr)


if __name__ == "__main__":
    unittest.main()
