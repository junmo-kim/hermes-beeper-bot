"""Room rules: RoomPolicy validation/merging and the atomic persistent RoomStore."""

import json
from pathlib import Path

import pytest
import yaml

from beeper_bot import rooms
from beeper_bot.rooms import (ACCESS_MODES, ALERT_MODES, MEMORY_MODES, RESPONSE_MODES, RoomPolicy,
                              RoomStore, policy_from_layers, sender_allowed)

OWNER = "@owner:example.org"


def test_policy_defaults_and_roundtrip():
    policy = RoomPolicy()
    assert (policy.response, policy.access, policy.memory) == ("mention", "everyone", "user")
    assert policy.users == () and policy.toolsets is None and policy.leave_without_owner is False and policy.disabled is False
    assert RoomPolicy.from_dict(policy.to_dict()) == policy


@pytest.mark.parametrize("field,modes", [
    ("response", RESPONSE_MODES), ("access", ACCESS_MODES), ("memory", MEMORY_MODES),
    ("alerts", ALERT_MODES)])
def test_policy_mode_validation(field, modes):
    for mode in modes:
        assert getattr(RoomPolicy.from_dict({field: mode.upper()}), field) == mode
    with pytest.raises(ValueError):
        RoomPolicy.from_dict({field: "nope"})


def test_policy_rejects_unknown_keys_and_bad_shapes():
    with pytest.raises(ValueError):
        RoomPolicy.from_dict({"typo": 1})
    with pytest.raises(ValueError):
        RoomPolicy.from_dict([])
    assert RoomPolicy.from_dict({"users": "a, b"}).users == ("a", "b")
    assert RoomPolicy.from_dict({"users": ["a", "", "b"]}).users == ("a", "b")


def test_policy_from_layers_order_and_none_skip():
    merged = policy_from_layers(
        {"response": "always", "access": "everyone"},
        None,
        {"access": "allowlist"},
        RoomPolicy(memory="shared"),
    )
    assert (merged.response, merged.access, merged.memory) == ("always", "allowlist", "shared")


def test_yaml_bare_off_is_the_off_mode():
    """YAML 1.1 parses bare off/on/yes/no as booleans, so an unquoted
    ``response: off`` arrives as False. It must still mean the silent-observer
    mode, never fall through to the mention default."""
    assert yaml.safe_load("off") is False  # the premise itself
    assert RoomPolicy.from_dict({"response": False}).response == "off"
    assert RoomPolicy.from_dict({"response": yaml.safe_load("no")}).response == "off"
    assert RoomPolicy.from_dict({"response": "off"}).response == "off"  # quoted spelling unchanged
    assert RoomPolicy.from_dict({"alerts": False}).alerts == "off"
    assert RoomPolicy.from_dict({"alerts": yaml.safe_load("no")}).alerts == "off"


def test_ambiguous_enum_booleans_are_rejected_not_guessed():
    """True has no mode to name: on/yes must be quoted always/mention/… instead
    of being guessed. Fields without an off mode reject any boolean."""
    with pytest.raises(ValueError, match="response"):
        RoomPolicy.from_dict({"response": True})
    with pytest.raises(ValueError, match="alerts"):
        RoomPolicy.from_dict({"alerts": True})
    with pytest.raises(ValueError, match="access"):
        RoomPolicy.from_dict({"access": False})  # access has no off mode
    with pytest.raises(ValueError, match="memory"):
        RoomPolicy.from_dict({"memory": yaml.safe_load("yes")})


def test_bare_off_survives_policy_layer_merging():
    """A defaults layer arriving as YAML booleans must still silence the merge,
    and a later explicit string layer must still win over it."""
    merged = policy_from_layers({"response": False, "alerts": yaml.safe_load("no")},
                                {"access": "owner"})
    assert (merged.response, merged.alerts, merged.access) == ("off", "off", "owner")
    merged = policy_from_layers({"response": False}, {"response": "always"})
    assert merged.response == "always"


