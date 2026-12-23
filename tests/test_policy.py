import pytest
import re
from datetime import timedelta

from conftest import ACCOUNT, BOT, GROUP, NOW, OTHER_GROUP, iso, make_msg

from beeper_bot.policy import PolicyConfig, decide, extract_reaction_marker, pick_reaction, strip_mention_prefix


def cfg(**kw) -> PolicyConfig:
    base = dict(
        account_id=ACCOUNT,
        self_ids=frozenset({BOT}),
        bot_names=("비퍼",),
        stale_seconds=300,
        allowed_chats=frozenset({GROUP}),
        require_mention=True,
        mention_patterns=(),
    )
    base.update(kw)
    return PolicyConfig(**base)


def gm(**kw):
    kw.setdefault("chatID", GROUP)
    return make_msg(**kw)


def run(msg, chat_type="single", c=None, linked=None, dup=False, now=NOW):
    return decide(msg, chat_type, c or cfg(), now, linked_is_sender=linked, is_duplicate=lambda _id: dup)


def test_other_account_dropped():
    d = run(make_msg(accountID="secondary_x"))
    assert (d.dispatch, d.code) == (False, "drop_other_account")


def test_self_message_dropped_by_flag_and_by_sender_id():
    assert run(make_msg(isSender=True)).code == "drop_self"
    assert run(make_msg(senderID=BOT)).code == "drop_self"


def test_non_text_dropped():
    assert run(make_msg(type="IMAGE")).code == "drop_non_text"
    assert run(make_msg(text="   ")).code == "drop_non_text"
    assert run(make_msg(text=None)).code == "drop_non_text"


def test_type_case_insensitive():
    assert run(make_msg(type="text")).dispatch is True


def test_stale_dropped():
    old = iso(NOW - timedelta(seconds=301))
    assert run(make_msg(timestamp=old)).code == "drop_stale"
    assert run(make_msg(timestamp="garbage")).code == "drop_stale"


def test_stale_exactly_at_limit_is_processed():
    ts = iso(NOW - timedelta(seconds=300))
    assert run(make_msg(timestamp=ts)).dispatch is True


def test_duplicate_dropped():
    assert run(make_msg(), dup=True).code == "drop_duplicate"


def test_rule_order():
    assert run(make_msg(accountID="x", isSender=True)).code == "drop_other_account"
    assert run(make_msg(isSender=True, type="IMAGE")).code == "drop_self"
    assert run(make_msg(type="IMAGE", timestamp="bad"), dup=True).code == "drop_non_text"
    assert run(make_msg(timestamp="bad"), dup=True).code == "drop_stale"


def test_dm_dispatches_without_mention():
    d = run(make_msg())
    assert (d.dispatch, d.code) == (True, "dispatch")


def test_group_not_allowed_dropped():
    d = run(make_msg(chatID=OTHER_GROUP, mentions=[BOT]), "group")
    assert (d.dispatch, d.code) == (False, "drop_group_not_allowed")


def test_group_not_addressed():
    assert run(gm(mentions=[]), "group").code == "drop_not_addressed"
    assert run(gm(mentions=["@someone:x"]), "group").code == "drop_not_addressed"


def test_group_mention_is_addressed():
    assert run(gm(mentions=[BOT], text="@비퍼 안녕"), "group").dispatch is True


def test_group_mentions_null_uses_text_scan():
    assert run(gm(mentions=None, text="@비퍼 안녕"), "group").dispatch is True
    assert run(gm(mentions=[], text="@비퍼 안녕"), "group").dispatch is True
    assert run(gm(mentions=None, text="비퍼야 안녕"), "group").code == "drop_not_addressed"


def test_group_reply_to_bot_is_addressed():
    d = run(gm(mentions=[], linkedMessageID="b1"), "group", linked=True)
    assert d.dispatch is True


def test_group_reply_to_other_not_addressed():
    for linked in (False, None):
        d = run(gm(mentions=[], linkedMessageID="o1"), "group", linked=linked)
        assert d.code == "drop_not_addressed"


def test_group_mention_pattern_is_addressed():
    c = cfg(mention_patterns=(re.compile("^비퍼야", re.I),))
    assert run(gm(text="비퍼야 안녕"), "group", c=c).dispatch is True
    assert run(gm(text="안녕 비퍼야"), "group", c=c).code == "drop_not_addressed"


def test_require_mention_false_dispatches_group():
    assert run(gm(), "group", c=cfg(require_mention=False)).dispatch is True
    # allowlist still applies
    d = run(make_msg(chatID=OTHER_GROUP), "group", c=cfg(require_mention=False))
    assert d.code == "drop_group_not_allowed"


def test_leading_mentions_stripped():
    assert strip_mention_prefix("@비퍼 /new") == "/new"
    assert strip_mention_prefix("@비퍼 @또다른 /status") == "/status"
    assert strip_mention_prefix("안녕 @비퍼") == "안녕 @비퍼"
    assert strip_mention_prefix("@비퍼") == ""


@pytest.mark.parametrize("text,expected", [
    ("고마워 비퍼야", "❤️"), ("사랑해", "❤️"), ("ㅋㅋㅋ 웃기다", "😆"), ("ㅎㅎ", "😆"),
    ("너무 힘들어ㅠㅠ", "😢"), ("헐 대박", "😮"), ("진짜?", "😮"), ("내일 일정 알려줘", None),
    ("고마워ㅠㅠ", "❤️"),
])
def test_pick_reaction(text, expected):
    assert pick_reaction(text) == expected


