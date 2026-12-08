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
        self._generation = 0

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
            self._generation += 1

    def generation(self) -> int:
        with self._lock:
            return self._generation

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
        on_summary_request=None,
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
        self._on_summary_request = on_summary_request
        self._on_change = on_change
        self.on_summary_done = None
        self.summary_in_progress = False
        self.status = None
        self._summary_generation = None

    def append(self, text: str, formatted: bool = False) -> None:
        self.status = None
        self.buffer.append(text, formatted)
        self._changed()

    def replace_oldest_pending(self, text: str) -> None:
        self.status = None
        self.buffer.replace_oldest_pending(text)
        self._changed()

    def copy_all_text(self) -> str:
        return self.buffer.all_text()

    def copy_last_text(self) -> str | None:
        return self.buffer.last_text()

    def clear(self) -> None:
        self.status = None
        self.buffer.clear()
        self._changed()

    def set_output_type(self, type_mode: bool) -> None:
        self.status = None
        self.output_type_mode = bool(type_mode)
        if self._on_output_mode:
            self._on_output_mode(self.output_type_mode)
        self._changed()

    def set_llm_immediate(self, immediate: bool) -> None:
        self.status = None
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
            and not self.output_type_mode
            and not self.llm_immediate
            and self.buffer.has_unformatted()
            and not self.buffer.has_pending()
        )

    def request_summary(self) -> str | None:
        if not self.can_copy_summary():
            self._changed()
            return None
        generation = self.buffer.generation()
        text = self.buffer.all_text()
        return self._dispatch_summary(text, generation)

    def request_clipboard_summary(self, text: str) -> str | None:
        if not self.can_clipboard_summary():
            self._changed()
            return None
        return self._dispatch_summary(text, None)

    def _dispatch_summary(self, text: str, generation: int | None) -> str | None:
        self._summary_generation = generation
        self.summary_in_progress = True
        self.status = "Пересказываю…"
        accepted = True
        if self._on_summary_request:
            try:
                accepted = bool(self._on_summary_request(text))
            except Exception:
                log.exception("Summary dispatch failed")
                accepted = False
        if not accepted:
            self.summary_in_progress = False
            self.status = "Пересказ не удался"
        self._changed()
        return text if accepted else None

    def _summary_is_stale(self) -> bool:
        return (
            self._summary_generation is not None
            and self._summary_generation != self.buffer.generation()
        )

    def can_clipboard_summary(self) -> bool:
        return self.has_formatter and not self.summary_in_progress

    def clipboard_empty(self) -> None:
        self.status = "Буфер обмена пуст"
        self._changed()

    def set_summary_result(self, text: str) -> None:
        text = text.strip()
        if not text:
            self.summary_failed()
            return
        if self._summary_is_stale():
            log.warning("Summary dropped: the buffer was cleared")
            self.summary_in_progress = False
            self.status = None
            self._changed()
            return
        self.summary_in_progress = False
        self.status = "Пересказ скопирован"
        self.buffer.append(text, formatted=True)
        self._changed()
        callback = self.on_summary_done
        if callback:
            try:
                callback(text)
            except Exception:
                log.exception("Summary done callback failed")

    def summary_failed(self) -> None:
        if self._summary_is_stale():
            log.warning("Stale summary failure dropped: the buffer was cleared")
            self.summary_in_progress = False
            self.status = None
            self._changed()
            return
        self.summary_in_progress = False
        self.status = "Пересказ не удался"
        self._changed()

    def can_copy_summary(self) -> bool:
        return (
            self.has_formatter
            and self.buffer.size() > 0
            and not self.summary_in_progress
        )

    def menu_state(self) -> dict:
        count = self.buffer.size()
        return {
            "count": count,
            "has_entries": count > 0,
            "has_unformatted": self.buffer.has_unformatted(),
            "can_format_now": self.can_format_now(),
            "can_copy_summary": self.can_copy_summary(),
            "can_clipboard_summary": self.can_clipboard_summary(),
            "status": self.status,
            "type_mode": self.output_type_mode,
            "llm_immediate": self.llm_immediate,
        }

    def _changed(self):
        callback = self._on_change
        if callback:
            callback()


def tray_available() -> bool:
    try:
        import gi

        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as _indicator

        return _indicator is not None
    except (ImportError, ValueError):
        return False


