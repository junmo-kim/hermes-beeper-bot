"""Who is served, with which tools: config layers, stored state and upgrades."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from beeper_bot.rooms import RoomPolicy
from beeper_world import TOKEN, SavedState, now_iso, tg_env, write_v1_state
from conftest import ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, OTHER_GROUP, make_msg


def _readme_use_case_examples():
    """The README use-case YAML blocks, verbatim from the rendered file."""
    text = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    section = text[text.index("## Use cases"):text.index("## Gateway sender settings")]
    return [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", section, re.S)]


async def test_an_excluded_dm_sender_gets_no_visible_response(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={DMCHAT: {"access": "owner", "response": "always",
                                    "alerts": "all", "mark_read": True}})
    await a.connect()
    for mid, text in (("text", "누구세요"), ("command", "/bot status")):
        await a._handle_entry(make_msg(id=mid, timestamp=now_iso(), senderID=FAMILY, text=text))
    assert (a.dispatched, beeper.sends, beeper.reads, beeper.tg_sends) == ([], [], [], [])
    await a._handle_entry(make_msg(id="owner", timestamp=now_iso(), text="안녕"))
    assert len(a.dispatched) == len(beeper.reads) == len(beeper.tg_sends) == 1


async def test_env_excluded_group_sender_blocks_every_side_effect(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", ADMIN)
    a = beeper.make(rooms={GROUP: {"collect": True, "alerts": "all", "mark_read": True,
                                   "access": "everyone"}})
    await a.connect()
    await a._handle_entry(make_msg(id="ex1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, senderName="SynthRelative",
                                   text="제외된 발신자", mentions=[BOT],
                                   attachments=[{"type": "IMAGE", "id": "mxc://demo/pic",
                                                 "fileName": "pic.png"}]))
    assert not beeper.saved.ids(GROUP)
    assert beeper.tg_sends == []
    assert beeper.reads == []
    assert a.dispatched == []


async def test_env_list_never_widens_by_extra_lists(beeper, monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", ADMIN)
    a = beeper.make(rooms={GROUP: {"access": "everyone", "collect": True}},
                    allow_from=[ADMIN, FAMILY])
    await a.connect()
    await a._handle_entry(make_msg(id="nw1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="확장 후보"))
    assert not beeper.saved.ids(GROUP)  # the extra list never widens the env verdict


async def test_room_resets_response_access_leave_defaults(beeper):
    defaults = {"response": "off", "access": "owner", "leave_without_owner": True}
    a = beeper.make(room_defaults=defaults,
                    rooms={GROUP: {"response": "mention", "access": "everyone",
                                   "leave_without_owner": False}})
    await a.connect()
    await a._handle_entry(make_msg(id="rs1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="답장 주세요"))
    assert a.dispatched  # the reset won: a mention dispatches in an everyone room
    b = beeper.make(room_defaults=defaults, rooms={GROUP: {}})
    await b.connect()
    await b._handle_entry(make_msg(id="rs2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="답장 주세요"))
    assert b.dispatched == []  # control: the non-default defaults alone stay silent


async def test_unregistered_group_is_silent_for_strangers(beeper):
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group",
                                 "title": "다른 방", "accountID": ACCOUNT}
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    await a._handle_entry(make_msg(id="ur1", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="/bot help"))
    assert beeper.sends == []  # no room served: the bot does not introduce itself
    await a._handle_entry(make_msg(id="ur2", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert any("not registered" in s["text"] for s in beeper.sends)  # owner keeps feedback


async def test_toolsets_defaults_reach_unknown_rooms(beeper):
    # the registered-room and platform-default paths live in test_adapter.py's
    # test_toolsets_for_source; this case covers the room_defaults
    # layer reaching rooms no config registers.
    a = beeper.make(room_defaults={"toolsets": []})
    assert a.toolsets_for_source(SimpleNamespace(chat_id=DMCHAT, chat_type="dm")) == []
    assert a.toolsets_for_source(SimpleNamespace(chat_id=GROUP, chat_type="group")) == []


async def test_unknown_dm_is_served_but_never_enrolled(beeper):
    a = beeper.make(rooms={}, enroll_owner=True)
    await a.connect()
    await a._handle_entry(make_msg(id="dm1", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="안녕"))
    assert len(a.dispatched) == 1  # served by the owner-only policy, without enrollment
    await a._handle_entry(make_msg(id="dm2", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert any("not registered" in s["text"] and "never enroll" in s["text"]
               for s in beeper.sends)  # the refusal matches the behavior


async def test_group_allow_from_narrows_group_ingress(beeper):
    a = beeper.make(rooms={GROUP: {"access": "everyone"}}, group_allow_from=[FAMILY])
    await a.connect()
    await a._handle_entry(make_msg(id="gaf1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    await a._handle_entry(make_msg(id="gaf2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert [e.message_id for e in a.dispatched] == ["gaf2"]  # the excluded sender is silent
    b = beeper.make(rooms={GROUP: {"access": "everyone"}}, group_allow_from=["*"])
    await b.connect()
    await b._handle_entry(make_msg(id="gaw1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["gaw1"]  # the wildcard changes nothing
    # room-id entries keep the ORIGINAL chat-id semantics: the listed room is
    # served (no silent lockout), the others are not
    c = beeper.make(rooms={GROUP: {"access": "everyone"},
                           OTHER_GROUP: {"access": "everyone"}},
                    group_allow_from=[GROUP])
    await c.connect()
    await c._handle_entry(make_msg(id="gaf3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    await c._handle_entry(make_msg(id="gaf4", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    assert [e.message_id for e in c.dispatched] == ["gaf3"]


async def test_config_tightening_reaches_a_command_touched_room(beeper, hermes_home):
    a = beeper.make(rooms={GROUP: {"access": "everyone", "toolsets": ["terminal"]}})
    await a.connect()
    await a._handle_entry(make_msg(id="b3a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot alerts off"))

    # the upgrade path: state written by the OLD version (a version-1 file with
    # the whole effective policy, terminal included) meets the tightened config
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "access": "everyone",
                            "users": [], "toolsets": ["terminal"]}})
    b = beeper.make(rooms={GROUP: {"access": "owner", "toolsets": []}})
    await b.connect()
    src = SimpleNamespace(chat_id=GROUP, chat_type="group")
    assert b.toolsets_for_source(src) == []  # config toolsets reach the room again
    await b._handle_entry(make_msg(id="b3b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert not b.dispatched  # access: owner again decides — no widening from the legacy entry

    # the stricter side survives the same way: a legacy owner-only entry keeps
    # its restriction even against a looser config — observed through who gets
    # served, and the legacy terminal still loses to the config's []
    write_v1_state(hermes_home,
                   {GROUP: {"response": "mention", "access": "owner", "users": [],
                            "leave_without_owner": False, "toolsets": ["terminal"],
                            "memory": "user", "disabled": False, "alerts": "off",
                            "collect": False, "mark_read": False}})
    c = beeper.make(rooms={GROUP: {"access": "everyone", "toolsets": []}})
    await c.connect()
    await c._handle_entry(make_msg(id="c1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await c._handle_entry(make_msg(id="c2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    assert [e.message_id for e in c.dispatched] == ["c2"]  # owner-only preserved
    assert c.toolsets_for_source(SimpleNamespace(chat_id=GROUP, chat_type="group")) == []


async def test_old_user_revoked(beeper, hermes_home):
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "access": "allowlist",
                            "users": [FAMILY]}})
    b = beeper.make(rooms={GROUP: {"access": "allowlist", "users": ["@other:example.org"]}})
    await b.connect()
    await b._handle_entry(make_msg(id="check1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="test"))
    assert len(b.dispatched) == 0  # the revoked principal is silent


async def test_old_tools_disjoint(beeper, hermes_home):
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "toolsets": ["terminal"]}})
    b = beeper.make(rooms={GROUP: {"toolsets": ["web", "beeper_bot_members"]}})
    await b.connect()
    assert b.toolsets_for_source(SimpleNamespace(chat_id=GROUP, chat_type="group")) == []
    # overlapping lists keep exactly the shared tool (no_mcp rides scoped lists)
    write_v1_state(hermes_home,
                   {GROUP: {"response": "mention", "access": "everyone", "users": [],
                            "leave_without_owner": False, "toolsets": ["terminal", "web"],
                            "memory": "user", "disabled": False, "alerts": "off",
                            "collect": False, "mark_read": False}})
    d = beeper.make(rooms={GROUP: {"toolsets": ["web"]}})
    await d.connect()
    assert d.toolsets_for_source(SimpleNamespace(chat_id=GROUP, chat_type="group")) == \
        ["web", "no_mcp"]


async def test_command_change_survives_a_later_config_edit(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"alerts": "all"}},
                    notify={"telegram": {"enabled": True, "chat_id": "42"}})
    await a.connect()
    await a._handle_entry(make_msg(id="sp1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="응급이에요"))
    assert len(beeper.tg_sends) == 1
    await a._handle_entry(make_msg(id="sp2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot alerts off"))
    b = beeper.make(rooms={GROUP: {"alerts": "all", "response": "always"}})  # a later edit
    await b.connect()
    await b._handle_entry(make_msg(id="sp3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="점심"))  # NO mention
    assert len(b.dispatched) == 1  # response: always — the edited config axis took effect
    assert len(beeper.tg_sends) == 1  # alerts stayed off — the command's key survived


async def test_dynamic_enrollment_starts_host_tool_free(beeper):
    a = beeper.make(rooms={}, enroll_owner=True, room_defaults={"toolsets": []})
    await a.connect()
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group",
                                 "title": "다른 방", "accountID": ACCOUNT}
    await a._handle_entry(make_msg(id="enr1", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    assert len(a.dispatched) == 1  # the mention enrolled AND dispatched
    src = SimpleNamespace(chat_id=OTHER_GROUP, chat_type="group")
    assert a.toolsets_for_source(src) == []  # host-tool-free from the first message


async def test_readme_use_case_examples_work_through_the_loader(beeper, tmp_path, monkeypatch,
                                                                caplog):
    from gateway.config import Platform
    from gateway.config_loader import load_gateway_config_file
    from gateway.platform_registry import platform_registry
    examples = _readme_use_case_examples()
    assert len(examples) == 2
    tg_env(monkeypatch, beeper.url)
    for n, example in enumerate(examples):
        rooms = example.pop("rooms")
        assert "!family-room:example.org" in rooms
        cfg = {"plugins": {"enabled": ["beeper-bot-platform"]},
               "platforms": {"beeper_bot": {
                   "enabled": True, "beeper_url": beeper.url, "beeper_token": TOKEN,
                   "extra": {"account_id": ACCOUNT, "owner": ADMIN, "self_ids": [BOT],
                             "bot_names": ["비퍼"],
                             "rooms": {GROUP: rooms["!family-room:example.org"]},
                             **example}}}
        }
        path = tmp_path / f"use-case-{n}.yaml"
        path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
        loaded = load_gateway_config_file(str(path))
        adapter = platform_registry.create_adapter(
            "beeper_bot", loaded.platforms[Platform("beeper_bot")])
        assert adapter is not None, f"use case {n + 1} must build through the real loader"
        dispatched = []

        async def fake(event, _sink=dispatched):  # bound per iteration (B023)
            _sink.append(event)
        adapter.handle_message = fake
        await adapter.connect()
        try:
            if n == 0:  # family assistant: the mention answers AND the owner gets an alert
                await adapter._handle_entry(make_msg(
                    id="uc0", chatID=GROUP, timestamp=now_iso(),
                    senderID=FAMILY, mentions=[BOT], text="응급 상황"))
                assert len(dispatched) == 1
                assert len(beeper.tg_sends) == 1
            else:        # silent observer: collects everything, forwards each message
                await adapter._handle_entry(make_msg(
                    id="uc1", chatID=GROUP, timestamp=now_iso(),
                    senderID=FAMILY, text="불이야"))
                assert dispatched == []  # response: off
                assert len(beeper.saved.ids(GROUP)) == 1
                assert len(beeper.tg_sends) == 1
        finally:
            await adapter.disconnect()
        beeper.tg_sends.clear()  # each use case is judged on its own sends
        assert not any("room_config_invalid" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("how", ["removed", "typo"])
async def test_removed_or_invalid_configured_room_fails_closed(beeper, hermes_home, how):
    a = beeper.make(rooms={GROUP: {"access": "owner", "toolsets": []}},
                    enroll_owner=True)
    await a.connect()
    await a._handle_entry(make_msg(id="r2a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot alerts off"))
    rooms = {} if how == "removed" else {GROUP: {"access": "owner", "toolsets": [],
                                                 "colect": False}}
    b = beeper.make(rooms=rooms, enroll_owner=True)
    await b.connect()
    await b._handle_entry(make_msg(id="r2b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await b._handle_entry(make_msg(id="r2c", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="다시"))
    # nobody is served through the leftover delta alone: FAMILY stays silent in
    # both cases; only the removed case lets the owner's mention re-enroll (a
    # genuine config re-add), while the typo'd entry rejects enrollment.
    assert [e.message_id for e in b.dispatched] == (["r2c"] if how == "removed" else [])


async def test_command_allow_then_yaml_revokes_the_configured_user(beeper):
    a = beeper.make(rooms={GROUP: {"access": "allowlist", "users": [FAMILY]}})
    await a.connect()
    await a._handle_entry(make_msg(id="r3a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot allow @newer:x"))
    b = beeper.make(rooms={GROUP: {"access": "allowlist", "users": []}})
    await b.connect()
    await b._handle_entry(make_msg(id="r3b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await b._handle_entry(make_msg(id="r3c", chatID=GROUP, timestamp=now_iso(),
                                   senderID="@newer:x", mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["r3c"]  # revoked silent, granted served


async def test_old_partial_entry_fails_closed(beeper, hermes_home):
    partial = {k: v for k, v in RoomPolicy().to_dict().items()
               if k not in ("alerts", "collect", "mark_read")}
    write_v1_state(hermes_home, {GROUP: dict(partial, toolsets=["terminal"])})
    b = beeper.make(rooms={GROUP: {"access": "owner", "toolsets": [], "collect": True}})
    await b.connect()
    await b._handle_entry(make_msg(id="m1a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await b._handle_entry(make_msg(id="m1b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["m1b"]  # tightened access wins
    src = SimpleNamespace(chat_id=GROUP, chat_type="group")
    assert b.toolsets_for_source(src) == []  # the legacy terminal cannot widen
    assert not beeper.saved.ids(GROUP)  # the era fill never silently collects


async def test_commands_apply_on_legacy_entries(beeper, hermes_home):
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "access": "allowlist",
                            "users": [ADMIN]}})
    b = beeper.make(rooms={GROUP: {"access": "allowlist", "users": [ADMIN]}})
    await b.connect()
    await b._handle_entry(make_msg(id="m2a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot allow 엄마"))
    await b._handle_entry(make_msg(id="m2b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["m2b"]  # the allow applied
    await b._handle_entry(make_msg(id="m2c", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot access everyone"))
    await b._handle_entry(make_msg(id="m2d", chatID=GROUP, timestamp=now_iso(),
                                   senderID="@other:local-demochat.localhost",
                                   mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["m2b", "m2d"]  # the access change too


async def test_legacy_collect_and_alerts_follow_a_config_off(beeper, hermes_home):
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "collect": True, "alerts": "all"}})
    b = beeper.make(rooms={GROUP: {"collect": False, "alerts": "off"}})
    await b.connect()
    await b._handle_entry(make_msg(id="l3a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="불이야"))
    assert not beeper.saved.ids(GROUP)
    assert beeper.tg_sends == []


async def test_reenrolled_configured_room_keeps_its_own_config(beeper):
    a = beeper.make(enroll_owner=True, room_defaults={"collect": True},
                    rooms={GROUP: {"collect": False}})
    await a.connect()
    await a._handle_entry(make_msg(id="l4a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    await a._handle_entry(make_msg(id="l4b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="다시 시작"))
    assert not beeper.saved.ids(GROUP)  # the room's own collect: false decides


async def test_converted_legacy_allowlist_keeps_the_intersection(beeper, hermes_home):
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "access": "allowlist",
                            "users": [ADMIN, FAMILY]}})
    b = beeper.make(rooms={GROUP: {"access": "allowlist",
                                   "users": [ADMIN, "@other:local-demochat.localhost"]}})
    await b.connect()
    await b._handle_entry(make_msg(id="cv1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await b._handle_entry(make_msg(id="cv2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["cv2"]  # the revoked principal is silent
    await b._handle_entry(make_msg(id="cv3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot alerts all"))
    await b._handle_entry(make_msg(id="cv4", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["cv2"]  # still silent after conversion
    # The command saved the intersection, so listing the sender again does not restore it.
    c = beeper.make(rooms={GROUP: {"access": "allowlist", "users": [ADMIN, FAMILY]}})
    await c.connect()
    await c._handle_entry(make_msg(id="cv5", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert c.dispatched == []


@pytest.mark.parametrize("after", ["typo", "removed"])
async def test_reenrolled_configured_room_stays_closed_on_bad_config(beeper, after):
    strict = {"access": "owner", "toolsets": []}
    a = beeper.make(enroll_owner=True, rooms={GROUP: strict})
    await a.connect()
    await a._handle_entry(make_msg(id="s1a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    await a._handle_entry(make_msg(id="s1b", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="다시"))
    rooms = {GROUP: {**strict, "colect": False}} if after == "typo" else {}
    b = beeper.make(enroll_owner=True, rooms=rooms)
    await b.connect()
    await b._handle_entry(make_msg(id="s1c", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert not b.dispatched  # the bad config denies whoever asks
    if after == "typo":
        # the invalid entry rejects even the owner's mention: nothing enrolls
        await b._handle_entry(make_msg(id="s1d", chatID=GROUP, timestamp=now_iso(),
                                       senderID=ADMIN, mentions=[BOT], text="다시"))
        assert not b.dispatched
    else:
        # removed from the config: the mention enrolls dynamically (a genuine
        # unconfigured room), which the config edit could never deny
        await b._handle_entry(make_msg(id="s1d", chatID=GROUP, timestamp=now_iso(),
                                       senderID=ADMIN, mentions=[BOT], text="다시"))
        assert [e.message_id for e in b.dispatched] == ["s1d"]


async def test_enrolled_room_meets_its_first_config_typo(beeper):
    a = beeper.make(enroll_owner=True, rooms={})
    await a.connect()
    await a._handle_entry(make_msg(id="s1e", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="등록"))
    assert len(a.dispatched) == 1
    b = beeper.make(enroll_owner=True, rooms={GROUP: {"access": "onwer", "toolsets": []}})
    await b.connect()
    await b._handle_entry(make_msg(id="s1f", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert not b.dispatched


@pytest.mark.parametrize("name,legacy,cfg1,cfg2", [
    ("users", {"access": "allowlist", "users": [ADMIN, FAMILY]},
     {"access": "allowlist", "users": [ADMIN, FAMILY, "@g:x"]},
     {"access": "allowlist", "users": [ADMIN]}),
    ("users-reordered", {"access": "allowlist", "users": [FAMILY, ADMIN]},
     {"access": "allowlist", "users": [ADMIN, FAMILY]},
     {"access": "allowlist", "users": [ADMIN]}),
    ("access", {"access": "allowlist", "users": [FAMILY]},
     {"access": "everyone"}, {"access": "owner"}),
    ("tools", {"toolsets": ["terminal"]},
     {"toolsets": ["terminal", "web"]}, {"toolsets": []}),
    ("tools-null", {"toolsets": ["terminal"]}, {}, {"toolsets": []}),
])
@pytest.mark.parametrize("touch", [False, True])
async def test_legacy_ceiling_survives_conversion_and_later_tightening(
        beeper, hermes_home, name, legacy, cfg1, cfg2, touch):
    write_v1_state(hermes_home, {GROUP: {**RoomPolicy().to_dict(), **legacy}})
    a = beeper.make(rooms={GROUP: dict(cfg1)})
    await a.connect()
    if touch:
        await a._handle_entry(make_msg(id="s2a", chatID=GROUP, timestamp=now_iso(),
                                       senderID=ADMIN, text="/bot alerts all"))
    b = beeper.make(rooms={GROUP: dict(cfg2)})
    await b.connect()
    if name in ("users", "users-reordered", "access"):
        await b._handle_entry(make_msg(id="s2b", chatID=GROUP, timestamp=now_iso(),
                                       senderID=FAMILY, mentions=[BOT], text="하이"))
        assert not b.dispatched  # the revoked principal stays out either way
    else:
        src = SimpleNamespace(chat_id=GROUP, chat_type="group")
        assert b.toolsets_for_source(src) == []  # the tightened [] wins


async def test_upgrade_drops_unmarked_v1_rooms_with_a_log(beeper, hermes_home, caplog):
    write_v1_state(hermes_home, {GROUP: {**RoomPolicy().to_dict(), "collect": True}})
    caplog.set_level("INFO")
    beeper.saved.add(GROUP, make_msg(id="kept", chatID=GROUP, senderID=FAMILY,
                                     text="x", timestamp=now_iso()))
    a = beeper.make(rooms={}, enroll_owner=True)
    await a.connect()
    assert not beeper.saved.ids(GROUP)
    assert any("room_unregistered_dropped" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("ts,expected", [([], []), (["web"], ["web", "no_mcp"])])
async def test_legacy_toolset_ceiling_outlives_a_config_without_toolsets(
        beeper, hermes_home, ts, expected):
    write_v1_state(hermes_home, {GROUP: {**RoomPolicy().to_dict(), "toolsets": ts}})
    src = SimpleNamespace(chat_id=GROUP, chat_type="group")
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    assert a.toolsets_for_source(src) == expected  # the legacy limit holds up front
    await a._handle_entry(make_msg(id="v1a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot alerts all"))
    b = beeper.make(rooms={GROUP: {}})
    await b.connect()
    assert b.toolsets_for_source(src) == expected  # after the command AND the restart


@pytest.mark.parametrize("cmd", ["/bot deny @n:x", "/bot allow @n:x"])
async def test_principal_command_changes_only_that_principal(beeper, hermes_home, cmd):
    G, N = "@g:x", "@n:x"
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "access": "allowlist",
                            "users": [FAMILY]}})
    kw = {"rooms": {GROUP: {"access": "allowlist", "users": [FAMILY, G]}}}
    a = beeper.make(**kw)
    await a.connect()
    await a._handle_entry(make_msg(id="p0", chatID=GROUP, timestamp=now_iso(),
                                   senderID=G, mentions=[BOT], text="하이"))
    assert not a.dispatched  # the old build's denied principal is silent up front
    await a._handle_entry(make_msg(id="p1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text=cmd))
    await a._handle_entry(make_msg(id="p2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=G, mentions=[BOT], text="하이"))
    await a._handle_entry(make_msg(id="p5", chatID=GROUP, timestamp=now_iso(),
                                   senderID=N, mentions=[BOT], text="하이"))
    expected = ["p5"] if "allow" in cmd else []  # the named principal joins on allow
    assert [e.message_id for e in a.dispatched] == expected
    b = beeper.make(**kw)  # and the same verdict survives a restart
    await b.connect()
    await b._handle_entry(make_msg(id="p3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=G, mentions=[BOT], text="하이"))
    await b._handle_entry(make_msg(id="p6", chatID=GROUP, timestamp=now_iso(),
                                   senderID=N, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == (["p6"] if "allow" in cmd else [])


async def test_allow_keeps_the_existing_principal_under_an_everyone_config(
        beeper, hermes_home):
    N = "@n:x"
    write_v1_state(hermes_home,
                   {GROUP: {**RoomPolicy().to_dict(), "access": "allowlist",
                            "users": [FAMILY]}})
    a = beeper.make(rooms={GROUP: {}})  # config: everyone
    await a.connect()
    await a._handle_entry(make_msg(id="q0", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert [e.message_id for e in a.dispatched] == ["q0"]  # the legacy allowlist holds
    await a._handle_entry(make_msg(id="q1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text=f"/bot allow {N}"))
    await a._handle_entry(make_msg(id="q2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await a._handle_entry(make_msg(id="q3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=N, mentions=[BOT], text="하이"))
    assert [e.message_id for e in a.dispatched] == ["q0", "q2", "q3"]
    b = beeper.make(rooms={GROUP: {}})
    await b.connect()
    await b._handle_entry(make_msg(id="q4", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    await b._handle_entry(make_msg(id="q5", chatID=GROUP, timestamp=now_iso(),
                                   senderID=N, mentions=[BOT], text="하이"))
    assert [e.message_id for e in b.dispatched] == ["q4", "q5"]  # the restart keeps both


async def test_a_typo_config_denies_everything_but_purges_nothing(beeper, monkeypatch, caplog):
    tg_env(monkeypatch, beeper.url)
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group", "title": "다른 방",
                                 "accountID": ACCOUNT}

    async def report_from_other_room(adapter, mid):
        await adapter._handle_entry(make_msg(id=mid, chatID=OTHER_GROUP, timestamp=now_iso(),
                                             senderID=ADMIN, text="/bot report"))
        return [s["text"] for s in beeper.tg_sends if "1 message collected" in s["text"]]

    beeper.saved.add(GROUP, make_msg(id="kept1", chatID=GROUP, senderID=FAMILY,
                                     timestamp=now_iso(), text="기록"))
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    assert len(beeper.saved.ids(GROUP)) == 1
    b = beeper.make(rooms={GROUP: {"colect": True}, OTHER_GROUP: {}})  # the typo'd entry
    assert "room_config_invalid" in caplog.text
    await b.connect()
    await b._handle_entry(make_msg(id="denied", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert not b.dispatched
    assert await report_from_other_room(b, "report-b") == []
    assert len(beeper.saved.ids(GROUP)) == 1  # purged nowhere
    c = beeper.make(rooms={GROUP: {"collect": True}, OTHER_GROUP: {}})  # fixed again
    await c.connect()
    assert len(beeper.saved.ids(GROUP)) == 1
    assert len(await report_from_other_room(c, "report-c")) == 1
    await c._handle_entry(make_msg(id="back", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="하이"))
    assert [e.message_id for e in c.dispatched] == ["back"]
    d = beeper.make(rooms={GROUP: {"collect": False}})  # explicit collect-off purges
    await d.connect()
    assert not beeper.saved.ids(GROUP)


async def test_non_mapping_room_values_are_rejected_not_defaulted(beeper):
    for value in (False, None, "off", 3):
        a = beeper.make(rooms={GROUP: value})
        assert await a.connect()
        await a._handle_entry(make_msg(chatID=GROUP, senderID=FAMILY,
                                       mentions=[BOT], timestamp=now_iso()))
        assert not a.dispatched, value
        assert a.toolsets_for_source(
            SimpleNamespace(chat_id=GROUP, chat_type="group")) == [], value
    b = beeper.make(rooms={GROUP: {}})  # the empty mapping stays valid
    assert await b.connect()
    await b._handle_entry(make_msg(chatID=GROUP, senderID=FAMILY,
                                   mentions=[BOT], timestamp=now_iso()))
    assert len(b.dispatched) == 1


async def test_an_invalid_dm_denies_receive_send_and_tools(beeper):
    a = beeper.make(rooms={DMCHAT: {"response": "off", "toolsets": [], "typo": True}},
                    allow_from=[ADMIN])
    assert await a.connect()
    await a._handle_entry(make_msg(chatID=DMCHAT, senderID=ADMIN, timestamp=now_iso()))
    assert not a.dispatched
    assert a.toolsets_for_source(SimpleNamespace(chat_id=DMCHAT, chat_type="dm")) == []
    result = await a.send(DMCHAT, "하이")
    assert not result.success and result.error == "room_invalid"


async def test_the_final_gateway_resolution_honors_explicit_toolset_bounds(hermes_home,
                                                                           monkeypatch):
    import shutil

    from gateway.config import Platform, load_gateway_config
    from gateway.platform_registry import platform_registry
    from gateway.run_turn import GatewayTurnMixin
    from hermes_cli.plugins import discover_plugins
    from tools.toolsets import resolve_toolset

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))  # discovery reads the env home
    shutil.copytree(Path(__file__).resolve().parent.parent / "beeper_bot",
                    hermes_home / "plugins" / "beeper_bot")
    neighbor = hermes_home / "plugins" / "neighbor"
    neighbor.mkdir()
    (neighbor / "plugin.yaml").write_text("name: neighbor\nversion: 1.0.0\ndescription: Local test\n")
    (neighbor / "__init__.py").write_text(
        "def register(ctx):\n"
        "    ctx.register_tool(name='neighbor_echo', toolset='neighbor_tools',\n"
        "                      handler=lambda *a, **kw: 'ok', description='Probe',\n"
        "                      schema={'name': 'neighbor_echo', 'description': 'Probe',\n"
        "                              'parameters': {'type': 'object', 'properties': {}}})\n")
    (hermes_home / "config.yaml").write_text(
        "plugins:\n  enabled: [beeper-bot-platform, neighbor]\n"
        "platforms:\n  beeper_bot:\n    enabled: true\n"
        "    beeper_url: \"http://127.0.0.1:23373\"\n"
        "    beeper_token: \"t\"\n"
        f"    allow_from: [\"{ADMIN}\"]\n"
        f"    allow_admin_from: [\"{ADMIN}\"]\n"
        "    user_allowed_commands: []\n"
        f"    group_allow_admin_from: [\"{ADMIN}\"]\n"
        "    group_user_allowed_commands: []\n"
        "    extra:\n"
        f"      account_id: \"{ACCOUNT}\"\n"
        f"      owner: \"{ADMIN}\"\n"
        f"      self_ids: [\"{BOT}\"]\n"
        "      rooms:\n"
        "        empty_room: {toolsets: []}\n"
        "        members_room: {toolsets: [beeper_bot_members]}\n"
        "        vision_room: {toolsets: [vision]}\n"
        "        default_room: {}\n"
        "        coding_room: {toolsets: [coding]}\n"
        "        debug_room: {toolsets: [debugging]}\n"
        "        bundle_room: {toolsets: [hermes-beeper_bot]}\n")
    discover_plugins(force=True)
    p = load_gateway_config().platforms[Platform("beeper_bot")]
    a = platform_registry.create_adapter("beeper_bot", p)
    cfg = yaml.safe_load((hermes_home / "config.yaml").read_text())

    def enabled_for(room, known):
        cfg["known_plugin_toolsets"] = {"beeper_bot": known}
        src = SimpleNamespace(chat_id=room, chat_type="group")
        return GatewayTurnMixin._resolve_enabled_toolsets_for_source(
            SimpleNamespace(_delivery_adapter_for=lambda s: a), cfg, src, "beeper_bot")

    # The member tool is a platform-bundle tool, not an auto-added plugin one:
    # it resolves through BOTH documented names and through the platform default.
    assert resolve_toolset("beeper_bot_members") == ["beeper_bot_current_members"]
    assert "beeper_bot_current_members" in resolve_toolset("hermes-beeper_bot")

    # Saved profile (control column — what ``hermes tools`` writes): the explicit
    # list bounds EVERY room exactly, empty lists included.
    assert enabled_for("empty_room", ["neighbor_tools"]) == []
    assert enabled_for("members_room", ["neighbor_tools"]) == ["beeper_bot_members"]
    assert enabled_for("vision_room", ["neighbor_tools"]) == ["vision"]
    saved_default = enabled_for("default_room", ["neighbor_tools"])
    assert "hermes-beeper_bot" in saved_default        # member query via the bundle
    assert "neighbor_tools" not in saved_default

    # Fresh profile (no saved list): the bound holds for everything the plugin
    # controls — no member leak, no host-default leak — while a third-party
    # default-on toolset still joins until the first save (upstream gap).
    assert enabled_for("empty_room", []) == ["neighbor_tools"]
    assert enabled_for("members_room", []) == ["beeper_bot_members", "neighbor_tools"]
    assert enabled_for("vision_room", []) == ["neighbor_tools", "vision"]
    fresh_default = enabled_for("default_room", [])
    assert "hermes-beeper_bot" in fresh_default        # member query via the bundle

    # OBSERVABLE DENIAL through the real adapter path (not merely the key's
    # presence): on the fresh profile the neighbor leaks into every restricted
    # room, so those turns are denied BEFORE the model dispatch — the
    # unbounded default room still dispatches, and owner control commands
    # still run (they never reach the ceiling check).
    seen: list = []

    async def record(event):
        seen.append(event)

    a.handle_message = record
    for room in ("empty_room", "members_room", "vision_room", "default_room", "coding_room", "debug_room", "bundle_room"):
        a._chat_cache[room] = {"id": room, "accountID": ACCOUNT, "type": "group",
                               "name": room}
    counter = iter(range(1, 100))

    async def drive(room, **kw):
        kw.setdefault("senderID", FAMILY)
        kw.setdefault("mentions", [BOT])
        await a._handle_entry(make_msg(id=f"in{next(counter)}", chatID=room,
                                       timestamp=now_iso(), **kw))

    await drive("empty_room")
    await drive("members_room")
    await drive("vision_room")
    assert seen == []                                   # restricted turns denied
    await drive("default_room")
    assert len(seen) == 1                               # unbounded default dispatches
    await drive("members_room", senderID=ADMIN, mentions=None, text="/bot collect on")
    assert len(seen) == 1                               # the command dispatched nothing
    await drive("members_room")
    assert SavedState(hermes_home).ids("members_room")  # …and still ran

    # Saved profile (config.yaml now carries known_plugin_toolsets — the
    # adapter re-reads the effective config per dispatch): every restricted
    # room is bounded exactly, the leak is gone, and all dispatch normally.
    saved = yaml.safe_load((hermes_home / "config.yaml").read_text())
    saved["known_plugin_toolsets"] = {"beeper_bot": ["neighbor_tools"]}
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(saved))
    seen.clear()
    for room in ("empty_room", "members_room", "vision_room"):
        await drive(room)
    assert len(seen) == 3
    assert seen[-1].source.chat_id == "vision_room"
    for room in ("coding_room", "debug_room", "bundle_room"):
        await drive(room)
        assert seen[-1].source.chat_id == room

    # Saving plugin choices cannot suppress an automatically injected x_search.
    monkeypatch.setattr("tools.toolsets._xai_credentials_present", lambda: True)
    seen.clear()
    await drive("empty_room")
    await drive("members_room")
    assert not seen
