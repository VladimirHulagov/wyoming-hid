import asyncio
import time
import unittest
from unittest.mock import patch

import websockets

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


class TestResultReader(unittest.IsolatedAsyncioTestCase):
    async def test_connection_closed_propagates_from_result_reader(self):
        stt = make_stt()

        class ClosingWS:
            async def send(self, data):
                pass

            async def recv(self):
                raise websockets.ConnectionClosed(None, None)

        stt.ws = ClosingWS()
        with self.assertRaises(websockets.ConnectionClosed):
            await stt.result_reader()


class TestPushToTalk(unittest.IsolatedAsyncioTestCase):
    async def wait_for_idle(self, stt, timeout=4.0):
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
        self.assertEqual(finals, ["голосовой ввод стоп ввод"])

    async def test_word_chunk_partials_are_accumulated(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("что")
        await stt._handle_partial("можно")
        await stt._handle_partial("сделать с")
        await stt._handle_partial("улучшением")
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["что можно сделать с улучшением"])

    async def test_extended_partial_replaces_the_accumulated_tail(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await stt._handle_partial("привет как")
        await stt._handle_partial("дела")
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["привет как дела"])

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
        self.assertEqual(stt.ws.sent, ['{"type": "start"}', '{"type": "start"}', '{"type": "stop"}'])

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
        self.assertEqual(stt.ws.sent, ['{"type": "start"}', '{"type": "stop"}'])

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

    async def test_pause_finalize_needs_two_silent_ticks_while_held(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        stt.recv_timeout = 0.05
        task = asyncio.create_task(stt.result_reader())
        await asyncio.sleep(0.07)
        self.assertEqual(finals, [])
        await asyncio.sleep(0.07)
        self.assertEqual(finals, ["привет"])
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self.assertEqual(stt.state, State.DICTATING)
        self.assertTrue(stt.accepts_audio)

    async def test_late_partials_extend_the_drain(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("раз")
        await stt.release(drain=0.2)
        for word in ("два", "три", "четыре"):
            await asyncio.sleep(0.15)
            await stt._handle_partial(word)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["раз два три четыре"])

    async def test_release_fires_the_callback_and_stops_audio_at_once(self):
        released = []
        stt = make_stt(activation="ptt")
        stt._on_release = lambda: released.append(True)
        await stt.press()
        self.assertTrue(stt.accepts_audio)
        await stt.release(drain=4)
        self.assertEqual(released, [True])
        self.assertFalse(stt.accepts_audio)
        await asyncio.sleep(0.4)
        self.assertFalse(stt.accepts_audio)
        await stt.abort()

    async def test_drain_waits_out_the_audio_tail(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        started = time.monotonic()
        await stt.release(drain=0.3)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["привет"])
        self.assertGreaterEqual(time.monotonic() - started, 1.4)
        self.assertLess(time.monotonic() - started, 3.5)

    async def test_tail_partial_after_the_quiet_window_is_kept(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("раз")
        await stt.release(drain=0.2)
        await asyncio.sleep(0.3)
        await stt._handle_partial("два")
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["раз два"])

    async def test_late_server_final_extends_the_typed_phrase(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("раз")
        await stt.release(drain=0.2)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["раз"])
        await stt._handle_final("раз два")
        self.assertEqual(finals, ["раз", " два"])

    async def test_late_server_final_duplicate_is_ignored(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("раз")
        await stt.release(drain=0.2)
        await self.wait_for_idle(stt)
        await stt._handle_final("раз")
        self.assertEqual(finals, ["раз"])

    async def test_late_server_final_outside_the_window_is_ignored(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("раз")
        await stt.release(drain=0.2)
        await self.wait_for_idle(stt)
        stt._late_until = 0
        await stt._handle_final("раз два")
        self.assertEqual(finals, ["раз"])

    async def test_pause_finalize_resets_the_server_segment(self):
        finals = []
        states = []
        stt = make_stt(finals=finals, states=states, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        stt.recv_timeout = 0.05
        task = asyncio.create_task(stt.result_reader())
        await asyncio.sleep(0.07)
        self.assertEqual(stt.ws.sent, ['{"type": "start"}'])
        await asyncio.sleep(0.07)
        self.assertEqual(finals, ["привет"])
        self.assertEqual(stt.ws.sent, ['{"type": "start"}', '{"type": "start"}'])
        self.assertEqual(stt.state, State.DICTATING)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def test_mid_word_chunks_stay_spaced(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("ре")
        await stt._handle_partial("шить")
        await stt.release(drain=0.2)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["ре шить"])

    async def test_release_sends_stop_and_types_the_server_final(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        with patch("streaming.RELEASE_TAIL_S", 0.2):
            await stt.release(drain=0.05)
            await asyncio.sleep(0.3)
        self.assertIn('{"type": "stop"}', stt.ws.sent)
        await stt._handle_final("привет решить")
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["привет решить"])

    async def test_abort_types_the_phrase_in_progress(self):
        finals = []
        stt = make_stt(finals=finals, activation="ptt")
        await stt.press()
        await stt._handle_partial("привет")
        await stt.abort()
        self.assertEqual(finals, ["привет"])
        self.assertEqual(stt.state, State.IDLE)
        self.assertFalse(stt.accepts_audio)

    async def test_second_release_replaces_the_pending_drain(self):
        finals = []
        states = []
        stt = make_stt(finals=finals, states=states, activation="ptt")
        await stt.press()
        await stt._handle_partial("первая")
        await stt.release(drain=0.2)
        await stt.release(drain=0.5)
        await stt.press()
        self.assertEqual(finals, ["первая"])
        self.assertEqual(stt.state, State.DICTATING)
        await stt._handle_partial("вторая")
        await asyncio.sleep(0.3)
        self.assertEqual(stt.state, State.DICTATING)
        self.assertEqual(finals, ["первая"])
        self.assertTrue(stt.accepts_audio)
        await stt.release(drain=0.01)
        await self.wait_for_idle(stt)
        self.assertEqual(finals, ["первая", "вторая"])
        self.assertEqual(states, [State.DICTATING, State.IDLE, State.DICTATING, State.IDLE])


if __name__ == "__main__":
    unittest.main()