def test_mark_read_field_defaults_validation_and_backward_compat(tmp_path):
    """mark_read is an opt-in boolean like collect: default off, strict bool
    parsing, carried on every new write — while a stored entry written before
    the field still loads untouched."""
    assert RoomPolicy().mark_read is False
    assert "mark_read" not in {"response": "off"}  # absent means default, never a parse error
    assert RoomPolicy.from_dict({"mark_read": True}).mark_read is True
    assert RoomPolicy.from_dict({"mark_read": yaml.safe_load("on")}).mark_read is True
    assert RoomPolicy.from_dict({"mark_read": "false"}).mark_read is False
    with pytest.raises(ValueError, match="mark_read"):
        RoomPolicy.from_dict({"mark_read": "maybe"})
    assert RoomPolicy.from_dict(RoomPolicy(mark_read=True).to_dict()) == RoomPolicy(mark_read=True)
    # layering: a partial policy overrides only its own field
    assert policy_from_layers({"mark_read": True}, {"collect": True}).mark_read is True
    assert policy_from_layers({"mark_read": True}, {"mark_read": False}).mark_read is False
    # backward compatibility: a stored file written before the field loads, and
    # the next write carries it
    directory = tmp_path / "beeper-bot"
    directory.mkdir()
    old_entry = {"response": "mention", "access": "everyone", "users": [],
                 "leave_without_owner": False, "toolsets": None, "memory": "user",
                 "disabled": False, "alerts": "off", "collect": False}
    (directory / "state.json").write_text(json.dumps(
        {"version": 1, "rooms": {"acc": {"!r:s": old_entry}}}, ensure_ascii=False))
    store = RoomStore(directory)
    assert store.rooms("acc") == ["!r:s"]  # the old shape still loads …
    # … interpreted in place: missing later-added keys fill with the restrictive
    # era defaults and the provenance marker records the interpretation.
    assert store.get("acc", "!r:s")["mark_read"] is False
    assert store.get("acc", "!r:s")["legacy"] is True
    policy = store.set("acc", "!r:s", old_entry)  # a sparse rewrite stores exactly what it is given
    assert policy.mark_read is False
    assert "mark_read" not in store.get("acc", "!r:s")
    store.set("acc", "!r:s", dict(old_entry, mark_read=True))  # a widening write carries it
    assert store.get("acc", "!r:s")["mark_read"] is True


def test_sender_allowed_matrix():
    owner = OWNER
    assert sender_allowed(RoomPolicy(access="everyone"), owner, "@x:e")
    assert sender_allowed(RoomPolicy(access="owner"), owner, OWNER)
    assert not sender_allowed(RoomPolicy(access="owner"), owner, "@x:e")
    assert sender_allowed(RoomPolicy(access="allowlist", users=("@x:e",)), owner, "@x:e")
    assert not sender_allowed(RoomPolicy(access="allowlist", users=()), owner, "@x:e")
    assert sender_allowed(RoomPolicy(access="allowlist"), owner, OWNER)  # owner always eligible
    # an empty or missing sender is never eligible, whatever the mode says
    for mode in ("everyone", "allowlist", "owner"):
        policy = RoomPolicy(access=mode, users=(OWNER,))
        assert not sender_allowed(policy, owner, "")
        assert not sender_allowed(policy, owner, None)


class TestRoomStore:
    def test_set_get_remove_rooms_and_account_isolation(self, tmp_path):
        store = RoomStore(tmp_path / "beeper-bot")
        assert store.rooms("acc") == []
        store.set("acc", "!r1:s", {"response": "always"})
        store.set("acc", "!r2:s", {})
        store.set("other", "!r1:s", {"access": "owner"})
        assert store.rooms("acc") == ["!r1:s", "!r2:s"]  # same room id, other account, isolated
        assert store.get("acc", "!r1:s")["response"] == "always"
        assert store.get("other", "!r1:s")["access"] == "owner"
        assert store.get("acc", "!nope:s") is None
        assert store.remove("acc", "!r1:s") is True
        assert store.remove("acc", "!r1:s") is False
        assert store.rooms("acc") == ["!r2:s"]

    def test_persists_across_instances_and_reload(self, tmp_path):
        directory = tmp_path / "beeper-bot"
        RoomStore(directory).set("acc", "!r:s", {"access": "allowlist", "users": ["@a:e"]})
        reloaded = RoomStore(directory)
        # sparse stores EXACTLY what was given: untouched axes stay on earlier layers
        assert reloaded.get("acc", "!r:s") == {"access": "allowlist", "users": ["@a:e"]}
        assert policy_from_layers(reloaded.get("acc", "!r:s")) == \
            RoomPolicy(access="allowlist", users=("@a:e",))
        reloaded.remove("acc", "!r:s")
        assert RoomStore(directory).rooms("acc") == []

    def test_state_file_permissions_and_valid_json(self, tmp_path):
        directory = tmp_path / "beeper-bot"
        RoomStore(directory).set("acc", "!r:s", {})
        state = directory / "state.json"
        assert oct(state.stat().st_mode)[-3:] == "600"
        assert oct(directory.stat().st_mode)[-3:] == "700"
        raw = json.loads(state.read_text())
        assert raw["version"] == 2 and "!r:s" in raw["rooms"]["acc"]
        assert not (directory / "state.json.tmp").exists()  # atomic rename consumed the tmp

    def test_any_leave_without_owner(self, tmp_path):
        store = RoomStore(tmp_path / "beeper-bot")
        assert not store.any_leave_without_owner("acc")
        store.set("acc", "!r:s", {"leave_without_owner": True})
        assert store.any_leave_without_owner("acc")
        assert not store.any_leave_without_owner("other")

    def test_tombstoned_room_leaves_the_active_lists(self, tmp_path):
        """The disabled tombstone hides a left room from rooms() and the presence
        activation check, while get() still exposes it for the re-enrollment flow."""
        store = RoomStore(tmp_path / "beeper-bot")
        store.set("acc", "!r:s", {"leave_without_owner": True})
        assert store.rooms("acc") == ["!r:s"] and store.any_leave_without_owner("acc")
        store.set("acc", "!r:s", {"leave_without_owner": True, "disabled": True})
        assert store.rooms("acc") == []
        assert not store.any_leave_without_owner("acc")
        assert store.get("acc", "!r:s")["disabled"] is True


