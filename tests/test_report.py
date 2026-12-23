"""Reports: timezone-bound schedules, collected-data-only formatting, and the
bounded aux state (alerted ids, reported keys)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from beeper_bot.report import (ACTION_PATTERN, DECISION_PATTERN, Schedule, build_report,
                               on_demand_period, parse_clock, parse_reports, scheduled_period)
from beeper_bot.state import MAX_ALERT_IDS, AuxState

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)  # Sun 12:00 UTC = Sun 21:00 KST


def record(mid, room="!family:s", minutes_ago=0, sender="엄마", text="말", name="가족방", **kw):
    rec = {"room": room, "roomName": name, "id": mid, "sender": sender + ":s",
           "senderName": sender,
           "ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(), "text": text}
    rec.update(kw)
    return rec


@pytest.mark.parametrize("value,expected", [
    ("08:00", (8, 0)), ("23:59", (23, 59)), ("0:30", (0, 30)),
    ("8:0", None), ("24:00", None), ("08:60", None), ("", None), (None, None), ("eight", None),
])
def test_parse_clock(value, expected):
    clock = parse_clock(value)
    if expected is None:
        assert clock is None
    else:
        assert (clock.hour, clock.minute) == expected


def test_parse_reports_defaults_and_validation(caplog):
    schedules, tz = parse_reports({})
    assert schedules == [] and tz.key == "UTC"
    schedules, tz = parse_reports({"timezone": "Asia/Seoul",
                                   "daily": {"enabled": True, "at": "08:00"},
                                   "weekly": {"enabled": True, "day": "MONDAY", "at": "9:00"}})
    assert tz.key == "Asia/Seoul"
    assert schedules == [Schedule(kind="daily", at=parse_clock("08:00")),
                         Schedule(kind="weekly", at=parse_clock("09:00"), weekday=0)]
    # invalid pieces degrade to disabled with a warning, never crash
    with caplog.at_level("WARNING"):
        schedules, tz = parse_reports({"timezone": "Mars/Olympus",
                                       "daily": {"enabled": True, "at": "half past"},
                                       "weekly": {"enabled": True, "day": "funday", "at": "09:00"}})
    assert tz.key == "UTC" and schedules == []
    assert "report_tz_invalid" in caplog.text and "report_daily_at_invalid" in caplog.text
    # disabled schedules stay out
    assert parse_reports({"daily": {"enabled": False, "at": "08:00"}})[0] == []


DAILY = Schedule(kind="daily", at=parse_clock("08:00"))
WEEKLY = Schedule(kind="weekly", at=parse_clock("09:00"), weekday=0)  # monday


def test_daily_period_is_the_previous_completed_day():
    due, period = scheduled_period(DAILY, NOW, KST)
    assert due is True  # Sun 21:00 KST >= Sun 08:00
    assert period.key == "daily:2026-12-19"  # KST "today" is Dec 20; yesterday is Dec 19
    assert period.since == datetime(2026, 12, 19, 0, 0, tzinfo=KST)
    assert period.until == datetime(2026, 12, 20, 0, 0, tzinfo=KST)
    # before the daily hour the occurrence has not fired yet
    early = datetime(2026, 12, 20, 7, 0, tzinfo=KST).astimezone(timezone.utc)
    due, _ = scheduled_period(DAILY, early, KST)
    assert due is False


def test_daily_catchup_fires_the_latest_pending_period_once():
    # gateway down since Friday; first Monday tick fires Monday's report over Sunday
    monday_10am = datetime(2026, 12, 21, 10, 0, tzinfo=KST).astimezone(timezone.utc)
    due, period = scheduled_period(DAILY, monday_10am, KST)
    assert due and period.key == "daily:2026-12-20"


def test_weekly_period_is_the_previous_iso_week():
    # NOW is Sunday KST: this week's Monday occurrence (Dec 14 09:00) has passed,
    # so the covered period is the week before it (Dec 7 ~ Dec 13)
    due, period = scheduled_period(WEEKLY, NOW, KST)
    assert due is True
    assert period.key == "weekly:2026-W50"
    assert period.since == datetime(2026, 12, 7, 0, 0, tzinfo=KST)
    assert period.until == datetime(2026, 12, 14, 0, 0, tzinfo=KST)
    # Monday before the scheduled hour: not due yet
    monday_8am = datetime(2026, 12, 21, 8, 0, tzinfo=KST).astimezone(timezone.utc)
    due, _ = scheduled_period(WEEKLY, monday_8am, KST)
    assert due is False
    # Monday after the hour: due, covering the week that just ended
    monday_10am = datetime(2026, 12, 21, 10, 0, tzinfo=KST).astimezone(timezone.utc)
    due, period = scheduled_period(WEEKLY, monday_10am, KST)
    assert due and period.key == "weekly:2026-W51"


def test_on_demand_period_is_a_24h_window_without_a_key():
    period = on_demand_period(NOW)
    assert period.key is None
    assert period.until - period.since == timedelta(hours=24)
    assert period.since <= NOW - timedelta(hours=24) + timedelta(microseconds=1)


PERIOD = on_demand_period(NOW)


def test_period_labels_localize_but_keys_do_not():
    """The visible period label follows the configured language; the dedup key
    never changes language, so a locale switch cannot duplicate or lose a report."""
    _due, period_en = scheduled_period(DAILY, NOW, KST)
    _due, period_ko = scheduled_period(DAILY, NOW, KST, "ko")
    assert period_en.label.startswith("Daily ")
    assert period_ko.label.startswith("일간 ")
    assert period_en.key == period_ko.key
    assert on_demand_period(NOW).label == "Last 24 hours"
    assert on_demand_period(NOW, "ko").label == "최근 24시간"


def test_build_report_empty_is_none():
    assert build_report(PERIOD, {}, KST, "Asia/Seoul") is None
    assert build_report(PERIOD, {"!r:s": []}, KST, "Asia/Seoul") is None


def test_build_report_contents():
    rooms = {
        "!family:s": [
            record("a", minutes_ago=200, text="점심 뭐 먹지?"),
            record("b", minutes_ago=120, sender="오너", text="장보기 해야 함"),
            record("c", minutes_ago=60, text="주말에 할머니 뵙기로 하자"),
            record("d", minutes_ago=30, text="ㅋㅋ"),
        ],
        "!work:s": [record("e", room="!work:s", name="업무방", minutes_ago=10)],
    }
    text = build_report(PERIOD, rooms, KST, "Asia/Seoul")
    assert text.startswith("[BeeperBot report] Last 24 hours (Asia/Seoul)")
    assert "5 messages collected · 2 rooms" in text
    family_at = text.index("■ 가족방 — 4 messages")  # stored roomName wins over the room id
    work_at = text.index("■ 업무방 — 1 message")  # singular unit, both locales' shape
    assert family_at < work_at  # busiest room first
    assert "- Top talker: 엄마 (3 messages)" in text
    assert "- Active window:" in text
    actions = text.split("Action item candidates:")[1].split("Decision candidates:")[0]
    assert "장보기 해야 함 (오너" in actions and "주말에" not in actions
    decisions = text.split("Decision candidates:")[1]
    assert "주말에 할머니 뵙기로 하자 (엄마" in decisions and "장보기" not in decisions


def test_build_report_korean_locale():
    rooms = {"!family:s": [record("a", minutes_ago=60, text="장보기 해야 함"),
                           record("b", minutes_ago=30, text="주말에 뵙기로 하자")]}
    ko_period = on_demand_period(NOW, "ko")  # the period label localizes at creation
    assert ko_period.label == "최근 24시간"
    text = build_report(ko_period, rooms, KST, "Asia/Seoul", lang="ko")
    assert text.startswith("[BeeperBot 리포트] 최근 24시간 (Asia/Seoul)")
    assert "수집된 메시지 2건 · 방 1개" in text
    assert "■ 가족방 — 2건" in text
    assert "- 최다 발화: 엄마 2건" in text
    assert "- 할 일 후보:" in text and "- 결정 후보:" in text


def test_build_report_english_heuristics_match_english_text():
    """The content heuristics are language-neutral: English messages feed the
    same action/decision sections as Korean ones."""
    assert ACTION_PATTERN.search("need to buy groceries") and ACTION_PATTERN.search("due Friday")
    assert DECISION_PATTERN.search("we decided to go") and DECISION_PATTERN.search("agreed on Friday")
    recs = [record("a", sender="Mom", text="need to buy groceries"),
            record("b", sender="Mom", text="we decided to go Saturday")]
    text = build_report(PERIOD, {"!family:s": recs}, KST, "UTC")
    actions = text.split("Action item candidates:")[1].split("Decision candidates:")[0]
    assert "need to buy groceries (Mom" in actions
    assert "we decided to go Saturday" in text.split("Decision candidates:")[1]


def test_build_report_caps_and_truncates_candidates():
    recs = [record(f"m{i}", minutes_ago=100 - i, text=f"이것은 아주 긴 할 일 문장 {i} " + "짝" * 200)
            for i in range(9)]
    text = build_report(PERIOD, {"!r:s": recs}, KST, "UTC")
    section = text.split("Action item candidates:")[1]
    assert section.count("  - ") == 5  # capped at five
    longest = max(line for line in section.splitlines() if line.startswith("  - "))
    assert len(longest) <= 5 + 120 + len(" (엄마 00:00)")  # item text truncated to 120


def test_build_report_without_names_falls_back_to_room_id():
    recs = [{"room": "!r:s", "roomName": None, "id": "x", "sender": "", "senderName": "",
             "ts": NOW.isoformat(), "text": "확인 필요"}]
    text = build_report(PERIOD, {"!r:s": recs}, KST, "UTC")
    assert "■ !r:s — 1 message" in text  # the room id is the last-resort display name
    assert "- Top talker: ? (1 message)" in text  # an unknown sender degrades, never crashes


def test_action_and_decision_patterns():
    assert ACTION_PATTERN.search("장보기 해야 함") and ACTION_PATTERN.search("내일까지 필요해")
    assert DECISION_PATTERN.search("주말에 뵙기로 하자") and DECISION_PATTERN.search("일요일로 결정")
    assert ACTION_PATTERN.search("그냥 잡담") is None


def test_aux_state_dedup_and_reload(tmp_path):
    state = AuxState(tmp_path)
    assert state.alerted("acc", "m1") is False
    state.mark_alerted("acc", "m1")
    assert state.alerted("acc", "m1") is True
    assert state.alerted("acc2", "m1") is False  # accounts are isolated
    state.mark_reported("acc", "daily:2026-12-19")
    assert state.reported("acc", "daily:2026-12-19") and not state.reported("acc", "daily:2026-12-18")
    reloaded = AuxState(tmp_path)  # keys survive a restart: no duplicate reports
    assert reloaded.alerted("acc", "m1") and reloaded.reported("acc", "daily:2026-12-19")
    assert (tmp_path / "aux-state.json").stat().st_mode & 0o777 == 0o600


def test_aux_state_bounded_lists(tmp_path):
    state = AuxState(tmp_path)
    for i in range(MAX_ALERT_IDS + 50):
        state.mark_alerted("acc", f"m{i}")
    # observable cutoff boundaries only: exactly the oldest 50 rolled off, the
    # boundary ids themselves and the newest stay (no _data shape assertions)
    assert state.alerted("acc", "m0") is False
    assert state.alerted("acc", "m49") is False  # the oldest 50 are gone …
    assert state.alerted("acc", "m50") is True   # … the cutoff boundary itself survives
    assert state.alerted("acc", f"m{MAX_ALERT_IDS + 49}") is True  # the newest stays
    for i in range(150):
        state.mark_reported("acc", f"k{i}")
    assert state.reported("acc", "k49") is False and state.reported("acc", "k50") is True
    assert state.reported("acc", "k149") is True  # the same bounded window for reports


def test_aux_state_corrupt_raises_and_io_failure_rolls_back(tmp_path):
    (tmp_path / "aux-state.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        AuxState(tmp_path)
    (tmp_path / "aux-state.json").unlink()
    state = AuxState(tmp_path)
    state.mark_alerted("acc", "m1")
    before = (tmp_path / "aux-state.json").read_text(encoding="utf-8")
    with patch("beeper_bot.rooms.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            state.mark_alerted("acc", "m2")
    assert state.alerted("acc", "m2") is False  # failed write grants no runtime state
    assert (tmp_path / "aux-state.json").read_text(encoding="utf-8") == before  # bytes untouched
    state.mark_alerted("acc", "m2")  # a later success commits
    assert AuxState(tmp_path).alerted("acc", "m2")


def test_weekly_period_label_has_clean_dates():
    from beeper_bot.report import Schedule, parse_clock, scheduled_period
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)  # Tue 21:00 KST
    schedule = Schedule(kind="weekly", at=parse_clock("09:00"), weekday=0)
    _due, period = scheduled_period(schedule, now, KST)
    assert period.label == "Weekly 2026-12-14~2026-12-20"
    assert "T00:00:00" not in period.label


def test_active_window_spans_dates_when_multiday():
    from beeper_bot.report import ReportPeriod, build_report
    period = ReportPeriod("W", datetime(2026, 12, 20, 14, 45, tzinfo=timezone.utc),
                          datetime(2026, 12, 21, 16, 15, tzinfo=timezone.utc))
    recs = [
        {"room": "!r:s", "roomName": "방", "id": "1", "sender": "f:s", "senderName": "엄마",
         "ts": "2026-12-20T23:50:00+09:00", "text": "첫 메시지"},
        {"room": "!r:s", "roomName": "방", "id": "2", "sender": "f:s", "senderName": "엄마",
         "ts": "2026-12-21T01:15:00+09:00", "text": "새벽 메시지"},
    ]
    text = build_report(period, {"!r:s": recs}, KST, "Asia/Seoul")
    assert "- Active window: 12-20 23:50~12-21 01:15" in text

    same_day = [dict(recs[0], ts="2026-12-20T23:50:00+09:00"),
                dict(recs[1], ts="2026-12-20T23:55:00+09:00")]
    text2 = build_report(period, {"!r:s": same_day}, KST, "Asia/Seoul")
    assert "- Active window: 23:50~23:55" in text2


def test_aux_pending_reports_roundtrip_and_corruption(tmp_path):
    from beeper_bot.state import MAX_REPORT_KEYS, AuxState

    store = AuxState(tmp_path)
    store.set_pending_report("acct", "daily:2026-12-20", "12월 20일 보고서",
                             "2026-12-19T15:00:00+00:00", "2026-12-20T15:00:00+00:00")
    reopened = AuxState(tmp_path)                        # same file = new process
    assert reopened.pending_reports("acct") == {
        "daily:2026-12-20": {"label": "12월 20일 보고서",
                             "since": "2026-12-19T15:00:00+00:00",
                             "until": "2026-12-20T15:00:00+00:00"}}
    reopened.clear_pending_report("acct", "daily:2026-12-20")
    assert AuxState(tmp_path).pending_reports("acct") == {}
    reopened.clear_pending_report("acct", "daily:2026-12-20")  # idempotent no-op

    big = AuxState(tmp_path / "big")
    for i in range(MAX_REPORT_KEYS + 10):
        big.set_pending_report("acct", f"daily:{i}", "l", "s", "u")
    assert len(big.pending_reports("acct")) == MAX_REPORT_KEYS
    assert "daily:0" not in big.pending_reports("acct")   # the oldest are dropped

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "aux-state.json").write_text(json.dumps(
        {"version": 1, "accounts": {"acct": {
            "alerted": [], "reports": [], "recovery": {},
            "pending": {"good": {"label": "l", "since": "s", "until": "u"},
                        "half": {"label": "l", "since": "s"}}}}}))
    assert set(AuxState(corrupt).pending_reports("acct")) == {"good"}
