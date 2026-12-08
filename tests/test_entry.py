import asyncio
import contextlib
import importlib.util
import logging
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hotkey
import tray

import websockets
from llm_formatter import LLMError
from streaming import State

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRY = REPO_ROOT / "wyoming-hid.py"


def load_entry_module():
    spec = importlib.util.spec_from_file_location("wyoming_hid_entry", ENTRY)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestTypeText(unittest.TestCase):
    def test_preserves_leading_space(self):
        module = load_entry_module()
        with patch.object(module.subprocess, "run") as run:
            module.type_text(" мир")
        run.assert_called_once_with(
            ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", " мир"],
            check=True,
            timeout=10,
        )

    def test_skips_whitespace_only(self):
        module = load_entry_module()
        with patch.object(module.subprocess, "run") as run:
            module.type_text("   ")
        run.assert_not_called()


class FakeFormatter:
    def __init__(self, events):
        self.events = events
        self.pending = []

    @property
    def pending_count(self):
        return len(self.pending)

    def submit(self, text):
        self.pending.append(text)
        self.events.append(("submit", text))

    def reset(self):
        self.events.append(("reset",))

    async def close(self):
        self.events.append(("close",))


class FakeSummaryFormatter:
    def __init__(self, result="Итог.", error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def summarize(self, text):
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.result


class FakeOverlay:
    def __init__(self):
        self.calls = []

    def update(self, text):
        self.calls.append(("update", text))

    def show(self, text):
        self.calls.append(("show", text))

    def hide(self):
        self.calls.append(("hide",))


class FakeGTKOverlay:
    started = {}

    def __init__(self, **kwargs):
        pass

    def start(self, on_ready=None):
        FakeGTKOverlay.started["on_ready"] = on_ready
        if on_ready:
            try:
                on_ready()
            except Exception:
                logging.getLogger("wyoming-hid").exception(
                    "Tray indicator failed to build"
                )


class TestTypist(unittest.IsolatedAsyncioTestCase):
    async def test_overlay_kept_until_formatted_text_is_typed(self):
        module = load_entry_module()
        events = []
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        typing.formatter = FakeFormatter(events)
        with patch.object(module.subprocess, "run") as run:
            typing.on_partial("привет")
            typing.on_final("привет")
            self.assertEqual(overlay.calls, [("update", "привет"), ("show", "привет")])
            self.assertEqual(events, [("submit", "привет")])
            typing.formatter.pending.clear()
            typing("Привет.")
        run.assert_called_once_with(
            ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", "Привет."],
            check=True,
            timeout=10,
        )
        self.assertEqual(overlay.calls, [("update", "привет"), ("show", "привет"), ("hide",)])

    async def test_overlay_hidden_on_idle_when_nothing_pending(self):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        typing.formatter = FakeFormatter([])
        typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(overlay.calls, [("hide",)])

    async def test_overlay_kept_on_idle_while_pending(self):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        typing.formatter = FakeFormatter([])
        typing.formatter.pending.append("привет")
        typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(overlay.calls, [])
        typing.formatter.pending.clear()
        with patch.object(module.subprocess, "run") as run:
            typing("Привет.")
        run.assert_called_once_with(
            ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", "Привет."],
            check=True,
            timeout=10,
        )
        self.assertEqual(overlay.calls, [("hide",)])

    async def test_raw_path_types_and_hides(self):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        with patch.object(module.subprocess, "run") as run:
            typing.on_final("привет")
        run.assert_called_once_with(
            ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", "привет"],
            check=True,
            timeout=10,
        )
        self.assertEqual(overlay.calls, [("hide",)])

    async def test_live_partial_keeps_overlay(self):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        typing.formatter = FakeFormatter([])
        typing.on_partial("привет")
        with patch.object(module.subprocess, "run"):
            typing("Привет.")
        self.assertEqual(overlay.calls, [("update", "привет"), ("show", "привет")])

    async def test_empty_session_hides_listening_overlay(self):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        typing.formatter = FakeFormatter([])
        with fake_sinks(module):
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_partial("🎤 ...")
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(overlay.calls, [("show", "🎤 ..."), ("update", "🎤 ..."), ("show", "🎤 ..."), ("hide",)])

    async def test_listening_session_keeps_overlay_on_old_result(self):
        module = load_entry_module()
        overlay = FakeOverlay()
        typing = module.Typist("xdotool", overlay)
        typing.formatter = FakeFormatter([])
        typing.formatter.pending.append("старая фраза")
        with fake_sinks(module):
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
        self.assertEqual(overlay.calls, [("show", "🎤 ...")])
        typing.formatter.pending.clear()
        with patch.object(module.subprocess, "run"):
            typing(" Старая фраза.")
        self.assertEqual(overlay.calls, [("show", "🎤 ...")])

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
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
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
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("привет")
        self.assertEqual(len(self.typed(run)), 1)

    async def test_formatted_text_waits_for_idle(self):
        module, overlay, typing = self.make(True)
        worker = threading.Thread(target=lambda: typing("Привет."))
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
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
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("привет")
            typing.open_gate()
        self.assertEqual(len(self.typed(run)), 1)

    async def test_gate_closes_again_on_the_next_hold(self):
        module, overlay, typing = self.make(True)
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("первая")
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
            self.assertEqual(len(self.typed(run)), 1)
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            typing.on_final("вторая")
            self.assertEqual(len(self.typed(run)), 1)
            typing.on_state_change(module.State.DICTATING, module.State.IDLE)
        self.assertEqual(len(self.typed(run)), 2)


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


class TestPhraseBuffer(unittest.TestCase):
    def test_append_all_last_clear(self):
        buf = tray.PhraseBuffer()
        self.assertIsNone(buf.last_text())
        self.assertEqual(buf.all_text(), "")
        buf.append("первая")
        buf.append("вторая")
        self.assertEqual(buf.size(), 2)
        self.assertEqual(buf.all_text(), "первая\nвторая")
        self.assertEqual(buf.last_text(), "вторая")
        buf.clear()
        self.assertEqual(buf.size(), 0)
        self.assertIsNone(buf.last_text())

    def test_blank_append_is_ignored(self):
        buf = tray.PhraseBuffer()
        buf.append("   ")
        self.assertEqual(buf.size(), 0)

    def test_format_replaces_only_pending_in_order(self):
        buf = tray.PhraseBuffer()
        buf.append("раз")
        buf.append("два")
        self.assertEqual(buf.begin_format(), ["раз", "два"])
        buf.append("три")
        buf.replace_oldest_pending("раз!")
        buf.replace_oldest_pending("два!")
        buf.replace_oldest_pending("лишнее")
        self.assertEqual(buf.all_text(), "раз!\nдва!\nтри")
        self.assertTrue(buf.has_unformatted())
        self.assertEqual(buf.begin_format(), ["три"])

    def test_replacement_marks_formatted_and_extra_is_ignored(self):
        buf = tray.PhraseBuffer()
        buf.append("раз")
        buf.begin_format()
        buf.replace_oldest_pending("раз!")
        buf.replace_oldest_pending("ничего")
        self.assertEqual(buf.all_text(), "раз!")
        self.assertFalse(buf.has_unformatted())

    def test_formatted_append_is_excluded_from_formatting(self):
        buf = tray.PhraseBuffer()
        buf.append("готовая", formatted=True)
        buf.append("сырая")
        self.assertEqual(buf.begin_format(), ["сырая"])
        buf.replace_oldest_pending("сырая!")
        self.assertEqual(buf.all_text(), "готовая\nсырая!")
        self.assertFalse(buf.has_unformatted())


class FakeItem:
    def __init__(self, active=False):
        self.calls = []
        self._active = active

    def set_label(self, value):
        self.calls.append(("label", value))

    def set_sensitive(self, value):
        self.calls.append(("sensitive", value))

    def set_active(self, value):
        self.calls.append(("active", value))
        self._active = value

    def get_active(self):
        return self._active


class TestTrayController(unittest.TestCase):
    def test_toggles_call_back_and_are_reflected(self):
        seen = []
        controller = tray.TrayController(on_output_mode=lambda t: seen.append(("out", t)))
        controller.set_output_type(True)
        controller.set_llm_immediate(False)
        self.assertEqual(seen, [("out", True)])
        self.assertTrue(controller.menu_state()["type_mode"])
        self.assertFalse(controller.menu_state()["llm_immediate"])

    def test_llm_timing_toggle_calls_back(self):
        seen = []
        controller = tray.TrayController(on_llm_timing=lambda i: seen.append(("llm", i)))
        controller.set_llm_immediate(False)
        self.assertEqual(seen, [("llm", False)])

    def test_format_now_gates_and_dispatches(self):
        dispatched = []

        def dispatch(raws):
            dispatched.append(raws)
            return True

        controller = tray.TrayController(
            has_formatter=True, on_format_request=dispatch
        )
        self.assertIsNone(controller.format_now())
        controller.set_llm_immediate(False)
        self.assertIsNone(controller.format_now())
        controller.append("раз")
        self.assertEqual(controller.format_now(), ["раз"])
        self.assertEqual(dispatched, [["раз"]])
        self.assertFalse(controller.menu_state()["can_format_now"])
        self.assertIsNone(controller.format_now())
        self.assertEqual(dispatched, [["раз"]])
        controller.replace_oldest_pending("раз!")
        self.assertFalse(controller.menu_state()["can_format_now"])

    def test_format_now_is_gated_in_type_mode(self):
        controller = tray.TrayController(has_formatter=True)
        controller.set_llm_immediate(False)
        controller.append("раз")
        self.assertTrue(controller.menu_state()["can_format_now"])
        controller.set_output_type(True)
        self.assertFalse(controller.menu_state()["can_format_now"])
        self.assertIsNone(controller.format_now())

    def test_format_now_without_formatter_is_disabled(self):
        controller = tray.TrayController()
        controller.set_llm_immediate(False)
        controller.append("раз")
        self.assertIsNone(controller.format_now())

    def test_copy_returns_text(self):
        controller = tray.TrayController()
        self.assertIsNone(controller.copy_last_text())
        controller.append("раз")
        controller.append("два")
        self.assertEqual(controller.copy_all_text(), "раз\nдва")
        self.assertEqual(controller.copy_last_text(), "два")
        controller.clear()
        self.assertIsNone(controller.copy_last_text())
        self.assertEqual(controller.copy_all_text(), "")

    def test_changes_notify_on_change(self):
        ticks = []
        controller = tray.TrayController(on_change=lambda: ticks.append(1))
        controller.append("раз")
        controller.clear()
        controller.set_output_type(False)
        self.assertEqual(len(ticks), 3)

    def test_format_now_rolls_back_when_dispatch_is_rejected(self):
        controller = tray.TrayController(
            has_formatter=True,
            on_format_request=lambda raws: False,
        )
        controller.set_llm_immediate(False)
        controller.append("раз")
        self.assertIsNone(controller.format_now())
        self.assertEqual(controller.buffer.all_text(), "раз")
        self.assertFalse(controller.buffer.has_pending())
        self.assertTrue(controller.menu_state()["can_format_now"])
        self.assertTrue(controller.buffer.has_unformatted())

    def test_format_now_rolls_back_when_dispatch_raises(self):
        def boom(raws):
            raise RuntimeError("loop closed")

        controller = tray.TrayController(has_formatter=True, on_format_request=boom)
        controller.set_llm_immediate(False)
        controller.append("раз")
        self.assertIsNone(controller.format_now())
        self.assertEqual(controller.buffer.all_text(), "раз")
        self.assertFalse(controller.buffer.has_pending())
        self.assertTrue(controller.menu_state()["can_format_now"])

    def test_clear_during_flight_invalidates_pending(self):
        controller = tray.TrayController(has_formatter=True)
        controller.set_llm_immediate(False)
        controller.append("раз")
        self.assertIsNotNone(controller.format_now())
        controller.clear()
        controller.append("новая")
        controller.replace_oldest_pending("x")
        self.assertEqual(controller.buffer.all_text(), "новая")
        self.assertFalse(controller.buffer.has_pending())
        self.assertTrue(controller.buffer.has_unformatted())

    def test_initial_modes_are_settable(self):
        controller = tray.TrayController(output_type_mode=True, llm_immediate=False)
        state = controller.menu_state()
        self.assertTrue(state["type_mode"])
        self.assertFalse(state["llm_immediate"])

    def test_summary_request_gates_and_dispatches(self):
        dispatched = []

        def dispatch(text):
            dispatched.append(text)
            return True

        controller = tray.TrayController(has_formatter=True, on_summary_request=dispatch)
        self.assertFalse(controller.menu_state()["can_copy_summary"])
        self.assertIsNone(controller.request_summary())
        controller.append("раз")
        controller.append("два", formatted=True)
        self.assertTrue(controller.menu_state()["can_copy_summary"])
        self.assertEqual(controller.request_summary(), "раз\nдва")
        self.assertEqual(dispatched, ["раз\nдва"])
        state = controller.menu_state()
        self.assertFalse(state["can_copy_summary"])
        self.assertEqual(state["status"], "Пересказываю…")
        self.assertIsNone(controller.request_summary())
        self.assertEqual(dispatched, ["раз\nдва"])

    def test_summary_result_appends_formatted_entry(self):
        done = []
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.on_summary_done = done.append
        controller.request_summary()
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.buffer.all_text(), "раз\nИтог.")
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
        self.assertFalse(controller.summary_in_progress)
        self.assertTrue(controller.menu_state()["has_unformatted"])
        self.assertEqual(done, ["Итог."])
        self.assertEqual(controller.buffer.begin_format(), ["раз"])

    def test_summary_failure_sets_failed_status(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.request_summary()
        controller.summary_failed()
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.buffer.size(), 1)

    def test_summary_dispatch_rejection_rolls_back(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: False
        )
        controller.append("раз")
        self.assertIsNone(controller.request_summary())
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertEqual(controller.buffer.all_text(), "раз")

    def test_summary_dispatch_exception_rolls_back(self):
        def boom(text):
            raise RuntimeError("loop closed")

        controller = tray.TrayController(has_formatter=True, on_summary_request=boom)
        controller.append("раз")
        self.assertIsNone(controller.request_summary())
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")

    def test_buffer_change_clears_the_status(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.request_summary()
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
        controller.append("два")
        self.assertIsNone(controller.menu_state()["status"])

    def test_summary_without_formatter_is_disabled(self):
        controller = tray.TrayController()
        controller.append("раз")
        self.assertFalse(controller.menu_state()["can_copy_summary"])
        self.assertIsNone(controller.request_summary())

    def test_summary_result_after_clear_is_dropped(self):
        done = []
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.on_summary_done = done.append
        controller.request_summary()
        controller.clear()
        controller.append("новая")
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.buffer.all_text(), "новая")
        self.assertEqual(done, [])
        self.assertFalse(controller.summary_in_progress)
        self.assertIsNone(controller.menu_state()["status"])

    def test_empty_summary_result_is_a_failure(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.request_summary()
        controller.set_summary_result("   ")
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.buffer.size(), 1)

    def test_status_is_cleared_by_every_mutator(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        for mutator in (
            lambda: controller.replace_oldest_pending("x"),
            lambda: controller.set_llm_immediate(False),
            lambda: controller.set_output_type(True),
            lambda: controller.clear(),
        ):
            self.assertIsNotNone(controller.request_summary())
            mutator()
            self.assertIsNone(controller.menu_state()["status"])
            controller.summary_failed()
        controller.append("два")

    def test_clipboard_summary_gates_and_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: dispatched.append(text) or True,
        )
        self.assertTrue(controller.menu_state()["can_clipboard_summary"])
        self.assertIs(controller.request_clipboard_summary("текст"), "текст")
        self.assertEqual(dispatched, ["текст"])
        state = controller.menu_state()
        self.assertFalse(state["can_clipboard_summary"])
        self.assertEqual(state["status"], "Пересказываю…")
        self.assertFalse(controller.menu_state()["can_copy_summary"])
        self.assertIsNone(controller.request_clipboard_summary("текст"))
        self.assertEqual(dispatched, ["текст"])

    def test_clipboard_summary_rolls_back_on_rejection(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: False
        )
        self.assertIsNone(controller.request_clipboard_summary("текст"))
        self.assertFalse(controller.summary_in_progress)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")

    def test_clipboard_empty_sets_its_status(self):
        controller = tray.TrayController(has_formatter=True)
        controller.append("раз")
        controller.clipboard_empty()
        self.assertEqual(controller.menu_state()["status"], "Буфер обмена пуст")
        self.assertFalse(controller.summary_in_progress)
        controller.append("два")
        self.assertIsNone(controller.menu_state()["status"])

    def test_clipboard_result_survives_buffer_changes(self):
        done = []
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        controller.on_summary_done = done.append
        controller.request_clipboard_summary("текст")
        controller.clear()
        controller.append("новая")
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.buffer.all_text(), "новая\nИтог.")
        self.assertEqual(done, ["Итог."])
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")

    def test_stray_result_on_a_fresh_controller_is_accepted(self):
        controller = tray.TrayController(has_formatter=True)
        controller.set_summary_result("Итог.")
        self.assertEqual(controller.buffer.all_text(), "Итог.")
        self.assertFalse(controller.summary_in_progress)


