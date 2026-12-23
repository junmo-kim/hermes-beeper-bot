"""Build reports from collected records. Localize labels without changing period keys."""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .policy import parse_ts
from .i18n import DEFAULT_LANGUAGE, catalog

log = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "UTC"
WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6}

# Content heuristics, not output: they match collected message text in any
# language, so both locales' keywords live in the same patterns.
ACTION_PATTERN = re.compile(
    r"(해야|하면 해|할\s*일|필요|준비|챙겨|사야|가야|보내|확인|해결|마감|까지|언제|누가"
    r"|need to|todo|to-do|due|deadline|remind|remember to|follow up)", re.I)
DECISION_PATTERN = re.compile(
    r"(하기로|로 결정|결정했|로 정했|로 합의|으로 가자|로 하자|확정|의결|로 놀자|로 보내자"
    r"|decided|decision|agreed|confirmed|finalized|locked in)", re.I)

MAX_ITEMS_PER_ROOM = 5
MAX_ITEM_CHARS = 120


@dataclass(frozen=True)
class ReportPeriod:
    label: str
    since: datetime
    until: datetime
    key: Optional[str] = None  # scheduled reports dedup on this; on-demand has none


@dataclass(frozen=True)
class Schedule:
    kind: str  # "daily" | "weekly"
    at: time
    weekday: Optional[int] = None  # 0=monday, weekly only


def parse_clock(value) -> Optional[time]:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{1,2}:\d{2}", text):
        return None
    hour, minute = (int(part) for part in text.split(":"))
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def parse_reports(extra: dict) -> tuple:
    """``(schedules, tzinfo)`` from the ``reports`` config. An invalid schedule or
    timezone degrades to disabled/UTC with a warning: a typo never takes the
    platform down."""
    cfg = extra or {}
    name = str(cfg.get("timezone") or DEFAULT_TIMEZONE).strip()
    try:
        tz = ZoneInfo(name)
    except Exception:
        log.warning("beeper_bot: code=report_tz_invalid value=%s", name)
        name, tz = DEFAULT_TIMEZONE, ZoneInfo(DEFAULT_TIMEZONE)
    schedules = []
    daily = cfg.get("daily") or {}
    if daily.get("enabled"):
        at = parse_clock(daily.get("at", "08:00"))
        if at is None:
            log.warning("beeper_bot: code=report_daily_at_invalid value=%s", daily.get("at"))
        else:
            schedules.append(Schedule(kind="daily", at=at))
    weekly = cfg.get("weekly") or {}
    if weekly.get("enabled"):
        day = str(weekly.get("day") or "monday").strip().lower()
        at = parse_clock(weekly.get("at", "09:00"))
        if day not in WEEKDAYS or at is None:
            log.warning("beeper_bot: code=report_weekly_invalid day=%s at=%s",
                        weekly.get("day"), weekly.get("at"))
        else:
            schedules.append(Schedule(kind="weekly", at=at, weekday=WEEKDAYS[day]))
    return schedules, tz


def period_label(key, since, until, lang):
    _ = catalog(lang).gettext
    if key.startswith("daily:"):
        return _("Daily {date}").format(date=since.date())
    return _("Weekly {start}~{end}").format(start=since.date(), end=until.date() - timedelta(days=1))


def scheduled_period(schedule: Schedule, now_utc: datetime, tz: ZoneInfo,
                    lang: str = DEFAULT_LANGUAGE):
    """``(due, period)`` for one schedule at one instant.

    Due once the current week's/day's occurrence time has passed; the covered period
    is then the PREVIOUS completed day/week, so a report never describes a partial
    period. A gateway that was down at the scheduled time fires the latest pending
    occurrence on its next tick (the period key dedups it). The period LABEL is
    localized; the dedup key never changes language.
    """
    local = now_utc.astimezone(tz)
    if schedule.kind == "daily":
        due_date = local.date()
        period_day = due_date - timedelta(days=1)
        since = datetime(period_day.year, period_day.month, period_day.day, tzinfo=tz)
        end = since + timedelta(days=1)
        key = f"daily:{period_day.isoformat()}"
    else:
        weekday = schedule.weekday if schedule.weekday is not None else 0
        offset = (local.weekday() - weekday) % 7
        due_date = local.date() - timedelta(days=offset)
        due_week_monday = due_date - timedelta(days=weekday)
        period_monday = due_week_monday - timedelta(days=7)  # the week BEFORE the due occurrence
        iso = period_monday.isocalendar()
        since = datetime(period_monday.year, period_monday.month, period_monday.day, tzinfo=tz)
        end = since + timedelta(days=7)
        key = f"weekly:{iso[0]}-W{iso[1]:02d}"
    period = ReportPeriod(period_label(key, since, end, lang), since, end, key=key)
    due_at = datetime(due_date.year, due_date.month, due_date.day,
                      schedule.at.hour, schedule.at.minute, tzinfo=tz)
    return local >= due_at, period


