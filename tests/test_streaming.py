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