class TrayIndicator:
    def __init__(self, controller):
        self._controller = controller
        self._glib = None
        self._gtk = None
        self._gdk = None
        self._indicator = None
        self._items = {}
        controller._on_change = self.request_refresh
        controller.on_summary_done = self._on_summary_done

    def build(self) -> None:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3, Gdk, GLib, Gtk

        self._glib = GLib
        self._gtk = Gtk
        self._gdk = Gdk
        self._status_passive = AyatanaAppIndicator3.IndicatorStatus.PASSIVE
        self._indicator = AyatanaAppIndicator3.Indicator.new(
            "wyoming-hid",
            "audio-input-microphone",
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self._indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self._indicator.set_menu(self._build_menu(Gtk))
        self._refresh()

    def abort(self) -> None:
        if self._indicator is not None:
            try:
                self._indicator.set_status(self._status_passive)
            except Exception:
                log.debug("Tray indicator hide failed", exc_info=True)

    def _build_menu(self, Gtk):
        menu = Gtk.Menu()
        header = Gtk.MenuItem(label="🎤 Буфер: 0 фраз")
        header.set_sensitive(False)
        menu.append(header)
        self._items["header"] = header
        menu.append(Gtk.SeparatorMenuItem())
        for name, label, handler in (
            ("copy_all", "Копировать всё", self._on_copy_all),
            ("copy_last", "Копировать последнюю", self._on_copy_last),
        ):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", handler)
            menu.append(item)
            self._items[name] = item
        menu.append(Gtk.SeparatorMenuItem())
        llm_items = []
        if self._controller.has_formatter:
            immediate = Gtk.CheckMenuItem(label="Форматировать LLM сразу")
            immediate.set_active(self._controller.llm_immediate)
            immediate.connect("toggled", self._on_llm_toggled)
            llm_items.append(immediate)
            self._items["llm_immediate"] = immediate
            format_now = Gtk.MenuItem(label="Форматировать сейчас (LLM)")
            format_now.connect("activate", self._on_format_now)
            llm_items.append(format_now)
            self._items["format_now"] = format_now
            copy_summary = Gtk.MenuItem(label="Скопировать пересказ (LLM)")
            copy_summary.connect("activate", self._on_copy_summary)
            llm_items.append(copy_summary)
            self._items["copy_summary"] = copy_summary
            clipboard_summary = Gtk.MenuItem(label="Пересказать из буфера обмена (LLM)")
            clipboard_summary.connect("activate", self._on_clipboard_summary)
            llm_items.append(clipboard_summary)
            self._items["clipboard_summary"] = clipboard_summary
        for item in llm_items:
            menu.append(item)
        if llm_items:
            menu.append(Gtk.SeparatorMenuItem())
        type_mode = Gtk.CheckMenuItem(label="Печатать под курсором")
        type_mode.set_active(self._controller.output_type_mode)
        type_mode.connect("toggled", self._on_output_toggled)
        menu.append(type_mode)
        self._items["type_mode"] = type_mode
        menu.append(Gtk.SeparatorMenuItem())
        clear = Gtk.MenuItem(label="Очистить буфер")
        clear.connect("activate", self._on_clear)
        menu.append(clear)
        self._items["clear"] = clear
        menu.show_all()
        return menu

    def request_refresh(self) -> None:
        if self._glib is None:
            self._refresh()
        else:
            self._glib.idle_add(self._refresh)

    def _refresh(self) -> bool:
        state = self._controller.menu_state()
        if "header" in self._items:
            label = f"🎤 Буфер: {state['count']} фраз"
            if state["status"]:
                label += f" — {state['status']}"
            self._items["header"].set_label(label)
        for name in ("copy_all", "copy_last", "clear"):
            if name in self._items:
                self._items[name].set_sensitive(state["has_entries"])
        if "format_now" in self._items:
            self._items["format_now"].set_sensitive(state["can_format_now"])
        if "copy_summary" in self._items:
            self._items["copy_summary"].set_sensitive(state["can_copy_summary"])
        if "clipboard_summary" in self._items:
            self._items["clipboard_summary"].set_sensitive(
                state["can_clipboard_summary"]
            )
        self._sync_check("llm_immediate", state["llm_immediate"])
        self._sync_check("type_mode", state["type_mode"])
        return False

    def _sync_check(self, name, active):
        if name not in self._items:
            return
        item = self._items[name]
        if item.get_active() != active:
            item.set_active(active)

    def _on_copy_all(self, item):
        text = self._controller.copy_all_text()
        if text:
            self._set_clipboard(text)

    def _on_copy_last(self, item):
        text = self._controller.copy_last_text()
        if text:
            self._set_clipboard(text)

    def _get_clipboard(self):
        return self._gtk.Clipboard.get(self._gdk.SELECTION_CLIPBOARD)

    def _set_clipboard(self, text: str) -> None:
        clipboard = self._get_clipboard()
        clipboard.set_text(text, -1)
        clipboard.store()

    def _on_format_now(self, item):
        self._controller.format_now()

    def _on_copy_summary(self, item):
        self._controller.request_summary()

    def _on_clipboard_summary(self, item):
        self._read_clipboard(self._on_clipboard_text)

    def _read_clipboard(self, callback):
        self._get_clipboard().request_text(callback)

    def _on_clipboard_text(self, clipboard, text, data=None):
        if not text or not text.strip():
            self._controller.clipboard_empty()
            return
        self._controller.request_clipboard_summary(text)

    def _on_summary_done(self, text):
        if self._glib is None:
            self._set_clipboard(text)
            return
        self._glib.idle_add(self._set_clipboard, text)

    def _on_clear(self, item):
        self._controller.clear()

    def _on_llm_toggled(self, item):
        self._controller.set_llm_immediate(item.get_active())

    def _on_output_toggled(self, item):
        self._controller.set_output_type(item.get_active())