def on_demand_period(now_utc: datetime, lang: str = DEFAULT_LANGUAGE) -> ReportPeriod:
    now = now_utc.astimezone(timezone.utc)
    return ReportPeriod(catalog(lang).gettext("Last 24 hours"), now - timedelta(hours=24), now)


def _fmt_clock(ts: datetime, tz: ZoneInfo) -> str:
    return ts.astimezone(tz).strftime("%H:%M")


def _candidate_lines(records: list, pattern: re.Pattern, tz: ZoneInfo) -> list:
    """The most recent matching records (newest first scanned, chronological output)."""
    found = []
    for record in reversed(records):
        text = " ".join(str(record.get("text") or "").split())
        if not text or not pattern.search(text):
            continue
        sender = record.get("senderName") or record.get("sender") or "?"
        ts = parse_ts(record.get("ts"))
        when = _fmt_clock(ts, tz) if ts else "??:??"
        found.append(f"  - {text[:MAX_ITEM_CHARS]} ({sender} {when})")
        if len(found) >= MAX_ITEMS_PER_ROOM:
            break
    found.reverse()
    return found


def build_report(period: ReportPeriod, rooms: dict, tz: ZoneInfo, tz_name: str,
                lang: str = DEFAULT_LANGUAGE) -> Optional[str]:
    """Format one report. *rooms* maps room id → records inside the period (the
    grouped output of :meth:`collection.CollectedStore.messages`). Returns ``None``
    when nothing was collected inside the period."""
    translations = catalog(lang)
    _ = translations.gettext
    ngettext = translations.ngettext
    rooms = {room: recs for room, recs in (rooms or {}).items() if recs}
    if not rooms:
        return None
    total = sum(len(recs) for recs in rooms.values())
    messages = ngettext("{count} message collected", "{count} messages collected", total)
    room_count = ngettext("{count} room", "{count} rooms", len(rooms))
    lines = [_("[BeeperBot report] {period} ({tz})").format(period=period.label, tz=tz_name),
             _("{messages} · {rooms}").format(messages=messages.format(count=total),
                                               rooms=room_count.format(count=len(rooms)))]
    ordered = sorted(rooms.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for room, records in ordered:
        records = sorted(records, key=lambda r: str(r.get("ts")))
        name = next((str(r.get("roomName")) for r in reversed(records) if r.get("roomName")), None)
        lines.append("")
        room_line = ngettext("■ {name} — {count} message", "■ {name} — {count} messages", len(records))
        lines.append(room_line.format(name=name or room, count=len(records)))
        talkers = Counter((r.get("senderName") or r.get("sender") or "?") for r in records)
        who, count = talkers.most_common(1)[0]
        top = ngettext("- Top talker: {who} ({count} message)", "- Top talker: {who} ({count} messages)", count)
        lines.append(top.format(who=who, count=count))
        stamps = [t for t in (parse_ts(r.get("ts")) for r in records) if t]
        if stamps:
            lo, hi = min(stamps).astimezone(tz), max(stamps).astimezone(tz)
            if lo.date() != hi.date():
                # a window spanning days (weekly reports) shows its dates too:
                # bare HH:MM~HH:MM across midnight reads as a reversed range
                rng = "{}~{}".format(lo.strftime("%m-%d %H:%M"), hi.strftime("%m-%d %H:%M"))
            else:
                rng = "{}~{}".format(lo.strftime("%H:%M"), hi.strftime("%H:%M"))
            lines.append(_("- Active window: {range}").format(range=rng))
        actions = _candidate_lines(records, ACTION_PATTERN, tz)
        if actions:
            lines.append(_("- Action item candidates:"))
            lines.extend(actions)
        decisions = _candidate_lines(records, DECISION_PATTERN, tz)
        if decisions:
            lines.append(_("- Decision candidates:"))
            lines.extend(decisions)
    return "\n".join(lines)