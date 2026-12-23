"""Adapter integration tests; need Hermes importable (run inside the hermes image)."""

import asyncio
import io
import json
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from beeper_world import TOKEN, now_iso, until
from conftest import ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, OTHER_GROUP, make_msg
from gateway.platforms.event import MessageType

from beeper_bot import adapter as adapter_mod
from beeper_bot.adapter import BeeperBotAdapter


aiohttp = pytest.importorskip("aiohttp")


async def test_dm_dispatches_with_sender_name(beeper):
    a = beeper.make()
    assert await a.connect() is True
    assert await until(lambda: beeper.subscriptions)
    assert beeper.subscriptions == [{"type": "subscriptions.set", "chatIDs": ["*"]}]
    assert set(beeper.auth_seen) == {f"Bearer {TOKEN}"}
    beeper.push(make_msg(id="d1", timestamp=now_iso(), senderName="오너님", text="@비퍼 /new"))
    assert await until(lambda: a.dispatched)
    ev = a.dispatched[0]
    assert ev.text == "/new"
    assert ev.message_type == MessageType.TEXT
    assert ev.message_id == "d1"
    assert ev.source.chat_id == DMCHAT
    assert ev.source.chat_type == "dm"
    assert ev.source.chat_name == "오너"
    assert ev.source.user_id == ADMIN
    assert ev.source.user_name == "오너"  # extra.names wins over senderName


async def test_sender_name_fallback_when_not_mapped(beeper):
    a = beeper.make(rooms={GROUP: {}, DMCHAT: {"access": "everyone"}})
    await a.connect()
    beeper.push(make_msg(id="d2", timestamp=now_iso(), senderID=FAMILY, senderName="엄마",
                        mentions=[BOT]))
    assert await until(lambda: a.dispatched)
    assert a.dispatched[0].source.user_name == "엄마"


async def test_dm_restricted_by_default(beeper):
    a = beeper.make()  # DMCHAT unconfigured -> access owner
    await a.connect()
    beeper.push(make_msg(id="dmx", timestamp=now_iso(), senderID=FAMILY, text="누구세요"))
    await beeper.drained()
    assert a.dispatched == []


