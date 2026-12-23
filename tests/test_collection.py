"""Collected-message storage: bounded retention, dedup, private persistence and
Beeper paginated-history gap recovery."""

import asyncio
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from urllib.parse import unquote

from conftest import ACCOUNT, ADMIN, BOT, FAMILY, GROUP, iso, make_msg

from beeper_bot.collection import MAX_TEXT, CollectedStore, Retention, backfill
from beeper_bot.policy import parse_ts
from beeper_bot.rooms import RoomPolicy

NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
SELF_IDS = frozenset({BOT})
DMTHREAD = "!dmthread:s"  # an adjacent same-account chat leaking into a history page


def msg(mid, minutes_ago=0, **kw) -> dict:
    kw.setdefault("chatID", GROUP)
    kw.setdefault("accountID", ACCOUNT)
    kw.setdefault("senderID", FAMILY)
    kw.setdefault("senderName", "엄마")
    kw.setdefault("text", "메시지 " + mid)
    kw.setdefault("timestamp", iso(NOW - timedelta(minutes=minutes_ago)))
    return make_msg(id=mid, **kw)


@pytest.fixture
def store(tmp_path):
    return CollectedStore(tmp_path / "collect", ACCOUNT, Retention(days=30, max_messages=2000))


def test_retention_defaults_and_overrides():
    assert (Retention.from_extra({}).days, Retention.from_extra({}).max_messages) == (30, 2000)
    retention = Retention.from_extra({"collect_retention_days": "7", "collect_retention_max": 50})
    assert (retention.days, retention.max_messages) == (7, 50)
    # invalid values degrade to the defaults instead of failing the platform
    broken = Retention.from_extra({"collect_retention_days": "x", "collect_retention_max": 0})
    assert (broken.days, broken.max_messages) == (30, 2000)


def test_append_dedup_and_roundtrip(tmp_path, store):
    assert store.append(GROUP, msg("a1"), "가족방") is True
    assert store.append(GROUP, msg("a1"), "가족방") is False  # duplicate id
    assert store.count() == 1
    # a corrupt line never takes the derived store down
    (tmp_path / "collect").mkdir(exist_ok=True)
    path = next((tmp_path / "collect").glob("collect-*.jsonl"))
    path.write_text(path.read_text() + "{broken\n", encoding="utf-8")
    reloaded = CollectedStore(tmp_path / "collect", ACCOUNT)
    assert reloaded.count() == 1 and reloaded.rooms() == [GROUP]
    assert reloaded.messages()[GROUP][0]["roomName"] == "가족방"


