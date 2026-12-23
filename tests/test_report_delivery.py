"""Scheduled reports through the adapter: recovery order, retries and restarts."""

import asyncio
from datetime import datetime, timedelta, timezone

from beeper_world import FrozenDatetime, background_done, tg_env, until
from conftest import ACCOUNT, ADMIN, FAMILY, GROUP, iso, make_msg


async def test_due_report_delivers_after_the_startup_backfill(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.collection.datetime", FrozenDatetime)
    tg_env(monkeypatch, beeper.url)
    beeper.history[GROUP] = [make_msg(id="hist1", chatID=GROUP,
                                      timestamp="2026-12-20T12:00:00.000Z",
                                      senderID=FAMILY, text="report me")]
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"timezone": "UTC", "daily": {"enabled": True, "at": "00:00"}})
    await a.connect()
    assert await until(lambda: beeper.saved.reported("daily:2026-12-20"))
    assert len(beeper.saved.ids(GROUP)) == 1  # the backfill filled the period
    assert len(beeper.tg_sends) == 1  # the due report DELIVERED (was: silently empty-marked)
    assert beeper.saved.reported("daily:2026-12-20") is True


async def test_due_report_waits_for_deferred_backfill(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.collection.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.2)
    tg_env(monkeypatch, beeper.url)
    beeper.history_delay = 0.15
    slow = "!slow:local-demochat.localhost"
    mid = "!mid:local-demochat.localhost"
    for room in (GROUP, mid, slow):
        beeper.chats[room] = {"id": room, "type": "group", "title": room, "accountID": ACCOUNT}
    beeper.history[slow] = [make_msg(id="slow1", chatID=slow,
                                     timestamp="2026-12-20T12:00:00.000Z",
                                     senderID=FAMILY, text="천천히 도착한 메시지")]
    a = beeper.make(rooms={GROUP: {"collect": True}, mid: {"collect": True},
                           slow: {"collect": True}},
                    reports={"timezone": "UTC",
                             "daily": {"enabled": True, "at": "00:00"}})
    await a.connect()  # GROUP and mid spend the budget; slow is deferred
    assert await until(lambda: len(beeper.tg_sends) == 1, 5)  # the first tick waited, then delivered
    # the reported-mark commits right AFTER the send response: wait for it too
    assert await until(lambda: beeper.saved.reported("daily:2026-12-20"), 2)


async def test_report_after_deferred_limit(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.collection.datetime", FrozenDatetime)
    tg_env(monkeypatch, beeper.url)
    beeper.history[GROUP] = [make_msg(id="hist1", chatID=GROUP,
                                      timestamp="2026-12-20T12:00:00.000Z",
                                      senderID=FAMILY, text="report me")]
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"timezone": "UTC",
                             "daily": {"enabled": True, "at": "00:00"}})
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr("beeper_bot.adapter._DEFERRED_REPORT_WAIT_SECONDS", 0.05)
    beeper.history_gate.clear()
    real_tick = a._report_tick
    ticks: list = []

    async def counting_tick(*args, **kwargs):
        ticks.append(1)
        return await real_tick(*args, **kwargs)
    a._report_tick = counting_tick

    await a.connect()
    await asyncio.wait_for(beeper.history_started.wait(), 3)
    # Deterministically wait for the report loop's attempt while the gate is
    # STILL closed (an event, never a sleep): it must refuse to finalize.
    assert await until(lambda: ticks, 5)
    assert not beeper.saved.reported("daily:2026-12-20")
    assert beeper.tg_sends == []
    beeper.history_gate.set()
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 1, 5)
    await background_done(a)

    await a._report_tick()  # recovery finished: the due period delivers now
    assert len(beeper.tg_sends) == 1
    assert beeper.saved.reported("daily:2026-12-20")
    await a._report_tick()  # and exactly once — no duplicate send
    assert len(beeper.tg_sends) == 1


async def test_report_finalizes_once_recovery_genuinely_fails(beeper, monkeypatch):
    monkeypatch.setattr("beeper_bot.adapter.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.collection.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.adapter._BACKFILL_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr("beeper_bot.adapter._DEFERRED_REPORT_WAIT_SECONDS", 0.05)

    async def instant_sleep(delay):  # no fixed waits in this test either — but
        await asyncio.sleep(0)       # yield to the loop, or the report spin starves it
    monkeypatch.setattr("beeper_bot.adapter._SLEEP", instant_sleep)
    beeper.history_status = 500  # every history fetch fails: attempts exhaust
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"timezone": "UTC",
                             "daily": {"enabled": True, "at": "00:00"}})
    await a.connect()
    await background_done(a)
    await a._report_tick()
    assert beeper.saved.reported("daily:2026-12-20")  # empty is terminal
    assert beeper.tg_sends == []


