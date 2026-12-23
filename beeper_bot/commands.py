"""Parse /bot commands independently of the reply language. The adapter handles delivery."""

from __future__ import annotations

from typing import Optional

from .rooms import ACCESS_MODES, ALERT_MODES, MEMORY_MODES, RESPONSE_MODES, RoomPolicy
from .i18n import DEFAULT_LANGUAGE, catalog

PREFIX = "/bot"


def is_command(text) -> bool:
    stripped = (text or "").lstrip()
    return stripped == PREFIX or (stripped.startswith(PREFIX) and stripped[len(PREFIX):len(PREFIX) + 1].isspace())


def parse(text) -> Optional[tuple]:
    """Return ``(name, arg)`` for a ``/bot …`` message, else ``None``."""
    if not is_command(text):
        return None
    body = (text or "").lstrip()[len(PREFIX):].strip()
    parts = body.split(None, 1)
    name = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    return name, arg


def resolve_member(arg: str, participants: list, lang: str = DEFAULT_LANGUAGE) -> tuple:
    """Map an argument to one participant id.

    Accepts an exact sender id (with or without a leading ``@``), a display name that
    matches exactly one participant, or a raw matrix-style id. A matched id is always
    returned in its canonical roster spelling; a roster-less raw id keeps its written
    spelling (the leading ``@`` included — senders carry it, so stripping it would
    store an id no sender ever matches). Returns ``(id, None)`` or ``(None, error)``.
    """
    raw = (arg or "").strip()
    bare = raw.lstrip("@")
    ids = [str(p.get("id")) for p in participants if p.get("id")]
    if raw in ids:
        return raw, None
    canonical = {}
    for room_id in ids:
        canonical.setdefault(room_id.lstrip("@"), room_id)
    if bare in canonical:
        return canonical[bare], None
    hits = [p for p in participants
            if bare and bare in [n for n in (p.get("fullName"), p.get("nickname")) if n]]
    if len(hits) == 1:
        return str(hits[0].get("id")), None
    _ = catalog(lang).gettext
    if len(hits) > 1:
        return None, _("That name matches several participants — use the exact user id.")
    if ":" in bare:
        return raw, None  # a plausible raw id the roster does not expose: keep the
                          # leading @ — senders carry it and the allowlist compares
                          # exact ids, so a stripped @ would match nobody forever
    return None, _("No participant found for '{raw}'. Use the exact user id or @name.").format(raw=raw)


def _status(ctx) -> str:
    translations = catalog(ctx.lang)
    _ = translations.gettext
    policy = ctx.policy or RoomPolicy()
    response = {
        "always": _("always"),
        "mention": _("on bot mention or replies to bot messages") if ctx.reply_to_bot else _("on bot mention"),
        "off": _("off (silent observation only)"),
    }[policy.response]
    if policy.access == "allowlist":
        count = len(policy.users)
        access = translations.ngettext(
            "allowlist ({count} user)", "allowlist ({count} users)", count
        ).format(count=count)
    else:
        access = _("everyone") if policy.access == "everyone" else _("owner only")
    memory = _("shared session for all participants") if policy.memory == "shared" else _("per-user sessions")
    tools = _("all (default)") if policy.toolsets is None else (", ".join(policy.toolsets) or _("none"))
    kind = _("group") if ctx.chat_type == "group" else _("DM")
    on, off = _("on"), _("off")
    fields = [
        (_("Response"), response),
        (_("Access"), access),
        (_("Memory"), memory),
        (_("Tools"), tools),
        (_("Alerts"), _("every message") if policy.alerts == "all" else off),
        (_("Collection"), _("on (private local storage)") if policy.collect else off),
        (_("Read receipts"), on if policy.mark_read else off),
        (_("Auto-leave when owner absent"), on if policy.leave_without_owner else off),
        (_("Owner"), ctx.owner or _("(unset)")),
    ]
    return "\n".join([
        _("Room settings ({kind}):").format(kind=kind),
        *[f"- {label}: {value}" for label, value in fields],
        _("Registered rooms: {count}").format(count=len(ctx.known_rooms)),
    ])