class TestTrayIndicator(unittest.TestCase):
    def make_indicator(self, controller, items):
        indicator = tray.TrayIndicator(controller)
        indicator._items = items
        return indicator

    def test_refresh_updates_labels_and_sensitivity(self):
        controller = tray.TrayController(has_formatter=True)
        controller.append("раз")
        items = {
            name: FakeItem()
            for name in (
                "header", "copy_all", "copy_last", "clear",
                "format_now", "llm_immediate", "type_mode",
            )
        }
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["header"].calls[0], ("label", "🎤 Буфер: 1 фраз"))
        for name in ("copy_all", "copy_last", "clear"):
            self.assertEqual(items[name].calls[-1], ("sensitive", True))
        self.assertEqual(items["format_now"].calls[-1], ("sensitive", False))
        controller.set_llm_immediate(False)
        indicator._refresh()
        self.assertEqual(items["format_now"].calls[-1], ("sensitive", True))
        self.assertEqual(items["llm_immediate"].calls[-1], ("active", False))

    def test_refresh_skips_missing_llm_items_without_formatter(self):
        controller = tray.TrayController(has_formatter=False)
        items = {"header": FakeItem(), "copy_all": FakeItem()}
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["header"].calls[0], ("label", "🎤 Буфер: 0 фраз"))
        self.assertEqual(items["copy_all"].calls[-1], ("sensitive", False))

    def test_copy_handlers_put_text_into_clipboard(self):
        controller = tray.TrayController()
        controller.append("раз")
        controller.append("два")
        indicator = self.make_indicator(
            controller, {"copy_all": FakeItem(), "copy_last": FakeItem()}
        )
        copied = []
        with patch.object(indicator, "_set_clipboard", side_effect=copied.append):
            indicator._on_copy_all(None)
            indicator._on_copy_last(None)
            controller.clear()
            indicator._on_copy_last(None)
        self.assertEqual(copied, ["раз\nдва", "два"])

    def test_toggles_forward_widget_state(self):
        modes = []
        controller = tray.TrayController(on_output_mode=lambda t: modes.append(t))
        indicator = self.make_indicator(controller, {})
        widget = FakeItem(active=True)
        indicator._on_output_toggled(widget)
        self.assertEqual(modes, [True])
        self.assertTrue(controller.menu_state()["type_mode"])

    def test_format_now_dispatches_via_callback(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            llm_immediate=False,
            on_format_request=lambda raws: dispatched.append(raws) or True,
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {"format_now": FakeItem()})
        indicator._on_format_now(None)
        self.assertEqual(dispatched, [["раз"]])

    def test_summary_done_puts_text_into_clipboard(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {})
        copied = []
        with patch.object(indicator, "_set_clipboard", side_effect=copied.append):
            controller.request_summary()
            controller.set_summary_result("Итог.")
        self.assertEqual(copied, ["Итог."])

    def test_summary_click_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: dispatched.append(text) or True,
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {"copy_summary": FakeItem()})
        indicator._on_copy_summary(None)
        self.assertEqual(dispatched, ["раз"])

    def test_refresh_updates_summary_sensitivity_and_header_status(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        items = {
            name: FakeItem()
            for name in ("header", "copy_all", "copy_last", "clear", "copy_summary")
        }
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["copy_summary"].calls[-1], ("sensitive", True))
        controller.request_summary()
        indicator._refresh()
        self.assertEqual(items["copy_summary"].calls[-1], ("sensitive", False))
        self.assertEqual(
            items["header"].calls[-1], ("label", "🎤 Буфер: 1 фраз — Пересказываю…")
        )
        with patch.object(indicator, "_set_clipboard"):
            controller.set_summary_result("Итог.")
        indicator._refresh()
        self.assertEqual(
            items["header"].calls[-1], ("label", "🎤 Буфер: 2 фраз — Пересказ скопирован")
        )

    def test_summary_done_marshals_via_glib_when_built(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        indicator = self.make_indicator(controller, {})
        queued = []
        indicator._glib = SimpleNamespace(idle_add=lambda cb, *args: queued.append((cb, args)))
        controller.request_summary()
        with patch.object(indicator, "_set_clipboard") as clipboard:
            controller.set_summary_result("Итог.")
            clipboard.assert_not_called()
            self.assertEqual(queued[-1], (clipboard, ("Итог.",)))

    def test_clipboard_summary_click_reads_and_dispatches(self):
        dispatched = []
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: dispatched.append(text) or True,
        )
        indicator = self.make_indicator(controller, {"clipboard_summary": FakeItem()})
        with patch.object(
            indicator, "_read_clipboard", side_effect=lambda cb: cb(None, "текст", None)
        ):
            indicator._on_clipboard_summary(None)
        self.assertEqual(dispatched, ["текст"])

    def test_clipboard_summary_empty_text_sets_status(self):
        controller = tray.TrayController(has_formatter=True)
        indicator = self.make_indicator(controller, {})
        for text in (None, "", "   "):
            with self.subTest(text=text):
                with patch.object(
                    indicator,
                    "_read_clipboard",
                    side_effect=lambda cb, t=text: cb(None, t, None),
                ):
                    indicator._on_clipboard_summary(None)
                self.assertEqual(controller.menu_state()["status"], "Буфер обмена пуст")
                self.assertFalse(controller.summary_in_progress)

    def test_refresh_updates_clipboard_summary_sensitivity(self):
        controller = tray.TrayController(
            has_formatter=True, on_summary_request=lambda text: True
        )
        controller.append("раз")
        items = {
            name: FakeItem()
            for name in ("header", "copy_summary", "clipboard_summary")
        }
        indicator = self.make_indicator(controller, items)
        indicator._refresh()
        self.assertEqual(items["clipboard_summary"].calls[-1], ("sensitive", True))
        controller.request_summary()
        indicator._refresh()
        self.assertEqual(items["clipboard_summary"].calls[-1], ("sensitive", False))


