"""What a room sees when a send fails, through Hermes' own retry and redelivery code."""

import asyncio

import httpx
import pytest

from beeper_world import background_done, now_iso, until
from conftest import ACCOUNT, BOT, GROUP, OTHER_GROUP, make_msg
from gateway import delivery_ledger
from gateway.platforms import base


class Waits(list):
    """Hermes' retry waits, recorded instead of slept through."""

    on_wait = staticmethod(lambda: None)

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds):
        self.append(seconds)
        self.on_wait()


@pytest.fixture
def waits(monkeypatch):
    recorded = Waits()
    monkeypatch.setattr(base, "asyncio", recorded)
    monkeypatch.setattr(base.random, "uniform", lambda low, high: 0.0)
    return recorded


@pytest.mark.parametrize("answer,wait", [
    ({"status": 429, "headers": {"Retry-After": "7"}}, 7.0),
    ({"status": 429}, 2.0),
    ({"status": 503}, 2.0),
    ({"status": 503, "headers": {"Retry-After": "5"}}, 5.0),
])
async def test_refused_send_is_repeated_unchanged(beeper, waits, answer, wait):
    a = beeper.make()
    await a.connect()
    beeper.send_plan = [answer]
    result = await a._send_with_retry(GROUP, "답")
    assert (beeper.shown, waits) == (["답"], [wait])
    assert result.success is True


async def test_send_waits_for_an_unreachable_server(beeper, waits, unused_tcp_port):
    a = beeper.make()
    await a.connect()
    await a.get_chat_info(GROUP)
    a._http.base_url = f"http://127.0.0.1:{unused_tcp_port}"
    waits.on_wait = lambda: setattr(a._http, "base_url", beeper.url)
    await a._send_with_retry(GROUP, "답")
    assert (beeper.shown, waits) == (["답"], [2.0])


async def test_send_waits_for_a_reconnect(beeper, waits):
    a = beeper.make()
    await a.connect()
    client, a._http = a._http, None
    waits.on_wait = lambda: setattr(a, "_http", client)
    await a._send_with_retry(GROUP, "답")
    assert (beeper.shown, waits) == (["답"], [2.0])


async def test_long_rate_limit_is_left_to_the_delivery_ledger(beeper, waits):
    a = beeper.make()
    await a.connect()
    beeper.send_plan = [{"status": 429, "headers": {"Retry-After": "120"}}]
    result = await a._send_with_retry(GROUP, "답")
    assert (beeper.shown, waits) == ([], [])
    assert delivery_ledger.is_flood_error(result.error)
    assert delivery_ledger.flood_wait_seconds(result.error) == 120


@pytest.mark.parametrize("answer", [
    {"shown": True, "hang": True}, {"shown": True, "status": 500}])
async def test_uncertain_send_is_not_repeated(beeper, waits, answer):
    a = beeper.make()
    await a.connect()
    await a.get_chat_info(GROUP)
    a._http.timeout = httpx.Timeout(0.3)
    beeper.send_plan = [answer]
    result = await a._send_with_retry(GROUP, "답")
    assert (beeper.shown, waits) == (["답"], [])
    assert result.success is False


@pytest.mark.parametrize("status", [500, 503])
async def test_failed_chat_lookup_is_retried(beeper, waits, status):
    a = beeper.make()
    await a.connect()
    beeper.chat_plan = [status]
    await a._send_with_retry(GROUP, "답")
    assert (beeper.shown, waits) == (["답"], [2.0])


@pytest.mark.parametrize("lookup", ["missing", "other account"])
async def test_unverified_chat_is_never_sent_to(beeper, waits, lookup):
    a = beeper.make(rooms={OTHER_GROUP: {}})
    await a.connect()
    if lookup == "missing":
        beeper.chat_plan = [404]
    account = ACCOUNT if lookup == "missing" else "other-account"
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group", "accountID": account}
    beeper.chat_lookups.clear()
    result = await a._send_with_retry(OTHER_GROUP, "답")
    assert (beeper.sends, waits, beeper.chat_lookups) == ([], [], [OTHER_GROUP])
    assert result.error == "chat_unverified"


@pytest.mark.parametrize("answers,redeliveries", [
    ([{"shown": True, "hang": True}], 0),
    ([{"status": 400}, {"status": 400}], 1),
])
async def test_only_a_refused_reply_is_redelivered_later(beeper, monkeypatch, tmp_path,
                                                         answers, redeliveries):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    a = beeper.make()
    await a.connect()

    async def answer(event):
        await a.send_typing(GROUP)
        a._http.timeout = httpx.Timeout(0.3)
        return "답"

    a.set_message_handler(answer)
    del a.handle_message
    beeper.send_plan = answers
    beeper.push(make_msg(id="q1", chatID=GROUP, timestamp=now_iso(), mentions=[BOT], text="질문"))
    assert await until(lambda: beeper.sends)
    await background_done(a)
    assert len(delivery_ledger.pending_retries()) == redeliveries
    if not redeliveries:
        assert beeper.shown == ["답"]
        assert await until(lambda: ("del", GROUP, "q1", "✅") in beeper.reactions)
