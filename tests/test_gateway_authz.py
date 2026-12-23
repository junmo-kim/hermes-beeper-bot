"""Hermes gateway authorization with config.example.yaml.

Partial construction is the documented test pattern for GatewayRunner
("class-level defaults so partial construction in tests doesn't blow up"); the
adapter is a real BeeperBotAdapter built from the loaded config's own extra,
and only the runner scaffolding is assembled by hand. Synthetic example.org
identities only; the mock boundary is the network, never the authz logic.
"""

from pathlib import Path

import pytest

pytest.importorskip("gateway.run")

from gateway.config import Platform, PlatformConfig
from gateway.config_loader import load_gateway_config_file
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from beeper_bot.adapter import BeeperBotAdapter
from beeper_world import now_iso
from conftest import ADMIN, BOT, FAMILY, GROUP, make_msg

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.example.yaml"

OWNER = "@you:example.org"          # the example config's owner
FRIEND = "@friend:example.org"
STRANGER = "@stranger:example.org"
REVOKED = "@revoked:example.org"
FAMILY_ROOM = "!family-room:example.org"
DM_ROOM = "@dm:example.org"


def _platform():
    # Platform("beeper_bot") resolves only after plugin registration (the fixture)
    return Platform("beeper_bot")


def _harness(**extra_overrides):
    """A partial GatewayRunner wired with the real loaded config and a real
    adapter whose extra comes from that same loaded config — the live wiring."""
    platform = _platform()
    cfg = load_gateway_config_file(str(EXAMPLE_CONFIG))
    loaded = cfg.platforms[platform]
    extra = dict(getattr(loaded, "extra", None) or {})
    extra.update(extra_overrides)
    adapter = BeeperBotAdapter(PlatformConfig(enabled=True, extra=extra))
    runner = object.__new__(GatewayRunner)
    runner.config = cfg
    runner.adapters = {platform: adapter}
    return runner, adapter


def _source(chat_type: str, chat_id: str, user_id: str) -> SessionSource:
    return SessionSource(platform=_platform(), chat_id=chat_id, chat_type=chat_type, user_id=user_id)


def test_example_config_authorizes_the_owner_group(registered):
    """The shipped example config must authorize its own owner in the example
    group room — the pre-fix core compared group_allow_from CHAT ids against
    sender ids and denied every group conversation."""
    runner, _ = _harness()
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, OWNER)) is True
    # A registered room with access: everyone forwards every sender to the adapter,
    # which gates per room policy at intake.
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, FRIEND)) is True


def test_quickstart_config_without_allow_lists(registered):
    """The minimal quickstart config (no allow lists anywhere) must authorize
    the owner's DM and groups: own-policy intake with an empty allowlist is
    open, and the room policies decide at intake."""
    runner, _ = _harness(allow_from=[], group_allow_from=[],
                         group_allow_admin_from=[], user_allowed_commands=[],
                         group_user_allowed_commands=[])
    assert runner._is_user_authorized(_source("dm", DM_ROOM, OWNER)) is True
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, OWNER)) is True
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, FRIEND)) is True


def test_env_allowlist_is_platform_wide_and_documented(registered, monkeypatch):
    """BEEPER_BOT_ALLOWED_USERS is the core's platform-wide sender list: it
    gates groups AND DMs alike (the docs used to claim DM-only)."""
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", FRIEND)
    runner, _ = _harness()
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, FRIEND)) is True
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, OWNER)) is False
    assert runner._is_user_authorized(_source("dm", DM_ROOM, FRIEND)) is True
    assert runner._is_user_authorized(_source("dm", DM_ROOM, OWNER)) is False


def test_env_list_wins_over_extra_lists(registered, monkeypatch):
    """With BEEPER_BOT_ALLOWED_USERS set, the core gate uses the env list alone —
    extra allow_from never widens it back (core parity: a revoked DM sender stops
    being served everywhere)."""
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", OWNER)
    runner, _ = _harness(allow_from=[OWNER, REVOKED])
    assert runner._is_user_authorized(_source("dm", DM_ROOM, OWNER)) is True
    assert runner._is_user_authorized(_source("dm", DM_ROOM, REVOKED)) is False


