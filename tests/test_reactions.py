"""Acknowledgement and reply reactions, including real concurrent Hermes turns."""

import asyncio
from types import SimpleNamespace

from beeper_world import background_done, now_iso, until
from conftest import ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, OTHER_GROUP, make_msg


def _owner_absent():
    return {"hasMore": False, "total": 1, "items": [{"id": BOT, "isSelf": True}]}


async def _dm(beeper, a, mid, text):
    beeper.push(make_msg(id=mid, timestamp=now_iso(), text=text))
    assert await until(lambda: any(e.message_id == mid for e in a.dispatched))


async def test_marker_only_send_without_a_connection_reports_failure(beeper):
    """A reaction-only send on a dead connection delivers NOTHING — it
    reports the failure and leaves the pending entry alone, so a later
    connected send still finalizes the ack instead of a false success having
    consumed it."""
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "dc1", "ㅋㅋ")
    await a.send_typing(DMCHAT)
    assert ("add", DMCHAT, "dc1", "✅") in beeper.reactions
    await a._close_http()  # the connection drops before the reply goes out
    res = await a.send(DMCHAT, "[[react:😆]]", reply_to="dc1")
    assert res.success is False and res.error == "not_connected"
    assert [r for r in beeper.reactions if r[2] == "dc1"] == [("add", DMCHAT, "dc1", "✅")]


async def test_typing_adds_ack_once(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "r1", "오늘 날씨 어때")
    await a.send_typing(DMCHAT)
    await a.send_typing(DMCHAT)
    assert beeper.reactions == [("add", DMCHAT, "r1", "✅")]


async def test_no_ack_without_typing(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "r2", "안녕")
    assert beeper.reactions == []


async def test_reply_swaps_ack_for_fitting_reaction(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "r3", "고마워 비퍼야")
    await a.send_typing(DMCHAT)
    res = await a.send(DMCHAT, "천만에요", reply_to="r3")
    assert res.success is True
    assert beeper.reactions == [("add", DMCHAT, "r3", "✅"), ("del", DMCHAT, "r3", "✅"), ("add", DMCHAT, "r3", "❤️")]
    await a.send(DMCHAT, "추가 메시지", reply_to="r3")
    assert len(beeper.reactions) == 3  # finalized once


async def test_reply_removes_ack_when_nothing_fits(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "r4", "내일 일정 알려줘")
    await a.send_typing(DMCHAT)
    await a.send(DMCHAT, "내일은 비어 있어요", reply_to="r4")
    assert beeper.reactions == [("add", DMCHAT, "r4", "✅"), ("del", DMCHAT, "r4", "✅")]


async def test_send_failure_keeps_ack(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "r5", "ㅋㅋㅋ")
    await a.send_typing(DMCHAT)
    beeper.send_status = 500
    await a.send(DMCHAT, "x", reply_to="r5")
    assert beeper.reactions == [("add", DMCHAT, "r5", "✅")]


async def test_unacked_message_gets_reaction_without_delete(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "r6", "헐 대박")
    await a.send(DMCHAT, "그쵸", reply_to="r6")
    assert beeper.reactions == [("add", DMCHAT, "r6", "😮")]


async def test_marker_reaction_overrides_keyword(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "m1", "고마워")
    await a.send_typing(DMCHAT)
    res = await a.send(DMCHAT, "천만에요 [[react:😆]]", reply_to="m1")
    assert res.success is True
    assert beeper.sends[-1]["text"] == "천만에요"
    assert beeper.reactions == [("add", DMCHAT, "m1", "✅"), ("del", DMCHAT, "m1", "✅"), ("add", DMCHAT, "m1", "😆")]


async def test_marker_only_reply_sends_no_text(beeper):
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "m2", "알겠지?")
    res = await a.send(DMCHAT, "[[react:👍]]", reply_to="m2")
    assert res.success is True
    assert beeper.sends == []
    assert beeper.reactions == [("add", DMCHAT, "m2", "👍")]


