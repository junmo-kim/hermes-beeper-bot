"""Send private alerts and reports to a fixed Telegram DM.

Environment values override both the configured token and the chat ID."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from gateway.platforms._shared import extra_or_secret

log = logging.getLogger(__name__)

DEFAULT_TG_API = "https://api.telegram.org"
REQUEST_TIMEOUT = 15.0
# Telegram's sendMessage text cap: a longer report/alert is split at line
# boundaries instead of failing with HTTP 400 forever (report_retry).
TG_TEXT_LIMIT = 4096
# Telegram DM targets are positive numeric ids; groups (-100…), supergroups,
# channels and @usernames are rejected rather than silently mis-delivered.
_TG_DM_TARGET = re.compile(r"[1-9][0-9]*")
# notify_status outcomes: a send succeeded, failed PERMANENTLY (Telegram 4xx the
# retry cannot heal: 400 bad request, 401 bad token, 403 bot blocked by the
# user, 404 unknown chat), or failed transiently (network, 5xx, 429) and may
# succeed on a later tick.
STATUS_SENT = "sent"
STATUS_PERMANENT = "permanent"
STATUS_TRANSIENT = "transient"
_TG_PERMANENT_4XX = (400, 401, 403, 404)
_PARTIAL_MEMORY_MAX = 8  # bounded multi-part retry memory (oldest texts forgotten first)


def _utf16_len(text: str) -> int:
    """Telegram counts message length in UTF-16 code units: every code point
    above the BMP (emoji, most symbols with modifiers) counts as TWO units.
    Hermes' own Telegram path measures the same way (``utf16_len``)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _split_for_telegram(text: str, limit: int = TG_TEXT_LIMIT) -> list:
    """Split *text* into parts that each fit Telegram's per-message cap, measured
    in UTF-16 code units (never code points — a part of 4096 code points full of
    emoji exceeds the cap and is refused), at line boundaries when possible:
    every part ends at a newline, or is hard-split when one single line outgrows
    the cap alone. Rejoining the parts with single newlines restores the original
    whenever every split landed on a line boundary (the report bodies are
    line-oriented; a 4096+-unit single line is the documented degenerate case)."""
    if _utf16_len(text) <= limit:
        return [text]
    parts: list = []
    while _utf16_len(text) > limit:
        cut = -1     # index of the last newline inside the cap
        used = 0     # UTF-16 units consumed so far
        for index, char in enumerate(text):
            used += 2 if ord(char) > 0xFFFF else 1
            if used > limit:
                break
            if char == "\n":
                cut = index
        if cut <= 0:
            # No line boundary in range: hard-split at the cap (never between the
            # halves of a surrogate pair), and the split consumes NO separator —
            # ``text[end:]`` here would eat one character per hard split forever
            # ("" join must restore the original).
            used = 0
            end = len(text)
            for i, char in enumerate(text):
                width = 2 if ord(char) > 0xFFFF else 1
                if used + width > limit:
                    end = i
                    break
                used += width
            parts.append(text[:end])
            text = text[end:]
            continue
        parts.append(text[:cut])
        text = text[cut + 1:]  # the consumed newline is what the join restores
    if text:
        parts.append(text)
    return parts


def _setting(scope: dict, key: str, env: str, default: str = "") -> str:
    """Env wins over the extra scope, matching the platform's beeper_url/token rule
    (profile-scoped secrets, blank-is-unset)."""
    return str(extra_or_secret(scope, key, env, default) or "").strip()


@dataclass(frozen=True)
class TelegramTarget:
    token: str
    chat_id: str
    api_url: str = DEFAULT_TG_API

    def endpoint(self) -> str:
        return self.api_url.rstrip("/") + "/bot" + self.token + "/sendMessage"


@dataclass(frozen=True)
class NotifyConfig:
    telegram: Optional[TelegramTarget] = None

    @property
    def enabled(self) -> bool:
        return self.telegram is not None

    @classmethod
    def from_extra(cls, extra: dict) -> "NotifyConfig":
        """Build the configured channel. A half-configured channel (destination or
        secret missing) is skipped with a warning, never half-trusted."""
        notify = (extra or {}).get("notify") or {}
        tg = notify.get("telegram") or {}
        telegram = None
        if tg.get("enabled") is not False:
            token = _setting(tg, "token", "BEEPER_BOT_TG_TOKEN")
            chat_id = _setting(tg, "chat_id", "BEEPER_BOT_TG_CHAT_ID")
            if token and chat_id:
                if not _TG_DM_TARGET.fullmatch(chat_id):
                    # hashed like every other identifier in the logs: never raw
                    log.warning("beeper_bot: code=notify_telegram_dm_only target=%s",
                                hashlib.sha256(chat_id.encode()).hexdigest()[:12])
                else:
                    telegram = TelegramTarget(token=token, chat_id=chat_id,
                                              api_url=_setting(tg, "api_url", "BEEPER_BOT_TG_URL",
                                                               DEFAULT_TG_API))
            elif tg:
                log.warning("beeper_bot: code=notify_telegram_incomplete")
        return cls(telegram=telegram)