def test_layer_merge_disabled_and_toolsets_tri_state():
    """policy_from_layers honours the tombstone flag and the toolsets tri-state:
    None (unset) never clobbers an earlier layer, an explicit () does."""
    assert policy_from_layers({"toolsets": ["a"]}, RoomPolicy(toolsets=())).toolsets == ()
    merged = policy_from_layers(RoomPolicy(disabled=True), {"access": "owner"})
    assert merged.disabled is True and merged.access == "owner"
    assert policy_from_layers({"toolsets": ["a"]}, {"toolsets": None}).toolsets == ("a",)
    # from_dict roundtrip preserves the tri-state and the flag
    assert RoomPolicy.from_dict(RoomPolicy().to_dict()).toolsets is None
    assert RoomPolicy.from_dict({"toolsets": []}).toolsets == ()
    assert RoomPolicy.from_dict({"disabled": "yes"}).disabled is True


def test_observation_defaults_and_roundtrip():
    policy = RoomPolicy()
    assert policy.alerts == "off" and policy.collect is False  # secure, opt-in defaults
    assert RoomPolicy.from_dict(policy.to_dict()) == policy
    full = RoomPolicy.from_dict({"response": "off", "alerts": "all", "collect": True})
    assert (full.response, full.alerts, full.collect) == ("off", "all", True)
    assert RoomPolicy.from_dict(full.to_dict()) == full


def test_collect_is_a_strict_boolean():
    assert RoomPolicy.from_dict({"collect": "yes"}).collect is True
    with pytest.raises(ValueError):
        RoomPolicy.from_dict({"collect": "maybe"})


def test_layer_merge_alerts_and_collect():
    # a RoomPolicy layer only overrides what departs from its defaults, like every field
    assert policy_from_layers({"alerts": "all", "collect": True},
                              RoomPolicy(collect=False)).collect is True
    merged = policy_from_layers({"collect": True}, RoomPolicy(alerts="all"))
    assert (merged.alerts, merged.collect) == ("all", True)
    # response=off rides the same layering
    assert policy_from_layers({"response": "off"}).response == "off"
    assert policy_from_layers({"response": "off"}, RoomPolicy(response="mention")).response == "off"


def test_legacy_entries_without_alerts_collect_still_load(tmp_path):
    """Backward compatibility: a version-1 state file loads and serves its rooms,
    interpreted in place — missing later-added keys fill with the restrictive era
    defaults, the entry carries the ``legacy`` provenance marker, and the next
    write persists the normalized entry at the current file version."""
    directory = tmp_path / "state"
    directory.mkdir()
    legacy = {"response": "mention", "access": "everyone", "users": [],
              "leave_without_owner": False, "toolsets": None, "memory": "user"}
    (directory / "state.json").write_text(json.dumps(
        {"version": 1, "rooms": {"acc": {"!r:s": legacy}}}), encoding="utf-8")
    store = RoomStore(directory)
    assert store.rooms("acc") == ["!r:s"]
    policy = policy_from_layers(store.get("acc", "!r:s"))
    assert policy.alerts == "off" and policy.collect is False and policy.response == "mention"
    assert store.get("acc", "!r:s")["legacy"] is True  # the marker survives the rewrite
    store.set("acc", "!r:s", store.get("acc", "!r:s"))  # a rewrite persists the normalized entry
    assert store.get("acc", "!r:s") == {**legacy, "disabled": False, "alerts": "off",
                                        "collect": False, "mark_read": False, "legacy": True}
    assert json.loads((directory / "state.json").read_text())["version"] == 2
    store.set("acc", "!r:s", dict(legacy, alerts="all"))  # a widening write carries its key
    assert store.get("acc", "!r:s")["alerts"] == "all"


@pytest.mark.parametrize("version,level", [(1, "urgent"), (2, "important"), (2, None)])
def test_saved_alert_modes_on_upgrade(tmp_path, caplog, version, level):
    entry = {"alerts": level, "access": "owner"}
    data = {"version": version, "rooms": {"account": {"room": entry}}}
    (tmp_path / "state.json").write_text(json.dumps(data))
    store = RoomStore(tmp_path)
    assert caplog.text.count("retired_alert_mode") == int(level is not None)
    caplog.clear()
    for _ in range(2):
        policy = policy_from_layers({"alerts": "all"}, store.get("account", "room"))
        assert policy.alerts == ("off" if level else "all")
        assert policy.access == "owner"
    assert "retired_alert_mode" not in caplog.text


def test_new_settings_must_choose_a_version_1_value():
    """Without one, rooms saved by version 1 would silently follow the current config."""
    source = Path(rooms.__file__).read_text(encoding="utf-8")
    changed = source.replace("    def to_dict(", "    quiet: bool = False\n\n    def to_dict(", 1)
    assert changed != source
    with pytest.raises(KeyError, match="v1"):
        exec(compile(changed, "rooms.py", "exec"), {"__name__": rooms.__name__})