class TestTypistBuffer(unittest.IsolatedAsyncioTestCase):
    def test_buffer_immediate_formats_into_tray(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True)
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        typing.formatter = FakeFormatter(events)
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            events.clear()
            typing.on_final("привет")
            self.assertEqual(events, [("submit", "привет")])
            typing.formatter.pending.clear()
            typing("Привет.")
            self.assertEqual(controller.buffer.all_text(), "Привет.")
        run.assert_not_called()

    def test_buffer_manual_appends_raw_and_formats_on_request(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True, llm_immediate=False)
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="buffer", llm_timing="manual"
        )
        typing.formatter = FakeFormatter(events)
        with patch.object(module.subprocess, "run") as run:
            typing.on_final("привет")
            self.assertEqual(controller.buffer.all_text(), "привет")
            self.assertEqual(events, [])
            raws = controller.format_now()
            self.assertEqual(raws, ["привет"])
            typing("Привет.")
            self.assertEqual(controller.buffer.all_text(), "Привет.")
            self.assertFalse(controller.buffer.has_unformatted())
        run.assert_not_called()

    def test_type_mode_keeps_llm_immediate(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True)
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="type", llm_timing="manual"
        )
        typing.formatter = FakeFormatter(events)
        with patch.object(module.subprocess, "run") as run:
            typing.on_final("привет")
            self.assertEqual(events, [("submit", "привет")])
            self.assertEqual(controller.buffer.size(), 0)
            typing.formatter.pending.clear()
            typing("Привет.")
        run.assert_called_once()

    def test_buffer_without_formatter_appends_raw(self):
        module = load_entry_module()
        controller = tray.TrayController()
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        with patch.object(module.subprocess, "run") as run:
            typing.on_final("привет")
            self.assertEqual(controller.buffer.all_text(), "привет")
        run.assert_not_called()

    def test_buffer_append_ignores_the_gate(self):
        module = load_entry_module()
        controller = tray.TrayController()
        typing = module.Typist(
            "xdotool", None, gate_while_listening=True, tray=controller, output_mode="buffer"
        )
        with fake_sinks(module), patch.object(module.subprocess, "run") as run:
            typing.on_state_change(module.State.IDLE, module.State.DICTATING)
            self.assertFalse(typing._gate.is_set())
            typing.on_final("привет")
            self.assertEqual(controller.buffer.size(), 1)
        run.assert_not_called()

    def test_tray_none_forces_type_mode(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None, output_mode="buffer")
        self.assertEqual(typing.output_mode, "type")

    def test_buffer_strips_leading_space(self):
        module = load_entry_module()
        controller = tray.TrayController()
        typing = module.Typist("xdotool", None, tray=controller, output_mode="buffer")
        with patch.object(module.subprocess, "run"):
            typing.on_final(" остаток")
            self.assertEqual(controller.buffer.all_text(), "остаток")

    def test_manual_flip_mid_format_replaces_pending(self):
        module = load_entry_module()
        controller = tray.TrayController(has_formatter=True, llm_immediate=False)
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="buffer", llm_timing="manual"
        )
        typing.on_final("привет")
        controller.format_now()
        typing.llm_timing = "immediate"
        typing("Привет.")
        self.assertEqual(controller.buffer.all_text(), "Привет.")
        self.assertEqual(controller.buffer.size(), 1)
        self.assertFalse(controller.buffer.has_pending())

    def test_manual_flip_mid_format_appends_the_straggler(self):
        module = load_entry_module()
        events = []
        controller = tray.TrayController(has_formatter=True)
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="buffer", llm_timing="immediate"
        )
        typing.formatter = FakeFormatter(events)
        typing.on_final("привет")
        typing.llm_timing = "manual"
        typing("Привет.")
        self.assertEqual(controller.buffer.all_text(), "Привет.")
        self.assertEqual(controller.buffer.size(), 1)
        self.assertFalse(controller.buffer.has_pending())

    def test_type_mode_still_consumes_pending(self):
        module = load_entry_module()
        controller = tray.TrayController(
            has_formatter=True,
            llm_immediate=False,
            on_output_mode=lambda type_mode: setattr(
                typing, "output_mode", "type" if type_mode else "buffer"
            ),
        )
        typing = module.Typist(
            "xdotool", None, tray=controller, output_mode="buffer", llm_timing="manual"
        )
        typing.on_final("привет")
        controller.format_now()
        controller.set_output_type(True)
        with patch.object(module.subprocess, "run") as run:
            typing("Привет.")
            self.assertEqual(controller.buffer.all_text(), "Привет.")
            self.assertFalse(controller.buffer.has_pending())
        run.assert_not_called()


