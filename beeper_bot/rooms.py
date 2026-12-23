"""Merge room policies and persist explicit overrides separately from configuration."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

RESPONSE_MODES = ("always", "mention", "off")
ACCESS_MODES = ("everyone", "allowlist", "owner")
MEMORY_MODES = ("shared", "user")
ALERT_MODES = ("off", "all")

# Provenance/structural keys layered ON TOP of the policy fields (never policy
# axes themselves): ``enrolled`` marks a dynamically enrolled room (the only
# stored fact that makes an UNCONFIGURED room known), ``disabled`` is the leave
# tombstone, ``legacy`` marks a version-1 entry interpreted in place,
# ``user_adds``/``user_removes`` are the per-user command deltas merged onto the
# configured allowlist, and ``cap`` is a converted legacy entry's PERSISTENT
# permission ceiling (access/users/toolsets): intersected on every read, so a
# later config tightening still reaches the room while the legacy restriction
# survives; a command that changes an axis lifts that axis from the cap.
# Stored entries are SPARSE by design: a command persists only the keys it
# changed. Loading accepts any subset and validates values.
_STRUCTURAL = ("enrolled", "legacy", "user_adds", "user_removes", "cap")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def ensure_private_dir(directory: Path) -> None:
    """0700 directory; tightens one created earlier under a looser umask."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str) -> None:
    """Write *text* to *path* transactionally: a unique 0600 temp file in the same
    directory, fsync, atomic ``os.replace``, then fsync the directory. On IO failure
    the temp file is removed and the exception propagates, so previous on-disk data
    survives. Shared by every beeper-bot store (room state, aux state, collection)."""
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + "-", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.chmod(0o600)
        os.replace(tmp, path)
        # Rename is the commit point. Never restore stale in-memory permissions
        # after a successful replace, even if the durability sync fails.
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            log.warning("beeper_bot: code=directory_sync_failed error=%s", type(exc).__name__)
    except OSError as exc:
        log.warning("beeper_bot: code=state_unwritable error=%s", type(exc).__name__)
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _bool(value: Any, field: str) -> bool:
    """Strict boolean option: a bool or a recognised yes/no string. Anything else is
    unknown and rejected rather than guessed."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    raise ValueError(f"{field} must be a boolean, got {type(value).__name__}")


def _id_tuple(value: Any, field: str) -> tuple:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",") if v.strip()]
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be a list or comma-separated string")
    return tuple(str(v) for v in value if str(v).strip())


def _enum(value: Any, key: str, modes: tuple) -> str:
    """Validate one enum field. YAML 1.1 parses bare off/on/yes/no as booleans,
    so an unquoted ``response: off`` arrives as False: False is honoured as the
    "off" mode when the enum has one. True has no mode to name and is rejected
    rather than guessed; anything else must be a known mode string."""
    if isinstance(value, bool):
        if not value and "off" in modes:
            return "off"
        hint = ' (quote "off" for the off mode)' if "off" in modes else ""
        raise ValueError(f"{key}: boolean {value!r} is ambiguous; use one of {modes}{hint}")
    text = str(value).strip().lower()
    if key == "alerts" and text in ("important", "urgent"):
        # Old profiles must never start forwarding every message on upgrade.
        log.warning("BeeperBot: code=retired_alert_mode mode=%s using=off", text)
        return "off"
    if text not in modes:
        raise ValueError(f"{key} must be one of {modes}")
    return text


def _setting(default: Any, parse: Callable, *args: Any, v1: Any) -> Any:
    """Declare one room setting: its default, its parser and *v1*, the value for
    version-1 entries that lack it. Choose the restrictive value: those entries
    never inherit the config. A setting that grants permissions also needs a rule
    in the adapter's ``_legacy_strict_overlay`` and ``_apply_legacy_cap``."""
    return field(default=default, metadata={"parse": parse, "args": args, "v1": v1})


