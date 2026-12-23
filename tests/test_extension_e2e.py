"""Observation extension end-to-end: response=off silence, opt-in collection with
gap recovery, private alerts with replay guards, owner reports, and
the /bot commands that control them."""

from datetime import datetime, timedelta, timezone
from pathlib import Path


from beeper_world import now_iso, tg_env, until
from conftest import ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, OTHER_GROUP, iso, make_msg


async def test_response_off_room_is_silent_everywhere(beeper):
    a = beeper.make(rooms={GROUP: {"response": "off"}})
    await a.connect()
    await a._handle_entry(make_msg(id="off1", chatID=GROUP, timestamp=now_iso(),
                                   mentions=[BOT], text="@비퍼 안녕"))
    await a._handle_entry(make_msg(id="off2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    res = await a.send(GROUP, "선제적 알림")
    await a.send_typing(GROUP)
    assert not a.dispatched        # an addressed mention never dispatches
    assert beeper.sends == []      # not even the command reply or a proactive send
    assert beeper.reactions == []  # nothing pending: no ack, no reaction
    assert res.success is False and res.error == "response_off"


async def test_response_off_via_command(beeper):
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    await a._handle_entry(make_msg(id="ro1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot response off"))
    assert beeper.sends == []  # off is immediate: even its own confirmation is swallowed
    await a._handle_entry(make_msg(id="ro2", chatID=GROUP, timestamp=now_iso(),
                                   mentions=[BOT], text="@비퍼 조용히"))
    assert not a.dispatched
    assert beeper.sends == []


async def test_response_off_still_collects_and_alerts(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"response": "off", "collect": True, "alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="off3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, senderName="엄마", mentions=[], text="저녁<br>먹자"))
    assert not a.dispatched and beeper.sends == []       # silent in the room
    assert len(beeper.saved.ids(GROUP)) == 1               # collected anyway
    assert len(beeper.tg_sends) == 1                     # alerted anyway
    assert "저녁 먹자" in beeper.tg_sends[0]["text"]
    assert "가족방" in beeper.tg_sends[0]["text"] and "엄마" in beeper.tg_sends[0]["text"]


async def test_alerts_and_dispatch_are_independent(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"response": "mention", "alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="in1", chatID=GROUP, timestamp=now_iso(),
                                   mentions=[BOT], text="@비퍼 긴급해"))
    assert await until(lambda: a.dispatched)
    assert await until(lambda: beeper.tg_sends)          # the mention also alerts
    await a._handle_entry(make_msg(id="in2", chatID=GROUP, timestamp=now_iso(),
                                   mentions=[], text="잡담"))
    assert await until(lambda: len(beeper.tg_sends) == 2)  # unaddressed text alerts too
    await beeper.drained()
    assert len(a.dispatched) == 1                        # but only the mention dispatches


async def test_unregistered_rooms_are_never_observed(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True, "alerts": "all"}},
                    room_defaults={"collect": True, "alerts": "all"})
    await a.connect()
    await a._handle_entry(make_msg(id="un1", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="누구세요"))
    assert not beeper.saved.ids(OTHER_GROUP)
    assert beeper.tg_sends == []
    await a._handle_entry(make_msg(id="un2", chatID=GROUP, timestamp=now_iso(), text="등록방"))
    assert await until(lambda: beeper.tg_sends)


