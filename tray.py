#!/usr/bin/env python3
"""Tray icon state: phrase buffer, copy actions and mode toggles."""

import threading


class PhraseBuffer:
    def __init__(self):
        self._lock = threading.Lock()
        self._entries = []
        self._pending = []

    def append(self, text, formatted=False):
        if not text.strip():
            return
        with self._lock:
            self._entries.append({"text": text, "formatted": formatted})

    def begin_format(self):
        with self._lock:
            self._pending = [
                index for index, entry in enumerate(self._entries)
                if not entry["formatted"]
            ]
            return [self._entries[index]["text"] for index in self._pending]

    def replace_oldest_pending(self, text):
        with self._lock:
            if self._pending:
                index = self._pending.pop(0)
                self._entries[index] = {"text": text, "formatted": True}

    def all_text(self):
        with self._lock:
            return "\n".join(entry["text"] for entry in self._entries)

    def last_text(self):
        with self._lock:
            if not self._entries:
                return None
            return self._entries[-1]["text"]

    def clear(self):
        with self._lock:
            self._entries = []
            self._pending = []

    def size(self):
        with self._lock:
            return len(self._entries)

    def has_unformatted(self):
        with self._lock:
            return any(not entry["formatted"] for entry in self._entries)

    def has_pending(self):
        with self._lock:
            return bool(self._pending)


class TrayController:
    def __init__(
        self,
        has_formatter=False,
        on_output_mode=None,
        on_format_request=None,
        on_change=None,
    ):
        self.buffer = PhraseBuffer()
        self.output_type_mode = False
        self.llm_immediate = True
        self.has_formatter = has_formatter
        self._on_output_mode = on_output_mode
        self._on_format_request = on_format_request
        self._on_change = on_change

    def append(self, text):
        self.buffer.append(text)
        self._changed()

    def replace_oldest_pending(self, text):
        self.buffer.replace_oldest_pending(text)
        self._changed()

    def copy_all_text(self):
        text = self.buffer.all_text()
        self._changed()
        return text

    def copy_last_text(self):
        text = self.buffer.last_text()
        self._changed()
        return text

    def clear(self):
        self.buffer.clear()
        self._changed()

    def set_output_type(self, type_mode):
        self.output_type_mode = bool(type_mode)
        if self._on_output_mode:
            self._on_output_mode(self.output_type_mode)
        self._changed()

    def set_llm_immediate(self, immediate):
        self.llm_immediate = bool(immediate)
        self._changed()

    def format_now(self):
        raws = None
        if self.can_format_now():
            raws = self.buffer.begin_format()
            if self._on_format_request:
                self._on_format_request(raws)
        self._changed()
        return raws

    def can_format_now(self):
        return (
            self.has_formatter
            and not self.llm_immediate
            and self.buffer.has_unformatted()
            and not self.buffer.has_pending()
        )

    def menu_state(self):
        return {
            "count": self.buffer.size(),
            "has_entries": self.buffer.size() > 0,
            "has_unformatted": self.buffer.has_unformatted(),
            "can_format_now": self.can_format_now(),
            "type_mode": self.output_type_mode,
            "llm_immediate": self.llm_immediate,
        }

    def _changed(self):
        if self._on_change:
            self._on_change()
