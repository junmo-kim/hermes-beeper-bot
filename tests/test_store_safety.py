"""Regression tests for RoomStore transactional persistence and strict validation.

Covers the store-safety fix in ``beeper_bot/rooms.py``: IO failure must not grant
runtime access or lose previous data, corrupt/unsupported state raises instead of
silently falling back to permissive defaults, option values are strictly validated,
and partial mappings keep their defaults.
"""

from __future__ import annotations
from unittest.mock import patch

import json
import stat

import pytest

from beeper_bot.rooms import RoomPolicy, RoomStore

ACCOUNT = "acct1"
ROOM = "!room1:local-demochat.localhost"
OWNER = "@admin:local-demochat.localhost"
OTHER = "@friend:local-demochat.localhost"


def full_entry(**kw) -> dict:
    base = {
        "response": "mention",
        "access": "allowlist",
        "users": [OTHER],
        "leave_without_owner": False,
        "toolsets": [],
        "memory": "user",
    }
    base.update(kw)
    return base


def write_state(directory, payload: str) -> None:
    (directory / "state.json").write_text(payload, encoding="utf-8")


def test_missing_state_on_first_run_is_normal(tmp_path):
    store = RoomStore(tmp_path)
    assert store.rooms(ACCOUNT) == []
    assert store.get(ACCOUNT, ROOM) is None
    assert store.any_leave_without_owner(ACCOUNT) is False
    assert not (tmp_path / "state.json").exists()  # load must not create anything


def test_save_leaves_no_temp_files(tmp_path):
    store = RoomStore(tmp_path)
    store.set(ACCOUNT, ROOM, full_entry())
    store.set(ACCOUNT, "!r2:local", full_entry(access="everyone"))
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["state.json"]


@pytest.mark.parametrize("operation", ["set", "remove"])
def test_io_failure_keeps_previous_data_and_runtime_access(tmp_path, operation):
    state_dir = tmp_path / "state"
    store = RoomStore(state_dir)
    store.set(ACCOUNT, ROOM, full_entry())
    before = (state_dir / "state.json").read_text(encoding="utf-8")

    with patch("beeper_bot.rooms.os.replace", side_effect=OSError("write failed")):
        if operation == "set":
            with pytest.raises(OSError):
                store.set(ACCOUNT, ROOM, full_entry(access="everyone"))
            # failed write must not have granted the new runtime access
            assert store.get(ACCOUNT, ROOM)["access"] == "allowlist"
        else:
            with pytest.raises(OSError):
                store.remove(ACCOUNT, ROOM)
            assert store.rooms(ACCOUNT) == [ROOM]
            assert store.get(ACCOUNT, ROOM) is not None

    # previous data survived on disk, byte for byte
    assert (state_dir / "state.json").read_text(encoding="utf-8") == before
    # no orphaned temp files left behind by the failed write
    assert [p.name for p in state_dir.iterdir()] == ["state.json"]
    # a fresh store sees the same pre-failure state
    assert RoomStore(state_dir).get(ACCOUNT, ROOM)["access"] == "allowlist"


def test_successful_write_after_failure(tmp_path):
    state_dir = tmp_path / "state"
    store = RoomStore(state_dir)
    state_dir.mkdir()
    with patch("beeper_bot.rooms.os.replace", side_effect=OSError("write failed")):
        with pytest.raises(OSError):
            store.set(ACCOUNT, ROOM, full_entry())
    store.set(ACCOUNT, ROOM, full_entry(access="everyone"))
    assert RoomStore(state_dir).get(ACCOUNT, ROOM)["access"] == "everyone"


@pytest.mark.parametrize(
    "payload",
    [
        "not json {",                          # bad JSON
        '{"version": 3, "rooms": {}}',         # unsupported version
        '{"rooms": {}}',                       # missing version
        '{"version": 1, "rooms": []}',         # rooms not a mapping
        '{"version": 1, "rooms": {"a": 5}}',   # account not a mapping
        '{"version": 1, "rooms": {"a": {"!r": 5}}}',  # entry not a mapping
        json.dumps({"version": 1, "rooms": {ACCOUNT: {ROOM: {"response": "sometimes"}}}}),
        json.dumps({"version": 1, "rooms": {ACCOUNT: {ROOM: full_entry(access="somewhere")}}}),
        json.dumps({"version": 1, "rooms": {ACCOUNT: {ROOM: full_entry(leave_without_owner="maybe")}}}),
    ],
)
def test_corrupt_state_raises_and_keeps_original(tmp_path, payload):
    write_state(tmp_path, payload)
    with pytest.raises(ValueError):
        RoomStore(tmp_path)
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == payload  # untouched
    assert not (tmp_path / "state.json.bad").exists()  # no silent move-aside anymore


def test_empty_state_object_loads_clean(tmp_path):
    write_state(tmp_path, '{"version": 1, "rooms": {}}')
    store = RoomStore(tmp_path)
    assert store.rooms(ACCOUNT) == []


@pytest.mark.parametrize(
    "value,expected",
    [(True, True), (False, False), ("yes", True), ("ON", True), ("0", False), ("off", False)],
)
def test_boolean_option_accepts_known_values(value, expected):
    assert RoomPolicy.from_dict({"leave_without_owner": value}).leave_without_owner is expected


@pytest.mark.parametrize("value", ["maybe", 1, 0, 2.5, ["true"], {"x": True}])
def test_boolean_option_rejects_unknown_values(value):
    with pytest.raises(ValueError):
        RoomPolicy.from_dict({"leave_without_owner": value})


def test_unknown_keys_rejected_so_no_secrets_reach_state(tmp_path):
    with pytest.raises(ValueError):
        RoomPolicy.from_dict({"access": "owner", "token": "s3cret"})
    store = RoomStore(tmp_path)
    with pytest.raises(ValueError):
        store.set(ACCOUNT, ROOM, full_entry(api_key="s3cret"))
    assert store.get(ACCOUNT, ROOM) is None  # rejected entry never persisted


def test_directory_sync_failure_preserves_committed_permissions(tmp_path):
    store = RoomStore(tmp_path)
    store.set(ACCOUNT, ROOM, full_entry(access="everyone"))
    with patch("beeper_bot.rooms.os.fsync", side_effect=[None, OSError("directory sync failed")]):
        store.set(ACCOUNT, ROOM, full_entry(access="owner"))
    assert store.get(ACCOUNT, ROOM)["access"] == "owner"
    assert RoomStore(tmp_path).get(ACCOUNT, ROOM)["access"] == "owner"


def test_existing_loose_dir_is_tightened_on_write(tmp_path):
    """A beeper-bot/ directory created earlier under a looser umask is tightened to
    0700 on the first write, keeping the documented permission guarantee true."""
    directory = tmp_path / "beeper-bot"
    directory.mkdir()
    directory.chmod(0o755)
    RoomStore(directory).set("acc", "!r:s", {})
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
