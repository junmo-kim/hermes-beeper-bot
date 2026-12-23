"""``/bot`` command parsing and handling against a fake context."""

import pytest

from beeper_bot.commands import CommandContext, is_command, parse, resolve_member, run
from beeper_bot.rooms import RoomPolicy, sender_allowed

OWNER = "@owner:example.org"
FAMILY = "@fam:example.org"
PARTICIPANTS = [
    {"id": OWNER, "fullName": "오너"},
    {"id": FAMILY, "fullName": "엄마"},
    {"id": "@twin1:e", "fullName": "철수"},
    {"id": "@twin2:e", "fullName": "철수"},
]


class Ctx:
    def __init__(self, *, sender=OWNER, known=True, policy=None, chat_type="group", lang="en",
                 enroll_owner=False):
        self.calls = []
        self.obj = CommandContext(
            owner=OWNER, sender=sender, account="acc", room="!r:e", chat_type=chat_type,
            policy=policy or RoomPolicy(), known=known, participants=PARTICIPANTS,
            known_rooms=["!r:e"], lang=lang, enroll_owner=enroll_owner,
            set_policy=self._set_policy,
            remove_room=lambda: self.calls.append(("remove", None)))

    def _set_policy(self, **kw):
        """The adapter-side contract: policy axes replace, while user_adds /
        user_removes are per-user DELTAS applied on top of the current principals
        (a newer delta wins for a user present in both lists)."""
        self.calls.append(("set", kw))
        users = list(self.obj.policy.users)
        removes = [str(u) for u in kw.get("user_removes") or []]
        adds = [str(u) for u in kw.get("user_adds") or []]
        for u in adds:
            if u in users:
                users.remove(u)
            if u not in removes:
                users.append(u)
        users = [u for u in users if u not in removes]
        axes = {k: v for k, v in kw.items() if k not in ("user_adds", "user_removes")}
        self.obj.policy = RoomPolicy.from_dict(
            {**self.obj.policy.to_dict(), "users": users, **axes})

    @property
    def policy(self):
        return self.obj.policy


@pytest.mark.parametrize("text,expected", [
    ("/bot status", ("status", "")),
    ("/bot allow @엄마", ("allow", "@엄마")),
    ("  /bot leave", ("leave", "")),
    ("/bot", ("", "")),
    ("/botbot x", None),
    ("봇 BOT 알려줘", None),
    ("", None),
    (None, None),
    ("/botx y", None),
])
def test_parse(text, expected):
    assert parse(text) == expected
    assert is_command(text) is (expected is not None)


def test_resolve_member_exact_id_and_mentions():
    assert resolve_member(OWNER, PARTICIPANTS) == (OWNER, None)
    assert resolve_member("@" + OWNER, PARTICIPANTS) == (OWNER, None)
    assert resolve_member("엄마", PARTICIPANTS) == (FAMILY, None)
    assert resolve_member("@엄마", PARTICIPANTS) == (FAMILY, None)
    assert resolve_member("!room-like:id", []) == ("!room-like:id", None)  # raw id fallback
    uid, err = resolve_member("철수", PARTICIPANTS)
    assert uid is None and "several participants" in err  # ambiguous real name
    uid, err = resolve_member("누구", PARTICIPANTS)
    assert uid is None and "No participant found" in err
    # the same resolution in the Korean locale: ids match, errors localize
    uid, err = resolve_member("철수", PARTICIPANTS, "ko")
    assert uid is None and "두 명" in err
    uid, err = resolve_member("누구", PARTICIPANTS, "ko")
    assert uid is None and "찾을 수 없어요" in err


def test_help_and_usage_for_everyone():
    ctx = Ctx(sender=FAMILY)
    assert "/bot status" in run("help", "", ctx.obj) or "status" in run("", "", ctx.obj)


def test_owner_gating():
    ctx = Ctx(sender=FAMILY)
    assert "owner" in run("status", "", ctx.obj)
    assert ctx.calls == []


def test_unknown_room_reply():
    ctx = Ctx(known=False)
    assert "not registered" in run("status", "", ctx.obj)
    assert ctx.calls == []


def test_unknown_room_refusal_is_chat_type_aware():
    assert "mentions the bot" in run("status", "", Ctx(known=False).obj)
    single = Ctx(known=False, chat_type="single").obj
    text = run("status", "", single)
    # The DM refusal promises NO enrollment for ordinary text (only a left DM
    # re-enrolls) and points at ``rooms`` for keeping settings.
    assert "never enroll" in text and "mentions" not in text


def test_status_lists_policy():
    ctx = Ctx(policy=RoomPolicy(response="always", access="allowlist", users=(FAMILY,),
                                memory="shared", toolsets=("beeper_bot_members",),
                                leave_without_owner=True))
    text = run("status", "", ctx.obj)
    for fragment in ("always", "allowlist (1 user)", "shared session", "beeper_bot_members",
                     "on", OWNER):
        assert fragment in text


def test_status_lists_policy_plural_and_korean():
    ctx = Ctx(policy=RoomPolicy(access="allowlist", users=(FAMILY, OWNER)))
    assert "allowlist (2 users)" in run("status", "", ctx.obj)
    ko = Ctx(lang="ko", policy=RoomPolicy(access="allowlist", users=(FAMILY,)))
    assert "허용 목록 1명" in run("status", "", ko.obj)


def test_response_access_memory_validation_and_apply():
    ctx = Ctx()
    assert "response" in run("response", "sometimes", ctx.obj)
    assert ctx.calls == []
    assert "Changed" in run("response", "ALWAYS", ctx.obj)
    assert ctx.obj.policy.response == "always"
    run("access", "owner", ctx.obj)
    assert ctx.obj.policy.access == "owner"
    run("memory", "shared", ctx.obj)
    assert ctx.obj.policy.memory == "shared"


