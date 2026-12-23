"""Filter inbound messages and select reactions. Room access is checked by the adapter."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_MENTION_PREFIX = re.compile(r"^(?:\s*@\S+)+")


@dataclass(frozen=True)
class PolicyConfig:
    account_id: str = ""  # exact Beeper accountID this gateway serves; "" matches any
    self_ids: frozenset = frozenset()
    bot_names: tuple = ()
    stale_seconds: float = 300
    allowed_chats: frozenset = frozenset()
    require_mention: bool = True
    mention_patterns: tuple = ()  # compiled re.Pattern objects


@dataclass(frozen=True)
class Decision:
    dispatch: bool
    code: str


_DISPATCH = Decision(True, "dispatch")


def _drop(code: str) -> Decision:
    return Decision(False, code)


def parse_ts(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def strip_mention_prefix(text: str) -> str:
    return _MENTION_PREFIX.sub("", text, count=1).strip()


def is_addressed(msg: dict[str, Any], cfg: PolicyConfig, linked_is_sender: bool | None) -> bool:
    mentions = msg.get("mentions")
    text = msg.get("text") or ""
    if isinstance(mentions, list) and mentions:
        if set(mentions) & set(cfg.self_ids):
            return True
    else:  # null or empty: Beeper does not always populate mentions for every bridged network
        if any("@" + n in text for n in cfg.bot_names if n):
            return True
    if msg.get("linkedMessageID") and linked_is_sender is True:
        return True
    return any(p.search(text) for p in cfg.mention_patterns)


def has_content(msg: dict) -> bool:
    media = msg.get("attachments")
    if isinstance(media, list) and any(isinstance(item, dict) and item for item in media):
        return True
    text = msg.get("text")
    return str(msg.get("type", "")).lower() == "text" and isinstance(text, str) and bool(text.strip())


def decide(
    msg: dict[str, Any],
    chat_type: str,
    cfg: PolicyConfig,
    now: datetime,
    linked_is_sender: bool | None = None,
    is_duplicate: Callable[[str], bool] = lambda _id: False,
) -> Decision:
    """`chat_type` is "single" for DMs, anything else is a group."""
    if cfg.account_id and str(msg.get("accountID", "")) != cfg.account_id:
        return _drop("drop_other_account")
    if msg.get("isSender") is True or msg.get("senderID") in cfg.self_ids:
        return _drop("drop_self")
    if not has_content(msg):
        return _drop("drop_non_text")
    ts = parse_ts(msg.get("timestamp"))
    if ts is None or (now - ts).total_seconds() > cfg.stale_seconds:
        return _drop("drop_stale")
    if is_duplicate(str(msg.get("id", ""))):
        return _drop("drop_duplicate")
    if chat_type != "single":
        if msg.get("chatID") not in cfg.allowed_chats:
            return _drop("drop_group_not_allowed")
    if cfg.require_mention and msg.get("chatID") in cfg.allowed_chats and not is_addressed(msg, cfg, linked_is_sender):
        return _drop("drop_not_addressed")
    return _DISPATCH


# Reaction picked for the user's message after the bot replies. The six keys are
# the COMPATIBILITY FALLBACK palette (and the prompt's default guidance); a chat
# whose capabilities advertise their own reaction keys replaces the palette for
# that chat entirely (see reaction_support). Content heuristics match user text
# in any language; first matching rule wins, None means "no reaction".
ACK_REACTION = "✅"
_REACTION_RULES: tuple = (
    ("❤️", re.compile(r"고마|감사|사랑|최고|땡큐|thank|thanks|love", re.I)),
    ("😢", re.compile(r"[ㅠㅜ]{2,}|슬프|슬퍼|힘들|아파|속상|우울|sad|tired|hurt|upset", re.I)),
    ("😆", re.compile(r"[ㅋㅎ]{2,}|웃기|웃겨|재밌|재미있|lol|lmao|funny|haha", re.I)),
    ("😮", re.compile(r"헐|대박|진짜\?|정말\?|놀라|!{2,}|와+[!~]|wow|omg|surpris", re.I)),
)


def pick_reaction(text: str) -> str | None:
    for emoji, pattern in _REACTION_RULES:
        if pattern.search(text or ""):
            return emoji
    return None


# The bot may pick the reaction itself by ending a reply with ``[[react:EMOJI]]``.
ALLOWED_REACTIONS = ("❤️", "👍", "✅", "😆", "😮", "😢")
_MARKER = re.compile(r"[ \t]*\[\[react:\s*([^\]]*?)\s*\]\][ \t]*")


def _vs16_free(key: str) -> str:
    """Comparison key with variation selectors removed: ❤ and ❤️ are one key."""
    return key.replace("\ufe0f", "")


_FALLBACK_REACTIONS = {_vs16_free(k): k for k in ALLOWED_REACTIONS}


def reaction_support(chat) -> dict:
    """Map keys without VS16 to the first advertised spelling for the wire.

    An explicit list replaces the fallback palette, even when empty.
    Disabled reactions take precedence over any advertised keys."""
    caps = chat.get("capabilities") if isinstance(chat, dict) else None
    if caps is None:
        return dict(_FALLBACK_REACTIONS)
    if caps is False:
        return {}
    if not isinstance(caps, dict):
        return dict(_FALLBACK_REACTIONS)
    if caps.get("reaction") is False:
        return {}  # the network itself reports reactions unsupported
    if "allowedReactions" not in caps:
        return dict(_FALLBACK_REACTIONS)
    raw = caps["allowedReactions"]
    if raw is False:
        return {}
    if not isinstance(raw, list):
        return dict(_FALLBACK_REACTIONS)
    out: dict = {}
    for entry in raw:
        if isinstance(entry, str):
            key = entry.strip()
            if key:
                out.setdefault(_vs16_free(key), key)  # the first advertised spelling wins
    return out


def pick_reaction_key(text: str, allowed: dict) -> str | None:
    """The keyword-picked reaction for *text* within one chat's sendable map:
    the exact advertised spelling for the palette key the content heuristics
    picked, or None when that key is not advertised (never substituted, never
    sent under a different spelling)."""
    emoji = pick_reaction(text)
    if emoji is None:
        return None
    return allowed.get(_vs16_free(emoji))


def extract_reaction_marker(content: str, allowed: dict | None = None) -> tuple[str, str | None, bool]:
    """Strip every reaction marker; return ``(clean text, last valid advertised
    key or None, whether ANY marker was present)``.

    A present-but-unadvertised marker yields ``None`` WITH ``True``: callers
    suppress their keyword fallback for the targeted entry instead of silently
    substituting — the deliberate drop stays dropped. *allowed* is one chat's
    sendable map (:func:`reaction_support`); ``None`` uses the six-key fallback
    palette — the compatibility surface for callers without chat context."""
    table = _FALLBACK_REACTIONS if allowed is None else allowed
    markers = _MARKER.findall(content or "")
    found = [_vs16_free(m) for m in markers]
    valid = [table[k] for k in found if k in table]
    return _MARKER.sub(" ", content or "").strip(), (valid[-1] if valid else None), bool(markers)