async def test_capabilities_narrow_ack_and_keywords(beeper):
    """A chat whose capabilities allow only some palette keys gets only those:
    the ✅ ack is skipped with no substitute, while an allowed ❤️ keyword
    reaction still lands."""
    beeper.chats[DMCHAT]["capabilities"] = {"allowedReactions": ["❤️"]}
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "c1", "고마워")
    await a.send_typing(DMCHAT)
    await a.send(DMCHAT, "천만의요", reply_to="c1")
    assert beeper.reactions == [("add", DMCHAT, "c1", "❤️")]  # no ack, no substitution


async def test_empty_capabilities_silence_everything(beeper):
    """An explicit empty allowedReactions list means NO reactions at all: no
    ack, no keyword reaction, no marker — never a fallback to the palette."""
    beeper.chats[DMCHAT]["capabilities"] = {"allowedReactions": []}
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "c2", "고마워")
    await a.send_typing(DMCHAT)
    await a.send(DMCHAT, "천만의요 [[react:👍]]", reply_to="c2")
    assert beeper.reactions == []


async def test_unsupported_final_marker_never_falls_back(beeper):
    beeper.chats[DMCHAT]["capabilities"] = {"allowedReactions": ["❤️", "✅"]}
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "c3", "감사합니다")  # matches the ❤️ keyword rule
    await a.send_typing(DMCHAT)
    await a.send(DMCHAT, "내일은 비어 있어요 [[react:😆]]", reply_to="c3")
    # the allowed ✅ ack still swaps; the unsupported 😆 marker drops AND suppresses ❤️
    assert beeper.reactions == [("add", DMCHAT, "c3", "✅"), ("del", DMCHAT, "c3", "✅")]
    assert beeper.sends[-1]["text"] == "내일은 비어 있어요"
    # without a marker, the keyword behavior is preserved untouched
    await _dm(beeper, a, "c3b", "감사합니다")
    await a.send(DMCHAT, "천만의요", reply_to="c3b")
    assert beeper.reactions[-1] == ("add", DMCHAT, "c3b", "❤️")


async def test_rejected_marker_only_reply_sends_no_reaction(beeper):
    """A marker-only reply whose marker the chat rejects sends nothing at all:
    no text, no reaction, no keyword substitution for the targeted entry."""
    beeper.chats[DMCHAT]["capabilities"] = {"allowedReactions": ["❤️"]}
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "k1", "감사합니다")
    res = await a.send(DMCHAT, "[[react:😆]]", reply_to="k1")
    assert res.success is True
    assert beeper.sends == []            # the marker was stripped: reaction-only, rejected
    assert beeper.reactions == []        # the ❤️ keyword stays suppressed


async def test_multicodepoint_entries_never_match_and_never_leak(beeper):
    """ZWJ sequences and skin-tone modifiers validate cleanly but never match
    the palette; the next chat without capabilities keeps the full-palette
    fallback — capabilities never leak across chats."""
    beeper.chats[DMCHAT]["capabilities"] = {"allowedReactions": ["👨‍👩‍👧‍👦", "👍🏽"]}
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "c5", "고마워")
    await a.send_typing(DMCHAT)
    await a.send(DMCHAT, "천만의요", reply_to="c5")
    assert beeper.reactions == []  # ❤️ unlisted: dropped; 👍🏽 matches nothing
    beeper.push(make_msg(id="c6", chatID=GROUP, timestamp=now_iso(),
                        senderID=ADMIN, mentions=[BOT], text="고마워"))
    assert await until(lambda: any(e.message_id == "c6" for e in a.dispatched))
    await a.send_typing(GROUP)
    await a.send(GROUP, "천만의요", reply_to="c6")
    assert beeper.reactions == [("add", GROUP, "c6", "✅"), ("del", GROUP, "c6", "✅"),
                               ("add", GROUP, "c6", "❤️")]  # fallback palette


