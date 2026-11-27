#!/usr/bin/env python3
"""Wyoming streaming STT protocol handler with state machine."""

import asyncio
import json
import logging
import time
from enum import Enum, auto
from typing import Optional

log = logging.getLogger("wyoming-hid")

RELEASE_TAIL_S = 3.0
RELEASE_DRAIN_S = 1.0
RELEASE_CAP_S = 6.0
LATE_WINDOW_S = 6.0


class State(Enum):
    IDLE = auto()
    DICTATING = auto()


def log_task_exception(task) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error("Task failed: %s", e, exc_info=True)


class StreamingSTT:
    def __init__(
        self,
        ws,
        wake_phrase: str,
        stop_phrase: str,
        on_partial=None,
        on_final=None,
        on_state_change=None,
        defer_overlay_hide: bool = False,
        activation: str = "voice",
    ):
        self.ws = ws
        self.wake_norm = self._normalize(wake_phrase)
        self.wake_words = set(self.wake_norm.split())
        self.stop_norm = self._normalize(stop_phrase) if stop_phrase else None
        self.activation = activation
        self.state = State.IDLE
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_state_change = on_state_change
        self._defer_overlay_hide = defer_overlay_hide
        self._idle_counter = 0
        self.recv_timeout = 1.5
        self._has_typed = False
        self._running = True
        self._recent_partials = []
        self._max_partials = 5
        self._last_partial_text = ""
        self._last_partial_norm = ""
        self._accumulated = ""
        self._last_raw_norm = ""
        self._late_until = 0
        self._dictated_texts = set()
        self._wake_time = 0
        self._held = False
        self._tail_until = 0
        self._last_partial_at = 0
        self._release_task: Optional[asyncio.Task] = None

    @property
    def accepts_audio(self) -> bool:
        return self.activation != "ptt" or (
            self.state == State.DICTATING
            and (self._held or time.monotonic() < self._tail_until)
        )

    @staticmethod
    def _normalize(text: str) -> str:
        return text.lower().replace("ё", "е").strip()

    def _is_wake_remnant(self, text: str) -> bool:
        words = set(text.split())
        return bool(words & self.wake_words) or self.wake_norm in text

    def _set_state(self, new_state: State):
        if self.state != new_state:
            old = self.state
            self.state = new_state
            log.info("State: %s -> %s", old.name, new_state.name)
            if self._on_state_change:
                self._on_state_change(old, new_state)

    async def send_audio(self, chunk: bytes):
        await self.ws.send(chunk)

    async def start_session(self):
        await self.ws.send(json.dumps({"type": "start"}))

    async def press(self):
        self._cancel_release()
        if self.state == State.DICTATING:
            await self._end_session()
        await self.ws.send(json.dumps({"type": "start"}))
        self._begin_session()

    async def release(self, drain: float = RELEASE_DRAIN_S):
        self._cancel_release()
        if self.state != State.DICTATING:
            return
        self._held = False
        self._tail_until = time.monotonic() + RELEASE_TAIL_S
        self._last_partial_at = time.monotonic()
        self._release_task = asyncio.create_task(self._drain_and_end(drain))
        self._release_task.add_done_callback(log_task_exception)

    async def abort(self):
        self._cancel_release()
        if self.state == State.DICTATING:
            await self._end_session()

    def _cancel_release(self):
        if self._release_task is not None:
            self._release_task.cancel()
            self._release_task = None

    async def _drain_and_end(self, drain: float):
        started = time.monotonic()
        last_seen = self._last_partial_at
        tail_end = started + RELEASE_TAIL_S
        quiet_at = started + drain
        deadline = started + RELEASE_CAP_S
        while time.monotonic() < min(max(tail_end, quiet_at), deadline):
            await asyncio.sleep(0.1)
            if self._last_partial_at > last_seen:
                last_seen = self._last_partial_at
                quiet_at = self._last_partial_at + drain
        await self._end_session()

    def _begin_session(self):
        self._idle_counter = 0
        self._has_typed = False
        self._last_partial_text = ""
        self._last_partial_norm = ""
        self._accumulated = ""
        self._last_raw_norm = ""
        self._late_until = 0
        self._dictated_texts.clear()
        self._recent_partials.clear()
        self._held = True
        self._last_partial_at = time.monotonic()
        self._set_state(State.DICTATING)

    async def _end_session(self):
        if self.state != State.DICTATING:
            return
        self._held = False
        await self._finalize_utterance()
        self._dictated_texts.clear()
        if self.activation == "ptt" and self._last_raw_norm:
            self._late_until = time.monotonic() + LATE_WINDOW_S
        self._set_state(State.IDLE)

    async def result_reader(self, idle_timeout_chunks: int = 6):
        finalize_chunks = 2 if self.activation == "ptt" else 1
        try:
            while self._running:
                try:
                    raw = await asyncio.wait_for(self.ws.recv(), timeout=self.recv_timeout)
                except asyncio.TimeoutError:
                    if self.state == State.DICTATING:
                        self._idle_counter += 1
                        if (
                            self._idle_counter == 1
                            and self.activation == "ptt"
                            and self._held
                        ):
                            await self.ws.send(json.dumps({"type": "start"}))
                            log.info("Pause: server segment reset")
                        if self._idle_counter >= finalize_chunks:
                            in_grace = (
                                self.activation != "ptt"
                                and time.monotonic() - self._wake_time < 3.0
                            )
                            if self._last_partial_text and not in_grace:
                                await self._finalize_utterance()
                            elif not self._last_partial_text and self.activation != "ptt":
                                self._set_state(State.IDLE)
                                self._dictated_texts.clear()
                            self._idle_counter = 0
                    continue

                try:
                    result = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                msg_type = result.get("type", "")
                text = result.get("text", "").strip()
                if not text:
                    continue

                if msg_type == "partial":
                    await self._handle_partial(text)
                elif msg_type == "transcript":
                    is_final = result.get("is_final", True)
                    if not is_final:
                        await self._handle_partial(text)
                    else:
                        await self._handle_final(text)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error("result_reader error: %s", e)

    async def _handle_partial(self, text: str):
        norm = self._normalize(text)
        ptt = self.activation == "ptt"

        self._recent_partials.append(norm)
        if len(self._recent_partials) > self._max_partials:
            self._recent_partials.pop(0)
        combined = " ".join(self._recent_partials)

        if self.state == State.IDLE:
            if ptt:
                log.debug("Ignored partial in idle: '%s'", text)
                return
            if self.wake_norm in norm or self.wake_norm in combined:
                self._set_state(State.DICTATING)
                self._idle_counter = 0
                self._has_typed = False
                self._last_partial_text = ""
                self._last_partial_norm = ""
                self._accumulated = ""
                self._dictated_texts.clear()
                self._recent_partials.clear()
                self._wake_time = time.monotonic()
                log.info("Wake detected: '%s' (combined: '%s')", text, combined)
                if self._on_partial:
                    self._on_partial("🎤 ...")
                return
            else:
                log.debug("Ignored partial: '%s'", text)
                return

        if self.state == State.DICTATING:
            if norm == self._last_partial_norm:
                return

            self._idle_counter = 0

            if not ptt:
                if self.stop_norm and (self.stop_norm in norm or self.stop_norm in combined):
                    if self._last_partial_text and not self._is_wake_remnant(self._last_partial_text):
                        await self._finalize_utterance()
                    self._set_state(State.IDLE)
                    self._dictated_texts.clear()
                    self._recent_partials.clear()
                    return

                in_grace = time.monotonic() - self._wake_time < 3.0
                if in_grace:
                    if self._on_partial:
                        self._on_partial("🎤 " + text)
                    return

                if self._is_wake_remnant(text):
                    log.debug("Skipping wake remnant: '%s'", text)
                    return

            if norm in self._dictated_texts:
                log.debug("Skipping already typed: '%s'", text)
                return

            if self._last_partial_text and text.startswith(self._last_partial_text):
                head = self._accumulated[: len(self._accumulated) - len(self._last_partial_text)]
                self._accumulated = head + text
            else:
                self._accumulated = f"{self._accumulated} {text}".strip()

            self._last_partial_text = text
            self._last_partial_norm = norm
            self._last_partial_at = time.monotonic()
            log.debug("Partial: '%s' (accumulated: '%s')", text, self._accumulated)

            if self._on_partial:
                self._on_partial(text)

    async def _finalize_utterance(self):
        text = self._accumulated or self._last_partial_text
        if not text:
            return
        if self.activation != "ptt" and self._is_wake_remnant(text):
            self._accumulated = ""
            self._last_partial_text = ""
            return

        self._dictated_texts.add(self._normalize(text))
        self._last_raw_norm = self._normalize(text)
        self._accumulated = ""
        self._last_partial_text = ""
        self._last_partial_norm = ""

        typed_text = text
        if self._has_typed:
            typed_text = " " + typed_text
        if self._on_final:
            self._on_final(typed_text)
        self._has_typed = True

        if self._on_partial and not self._defer_overlay_hide:
            self._on_partial("")

        log.info("Finalized: '%s'", text)

    async def _handle_final(self, text: str):
        norm = self._normalize(text)
        ptt = self.activation == "ptt"

        if self.state == State.IDLE:
            if not ptt and self.wake_norm in norm:
                self._set_state(State.DICTATING)
                self._idle_counter = 0
                self._has_typed = False
                self._dictated_texts.clear()
                return
            if ptt and time.monotonic() < self._late_until:
                if norm == self._last_raw_norm or not norm:
                    log.debug("Ignored duplicate late final: '%s'", text)
                    return
                if norm.startswith(self._last_raw_norm):
                    remainder = text[len(text) - (len(norm) - len(self._last_raw_norm)):]
                    self._dictated_texts.add(norm)
                    self._late_until = 0
                    typed_text = " " + remainder.lstrip()
                    if self._on_final:
                        self._on_final(typed_text)
                    self._has_typed = True
                    log.info("Late final extends the phrase: '%s'", remainder)
                    return
                log.warning("Ignored divergent late final: '%s'", text)
                return
            if ptt:
                log.debug("Ignored late final out of window: '%s'", text)
                return

        if self.state == State.DICTATING:
            self._idle_counter = 0

            if not ptt:
                if self.stop_norm and self.stop_norm in norm:
                    self._set_state(State.IDLE)
                    self._dictated_texts.clear()
                    self._recent_partials.clear()
                    return

                if self._is_wake_remnant(text):
                    return

            if norm in self._dictated_texts:
                return

            self._dictated_texts.add(norm)

            typed_text = text
            if self._has_typed:
                typed_text = " " + typed_text
            if self._on_final:
                self._on_final(typed_text)
            self._has_typed = True
            self._accumulated = ""
            self._last_partial_text = ""
            self._last_partial_norm = ""

            if self._on_partial and not self._defer_overlay_hide:
                self._on_partial("")

            log.info("Final (from server): '%s'", text)
            await self.ws.send(json.dumps({"type": "start"}))

    def stop(self):
        self._running = False
