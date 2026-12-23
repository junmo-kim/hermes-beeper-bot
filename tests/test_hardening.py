"""Hardening regressions: identity gates, sparse config, leave
validation + tombstone, toolset scoping, account binding, and the full response x access
policy matrix."""

from types import SimpleNamespace

import pytest

from beeper_world import now_iso, until
from conftest import (ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, OTHER_GROUP,
                      make_msg)

from beeper_bot.adapter import validate_config

IMPOSTER = "@imposter:local-demochat.localhost"
STRANGER = "@stranger:local-demochat.localhost"


@pytest.mark.parametrize("room", [GROUP, DMCHAT], ids=["group", "dm"])
@pytest.mark.parametrize("response", ["always", "mention"])
@pytest.mark.parametrize("access", ["everyone", "allowlist", "owner"])
async def test_response_and_access_decide_who_is_served(beeper, room, response, access):
    """Photos without text pass through the same two gates as text."""
    a = beeper.make(rooms={room: {"response": response, "access": access, "users": [FAMILY]}})
    await a.connect()
    for sender in (ADMIN, FAMILY, STRANGER):
        for tagged in (True, False):
            await a._handle_entry(make_msg(
                id=f"{sender}/{tagged}", chatID=room, timestamp=now_iso(), senderID=sender,
                mentions=[BOT] if tagged else [], type="IMAGE", text=None,
                attachments=[{"type": "IMAGE", "id": "mxc://demo/photo"}]))
    senders = {"everyone": {ADMIN, FAMILY, STRANGER}, "allowlist": {ADMIN, FAMILY},
               "owner": {ADMIN}}[access]
    tags = {"always": {True, False}, "mention": {True}}[response]
    assert {e.message_id for e in a.dispatched} == {f"{s}/{t}" for s in senders for t in tags}


async def test_empty_sender_never_served(beeper):
    a = beeper.make()
    await a.connect()
    await a._handle_entry(make_msg(id="es1", chatID=GROUP, timestamp=now_iso(),
                                   senderID="", mentions=[BOT], text="/bot status"))
    assert not a.dispatched and beeper.sends == []


async def test_owner_grant_is_exact_id_never_display_name(beeper):
    beeper.chats[GROUP]["participants"] = {"hasMore": False, "total": 4, "items": [
        {"id": ADMIN, "fullName": "비서"},
        {"id": IMPOSTER, "fullName": "오너"},
        {"id": FAMILY, "fullName": "엄마"},
        {"id": BOT, "fullName": "비퍼", "isSelf": True}]}
    a = beeper.make(names={ADMIN: "오너"})
    await a.connect()
    await a._handle_entry(make_msg(id="og1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=IMPOSTER, senderName="오너", mentions=[BOT],
                                   text="/bot status"))
    assert not a.dispatched  # consumed by the adapter, never dispatched
    assert any("Only the owner" in s["text"] for s in beeper.sends)  # consumed refusal, not the status


def test_validate_config_rejects_empty_identity():
    def cfg(**extra):
        return SimpleNamespace(extra=extra)

    base = dict(beeper_url="http://beeper.test", beeper_token="t", account_id="a", owner="o")
    assert validate_config(cfg(**base)) is True
    assert validate_config(cfg(**{**base, "account_id": ""})) is False
    assert validate_config(cfg(**{**base, "account_id": "  "})) is False
    assert validate_config(cfg(**{**base, "owner": ""})) is False
    assert validate_config(cfg(**{k: v for k, v in base.items() if k != "owner"})) is False