def test_gateway_globals_honored(registered, monkeypatch):
    """GATEWAY_ALLOW_ALL_USERS opens the core gate for everyone, and
    GATEWAY_ALLOWED_USERS counts as a configured platform-wide list."""
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    runner, _ = _harness()
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, STRANGER)) is True
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS")
    monkeypatch.setenv("GATEWAY_ALLOWED_USERS", STRANGER)
    runner2, _ = _harness()
    assert runner2._is_user_authorized(_source("dm", DM_ROOM, STRANGER)) is True
    assert runner2._is_user_authorized(_source("dm", DM_ROOM, FRIEND)) is False


async def _served(beeper, adapter):
    """The senders an open room serves when each of them mentions the bot."""
    for sender in (OWNER, FRIEND):
        await adapter._handle_entry(make_msg(id=sender, chatID=GROUP, timestamp=now_iso(),
                                             senderID=sender, mentions=[BOT]))
    return {e.source.user_id for e in adapter.dispatched}


async def test_json_list_env_allowlist_parity(beeper, monkeypatch):
    """``hermes config set`` writes allowlists as JSON list literals; the
    adapter decodes them with the CORE's rules instead of comma-splitting the
    whole literal into one entry."""
    import json
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", json.dumps([OWNER]))
    runner, _ = _harness()
    assert runner._is_user_authorized(_source("group", FAMILY_ROOM, OWNER)) is True
    adapter = beeper.make()
    await adapter.connect()
    assert await _served(beeper, adapter) == {OWNER}


async def test_multiplex_scoped_env_parity(beeper, monkeypatch):
    """Under multiplexing the profile-scoped env wins for BOTH sides — the
    adapter reads env through the core's scoped reader, never the raw process
    env holding another profile's value."""
    from agent import secret_scope as ss
    monkeypatch.setenv("BEEPER_BOT_ALLOWED_USERS", FRIEND)  # default-profile env
    adapter = beeper.make()
    await adapter.connect()
    ctx_token = ss.set_multiplex_context(True)
    secret_token = ss.set_secret_scope({"BEEPER_BOT_ALLOWED_USERS": OWNER})
    try:
        runner, _ = _harness()
        assert runner._is_user_authorized(_source("group", FAMILY_ROOM, OWNER)) is True
        assert runner._is_user_authorized(_source("group", FAMILY_ROOM, FRIEND)) is False
        assert await _served(beeper, adapter) == {OWNER}
    finally:
        ss.reset_secret_scope(secret_token)
        ss.reset_multiplex_context(ctx_token)


def test_yaml_only_credentials_create_the_adapter(registered, tmp_path):
    """The documented YAML-only quickstart must produce an adapter through the
    REAL registry loader: the requirements probe runs before any env scoping,
    so an env-only credential check made a config.yaml setup silently yield no
    platform (validate_config is the credential verdict, not check_requirements)."""
    from gateway.platform_registry import platform_registry
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "plugins:\n  enabled: [beeper-bot-platform]\n"
        "platforms:\n  beeper_bot:\n    enabled: true\n"
        "    beeper_url: http://127.0.0.1:23373\n"
        "    beeper_token: tok\n"
        "    extra:\n      account_id: demo\n      owner: '@you:example.org'\n",
        encoding="utf-8")
    cfg = load_gateway_config_file(str(cfg_path))
    pc = cfg.platforms[_platform()]
    assert pc.enabled is True
    assert platform_registry.create_adapter("beeper_bot", pc) is not None


def test_example_everyone_room_uses_a_narrow_toolset(registered):
    """The shipped example's ``access: everyone`` room carries an explicit narrow
    toolset: omitting toolsets means the platform default, which includes the
    host tools (terminal/file/…) every member could direct an agent through."""
    _, adapter = _harness()
    src = _source("group", FAMILY_ROOM, FRIEND)
    assert adapter.toolsets_for_source(src) == ["beeper_bot_members", "no_mcp"]


async def test_example_defaults_enroll_a_room_without_tools(beeper):
    """The live example enrolls groups dynamically: the owner's mention opens the
    room to every member, and the sample room_defaults give it no tools."""
    platform = load_gateway_config_file(str(EXAMPLE_CONFIG)).platforms[_platform()]
    a = beeper.make(rooms={}, enroll_owner=platform.extra["enroll_owner"],
                    room_defaults=platform.extra["room_defaults"])
    await a.connect()
    for mid, sender in (("owner", ADMIN), ("member", FAMILY)):
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(),
                                       senderID=sender, mentions=[BOT]))
    assert [e.message_id for e in a.dispatched] == ["owner", "member"]
    assert a.toolsets_for_source(a.dispatched[1].source) == []