@pytest.mark.parametrize("content,expected", [
    ("좋아요 [[react:😆]]", ("좋아요", "😆", True)),
    ("좋아요\n[[react: 👍 ]]", ("좋아요", "👍", True)),
    ("고마워요 [[react:❤]]", ("고마워요", "❤️", True)),
    ("[[react:🔥]] 하하", ("하하", None, True)),
    ("그냥 답", ("그냥 답", None, False)),
    ("[[react:👍]]", ("", "👍", True)),
    ("앞 [[react:😮]] 뒤 [[react:😢]]", ("앞 뒤", "😢", True)),
])
def test_extract_reaction_marker(content, expected):
    assert extract_reaction_marker(content) == expected


@pytest.mark.parametrize("text,expected", [
    ("thanks a lot!", "❤️"), ("I love this", "❤️"),
    ("so tired and sad", "😢"), ("my heart hurts", "😢"),
    ("haha that's funny", "😆"), ("lol", "😆"),
    ("wow, omg!", "😮"), ("surprised!!", "😮"),
    ("just chatting", None),
])
def test_pick_reaction_english_keywords(text, expected):
    """The content heuristics are language-neutral: English text feeds the same
    palette rules as Korean."""
    assert pick_reaction(text) == expected


def test_reaction_support_matrix():
    """capabilities.allowedReactions REPLACES the six-key palette per chat:
    advertised keys are first-class under their exact spelling; explicitly
    disabled metadata yields an empty map; absent/malformed metadata degrades
    to the fallback palette."""
    from beeper_bot.policy import ALLOWED_REACTIONS, reaction_support
    six = {k.replace("\ufe0f", ""): k for k in ALLOWED_REACTIONS}
    assert reaction_support(None) == six                    # no metadata at all
    assert reaction_support({}) == six
    assert reaction_support({"capabilities": None}) == six
    assert reaction_support({"capabilities": {}}) == six    # capabilities without the field
    assert reaction_support({"capabilities": {"other": True}}) == six
    assert reaction_support({"capabilities": "x"}) == six   # wrong type
    assert reaction_support({"capabilities": {"allowedReactions": "❤️"}}) == six  # not a list
    assert reaction_support({"capabilities": False}) == {}  # explicitly disabled
    assert reaction_support({"capabilities": {"reaction": False}}) == {}      # even without the field
    assert reaction_support({"capabilities": {"reaction": True}}) == six      # supported, keys unknown
    assert reaction_support({"capabilities": {"reaction": False, "allowedReactions": ["🎉"]}}) == {}
    assert reaction_support({"capabilities": {"allowedReactions": False}}) == {}
    assert reaction_support({"capabilities": {"allowedReactions": []}}) == {}
    assert reaction_support({"capabilities": {"allowedReactions": [None, 3, "", " "]}}) == {}
    # keys beyond the palette are first-class, under the exact advertised spelling
    assert reaction_support({"capabilities": {"allowedReactions": ["🎉", "👀", "👩‍💻", "👍🏽"]}}) == \
        {"🎉": "🎉", "👀": "👀", "👩‍💻": "👩‍💻", "👍🏽": "👍🏽"}
    # VS16 aliases resolve through the normalized key; the first advertised spelling wins
    assert reaction_support({"capabilities": {"allowedReactions": ["❤"]}}) == {"❤": "❤"}
    assert reaction_support({"capabilities": {"allowedReactions": ["❤", "❤️"]}}) == {"❤": "❤"}
    assert reaction_support({"capabilities": {"allowedReactions": ["❤️"]}}) == {"❤": "❤️"}


def test_extract_marker_with_chat_map():
    """Marker selection uses the chat's advertised map: off-list keys drop,
    VS16 aliases resolve to the advertised spelling, and 👍 ≠ 👍🏽. The third
    element reports marker PRESENCE even when every marker was rejected — the
    caller's keyword fallback must stay suppressed for the targeted entry."""
    allowed = {"🎉": "🎉", "👍🏽": "👍🏽", "❤": "❤", "👩‍💻": "👩‍💻"}
    assert extract_reaction_marker("축하해 [[react:🎉]]", allowed) == ("축하해", "🎉", True)
    assert extract_reaction_marker("developer [[react:👩‍💻]]", allowed) == ("developer", "👩‍💻", True)
    assert extract_reaction_marker("봐 [[react:👍]]", allowed) == ("봐", None, True)  # 👍 unadvertised
    assert extract_reaction_marker("고마워 [[react:❤️]]", allowed) == ("고마워", "❤", True)  # alias spelling
    assert extract_reaction_marker("없어 [[react:😆]]", allowed) == ("없어", None, True)
    assert extract_reaction_marker("[[react:🎉]] [[react:😆]]", allowed) == ("", "🎉", True)
    assert extract_reaction_marker("마커 없음", allowed) == ("마커 없음", None, False)


def test_pick_reaction_key_within_chat_map():
    from beeper_bot.policy import pick_reaction_key
    allowed = {"❤": "❤", "😆": "😆"}
    assert pick_reaction_key("고마워", allowed) == "❤"   # palette ❤️ → advertised alias spelling
    assert pick_reaction_key("ㅋㅋㅋ 웃기다", allowed) == "😆"
    assert pick_reaction_key("헐 대박", allowed) is None  # 😮 unadvertised: never substituted
    assert pick_reaction_key("그냥 잡담", allowed) is None