async def test_advertised_keys_work_end_to_end(beeper):
    """A network advertising keys beyond the six palette gets them end to end:
    marker selection and the wire payload use the exact advertised spellings
    (🎉, ZWJ, skin tones), an off-list sibling key (👍 vs 👍🏽) drops, and the
    unadvertised ✅ ack is skipped — never substituted."""
    beeper.chats[DMCHAT]["capabilities"] = {"allowedReactions": ["🎉", "👀", "👩‍💻", "👍🏽"]}
    a = beeper.make()
    await a.connect()
    await _dm(beeper, a, "e1", "안녕")
    await a.send_typing(DMCHAT)
    assert beeper.reactions == []  # ✅ not advertised: no ack, no substitute
    await a.send(DMCHAT, "축하해 [[react:🎉]]", reply_to="e1")
    assert beeper.reactions == [("add", DMCHAT, "e1", "🎉")]  # exact advertised spelling
    await _dm(beeper, a, "e2", "개발자야?")
    await a.send(DMCHAT, "백엔드죠 [[react:👩‍💻]]", reply_to="e2")
    assert beeper.reactions[-1] == ("add", DMCHAT, "e2", "👩‍💻")  # ZWJ sequence lands as advertised
    await _dm(beeper, a, "e3", "괜찮아?")
    await a.send(DMCHAT, "괜찮아 [[react:👍🏽]]", reply_to="e3")
    assert beeper.reactions[-1] == ("add", DMCHAT, "e3", "👍🏽")  # skin-tone modifier lands
    await _dm(beeper, a, "e4", "진짜?")
    await a.send(DMCHAT, "진짜 [[react:👍]]", reply_to="e4")
    # 👍 is NOT 👍🏽: the marker drops; the 😮 keyword is unadvertised too, so nothing lands
    assert [r for r in beeper.reactions if r[2] == "e4"] == []


async def test_marker_stripped_without_pending(beeper):
    a = beeper.make()
    await a.connect()
    await a.send(DMCHAT, "알림이에요 [[react:😆]]")
    assert beeper.sends[-1]["text"] == "알림이에요"
    assert beeper.reactions == []


