"""Store bounded message snippets and recover missed history for opted-in rooms."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from .markup import plain_text
from .policy import has_content, parse_ts
from .rooms import RoomPolicy, atomic_write_text, sender_allowed

log = logging.getLogger(__name__)

MAX_TEXT = 1000  # stored snippet bound; the full text never outgrows the file
DEFAULT_RETENTION_DAYS = 30
DEFAULT_RETENTION_MAX = 2000
BACKFILL_MAX_PAGES = 5  # the API exposes no page size; only the walk is bounded


@dataclass(frozen=True)
class Retention:
    days: int = DEFAULT_RETENTION_DAYS
    max_messages: int = DEFAULT_RETENTION_MAX

    @classmethod
    def from_extra(cls, extra: dict) -> "Retention":
        """Bounded retention config; invalid values fall back to the defaults with a
        warning instead of failing the platform."""
        days, maximum = DEFAULT_RETENTION_DAYS, DEFAULT_RETENTION_MAX
        raw_days = extra.get("collect_retention_days")
        if raw_days is not None:
            try:
                days = int(raw_days)
                if days < 1:
                    raise ValueError
            except (TypeError, ValueError):
                log.warning("beeper_bot: code=retention_days_invalid")
                days = DEFAULT_RETENTION_DAYS
        raw_max = extra.get("collect_retention_max")
        if raw_max is not None:
            try:
                maximum = int(raw_max)
                if maximum < 1:
                    raise ValueError
            except (TypeError, ValueError):
                log.warning("beeper_bot: code=retention_max_invalid")
                maximum = DEFAULT_RETENTION_MAX
        return cls(days=days, max_messages=maximum)


def _record(msg: dict, room: str, room_name: Optional[str],
            names: Optional[dict] = None) -> Optional[dict]:
    """One stored record, or ``None`` when the message carries no id or no
    parseable timestamp (the non-text gate runs BEFORE this call — callers pass
    only messages the live decide() would keep). The ``names`` display-name
    mapping applies exactly like the alert and dispatch paths do: a mapped
    sender name wins over the reported one, so reports and alerts never
    disagree about who spoke."""
    mid = str(msg.get("id") or "")
    ts = parse_ts(msg.get("timestamp"))
    if not mid or ts is None:
        return None
    text = msg.get("text")
    sender = str(msg.get("senderID") or "")
    return {
        "room": room,
        "roomName": room_name,
        "id": mid,
        "sender": sender,
        "senderName": (names or {}).get(sender) or str(msg.get("senderName") or ""),
        "ts": ts.astimezone(timezone.utc).isoformat(),
        "text": (plain_text(text)[:MAX_TEXT] if isinstance(text, str) else ""),
    }


class CollectedStore:
    """Per-account JSONL of collected messages: append, dedup, prune, query."""

    def __init__(self, directory, account_id: str, retention: Retention = Retention()):
        self._dir = Path(directory)
        self._account = str(account_id)
        digest = hashlib.sha256(self._account.encode()).hexdigest()[:12]
        self._path = self._dir / f"collect-{digest}.jsonl"
        self._retention = retention
        self._records: list = []
        self._load()


    def _load(self) -> None:
        """Best-effort load: a missing file is normal, an unreadable line is skipped
        (derived data must never take the platform down)."""
        self._records = []
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("beeper_bot: code=collect_unreadable error=%s", type(exc).__name__)
            return
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("id") and record.get("room") and record.get("ts"):
                self._records.append(record)
        self._records.sort(key=lambda r: str(r.get("ts")))

    def _save(self) -> None:
        payload = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in self._records)
        atomic_write_text(self._path, payload)

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(days=self._retention.days)
        kept = []
        for record in self._records:
            ts = parse_ts(record.get("ts"))
            if ts is not None and ts >= cutoff:
                kept.append(record)
        if len(kept) > self._retention.max_messages:
            kept = kept[-self._retention.max_messages:]  # the newest messages survive
        if len(kept) != len(self._records):
            self._records = kept


    def ids(self, room: Optional[str] = None) -> set:
        return {r["id"] for r in self._records if room is None or r.get("room") == room}

    def newest_ts(self, room: str) -> Optional[datetime]:
        stamps = [parse_ts(r.get("ts")) for r in self._records if r.get("room") == room]
        stamps = [s for s in stamps if s is not None]
        return max(stamps) if stamps else None

    def rooms(self) -> list:
        return sorted({r["room"] for r in self._records})

    def messages(self, since: Optional[datetime] = None, until: Optional[datetime] = None,
                 rooms: Optional[list] = None) -> list:
        """Records within ``[since, until)``, grouped by room, each group sorted by ts.
        The only read path reports use, so reports never see uncollected rooms."""
        wanted = set(rooms) if rooms is not None else None
        out: dict = {}
        for record in self._records:
            room = record.get("room")
            if wanted is not None and room not in wanted:
                continue
            ts = parse_ts(record.get("ts"))
            if ts is None:
                continue
            if since is not None and ts < since:
                continue
            if until is not None and ts >= until:
                continue
            out.setdefault(room, []).append(record)
        return out

    def count(self, room: Optional[str] = None) -> int:
        return sum(1 for r in self._records if room is None or r.get("room") == room)


    def retention_cutoff(self, now: datetime) -> datetime:
        """The oldest timestamp retention keeps: a recovery walk stops there
        instead of appending messages the next prune would discard at once."""
        return now - timedelta(days=self._retention.days)

    def append(self, room: str, msg: dict, room_name: Optional[str] = None,
               now: Optional[datetime] = None, names: Optional[dict] = None) -> bool:
        """Store one message; ``False`` when it is a duplicate or unusable. The
        retention bound is enforced on every write. ``names`` is the optional
        sender-id → display-name mapping applied to the stored record."""
        record = _record(msg, room, room_name, names)
        if record is None or record["id"] in self.ids(room):
            return False
        self._records.append(record)
        self._records.sort(key=lambda r: str(r["ts"]))
        self._prune(now or datetime.now(timezone.utc))
        self._save()
        return True

    def purge(self, room: str) -> int:
        """Drop every stored record of one room (collection turned off); returns the
        removed count. The COMPACTION WRITE's failure is isolated: the in-memory
        purge stands (the old records stop being reportable or sendable at once,
        even on a full disk), the failure logs, and the next successful save
        converges the file."""
        before = len(self._records)
        self._records = [r for r in self._records if r.get("room") != room]
        removed = before - len(self._records)
        if removed:
            try:
                self._save()
            except OSError:
                log.warning("beeper_bot: code=collect_purge_write_failed chat=%s",
                            hashlib.sha256(room.encode()).hexdigest()[:12])
        return removed

    def remove(self, room: str, message_id: str) -> bool:
        """Remove one record. A failed write leaves the record in memory and on disk."""
        mid = str(message_id)
        before = len(self._records)
        kept = [r for r in self._records
                if not (r.get("room") == room and r.get("id") == mid)]
        removed = before - len(kept)
        if not removed:
            return False
        previous = self._records
        self._records = kept
        try:
            self._save()
        except OSError:
            self._records = previous  # the deletion is not durable yet: keep the copy
            raise
        return True

    def __len__(self) -> int:
        return len(self._records)


def _history_items(data: Any) -> list:
    """The documented envelope key is ``items``; ``messages``/bare lists stay as
    tolerant fallbacks so an envelope drift never empties a page silently."""
    if isinstance(data, dict):
        items = data.get("items")
        if items is None:
            items = data.get("messages")
        return list(items or [])
    return list(data or [])


async def backfill(http, account_id: str, self_ids: frozenset, owner: str,
                   store: CollectedStore, room: str, room_name: Optional[str] = None, *,
                   max_pages: int = BACKFILL_MAX_PAGES,
                   now: Optional[datetime] = None, allow=None,
                   names: Optional[dict] = None, sender_gate=None,
                   control_skip=None,
                   checkpoint: Optional[dict] = None,
                   deadline: Optional[float] = None) -> dict:
    """Seed an empty room from one page or resume history up to its original watermark.

    A saved cursor covers older messages only. A later outage can leave another
    gap above it, so keep independent positions for the two walks. A rejected
    cursor allows one fresh attempt with the original watermark.

    Recheck access after each fetch because collection can be disabled while
    the request is in flight. A deadline or page limit returns a checkpoint
    for the caller to persist. The added count is net of deletions and pruning."""
    stamp = lambda ts: ts.isoformat() if ts is not None else None
    result = {"added": 0, "complete": True, "checkpoint": None}

    now = now or datetime.now(timezone.utc)
    watermark = store.newest_ts(room)
    if checkpoint is not None:
        watermark = parse_ts(checkpoint.get("watermark")) or watermark
    floor = watermark  # the ORIGINAL stored watermark: the walk stops below it
    tail_cursor = (checkpoint or {}).get("cursor")
    cutoff = store.retention_cutoff(now)
    start_count = store.count(room)
    # The saved cursor covers older history. First fill any gap created by a later outage.
    head_stop = None
    if checkpoint is not None:
        head_stop = parse_ts(checkpoint.get("head_stop")) or store.newest_ts(room)
    phase = "head" if tail_cursor is not None and head_stop is not None else "walk"
    # Keep separate cursors for the interrupted gap and arrivals above its first page.
    # Neither walk may advance the other’s boundary.
    head_cursor = checkpoint.get("head_cursor") if phase == "head" else None
    head_top = (parse_ts(checkpoint.get("head_top"))
                if phase == "head" and checkpoint.get("head_top") else None)
    head_top_cursor = checkpoint.get("head_top_cursor") if phase == "head" else None
    top_phase = phase == "head" and head_cursor is not None and head_top is not None
    cursor = head_top_cursor if top_phase else (
        head_cursor if phase == "head" else tail_cursor)
    fell_back = False  # the rejected-cursor fallback fires at most once per run

    def _resume() -> Optional[str]:
        """The checkpoint's resume position: during the head phase the saved
        tail cursor is PRESERVED (an interrupted head walk never resets it)."""
        return tail_cursor if phase == "head" else cursor

    def _out(complete: bool) -> dict:
        result["complete"] = complete
        checkpoint_out = ({"cursor": _resume(), "watermark": stamp(floor)}
                          if not complete else None)
        if checkpoint_out is not None and phase == "head":
            if head_stop is not None:
                checkpoint_out["head_stop"] = stamp(head_stop)
            if top_phase:
                # the above-top reconciliation is interrupted: its own resume
                # position is saved; the head chain position and the frozen
                # top survive untouched
                if cursor is not None:
                    checkpoint_out["head_top_cursor"] = cursor
                checkpoint_out["head_cursor"] = head_cursor
                checkpoint_out["head_top"] = stamp(head_top)
            else:
                if cursor is not None:
                    # mid-chain (fresh or resumed): the head walk resumes where
                    # it stopped — this is the bounded forward progress
                    checkpoint_out["head_cursor"] = cursor
                if head_top is not None:
                    # A guessed timestamp could invert the two recovery ranges.
                    checkpoint_out["head_top"] = stamp(head_top)
        result["checkpoint"] = checkpoint_out
        result["added"] = store.count(room) - start_count
        if result["added"]:
            log.info("beeper_bot: code=history_backfilled chat=%s added=%d",
                     hashlib.sha256(room.encode()).hexdigest()[:12], result["added"])
        return result

    async def _gated():
        """The page-boundary gate, bounded by the recovery budget too: a hung
        roster or metadata lookup inside it must not outlive the connection."""
        if allow is None:
            return RoomPolicy()
        if deadline is None:
            return await allow(room)
        return await asyncio.wait_for(allow(room), max(0.001, deadline - time.monotonic()))

    try:
        policy = await _gated()
    except (asyncio.TimeoutError, TimeoutError):
        return _out(False)  # the gate itself hung: resume from the checkpoint
    if policy is None:
        return _out(True)
    seen: set = set()
    seen_cursors: set = set()
    walked_oldest: Optional[datetime] = None
    for _ in range(max(1, max_pages)):
        if deadline is not None and time.monotonic() >= deadline:
            return _out(False)  # the budget ran out mid-walk
        if walked_oldest is not None and walked_oldest < cutoff:
            break  # retention boundary: the next page would prune the moment it lands
        was_latest_page = cursor is None  # the first fetch answers the newest page
        params = {"cursor": cursor, "direction": "before"} if cursor is not None else {}
        try:
            if deadline is None:
                resp = await http.get("/v1/chats/" + quote(room, safe="") + "/messages",
                                      params=params, timeout=10)
            else:
                resp = await asyncio.wait_for(
                    http.get("/v1/chats/" + quote(room, safe="") + "/messages",
                             params=params, timeout=10),
                    max(0.001, deadline - time.monotonic()))
            resp.raise_for_status()
            data = resp.json()
        except asyncio.TimeoutError:
            return _out(False)  # a blocked fetch must not outlive the budget
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if cursor is not None and status is not None and status < 500 and not fell_back:
                # BOUNDED rejected-cursor fallback: the server rejects the saved
                # cursor (an aged-out opaque token). Keep the original watermark
                # and restart from the newest page instead of retrying the same
                # dead cursor on every restart.
                fell_back = True
                log.info("beeper_bot: code=cursor_rejected chat=%s",
                         hashlib.sha256(room.encode()).hexdigest()[:12])
                phase = "walk"
                cursor = None
                seen_cursors.clear()
                continue
            log.warning("beeper_bot: code=history_fetch_failed chat=%s error=%s",
                        hashlib.sha256(room.encode()).hexdigest()[:12], type(exc).__name__)
            return _out(False)  # transient: resume from the checkpoint
        page = _history_items(data)
        if not page:
            break
        if allow is not None:
            try:
                policy = await _gated()  # re-checked across the fetch await
            except (asyncio.TimeoutError, TimeoutError):
                return _out(False)
            if policy is None:
                break  # off/left/blocked mid-pagination: no later writes
        stamps = []
        page_ts: list = []
        for msg in page:
            if not isinstance(msg, dict):
                continue
            ts = parse_ts(msg.get("timestamp"))
            if ts is not None:
                page_ts.append(ts)  # coverage/cutoff math counts raw message ages
                if walked_oldest is None or ts < walked_oldest:
                    walked_oldest = ts
            if str(msg.get("accountID") or "") != account_id:
                continue  # live-equivalent: only this account's exact messages
            if str(msg.get("chatID") or "") != room:
                continue  # a mixed-room page belongs to nobody's coverage here
            if msg.get("isSender") is True or str(msg.get("senderID") or "") in self_ids:
                continue
            if ts is None:
                continue
            if msg.get("isDeleted"):
                try:
                    store.remove(room, str(msg.get("id") or ""))
                except OSError:
                    log.warning("beeper_bot: code=delete_write_failed chat=%s",
                                hashlib.sha256(room.encode()).hexdigest()[:12])
                continue  # the stored copy follows the chat, deleted or not
            stamps.append(ts)
            if floor is not None and ts < floor:
                continue  # already stored when the recovery started
            sender = str(msg.get("senderID") or "")
            if sender_gate is not None:
                admitted = sender_gate(policy, sender)  # the live sender gate, live-for-live
            else:
                admitted = sender_allowed(policy, owner, sender)
            if not admitted:
                continue  # the room's live sender-access gate applies to history too
            if not has_content(msg) or (control_skip is not None and control_skip(msg)):
                continue
            record = _record(msg, room, room_name, names)
            if record is None or record["id"] in seen:
                continue
            seen.add(record["id"])
            store.append(room, msg, room_name, now=now, names=names)
        if head_top is None and was_latest_page and phase == "head" and page_ts:
            head_top = max(page_ts)  # the walk's ACTUAL top: the newest message
            # of the newest page. The store newest can be OLDER than it when a
            # gap exists, and an above-top bound that low would make the
            # reconciliation rescan the interrupted walk's whole region.
        if phase == "head":
            if top_phase:
                if stamps and min(stamps) <= head_top:
                    top_phase = False       # everything above the frozen top
                    seen_cursors.clear()   # is reconciled: the chain walk is a
                    cursor = head_cursor   # NEW walk — its resumed cursor must
                    continue                # not collide with the top pass's
                                            # own seen cursors
            elif stamps and min(stamps) <= head_stop:
                phase = "walk"          # the newly missed head is reconciled
                seen_cursors.clear()   # the tail walk is a NEW walk too
                cursor = tail_cursor    # resume the older tail from the cursor
                continue
            # otherwise the head walk ran out of pages before reaching the
            # stored newest: fall through to the stop checks below, which end
            # the walk honestly (everything older is stored already)
        elif floor is None:
            break  # seeding takes the latest page only
        elif stamps and min(stamps) < floor:
            break  # coverage reached: everything older was stored already
        if page_ts and min(page_ts) < cutoff:
            break  # retention boundary: older messages would prune the moment they land
        has_more = isinstance(data, dict) and data.get("hasMore") is True
        if not has_more:
            break
        next_cursor = str((data.get("oldestCursor") if isinstance(data, dict) else "") or "")
        if not next_cursor or next_cursor in seen_cursors:
            break  # a missing or repeated cursor cannot continue the walk honestly
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        return _out(False)  # the page cap ran out: resume from the cursor
    return _out(True)