class TestRequestFormat(unittest.IsolatedAsyncioTestCase):
    async def test_request_format_submits_on_the_loop(self):
        module = load_entry_module()
        events = []
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeFormatter(events)
        holder = {"loop": asyncio.get_running_loop()}
        self.assertTrue(module.request_format(["раз", "два"], typing, holder))
        await asyncio.sleep(0.05)
        self.assertEqual(events, [("submit", "раз"), ("submit", "два")])

    async def test_request_format_with_no_formatter_is_accepted(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        holder = {"loop": asyncio.get_running_loop()}
        self.assertTrue(module.request_format(["раз"], typing, holder))
        await asyncio.sleep(0.05)


class TestRequestSummary(unittest.IsolatedAsyncioTestCase):
    async def test_request_summary_stores_result_in_tray_and_callback(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeSummaryFormatter(result="Итог.")
        holder = {"loop": asyncio.get_running_loop()}
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: module.request_summary(text, typing, holder),
        )
        typing.tray = controller
        controller.append("раз")
        done = []
        controller.on_summary_done = done.append
        self.assertEqual(controller.request_summary(), "раз")
        await asyncio.sleep(0.05)
        self.assertEqual(typing.formatter.calls, ["раз"])
        self.assertEqual(controller.buffer.all_text(), "раз\nИтог.")
        self.assertEqual(controller.menu_state()["status"], "Пересказ скопирован")
        self.assertEqual(done, ["Итог."])

    async def test_request_summary_failure_marks_the_tray(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeSummaryFormatter(error=LLMError("boom"))
        holder = {"loop": asyncio.get_running_loop()}
        controller = tray.TrayController(
            has_formatter=True,
            on_summary_request=lambda text: module.request_summary(text, typing, holder),
        )
        typing.tray = controller
        controller.append("раз")
        self.assertEqual(controller.request_summary(), "раз")
        await asyncio.sleep(0.05)
        self.assertEqual(controller.buffer.size(), 1)
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")
        self.assertFalse(controller.summary_in_progress)

    def test_request_summary_without_loop_is_rejected(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeSummaryFormatter()
        self.assertFalse(module.request_summary("раз", typing, {}))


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

    async def test_cancel_key_task_cancels_the_pending_press(self):
        module = load_entry_module()
        calls = []
        gate = threading.Event()

        class SlowPressSession:
            async def press(self):
                calls.append("press-start")
                await asyncio.to_thread(gate.wait, 2)
                calls.append("press-end")

        dispatcher = module.KeyDispatcher()
        dispatcher.loop = asyncio.get_running_loop()
        dispatcher.stt = SlowPressSession()
        dispatcher.on_change(True)
        for _ in range(300):
            if calls:
                break
            await asyncio.sleep(0.01)
        dispatcher.cancel_key_task()
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(calls, ["press-start"])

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


class GatedStream:
    def __init__(self, calls):
        self.calls = calls

    def read(self, n, exception_on_overflow=False):
        self.calls.append("read-enter")
        if self.calls.count("read-enter") <= 2:
            time.sleep(0.005)
        else:
            time.sleep(0.3)
        self.calls.append("read-exit")
        return b"\x00" * n

    def stop_stream(self):
        self.calls.append("stop")

    def close(self):
        self.calls.append("close")


class GatedPyAudio:
    def __init__(self, calls):
        self.calls = calls

    def open(self, **kwargs):
        return GatedStream(self.calls)

    def terminate(self):
        self.calls.append("terminate")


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
    last_kwargs = None

    def __call__(self, url, **kwargs):
        FakeConnect.last_kwargs = kwargs
        return FakeWSContext()


class FakeStreamingSTT:
    instances = []
    default_accepts = True
    reader_exception = None

    def __init__(
        self, ws, wake_phrase, stop_phrase, on_partial, on_final, on_state_change,
        on_release=None, defer_overlay_hide=False, activation="voice",
    ):
        self.activation = activation
        self.wake_phrase = wake_phrase
        self.stop_phrase = stop_phrase
        self.defer = defer_overlay_hide
        self.on_release = on_release
        self.accepts_audio = FakeStreamingSTT.default_accepts
        self.starts = 0
        self.presses = 0
        self.aborts = 0
        self.released = 0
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

    async def release(self, drain=1.5):
        self.released += 1
        if self.on_release:
            self.on_release()

    async def abort(self):
        self.aborts += 1
        if self.open:
            self.open = False
            self.on_state_change(State.DICTATING, State.IDLE)

    async def result_reader(self, idle_timeout_chunks=6):
        if FakeStreamingSTT.reader_exception is not None:
            raise FakeStreamingSTT.reader_exception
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
    ), patch.object(module.websockets, "connect", FakeConnect()), patch.object(
        module, "sink_muted", lambda: False
    ), patch.object(module, "set_sink_mute") as mute_mock:
        module.set_sink_mute_mock = mute_mock
        yield


@contextlib.contextmanager
def fake_sinks(module):
    with patch.object(module, "sink_muted", lambda: False), patch.object(
        module, "set_sink_mute"
    ):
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

    async def test_connect_enables_keepalive_pings(self):
        module = load_entry_module()
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(module)
            try:
                self.assertEqual(FakeConnect.last_kwargs["ping_interval"], module.PING_INTERVAL_S)
                self.assertEqual(FakeConnect.last_kwargs["ping_timeout"], module.PING_TIMEOUT_S)
            finally:
                await self.stop(task)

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

    async def test_reader_death_while_idle_reconnects(self):
        module = load_entry_module()
        dispatcher = module.KeyDispatcher()
        with restored_signals(), fake_entry_io(module):
            FakeStreamingSTT.reader_exception = websockets.ConnectionClosed(None, None)
            task, stt = await self.start(
                module,
                activation="ptt",
                key_monitor=SimpleNamespace(pressed=False),
                key_dispatcher=dispatcher,
            )
            try:
                for _ in range(500):
                    if len(FakeStreamingSTT.instances) >= 2:
                        FakeStreamingSTT.reader_exception = None
                        break
                    await asyncio.sleep(0.01)
                self.assertGreaterEqual(len(FakeStreamingSTT.instances), 2)
                for _ in range(500):
                    if dispatcher.stt is not None and dispatcher.stt is not stt:
                        break
                    await asyncio.sleep(0.01)
                self.assertIsNot(dispatcher.stt, stt)
                self.assertEqual(stt.aborts, 1)
            finally:
                FakeStreamingSTT.reader_exception = None
                await self.stop(task)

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

    async def test_cleanup_closes_the_stream_after_the_mic_reader_exits(self):
        module = load_entry_module()
        calls = []
        gated_pyaudio = SimpleNamespace(PyAudio=lambda: GatedPyAudio(calls), paInt16=8)
        with restored_signals(), fake_entry_io(module), patch.object(
            module, "pyaudio", gated_pyaudio
        ):
            task, stt = await self.start(module)
            try:
                for _ in range(300):
                    if "read-enter" in calls:
                        break
                    await asyncio.sleep(0.01)
                self.assertIn("read-enter", calls)
                stt.fail_next_send = True
                await self.stop(task)
            finally:
                pass
        outstanding = 0
        for call in calls[: calls.index("stop")]:
            if call == "read-enter":
                outstanding += 1
            elif call == "read-exit":
                outstanding -= 1
        self.assertEqual(outstanding, 0)

    async def test_key_release_unmutes_immediately(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        dispatcher = module.KeyDispatcher()
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(
                module,
                typing=typing,
                activation="ptt",
                key_monitor=SimpleNamespace(pressed=False),
                key_dispatcher=dispatcher,
            )
            try:
                dispatcher.on_change(True)
                for _ in range(300):
                    if stt.presses == 1:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(stt.presses, 1)
                module.set_sink_mute_mock.assert_called_once_with(True)
                module.set_sink_mute_mock.reset_mock()
                dispatcher.on_change(False)
                for _ in range(300):
                    if module.set_sink_mute_mock.call_count:
                        break
                    await asyncio.sleep(0.01)
                module.set_sink_mute_mock.assert_called_once_with(False)
                self.assertEqual(stt.released, 1)
            finally:
                await self.stop(task)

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
            finally:
                await self.stop(task)
            module.set_sink_mute_mock.assert_called_once_with(False)

    async def test_connection_loss_while_dictating_restores_audio(self):
        module = load_entry_module()
        typing = module.Typist("xdotool", None)
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(module, typing=typing)
            try:
                stt.on_state_change(State.IDLE, State.DICTATING)
                module.set_sink_mute_mock.assert_called_once_with(True)
                module.set_sink_mute_mock.reset_mock()
                stt.fail_next_send = True
                for _ in range(300):
                    if module.set_sink_mute_mock.call_count:
                        break
                    await asyncio.sleep(0.01)
                module.set_sink_mute_mock.assert_called_once_with(False)
            finally:
                await self.stop(task)

    async def test_loop_holder_tracks_the_active_loop(self):
        module = load_entry_module()
        holder = {}
        with restored_signals(), fake_entry_io(module):
            task, stt = await self.start(module, loop_holder=holder)
            try:
                self.assertIsNotNone(holder.get("loop"))
            finally:
                await self.stop(task)
        self.assertIsNone(holder.get("loop"))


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

    def test_ping_interval_comes_from_config(self):
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\nping_interval: 5\n")
        self.assertEqual(seen["ping_interval"], 5.0)
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertEqual(seen["ping_interval"], module.PING_INTERVAL_S)

    def test_mute_audio_comes_from_config(self):
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\nmute_audio: false\n")
        self.assertFalse(seen["args"][2].mute_audio)
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertTrue(seen["args"][2].mute_audio)

    def test_output_and_llm_timing_comes_from_config(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\noutput: type\nllm_timing: manual\n"
        )
        self.assertEqual(seen["args"][2].output_mode, "type")
        self.assertEqual(seen["args"][2].llm_timing, "manual")
        self.assertIsInstance(seen["loop_holder"], dict)
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertEqual(seen["args"][2].llm_timing, "immediate")

    def test_invalid_output_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\noutput: speech\n", expect_exit=True
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertIn("Invalid output", logs.output[0])

    def test_invalid_llm_timing_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\nllm_timing: sometime\n", expect_exit=True
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertIn("Invalid llm_timing", logs.output[0])

    def test_tray_fallback_types_at_cursor(self):
        module, seen, logs = self.run_main("url: ws://x/stt\noverlay: false\n")
        self.assertEqual(seen["args"][2].output_mode, "type")
        self.assertTrue(any("Tray is unavailable" in line for line in logs.output))

    def test_tray_wiring_restores_buffer_mode(self):
        module = load_entry_module()
        import tray as tray_module
        import overlay as overlay_module
        FakeGTKOverlay.started = {}
        started = FakeGTKOverlay.started

        fake_indicator = SimpleNamespace(request_refresh=lambda: None, build=lambda: None)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(overlay_module, "GTKOverlay", FakeGTKOverlay))
            stack.enter_context(
                patch.object(tray_module, "tray_available", lambda: True)
            )
            stack.enter_context(
                patch.object(
                    tray_module, "TrayIndicator", lambda controller: fake_indicator
                )
            )
            module, seen, logs = self.run_main("url: ws://x/stt\n")
        typing = seen["args"][2]
        self.assertEqual(typing.output_mode, "buffer")
        self.assertIsNotNone(typing.tray)
        self.assertFalse(typing.tray.menu_state()["type_mode"])
        self.assertTrue(callable(started["on_ready"]))

    def test_tray_wiring_passes_summary_request(self):
        module = load_entry_module()
        import tray as tray_module
        import overlay as overlay_module
        FakeGTKOverlay.started = {}
        fake_indicator = SimpleNamespace(request_refresh=lambda: None, build=lambda: None)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(overlay_module, "GTKOverlay", FakeGTKOverlay))
            stack.enter_context(
                patch.object(tray_module, "tray_available", lambda: True)
            )
            stack.enter_context(
                patch.object(
                    tray_module, "TrayIndicator", lambda controller: fake_indicator
                )
            )
            module, seen, logs = self.run_main(
                "url: ws://x/stt\nllm:\n  base_url: http://127.0.0.1:1/v1\n  api_key: test-key\n"
            )
        controller = seen["args"][2].tray
        self.assertIsNotNone(controller)
        controller.append("раз")
        self.assertIsNone(controller.request_summary())
        self.assertEqual(controller.menu_state()["status"], "Пересказ не удался")

    def test_tray_build_failure_forces_type_mode(self):
        module = load_entry_module()
        import tray as tray_module
        import overlay as overlay_module

        class BrokenIndicator:
            def __init__(self, controller):
                pass

            def request_refresh(self):
                pass

            def abort(self):
                pass

            def build(self):
                raise RuntimeError("no indicator")

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(overlay_module, "GTKOverlay", FakeGTKOverlay))
            stack.enter_context(
                patch.object(tray_module, "tray_available", lambda: True)
            )
            stack.enter_context(
                patch.object(tray_module, "TrayIndicator", BrokenIndicator)
            )
            module, seen, logs = self.run_main("url: ws://x/stt\n")
        typing = seen["args"][2]
        self.assertIsNone(typing.tray)
        self.assertEqual(typing.output_mode, "type")

    def test_tray_build_failure_unhooks_summary_done(self):
        module = load_entry_module()
        import tray as tray_module
        import overlay as overlay_module

        built = []

        class BrokenIndicator:
            def __init__(self, controller):
                built.append(controller)
                controller.on_summary_done = lambda text: None

            def request_refresh(self):
                pass

            def abort(self):
                pass

            def build(self):
                raise RuntimeError("no indicator")

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(overlay_module, "GTKOverlay", FakeGTKOverlay))
            stack.enter_context(
                patch.object(tray_module, "tray_available", lambda: True)
            )
            stack.enter_context(
                patch.object(tray_module, "TrayIndicator", BrokenIndicator)
            )
            module, seen, logs = self.run_main("url: ws://x/stt\n")
        controller = built[0]
        self.assertIsNone(controller.on_summary_done)
        self.assertIsNone(controller._on_change)

    def test_request_format_without_loop_is_rejected(self):
        module = load_entry_module()
        events = []
        typing = module.Typist("xdotool", None)
        typing.formatter = FakeFormatter(events)
        self.assertFalse(module.request_format(["раз"], typing, {}))
        self.assertEqual(events, [])

    def test_unknown_activation_exits_with_an_error(self):
        module, seen, logs = self.run_main(
            "url: ws://x/stt\noverlay: false\nactivation: speech\n", expect_exit=True
        )
        self.assertEqual(seen["exit_code"], 1)
        self.assertNotIn("activation", seen)
        self.assertIn("Invalid activation", logs.output[0])
