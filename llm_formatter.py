#!/usr/bin/env python3
"""Format finalized dictation utterances with an LLM before typing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import string
import time
import unicodedata
from collections import deque
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Optional, Sequence

DEFAULT_BASE_URL = "https://api.z.ai/api/coding/paas/v4"
DEFAULT_MODEL = "glm-5.3-flash"
DEFAULT_TIMEOUT = 8.0
DEFAULT_CONCURRENCY = 4
DEFAULT_CONTEXT_UTTERANCES = 2
COOLDOWN_AFTER = 3
COOLDOWN_SECONDS = 60.0

FILLERS = frozenset("ну вот а да угу ага это то и же там тут".split())
MUST_KEEP = frozenset(("не", "ни"))
MIN_TOKEN_LEN = 3
FUZZY_MIN_LEN = 4
FUZZY_RATIO = 0.6
FAITHFUL_RATIO = 0.9
EXTRA_DIVISOR = 7
MAX_OUTPUT_FACTOR = 2.5
MAX_OUTPUT_EXTRA = 20
SENTENCE_FINAL = ".!?…"
CLOSERS = "\"'»)]}❞“”„"
AUTH_STORE_PATH = Path("~/.local/share/opencode/auth.json").expanduser()
AUTH_STORE_PROVIDER = "zai-coding-plan"
LEAD_PUNCT = frozenset(string.punctuation)

log = logging.getLogger("wyoming-hid")

_TOKEN_RE = re.compile(r"[а-яёa-z0-9]+", re.IGNORECASE)


def _tokens(text: str) -> list[str]:
    return [token.replace("ё", "е") for token in _TOKEN_RE.findall(text.lower())]


def _content_words(text: str) -> list[str]:
    return [token for token in _tokens(text) if token not in FILLERS]


def _has_digits(text: str) -> bool:
    return any(ch.isdigit() for ch in text)


def _is_negation(token: str) -> bool:
    return token in MUST_KEEP or (len(token) >= 5 and token.startswith(("не", "ни")))


def _match(word: str, token: str) -> bool:
    if word == token:
        return True
    if _has_digits(word) or _has_digits(token):
        return False
    if _is_negation(word) != _is_negation(token):
        return False
    if len(word) >= MIN_TOKEN_LEN and len(token) >= MIN_TOKEN_LEN:
        if word in token or token in word:
            return True
    if len(word) >= FUZZY_MIN_LEN and len(token) >= FUZZY_MIN_LEN:
        return SequenceMatcher(None, word, token).ratio() >= FUZZY_RATIO
    return False


def looks_faithful(raw: str, out: str) -> bool:
    if len(out) > MAX_OUTPUT_FACTOR * len(raw) + MAX_OUTPUT_EXTRA:
        return False
    if any(
        unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        for ch in out
    ):
        return False
    raw_words = _content_words(raw)
    if not raw_words:
        return not _content_words(out)
    out_tokens = _tokens(out)
    if any(word in raw_words and word not in out_tokens for word in MUST_KEEP):
        return False
    if sum(1 for token in out_tokens if _is_negation(token)) > sum(
        1 for word in raw_words if _is_negation(word)
    ):
        return False
    counted = [w for i, w in enumerate(raw_words) if i == 0 or w != raw_words[i - 1]]
    matched, used = 0, set()
    for word in counted:
        for index, token in enumerate(out_tokens):
            if index not in used and _match(word, token):
                matched += 1
                used.add(index)
                break
    if matched / len(counted) < FAITHFUL_RATIO:
        return False
    long_out = [t for t in out_tokens if len(t) >= MIN_TOKEN_LEN and t not in FILLERS]
    extra = [t for t in long_out if not any(_match(t, word) for word in raw_words)]
    return len(extra) <= min(len(long_out) // EXTRA_DIVISOR, 1)


def ends_sentence(text: str) -> bool:
    text = text.rstrip()
    while text and text[-1] in CLOSERS:
        text = text[:-1]
    return bool(text) and text[-1] in SENTENCE_FINAL


def separator(prev: Optional[str], new: str) -> str:
    if prev is None:
        return ""
    if new[:1] in LEAD_PUNCT:
        return ""
    return " "


def normalize(prev: Optional[str], text: str) -> str:
    text = text.strip()
    if prev is not None:
        if ends_sentence(prev) and text[:1].islower():
            text = text[0].upper() + text[1:]
        text = separator(prev, text) + text
    return text


SYSTEM_PROMPT = (
    "Ты — редактор голосового ввода. На входе — фраза, распознанная из речи: без пунктуации, "
    "со словами-паразитами и, возможно, со слитными словами. Оформи её в связный читаемый русский "
    "текст: поставь знаки препинания и заглавные буквы, раздели слитные слова, убери слова-паразиты "
    "(ну, вот, да-да, угу, ага; «а» — только если это не союз) и бессмысленные повторы соседних слов. "
    "Союзы, предлоги и ответы «да»/«нет» сохраняй. Очевидные ошибки распознавания исправляй, "
    "остальное не переписывай. "
    "Ничего не добавляй и не придумывай: все содержательные слова фразы должны остаться. Если фраза "
    "неразборчива — верни её без изменений. Если уже напечатанного текста нет или он заканчивается "
    "знаком конца предложения, начни с заглавной буквы; иначе — со строчной. Блок «Уже напечатанный "
    "текст» приведён только для ориентира: не повторяй его и не изменяй. Не рассуждай. Выводи только "
    "готовый текст новой реплики в одну строку, без пояснений, кавычек и разметки."
)


def build_messages(raw: str, context: Sequence[str]) -> list[dict]:
    lines = []
    if context:
        lines.append("Уже напечатанный текст:")
        lines.extend(entry.strip() for entry in context)
        lines.append("")
    lines.append("Новая реплика без пунктуации:")
    lines.append(raw.strip())
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


SUMMARY_SYSTEM_PROMPT = (
    "Ты — редактор голосовых заметок. На входе — последовательность фраз, распознанных из речи, "
    "по одной в строке. Составь краткий связный пересказ: сохрани все факты, имена, числа и порядок "
    "событий, убери слова-паразиты, повторы и оговорки. Не придумывай ничего нового. Отвечай "
    "по-русски. Выведи только текст пересказа, без вступлений, кавычек и разметки."
)


def build_summary_messages(text: str) -> list[dict]:
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": text.strip()},
    ]


class LLMConfigError(Exception):
    pass


def resolve_api_key(explicit: Optional[str] = None, allow_auth_store: bool = True) -> str:
    for candidate, source in ((explicit, "config"), (os.environ.get("ZAI_API_KEY"), "env")):
        if isinstance(candidate, str) and candidate.strip():
            log.info("llm: API key source: %s", source)
            return candidate.strip()
    if allow_auth_store:
        try:
            if AUTH_STORE_PATH.is_file():
                data = json.loads(AUTH_STORE_PATH.read_text(encoding="utf-8"))
                entry = data.get(AUTH_STORE_PROVIDER) if isinstance(data, dict) else None
                key = entry.get("key") if isinstance(entry, dict) else None
                if isinstance(key, str) and key.strip():
                    log.info("llm: API key source: opencode auth store")
                    return key.strip()
        except (OSError, ValueError) as e:
            log.warning("Could not read %s (%s)", AUTH_STORE_PATH, type(e).__name__)
    raise LLMConfigError(
        "No API key: set llm.api_key in config.yaml, export ZAI_API_KEY or log in to opencode"
    )


OnText = Callable[[str], None]


class LLMError(Exception):
    pass


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = DEFAULT_TIMEOUT):
        import aiohttp
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._session: Optional[aiohttp.ClientSession] = None

    def start(self) -> None:
        import aiohttp
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                headers={"Authorization": f"Bearer {self.api_key}"},
            )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _chat(self, messages: list[dict], max_tokens: int) -> str:
        if self._session is None:
            raise LLMError("client is not started")
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "stream": False,
            "thinking": {"type": "disabled"},
        }
        try:
            async with self._session.post(self.base_url + "/chat/completions", json=body) as resp:
                if resp.status != 200:
                    raise LLMError(
                        f"HTTP {resp.status}: {(await resp.text(errors='replace'))[:200]}"
                    )
                payload = await resp.read()
        except asyncio.TimeoutError as e:
            raise LLMError(f"timeout after {self.timeout:.1f}s") from e
        except LLMError:
            raise
        except Exception as e:
            raise LLMError(str(e)) from e
        try:
            data = json.loads(payload)
        except ValueError as e:
            raise LLMError(f"malformed JSON in response: {e}") from e
        return _extract_content(data)

    async def format(self, raw: str, context: Sequence[str]) -> str:
        return await self._chat(build_messages(raw, context), 512)

    async def summarize(self, text: str) -> str:
        return await self._chat(build_summary_messages(text), 1024)


def _extract_content(data: object) -> str:
    summary = str(data)[:200]
    if not isinstance(data, dict):
        raise LLMError(f"unexpected response: {summary}")
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(choice, dict):
        raise LLMError(f"unexpected response: {summary}")
    finish_reason = choice.get("finish_reason")
    if finish_reason != "stop":
        raise LLMError(f"unexpected finish_reason: {finish_reason}")
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise LLMError(f"unexpected response: {summary}")
    if not content.strip():
        raise LLMError("empty content")
    return content.strip()


class OrderedFormatter:
    def __init__(
        self,
        client: LLMClient,
        on_text: OnText,
        timeout: float = DEFAULT_TIMEOUT,
        concurrency: int = DEFAULT_CONCURRENCY,
        context_utterances: int = DEFAULT_CONTEXT_UTTERANCES,
        cooldown_after: int = COOLDOWN_AFTER,
        cooldown_seconds: float = COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.timeout = timeout
        self.concurrency = concurrency
        self.context_size = context_utterances
        self._on_text = on_text
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._context: deque[str] = deque(maxlen=max(0, context_utterances))
        self._cooldown_after = cooldown_after
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._pending: dict[int, tuple[str, asyncio.Task]] = {}
        self._next_seq = 0
        self._consumer: Optional[asyncio.Task] = None
        self._current: Optional[tuple[int, str, asyncio.Task]] = None
        self._typing: Optional[asyncio.Task] = None
        self._tails: dict[int, Optional[str]] = {0: None}
        self._session_start = 0
        self._failures = 0
        self._disabled_until: Optional[float] = None
        self._closed = False

    @property
    def pending_count(self) -> int:
        return len(self._pending) + (1 if self._current is not None else 0)

    def submit(self, raw: str) -> int:
        if self._closed:
            log.warning("llm: formatter is closed, typing raw: %r", raw)
            asyncio.get_running_loop().create_task(asyncio.to_thread(self._on_text, raw))
            return -1
        self.client.start()
        seq = self._next_seq
        self._next_seq += 1
        self._pending[seq] = (raw, asyncio.create_task(self._process(seq, raw)))
        if self._consumer is None:
            self._consumer = asyncio.create_task(self._run())
        return seq

    async def summarize(self, text: str) -> str:
        if self._closed:
            raise LLMError("formatter is closed")
        self.client.start()
        return await asyncio.wait_for(self.client.summarize(text), self.timeout)

    def reset(self) -> None:
        self._context.clear()
        self._tails[self._next_seq] = None
        self._session_start = self._next_seq

    def _in_cooldown(self) -> bool:
        until = self._disabled_until
        if until is None:
            return False
        if self._clock() >= until:
            self._disabled_until = None
            self._failures = 0
            return False
        return True

    async def _process(self, seq: int, raw: str) -> Optional[str]:
        t_submit = self._clock()
        if self._in_cooldown():
            log.info("llm: seq=%d skipped (cooldown), typing raw", seq)
            return None
        async with self._sem:
            if self._in_cooldown():
                log.info("llm: seq=%d skipped (cooldown), typing raw", seq)
                return None
            waited = self._clock() - t_submit
            t_start = self._clock()
            try:
                text = await asyncio.wait_for(
                    self.client.format(raw, list(self._context)), self.timeout
                )
            except asyncio.TimeoutError:
                self._register_failure(seq, f"timeout after {self.timeout:.1f}s")
                return None
            except LLMError as e:
                self._register_failure(seq, str(e))
                return None
            except Exception as e:
                self._register_failure(seq, repr(e))
                return None
        api = self._clock() - t_start
        total = self._clock() - t_submit
        faithful = False
        try:
            text = text.strip() if isinstance(text, str) else ""
            if text:
                faithful = await asyncio.to_thread(looks_faithful, raw, text)
        except Exception:
            log.exception("llm: seq=%d validation failed", seq)
            faithful = False
        if not faithful:
            log.warning(
                "llm: seq=%d wait=%.2fs api=%.2fs total=%.2fs rejected, typing raw",
                seq, waited, api, total,
            )
            return None
        self._failures = 0
        log.info(
            "llm: seq=%d wait=%.2fs api=%.2fs total=%.2fs formatted",
            seq, waited, api, total,
        )
        return text

    def _register_failure(self, seq: int, error: str) -> None:
        self._failures += 1
        log.warning("llm: seq=%d failed (%s), typing raw", seq, error)
        if self._failures >= self._cooldown_after:
            self._disabled_until = self._clock() + self._cooldown_seconds
            self._failures = 0
            log.warning(
                "llm: %d failures in a row, formatting paused for %.0fs",
                self._cooldown_after, self._cooldown_seconds,
            )

    async def _run(self) -> None:
        try:
            while self._pending:
                seq = min(self._pending)
                raw, task = self._pending.pop(seq)
                self._current = (seq, raw, task)
                try:
                    formatted = await task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("llm: seq=%d failed unexpectedly", seq)
                    formatted = None
                self._current = None
                await self._emit(formatted if formatted is not None else raw, seq)
        finally:
            self._consumer = None

    async def _emit(self, text: str, seq: int) -> None:
        start = max(s for s in self._tails if s <= seq)
        out = normalize(self._tails[start], text)
        self._tails[start] = out
        if start == self._session_start and self._context.maxlen:
            self._context.append(out)
        typing_task = asyncio.ensure_future(asyncio.to_thread(self._on_text, out))
        self._typing = typing_task
        try:
            await asyncio.shield(typing_task)
        except Exception:
            log.exception("llm: typing failed, text dropped: %r", out)
        finally:
            if typing_task.done():
                self._typing = None

    async def close(self) -> None:
        self._closed = True
        consumer, self._consumer = self._consumer, None
        if consumer is not None:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        typing_task, self._typing = self._typing, None
        if typing_task is not None:
            await asyncio.gather(typing_task, return_exceptions=True)
        if self._current is not None:
            seq, raw, task = self._current
            self._current = None
            task.cancel()
            await self._emit(raw, seq)
        for seq in sorted(self._pending):
            raw, task = self._pending.pop(seq)
            task.cancel()
            await self._emit(raw, seq)
        await self.client.close()


def build_formatter(llm_cfg: Optional[object], on_text: OnText) -> Optional[OrderedFormatter]:
    if not isinstance(llm_cfg, dict):
        return None
    enabled = llm_cfg.get("enabled", True)
    if enabled is not True and str(enabled).strip().lower() not in ("true", "yes", "on"):
        return None
    base_url = llm_cfg.get("base_url") or DEFAULT_BASE_URL
    try:
        timeout = float(llm_cfg.get("timeout", DEFAULT_TIMEOUT))
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        api_key = resolve_api_key(
            llm_cfg.get("api_key"), allow_auth_store=base_url == DEFAULT_BASE_URL
        )
        return OrderedFormatter(
            LLMClient(
                base_url=base_url,
                api_key=api_key,
                model=llm_cfg.get("model") or DEFAULT_MODEL,
                timeout=timeout,
            ),
            on_text,
            timeout=timeout,
            concurrency=max(1, int(llm_cfg.get("concurrency", DEFAULT_CONCURRENCY))),
            context_utterances=max(0, int(llm_cfg.get("context_utterances", DEFAULT_CONTEXT_UTTERANCES))),
        )
    except ImportError:
        log.error("LLM formatting is off: aiohttp is not installed")
        return None
    except (LLMConfigError, AttributeError, TypeError, ValueError) as e:
        if isinstance(e, LLMConfigError):
            log.error("LLM formatting is off: %s", e)
        else:
            log.error("LLM formatting is off: invalid llm configuration (%s)", type(e).__name__)
        return None