def test_missing_file_and_unusable_messages(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    assert not (tmp_path / "collect").exists()  # load creates nothing
    assert store.append(GROUP, {"id": "", "timestamp": iso(NOW)}) is False  # no id
    assert store.append(GROUP, {"id": "x", "timestamp": "garbage"}) is False  # no ts
    assert store.count() == 0 and store.newest_ts(GROUP) is None


def test_collected_text_is_plain(tmp_path):
    store = CollectedStore(tmp_path, ACCOUNT)
    store.append(GROUP, msg("h1", text="<p>One<br>two</p>"))
    assert store._records[-1]["text"] == "One\ntwo"


def test_text_is_bounded(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    assert store.append(GROUP, msg("big", text="가" * (MAX_TEXT + 500))) is True
    assert len(store.messages()[GROUP][0]["text"]) == MAX_TEXT


def test_retention_prunes_by_age_and_count(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT, Retention(days=2, max_messages=3))
    for i in range(6):
        store.append(GROUP, msg(f"m{i}", minutes_ago=i * 12 * 60), now=NOW)  # every 12h
    # m5 (60h old) fails the 2-day age bound; the count bound then keeps the newest 3
    # (records stay ts-ascending on disk: oldest kept first)
    assert [r["id"] for r in store.messages()[GROUP]] == ["m2", "m1", "m0"]
    assert store.newest_ts(GROUP) == NOW


def test_messages_window_and_room_grouping(store):
    store.append(GROUP, msg("g1", minutes_ago=5))
    store.append("!other:s", msg("o1", minutes_ago=2, chatID="!other:s"))
    all_rooms = store.messages()
    assert set(all_rooms) == {GROUP, "!other:s"}
    window = store.messages(since=NOW - timedelta(minutes=7), rooms=[GROUP])
    assert set(window) == {GROUP} and window[GROUP][0]["id"] == "g1"
    until = store.messages(until=NOW - timedelta(minutes=3))
    assert until[GROUP][0]["id"] == "g1"
    assert store.count(GROUP) == 1 and store.count("!other:s") == 1


def test_newest_ts_and_purge(store):
    store.append(GROUP, msg("p1", minutes_ago=30))
    store.append(GROUP, msg("p2", minutes_ago=10))
    assert store.newest_ts(GROUP) == (NOW - timedelta(minutes=10))
    assert store.purge(GROUP) == 2
    assert store.count() == 0 and store.purge(GROUP) == 0
    assert store.newest_ts(GROUP) is None


def test_private_file_permissions(tmp_path):
    directory = tmp_path / "collect"
    store = CollectedStore(directory, ACCOUNT)
    store.append(GROUP, msg("perm"))
    path = next(directory.glob("collect-*.jsonl"))
    assert oct(path.stat().st_mode)[-3:] == "600"
    assert oct(directory.stat().st_mode)[-3:] == "700"


def test_accounts_sharing_a_directory_reload_only_their_own_records(tmp_path):
    directory = tmp_path / "collect"
    CollectedStore(directory, "acc_one").append(GROUP, msg("a"))
    two = CollectedStore(directory, "acc_two")
    assert two.ids() == set()
    two.append(GROUP, msg("b"))
    assert CollectedStore(directory, "acc_one").ids() == {"a"}
    assert CollectedStore(directory, "acc_two").ids() == {"b"}


class HistoryServer:
    """httpx MockTransport for the documented Desktop API list endpoint: ONLY
    ``cursor``+``direction`` query params, a ``{items, hasMore, oldestCursor,
    newestCursor}`` envelope, newest-first pages. Cursors are opaque position
    tokens; ``direction=before`` resumes older than a cursor. Knobs:
    ``page_sizes`` forces per-call page sizes (cycled, exercises short pages),
    ``overlap`` re-includes the cursor item (page overlap dedup),
    ``stuck_cursor``/``missing_cursor`` force the degenerate cursor answers."""

    def __init__(self, pages_by_room=None, status=200, page_size=100, page_sizes=None,
                 overlap=False, stuck_cursor=False, missing_cursor=False,
                 reject_cursor=False):
        self.pages = pages_by_room or {}
        self.status = status
        self.page_size = page_size
        self.page_sizes = page_sizes
        self.overlap = overlap
        self.stuck_cursor = stuck_cursor
        self.missing_cursor = missing_cursor
        self.reject_cursor = reject_cursor  # every cursor-carrying request answers 400
        self.calls: list[dict] = []
        self._n = 0

    def client(self):
        return httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(self._handle))

    async def _handle(self, request):
        self.calls.append(dict(request.url.params))
        room = unquote(request.url.path.rstrip("/").split("/")[-2])  # /v1/chats/{room}/messages
        items = list(self.pages.get(room, []))  # newest first
        self._n += 1
        size = (self.page_sizes[min(self._n - 1, len(self.page_sizes) - 1)]
                if self.page_sizes else self.page_size)
        cursor = request.url.params.get("cursor")
        if self.reject_cursor and cursor is not None:
            return httpx.Response(400)  # an aged-out opaque token: the server rejects it
        if cursor is None:
            start = 0
        else:
            start = int(cursor) + (0 if self.overlap else 1) if cursor.lstrip("-").isdigit() else len(items)
        page = items[start:start + size]
        has_more = start + size < len(items)
        oldest = str(start + len(page) - 1) if page else (str(start - 1) if items else None)
        newest = str(start) if page else None
        if self.stuck_cursor and page:
            oldest = "0"  # a server that keeps answering the same cursor
        if self.missing_cursor:
            oldest = None
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(200, json={"items": page, "hasMore": has_more,
                                         "oldestCursor": oldest, "newestCursor": newest})


def allow_with(policy):
    """A page-boundary gate that always answers with *policy*."""
    async def gate(room):
        return policy
    return gate


async def _backfill(server, store, room=GROUP, account=ACCOUNT, allow=None, owner=ADMIN, **kw):
    """The net-added count (the historical contract the assertions read)."""
    async with server.client() as client:
        result = await backfill(client, account, SELF_IDS, owner, store, room, "가족방",
                                allow=allow if allow is not None else allow_with(RoomPolicy()),
                                **kw)
        return result["added"]


async def _backfill_full(server, store, room=GROUP, account=ACCOUNT, allow=None, owner=ADMIN, **kw):
    """The full recovery result (added / checkpoint / complete)."""
    async with server.client() as client:
        return await backfill(client, account, SELF_IDS, owner, store, room, "가족방",
                              allow=allow if allow is not None else allow_with(RoomPolicy()),
                              **kw)


async def test_backfill_seeds_an_empty_room(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    server = HistoryServer({GROUP: [msg("h2", minutes_ago=1), msg("h1", minutes_ago=2)]})
    added = await _backfill(server, store)
    assert added == 2 and store.count(GROUP) == 2
    assert server.calls == [{}]  # the latest page: no parameters at all, one fetch only


async def test_backfill_fills_only_the_newer_gap(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("old", minutes_ago=60))
    server = HistoryServer({GROUP: [msg("new2", minutes_ago=1), msg("new1", minutes_ago=2),
                                     msg("old", minutes_ago=60)]})
    added = await _backfill(server, store)
    assert added == 2  # the stored message dedups; only newer ones are added
    assert store.newest_ts(GROUP) == NOW - timedelta(minutes=1)
    assert server.calls == [{}]  # one full page sufficed: hasMore ended the walk


async def test_backfill_paginates_until_coverage_with_a_page_budget(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    # newest first: p0=60min … p3=90min, all newer than the 100min anchor, one per page
    history = [msg(f"p{i}", minutes_ago=60 + 10 * i) for i in range(4)] + [msg("anchor", 100)]
    server = HistoryServer({GROUP: history}, page_sizes=[1])
    added = await _backfill(server, store, max_pages=10)
    assert added == 4
    assert len(server.calls) == 5  # the 5th page holds nothing newer than the anchor
    assert server.calls[1] == {"cursor": "0", "direction": "before"}  # exact opaque cursor
    assert store.count(GROUP) == 5


async def test_backfill_respects_the_page_budget(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=1000))
    history = [msg(f"q{i}", minutes_ago=1000 - (i + 1) * 10) for i in range(30)]
    history.reverse()  # newest first
    server = HistoryServer({GROUP: history}, page_sizes=[2])
    result = await _backfill_full(server, store, max_pages=3)
    assert result["added"] == 6 and len(server.calls) == 3  # budget respected
    assert result["complete"] is False  # the page cap ends the walk …
    assert result["checkpoint"]  # … with a resume position, not a finished mark


async def test_backfill_filters_account_self_deleted_and_bad_ts(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    page = [
        msg("ok1", minutes_ago=1),
        msg("foreign", minutes_ago=2, accountID="secondary_x"),
        msg("noaccount", minutes_ago=2, accountID=""),  # live-equivalent: exact match only
        msg("mine", minutes_ago=3, senderID=BOT),
        dict(msg("self-flag", minutes_ago=4), isSender=True),
        dict(msg("deleted", minutes_ago=5), isDeleted=True),
        dict(msg("badts", minutes_ago=6), timestamp="garbage"),
        "not-a-dict",
    ]
    server = HistoryServer({GROUP: page})
    added = await _backfill(server, store)
    assert added == 1 and store.count(GROUP) == 1  # only "ok1" survives every filter


async def test_backfill_applies_the_live_non_text_gate(tmp_path):
    """History stores exactly what live intake stores: a text-less sticker is
    dropped from backfill too (a sticker WITH an attachment is kept, like the
    live has_media gate)."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    page = [
        msg("txt", minutes_ago=1),
        dict(msg("sticker", minutes_ago=2), type="STICKER", text=None),
        dict(msg("image", minutes_ago=3), type="IMAGE", text=None,
             attachments=[{"type": "IMAGE", "id": "mxc://srv/x"}]),
        dict(msg("blank-text", minutes_ago=4), text="   "),
    ]
    server = HistoryServer({GROUP: page})
    added = await _backfill(server, store)
    assert store.ids(GROUP) == {"txt", "image"} and added == 2


async def test_backfill_sender_access_gate(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    page = [msg("o1", minutes_ago=1, senderID=ADMIN, senderName="오너"),
            msg("f1", minutes_ago=2, senderID=FAMILY, senderName="엄마")]
    server = HistoryServer({GROUP: page})
    added = await _backfill(server, store, allow=allow_with(RoomPolicy(access="owner")))
    assert added == 1 and store.ids(GROUP) == {"o1"}


async def test_backfill_ignores_foreign_rooms_on_a_mixed_page(tmp_path):
    """A realistic mixed page: adjacent same-account chats leak into a room's
    history page. Only the requested room's messages may be stored under that
    room, and coverage timestamps come from this room's messages alone."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    page = [msg("g1", minutes_ago=1, chatID=GROUP),
            msg("d1", minutes_ago=2, chatID=DMTHREAD, senderName="엄마"),
            msg("g2", minutes_ago=3, chatID=GROUP)]
    server = HistoryServer({GROUP: page})
    added = await _backfill(server, store)
    assert added == 2
    assert store.ids(GROUP) == {"g1", "g2"}  # nothing stored under a foreign room
    assert store.rooms() == [GROUP]
    assert store.newest_ts(GROUP) == NOW - timedelta(minutes=1)
    assert len(server.calls) == 1  # seeding takes the newest page once

    # the gap path behaves the same: newer room messages are filled, foreign
    # newcomers on the page are ignored without touching coverage
    store2 = CollectedStore(tmp_path / "collect-gap", ACCOUNT)
    store2.append(GROUP, msg("anchor", minutes_ago=50))
    server2 = HistoryServer({GROUP: [msg("g3", minutes_ago=10, chatID=GROUP),
                                     msg("d2", minutes_ago=20, chatID=DMTHREAD),
                                     msg("g4", minutes_ago=40, chatID=GROUP)]})
    added = await _backfill(server2, store2)
    assert added == 2
    assert store2.ids(GROUP) == {"anchor", "g3", "g4"}
    assert store2.newest_ts(GROUP) == NOW - timedelta(minutes=10)


async def test_backfill_sends_only_cursor_and_direction_params(tmp_path):
    """The documented contract: cursor + direction ONLY — the retired timestamp
    before/after and limit params never come back."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    history = [msg(f"m{i}", minutes_ago=10 * (i + 1)) for i in range(5)]  # 10..50min, newest first
    server = HistoryServer({GROUP: history}, page_sizes=[2])
    added = await _backfill(server, store, max_pages=3)
    assert added == 5
    assert server.calls[0] == {}  # the latest page carries no parameters
    for call in server.calls[1:]:
        assert set(call) == {"cursor", "direction"} and call["direction"] == "before"
        assert call["cursor"].lstrip("-").isdigit()  # the exact opaque token echoed back


async def test_backfill_honors_has_more_on_short_pages(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    history = [msg(f"s{i}", minutes_ago=10 + 10 * i) for i in range(3)]  # s0 newest
    server = HistoryServer({GROUP: history}, page_sizes=[1])  # every page is one message
    added = await _backfill(server, store, max_pages=5)
    assert added == 3 and len(server.calls) == 3
    assert server.calls[0] == {}
    assert all(set(c) == {"cursor", "direction"} for c in server.calls[1:])


async def test_backfill_stops_on_repeated_cursor(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    history = [msg(f"r{i}", minutes_ago=10 + 10 * i) for i in range(5)]
    server = HistoryServer({GROUP: history}, page_sizes=[1], stuck_cursor=True)
    added = await _backfill(server, store, max_pages=10)
    assert added == 2 and len(server.calls) == 2  # bounded: the repeated cursor ends the walk


async def test_backfill_stops_on_missing_cursor(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    history = [msg(f"c{i}", minutes_ago=10 + 10 * i) for i in range(5)]
    server = HistoryServer({GROUP: history}, page_sizes=[1], missing_cursor=True)
    added = await _backfill(server, store, max_pages=10)
    assert added == 1 and len(server.calls) == 1  # hasMore said "more", the cursor didn't


async def test_backfill_keeps_same_timestamp_siblings(tmp_path):
    """Equal timestamps never end the walk nor skip a message: an unstored
    same-stamp sibling of the watermark message still lands."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    stamp = NOW - timedelta(minutes=10)
    store.append(GROUP, msg("w1", timestamp=iso(stamp)))  # the stored watermark message
    history = [msg("s1", timestamp=iso(stamp), senderID=FAMILY),  # sibling, newer position
               msg("w1", timestamp=iso(stamp)),
               msg("older", minutes_ago=11)]
    server = HistoryServer({GROUP: history})
    added = await _backfill(server, store)
    assert added == 1 and store.ids(GROUP) == {"w1", "s1"}
    assert store.newest_ts(GROUP) == stamp
    assert len(server.calls) == 1  # the older message proved coverage on this page


async def test_backfill_dedups_overlapping_pages(tmp_path):
    """Pages that overlap (a server re-including the cursor item) store each
    message exactly once."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    history = [msg(f"o{i}", minutes_ago=10 + 10 * i) for i in range(3)]  # o0 newest
    server = HistoryServer({GROUP: history}, page_sizes=[2], overlap=True)
    added = await _backfill(server, store, max_pages=5)
    assert added == 3 and store.count(GROUP) == 4
    assert len(server.calls) == 2


async def test_backfill_gate_closed_before_first_write(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    server = HistoryServer({GROUP: [msg("h1", minutes_ago=1)]})

    async def closed(room):
        return None

    assert await _backfill(server, store, allow=closed) == 0
    assert server.calls == []  # a closed room never even fetches history


async def test_backfill_stops_writing_when_the_gate_closes_midway(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("anchor", minutes_ago=100))
    history = [msg(f"p{i}", minutes_ago=60 + 10 * i) for i in range(3)]  # newest first
    server = HistoryServer({GROUP: history}, page_sizes=[1])
    calls = []

    async def gate(room):
        calls.append(room)
        return RoomPolicy() if len(calls) <= 2 else None  # closes across the page fetch

    added = await _backfill(server, store, allow=gate, max_pages=5)
    assert added == 1  # only the first page's writes landed
    assert len(server.calls) == 2  # the second page was fetched, then stopped
    assert store.count(GROUP) == 2  # anchor + p0


async def test_backfill_failure_degrades_to_nothing(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("keep", minutes_ago=9))
    server = HistoryServer({GROUP: [msg("never", minutes_ago=1)]}, status=500)
    assert await _backfill(server, store) == 0
    assert store.count(GROUP) == 1  # stored data untouched by a failed fetch


async def test_backfill_count_survives_immediate_pruning(tmp_path):
    """Retention can prune a just-appended record in the same write: the reported
    count is the store's net gain, never messages that did not persist."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT,
                           Retention(days=1, max_messages=2000))
    history = [msg(f"o{i}", minutes_ago=3 * 24 * 60) for i in range(3)]  # 3 days old
    server = HistoryServer({GROUP: history})
    added = await _backfill(server, store, now=NOW)
    assert added == 0 and store.count(GROUP) == 0


async def test_backfill_empty_room_empty_history(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    server = HistoryServer({})
    assert await _backfill(server, store) == 0
    assert len(server.calls) == 1  # one probe, then stop


async def test_checkpoint_resumes_from_cursor_and_stops_at_the_floor(tmp_path):
    """An interrupted recovery persists its resume position — the opaque cursor
    AND the ORIGINAL watermark (the walk stops below it: the room keeps only
    missed newer messages, never the whole history). Each new run FIRST
    reconciles the newly missed head from the newest page (a saved cursor alone
    would never fetch messages that landed above the interrupted walk), then
    resumes the older tail from the saved cursor."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("base", minutes_ago=10))
    history = [msg("g1", minutes_ago=1), msg("g2", minutes_ago=2),
               msg("g3", minutes_ago=3), msg("base", minutes_ago=10),
               msg("old", minutes_ago=20)]
    server = HistoryServer({GROUP: history}, page_sizes=[2])
    # interrupted run: the page cap ends the walk with a resume checkpoint
    first = await _backfill_full(server, store, max_pages=1)
    assert first["complete"] is False
    assert parse_ts(first["checkpoint"]["watermark"]) == NOW - timedelta(minutes=10)
    assert store.ids(GROUP) == {"base", "g1", "g2"}  # exactly one page walked
    # continuation: the head reconciliation starts at the newest page ({}), the
    # older tail resumes from the CURSOR — and "old" below the floor is never
    # touched
    server2 = HistoryServer({GROUP: history}, page_sizes=[2])
    second = await _backfill_full(server2, store, checkpoint=first["checkpoint"])
    assert second["complete"] is True and second["checkpoint"] is None
    assert store.ids(GROUP) == {"base", "g1", "g2", "g3"}
    assert server2.calls[0] == {}  # the head phase always starts parameterless
    assert {"cursor": "1", "direction": "before"} in server2.calls  # the tail resumed
    assert "old" not in store.ids(GROUP)  # the floor held


async def test_a_rejected_cursor_falls_back_to_the_newest_page(tmp_path):
    """The bounded fallback: a server that REJECTS the saved cursor (an aged-out
    opaque token) must not be retried forever — the run keeps the original
    watermark and restarts from the newest page instead."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("base", minutes_ago=10))
    store.append(GROUP, msg("g1", minutes_ago=1))
    history = [msg("new", minutes_ago=1), msg("g1", minutes_ago=2),
               msg("base", minutes_ago=10)]
    server = HistoryServer({GROUP: history}, reject_cursor=True)
    result = await _backfill_full(server, store,
                                  checkpoint={"cursor": "0",
                                              "watermark": iso(NOW - timedelta(minutes=10))})
    # the rejected tail cursor restarted the walk at the newest page: the run
    # ended honestly (bounded, no repeated dead-cursor requests)
    assert result["complete"] is True and result["checkpoint"] is None
    assert server.calls == [{}, {"cursor": "0", "direction": "before"}, {}]
    assert "new" in store.ids(GROUP)  # the newly missed head landed anyway


async def test_a_deadline_gate_hang_stops_the_walk(tmp_path):
    """The page-boundary gate is inside the budget too: a hung roster/metadata
    lookup in ``allow`` cannot outlive the connection (it resumes later)."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("base", minutes_ago=10))
    server = HistoryServer({GROUP: [msg("h1", minutes_ago=1)]})

    async def hung_gate(room):
        await asyncio.sleep(5)
        return RoomPolicy()

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    result = await _backfill_full(server, store, allow=hung_gate,
                                  deadline=time.monotonic() + 0.05)
    elapsed = loop.time() - t0
    assert result["complete"] is False and result["added"] == 0
    assert server.calls == []  # the gate hung before the first page went out
    assert elapsed < 1.0       # the gate itself is bounded, not walked out (5s hang)
    assert parse_ts(result["checkpoint"]["watermark"]) == NOW - timedelta(minutes=10)


async def test_deadline_stops_the_walk_and_reports_the_checkpoint(tmp_path):
    """A deadline that has already passed stops before the first fetch: the
    result reports incomplete and carries the resume checkpoint (cursor + the
    original watermark) for the next run."""
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("base", minutes_ago=10))
    server = HistoryServer({GROUP: [msg("h1", minutes_ago=1), msg("h2", minutes_ago=2)]})
    result = await _backfill_full(server, store, deadline=time.monotonic() - 1)
    assert result["complete"] is False and result["added"] == 0
    assert result["checkpoint"]["cursor"] is None
    assert parse_ts(result["checkpoint"]["watermark"]) == NOW - timedelta(minutes=10)
    assert server.calls == []  # not even the first request went out
    assert store.count(GROUP) == 1


async def test_a_deleted_message_in_history_removes_the_stored_copy(tmp_path):
    store = CollectedStore(tmp_path / "collect", ACCOUNT)
    store.append(GROUP, msg("secret", minutes_ago=5))
    store.append(GROUP, msg("kept", minutes_ago=2))
    server = HistoryServer({GROUP: [{**msg("secret", minutes_ago=5), "isDeleted": True,
                                      "text": ""}, msg("kept", minutes_ago=2)]})
    result = await _backfill_full(server, store)
    assert result["complete"] is True
    assert store.ids(GROUP) == {"kept"}