async def test_sparse_room_config_inherits_defaults(beeper):
    a = beeper.make(rooms={GROUP: {}, OTHER_GROUP: {"memory": "shared"}},
                   room_defaults={"response": "always", "access": "owner"})
    await a.connect()
    # room_defaults (response=always, access=owner) are inherited by both rooms;
    # the partial memory override survives on OTHER_GROUP only
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group", "title": "타방",
                                 "accountID": ACCOUNT}
    beeper.push(make_msg(id="sc1", chatID=OTHER_GROUP, timestamp=now_iso(),
                         senderID=ADMIN, mentions=[], text="점심"))
    beeper.push(make_msg(id="sc2", chatID=GROUP, timestamp=now_iso(),
                         senderID=FAMILY, mentions=[], text="남이 말해도"))
    beeper.push(make_msg(id="sc3", chatID=GROUP, timestamp=now_iso(),
                         senderID=ADMIN, mentions=[], text="오너 발언"))
    assert await until(lambda: len(a.dispatched) == 2)
    await beeper.drained()
    assert len(a.dispatched) == 2  # access=owner gated FAMILY in both rooms
    served = {e.source.chat_id: e for e in a.dispatched}
    assert served[OTHER_GROUP].source.shared_session is True  # the partial override survived
    assert served[GROUP].source.shared_session is False
    # an invalid value drops that room's override instead of poisoning the whole config:
    # DMCHAT falls back to the unknown-DM owner gate, the valid sibling survives
    b = beeper.make(rooms={GROUP: {}, DMCHAT: {"response": "shout"}})
    await b.connect()
    await b._handle_entry(make_msg(id="sc4", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="누구세요"))
    await b._handle_entry(make_msg(id="sc5", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[], text="점심"))
    await beeper.drained()
    assert not b.dispatched
    await b._handle_entry(make_msg(id="sc6", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="오너"))
    assert await until(lambda: b.dispatched)