async def test_presence_blocked_room_observes_nothing(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    beeper.chats[GROUP]["participants"] = {"hasMore": False, "total": 1,
                                           "items": [{"id": BOT, "isSelf": True}]}  # owner away
    a = beeper.make(rooms={GROUP: {"leave_without_owner": True, "collect": True, "alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="pb1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="오너 없는 방"))
    assert not beeper.saved.ids(GROUP) and beeper.tg_sends == []


async def test_dm_rooms_are_observed_too(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={DMCHAT: {"collect": True, "alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="dm1", chatID=DMCHAT, timestamp=now_iso(), text="비밀 쪽지"))
    assert not a.dispatched               # response mention: an unaddressed DM drops
    assert len(beeper.saved.ids(DMCHAT)) == 1
    assert len(beeper.tg_sends) == 1


async def test_collect_command_persists_and_purges(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="cp1", chatID=GROUP, timestamp=now_iso(), text="수집됨"))
    assert len(beeper.saved.ids(GROUP)) == 1
    b = beeper.make(rooms={GROUP: {"collect": True}})  # same hermes home + collect config
    await b.connect()
    assert len(beeper.saved.ids(GROUP)) == 1  # the record survives a reload, connect adds none
    await b._handle_entry(make_msg(id="cp2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot collect off"))
    assert not beeper.saved.ids(GROUP)  # purge on the command
    await b._handle_entry(make_msg(id="cp3", chatID=GROUP, timestamp=now_iso(), text="조용"))
    assert not beeper.saved.ids(GROUP)  # nothing new is stored while off


async def test_collection_off_persists_no_message_content(beeper, hermes_home):
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    await a._handle_entry(make_msg(id="nc1", chatID=GROUP, timestamp=now_iso(), text="비밀내용"))
    files = [p for p in Path(hermes_home).rglob("*") if p.is_file()]
    assert all("비밀내용" not in p.read_text(encoding="utf-8") for p in files)
    assert not list(Path(hermes_home).glob("beeper-bot/collect/*.jsonl"))


async def test_alert_guards_replay_and_stale(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="rp1", chatID=GROUP, timestamp=now_iso(), text="한 번만"))
    assert await until(lambda: beeper.tg_sends)
    b = beeper.make(rooms={GROUP: {"alerts": "all"}})  # restart on the same home
    await b.connect()
    await b._handle_entry(make_msg(id="rp1", chatID=GROUP, timestamp=now_iso(), text="한 번만"))
    old = iso(datetime.now(timezone.utc) - timedelta(seconds=400))  # beyond stale_seconds
    await b._handle_entry(make_msg(id="rp2", chatID=GROUP, timestamp=old, text="옛날 메시지"))
    assert len(beeper.tg_sends) == 1  # no replayed alert, no stale alert


async def test_startup_gap_recovery_fills_missed_messages(beeper):
    base = datetime.now(timezone.utc).replace(microsecond=0)  # iso() keeps whole seconds
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="b1", chatID=GROUP, timestamp=iso(base), text="라이브"))
    beeper.history[GROUP] = [  # newest first, as the real API answers
        make_msg(id="b0", chatID=GROUP, timestamp=iso(base + timedelta(seconds=3)),
                 isSender=True, text="봇 메시지"),
        make_msg(id="b3", chatID=GROUP, timestamp=iso(base + timedelta(seconds=2)),
                 senderID=FAMILY, text="복귀2"),
        make_msg(id="b2", chatID=GROUP, timestamp=iso(base + timedelta(seconds=1)),
                 senderID=FAMILY, text="복귀1"),
        make_msg(id="b1", chatID=GROUP, timestamp=iso(base), text="라이브"),
    ]
    b = beeper.make(rooms={GROUP: {"collect": True}})
    await b.connect()  # the startup recovery runs inside connect
    assert beeper.saved.ids(GROUP) == {"b1", "b2", "b3"}  # the self message is filtered


async def test_collect_command_triggers_backfill(beeper):
    a = beeper.make(rooms={GROUP: {}})  # collection off
    await a.connect()
    beeper.history[GROUP] = [make_msg(id="h1", chatID=GROUP, timestamp=now_iso(),
                                      senderID=FAMILY, text="과거 메시지")]
    await a._handle_entry(make_msg(id="cb1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot collect on"))
    assert await until(lambda: len(beeper.saved.ids(GROUP)) == 1)  # the newest page seeds it


async def test_backfill_respects_sender_access(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True, "access": "allowlist", "users": [ADMIN]}})
    beeper.history[GROUP] = [
        make_msg(id="sa1", chatID=GROUP, timestamp=now_iso(),
                 senderID=FAMILY, senderName="엄마", text="가족"),
        make_msg(id="sa2", chatID=GROUP, timestamp=now_iso(),
                 senderID=ADMIN, senderName="오너", text="오너"),
    ]
    await a.connect()
    assert beeper.saved.ids(GROUP) == {"sa2"}  # only the access-gated sender is stored


