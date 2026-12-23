"""Persist alert IDs, report keys, pending periods and recovery checkpoints.

Only period bounds are saved for retries so each attempt checks current permissions."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from .rooms import atomic_write_text

log = logging.getLogger(__name__)

MAX_ALERT_IDS = 500
MAX_REPORT_KEYS = 100


def _checkpoint(value: Any) -> Optional[dict]:
    """ONE codec for a persisted recovery checkpoint — the loader AND every
    accessor run through it, so a checkpoint reads back exactly what was
    written across process restarts: the opaque tail cursor, the original
    watermark floor, the durable head bound AND the head walk's resume
    positions (chain position, frozen top, above-top resume) all survive the
    file roundtrip. Legacy shapes normalize: a bare timestamp string becomes
    a watermark-only checkpoint; missing keys become None. An all-empty
    checkpoint normalizes to ``None`` (no position)."""
    if value is None:
        return None
    if isinstance(value, str):
        return {"cursor": None, "watermark": value or None,
                "head_stop": None, "head_cursor": None,
                "head_top": None, "head_top_cursor": None}
    if isinstance(value, dict):
        out = {key: (str(value[key]) if value.get(key) is not None else None)
               for key in ("cursor", "watermark", "head_stop", "head_cursor",
                           "head_top", "head_top_cursor")}
        return out if any(out.values()) else None
    return None


def _pending(value: Any) -> dict:
    """ONE codec for the persisted pending-period map: ``{period key:
    {"label": str, "since": ISO, "until": ISO}}``. Keys and bounds survive the
    file roundtrip exactly as written; an entry missing any of the three strings
    is dropped (a half-restored period cannot rebuild its header), and the map
    itself never raises — a pending period is derived bookkeeping, the report
    regenerates from the collection if it is lost."""
    if not isinstance(value, dict):
        return {}
    out: dict = {}
    for key, entry in value.items():
        if not isinstance(entry, dict):
            continue
        label, since, until = entry.get("label"), entry.get("since"), entry.get("until")
        if isinstance(label, str) and isinstance(since, str) and isinstance(until, str):
            out[str(key)] = {"label": label, "since": since, "until": until}
    return out


def _default_entry() -> dict:
    """The empty per-account bookkeeping shape — one factory so every default
    literal carries the same four sections."""
    return {"alerted": [], "reports": [], "recovery": {}, "pending": {}}


class AuxState:
    """``aux-state.json`` under the beeper-bot state directory."""

    VERSION = 1

    def __init__(self, directory):
        self._dir = Path(directory)
        self._path = self._dir / "aux-state.json"
        self._data: dict = self._load()


    def _load(self) -> dict:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict) or raw.get("version") != self.VERSION:
            raise ValueError("aux-state.json must be a version-1 object")
        accounts = raw.get("accounts")
        if not isinstance(accounts, dict):
            raise ValueError("aux-state 'accounts' must be a mapping")
        clean: dict = {}
        for account, entry in accounts.items():
            if not isinstance(entry, dict):
                raise ValueError(f"aux-state accounts[{account!r}] must be a mapping")
            alerted = entry.get("alerted") or []
            reports = entry.get("reports") or []
            recovery = entry.get("recovery") or {}
            pending = entry.get("pending") or {}
            if not isinstance(alerted, list) or not isinstance(reports, list):
                raise ValueError(f"aux-state accounts[{account!r}] lists must be lists")
            if not isinstance(recovery, dict):
                raise ValueError(f"aux-state accounts[{account!r}] recovery must be a mapping")
            if not isinstance(pending, dict):
                raise ValueError(f"aux-state accounts[{account!r}] pending must be a mapping")
            clean_recovery: dict = {}
            for r, value in recovery.items():
                checkpoint = _checkpoint(value)
                if checkpoint is not None:
                    clean_recovery[str(r)] = checkpoint
            clean[str(account)] = {
                "alerted": [str(x) for x in alerted],
                "reports": [str(x) for x in reports],
                "recovery": clean_recovery,
                "pending": _pending(pending),
            }
        return clean

    def _commit(self, account: str, key: str, value: list) -> None:
        """Transactional bounded update: snapshot, replace, write, roll back on IO
        failure — the same contract as :meth:`rooms.RoomStore.set`."""
        account = str(account)
        snapshot = {a: dict(e) for a, e in self._data.items()}
        entry = snapshot.setdefault(account, _default_entry())
        limit = MAX_ALERT_IDS if key == "alerted" else MAX_REPORT_KEYS
        updated = list(value)[-limit:]
        snapshot[account] = dict(entry, **{key: updated})
        previous = self._data
        self._data = snapshot
        try:
            self._save()
        except OSError:
            self._data = previous
            raise

    def _save(self) -> None:
        payload = json.dumps({"version": self.VERSION, "accounts": self._data},
                             ensure_ascii=False, indent=1)
        atomic_write_text(self._path, payload)


    def _entry(self, account: str) -> dict:
        return self._data.get(str(account)) or _default_entry()

    def alerted(self, account: str, message_id: str) -> bool:
        return str(message_id) in self._entry(account)["alerted"]

    def mark_alerted(self, account: str, message_id: str) -> None:
        entry = self._entry(account)
        alerted = entry["alerted"]
        if str(message_id) in alerted:
            return
        self._commit(account, "alerted", alerted + [str(message_id)])

    def reported(self, account: str, key: str) -> bool:
        return str(key) in self._entry(account)["reports"]

    def mark_reported(self, account: str, key: str) -> None:
        entry = self._entry(account)
        reports = entry["reports"]
        if str(key) in reports:
            return
        self._commit(account, "reports", reports + [str(key)])


    def pending_reports(self, account: str) -> dict:
        """The account's persisted pending periods, ``{period key: {"label",
        "since", "until"}}`` (ISO bounds, never message bodies) — the keys a
        restart must retry. An empty mapping means nothing is outstanding."""
        return dict(self._entry(account).get("pending") or {})

    def set_pending_report(self, account: str, key: str, label: str,
                           since: str, until: str) -> None:
        """Record one transiently failed period under its ORIGINAL key (a
        retry restores the same period, never a recomputed date's). Bounded
        like the report keys; transactional like the rest of this store."""
        account, key = str(account), str(key)
        snapshot = {a: dict(e) for a, e in self._data.items()}
        entry = dict(snapshot.get(account) or _default_entry())
        pending = _pending(dict(entry.get("pending") or {}))
        pending[key] = {"label": str(label), "since": str(since), "until": str(until)}
        entry["pending"] = dict(list(pending.items())[-MAX_REPORT_KEYS:])
        snapshot[account] = entry
        previous = self._data
        self._data = snapshot
        try:
            self._save()
        except OSError:
            self._data = previous
            raise

    def clear_pending_report(self, account: str, key: str) -> None:
        """Drop one period from the pending map (delivered, empty or terminal).
        A no-op when the key is not pending."""
        account, key = str(account), str(key)
        pending = self._entry(account).get("pending") or {}
        if key not in pending:
            return
        snapshot = {a: dict(e) for a, e in self._data.items()}
        entry = dict(snapshot.get(account) or _default_entry())
        remaining = _pending(dict(entry.get("pending") or {}))
        remaining.pop(key, None)
        entry["pending"] = remaining
        snapshot[account] = entry
        previous = self._data
        self._data = snapshot
        try:
            self._save()
        except OSError:
            self._data = previous
            raise


    def recovery(self, account: str, room: str) -> Optional[dict]:
        """Return the stored checkpoint using the same decoder as a cold start."""
        value = (self._entry(account).get("recovery") or {}).get(str(room))
        return _checkpoint(value)

    def set_recovery(self, account: str, room: str,
                     value: Optional[dict]) -> None:
        """Record (or clear, with ``None``) one room's recovery checkpoint
        through the shared codec. Bounded by the collected-room count in
        practice; a completed recovery clears it. Transactional like the rest
        of this store."""
        account, room = str(account), str(room)
        snapshot = {a: dict(e) for a, e in self._data.items()}
        entry = dict(snapshot.get(account) or _default_entry())
        recovery = dict(entry.get("recovery") or {})
        normalized = _checkpoint(value)
        if normalized is None:
            recovery.pop(room, None)
        else:
            recovery[room] = normalized
        entry["recovery"] = recovery
        snapshot[account] = entry
        previous = self._data
        self._data = snapshot
        try:
            self._save()
        except OSError:
            self._data = previous
            raise