def run(name: str, arg: str, ctx) -> str:
    """Execute one parsed command and return the reply text (always non-empty)."""
    _ = catalog(ctx.lang).gettext
    if not name or name == "help":
        return _(
            "/bot status · show this room's settings\n"
            "/bot response always|mention|off · reply mode (on mention/reply | always | observe silently)\n"
            "/bot access everyone|allowlist|owner · who may reach the bot\n"
            "/bot allow <exact user id or unique @name> · add to the allowlist\n"
            "/bot deny <…> · remove from the allowlist\n"
            "/bot alerts off|all · private owner alerts\n"
            "/bot collect on|off · collect this room's messages (private local storage)\n"
            "/bot report · last-24h report of collected data (private channel only)\n"
            "/bot leave · unregister this room"
        )
    if not ctx.known:
        if ctx.chat_type == "group":
            return _(
                "This room is not registered. Add it under rooms, or — with enroll_owner enabled — the "
                "owner mentions the bot here to enroll it."
            )
        return _(
            "This room is not registered. Messages here are served with the owner-only policy; add "
            "it under rooms to keep its settings (ordinary messages never enroll a DM — only a left "
            "one re-enrolls when the owner writes again)."
        )
    if not ctx.is_owner:
        return _("Only the owner can run this command.")
    if name == "status":
        return _status(ctx)
    if name == "leave":
        ctx.remove_room()
        if ctx.enroll_owner:
            if ctx.chat_type == "group":
                return _(
                    "Unregistered this room. The owner can re-enroll it by mentioning the bot again."
                )
            return _(
                "Unregistered this room. The owner can re-enroll it by sending a message."
            )
        if ctx.chat_type == "group":
            return _(
                "Unregistered this room. Adding it under rooms again will NOT bring it back — the "
                "unregistration wins: remove the room's entry from the bot's state file, or enable "
                "enroll_owner, restart, and have the owner mention the bot here."
            )
        return _(
            "Unregistered this chat. Adding it under rooms again will NOT bring it back — the "
            "unregistration wins: remove the chat's entry from the bot's state file, or enable "
            "enroll_owner, restart, and have the owner write here."
        )
    if name in ("response", "access", "memory", "alerts"):
        modes = {"response": RESPONSE_MODES, "access": ACCESS_MODES, "memory": MEMORY_MODES,
                 "alerts": ALERT_MODES}[name]
        value = (arg or "").strip().lower()
        if value not in modes:
            return _("Usage: /bot {name} {modes}").format(name=name, modes="|".join(modes))
        ctx.set_policy(**{name: value})
        return _("Changed: {name} = {value}").format(name=name, value=value)
    if name == "collect":
        value = (arg or "").strip().lower()
        if value not in ("on", "off"):
            return _("Usage: /bot collect on|off")
        ctx.set_policy(collect=value == "on")
        if value == "on":
            return _(
                "Collection is on. Messages from this room are kept in private local storage, and short "
                "gaps are filled from Beeper history."
            )
        return _(
            "Collection is off. Stored messages for this room are deleted and nothing new is kept."
        )
    if name in ("allow", "deny"):
        if not arg:
            return _("Usage: /bot {name} <exact user id or unique @name>").format(name=name)
        uid, error = resolve_member(arg, ctx.participants, ctx.lang)
        if error:
            return error
        # Per-user DELTAS, never a copied list: the adapter merges them onto the
        # configured allowlist, so removing a user from the config later still
        # revokes that user (a stored snapshot would resurrect them).
        ctx.set_policy(**{"user_adds": [uid]} if name == "allow"
                       else {"user_removes": [uid]})
        return (_("Added to the allowlist: {uid}") if name == "allow" else _("Removed from the allowlist: {uid}")).format(uid=uid)
    return _("Unknown command. Use /bot help for the command list.")


class CommandContext:
    """The adapter-built facade :func:`run` operates on (kept Hermes-free for tests)."""

    def __init__(self, *, owner: str, sender: str, account: str, room: str, chat_type: str,
                 policy: RoomPolicy, known: bool, participants: list = (),
                 reply_to_bot: bool = True, known_rooms: list = (),
                 lang: str = DEFAULT_LANGUAGE, enroll_owner: bool = False,
                 set_policy=None, remove_room=None):
        self.owner = owner
        self.sender = sender
        self.account = account
        self.room = room
        self.chat_type = chat_type
        self.policy = policy
        self.known = known
        self.participants = list(participants)
        self.reply_to_bot = reply_to_bot
        self.known_rooms = list(known_rooms)
        self.lang = lang
        self.enroll_owner = bool(enroll_owner)
        self.is_owner = bool(owner) and sender == owner
        self._set_policy = set_policy or (lambda **kw: None)
        self._remove_room = remove_room or (lambda: None)

    def set_policy(self, **kw) -> None:
        self._set_policy(**kw)

    def remove_room(self) -> None:
        self._remove_room()