async def test_backfill_presence_blocked_room_writes_nothing(beeper):
    beeper.chats[GROUP]["participants"] = {"hasMore": False, "total": 1,
                                           "items": [{"id": BOT, "isSelf": True}]}  # owner away
    beeper.history[GROUP] = [make_msg(id="pb2", chatID=GROUP, timestamp=now_iso(),
                                      senderID=FAMILY, senderName="엄마", text="부재 중 메시지")]
    a = beeper.make(rooms={GROUP: {"collect": True, "leave_without_owner": True}})
    await a.connect()
    assert not beeper.saved.ids(GROUP)  # the configured presence check blocks the writes


async def test_alert_marked_once_even_when_every_channel_fails(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    beeper.tg_status = 500
    a = beeper.make(rooms={GROUP: {"alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="af1", chatID=GROUP, timestamp=now_iso(), text="유일 알림"))
    assert len(beeper.tg_sends) == 1  # exactly one attempt, logged with its failure
    await a._handle_entry(make_msg(id="af1", chatID=GROUP, timestamp=now_iso(), text="유일 알림"))
    assert len(beeper.tg_sends) == 1  # a replay never re-alerts, failure or not


async def test_mark_read_default_off_is_silent(beeper):
    a = beeper.make(rooms={GROUP: {}})  # no mark_read anywhere: the default is off
    await a.connect()
    await a._handle_entry(make_msg(id="mr0", chatID=GROUP, timestamp=now_iso(), text="잡담"))
    assert beeper.reads == []


async def test_mark_read_marks_chatter_media_and_commands_in_known_groups(beeper):
    """Eligibility is the inbound message itself: unaddressed chatter, a mention,
    media and even the command message all post exactly one receipt each, with
    the exact incoming id, before any reply/command decision."""
    a = beeper.make(rooms={GROUP: {"mark_read": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="mr1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="잡담"))
    await a._handle_entry(make_msg(id="mr2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
    await a._handle_entry(make_msg(id="mr3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, type="IMAGE", text=None,
                                   attachments=[{"type": "IMAGE", "id": "mxc://demo/x"}]))
    await a._handle_entry(make_msg(id="mr4", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    assert [(r["chat"], r["messageID"]) for r in beeper.reads] == [
        (GROUP, "mr1"), (GROUP, "mr2"), (GROUP, "mr3"), (GROUP, "mr4")]


async def test_mark_read_ignores_sender_access(beeper):
    """A receipt rides the observed room, not the reply gate: a sender the
    allowlist excludes still moves the room's read position."""
    a = beeper.make(rooms={GROUP: {"mark_read": True, "access": "allowlist", "users": []}})
    await a.connect()
    await a._handle_entry(make_msg(id="mr5", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
    assert [r["messageID"] for r in beeper.reads] == ["mr5"]
    assert not a.dispatched  # the reply gate is untouched by the receipt


async def test_mark_read_in_response_off_room(beeper):
    a = beeper.make(rooms={GROUP: {"mark_read": True, "response": "off"}})
    await a.connect()
    await a._handle_entry(make_msg(id="mr6", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
    assert [r["messageID"] for r in beeper.reads] == ["mr6"]
    assert not a.dispatched and beeper.sends == []


async def test_mark_read_owner_dm_unknown_room_via_defaults(beeper):
    """The owner's DM to an UNREGISTERED room marks through the room_defaults
    layer: unknown DMs fall back to access owner, and defaults apply everywhere."""
    a = beeper.make(room_defaults={"mark_read": True}, rooms={GROUP: {}})
    await a.connect()
    await a._handle_entry(make_msg(id="mr7", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="쪽지"))
    assert [(r["chat"], r["messageID"]) for r in beeper.reads] == [(DMCHAT, "mr7")]


async def test_mark_read_permitted_configured_dm_and_unauthorized_never(beeper, monkeypatch):
    """Configured DMs mark after the DM auth intersection; a sender the core
    allowlist excludes marks nothing — until allow-all opens the core side."""
    a = beeper.make(rooms={DMCHAT: {"mark_read": True, "access": "everyone"}},
                    allow_from=[ADMIN])
    await a.connect()
    await a._handle_entry(make_msg(id="mr8", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, text="누구세요"))
    assert beeper.reads == []  # outside the allowlist intersection: never marked
    monkeypatch.setenv("BEEPER_BOT_ALLOW_ALL_USERS", "true")
    await a._handle_entry(make_msg(id="mr9", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=FAMILY, text="안녕하세요"))
    assert [(r["chat"], r["messageID"]) for r in beeper.reads] == [(DMCHAT, "mr9")]


async def test_mark_read_unknown_group_never_but_owner_enrollment_marks(beeper):
    """An unknown group marks nothing — except the owner's native self mention
    that successfully enrolls it: the re-decided message then rides the
    defaults policy like any other enrolled message."""
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group",
                                 "title": "다른 방", "accountID": ACCOUNT}
    a = beeper.make(room_defaults={"mark_read": True}, rooms={GROUP: {}}, enroll_owner=True)
    await a.connect()
    await a._handle_entry(make_msg(id="mr10", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="누구세요"))
    assert beeper.reads == []  # unknown group, no enrollment: never marked
    await a._handle_entry(make_msg(id="mr11", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, mentions=[BOT], text="@비퍼 등록"))
    assert [(r["chat"], r["messageID"]) for r in beeper.reads] == [(OTHER_GROUP, "mr11")]


async def test_mark_read_self_stale_duplicate_wrong_account(beeper):
    """The never-list on the live path: self, stale, duplicate (posted once),
    wrong account and an unknown group alongside an eligible message."""
    a = beeper.make(rooms={GROUP: {"mark_read": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="s1", chatID=GROUP, timestamp=now_iso(),
                                   isSender=True, text="나"))
    old = iso(datetime.now(timezone.utc) - timedelta(seconds=400))
    await a._handle_entry(make_msg(id="s2", chatID=GROUP, timestamp=old, text="오래된 메시지"))
    await a._handle_entry(make_msg(id="s3", chatID=GROUP, timestamp=now_iso(), text="정상"))
    await a._handle_entry(make_msg(id="s3", chatID=GROUP, timestamp=now_iso(), text="정상"))
    await a._handle_entry(make_msg(id="s4", chatID=GROUP, timestamp=now_iso(),
                                   accountID="other-account", text="타 계정"))
    await a._handle_entry(make_msg(id="s5", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   text="미등록 방"))
    assert [r["messageID"] for r in beeper.reads] == ["s3"]  # the duplicate posted once


async def test_mark_read_left_room_marks_nothing(beeper):
    a = beeper.make(rooms={GROUP: {"mark_read": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="l1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [GROUP]
    after_leave = len(beeper.reads)  # the command message itself was marked
    await a._handle_entry(make_msg(id="l2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="남는 잡담"))
    assert len(beeper.reads) == after_leave  # a left room marks nothing more


async def test_mark_read_presence_blocked_room_marks_nothing(beeper):
    beeper.chats[GROUP]["participants"] = {"hasMore": False, "total": 1,
                                           "items": [{"id": BOT, "isSelf": True}]}  # owner away
    a = beeper.make(rooms={GROUP: {"mark_read": True, "leave_without_owner": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="p1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="잡담"))
    assert beeper.reads == []  # presence-blocked rooms stay unmarked


async def test_mark_read_backfill_marks_nothing_and_live_marks_once(beeper):
    beeper.history[GROUP] = [  # newest first, as the real API answers
        make_msg(id="h2", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY, text="복귀2"),
        make_msg(id="h1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY, text="복귀1"),
    ]
    a = beeper.make(rooms={GROUP: {"mark_read": True, "collect": True}})
    await a.connect()  # the startup recovery backfills h1/h2 inside connect
    assert len(beeper.saved.ids(GROUP)) == 2
    assert beeper.reads == []  # no historical bulk marking, ever
    await a._handle_entry(make_msg(id="live1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="실시간"))
    assert [r["messageID"] for r in beeper.reads] == ["live1"]


async def test_mark_read_failure_never_blocks_the_inbound(beeper, caplog):
    beeper.read_status = 500
    a = beeper.make(rooms={GROUP: {"mark_read": True}})
    await a.connect()
    with caplog.at_level("WARNING", logger="beeper_bot.adapter"):
        await a._handle_entry(make_msg(id="f1", chatID=GROUP, timestamp=now_iso(),
                                       senderID=FAMILY, mentions=[BOT], text="@비퍼 안녕"))
    assert await until(lambda: a.dispatched)  # the reply path still runs
    assert len(beeper.reads) == 1            # the failed POST was still attempted
    assert "mark_read_failed" in caplog.text


async def test_read_receipt_delay(beeper, monkeypatch, caplog):
    pauses = []

    async def record_pause(seconds):
        pauses.append(seconds)

    monkeypatch.setattr("beeper_bot.adapter._SLEEP", record_pause)
    cases = [
        (None, [], False), (0, [], False), (0.25, [0.25], False),
        ("abc", [], True), (-3, [], True), (float("inf"), [], True),
        (float("nan"), [], True), (100, [30.0], True),
    ]
    for i, (value, expected, warn) in enumerate(cases):
        pauses.clear()
        caplog.clear()
        options = {} if value is None else {"mark_read_delay_seconds": value}
        adapter = beeper.make(rooms={GROUP: {"mark_read": True}}, **options)
        await adapter.connect()
        mid = f"delay{i}"
        await adapter._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(),
                                             senderID=FAMILY, text="읽음 확인"))
        assert beeper.reads[-1]["messageID"] == mid
        assert pauses == expected, value
        assert ("mark_read_delay_invalid" in caplog.text) == warn, value
        await adapter.disconnect()


async def test_korean_locale_adapter_wiring(beeper, monkeypatch):
    """language: ko localizes the whole user-visible surface through the adapter:
    command replies and report-command results."""
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"alerts": "all"}}, language="ko")
    await a.connect()
    await a._handle_entry(make_msg(id="kw1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="정말 긴급해"))
    assert any("정말 긴급해" in s["text"] for s in beeper.tg_sends)
    await a._handle_entry(make_msg(id="kw2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))
    await a._handle_entry(make_msg(id="kw3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert any("이 방 설정 (그룹):" in s["text"] for s in beeper.sends)
    assert any("수집된 데이터가 없어요" in s["text"] for s in beeper.sends)


async def test_mark_read_deleted_message_never_marks(beeper):
    a = beeper.make(rooms={GROUP: {"mark_read": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="del1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, isDeleted=True, text="삭제된 메시지"))
    await a._handle_entry(make_msg(id="del2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="정상"))
    assert [r["messageID"] for r in beeper.reads] == ["del2"]


async def test_mark_read_tombstoned_dm_never_marks_until_reenrolled(beeper):
    """A left DM marks nothing — including the owner message that re-enrolls it
    (at receipt time the room is still tombstoned). After re-enrollment the
    default policy governs again and marking resumes."""
    a = beeper.make(room_defaults={"mark_read": True}, rooms={DMCHAT: {"mark_read": True}},
                    enroll_owner=True)
    await a.connect()
    await a._handle_entry(make_msg(id="td1", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [DMCHAT]
    assert [r["messageID"] for r in beeper.reads] == ["td1"]  # marked before leaving
    await a._handle_entry(make_msg(id="td2", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="다시 시작"))
    assert [r["messageID"] for r in beeper.reads] == ["td1"]  # the re-enroller never marks
    await a._handle_entry(make_msg(id="td3", chatID=DMCHAT, timestamp=now_iso(),
                                   senderID=ADMIN, text="현재 상황"))
    assert [r["messageID"] for r in beeper.reads] == ["td1", "td3"]  # re-enrolled: marks again


async def test_mark_read_live_sticker_marks_once_stale_and_duplicate_never(beeper):
    """A valid live sticker (id, sender, timestamp) gets its receipt even though
    decide never dispatched it; the re-applied dedup guard makes a re-delivered
    sticker mark once, and a stale one never marks."""
    a = beeper.make(rooms={GROUP: {"mark_read": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="st1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, type="STICKER", text=None))
    assert [r["messageID"] for r in beeper.reads] == ["st1"]
    await a._handle_entry(make_msg(id="st1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, type="STICKER", text=None))
    assert [r["messageID"] for r in beeper.reads] == ["st1"]  # deduped: decided once
    old = iso(datetime.now(timezone.utc) - timedelta(seconds=400))
    await a._handle_entry(make_msg(id="st2", chatID=GROUP, timestamp=old,
                                   senderID=FAMILY, type="STICKER", text=None))
    assert [r["messageID"] for r in beeper.reads] == ["st1"]  # stale: never marked


async def test_report_command_delivers_privately(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="r1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="장보기 해야 함"))
    await a._handle_entry(make_msg(id="r2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert await until(lambda: beeper.tg_sends)
    report = beeper.tg_sends[0]["text"]
    assert "report" in report and "장보기 해야 함" in report
    assert all("장보기" not in s["text"] for s in beeper.sends)  # the room gets only a ping
    assert any("Report sent" in s["text"] for s in beeper.sends)


async def test_report_command_without_channels_stays_out_of_the_room(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})  # no private channel configured
    await a.connect()
    await a._handle_entry(make_msg(id="r3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, senderName="엄마", text="오늘 점검 필요"))
    await a._handle_entry(make_msg(id="r4", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert not beeper.tg_sends
    # the account-wide report never falls back into the requesting room — not even
    # its metadata: only a content-free command result may land there
    assert all("■" not in s["text"] and "오늘 점검 필요" not in s["text"] for s in beeper.sends)
    assert any("Could not send" in s["text"] for s in beeper.sends)


async def test_report_command_delivery_failure_pings_without_content(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    beeper.tg_status = 500
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="r6", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, senderName="엄마", text="장보기 해야 함"))
    await a._handle_entry(make_msg(id="r7", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert len(beeper.tg_sends) == 1  # the private attempt was made (and failed)
    assert all("■" not in s["text"] and "장보기" not in s["text"] for s in beeper.sends)
    assert any("Could not send" in s["text"] for s in beeper.sends)


async def test_report_command_from_unregistered_room_refused(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group", "title": "타방",
                                 "accountID": ACCOUNT}  # valid metadata: the refusal path runs
    await a._handle_entry(make_msg(id="r8", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert not beeper.tg_sends  # an unregistered chat never gets the report
    assert any("not registered" in s["text"] for s in beeper.sends)


async def test_report_command_without_data(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="r5", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert await until(lambda: beeper.sends)
    assert "Nothing collected yet" in beeper.sends[-1]["text"]


async def test_report_covers_collected_rooms_only(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True}, DMCHAT: {"alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="lc1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, senderName="엄마", text="장보기 해야 함"))
    await a._handle_entry(make_msg(id="lc2", chatID=DMCHAT, timestamp=now_iso(), text="DM 메시지"))
    await a._handle_entry(make_msg(id="lc3", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert await until(lambda: beeper.tg_sends)
    report = beeper.tg_sends[-1]["text"]  # the last tg send is the report (lc2 alerted)
    assert "장보기 해야 함" in report and "DM 메시지" not in report  # alerts-only rooms never leak in


async def test_report_in_off_room_without_channels_is_silent(beeper):
    a = beeper.make(rooms={GROUP: {"response": "off", "collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="or1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="수집만"))
    await a._handle_entry(make_msg(id="or2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert beeper.sends == [] and not beeper.tg_sends and not a.dispatched


async def test_left_room_purges_its_collected_messages(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="lp1", chatID=GROUP, timestamp=now_iso(), text="모아 둘"))
    assert len(beeper.saved.ids(GROUP)) == 1
    await a._handle_entry(make_msg(id="lp2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [GROUP]
    assert not beeper.saved.ids(GROUP)  # a left room keeps no durable content
    assert any("Unregistered" in s["text"] for s in beeper.sends)  # the leave confirmation did send


async def test_startup_reconfiguration_purges_off_rooms(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="rc1", chatID=GROUP, timestamp=now_iso(), text="예전 수집"))
    assert len(beeper.saved.ids(GROUP)) == 1
    b = beeper.make(rooms={GROUP: {}})  # collection switched off between runs
    await b.connect()
    assert not beeper.saved.ids(GROUP)  # startup purge leaves no dead-room data
    await b._handle_entry(make_msg(id="rc2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert any("Nothing collected yet" in s["text"] for s in beeper.sends)


async def test_scheduled_report_fires_once_per_period(beeper, monkeypatch, frozen_clock):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True}},
                    reports={"timezone": "Asia/Seoul",
                             "daily": {"enabled": True, "at": "08:00"}})
    await a.connect()
    await a._handle_entry(make_msg(id="sc1", chatID=GROUP, timestamp=iso(frozen_clock),
                                   text="오늘도 수고했어 내일 확인 필요"))
    # Mon 2026-12-21 14:00 KST: past 08:00, covers Sun 2026-12-20 (KST)
    await a._report_tick(now=datetime(2026, 12, 21, 5, 0, tzinfo=timezone.utc))
    assert len(beeper.tg_sends) == 1
    assert "Daily 2026-12-20" in beeper.tg_sends[0]["text"]
    assert "오늘도 수고했어 내일 확인 필요" in beeper.tg_sends[0]["text"]
    await a._report_tick(now=datetime(2026, 12, 21, 5, 0, tzinfo=timezone.utc))  # same period
    assert len(beeper.tg_sends) == 1  # no duplicate
    # Tue 07:00 KST: before the daily hour, nothing is due
    await a._report_tick(now=datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc))
    assert len(beeper.tg_sends) == 1
    # Tue 09:00 KST: Monday's period holds no collected data -> marked once, never spammy
    await a._report_tick(now=datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc))
    assert len(beeper.tg_sends) == 1
    assert beeper.saved.reported("daily:2026-12-21")


async def test_per_room_explicit_optouts_beat_nondefault_defaults(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group",
                                 "title": "다른 방", "accountID": "local-demochat_abc"}
    a = beeper.make(room_defaults={"collect": True, "alerts": "all", "mark_read": True},
                    rooms={GROUP: {"collect": False, "alerts": "off", "mark_read": False},
                           OTHER_GROUP: {"alerts": "off"}})
    await a.connect()
    await a._handle_entry(make_msg(id="o22a", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="제외된 방의 잡담"))
    await a._handle_entry(make_msg(id="o22b", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="조용히 수집되는 방"))
    assert not beeper.saved.ids(GROUP)           # explicit false stores nothing
    assert len(beeper.saved.ids(OTHER_GROUP)) == 1     # omitted keys inherit defaults
    assert [r["messageID"] for r in beeper.reads] == ["o22b"]  # per-room mark_read opt-out
    assert beeper.tg_sends == []                     # alerts: off won in BOTH rooms


async def test_deleted_message_observed_nowhere(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True, "alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="del1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, isDeleted=True, text="삭제된 비밀"))
    assert not beeper.saved.ids(GROUP)
    assert beeper.tg_sends == []
    assert not a.dispatched
    await a._handle_entry(make_msg(id="del2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="살아있는 메시지"))
    assert len(beeper.saved.ids(GROUP)) == 1  # the control proves the gates, not a dead path


async def test_only_fresh_text_is_collected_among_stale_text_and_stickers(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    old = iso(datetime.now(timezone.utc) - timedelta(seconds=400))
    await a._handle_entry(make_msg(id="st1", chatID=GROUP, timestamp=old,
                                   senderID=FAMILY, text="오래된 메시지"))
    await a._handle_entry(make_msg(id="ok1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="정상"))
    await a._handle_entry(make_msg(id="sk1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, type="STICKER", text=None))
    assert beeper.saved.ids(GROUP) == {"ok1"}


async def test_sticker_never_alerts(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="sk2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, type="STICKER", text=None))
    assert beeper.tg_sends == []
    await a._handle_entry(make_msg(id="tx2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="긴급해"))
    assert beeper.tg_sends and "긴급해" in beeper.tg_sends[0]["text"]  # the control alerts


async def test_command_messages_are_observed(beeper):
    a = beeper.make(rooms={GROUP: {"response": "off", "collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="bo1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="/bot allow @fam"))
    assert len(beeper.saved.ids(GROUP)) == 1  # a consumed refusal is still a message


async def test_owner_control_command_is_not_observed(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True, "alerts": "all"}})
    await a.connect()
    await a._handle_entry(make_msg(id="oc1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot report"))
    assert not beeper.saved.ids(GROUP)  # the control command collected nothing
    assert beeper.tg_sends == []            # and alerted nothing


async def test_collection_stores_the_names_alias(beeper):
    a = beeper.make(names={FAMILY: "Mom"}, rooms={GROUP: {"collect": True}})
    await a.connect()
    await a._handle_entry(make_msg(id="na1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="별칭 확인"))
    assert beeper.saved.messages(GROUP)[0]["senderName"] == "Mom"
    # the backfill path carries the same alias
    beeper.history[OTHER_GROUP] = [make_msg(id="na2", chatID=OTHER_GROUP,
                                            timestamp=now_iso(), senderID=FAMILY, text="백필 별칭")]
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group",
                                 "title": "다른 방", "accountID": "local-demochat_abc"}
    b = beeper.make(names={FAMILY: "Mom"}, rooms={OTHER_GROUP: {"collect": True}})
    await b.connect()
    assert beeper.saved.messages(OTHER_GROUP)[0]["senderName"] == "Mom"


async def test_collection_and_alert_state_failures_never_block_handling(beeper, monkeypatch):
    tg_env(monkeypatch, beeper.url)
    a = beeper.make(rooms={GROUP: {"collect": True, "alerts": "all"}},
                    notify={"telegram": {"enabled": True, "chat_id": "42"}})
    await a.connect()

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("beeper_bot.collection.atomic_write_text", boom)
    monkeypatch.setattr("beeper_bot.state.atomic_write_text", boom)
    await a._handle_entry(make_msg(id="wf1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="안녕"))
    assert len(a.dispatched) == 1  # the message reached the agent regardless
    assert any(s.get("chat") == "42" or "안녕" in s.get("text", "") for s in beeper.tg_sends)


async def test_deletion_removes_the_stored_copy(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()
    beeper.push(make_msg(id="del1", chatID=GROUP, timestamp=now_iso(),
                         senderID=FAMILY, text="지울 메시지"))
    assert await until(lambda: beeper.saved.ids(GROUP) == {"del1"}, 5)
    beeper.push(make_msg(id="del1", chatID=GROUP, timestamp=now_iso(),
                         senderID=FAMILY, isDeleted=True))
    assert await until(lambda: not beeper.saved.ids(GROUP), 5)


async def test_a_failed_delete_write_keeps_the_message(beeper, monkeypatch):
    beeper.saved.add(GROUP, make_msg(id="keepme", chatID=GROUP, timestamp=now_iso()))
    a = beeper.make(rooms={GROUP: {"collect": True}})
    await a.connect()

    def boom(*args):
        raise OSError("disk full")
    with monkeypatch.context() as full_disk:
        full_disk.setattr("beeper_bot.collection.atomic_write_text", boom)
        await a._handle_entry(make_msg(id="keepme", chatID=GROUP, senderID=FAMILY,
                                       timestamp=now_iso(), isDeleted=True))
    # The next write saves the whole in-memory list.
    await a._handle_entry(make_msg(id="next", chatID=GROUP, senderID=FAMILY, timestamp=now_iso()))
    assert beeper.saved.ids(GROUP) == {"keepme", "next"}


async def test_only_our_accounts_delete_events_remove_the_copy(beeper):
    a = beeper.make(rooms={GROUP: {"collect": True}})
    assert await a.connect()
    for mid in ("m1", "m2"):
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso()))

    async def deleted(mid, **account):
        beeper.outbox.put_nowait({"type": "message.deleted", "chatID": GROUP, "ids": [mid], **account})
        await beeper.drained()
        return beeper.saved.ids(GROUP)

    assert await deleted("m1", accountID="secondary_x") == {"m1", "m2"}
    await a._handle_entry(make_msg(id="m1", chatID=GROUP, accountID="secondary_x", isDeleted=True))
    assert beeper.saved.ids(GROUP) == {"m1", "m2"}
    assert await deleted("m1", accountID=ACCOUNT) == {"m2"}
    assert await deleted("m2") == set()  # some frames omit the account
