"""Track processing marks and final reactions by room and reply anchor."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .policy import ACK_REACTION, pick_reaction_key

_LIMIT = 10


@dataclass(eq=False)
class _Pending:
    message_id: str
    text: str
    queued_at: float
    ack_key: str | None = None
    owned: bool = False
    retry: bool = False

    @property
    def protected(self) -> bool:
        return self.owned and not self.retry


class PendingReactions:
    def __init__(self, stale_seconds: float, react: Callable[[str, str, str, str], Awaitable[None]],
                 schedule: Callable):
        self._ttl = stale_seconds
        self._react = react
        self._schedule = schedule
        self._pending: dict[str, list[_Pending]] = {}
        # A late anchored reply may still supply a marker. Retain no message text.
        self._evicted: dict[str, list[tuple[str, float]]] = {}

    def enqueue(self, room: str, mid: str, text: str) -> None:
        entries = self._pending.setdefault(room, [])
        entries.append(_Pending(mid, text, time.monotonic()))
        candidates = [e for e in entries if not e.protected]
        for entry in candidates[:-_LIMIT]:
            self._evict(room, entry)

    def mark_owned(self, room: str, mid: str) -> None:
        for entry in self._pending.get(room, ()):
            if entry.message_id == mid:
                entry.owned = True

    def mark_retry(self, room: str, mid: str | None) -> None:
        for entry in self._pending.get(room, ()):
            if entry.message_id == mid:
                entry.retry = True

    def turn_ended(self, room: str, mid: str) -> None:
        for entry in self._pending.get(room, ())[:]:
            if entry.message_id == mid:
                if entry.retry:
                    entry.owned = False
                else:
                    self._retire(room, entry)

    def drop_room(self, room: str) -> None:
        self._pending.pop(room, None)
        self._evicted.pop(room, None)

    def _remove(self, room: str, entry: _Pending) -> None:
        entries = self._pending[room]
        entries.remove(entry)
        if not entries:
            del self._pending[room]

    def _retire(self, room: str, entry: _Pending) -> None:
        self._remove(room, entry)
        if entry.ack_key:
            self._schedule(self._react("del", room, entry.message_id, entry.ack_key))

    def _evict(self, room: str, entry: _Pending) -> None:
        self._retire(room, entry)
        recent = self._evicted.setdefault(room, [])
        recent.append((entry.message_id, time.monotonic()))
        del recent[:-_LIMIT]

    def prune(self, room: str) -> None:
        cutoff = time.monotonic() - self._ttl
        for entry in self._pending.get(room, ())[:]:
            if not entry.protected and entry.queued_at < cutoff:
                self._evict(room, entry)
        recent = self._evicted.get(room)
        if recent:
            recent[:] = [item for item in recent if item[1] >= cutoff]
            if not recent:
                del self._evicted[room]

    async def ack(self, room: str, anchor: str | None, allowed: dict) -> None:
        key = allowed.get(ACK_REACTION)
        if not key:
            return
        for entry in self._pending.get(room, ())[:]:
            if anchor is not None and entry.message_id != anchor:
                continue
            if entry.ack_key is None and entry in self._pending.get(room, ()):
                # Reserve the exact wire spelling before a concurrent typing refresh.
                entry.ack_key = key
                await self._react("add", room, entry.message_id, key)

    async def finish(self, room: str, anchor: str | None, chosen: str | None,
                     had_marker: bool, allowed: dict) -> None:
        self.prune(room)
        if not anchor:
            return  # Progress messages do not own any pending turn.
        matches = [e for e in self._pending.get(room, ()) if e.message_id == anchor]
        if not matches:
            recent = self._evicted.get(room, [])
            for item in recent:
                if item[0] == anchor:
                    recent.remove(item)
                    if not recent:
                        del self._evicted[room]
                    if chosen:
                        await self._react("add", room, anchor, chosen)
                    break
            return

        # Remove all matches before yielding to the turn-end callback.
        for entry in matches:
            self._remove(room, entry)
        for entry in matches:
            if entry.ack_key:
                await self._react("del", room, anchor, entry.ack_key)
            # A rejected marker must suppress the keyword fallback too.
            targeted = entry is matches[-1] and had_marker
            emoji = chosen if targeted else pick_reaction_key(entry.text, allowed)
            if emoji:
                await self._react("add", room, anchor, emoji)