async def test_leave_validates_fresh_chat_before_post(beeper):
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    # a plain message caches the valid metadata first; the leave command then
    # re-fetches and must catch metadata that went foreign since the cache
    await a._handle_entry(make_msg(id="lv0", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="확인"))
    beeper.chats[GROUP]["accountID"] = "someone-else"  # stale/foreign metadata
    await a._handle_entry(make_msg(id="lv1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == []  # no Matrix POST without verified metadata
    assert any("failed" in s["text"] for s in beeper.sends)
    await a._handle_entry(make_msg(id="lv2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert any("Room settings" in s["text"] for s in beeper.sends)  # nothing removed, no tombstone


async def test_tombstone_suppresses_static_reactivation(beeper):
    a = beeper.make(rooms={GROUP: {"response": "always"}}, enroll_owner=True)
    await a.connect()
    await a._handle_entry(make_msg(id="ts1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [GROUP]
    assert not (await a.send(GROUP, "나간 뒤 알림")).success  # no send after leaving
    # the tombstone survives a restart: the static config entry cannot reactivate
    b = beeper.make(rooms={GROUP: {"response": "always"}}, enroll_owner=True)
    await b.connect()
    await b._handle_entry(make_msg(id="ts2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="아직 여기요?"))
    assert not b.dispatched  # a known response=always room would have answered
    await b._handle_entry(make_msg(id="ts3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="다시 시작"))
    assert len(b.dispatched) == 1  # the owner's mention re-enrolls
    assert (await b.send(GROUP, "환영")).success  # sends work again


async def test_leave_failure_keeps_room_serving(beeper):
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    beeper.leave_status = 500  # the Matrix leave POST itself fails; sends still work
    await a._handle_entry(make_msg(id="lf1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == []
    await a._handle_entry(make_msg(id="lf1b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert any("Room settings" in s["text"] for s in beeper.sends)  # no tombstone on failure
    beeper.push(make_msg(id="lf2", chatID=GROUP, timestamp=now_iso(), mentions=[BOT],
                        text="계속 할까?"))
    assert await until(lambda: a.dispatched)
    assert len(a.dispatched) == 1  # the room never stopped serving


async def test_dm_leave_tombstone_and_owner_reenroll(beeper):
    """A left DM stays quiet (no dispatched turns whose replies send() would drop)
    and an owner DM re-enrolls it — 1:1 chats have no mention concept."""
    a = beeper.make(rooms={DMCHAT: {"access": "everyone"}}, enroll_owner=True)
    await a.connect()
    await a._handle_entry(make_msg(id="dl1", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [DMCHAT]
    assert not (await a.send(DMCHAT, "나간 뒤")).success  # no send after leaving
    await a._handle_entry(make_msg(id="dl2", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, text="누구세요"))
    assert not a.dispatched  # a stranger's DM burns no agent turn
    await a._handle_entry(make_msg(id="dl3", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="다시"))
    assert len(a.dispatched) == 1  # the owner DM re-enrolls
    assert (await a.send(DMCHAT, "환영")).success  # re-enrollment restored sends


async def test_commands_and_leave_are_account_bound(beeper):
    a1 = beeper.make(account_id="acc_one", rooms={}, enroll_owner=True)
    a2 = beeper.make(account_id="acc_two", rooms={}, enroll_owner=True)
    assert await a1.connect() and await a2.connect()
    for a in (a1, a2):
        beeper.chats[GROUP] = {**beeper.chats[GROUP], "accountID": a.account_id}
        await a._handle_entry(make_msg(id=f"ab-{a.account_id}", chatID=GROUP,
                                       timestamp=now_iso(), senderID=ADMIN,
                                       mentions=[BOT], accountID=a.account_id))
    assert len(a1.dispatched) == 1 and len(a2.dispatched) == 1
    beeper.chats[GROUP]["accountID"] = "acc_one"  # only account one may leave this chat
    await a1._handle_entry(make_msg(id="ab-leave", chatID=GROUP, timestamp=now_iso(),
                                    senderID=ADMIN, accountID="acc_one", text="/bot leave"))
    assert beeper.posted_leave == [GROUP]
    assert not (await a1.send(GROUP, "유령 메시지")).success  # account one left
    assert (await a2.send(GROUP, "아직 활동 중")).success    # account two unaffected
    await a1._handle_entry(make_msg(id="ab-quiet", chatID=GROUP, timestamp=now_iso(),
                                    senderID=FAMILY, mentions=[BOT], accountID="acc_one"))
    assert len(a1.dispatched) == 1  # account one's left room serves nothing more
    await a2._handle_entry(make_msg(id="ab-serve", chatID=GROUP, timestamp=now_iso(),
                                    senderID=FAMILY, mentions=[BOT], accountID="acc_two"))
    assert len(a2.dispatched) == 2  # account two keeps serving undisturbed


async def test_unregistered_and_nonowner_commands_consumed(beeper):
    a = beeper.make(rooms={})
    await a.connect()
    await a._handle_entry(make_msg(id="uc1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="/bot status"))
    assert not a.dispatched  # consumed by the adapter, never reaches the agent
    assert beeper.sends == []  # an unregistered room never answers a stranger at all
    # in a known room a non-owner command is a consumed refusal too
    b = beeper.make()
    await b.connect()
    await b._handle_entry(make_msg(id="uc2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="/bot leave"))
    assert not b.dispatched
    assert any("Only the owner" in s["text"] for s in beeper.sends)
    await b._handle_entry(make_msg(id="uc3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="그래도 동작합니다"))
    assert await until(lambda: b.dispatched)  # the refusal left the registration untouched


def test_members_tool_denies_tombstoned_room(registered, monkeypatch, hermes_home):
    from pathlib import Path

    from gateway.config import Platform
    from gateway.session_context import clear_session_vars, set_session_vars

    from beeper_bot import adapter as adapter_mod
    from beeper_bot.rooms import RoomStore

    cfg = SimpleNamespace(platforms={Platform("beeper_bot"): SimpleNamespace(
        extra={"account_id": ACCOUNT, "rooms": {GROUP: {}}})})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    store = RoomStore(Path(hermes_home) / "beeper-bot")
    store.set(ACCOUNT, GROUP, {"disabled": True})  # configured AND stored: the tombstone wins
    tokens = set_session_vars(platform="beeper_bot", chat_type="group", chat_id=GROUP)
    try:
        assert "error" in adapter_mod.current_members({})
    finally:
        clear_session_vars(tokens)
