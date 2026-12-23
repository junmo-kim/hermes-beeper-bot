from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
# Fictional IDs follow the Desktop API account and host formats.
ADMIN = "@admin:local-demochat.localhost"
FAMILY = "@fam:local-demochat.localhost"
BOT = "@bot:beeper.com"
GROUP = "!group:local-demochat.localhost"
DMCHAT = "!dm:local-demochat.localhost"
OTHER_GROUP = "!othergroup:local-demochat.localhost"
ACCOUNT = "local-demochat_abc"


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def make_msg(**kw) -> dict:
    m = {
        "id": "m1",
        "chatID": DMCHAT,
        "accountID": ACCOUNT,
        "senderID": ADMIN,
        "senderName": "오너님",
        "timestamp": iso(NOW),
        "type": "TEXT",
        "text": "안녕",
        "isSender": False,
        "mentions": None,
    }
    m.update(kw)
    return m


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Every adapter in a test shares this per-test Hermes home (persistent room state)."""
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def registered(hermes_home):
    from gateway.platform_registry import platform_registry

    import beeper_bot
    from beeper_world import RegistryCtx

    ctx = RegistryCtx()
    beeper_bot.register(ctx)
    yield ctx.entry
    platform_registry.unregister("beeper_bot")


@pytest.fixture
async def beeper(monkeypatch, registered, hermes_home):
    from gateway.config import PlatformConfig

    from beeper_bot.adapter import BeeperBotAdapter
    from beeper_world import TOKEN, FakeBeeper, SavedState

    server = FakeBeeper()
    server.saved = SavedState(hermes_home)
    await server.start()
    monkeypatch.setenv("BEEPER_BOT_BEEPER_URL", server.url)
    monkeypatch.setenv("BEEPER_BOT_BEEPER_TOKEN", TOKEN)
    created = []

    def make(**extra):
        base = {
            "account_id": ACCOUNT,
            "owner": ADMIN,
            "self_ids": [BOT],
            "bot_names": ["비퍼"],
            "names": {ADMIN: "오너"},
            "rooms": {GROUP: {}},
        }
        base.update(extra)
        a = BeeperBotAdapter(PlatformConfig(enabled=True, extra=base))
        dispatched = []

        async def fake_handle(event):
            event._gateway_accepted = True  # the real core sets this while accepting the turn
            dispatched.append(event)

        a.handle_message = fake_handle
        a.dispatched = dispatched
        created.append(a)
        return a

    server.make = make
    yield server
    for a in created:
        await a.disconnect()
    await server.stop()


@pytest.fixture
def frozen_clock(monkeypatch):
    """Controlled clock for the scheduled-report tests. The adapter and collection
    read ``datetime.now`` for stale guards, retention and the background report
    tick; pinning them to 2026-12-20T10:00Z (Sun 19:00 KST — inside the
    2026-12-20 KST period the fixed ticks below cover) makes every scheduled
    test deterministic across days and hours, and kills the background-tick
    race: it always computes the same harmless pending period. Returns the
    frozen instant for explicit ``iso(...)`` message stamps."""
    frozen = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is None else frozen.astimezone(tz)

    monkeypatch.setattr("beeper_bot.adapter.datetime", FrozenDatetime)
    monkeypatch.setattr("beeper_bot.collection.datetime", FrozenDatetime)
    return frozen