@dataclass(frozen=True)
class RoomPolicy:
    """Room permissions and behavior.

    For toolsets, None inherits platform defaults and an empty list disables
    all tools. An explicit list sets the upper bound for dispatch."""

    response: str = _setting("mention", _enum, RESPONSE_MODES, v1="mention")
    access: str = _setting("everyone", _enum, ACCESS_MODES, v1="everyone")
    users: tuple = _setting((), _id_tuple, v1=[])
    leave_without_owner: bool = _setting(False, _bool, v1=False)
    toolsets: Optional[tuple] = _setting(None, _id_tuple, v1=None)
    memory: str = _setting("user", _enum, MEMORY_MODES, v1="user")
    disabled: bool = _setting(False, _bool, v1=False)
    alerts: str = _setting("off", _enum, ALERT_MODES, v1="off")
    collect: bool = _setting(False, _bool, v1=False)
    mark_read: bool = _setting(False, _bool, v1=False)

    def to_dict(self) -> dict:
        values = {f.name: getattr(self, f.name) for f in fields(self)}
        return {k: list(v) if isinstance(v, tuple) else v for k, v in values.items()}

    @classmethod
    def from_dict(cls, data: dict) -> "RoomPolicy":
        if not isinstance(data, dict):
            raise ValueError("room policy must be a mapping")
        settings = {f.name: f.metadata for f in fields(cls)}
        unknown = set(data) - set(settings)
        if unknown:
            raise ValueError(f"unknown room policy keys: {sorted(unknown)}")
        return cls(**{name: settings[name]["parse"](value, name, *settings[name]["args"])
                      for name, value in data.items() if value is not None})


_ERA_FILL = {f.name: f.metadata["v1"] for f in fields(RoomPolicy)}
_DEFAULT_POLICY = RoomPolicy().to_dict()


def policy_from_layers(*layers: dict | RoomPolicy | None) -> RoomPolicy:
    """Merge policy layers left-to-right; later layers win. ``None`` fields are skipped.

    A ``RoomPolicy`` layer only overrides the fields it actually departs from the
    defaults, so a partial policy (e.g. ``RoomPolicy(memory="shared")``) does not
    clobber earlier layers with default values; plain dict layers apply every
    policy key they carry. Structural metadata is excluded by _STRUCTURAL.
    """
    merged: dict = {}
    for layer in layers:
        if layer is None:
            continue
        if isinstance(layer, RoomPolicy):
            data = {k: v for k, v in layer.to_dict().items() if v != _DEFAULT_POLICY[k]}
        else:
            data = dict(layer)
        merged.update({k: v for k, v in data.items()
                       if v is not None and k not in _STRUCTURAL})
    return RoomPolicy.from_dict(merged)


def validate_entry(entry: dict) -> None:
    """Validate one stored entry: policy axes through :meth:`RoomPolicy.from_dict`
    (unknown keys among the policy fields raise) and the structural keys by type.
    Shared by load and write so a corrupt entry never reaches the runtime view."""
    if not isinstance(entry, dict):
        raise ValueError("room entry must be a mapping")
    RoomPolicy.from_dict({k: v for k, v in entry.items() if k not in _STRUCTURAL})
    for key in ("enrolled", "legacy"):
        if key in entry:
            _bool(entry[key], key)
    for key in ("user_adds", "user_removes"):
        if key in entry:
            _id_tuple(entry[key], key)
    if "cap" in entry:
        cap = entry["cap"]
        if not isinstance(cap, dict):
            raise ValueError("cap must be a mapping")
        unknown = set(cap) - {"access", "users", "toolsets"}
        if unknown:
            raise ValueError(f"unknown room policy keys: {sorted(unknown)}")
        RoomPolicy.from_dict(cap)  # validates the ceiling's own values


def is_registered(stored: Optional[dict], *, configured: bool, invalid: bool = False) -> bool:
    """A command override alone cannot keep a removed room registered."""
    entry = stored or {}
    return not invalid and not entry.get("disabled") and (configured or bool(entry.get("enrolled")))


