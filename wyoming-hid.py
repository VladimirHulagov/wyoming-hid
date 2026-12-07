#!/usr/bin/env python3
"""Stream microphone audio to STT WebSocket server and type recognized text."""

import argparse
import asyncio
import base64
import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

os.environ.setdefault("ALSA_PCM_PLUGINS", "")
os.environ.setdefault("JACK_NO_START_SERVER", "1")

import audioop
import pyaudio
import websockets
import yaml

from overlay import GTKOverlay
from streaming import State, StreamingSTT, log_task_exception
from tray import TrayController
from llm_formatter import build_formatter

try:
    ctypes.cdll.LoadLibrary("libasound.so.2").snd_lib_error_set_handler(None)
except Exception:
    pass

_devnull = open(os.devnull, "w")
_old_stderr = os.dup(2)
os.dup2(_devnull.fileno(), 2)

import pyaudio

os.dup2(_old_stderr, 2)
os.close(_old_stderr)
_devnull.close()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("wyoming-hid")

DEFAULT_CONFIG = Path(__file__).parent / "config.yaml"

NATIVE_RATE = 44100
TARGET_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2
NATIVE_CHUNK = 4410
SEND_CHUNK_MS = 100
SEND_SAMPLES = TARGET_RATE * SEND_CHUNK_MS // 1000
SEND_BYTES = SEND_SAMPLES * SAMPLE_WIDTH

PING_INTERVAL_S = 30.0
PING_TIMEOUT_S = 20.0

ACTIVATIONS = ("ptt", "voice")


def load_config(config_path: Path) -> dict:
    if config_path.exists():
        with open(config_path) as f:
            return yaml.safe_load(f) or {}
    return {}


def type_text(text: str, method: str = "xdotool"):
    if not text.strip():
        return
    log.info("Typing: %s", text)
    try:
        if method == "xdotool":
            subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", text],
                check=True,
                timeout=10,
            )
        elif method == "ydotool":
            subprocess.run(
                ["ydotool", "type", "--key-delay", "0", text],
                check=True,
                timeout=10,
            )
    except FileNotFoundError:
        log.error("Typing tool '%s' not found", method)
    except subprocess.TimeoutExpired:
        log.error("Typing timed out")
    except subprocess.CalledProcessError as e:
        log.error("Typing failed: %s", e)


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


def request_format(raws, typing, loop_holder) -> bool:
    loop = loop_holder.get("loop")
    if loop is None or not raws:
        if raws:
            log.warning("Format request dropped: the loop is not running")
        return False

    def submit_all():
        formatter = typing.formatter
        if formatter is None:
            return
        for raw in raws:
            formatter.submit(raw)

    loop.call_soon_threadsafe(submit_all)
    return True


def request_summary(text, typing, loop_holder) -> bool:
    loop = loop_holder.get("loop")
    if loop is None or not text.strip():
        if text.strip():
            log.warning("Summary request dropped: the loop is not running")
        return False

    def summarize():
        formatter = typing.formatter
        tray = typing.tray
        if formatter is None or tray is None:
            return
        task = loop.create_task(formatter.summarize(text))

        def done(task):
            try:
                summary = task.result()
            except Exception:
                log.exception("llm: summary failed")
                tray.summary_failed()
                return
            tray.set_summary_result(summary)

        task.add_done_callback(done)

    loop.call_soon_threadsafe(summarize)
    return True