def test_allow_and_deny_resolution():
    ctx = Ctx()
    assert "Usage:" in run("allow", "", ctx.obj)
    assert "Added to the allowlist" in run("allow", "엄마", ctx.obj)
    assert ctx.obj.policy.users == (FAMILY,)
    assert "Added to the allowlist" in run("allow", "엄마", ctx.obj)  # idempotent
    assert ctx.obj.policy.users == (FAMILY,)
    assert "Removed from the allowlist" in run("deny", OWNER, ctx.obj)  # not present -> no change
    assert ctx.obj.policy.users == (FAMILY,)
    assert "several participants" in run("allow", "철수", ctx.obj)
    assert ctx.obj.policy.users == (FAMILY,)


def test_leave_removes_room():
    ctx = Ctx()
    assert "Unregistered" in run("leave", "", ctx.obj)
    assert ctx.calls == [("remove", None)]


def test_leave_confirmation_is_chat_type_aware():
    # with enroll_owner on, the mention/message route is real …
    assert "mentioning the bot again" in run("leave", "", Ctx(enroll_owner=True).obj)
    assert "sending a message" in run("leave", "", Ctx(chat_type="single",
                                                        enroll_owner=True).obj)
    # … with the default OFF it is not: the confirmation points at rooms instead
    assert "under rooms" in run("leave", "", Ctx().obj)
    assert "under rooms" in run("leave", "", Ctx(chat_type="single").obj)


def test_unknown_command():
    ctx = Ctx()
    assert "Unknown command" in run("frobnicate", "", ctx.obj)


def test_status_labels_alerts_collect_and_response_off():
    ctx = Ctx(policy=RoomPolicy(alerts="all", collect=True, mark_read=True, response="off"))
    text = run("status", "", ctx.obj)
    assert "Alerts: every message" in text
    assert "Collection: on (private local storage)" in text
    assert "Read receipts: on" in text
    assert "off (silent observation only)" in text
    # reply_to_bot never decorates an off room
    assert "replies to bot messages" not in text


def test_status_default_alerts_and_collect_off():
    ctx = Ctx()
    text = run("status", "", ctx.obj)
    assert "Alerts: off" in text and "Collection: off" in text
    assert "Read receipts: off" in text
    assert "Room settings (group):" in text


def test_korean_locale_status_and_replies():
    ko = Ctx(lang="ko", policy=RoomPolicy(alerts="all", collect=True, mark_read=True,
                                          response="off"))
    text = run("status", "", ko.obj)
    assert "알림: 모든 메시지" in text
    assert "수집: 켜짐" in text
    assert "읽음 표시: 켜짐" in text
    assert "꺼짐 (조용히 관찰만)" in text
    assert "이 방 설정 (그룹):" in text
    owner_only = Ctx(lang="ko", sender=FAMILY)
    assert "오너만 쓸 수 있어요" in run("status", "", owner_only.obj)
    assert "알 수 없는 명령" in run("frobnicate", "", Ctx(lang="ko").obj)
    assert "변경했어요" in run("response", "off", Ctx(lang="ko").obj)
    assert "수집을 껐어요" in run("collect", "off", Ctx(lang="ko").obj)
    assert "해제" in run("leave", "", Ctx(lang="ko").obj)


def test_locale_never_changes_the_canonical_surface():
    """Command names, parse results and stored policy values are identical in
    both locales — only the replies localize."""
    for lang in ("en", "ko"):
        ctx = Ctx(lang=lang)
        assert parse("/bot response always") == ("response", "always")
        assert run("response", "always", ctx.obj)  # non-empty in either locale
        assert ctx.obj.policy.response == "always"
        assert ctx.calls[-1] == ("set", {"response": "always"})
        assert run("help", "", ctx.obj).startswith("/bot status")


def test_alerts_command_validation_and_apply():
    ctx = Ctx()
    assert "Usage:" in run("alerts", "loud", ctx.obj)
    assert ctx.calls == []  # a rejected value changes nothing
    assert "Changed" in run("alerts", "ALL", ctx.obj)
    assert ctx.obj.policy.alerts == "all"
    assert ctx.calls[-1] == ("set", {"alerts": "all"})


def test_collect_command_on_off():
    ctx = Ctx()
    assert "Usage:" in run("collect", "maybe", ctx.obj)
    assert ctx.calls == []
    assert "Collection is on" in run("collect", "on", ctx.obj)
    assert ctx.calls[-1] == ("set", {"collect": True})
    assert "Collection is off" in run("collect", "off", ctx.obj)
    assert ctx.calls[-1] == ("set", {"collect": False})


def test_response_off_command():
    ctx = Ctx()
    assert "Changed" in run("response", "off", ctx.obj)
    assert ctx.obj.policy.response == "off"


def test_usage_documents_the_extension():
    usage = run("help", "", Ctx().obj)
    for fragment in ("alerts", "collect", "report", "off"):
        assert fragment in usage
    for fragment in ("알림", "수집", "리포트"):
        assert fragment in run("help", "", Ctx(lang="ko").obj)


def test_resolve_member_keeps_at_prefixed_raw_ids():
    # the bare-id raw fallback itself is covered by test_commands.py; what the
    # roster-less @-prefixed id adds is the spelling the allowlist compares
    assert resolve_member("@friend:example.org", []) == ("@friend:example.org", None)
    policy = RoomPolicy(access="allowlist", users=("@friend:example.org",))
    assert sender_allowed(policy, "@owner:example.org", "@friend:example.org") is True