class Notifier:
    """Delivers one text to the configured private owner channel (Telegram DM).

    *client* is injectable for tests (an ``httpx.AsyncClient`` or mock); otherwise a
    lazily created client is used and closed with :meth:`aclose`.
    """

    def __init__(self, config: NotifyConfig, client: Any = None):
        self._config = config
        self._client = client
        # Multi-part retry continuity, scoped to each delivery's identity (its
        # exact text): when a split send fails midway, remember (text ->
        # delivered part count) so a retry sends ONLY the missing parts instead
        # of re-posting the whole report. An interleaved unrelated delivery
        # keeps its own key and never clobbers this one; the map is bounded by
        # recency (oldest keys forgotten first).
        self._partial: dict = {}

    def _remember_partial(self, text: str, delivered: int) -> None:
        self._partial[text] = delivered
        while len(self._partial) > _PARTIAL_MEMORY_MAX:
            self._partial.pop(next(iter(self._partial)))  # oldest first

    async def _send_parts(self, text: str, post) -> str:
        """Deliver *text* as Telegram-sized parts via *post*; return the send
        status. A failed part fails the whole send, but the parts already
        delivered are remembered for the retry (idempotent continuation)."""
        parts = _split_for_telegram(text)
        start = min(self._partial.get(text, 0), len(parts))
        for i, part in enumerate(parts[start:], start):
            try:
                resp = await post(part)
            except Exception:
                self._remember_partial(text, i)  # a network error keeps the same continuation
                raise
            if resp.status_code // 100 != 2:
                permanent = resp.status_code in _TG_PERMANENT_4XX
                log.warning("beeper_bot: code=notify_telegram_failed status=%d permanent=%s",
                            resp.status_code, permanent)
                if permanent:
                    self._partial.pop(text, None)
                else:
                    self._remember_partial(text, i)
                return STATUS_PERMANENT if permanent else STATUS_TRANSIENT
        self._partial.pop(text, None)
        return STATUS_SENT

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    async def _http(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
        return self._client

    async def notify_status(self, text: str) -> str:
        """Send *text* to the private owner channel and report WHY it failed:
        :data:`STATUS_SENT`, :data:`STATUS_PERMANENT` (a Telegram 4xx the retry
        cannot heal — upstream marks the send terminal instead of looping a
        doomed retry) or :data:`STATUS_TRANSIENT` (network error, 5xx, 429 — a
        later attempt may still land). Long texts are split at line boundaries
        to fit Telegram's 4096-char message cap (:func:`_split_for_telegram`);
        a failed part fails the whole send, and a retry of the SAME text sends
        only the parts still missing — the owner DM never re-receives the
        already-delivered head of a long report. A disabled notifier reports a
        transient failure without raising."""
        if self._config.telegram is None:
            return STATUS_TRANSIENT
        target = self._config.telegram

        async def post(part: str):
            client = await self._http()
            return await client.post(target.endpoint(),
                                     json={"chat_id": target.chat_id, "text": part,
                                           "disable_web_page_preview": True})

        try:
            return await self._send_parts(text, post)
        except Exception as exc:
            log.warning("beeper_bot: code=notify_telegram_failed error=%s", type(exc).__name__)
            return STATUS_TRANSIENT

    async def notify(self, text: str) -> bool:
        """Send *text* to the private owner channel; returns whether it delivered.
        Long texts are split at line boundaries to fit Telegram's 4096-char
        message cap (:func:`_split_for_telegram`); a failed part fails the whole
        send, so upstream retry semantics stay unchanged. A disabled notifier or
        a failed send returns False without raising."""
        return await self.notify_status(text) == STATUS_SENT

    async def aclose(self) -> None:
        if self._client is not None and hasattr(self._client, "aclose"):
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None