async def test_a_transiently_failed_report_retries_its_original_period(beeper,
                                                                      monkeypatch,
                                                                      frozen_clock):
    tg_env(monkeypatch, beeper.url)
    beeper.tg_status = 500
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"daily": {"enabled": True, "at": "08:00"}})
    assert await a.connect()
    await a._handle_entry(make_msg(chatID=GROUP, timestamp=iso(frozen_clock)))
    tick = datetime(2026, 12, 21, 23, 59, 45, tzinfo=timezone.utc)
    await a._report_tick(tick)
    assert len(beeper.tg_sends) == 1                    # the attempt happened (500)
    assert not beeper.saved.reported("daily:2026-12-20")  # the key stays open
    pending = beeper.saved.pending_reports()           # persisted for a restart
    assert set(pending) == {"daily:2026-12-20"}
    assert set(pending["daily:2026-12-20"]) == {"label", "since", "until"}
    beeper.tg_status = 200
    await a._report_tick(tick + timedelta(minutes=1))   # past midnight
    assert len(beeper.tg_sends) == 2                    # the SAME period retried
    assert beeper.saved.reported("daily:2026-12-20")
    assert beeper.saved.pending_reports() == {}        # the retry cleared it
    await a._report_tick(tick + timedelta(minutes=482))
    assert len(beeper.tg_sends) == 2                    # never twice


async def test_a_failed_report_period_survives_a_restart(beeper, monkeypatch,
                                                         frozen_clock):
    tg_env(monkeypatch, beeper.url)
    opts = dict(rooms={GROUP: {"collect": True}},
                reports={"daily": {"enabled": True, "at": "08:00"}})
    a = beeper.make(**opts)
    assert await a.connect()
    await a._handle_entry(make_msg(chatID=GROUP, timestamp=iso(frozen_clock)))
    tick = datetime(2026, 12, 21, 23, 59, 45, tzinfo=timezone.utc)
    beeper.tg_status = 500
    await a._report_tick(tick)
    assert len(beeper.tg_sends) == 1
    await a.disconnect()

    class RestartClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (tick + timedelta(minutes=1)).astimezone(tz)  # 00:00:45, next day

    monkeypatch.setattr("beeper_bot.adapter.datetime", RestartClock)
    monkeypatch.setattr("beeper_bot.collection.datetime", RestartClock)
    beeper.tg_status = 200
    b = beeper.make(language="ko", **opts)
    assert await b.connect()
    assert beeper.saved.ids(GROUP) == {"m1"}            # the source survived
    assert await until(lambda: beeper.saved.reported("daily:2026-12-20"))
    for minutes in (1, 2, 482, 1921):
        await b._report_tick(tick + timedelta(minutes=minutes))
    assert len(beeper.tg_sends) == 2                     # retried once …
    assert "Daily 2026-12-20" in beeper.tg_sends[0]["text"]
    assert "일간 2026-12-20" in beeper.tg_sends[1]["text"]
    assert beeper.saved.reported("daily:2026-12-20")
    assert beeper.saved.pending_reports() == {}          # nothing left pending


async def test_a_pending_period_rebuilt_empty_when_collection_turns_off(beeper,
                                                                        monkeypatch,
                                                                        frozen_clock):
    tg_env(monkeypatch, beeper.url)
    beeper.tg_status = 500
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"daily": {"enabled": True, "at": "08:00"}})
    assert await a.connect()
    await a._handle_entry(make_msg(chatID=GROUP, timestamp=iso(frozen_clock)))
    tick = datetime(2026, 12, 21, 23, 59, 45, tzinfo=timezone.utc)
    await a._report_tick(tick)
    assert len(beeper.tg_sends) == 1
    assert "daily:2026-12-20" in beeper.saved.pending_reports()
    await a._handle_entry(make_msg(id="m2", chatID=GROUP, senderID=ADMIN,
                                   text="/bot collect off", timestamp=iso(frozen_clock)))
    assert not beeper.saved.ids(GROUP)
    beeper.tg_status = 200
    await a._report_tick(tick + timedelta(minutes=1))
    assert len(beeper.tg_sends) == 1                     # nothing left to report
    assert beeper.saved.reported("daily:2026-12-20")  # terminal, like an empty period
    assert beeper.saved.pending_reports() == {}


async def test_a_pending_period_ends_on_permanent_error(beeper, monkeypatch,
                                                        frozen_clock):
    tg_env(monkeypatch, beeper.url)
    beeper.tg_status = 500
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"daily": {"enabled": True, "at": "08:00"}})
    assert await a.connect()
    await a._handle_entry(make_msg(chatID=GROUP, timestamp=iso(frozen_clock)))
    tick = datetime(2026, 12, 21, 23, 59, 45, tzinfo=timezone.utc)
    await a._report_tick(tick)                           # attempt 1: 500
    assert len(beeper.tg_sends) == 1
    beeper.tg_status = 403
    await a._report_tick(tick + timedelta(minutes=1))    # attempt 2: permanent
    assert len(beeper.tg_sends) == 2
    assert beeper.saved.reported("daily:2026-12-20")
    assert beeper.saved.pending_reports() == {}
    await a._report_tick(tick + timedelta(minutes=482))  # no endless retry loop
    await a._report_tick(tick + timedelta(minutes=1921))
    assert len(beeper.tg_sends) == 2