def sender_allowed(policy: RoomPolicy, owner: str, sender: str) -> bool:
    """Access gate. The owner is always eligible, whatever the mode says. An empty or
    missing sender is never eligible, not even under ``access: everyone``."""
    if not sender:
        return False
    if policy.access == "everyone":
        return True
    if owner and sender == owner:
        return True
    if policy.access == "allowlist":
        return sender in policy.users
    return False  # access == "owner": only the owner reached here


class RoomStore:
    """Persistent per-room state under ``<hermes_home>/beeper-bot/state.json``.

    Version 1 entries retain legacy restrictions until converted on write.
    Version 2 stores command deltas and provenance. Restore the matching
    state backup before downgrading."""

    VERSION = 2

    def __init__(self, directory):
        self._dir = Path(directory)
        self._path = self._dir / "state.json"
        self._rooms: dict = self._load()


    def _load(self) -> dict:
        """Load and validate stored state. A missing file on first run is normal;
        anything unreadable or corrupt raises (ValueError/OSError) and leaves the
        original file untouched instead of silently granting permissive defaults."""
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("state file must contain a JSON object")
        version = raw.get("version")
        if version not in (1, 2):
            raise ValueError(f"unsupported state version: {version!r}")
        legacy_file = version == 1
        rooms = raw.get("rooms")
        if rooms is None:
            rooms = {}
        if not isinstance(rooms, dict):
            raise ValueError("state 'rooms' must be a mapping")
        clean: dict = {}
        for account, entries in rooms.items():
            account = str(account)
            if not isinstance(entries, dict):
                raise ValueError(f"rooms[{account!r}] must be a mapping")
            room_entries: dict = {}
            for room, entry in entries.items():
                room = str(room)
                if not isinstance(entry, dict):
                    raise ValueError(f"room entry {account}/{room} must be a mapping")
                if entry.get("alerts") is not None:
                    entry["alerts"] = _enum(entry["alerts"], "alerts", ALERT_MODES)
                validate_entry(entry)
                if legacy_file:
                    entry = {**_ERA_FILL, **entry, "legacy": True}
                room_entries[room] = dict(entry)
            if room_entries:
                clean[account] = room_entries
        return clean

    def _save(self) -> None:
        """Write state transactionally via :func:`atomic_write_text` (the shared
        store discipline); on IO failure previous on-disk data survives."""
        payload = json.dumps({"version": self.VERSION, "rooms": self._rooms},
                             ensure_ascii=False, indent=1)
        atomic_write_text(self._path, payload)


    def get(self, account: str, room: str) -> dict | None:
        entry = (self._rooms.get(str(account)) or {}).get(str(room))
        return dict(entry) if entry is not None else None

    def rooms(self, account: str) -> list:
        """Active (non-tombstoned) room ids for one account, sorted."""
        entries = self._rooms.get(str(account)) or {}
        return sorted(room for room, entry in entries.items() if not entry.get("disabled"))

    def set(self, account: str, room: str, entry: dict) -> RoomPolicy:
        """Save only explicit overrides so untouched settings keep following the config."""
        validate_entry(entry)
        account, room = str(account), str(room)
        snapshot = {acct: dict(entries) for acct, entries in self._rooms.items()}
        snapshot.setdefault(account, {})[room] = dict(entry)
        previous = self._rooms
        self._rooms = snapshot
        try:
            self._save()
        except OSError:
            self._rooms = previous
            raise
        return policy_from_layers(entry)

    def remove(self, account: str, room: str) -> bool:
        """Remove one room entry transactionally, like :meth:`set`."""
        account, room = str(account), str(room)
        if room not in (self._rooms.get(account) or {}):
            return False
        snapshot = {acct: dict(entries) for acct, entries in self._rooms.items()}
        del snapshot[account][room]
        if not snapshot[account]:
            del snapshot[account]
        previous = self._rooms
        self._rooms = snapshot
        try:
            self._save()
        except OSError:
            self._rooms = previous
            raise
        return True

    def any_leave_without_owner(self, account: str) -> bool:
        return any(bool(entry.get("leave_without_owner", False))
                   for entry in (self._rooms.get(str(account)) or {}).values()
                   if not entry.get("disabled"))