class Typist:
    LISTENING_MARK = "🎤 ..."

    def __init__(
        self, method: str, overlay, gate_while_listening: bool = False,
        mute_audio: bool = True, tray=None, output_mode: str = "buffer",
        llm_timing: str = "immediate",
    ):
        self.method = method
        self.overlay = overlay
        self.gate_while_listening = gate_while_listening
        self.mute_audio = mute_audio
        self.tray = tray
        if tray is None and output_mode == "buffer":
            output_mode = "type"
        self.output_mode = output_mode
        self.llm_timing = llm_timing
        self._muted_by_dictation = False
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
        if self.formatter and (self.output_mode == "type" or self.llm_timing == "immediate"):
            self.formatter.submit(text)
        elif self.output_mode == "buffer" and self.tray:
            self.tray.append(text.strip())
        elif not self._gate.is_set():
            self._deferred.append(text)
        else:
            self(text)

    def on_state_change(self, old: State, new_state: State):
        if new_state == State.DICTATING:
            self.listening = True
            if self.gate_while_listening:
                self._gate.clear()
            self._mute_for_dictation()
        elif new_state == State.IDLE:
            self.listening = False
            self.live_partial = False
            self.restore_audio()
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

    def restore_audio(self):
        if not self._muted_by_dictation:
            return
        self._muted_by_dictation = False
        set_sink_mute(False)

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
        tray = self.tray
        if tray and tray.buffer.has_pending():
            tray.replace_oldest_pending(text.strip())
            self.hide_if_idle()
            return
        if self.output_mode == "buffer" and tray:
            tray.append(text.strip(), formatted=True)
            self.hide_if_idle()
            return
        if not self._gate.is_set():
            log.debug("Typing waits for the session to end: %r", text)
        self._gate.wait()
        type_text(text, self.method)
        self.hide_if_idle()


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

    def cancel_key_task(self):
        if self._key_task is not None:
            self._key_task.cancel()
            self._key_task = None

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
    ping_interval: float = PING_INTERVAL_S,
    loop_holder=None,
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
    if loop_holder is not None:
        loop_holder["loop"] = loop

    try:
        while not shutting_down:
            try:
                async with websockets.connect(
                    ws_url,
                    extra_headers=extra_headers,
                    ping_interval=ping_interval,
                    ping_timeout=PING_TIMEOUT_S,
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
                        on_release=typing.restore_audio,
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
                            if result_task.done():
                                result_task.result()
                                raise ConnectionError("result reader exited")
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
                        except (websockets.WebSocketException, ConnectionError, OSError):
                            pass
                        if key_dispatcher is not None:
                            key_dispatcher.stt = None
                            key_dispatcher.cancel_key_task()
                            await stt.abort()
                        else:
                            typing.restore_audio()
                        mic_stop.set()
                        mic_thread.join(timeout=2)
                        if mic_thread.is_alive():
                            log.warning("mic_reader did not stop")
                        stream.stop_stream()
                        stream.close()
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
        if loop_holder is not None:
            loop_holder["loop"] = None
        if typing.formatter:
            typing.open_gate()
            await typing.formatter.close()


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
        logging.getLogger("websockets").setLevel(logging.WARNING)

    cfg = load_config(Path(args.config))

    activation = str(cfg.get("activation", "voice")).lower()
    if activation not in ACTIVATIONS:
        log.error("Invalid activation %r: expected 'ptt' or 'voice'", cfg.get("activation"))
        sys.exit(1)
    ptt = activation == "ptt"

    output_mode = str(cfg.get("output", "buffer")).lower()
    if output_mode not in ("buffer", "type"):
        log.error("Invalid output %r: expected 'buffer' or 'type'", cfg.get("output"))
        sys.exit(1)
    llm_timing = str(cfg.get("llm_timing", "immediate")).lower()
    if llm_timing not in ("immediate", "manual"):
        log.error(
            "Invalid llm_timing %r: expected 'immediate' or 'manual'",
            cfg.get("llm_timing"),
        )
        sys.exit(1)
    loop_holder = {}

    ws_url = args.url or cfg.get("url", "ws://localhost:8080/stt")
    user = args.user or cfg.get("user", "")
    password = args.password or cfg.get("password", "")
    typing_method = args.method or cfg.get("method", "xdotool")
    wake_phrase = "" if ptt else cfg.get("wake_phrase", "голосовой ввод")
    stop_phrase = "" if ptt else cfg.get("stop_phrase", "стоп ввод")
    idle_timeout = float(cfg.get("idle_timeout", 15))
    ping_interval = float(cfg.get("ping_interval", PING_INTERVAL_S))
    use_overlay = not args.no_overlay and cfg.get("overlay", True)
    mute_audio = bool(cfg.get("mute_audio", True))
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
            log.info("Overlay started")
        except Exception as e:
            log.warning("Overlay failed, falling back to console: %s", e)
            overlay = None

    typing = Typist(
        typing_method, overlay, gate_while_listening=ptt,
        mute_audio=mute_audio, output_mode=output_mode, llm_timing=llm_timing,
    )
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

    tray = None
    indicator = None
    if overlay is not None:
        try:
            from tray import TrayIndicator, tray_available

            if tray_available():
                controller = TrayController(
                    has_formatter=formatter is not None,
                    output_type_mode=(output_mode == "type"),
                    llm_immediate=(llm_timing == "immediate"),
                    on_output_mode=lambda type_mode: setattr(
                        typing, "output_mode", "type" if type_mode else "buffer"
                    ),
                    on_llm_timing=lambda immediate: setattr(
                        typing, "llm_timing", "immediate" if immediate else "manual"
                    ),
                    on_format_request=lambda raws: request_format(raws, typing, loop_holder),
                    on_summary_request=lambda text: request_summary(text, typing, loop_holder),
                )
                indicator = TrayIndicator(controller)
                controller._on_change = indicator.request_refresh

                def build_indicator():
                    indicator.build()

                def on_build_failed():
                    indicator.abort()
                    typing.tray = None
                    typing.output_mode = "type"
                    controller._on_change = None
                    controller.on_summary_done = None

                def build_guarded():
                    try:
                        build_indicator()
                    except Exception:
                        log.exception("Tray indicator failed to build")
                        on_build_failed()

                typing.tray = controller
                typing.output_mode = output_mode
                overlay.start(on_ready=build_guarded)
                tray = controller
        except Exception:
            log.exception("Tray is unavailable")
    if overlay is not None and tray is None:
        overlay.start()
    if tray is None and output_mode == "buffer":
        log.warning("Tray is unavailable: typing at the cursor")
        typing.output_mode = "type"

    try:
        asyncio.run(run_streaming(
            ws_url, auth, typing,
            wake_phrase=wake_phrase,
            stop_phrase=stop_phrase,
            idle_timeout=idle_timeout,
            activation=activation,
            key_monitor=key_monitor,
            key_dispatcher=key_dispatcher,
            ping_interval=ping_interval,
            loop_holder=loop_holder,
        ))
    except KeyboardInterrupt:
        pass
    finally:
        if key_monitor is not None:
            key_monitor.stop()


if __name__ == "__main__":
    main()
