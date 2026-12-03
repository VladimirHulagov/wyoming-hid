#!/usr/bin/env python3
"""Tray icon state: phrase buffer, copy actions and mode toggles."""

import logging
import threading

log = logging.getLogger("wyoming-hid")


class PhraseBuffer:
    def __init__(self):
        self._lock = threading.Lock()
        self._entries = []
        self._pending = []

    def append(self, text: str, formatted: bool = False) -> None:
        if not text.strip():
            return
        with self._lock:
            self._entries.append({"text": text, "formatted": formatted})

    def begin_format(self) -> list[str]:
        with self._lock:
            self._pending = [
                index for index, entry in enumerate(self._entries)
                if not entry["formatted"]
            ]
            return [self._entries[index]["text"] for index in self._pending]

    def replace_oldest_pending(self, text: str) -> None:
        with self._lock:
            if not self._pending:
                log.warning("Formatted text dropped, no pending entry: %r", text)
                return
            index = self._pending.pop(0)
            self._entries[index] = {"text": text, "formatted": True}

    def all_text(self) -> str:
        with self._lock:
            return "\n".join(entry["text"] for entry in self._entries)

    def last_text(self) -> str | None:
        with self._lock:
            if not self._entries:
                return None
            return self._entries[-1]["text"]

    def clear(self) -> None:
        with self._lock:
            self._entries = []
            self._pending = []

    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def has_unformatted(self) -> bool:
        with self._lock:
            return any(not entry["formatted"] for entry in self._entries)

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def cancel_format(self) -> None:
        with self._lock:
            self._pending = []


class TrayController:
    def __init__(
        self,
        has_formatter=False,
        on_output_mode=None,
        on_llm_timing=None,
        on_format_request=None,
        on_change=None,
        output_type_mode: bool = False,
        llm_immediate: bool = True,
    ):
        self.buffer = PhraseBuffer()
        self.output_type_mode = bool(output_type_mode)
        self.llm_immediate = bool(llm_immediate)
        self.has_formatter = has_formatter
        self._on_output_mode = on_output_mode
        self._on_llm_timing = on_llm_timing
        self._on_format_request = on_format_request
        self._on_change = on_change

    def append(self, text: str, formatted: bool = False) -> None:
        self.buffer.append(text, formatted)
        self._changed()

    def replace_oldest_pending(self, text: str) -> None:
        self.buffer.replace_oldest_pending(text)
        self._changed()

    def copy_all_text(self) -> str:
        return self.buffer.all_text()

    def copy_last_text(self) -> str | None:
        return self.buffer.last_text()

    def clear(self) -> None:
        self.buffer.clear()
        self._changed()

    def set_output_type(self, type_mode: bool) -> None:
        self.output_type_mode = bool(type_mode)
        if self._on_output_mode:
            self._on_output_mode(self.output_type_mode)
        self._changed()

    def set_llm_immediate(self, immediate: bool) -> None:
        self.llm_immediate = bool(immediate)
        if self._on_llm_timing:
            self._on_llm_timing(self.llm_immediate)
        self._changed()

    def format_now(self) -> list[str] | None:
        if not self.can_format_now():
            self._changed()
            return None
        raws = self.buffer.begin_format()
        if not raws:
            self._changed()
            return None
        accepted = True
        if self._on_format_request:
            try:
                accepted = bool(self._on_format_request(raws))
            except Exception:
                log.exception("Format dispatch failed")
                accepted = False
        if not accepted:
            self.buffer.cancel_format()
        self._changed()
        return raws if accepted else None

    def can_format_now(self) -> bool:
        return (
            self.has_formatter
            and not self.llm_immediate
            and self.buffer.has_unformatted()
            and not self.buffer.has_pending()
        )

    def menu_state(self) -> dict:
        count = self.buffer.size()
        return {
            "count": count,
            "has_entries": count > 0,
            "has_unformatted": self.buffer.has_unformatted(),
            "can_format_now": self.can_format_now(),
            "type_mode": self.output_type_mode,
            "llm_immediate": self.llm_immediate,
        }

    def _changed(self):
        if self._on_change:
            self._on_change()