async def test_send_typing_respects_the_silence_gates(beeper):
    a = beeper.make(rooms={GROUP: {}})
    await a.connect()
    beeper.push(make_msg(id="ro1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="잡담"))
    assert await until(lambda: a.dispatched)  # the pending entry exists naturally
    beeper.send_status = 500  # the command reply fails: the entry stays queued
    await a._handle_entry(make_msg(id="ro2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot response off"))
    await a.send_typing(GROUP)
    assert beeper.reactions == []  # response-off is silent everywhere, ack included
    await a.disconnect()  # the ws outbox is shared: retire a before b subscribes

    b = beeper.make(rooms={OTHER_GROUP: {}})
    await b.connect()
    beeper.chats[OTHER_GROUP] = {"id": OTHER_GROUP, "type": "group",
                                 "title": "다른 방", "accountID": ACCOUNT}
    beeper.push(make_msg(id="lv1", chatID=OTHER_GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="잡담"))
    assert await until(lambda: b.dispatched)  # the pending entry exists naturally
    await b._handle_entry(make_msg(id="lv2", chatID=OTHER_GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot leave"))
    assert beeper.posted_leave == [OTHER_GROUP]
    await b.send_typing(OTHER_GROUP)
    assert beeper.reactions == []  # a left room sends nothing


async def test_send_typing_is_silent_in_a_presence_blocked_room(beeper):
    a = beeper.make(rooms={GROUP: {"leave_without_owner": True}})
    await a.connect()
    beeper.push(make_msg(id="pb1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: a.dispatched)  # owner present: dispatched, entry queued
    beeper.chats[GROUP]["participants"] = _owner_absent()  # the owner leaves
    await a._handle_entry(make_msg(id="pb2", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, text="잡담"))
    await a.send_typing(GROUP)
    assert beeper.reactions == []  # a blocked room acks nothing


async def test_core_rejected_turn_drops_its_pending_reaction(beeper):
    a = beeper.make()
    await a.connect()
    rejected = []

    async def rejecting_handler(event):
        rejected.append(event)
        return None  # the core's authorization rejects the turn

    a.set_message_handler(rejecting_handler)
    del a.handle_message  # the fixture's fake: use the real base implementation
    # "고마워" carries the ❤️ keyword rule: a leaked rejected entry rides the
    # next send as an observable reaction, so the assertion discriminates.
    beeper.push(make_msg(id="rj1", chatID=GROUP, timestamp=now_iso(),
                         senderID=FAMILY, mentions=[BOT], text="고마워"))
    assert await until(lambda: rejected)
    await background_done(a)  # the background turn ended
    await a.send(GROUP, "답장", reply_to="rj1")  # anchored like the real pipeline's replies
    assert beeper.reactions == []  # dropped at turn end: never rides a later send


async def test_queued_followup_keeps_its_own_marker(beeper):
    a = beeper.make()
    await a.connect()
    release = asyncio.Event()
    started: list = []
    replies = {"m1": "reply1 [[react:👍]]", "m2": "reply2 [[react:😆]]"}

    async def handler(event):
        started.append(event.message_id)
        if event.message_id == "m1":
            await release.wait()  # keep m1's turn active while m2 queues
        return replies[event.message_id]

    a.set_message_handler(handler)
    del a.handle_message
    beeper.push(make_msg(id="m1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="첫번째"),
                make_msg(id="m2", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="두번째"))
    assert await until(lambda: "m1" in started, 5)
    await beeper.drained()
    release.set()
    assert await until(lambda: len(beeper.sends) == 2, 5)
    assert await until(lambda: sorted((r[2], r[3]) for r in beeper.reactions
                                      if r[0] == "add" and r[3] in ("👍", "😆", "❤️"))
                       == [("m1", "👍"), ("m2", "😆")], 5)  # each marker on its own message, once


async def test_concurrent_user_turns_do_not_steal_reactions(beeper):
    a = beeper.make()
    await a.connect()
    alice_go = asyncio.Event()
    started: list = []

    async def handler(event):
        started.append(event.message_id)
        if event.message_id == "mA":
            await alice_go.wait()  # Alice's turn stays in flight while Bob runs
        return {"mA": "replyA [[react:😆]]", "mB": "replyB [[react:👍]]"}[event.message_id]

    a.set_message_handler(handler)
    del a.handle_message
    beeper.push(make_msg(id="mA", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: "mA" in started, 5)
    beeper.push(make_msg(id="mB", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN,
                         mentions=[BOT], text="질문"))
    assert await until(lambda: [s["text"] for s in beeper.sends] == ["replyB"], 5)
    alice_go.set()
    assert await until(lambda: len(beeper.sends) == 2, 5)
    assert await until(lambda: sorted((r[2], r[3]) for r in beeper.reactions
                                      if r[0] == "add" and r[3] in ("👍", "😆", "❤️"))
                       == [("mA", "😆"), ("mB", "👍")], 5)  # no early keyword steal, no lost marker


async def test_rejected_sibling_survives_peer_reply_and_failed_send(beeper):
    a = beeper.make()
    await a.connect()
    release = asyncio.Event()
    started: list = []

    async def handler(event):
        started.append(event.message_id)
        if event.message_id == "mA_rej":
            await release.wait()
            return None  # rejected while the peer events happen
        if event.message_id == "mF":
            return "replyF"
        return "replyB [[react:👍]]"

    a.set_message_handler(handler)
    del a.handle_message
    beeper.push(make_msg(id="mA_rej", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: "mA_rej" in started, 5)
    beeper.push(make_msg(id="mB_ok", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN,
                         mentions=[BOT], text="안녕"))
    assert await until(lambda: any(s["text"] == "replyB" for s in beeper.sends), 5)
    beeper.send_status = 400  # the next peer send is refused: the retry scope must not cover mA_rej
    beeper.push(make_msg(id="mF", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: any(s.get("replyToMessageID") == "mF" for s in beeper.sends), 5)
    release.set()
    assert await until(lambda: any(r[0] == "del" and r[2] == "mA_rej" for r in beeper.reactions), 5)
    beeper.send_status = 200
    await a.send(GROUP, "마무리", reply_to="mF")  # anchored: finalizes mF only
    hearts = [r[2] for r in beeper.reactions if r[0] == "add" and r[3] == "❤️"]
    assert hearts == ["mF"]  # the rejected sibling collected nothing; the retry finalizes mF
    # The sibling's failed send must not leak its retry mark to mA_rej: if it
    # did, mA_rej's entry would survive its turn-end cleanup and keep its ✅.
    assert ("del", GROUP, "mA_rej", "✅") in beeper.reactions


async def test_handler_exception_notice_consumes_nothing(beeper):
    a = beeper.make()
    await a.connect()
    release = asyncio.Event()

    async def handler(event):
        if event.message_id == "mA":
            await release.wait()
            return None  # rejected at turn end
        raise RuntimeError("boom")  # mE: the failing turn's notice is unanchored

    a.set_message_handler(handler)
    del a.handle_message
    beeper.push(make_msg(id="mA", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: any(r[0] == "add" and r[3] == "✅" for r in beeper.reactions), 5)
    assert [(r[2], r[3]) for r in beeper.reactions if r[0] == "add"] == [("mA", "✅")]
    beeper.push(make_msg(id="mE", chatID=GROUP, timestamp=now_iso(), senderID=ADMIN,
                         mentions=[BOT], text="잡담"))
    assert await until(lambda: any(s["text"].startswith("⚠️") for s in beeper.sends), 5)
    notice = next(s for s in beeper.sends if s["text"].startswith("⚠️"))
    assert "replyToMessageID" not in notice  # the error notice itself is unanchored
    assert [r for r in beeper.reactions if r[2] == "mA"] == [("add", GROUP, "mA", "✅")]  # intact
    release.set()
    assert await until(lambda: any(r[0] == "del" and r[2] == "mA" for r in beeper.reactions), 5)
    assert [r for r in beeper.reactions if r[2] == "mA"] == \
        [("add", GROUP, "mA", "✅"), ("del", GROUP, "mA", "✅")]  # rejected turn: ack removed, never ❤️


async def test_rejected_turns_ack_is_removed_and_drain_stays_scoped(beeper):
    a = beeper.make()
    await a.connect()
    release = asyncio.Event()

    async def handler(event):
        if event.message_id == "m1":
            await release.wait()
            return None  # rejected; its typing ✅ (below) must be removed at turn end
        return "reply2 [[react:😆]]"

    a.set_message_handler(handler)
    del a.handle_message
    beeper.push(make_msg(id="m1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"),
                make_msg(id="m2", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="잡담"))
    # The REAL typing loop (typing_indicator defaults on) reaches send_typing
    # through status_metadata_for_turn on m1's own turn: wait for that ✅
    # observably — no private pending wait, no manual send_typing call.
    assert await until(lambda: any(r[0] == "add" and r[3] == "✅" for r in beeper.reactions), 5)
    assert [(r[2], r[3]) for r in beeper.reactions if r[0] == "add" and r[3] == "✅"] == \
        [("m1", "✅")]  # scoped: the sibling's entry is never acked by this turn's refresh
    # Event-driven second-look: wait for the REAL refresh loop to run a second
    # anchored cycle — an unscoped refresh would have acked m2's queued entry
    # by then (no fixed sleep).
    refreshes: list = []
    original_send_typing = a.send_typing

    async def _spy(chat_id, metadata=None):
        refreshes.append(metadata)
        await original_send_typing(chat_id, metadata=metadata)

    a.send_typing = _spy
    assert await until(lambda: sum(1 for m in refreshes
                                   if isinstance(m, dict) and m.get("reply_anchor") == "m1") >= 2, 5)
    assert [(r[2], r[3]) for r in beeper.reactions if r[0] == "add" and r[3] == "✅"] == \
        [("m1", "✅")]
    release.set()  # m1 rejected; m2 drains — its send may precede m1's cleanup
    assert await until(lambda: len(beeper.sends) == 1, 5)
    assert await until(lambda: any(r[0] == "del" and r[2] == "m1" for r in beeper.reactions), 5)
    assert await until(lambda: any(r[0] == "add" and r[2] == "m2" and r[3] == "😆"
                                   for r in beeper.reactions), 5)
    assert [r for r in beeper.reactions if r[2] == "m1"] == \
        [("add", GROUP, "m1", "✅"), ("del", GROUP, "m1", "✅")]  # ack added, then removed
    assert [(r[2], r[3]) for r in beeper.reactions
            if r[0] == "add" and r[2] == "m2" and r[3] != "✅"] == [("m2", "😆")]


async def test_failed_send_keeps_finalization_for_a_later_send(beeper):
    a = beeper.make()
    await a.connect()

    async def answering_handler(event):
        return "반가워"

    a.set_message_handler(answering_handler)
    del a.handle_message
    beeper.send_status = 400
    beeper.push(make_msg(id="fs1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: any(s["chat"] == GROUP for s in beeper.sends), 5)
    await background_done(a)  # turn ended, its send failed
    assert beeper.reactions == []  # nothing yet: the finalization is pending
    beeper.send_status = 200
    await a.send(GROUP, "다음", reply_to="fs1")  # anchored: finalizes fs1 only
    assert [r for r in beeper.reactions if r[0] == "add"] == \
        [("add", GROUP, "fs1", "❤️")]  # the later send completes it


async def test_stale_pending_entries_are_pruned(beeper, monkeypatch):
    clock = [1000.0]  # deterministic monotonic clock for the queued_at/TTL pair
    monkeypatch.setattr("beeper_bot.reactions.time",
                        SimpleNamespace(monotonic=lambda: clock[0]))
    a = beeper.make()
    await a.connect()
    beeper.push(make_msg(id="tt1", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: a.dispatched)  # fixture fake: accepted, no real pipeline
    clock[0] += 301.0  # the entry outlived the stale window (300s default)
    await a.send(GROUP, "답장", reply_to="tt1")  # anchored: only the stale entry could ride
    assert beeper.reactions == []  # the stale entry never rides the later send


async def test_unanchored_sends_never_consume_sibling_entries(beeper):
    a = beeper.make()
    await a.connect()
    release = asyncio.Event()
    started: list = []

    async def handler(event):
        started.append(event.message_id)
        if event.message_id == "mA":
            await release.wait()
        return "replyA [[react:😆]]"

    a.set_message_handler(handler)
    del a.handle_message
    beeper.push(make_msg(id="mA", chatID=GROUP, timestamp=now_iso(), senderID=FAMILY,
                         mentions=[BOT], text="고마워"))
    assert await until(lambda: "mA" in started, 5)
    # the in-flight turn's own typing loop acks mA (real status_metadata_for_turn path)
    assert await until(lambda: any(r[0] == "add" and r[3] == "✅" for r in beeper.reactions), 5)
    await a.send(GROUP, "🔧 도구 진행 중")  # unanchored progress-style send: consumes nothing
    assert any(s["text"] == "🔧 도구 진행 중" for s in beeper.sends)  # the send itself went out
    await a._handle_entry(make_msg(id="cmd1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=ADMIN, text="/bot status"))  # command reply: unanchored
    status_send = next((s for s in beeper.sends if "Room settings (group):" in s["text"]), None)
    assert status_send is not None  # the command reply was actually sent …
    assert "replyToMessageID" not in status_send  # … unanchored like the real command path
    assert [r for r in beeper.reactions if r[0] == "add" and r[2] == "mA"] == \
        [("add", GROUP, "mA", "✅")]  # no keyword ❤️ from the sibling sends …
    assert not any(r[0] == "del" and r[2] == "mA" for r in beeper.reactions)  # … and no early ✅ del
    release.set()
    assert await until(lambda: any(r[3] == "😆" for r in beeper.reactions), 5)
    assert [(r[2], r[3]) for r in beeper.reactions
            if r[0] == "add" and r[3] in ("😆", "❤️")] == [("mA", "😆")]  # the anchored reply lands


async def test_pending_reactions_are_bounded(beeper):
    a = beeper.make()
    await a.connect()
    for i in range(15):
        beeper.push(make_msg(id=f"cap{i}", chatID=GROUP, timestamp=now_iso(),
                             senderID=FAMILY, mentions=[BOT], text="안녕"))
    assert await until(lambda: len(a.dispatched) >= 15, 5)
    await a.send_typing(GROUP)
    assert len(beeper.reactions) == 10  # capped, oldest dropped


async def test_long_turn_keeps_its_ack_and_finalizes(beeper, monkeypatch):
    a = beeper.make()
    await a.connect()
    clock = [1000.0]
    monkeypatch.setattr("beeper_bot.reactions.time", SimpleNamespace(monotonic=lambda: clock[0]))
    await a._handle_entry(make_msg(id="long1", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="고마워"))
    await a.send_typing(GROUP, metadata={"reply_anchor": "long1"})
    assert ("add", GROUP, "long1", "✅") in beeper.reactions
    clock[0] = 1301.0  # the turn outlived the stale window (300s default)
    await a.send(GROUP, "답장 [[react:👍]]", reply_to="long1")
    assert await until(lambda: ("del", GROUP, "long1", "✅") in beeper.reactions)
    assert {r for r in beeper.reactions if r[2] == "long1"} == \
        {("add", GROUP, "long1", "✅"), ("del", GROUP, "long1", "✅"),
         ("add", GROUP, "long1", "👍")}


async def test_real_concurrent_turns_keep_markers_under_cap_and_ttl(beeper, monkeypatch):
    beeper.chats[GROUP] = {"id": GROUP, "type": "group", "title": "가족방",
                           "accountID": ACCOUNT,
                           "capabilities": {"allowedReactions": ["👍", "😆"]}}  # no ✅ key
    a = beeper.make(rooms={GROUP: {"access": "everyone"}})
    await a.connect()
    clock = [1000.0]
    monkeypatch.setattr("beeper_bot.reactions.time", SimpleNamespace(monotonic=lambda: clock[0]))
    release = asyncio.Event()
    started: list = []

    async def handler(event):
        started.append(event.message_id)
        await release.wait()
        return f"r{event.message_id} [[react:👍]]"

    a.set_message_handler(handler)
    del a.handle_message
    for i in range(12):  # twelve users → twelve concurrent sessions → twelve turns
        await a._handle_entry(make_msg(id=f"busy{i}", chatID=GROUP, timestamp=now_iso(),
                                       senderID=f"@u{i}:local-demochat.localhost",
                                       mentions=[BOT], text="잡담"))
        assert await until(lambda i=i: f"busy{i}" in started, 5)  # the turn really started
    clock[0] += 301.0  # every turn has outlived the stale window
    release.set()
    assert await until(lambda: sum(1 for s in beeper.sends
                                   if s["text"].startswith("rbusy")) == 12, 5)
    assert await until(lambda: sum(1 for r in beeper.reactions
                                   if r[0] == "add" and r[3] == "👍") == 12, 5)
    landed = [(r[2], r[3]) for r in beeper.reactions if r[0] == "add" and r[3] == "👍"]
    assert {m[0] for m in landed} == {f"busy{i}" for i in range(12)}  # each on its OWN message
    assert not any(r[3] == "✅" for r in beeper.reactions)  # the chat never advertised ✅


async def test_cap_eviction_removes_an_evicted_acks_confirmation(beeper, monkeypatch):
    a = beeper.make()
    await a.connect()
    monkeypatch.setattr("beeper_bot.reactions.time", SimpleNamespace(monotonic=lambda: 1000.0))
    await a._handle_entry(make_msg(id="cap0", chatID=GROUP, timestamp=now_iso(),
                                   senderID=FAMILY, mentions=[BOT], text="고마워"))
    await a.send_typing(GROUP, metadata={"reply_anchor": "cap0"})
    assert ("add", GROUP, "cap0", "✅") in beeper.reactions
    for i in range(1, 11):  # the 11th intake evicts the oldest entry: cap0
        await a._handle_entry(make_msg(id=f"cap{i}", chatID=GROUP, timestamp=now_iso(),
                                       senderID=FAMILY, mentions=[BOT], text="안녕"))
    assert await until(lambda: ("del", GROUP, "cap0", "✅") in beeper.reactions)
    assert ("del", GROUP, "cap0", "✅") in beeper.reactions  # the evicted ack lost its ✅
    await a.send(GROUP, "reply [[react:👍]]", reply_to="cap0")
    assert ("add", GROUP, "cap0", "👍") in beeper.reactions  # the marker rode the ghost


async def test_late_marker_does_not_cross_room_reenrollment(beeper):
    a = beeper.make(enroll_owner=True)
    await a.connect()

    async def inbound(mid, text):
        await a._handle_entry(make_msg(id=mid, chatID=GROUP, timestamp=now_iso(),
                                       senderID=ADMIN, mentions=[BOT], text=text))

    for i in range(11):
        await inbound(f"old{i}", "hello")
    await inbound("leave", "/bot leave")
    assert beeper.posted_leave == [GROUP]
    await inbound("new", "hello")
    assert a.dispatched[-1].message_id == "new"
    await a.send(GROUP, "[[react:👍]]", reply_to="old0")
    await a.send(GROUP, "[[react:👍]]", reply_to="new")
    assert beeper.reactions == [("add", GROUP, "new", "👍")]