async def test_unauthorized_dm_sender_is_silent_before_commands(beeper):
    """An unapproved DM sender never reaches command processing, reactions,
    observation or dispatch: an access: everyone DM still owes nothing to a
    sender the core allowlist (allow_from) does not list — not even a refusal."""
    a = beeper.make(rooms={DMCHAT: {"access": "everyone", "collect": True, "alerts": "all"}},
                   allow_from=[ADMIN])
    await a.connect()
    await a._handle_entry(make_msg(id="udm1", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, text="/bot status"))
    await a._handle_entry(make_msg(id="udm2", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, senderName="엄마", text="누구세요"))
    assert beeper.sends == []                    # no command refusal, no reply
    assert not a.dispatched
    assert beeper.reactions == []                # no pending ack
    assert not beeper.saved.ids(DMCHAT)     # not observed, not collected
    # the listed sender still gets the full path
    await a._handle_entry(make_msg(id="udm3", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert beeper.sends and "Room settings" in beeper.sends[-1]["text"]


async def test_dm_allowlist_narrows_an_everyone_room(beeper):
    """The intersection never widens: a configured access: everyone DM admits
    only the allowlisted sender, and the listed sender is unaffected. Both
    spellings the core reads (allow_from, allowed_users) narrow identically."""
    for spec in ({"allow_from": [ADMIN]}, {"allowed_users": [ADMIN]}):
        a = beeper.make(rooms={DMCHAT: {"access": "everyone"}}, **spec)
        await a.connect()
        await a._handle_entry(make_msg(id="xn1", chatID=DMCHAT, timestamp=now_iso(),
                                       senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
        assert not a.dispatched  # the room policy would answer; the allowlist narrows it
        await a._handle_entry(make_msg(id="xn2", chatID=DMCHAT, timestamp=now_iso(),
                                       senderID=ADMIN, mentions=[BOT], text="@비퍼 안녕"))
        assert await until(lambda a=a: a.dispatched)  # default-arg binds the loop variable
        assert len(a.dispatched) == 1
        await a.disconnect()


async def test_dm_allow_all_env_widens_only_the_core_side(beeper, monkeypatch):
    """BEEPER_BOT_ALLOW_ALL_USERS opens the core side of the intersection; the
    room policy still narrows on its own."""
    a = beeper.make(rooms={DMCHAT: {"access": "everyone"}}, allow_from=[ADMIN])
    await a.connect()
    await a._handle_entry(make_msg(id="aa1", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
    assert not a.dispatched
    monkeypatch.setenv("BEEPER_BOT_ALLOW_ALL_USERS", "true")
    await a._handle_entry(make_msg(id="aa2", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
    assert await until(lambda: len(a.dispatched) == 1)


async def test_unlisted_owner_dm_is_narrowed_too(beeper):
    """No widening for the owner either: an allowlist without the owner's exact
    senderID drops owner DMs as well — while group behavior is untouched."""
    a = beeper.make(rooms={DMCHAT: {"access": "everyone"}, GROUP: {}}, allow_from=[FAMILY])
    await a.connect()
    await a._handle_entry(make_msg(id="ow1", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert beeper.sends == [] and not a.dispatched  # even the owner's command is silent
    await a._handle_entry(make_msg(id="ow2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="/bot status"))
    assert beeper.sends and "Room settings" in beeper.sends[-1]["text"]  # groups unaffected


@pytest.mark.parametrize("chat", [
    None,
    {"accountID": "other-account"},
    {"accountID": None},
    {"id": "different-id"},
    {"type": "broadcast"},
], ids=["missing", "other-account", "no-account", "other-chat", "unknown-type"])
async def test_unverified_chat_metadata_is_silent_until_corrected(beeper, chat):
    a = beeper.make(rooms={DMCHAT: {"access": "everyone"}})
    await a.connect()
    valid = beeper.chats.pop(DMCHAT)
    if chat is not None:
        beeper.chats[DMCHAT] = {**valid, **chat}
    await a._handle_entry(make_msg(id="bad", timestamp=now_iso(), text="/bot help"))
    await a._handle_entry(make_msg(id="bad2", timestamp=now_iso(), mentions=[BOT]))
    assert (beeper.sends, a.dispatched) == ([], [])
    beeper.chats[DMCHAT] = valid
    await a._handle_entry(make_msg(id="good", timestamp=now_iso(), mentions=[BOT]))
    assert [e.message_id for e in a.dispatched] == ["good"]


async def test_group_mention_dispatched_as_group(beeper):
    a = beeper.make()
    await a.connect()
    beeper.push(make_msg(id="g2", chatID=GROUP, timestamp=now_iso(), mentions=[BOT], text="@비퍼 안녕"))
    assert await until(lambda: a.dispatched)
    assert a.dispatched[0].source.chat_type == "group"
    assert a.dispatched[0].source.chat_name == "가족방"
    assert a.dispatched[0].text == "안녕"


async def test_reply_to_bot_toggle(beeper):
    beeper.messages[(GROUP, "bot1")] = make_msg(id="bot1", chatID=GROUP, isSender=True)
    a = beeper.make(reply_to_bot_counts=False)
    await a.connect()
    beeper.push(make_msg(id="g5", chatID=GROUP, timestamp=now_iso(), mentions=[], linkedMessageID="bot1"))
    await beeper.drained()
    assert a.dispatched == []


async def test_duplicate_upsert_once(beeper):
    a = beeper.make()
    await a.connect()
    m = make_msg(id="dup", timestamp=now_iso())
    beeper.push(m)
    beeper.push(dict(m))
    beeper.push(dict(m))
    assert await until(lambda: a.dispatched)
    await beeper.drained()
    assert len(a.dispatched) == 1


async def test_own_and_other_account_dropped(beeper):
    a = beeper.make()
    await a.connect()
    beeper.push(make_msg(id="s1", timestamp=now_iso(), isSender=True))
    beeper.push(make_msg(id="s2", timestamp=now_iso(), senderID=BOT))  # self id from /v1/accounts
    beeper.push(make_msg(id="s3", timestamp=now_iso(), accountID="secondary_x"))
    await beeper.drained()
    assert a.dispatched == []


async def test_reply_sets_reply_to_message_id(beeper):
    a = beeper.make()
    await a.connect()
    res = await a.send(GROUP, "응답", reply_to="g1")
    assert res.success is True and res.message_id == "sent-1"
    assert beeper.sends == [{"text": "응답", "replyToMessageID": "g1", "chat": GROUP}]
    await a.send(DMCHAT, "무답장")
    assert "replyToMessageID" not in beeper.sends[1]


async def test_connect_fails_when_beeper_down(beeper, caplog):
    beeper.info_status = 503
    a = beeper.make()
    with caplog.at_level("INFO"):
        assert await a.connect() is False
    assert "beeper_unreachable" in caplog.text


async def test_ws_reconnect_backoff(beeper, monkeypatch, caplog):
    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(d):
        delays.append(d)
        await real_sleep(0)

    monkeypatch.setattr(adapter_mod, "_SLEEP", fake_sleep)
    a = beeper.make()
    await a.connect()
    beeper.close_ws_immediately = True
    with caplog.at_level("INFO"):
        # drop the live connection by closing it from the server side via a poison event
        beeper.outbox.put_nowait({"type": "__close__"})
        assert await until(lambda: len(delays) >= 4, 5)
    assert "ws_reconnect" in caplog.text
    for i, d in enumerate(delays[:4]):
        base = min(60, 2 ** i)
        assert 0.5 * base <= d <= base, (i, d)
    assert beeper.ws_connections >= 4


async def test_chat_info_cached(beeper):
    a = beeper.make()
    await a.connect()
    assert await a.get_chat_info(GROUP) == {"name": "가족방", "type": "group", "chat_id": GROUP}
    assert await a.get_chat_info(DMCHAT) == {"name": "오너", "type": "dm", "chat_id": DMCHAT}


async def test_register_registers_beeper_bot_platform(registered):
    from gateway.platform_registry import platform_registry

    e = platform_registry.get("beeper_bot")
    assert e is registered
    assert e.adapter_factory is BeeperBotAdapter
    assert e.allowed_users_env == "BEEPER_BOT_ALLOWED_USERS"
    assert e.allow_all_env == "BEEPER_BOT_ALLOW_ALL_USERS"
    assert e.max_message_length == 4000
    assert "plain text" in e.platform_hint
    assert e.required_env == ["BEEPER_BOT_BEEPER_URL", "BEEPER_BOT_BEEPER_TOKEN"]


async def test_owner_enrollment(beeper):
    opts = dict(rooms={}, owner=ADMIN, enroll_owner=True, self_ids=[BOT])
    a = beeper.make(**opts)
    await a.connect()

    async def send(adapter, mid, sender=ADMIN, mentions=None, **kwargs):
        await adapter._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(),
            senderID=sender, mentions=mentions, text="@비퍼 안녕", **kwargs))

    await send(a, "foreign", FAMILY, [BOT])
    await send(a, "plain")
    await send(a, "wrong", ADMIN, [FAMILY])
    await send(a, "reply", linkedMessageID="bot1")
    assert not a.dispatched
    await send(a, "owner", ADMIN, [BOT])
    await send(a, "owner", ADMIN, [BOT])  # duplicate: consumed by the deduplicator
    assert len(a.dispatched) == 1
    b = beeper.make(**opts)  # same Hermes home: the enrollment persisted
    await b.connect()
    await send(b, "family", FAMILY, [BOT])
    assert len(b.dispatched) == 1
    await b._handle_entry(make_msg(id="other", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY))
    assert len(b.dispatched) == 1  # unaddressed ordinary text
    c = beeper.make(**dict(opts, enroll_owner=False))
    await c.connect()
    await send(c, "disabled", ADMIN, [BOT])
    # enroll_owner only gates NEW enrollments; the persisted room keeps serving.
    assert len(c.dispatched) == 1


async def test_beeper_identity_distinct_from_configured_account(beeper):
    alias = "@bridge:beeper.com"
    a = beeper.make(rooms={}, owner=ADMIN, enroll_owner=True, self_ids=[alias])
    await a.connect()
    assert {alias, BOT} <= a.policy_cfg.self_ids
    body = f'<a href="https://matrix.to/#/{alias}" rel="noopener noreferrer" target="_blank">@봇</a> 안녕'
    for mid, sender, mentions in [("spoof", ADMIN, []), ("guest", FAMILY, [alias]), ("valid", ADMIN, [alias])]:
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(), senderID=sender,
                                       mentions=mentions, text=body))
    assert [e.text for e in a.dispatched] == ["안녕"]
    await a.send_typing(GROUP)
    assert beeper.reactions == [("add", GROUP, "valid", "✅")]


async def test_toolsets_for_source(beeper):
    a = beeper.make(rooms={GROUP: {"toolsets": ["beeper_bot_members"]}})
    # a scoped list always carries no_mcp: Hermes never silently enables all MCP servers
    assert a.toolsets_for_source(SimpleNamespace(chat_id=GROUP)) == ["beeper_bot_members", "no_mcp"]
    assert a.toolsets_for_source(SimpleNamespace(chat_id=OTHER_GROUP)) is None  # unknown room
    assert a.toolsets_for_source(SimpleNamespace(chat_id="")) is None
    # a known room WITHOUT an override falls through to the platform default
    b = beeper.make(rooms={GROUP: {}})
    assert b.toolsets_for_source(SimpleNamespace(chat_id=GROUP)) is None
    # an explicit empty list gives the room no tools at all
    c = beeper.make(rooms={GROUP: {"toolsets": []}})
    assert c.toolsets_for_source(SimpleNamespace(chat_id=GROUP)) == []


async def test_memory_shared_sets_shared_session(beeper):
    a = beeper.make(rooms={GROUP: {"memory": "shared"}})
    await a.connect()
    beeper.push(make_msg(id="sh1", chatID=GROUP, timestamp=now_iso(), mentions=[BOT]))
    assert await until(lambda: a.dispatched)
    assert a.dispatched[0].source.shared_session is True
    beeper.push(make_msg(id="sh2", timestamp=now_iso()))  # DM: per-user session regardless
    assert await until(lambda: len(a.dispatched) > 1)
    assert a.dispatched[1].source.shared_session is False


async def test_commands_consumed_and_owner_only(beeper):
    a = beeper.make()
    await a.connect()
    beeper.push(make_msg(id="c1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                        mentions=[BOT], text="/bot status"))
    assert await until(lambda: beeper.sends)
    assert "owner" in beeper.sends[-1]["text"]
    assert not a.dispatched  # consumed by the adapter, never dispatched
    beeper.push(make_msg(id="c2", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN,
                        mentions=[BOT], text="/bot status"))
    assert await until(lambda: len(beeper.sends) == 2)
    assert "Room settings" in beeper.sends[1]["text"]
    beeper.push(make_msg(id="c3", chatID=GROUP, timestamp=now_iso(), mentions=[], text="/bot status"))
    assert await until(lambda: len(beeper.sends) == 3)  # unaddressed command still consumed


async def test_command_in_unregistered_room(beeper):
    b = beeper.make(rooms={}, enroll_owner=True)
    await b.connect()
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group", "title": "타방",
                                 "accountID": ACCOUNT}
    await b._handle_entry(make_msg(id="c4", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert any(s["chat"] == OTHER_GROUP and "not registered" in s["text"] for s in beeper.sends)
    assert not b.dispatched


async def test_commands_persist_across_reload(beeper):
    a = beeper.make(rooms={GROUP: {"response": "mention"}})
    await a.connect()
    await a._handle_entry(make_msg(id="p1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot response always"))
    await a._handle_entry(make_msg(id="p2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot access allowlist"))
    await a._handle_entry(make_msg(id="p3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="/bot allow 엄마"))
    assert sum("Changed" in s["text"] or "allowlist" in s["text"] for s in beeper.sends) == 3
    # a fresh adapter over the same Hermes home sees every change
    b = beeper.make(rooms={GROUP: {"response": "mention"}})
    await b.connect()
    await b._handle_entry(make_msg(id="p4", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                                   mentions=[], text="점심"))
    assert b.dispatched
    assert b.dispatched[0].source.user_id == FAMILY  # response=always + allowlist(FAMILY)


async def test_command_leave_unregisters(beeper):
    a = beeper.make()
    await a.connect()
    await a._handle_entry(make_msg(id="l1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert any("Unregistered" in s["text"] for s in beeper.sends)
    assert beeper.posted_leave == [GROUP]  # validated fresh chat, then the Matrix POST
    assert not (await a.send(GROUP, "나간 뒤")).success  # no send after leaving
    beeper.chat_lookups.clear()
    # the registration is gone: inbound stays quiet and the left room receives no
    # further sends (even command refusals are blocked by the tombstone)
    sends_after_leave = len(beeper.sends)
    await a._handle_entry(make_msg(id="l2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="아직?"))
    await a._handle_entry(make_msg(id="l3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert not a.dispatched
    assert len(beeper.sends) == sends_after_leave
    assert GROUP in beeper.chat_lookups  # the left room's metadata is fetched again


async def test_command_leave_state_room(beeper):
    a = beeper.make(rooms={}, enroll_owner=True)  # room known only through the store
    await a.connect()
    await a._handle_entry(make_msg(id="v1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="@비퍼 안녕"))
    assert len(a.dispatched) == 1  # enrolled by owner mention
    await a._handle_entry(make_msg(id="v2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [GROUP]
    await a._handle_entry(make_msg(id="v2b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="남만 언급"))
    assert len(a.dispatched) == 1  # the left room stays quiet for everyone but the owner
    await a._handle_entry(make_msg(id="v3", chatID=GROUP, timestamp=now_iso(),
                                   mentions=[BOT], text="다시"))
    assert len(a.dispatched) == 2  # unknown room again; the owner's next mention re-enrolls


def test_members_current_group_only(registered, monkeypatch):
    from gateway.config import Platform
    from gateway.session_context import set_session_vars, clear_session_vars
    import httpx

    cfg = SimpleNamespace(platforms={Platform("beeper_bot"): SimpleNamespace(
        extra={"account_id": ACCOUNT, "rooms": {GROUP: {}}, "bot_names": ["비퍼"]})})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    members = {"total": 3, "items": [{"isSelf": True, "id": "private"},
                                     {"fullName": "A", "id": "private"}]}

    account = ACCOUNT
    def get(url, **kwargs):
        assert unquote(url).endswith("/" + GROUP)
        return httpx.Response(200, request=httpx.Request("GET", "http://test"),
                              json={"id": GROUP, "accountID": account, "type": "group", "participants": members})

    monkeypatch.setattr(httpx, "get", get)
    for platform, kind in [("telegram", "group"), ("beeper_bot", "dm"), ("beeper_bot", "group")]:
        tokens = set_session_vars(platform=platform, chat_type=kind, chat_id=GROUP)
        try:
            assert "error" in adapter_mod.current_members({"room": "another"})
            if platform != "beeper_bot" or kind != "group":
                assert "error" in adapter_mod.current_members({})
                continue
            assert json.loads(adapter_mod.current_members({})) == {
                "total_including_bot": 3, "display_names": ["비퍼", "A"], "partial": True}
            members["items"].append({"fullName": "B"})
            assert not json.loads(adapter_mod.current_members({}))["partial"]
            account = "other-network"
            assert "error" in adapter_mod.current_members({})
        finally:
            clear_session_vars(tokens)


def test_members_tool_localized_defaults(registered, monkeypatch):
    """The members tool's default names follow the configured language: the
    bot's own name when no bot_names hint exists, and unresolved member names."""
    from gateway.config import Platform
    from gateway.session_context import set_session_vars, clear_session_vars
    import httpx

    for lang, bot, unnamed in [(None, "Bot", "Unnamed"), ("ko", "봇", "이름 미확인")]:
        extra = {"account_id": ACCOUNT, "rooms": {GROUP: {}}}
        if lang:
            extra["language"] = lang
        cfg = SimpleNamespace(platforms={Platform("beeper_bot"): SimpleNamespace(extra=extra)})
        monkeypatch.setattr("gateway.config.load_gateway_config", lambda cfg=cfg: cfg)
        members = {"total": 2, "items": [{"isSelf": True, "id": "me"}, {"id": "x"}]}

        def get(url, members=members, **kwargs):
            return httpx.Response(200, request=httpx.Request("GET", "http://test"),
                                  json={"id": GROUP, "accountID": ACCOUNT, "type": "group",
                                        "participants": members})

        monkeypatch.setattr(httpx, "get", get)
        tokens = set_session_vars(platform="beeper_bot", chat_type="group", chat_id=GROUP)
        try:
            result = json.loads(adapter_mod.current_members({}))
            assert result["display_names"] == [bot, unnamed]
        finally:
            clear_session_vars(tokens)


def test_members_tool_requires_authorized_room(registered, monkeypatch, hermes_home):
    from gateway.config import Platform
    from gateway.session_context import set_session_vars, clear_session_vars

    cfg = SimpleNamespace(platforms={Platform("beeper_bot"): SimpleNamespace(
        extra={"account_id": ACCOUNT, "rooms": {GROUP: {}}})})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    tokens = set_session_vars(platform="beeper_bot", chat_type="group", chat_id=OTHER_GROUP)
    try:
        def unexpected_lookup(*args, **kwargs):
            pytest.fail("unauthorized room reached the member API")

        monkeypatch.setattr(adapter_mod.httpx, "get", unexpected_lookup)
        assert "error" in adapter_mod.current_members({})
        store = adapter_mod.RoomStore(hermes_home / "beeper-bot")
        store.set(ACCOUNT, OTHER_GROUP, {"alerts": "off"})
        assert "error" in adapter_mod.current_members({})
        store.set(ACCOUNT, OTHER_GROUP, {"enrolled": True})
        cfg.platforms[Platform("beeper_bot")].extra["rooms"][OTHER_GROUP] = False
        assert "error" in adapter_mod.current_members({})
    finally:
        clear_session_vars(tokens)


async def test_reply_attachments(beeper, monkeypatch):
    from beeper_bot import attachments as att
    import io
    from reportlab.pdfgen.canvas import Canvas
    from openpyxl import Workbook
    from PIL import Image
    import wave

    a = beeper.make(rooms={GROUP: {"access": "allowlist", "users": [ADMIN]}})
    assert await a.connect()
    active = {}
    requests = []

    async def fake_download(client, item, target):
        requests.append(item["fileName"])
        target.write(active["data"])
        target.seek(0)

    monkeypatch.setattr(att, "download", fake_download)

    async def send(mid, name, data, text="요약해 줘", sender=FAMILY, mentions=(BOT,)):
        active["data"] = data
        beeper.messages[(GROUP, "file")] = make_msg(id="file", chatID=GROUP, attachments=[dict(fileName=name)])
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(), senderID=sender,
                                       mentions=list(mentions), linkedMessageID="file", text=text))

    await send("ignore", "secret.pdf", b"")  # FAMILY: unauthorized -> no forwarding at all
    assert not requests and not a.dispatched
    f = io.BytesIO()
    pdf = Canvas(f)
    pdf.drawString(40, 80, "BEEPER TEST PDF")
    pdf.save()
    await send("pdf", "sample.pdf", f.getvalue(), sender=ADMIN)
    assert "BEEPER TEST PDF" in a.dispatched[-1].channel_context
    f = io.BytesIO()
    book = Workbook()
    book.active.append(["test-price", 123])
    book.save(f)
    await send("xls", "sample.xlsx", f.getvalue(), sender=ADMIN)
    assert "test-price" in a.dispatched[-1].channel_context
    f = io.BytesIO()
    Image.new("RGB", (16, 16)).save(f, "PNG")
    await send("png", "sample.png", f.getvalue(), sender=ADMIN)
    assert a.dispatched[-1].media_types == ["image/png"]
    f = io.BytesIO()
    with wave.open(f, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', ''))
        wav.writeframes(bytes(32000))
    await send("audio", "sample.wav", f.getvalue(), sender=ADMIN)
    assert a.dispatched[-1].message_type == MessageType.VOICE
    await send("zip", "sample.zip", b"", "정리해 줘", sender=ADMIN)  # unsupported type, no upload target
    assert a.dispatched[-1].channel_context == att.UNSUPPORTED
    assert len(requests) == 4
    assert att.asset_url({"id": "mxc://srv/x"}) == "mxc://srv/x"
    with pytest.raises(ValueError):
        att.asset_url({"srcURL": "https://example.com/"})


async def test_owner_presence_leave(beeper, monkeypatch):
    import httpx
    from urllib.parse import quote

    posted = []
    ids = [BOT, FAMILY]
    mode = 'present'
    calls = 0

    def handle(req):
        nonlocal calls
        if req.method == 'POST':
            posted.append(req.url.raw_path.decode())
            return httpx.Response(200, json={})
        if req.url.path.endswith('/state'):
            state = [dict(type="m.bridge", content=dict(protocol=dict(id="demochat")))]
            for uid in ids + ([ADMIN] if mode == 'matrix_owner' else []):
                state.append(dict(type='m.room.member', state_key=uid, content=dict(membership='join')))
            return httpx.Response(200, json=state)
        calls += 1
        people = ids + ([ADMIN] if mode == 'present' or (mode == 'race' and calls == 2) else [])
        chat = dict(id=GROUP, accountID=ACCOUNT, network="DemoChat", type="group",
                    participants=dict(hasMore=mode == 'partial', total=len(people),
                                      items=[dict(id=i, isSelf=i == BOT) for i in people]))
        if mode == 'direct':
            chat['type'] = 'single'
        if mode == 'foreign':
            chat['network'] = 'Beeper'  # guest network mismatch: bridge protocol mismatch
        if mode == 'error':
            return httpx.Response(500)
        return httpx.Response(200, json=chat)

    async with httpx.AsyncClient(base_url='http://test', transport=httpx.MockTransport(handle)) as client:
        def bot():
            made = beeper.make(rooms={GROUP: {"leave_without_owner": True}}, self_ids=[BOT])
            made._http = client  # the network boundary of this test
            return made

        async def is_served(a, mid):
            before = len(a.dispatched)
            await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(),
                                           senderID=FAMILY, mentions=[BOT]))
            return len(a.dispatched) > before

        for mode in ('present', 'direct', 'partial', 'matrix_owner', 'race', 'foreign', 'error'):
            calls = 0
            assert await is_served(bot(), mode) == (mode in ('present', 'direct')), mode
            assert not posted
        mode = 'absent'
        a = bot()
        assert not await is_served(a, "absent-1")
        assert not await is_served(a, "absent-2")
        assert posted == ['/_matrix/client/v3/rooms/' + quote(GROUP, safe='') + '/leave']
        assert not (await a.send(GROUP, "나간 후")).success  # the leave blocks sends


async def test_presence_only_on_inbound_messages(beeper, monkeypatch):
    a = beeper.make(rooms={GROUP: {"leave_without_owner": True}})
    beeper.chats[GROUP].update(network="DemoChat", accountID=ACCOUNT,
                              participants={"items": [{"id": ADMIN}, {"id": BOT, "isSelf": True}]})
    assert await a.connect()
    beeper.outbox.put_nowait({"type": "chat.upserted", "entries": [beeper.chats[GROUP]]})
    await beeper.drained()
    seen = beeper.chat_lookups
    seen.clear()
    await a._handle_entry(make_msg(id="self", chatID=GROUP, timestamp=now_iso(), isSender=True))
    assert not seen
    await a._handle_entry(make_msg(id="plain", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY))
    assert seen == [GROUP] and not a.dispatched
    assert (await a.send(GROUP, "test")).success
    assert seen == [GROUP]
    beeper.chats[GROUP]["participants"] = {"items": [], "hasMore": True}
    await a._handle_entry(make_msg(id="partial", chatID=GROUP, timestamp=now_iso(), mentions=[BOT]))
    assert not a.dispatched and not (await a.send(GROUP, "blocked")).success
    assert seen == [GROUP] * 2


async def test_guest_other_network(beeper):
    beeper.chats[GROUP].update(network="DemoBridge", accountID=ACCOUNT, participants={
        "hasMore": False, "total": 3, "items": [
            {"id": ADMIN, "fullName": "오너"},
            {"id": BOT, "fullName": "비퍼", "isSelf": True},
            {"id": "@guest:db.1", "fullName": "Guest", "network": "DemoBridge"}]})
    a = beeper.make(rooms={GROUP: {"leave_without_owner": True}})
    assert await a.connect()
    beeper.push(make_msg(id="ng1", chatID=GROUP, timestamp=now_iso(), senderID="@guest:db.1",
                        senderName="Guest", mentions=[BOT], text="안녕"))
    assert await until(lambda: a.dispatched)  # owner present -> allowed on any network
    assert a.dispatched[0].source.user_name == "Guest"
    assert a.dispatched[0].text == "안녕"


async def test_foreign_mention_runs_no_command(beeper):
    a = beeper.make()  # bot_names: ["비퍼"], rooms: {GROUP: {}}
    await a.connect()
    await a._handle_entry(make_msg(id="mb1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="@otherbot /bot leave"))
    assert beeper.posted_leave == []  # someone else's conversation, consumed silently
    assert beeper.sends == []
    await a._handle_entry(make_msg(id="mb2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="@비퍼 /bot status"))
    assert beeper.sends and "Room settings" in beeper.sends[-1]["text"]  # verified mention strips


async def test_self_id_text_mention_runs_command(beeper):
    a = beeper.make(self_ids=["@bot:example.org"], rooms={GROUP: {}})
    await a.connect()
    await a._handle_entry(make_msg(id="si1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=["@bot:example.org"],
                                   text="@bot:example.org /bot status"))
    assert beeper.sends and "Room settings" in beeper.sends[-1]["text"]


async def test_reply_with_own_attachments_enriches_directly(beeper, monkeypatch):
    import beeper_bot.attachments as att
    from PIL import Image

    png = io.BytesIO()
    Image.new("RGB", (16, 16)).save(png, "PNG")
    calls = []

    async def fake_download(client, item, target):
        calls.append(item)
        target.write(png.getvalue())
        target.seek(0)

    monkeypatch.setattr(att, "download", fake_download)
    a = beeper.make()
    await a.connect()
    beeper.push(make_msg(id="prev1", timestamp=now_iso(), text="이전 텍스트 메시지"))
    assert await until(lambda: a.dispatched)
    beeper.push(make_msg(id="own1", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN,
                         mentions=[BOT], text="@비퍼 봐", linkedMessageID="prev1",
                         attachments=[{"type": "IMAGE", "id": "mxc://demo/pic",
                                       "fileName": "pic.png"}]))
    assert await until(lambda: len(a.dispatched) >= 2, 5)
    assert len(calls) == 1  # the reply's OWN attachment was fetched
    assert a.dispatched[-1].media_types == ["image/png"]


async def test_reply_carries_the_quoted_text(beeper):
    a = beeper.make(rooms={GROUP: {}})
    assert await a.connect()
    beeper.messages[(GROUP, "plan")] = make_msg(id="plan", chatID=GROUP, senderID=ADMIN,
                                                senderName="Admin", text="Dinner on the 25th at 6")
    beeper.messages[(GROUP, "mine")] = make_msg(id="mine", chatID=GROUP, senderID=BOT,
                                                isSender=True, text="Added the wrong event")

    async def reply(mid, linked, **extra):
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                                       mentions=[BOT], text="@비퍼 add this", linkedMessageID=linked, **extra))
        return a.dispatched[-1]

    event = await reply("q1", "plan")
    assert event.reply_to_message_id == "plan"
    assert event.reply_to_text == "Dinner on the 25th at 6"
    assert (event.reply_to_author_id, event.reply_to_author_name) == (ADMIN, "Admin")
    assert event.reply_to_is_own_message is False
    # A mention already addresses the bot, so only the fetched original shows whose message it was.
    event = await reply("q2", "mine")
    assert event.reply_to_text == "Added the wrong event"
    assert event.reply_to_is_own_message is True


async def test_sent_ranges_keep_their_tildes(beeper):
    a = beeper.make(rooms={GROUP: {}})
    assert await a.connect()
    assert (await a.send(GROUP, "30~50 min, 3~4 pm")).success
    assert beeper.sends[-1]["text"] == "30\\~50 min, 3\\~4 pm"


async def test_inbound_markup_becomes_plain_text(beeper):
    a = beeper.make(rooms={GROUP: {}}, self_ids=["@bot:example.org"])
    assert await a.connect()
    mention = '<a href="https://matrix.to/#/@bot:example.org">@Bot</a>'
    beeper.messages[(GROUP, "mine")] = make_msg(id="mine", chatID=GROUP, senderID=BOT, isSender=True,
                                                text="<p>Added<br>Dec 25</p>")
    await a._handle_entry(make_msg(id="h1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                                   mentions=["@bot:example.org"], linkedMessageID="mine",
                                   text=f"ok {mention} move it &gt; 7pm"))
    assert a.dispatched[-1].text == "ok @Bot move it > 7pm"
    assert a.dispatched[-1].reply_to_text == "Added\nDec 25"
    # A bare mention keeps readable text instead of an empty turn.
    await a._handle_entry(make_msg(id="h2", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                                   mentions=["@bot:example.org"], text=mention))
    assert a.dispatched[-1].text == "@Bot"


async def test_reply_with_its_own_attachment_keeps_the_quoted_text(beeper, monkeypatch):
    import beeper_bot.attachments as att

    async def fake_download(client, item, target):
        target.write(item["fileName"].encode())
        target.seek(0)

    monkeypatch.setattr(att, "download", fake_download)
    a = beeper.make(rooms={GROUP: {}})
    assert await a.connect()
    beeper.messages[(GROUP, "plan")] = make_msg(id="plan", chatID=GROUP, text="Use this list",
                                                attachments=[{"fileName": "quoted.txt"}])
    for mid, linked in (("own", "plan"), ("lost", "missing")):
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                                       mentions=[BOT], text="@비퍼 compare", linkedMessageID=linked,
                                       attachments=[{"fileName": "own.txt"}]))
    own, lost = a.dispatched
    assert own.reply_to_text == "Use this list"
    assert "own.txt" in own.channel_context and "quoted.txt" not in own.channel_context
    # An unreadable original is reported without losing the reply's own attachment.
    assert lost.reply_to_text is None
    assert "own.txt" in lost.channel_context and att.QUOTE_FAILED in lost.channel_context


@pytest.mark.parametrize("original", [{"isDeleted": True}, {"accountID": "secondary_x"}, {"text": None}])
async def test_reply_without_a_usable_original_has_no_quote(beeper, original):
    a = beeper.make(rooms={GROUP: {}})
    assert await a.connect()
    beeper.messages[(GROUP, "gone")] = make_msg(id="gone", chatID=GROUP, **{"text": "secret", **original})
    await a._handle_entry(make_msg(id="q", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                                   mentions=[BOT], text="@비퍼 what?", linkedMessageID="gone"))
    assert a.dispatched[-1].reply_to_text is None


def test_plugin_yaml_documents_media_and_list_envs():
    import yaml
    from pathlib import Path
    manifest = yaml.safe_load((Path(__file__).resolve().parent.parent
                               / "beeper_bot" / "plugin.yaml").read_text(encoding="utf-8"))
    entries = {e["name"] for e in manifest.get("optional_env") or []}
    assert {"BEEPER_MEDIA_ROOT", "BEEPER_MEDIA_MOUNT"} <= entries


async def test_bot_as_owner_is_refused_with_guidance(beeper, caplog):
    a = beeper.make(owner=BOT)
    with caplog.at_level("WARNING", logger="beeper_bot.adapter"):
        ok = await a.connect()
    assert ok is False
    assert "owner_is_bot" in caplog.text
    assert "senderID" in caplog.text  # the warning tells WHERE to find the real owner


async def test_always_rooms_keep_someone_elses_mention(beeper):
    a = beeper.make(rooms={GROUP: {"response": "always"}})
    await a.connect()
    await a._handle_entry(make_msg(id="l2a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="@Alice please delete the file"))
    await a._handle_entry(make_msg(id="l2b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="@비퍼 정리해줘"))
    assert "Alice" in a.dispatched[0].text
    assert "비퍼" not in a.dispatched[1].text  # the bot's own mention is stripped


async def test_a_linked_original_must_be_this_bots_own(beeper):
    a = beeper.make(rooms={GROUP: {"toolsets": []}})
    assert await a.connect()
    beeper.messages[(GROUP, "orig-foreign")] = make_msg(id="orig-foreign", chatID=GROUP,
                                                        accountID="secondary_x",
                                                        isSender=True)
    beeper.messages[(GROUP, "orig-deleted")] = make_msg(id="orig-deleted", chatID=GROUP,
                                                        accountID=ACCOUNT, isSender=True,
                                                        isDeleted=True)
    beeper.messages[(GROUP, "orig-person")] = make_msg(id="orig-person", chatID=GROUP)
    beeper.messages[(GROUP, "orig-own")] = make_msg(id="orig-own", chatID=GROUP,
                                                    accountID=ACCOUNT, isSender=True)
    await a._handle_entry(make_msg(chatID=GROUP, senderID=FAMILY,
                                   linkedMessageID="orig-foreign", timestamp=now_iso()))
    assert not a.dispatched                             # foreign account
    await a._handle_entry(make_msg(id="r2", chatID=GROUP, senderID=FAMILY,
                                   linkedMessageID="orig-deleted", timestamp=now_iso()))
    assert not a.dispatched                             # deleted original
    await a._handle_entry(make_msg(id="r2b", chatID=GROUP, senderID=FAMILY,
                                   linkedMessageID="orig-person", timestamp=now_iso()))
    assert not a.dispatched                             # another person's message
    await a._handle_entry(make_msg(id="r3", chatID=GROUP, senderID=FAMILY,
                                   linkedMessageID="orig-own", timestamp=now_iso()))
    assert len(a.dispatched) == 1                       # this bot's own original
