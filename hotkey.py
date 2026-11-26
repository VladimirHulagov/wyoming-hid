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
            log.info("PTT %s", "pressed" if pressed else "released")
            self._on_change(pressed)
