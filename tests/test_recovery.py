"""History recovery after downtime: bounds, checkpoints, purges and connect budget."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from beeper_world import background_done, now_iso, until
from conftest import ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, OTHER_GROUP, iso, make_msg


def _owner_absent():
    return {"hasMore": False, "total": 1, "items": [{"id": BOT, "isSelf": True}]}


def _ws_loop_tasks() -> list:
    """Live asyncio tasks running the adapter's ``_ws_loop`` coroutine — the task
    registry proves replacement without touching the private ``_ws_task`` field."""
    return [t for t in asyncio.all_tasks()
            if t.get_coro() is not None and getattr(t.get_coro(), "cr_code", None) is not None
            and t.get_coro().cr_code.co_name == "_ws_loop"]


async def test_env_excluded_sender_is_not_backfilled(beeper, monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", ADMIN)
    a = beeper.make(rooms={GROUP: {"collect": True, "access": "everyone"}})
    beeper.history[GROUP] = [
        make_msg(id="bfe1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY, text="제외"),
        make_msg(id="bfe2", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN, text="오너"),
    ]
    await a.connect()  # the startup recovery runs inside connect
    assert beeper.saved.ids(GROUP) == {"bfe2"}


async def test_dm_backfill_fails_closed_when_chat_metadata_fails(beeper):
    a = beeper.make(rooms={DMCHAT: {"collect": True}}, allow_from=[ADMIN])
    beeper.chats.pop(DMCHAT)  # the metadata lookup fails: {} and no cache
    beeper.history[DMCHAT] = [
        make_msg(id="dml1", chatID=DMCHAT, timestamp=now_iso(), senderID=FAMILY, text="누수 후보"),
        make_msg(id="dml2", chatID=DMCHAT, timestamp=now_iso(), senderID=ADMIN, text="오너"),
    ]
    await a.connect()
    assert not beeper.saved.ids(DMCHAT)  # fail-closed: nothing collected this round
    beeper.chats[DMCHAT] = {"id": DMCHAT, "type": "single", "title": "오너", "accountID": ACCOUNT}
    await a._backfill_collected()  # the recovered metadata restores the DM gate
    assert beeper.saved.ids(DMCHAT) == {"dml2"}


async def test_connect_backfills_before_the_first_ws_subscription(beeper):
    beeper.history[GROUP] = [make_msg(id="so1", chatID=GROUP, timestamp=now_iso(),
                                      senderID=FAMILY, text="부팅 갭")]
    beeper.history_delay = 0.25
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    assert len(beeper.saved.ids(GROUP)) == 1
    assert await until(lambda: any(ev[0] == "ws" for ev in beeper.trace), 5)  # the ws did come up
    first_history = min(i for i, ev in enumerate(beeper.trace) if ev[0] == "history")
    first_ws = min(i for i, ev in enumerate(beeper.trace) if ev[0] == "ws")
    assert first_history < first_ws  # recovery preceded the live subscription


async def test_backfill_honors_the_dm_core_allowlist(beeper):
    a = beeper.make(rooms={DMCHAT: {"collect": True}}, allow_from=[ADMIN])
    beeper.history[DMCHAT] = [
        make_msg(id="bf1", chatID=DMCHAT, timestamp=now_iso(), senderID=FAMILY, text="차단된 발신자"),
        make_msg(id="bf0", chatID=DMCHAT, timestamp=now_iso(), senderID=ADMIN, text="오너"),
    ]
    await a.connect()  # the startup recovery runs inside connect
    assert beeper.saved.ids(DMCHAT) == {"bf0"}  # the live DM intersection applies to history too


async def test_a_reconnect_checks_the_current_roster_before_recovery(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True, "leave_without_owner": True}})
    await a.connect()
    await a.get_chat_info(GROUP)  # caches the roster while the owner is present
    beeper.chats[GROUP] = {**beeper.chats[GROUP], "participants": _owner_absent()}
    beeper.history[GROUP] = [make_msg(id="fr1", chatID=GROUP, timestamp=now_iso(),
                                      senderID=FAMILY, text="백필 후보")]
    await a.connect()
    assert not beeper.saved.ids(GROUP)


async def test_connect_replaces_a_previous_ws_task(beeper):
    a = beeper.make()
    await a.connect()
    assert await until(lambda: len(beeper.subscriptions) == 1)
    first = _ws_loop_tasks()
    assert len(first) == 1
    await a.connect()
    assert await until(lambda: len(beeper.subscriptions) == 2)
    assert len(_ws_loop_tasks()) == 1  # the previous loop was cancelled, not orphaned
    assert first[0].done()


async def test_reconnect_backfills_the_missed_gap(beeper, monkeypatch):
    import beeper_bot.adapter as adapter_mod
    base = datetime.now(timezone.utc).replace(microsecond=0)
    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        await real_sleep(0)

    monkeypatch.setattr(adapter_mod, "_SLEEP", fast_sleep)
    beeper.history[GROUP] = [make_msg(id="g1", chatID=GROUP, timestamp=iso(base),
                                      senderID=FAMILY, text="기존")]
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # seeds g1 as the latest page
    assert len(beeper.saved.ids(GROUP)) == 1
    beeper.history[GROUP] = [  # the downtime gap, newest first
        make_msg(id="g3", chatID=GROUP, timestamp=iso(base + timedelta(seconds=30)),
                 senderID=FAMILY, text="누락2"),
        make_msg(id="g2", chatID=GROUP, timestamp=iso(base + timedelta(seconds=20)),
                 senderID=FAMILY, text="누락1"),
        make_msg(id="g1", chatID=GROUP, timestamp=iso(base), senderID=FAMILY, text="기존"),
    ]
    beeper.outbox.put_nowait({"type": "__close__"})  # drop the live connection
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 3, 5)  # reconnect recovered it


async def test_slow_backfills_never_block_the_connection(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.25)
    beeper.history_delay = 0.2
    extra1, extra2 = "!extra1:local-demochat.localhost", "!extra2:local-demochat.localhost"
    for room in (GROUP, OTHER_GROUP, extra1, extra2):
        beeper.chats[room] = {"id": room, "type": "group", "title": room, "accountID": ACCOUNT}
        beeper.history[room] = [make_msg(id=f"h-{room}", chatID=room, timestamp=now_iso(),
                                         senderID=FAMILY, text="복구할 메시지")]
    a = beeper.make(rooms={GROUP: {"collect": True}, OTHER_GROUP: {"collect": True},
                           extra1: {"collect": True}, extra2: {"collect": True}})
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    assert await a.connect() is True
    assert loop.time() - t0 < 1.5  # the budget held: connect did not wait out all four rooms
    assert await until(lambda: all(len(beeper.saved.ids(r)) == 1
                                   for r in (GROUP, OTHER_GROUP, extra1, extra2)), 5)


async def test_one_room_blocked_at_history_boundary(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.1)
    beeper.history_gate.clear()
    beeper.history[GROUP] = [make_msg(id="downtime", chatID=GROUP, timestamp=now_iso(),
                                      senderID=FAMILY, text="hello")]
    a = beeper.make(rooms={GROUP: {"collect": True}})
    conn = asyncio.create_task(a.connect())
    try:
        await asyncio.wait_for(beeper.history_started.wait(), 3)
        done, _ = await asyncio.wait([conn], timeout=1)
        assert conn in done, "connection still waiting on the blocked history request"
        assert conn.result()
    finally:
        beeper.history_gate.set()
        await asyncio.wait_for(conn, 3)
    assert await until(lambda: "downtime" in beeper.saved.ids(GROUP), 3)


async def test_one_slow_room_stays_inside_the_connect_budget(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 1.0)
    now = datetime.now(timezone.utc)
    beeper.history_delay = 0.4
    beeper.history_page_size = 2
    beeper.history[GROUP] = [make_msg(id=f"h{i}", chatID=GROUP, senderID=FAMILY,
                                      timestamp=iso(now - timedelta(minutes=i)))
                             for i in range(1, 20)]
    beeper.saved.add(GROUP, make_msg(id="old", chatID=GROUP,
                                     timestamp=iso(now - timedelta(hours=3))))
    a = beeper.make(rooms={GROUP: {"collect": True}})
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    assert await a.connect()
    assert loop.time() - t0 < 2.0  # the budget held despite 0.4s-per-page history
    checkpoint = beeper.saved.recovery(GROUP)
    assert checkpoint is not None and checkpoint["watermark"]  # the gap is durable
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 20, 10)  # old + h1..h19
    assert beeper.saved.recovery(GROUP) is None  # complete: the checkpoint clears


async def test_deletes_during_downtime_remove_the_stored_copy(beeper):
    m = make_msg(id="secret", chatID=GROUP, senderID=FAMILY, text="비밀",
                 timestamp=now_iso())
    beeper.saved.add(GROUP, m)
    beeper.history[GROUP] = [{**m, "isDeleted": True, "text": ""}]
    b = beeper.make(rooms={GROUP: {"collect": True}})
    await b.connect()
    assert not beeper.saved.ids(GROUP)


async def test_a_failed_history_endpoint_gets_bounded_backoff(beeper, monkeypatch):
    sleeps: list = []

    async def fake_sleep(delay):
        sleeps.append(delay)
    monkeypatch.setattr("beeper_bot.adapter._SLEEP", fake_sleep)
    beeper.history_status = 500
    beeper.saved.add(GROUP, make_msg(id="old", chatID=GROUP, timestamp=now_iso()))
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await background_done(a)
    assert sleeps == [1.0, 2.0]  # attempts 2 and 3 back off; the cap ends the run
    assert beeper.saved.recovery(GROUP) is not None  # resume position kept


async def test_a_hung_metadata_lookup_stays_inside_the_budget(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 1.0)
    a = beeper.make(rooms={GROUP: {"collect": True}})
    beeper.chat_delay = lambda lookup: 5
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    assert await a.connect()
    assert loop.time() - t0 < 2.0


async def test_recovery_fills_only_newer_than_the_stored_watermark(beeper):
    now = datetime.now(timezone.utc)
    base = [make_msg(id=f"b{i}", chatID=GROUP, senderID=FAMILY,
                     timestamp=iso(now - timedelta(minutes=100 + i)))
            for i in range(150)]
    beeper.history[GROUP] = base
    beeper.history_page_size = 100
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    assert len(beeper.saved.ids(GROUP)) == 100  # seeding takes the latest page only
    newer = [make_msg(id=f"n{i}", chatID=GROUP, senderID=FAMILY,
                      timestamp=iso(now - timedelta(seconds=i)))
             for i in range(120)]
    beeper.history[GROUP] = newer + base
    b = beeper.make(rooms={GROUP: {"collect": True}})
    await b.connect()
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 220, 5)
    ids = beeper.saved.ids(GROUP)
    assert sum(1 for i in ids if i.startswith("b")) == 100  # boundary untouched
    assert sum(1 for i in ids if i.startswith("n")) == 120  # the gap filled


async def test_resume_reconciles_the_new_head_and_the_older_tail(beeper):
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    anchor_ts = iso(now - timedelta(minutes=900))
    tail = [m(f"t{i}", 600 + i) for i in range(10)]  # t0 the newest tail message
    head = [m(f"h{i}", 10 + i) for i in range(5)]    # arrived above the frontier
    beeper.history_page_size = 5
    beeper.history[GROUP] = head + tail + [anchor]
    beeper.saved.add(GROUP, anchor)
    for stored in tail[:5]:  # a partial earlier walk stored the newest tail page
        beeper.saved.add(GROUP, stored)
    beeper.saved.set_recovery(GROUP,
                              {"cursor": "t4", "watermark": anchor_ts})
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 16, 5)
    assert {"cursor": "t4", "direction": "before"} in beeper.history_calls  # tail resumed
    live = make_msg(id="live", chatID=GROUP, senderID=FAMILY, timestamp=now_iso())
    await a._handle_entry(live)  # a live arrival while everything is caught up
    beeper.history[GROUP] = [live] + head + tail + [anchor]
    b = beeper.make(rooms={GROUP: {"collect": True}})
    await b.connect()
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 17, 5)
    ids = beeper.saved.ids(GROUP)
    assert ids == {"anchor", "live"} | {x["id"] for x in tail + head}


async def test_a_deferred_room_keeps_its_startup_position(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.3)
    now = datetime.now(timezone.utc)
    old = make_msg(id="old", chatID=GROUP, senderID=FAMILY,
                   timestamp=iso(now - timedelta(hours=5)))
    gap = [make_msg(id=f"a{i}", chatID=GROUP, senderID=FAMILY,
                    timestamp=iso(now - timedelta(minutes=10 + i))) for i in range(12)]
    beeper.history_page_size = 5
    beeper.history[GROUP] = gap + [old]
    beeper.history_gate.clear()  # no history page goes out until released
    beeper.saved.add(GROUP, old)
    a = beeper.make(rooms={GROUP: {"collect": True}})
    beeper.chat_delay = lambda lookup: 1.5 if lookup == 1 else 0  # past the startup budget
    await a.connect()  # the room defers: its history never got fetched
    live = make_msg(id="live", chatID=GROUP, senderID=FAMILY, timestamp=now_iso())
    beeper.history[GROUP] = [live] + gap + [old]
    await a._handle_entry(live)  # a live arrival while the recovery never started
    beeper.history_gate.set()    # only NOW does the deferred walk read the store
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 14, 5)
    ids = beeper.saved.ids(GROUP)
    assert sum(1 for i in ids if i.startswith("a")) == 12  # the whole gap filled
    assert "live" in ids and "old" in ids


async def test_a_rejected_cursor_does_not_block_recovery(beeper, monkeypatch):
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    tail = [m(f"t{i}", 600 + i) for i in range(10)]
    head = [m(f"h{i}", 10 + i) for i in range(5)]
    beeper.history_page_size = 5
    beeper.history[GROUP] = head + tail + [anchor]
    beeper.history_cursor_status = 400  # every cursor-carrying request is rejected

    async def quick(delay):
        await asyncio.sleep(0)
    monkeypatch.setattr("beeper_bot.adapter._SLEEP", quick)
    beeper.saved.add(GROUP, anchor)
    for stored in tail[:5]:
        beeper.saved.add(GROUP, stored)
    beeper.saved.set_recovery(GROUP,
                              {"cursor": "t4", "watermark": iso(now - timedelta(minutes=900))})
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 11, 5)  # head landed
    assert beeper.saved.recovery(GROUP) is not None  # the tail stays open
    assert sum(1 for i in beeper.saved.ids(GROUP) if i.startswith("h")) == 5


async def test_the_presence_gate_stays_inside_the_budget(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.5)
    a = beeper.make(rooms={GROUP: {"collect": True, "leave_without_owner": True}})
    beeper.chat_delay = lambda lookup: 0 if lookup == 1 else 3  # the gate's re-fetch hangs
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    assert await a.connect()
    assert loop.time() - t0 < 2.0  # the roster lookup waited out the budget, not 3s


async def test_a_cut_short_head_pass_keeps_its_bound_across_restarts(beeper):
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    anchor_ts = iso(now - timedelta(minutes=900))
    tail = [m(f"t{i}", 600 + i) for i in range(120)]  # the FIRST gap, half stored
    head = [m(f"h{i}", 10 + i) for i in range(80)]    # the SECOND gap (8 pages)
    beeper.history_page_size = 5
    beeper.history[GROUP] = head + tail + [anchor]
    beeper.saved.add(GROUP, anchor)
    for stored in tail[:50]:  # the first recovery was cut after 50 messages
        beeper.saved.add(GROUP, stored)
    beeper.saved.set_recovery(GROUP,
                              {"cursor": "t49", "watermark": anchor_ts})
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # the startup page cap cuts the head pass mid-way
    await background_done(a)
    ids = beeper.saved.ids(GROUP)
    assert ids == {m_["id"] for m_ in head + tail} | {"anchor"}  # 80/80 + 120/120
    assert beeper.saved.recovery(GROUP) is None  # completed, not falsely cleared mid-gap


async def test_live_arrival_before_a_deferred_head_does_not_skip_the_gap(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.05)
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    anchor_ts = iso(now - timedelta(minutes=900))
    tail = [m(f"t{i}", 600 + i) for i in range(10)]
    head = [m(f"h{i}", 10 + i) for i in range(15)]  # the second gap
    beeper.history_page_size = 5
    beeper.history[GROUP] = head + tail + [anchor]
    beeper.history_gate.clear()
    beeper.saved.add(GROUP, anchor)
    for stored in tail[:5]:
        beeper.saved.add(GROUP, stored)
    beeper.saved.set_recovery(GROUP,
                              {"cursor": "t4", "watermark": anchor_ts})
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # deferred: the bounded walk never fetched a page
    live = make_msg(id="live", chatID=GROUP, senderID=FAMILY, timestamp=now_iso())
    beeper.history[GROUP] = [live] + head + tail + [anchor]
    await a._handle_entry(live)  # stored while the continuation waits
    beeper.history_gate.set()
    await background_done(a)
    ids = beeper.saved.ids(GROUP)
    assert ids == {m_["id"] for m_ in head + tail} | {"anchor", "live"}  # 15/15
    assert beeper.saved.recovery(GROUP) is None


async def test_an_unwritable_checkpoint_file_keeps_the_bot_serving(beeper, monkeypatch):
    from beeper_bot import state as st

    def boom(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(st, "atomic_write_text", boom)
    beeper.history[GROUP] = [make_msg(id="h1", chatID=GROUP, senderID=FAMILY,
                                      timestamp=now_iso(), text="기록")]
    a = beeper.make(rooms={GROUP: {"collect": True}})
    assert await a.connect() is True  # the startup pin write fails: logged, not raised
    assert await a._backfill_collected() is None  # the reconnect pass survives too
    await a._handle_entry(make_msg(id="ok1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert [e.message_id for e in a.dispatched] == ["ok1"]  # dispatch keeps working


@pytest.mark.parametrize("how", ["config", "command", "leave"])
async def test_purging_a_room_clears_its_recovery_position(beeper, monkeypatch, how):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.05)
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    anchor_ts = iso(now - timedelta(minutes=900))
    tail = [m(f"t{i}", 600 + i) for i in range(10)]
    off_period = [m(f"o{i}", 1 + i) for i in range(10)]  # messages stored while off
    beeper.history_page_size = 5
    beeper.history[GROUP] = off_period + tail + [anchor]
    on = {GROUP: {"collect": True}}
    if how == "config":
        beeper.saved.add(GROUP, anchor)
        beeper.saved.set_recovery(GROUP, {"cursor": "t4", "watermark": anchor_ts})
        a = beeper.make(rooms={GROUP: {"collect": False}})
        await a.connect()  # the startup purge path clears records AND position
        b = beeper.make(rooms=on)
        await b.connect()
    else:
        beeper.saved.add(GROUP, anchor)
        for stored in tail[:5]:
            beeper.saved.add(GROUP, stored)
        beeper.saved.set_recovery(GROUP, {"cursor": "t4", "watermark": anchor_ts})
        b = beeper.make(rooms=on, enroll_owner=True)
        beeper.history_gate.clear()
        await b.connect()  # budget gone: the position stays outstanding
        assert beeper.saved.recovery(GROUP)
        if how == "command":
            await b._handle_entry(make_msg(id="off", chatID=GROUP, timestamp=now_iso(),
                                           senderID=ADMIN, text="/bot collect off"))
            assert not beeper.saved.ids(GROUP)
            await b._handle_entry(make_msg(id="on", chatID=GROUP, timestamp=now_iso(),
                                           senderID=ADMIN, text="/bot collect on"))
        else:  # leave: the tombstone purges, re-enrollment restarts clean
            await b._handle_entry(make_msg(id="lv", chatID=GROUP, timestamp=now_iso(),
                                           senderID=ADMIN, text="/bot leave"))
            assert not beeper.saved.ids(GROUP)
            await b._handle_entry(make_msg(id="re", chatID=GROUP, timestamp=now_iso(),
                                           senderID=ADMIN, mentions=[BOT], text="다시"))
            await b.disconnect()
            b = beeper.make(rooms=on, enroll_owner=True)
            await b.connect()
        beeper.history_gate.set()
    if how == "leave":
        # the re-enrollment message itself is stored, so a fresh start has no
        # room to seed below it — what matters is that NOTHING resurrects:
        # neither the pre-purge gap messages nor the off-period history
        await background_done(b)
        assert beeper.saved.ids(GROUP) == {"re"}
    else:
        assert await until(lambda: len(beeper.saved.ids(GROUP)) == 5, 5)
        assert beeper.saved.ids(GROUP) == {m_["id"] for m_ in off_period[:5]}
    # a clean seed stores ONE latest page — never the pre-purge gap messages
    assert await until(lambda: beeper.saved.recovery(GROUP) is None, 5)


@pytest.mark.parametrize("collect_again", [False, True])
async def test_a_failed_older_request_cannot_restore_a_purged_position(
        beeper, monkeypatch, collect_again):
    positions = []

    async def before_retry(delay):
        positions.append(beeper.saved.recovery(GROUP))
        beeper.history_status = 200

    monkeypatch.setattr("beeper_bot.adapter._SLEEP", before_retry)
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.05)
    beeper.history_gate.clear()
    beeper.saved.add(GROUP, make_msg(id="anchor", chatID=GROUP, senderID=FAMILY,
                                     timestamp=now_iso()))
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # deferred: the budget ran out
    beeper.history_started.clear()
    await asyncio.wait_for(beeper.history_started.wait(), 5)  # the continuation's request waits
    older_request, beeper.history_gate = beeper.history_gate, asyncio.Event()
    beeper.history_gate.set()
    for command in ["off", "on"] if collect_again else ["off"]:
        await a._handle_entry(make_msg(id=command, chatID=GROUP, timestamp=now_iso(),
                                       senderID=ADMIN, text=f"/bot collect {command}"))
        assert await until(lambda: beeper.saved.recovery(GROUP) is None)
    beeper.history_status = 500
    older_request.set()
    await background_done(a)
    assert positions == [None]
    assert not beeper.saved.ids(GROUP)


async def test_the_head_bound_survives_a_file_roundtrip(beeper):
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    anchor_ts = iso(now - timedelta(minutes=900))
    tail = [m(f"t{i}", 600 + i) for i in range(120)]
    head = [m(f"h{i}", 10 + i) for i in range(80)]
    beeper.history_page_size = 5
    beeper.history[GROUP] = head + tail + [anchor]
    beeper.saved.add(GROUP, anchor)
    for stored in tail[:50]:  # a partial earlier walk stored the newest tail page
        beeper.saved.add(GROUP, stored)
    beeper.saved.set_recovery(GROUP, {"cursor": "t49", "watermark": anchor_ts})
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # the startup page cap cuts the head pass; the cut is saved
    beeper.history_gate.clear()  # the continuation gets no page before the restart
    cut = beeper.saved.recovery(GROUP)
    assert cut is not None and cut.get("head_stop") is not None
    await a.disconnect()

    beeper.history_gate.set()
    b = beeper.make(rooms={GROUP: {"collect": True}})
    await b.connect()
    await background_done(b)
    ids = beeper.saved.ids(GROUP)
    assert ids == {x["id"] for x in head + tail} | {"anchor"}  # 80/80 + 120/120
    await b.disconnect()
    c = beeper.make(rooms={GROUP: {"collect": True}})
    await c.connect()
    await background_done(c)
    assert beeper.saved.ids(GROUP) == ids  # and it holds after another restart
    assert beeper.saved.recovery(GROUP) is None


async def test_a_head_longer_than_the_continuation_budget_advances(beeper, monkeypatch):
    async def quick(delay):
        await asyncio.sleep(0)
    monkeypatch.setattr("beeper_bot.adapter._SLEEP", quick)
    now = datetime.now(timezone.utc)

    def m(mid, seconds):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(seconds=seconds)))

    anchor = m("anchor", 72000)
    tail = [m(f"a{i}", 40000 + i) for i in range(12)]    # first gap (12 messages)
    head = [m(f"b{i}", 60 + i) for i in range(800)]      # second gap: 800 pages at size 1
    beeper.history_page_size = 1
    beeper.history[GROUP] = tail + [anchor]  # the first cut happens BEFORE the second gap
    beeper.saved.add(GROUP, anchor)
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # the first recovery is cut at the startup page cap (5 of 12)
    beeper.history_gate.clear()  # the continuation gets no page before the restart
    assert beeper.saved.recovery(GROUP) is not None
    await a.disconnect()

    beeper.history_gate.set()
    beeper.history[GROUP] = head + tail + [anchor]  # the second gap arrives
    b = beeper.make(rooms={GROUP: {"collect": True}})
    await b.connect()
    await background_done(b)
    fresh = m("fresh", 30)  # lands ABOVE the interrupted head walk's top
    beeper.history[GROUP] = [fresh] + head + tail + [anchor]
    counts = [len(beeper.saved.ids(GROUP))]  # partial: startup cap + exhausted attempts
    for _ in range(6):
        if beeper.saved.recovery(GROUP) is None:
            break
        before = len(beeper.saved.ids(GROUP))
        await b._backfill_collected()
        await background_done(b)
        after = len(beeper.saved.ids(GROUP))
        assert after > before  # bounded forward progress — never a reset loop
        counts.append(after)
    ids = beeper.saved.ids(GROUP)
    assert ids == {x["id"] for x in head + tail} | {"anchor", "fresh"}  # 800+1 / 12
    assert counts == sorted(counts) and len(set(counts)) == len(counts)
    assert beeper.saved.recovery(GROUP) is None


async def test_toggling_off_and_on_mid_pass_does_not_resurrect(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.05)
    now = datetime.now(timezone.utc)

    def m(mid, minutes):
        return make_msg(id=mid, chatID=GROUP, senderID=FAMILY,
                        timestamp=iso(now - timedelta(minutes=minutes)))

    anchor = m("anchor", 900)
    anchor_ts = iso(now - timedelta(minutes=900))
    tail = [m(f"t{i}", 600 + i) for i in range(120)]
    off_period = [m(f"o{i}", 1 + i) for i in range(30)]  # stored while off
    beeper.history_page_size = 10
    beeper.history[GROUP] = off_period + tail + [anchor]
    beeper.history_gate.clear()  # no history page completes until released
    beeper.saved.add(GROUP, anchor)
    for stored in tail[:50]:
        beeper.saved.add(GROUP, stored)
    beeper.saved.set_recovery(GROUP, {"cursor": "t49", "watermark": anchor_ts})
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()  # deferred: the gated history fetch cannot finish
    beeper.history_started.clear()
    await asyncio.wait_for(beeper.history_started.wait(), 5)  # the continuation read its position
    await a._handle_entry(make_msg(id="off", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot collect off"))
    assert not beeper.saved.ids(GROUP)  # purged while the page was in flight
    await a._handle_entry(make_msg(id="on", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot collect on"))
    beeper.history_gate.set()
    await background_done(a)
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 10, 5)
    ids = beeper.saved.ids(GROUP)
    assert ids == {x["id"] for x in off_period[:10]}  # the clean seed alone
    assert beeper.saved.recovery(GROUP) is None  # and the stale pass wrote no position


async def test_a_full_disk_at_startup_never_blocks_connect(beeper, monkeypatch):
    from beeper_bot import collection as cm
    from beeper_bot import state as st

    def boom(*args):
        raise OSError(28, "No space left on device")

    for name, mods, rooms in (
            ("checkpoint file only", [st], {GROUP: {"collect": True}}),
            ("whole disk, collecting", [st, cm], {GROUP: {"collect": True}}),
            ("whole disk, just turned off", [st, cm], {GROUP: {"collect": False}})):
        beeper.saved.add(GROUP, make_msg(id=f"old-{name}", chatID=GROUP,
                                         senderID=FAMILY, timestamp=now_iso()))
        b = beeper.make(rooms=rooms)
        with monkeypatch.context() as ctx:
            for mod in mods:
                ctx.setattr(mod, "atomic_write_text", boom)
            assert await b.connect() is True, name  # every startup write failure isolates
        await b._handle_entry(make_msg(id=f"m-{name}", chatID=GROUP, timestamp=now_iso(),
                                       senderID=FAMILY, mentions=[BOT], text="하이"))
        assert [e.message_id for e in b.dispatched] == [f"m-{name}"], name


async def test_recovery_never_collects_the_owner_control_command(beeper):
    m = make_msg(chatID=GROUP, senderID=ADMIN, text="/bot status", timestamp=now_iso())
    family_cmd = make_msg(id="m2", chatID=GROUP, senderID=FAMILY, text="/bot status",
                          timestamp=now_iso())
    a = beeper.make(rooms={GROUP: {"collect": True}})
    assert await a.connect()
    await a._handle_entry(m)
    assert beeper.sends and not beeper.saved.ids(GROUP)  # live: answered, not collected
    await a.disconnect()
    beeper.history[GROUP] = [m, family_cmd]
    b = beeper.make(rooms={GROUP: {"collect": True}})
    assert await b.connect()
    assert beeper.saved.ids(GROUP) == {"m2"}  # owner command never collects
