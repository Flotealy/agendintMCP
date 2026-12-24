"""Smart schedule intelligence (period parsing, summaries, now/next, free slots, iCal)."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from agendint.models import Calendar, Event

PARIS_TZ = ZoneInfo("Europe/Paris")
MAX_RANGE_DAYS = 185

_FRENCH_WEEKDAYS = (
    "Lundi",
    "Mardi",
    "Mercredi",
    "Jeudi",
    "Vendredi",
    "Samedi",
    "Dimanche",
)


def now_paris() -> datetime:
    """Return current timezone-aware datetime in Europe/Paris."""
    return datetime.now(PARIS_TZ)


def normalize_text(text: str) -> str:
    """Lowercase and strip Unicode combining accents for forgiving search."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _parse_iso_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Date invalide pour '{label}': {value!r} (format attendu: YYYY-MM-DD).") from exc


def _parse_hhmm(value: str) -> Optional[time]:
    if not value:
        return None
    cleaned = value.strip().replace("h", ":").replace("H", ":")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", cleaned)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return time(hour=hh, minute=mm)


def resolve_period(
    period: str = "this_week",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
) -> tuple[date, date]:
    """Resolve a human period preset or explicit ISO range into ``(start, end)``."""
    ref = (now.astimezone(PARIS_TZ) if now and now.tzinfo else (now or now_paris())).date()

    if start_date or end_date:
        if not start_date and end_date:
            end = _parse_iso_date(end_date, "end_date")
            start = end
        elif start_date and not end_date:
            start = _parse_iso_date(start_date, "start_date")
            end = start
        else:
            start = _parse_iso_date(start_date or "", "start_date")
            end = _parse_iso_date(end_date or "", "end_date")
    else:
        key = (period or "this_week").strip().lower().replace("-", "_").replace(" ", "_")
        if key == "today":
            start = end = ref
        elif key == "tomorrow":
            start = end = ref + timedelta(days=1)
        elif key in ("this_week", "week"):
            start = ref - timedelta(days=ref.weekday())
            end = start + timedelta(days=6)
        elif key == "next_week":
            start = ref - timedelta(days=ref.weekday()) + timedelta(days=7)
            end = start + timedelta(days=6)
        elif key in ("this_month", "month"):
            start = ref.replace(day=1)
            if start.month == 12:
                next_month = date(start.year + 1, 1, 1)
            else:
                next_month = date(start.year, start.month + 1, 1)
            end = next_month - timedelta(days=1)
        elif key == "next_7_days":
            start = ref
            end = ref + timedelta(days=6)
        elif key == "next_14_days":
            start = ref
            end = ref + timedelta(days=13)
        else:
            raise ValueError(
                f"Période inconnue: {period!r}. Valeurs acceptées: today, tomorrow, "
                "this_week, next_week, this_month, next_7_days, next_14_days, custom."
            )

    if start > end:
        raise ValueError(
            f"La date de début ({start.isoformat()}) est postérieure à la date de fin ({end.isoformat()})."
        )
    span_days = (end - start).days + 1
    if span_days > MAX_RANGE_DAYS:
        raise ValueError(
            f"Plage demandée trop large ({span_days} jours). Maximum autorisé: {MAX_RANGE_DAYS} jours "
            "afin d'éviter de spammer SI-Écoles."
        )
    return start, end


def iter_year_months(start_date: date, end_date: date) -> list[tuple[int, int]]:
    """Return every ``(year, month)`` overlapping ``[start_date, end_date]``."""
    months: list[tuple[int, int]] = []
    year, month = start_date.year, start_date.month
    while (year, month) <= (end_date.year, end_date.month):
        months.append((year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return months


def is_cancelled(event: Event) -> bool:
    """Return True when the event status indicates cancellation."""
    if not event.status:
        return False
    return "annul" in normalize_text(event.status)


def event_bounds(event: Event, tz: ZoneInfo = PARIS_TZ) -> Optional[tuple[datetime, datetime]]:
    """Return timezone-aware ``(start_dt, end_dt)`` or None if unparseable."""
    try:
        evt_date = date.fromisoformat(event.date)
    except ValueError:
        return None
    start_t = _parse_hhmm(event.start_time)
    end_t = _parse_hhmm(event.end_time)
    if start_t is None or end_t is None:
        return None
    start_dt = datetime.combine(evt_date, start_t, tzinfo=tz)
    end_dt = datetime.combine(evt_date, end_t, tzinfo=tz)
    if end_dt < start_dt:
        return None
    return start_dt, end_dt


def event_duration_minutes(event: Event) -> Optional[int]:
    """Return event duration in minutes, or None if start/end times are missing."""
    bounds = event_bounds(event)
    if bounds is None:
        return None
    start_dt, end_dt = bounds
    return int((end_dt - start_dt).total_seconds() // 60)


def sort_events(events: Iterable[Event]) -> list[Event]:
    """Sort events chronologically by date, start time, end time, and name."""
    def _key(evt: Event) -> tuple[str, str, str, str]:
        return (evt.date or "", evt.start_time or "", evt.end_time or "", evt.name or "")

    return sorted(events, key=_key)


def format_event(event: Event, *, include_learners: bool = False) -> dict:
    """Format an Event into a clean JSON-serializable dictionary."""
    day_of_week = None
    try:
        evt_date = date.fromisoformat(event.date)
        day_of_week = _FRENCH_WEEKDAYS[evt_date.weekday()]
    except ValueError:
        pass

    data: dict = {
        "id": event.id,
        "calendar_id": event.calendar_id,
        "date": event.date,
        "day_of_week": day_of_week,
        "start_time": event.start_time,
        "end_time": event.end_time,
        "duration_minutes": event_duration_minutes(event),
        "name": event.name,
        "type": event.type,
        "room": event.room,
        "status": event.status,
        "is_cancelled": is_cancelled(event),
        "details_loaded": event.details_loaded,
    }
    if event.details_loaded:
        data["trainers"] = event.trainers or []
        data["groups"] = event.groups or []
        data["author"] = event.author
        data["projects"] = event.projects
        if include_learners or event.learners is not None:
            data["learners"] = event.learners or []
    return data


def summarize_events(events: Iterable[Event]) -> dict:
    """Compute counts and total active hours grouped by day and by event type."""
    event_list = sort_events(events)
    total_events = len(event_list)
    cancelled_count = 0
    active_minutes = 0
    by_day: dict[str, dict] = defaultdict(lambda: {"count": 0, "cancelled_count": 0, "minutes": 0})
    by_type: dict[str, dict] = defaultdict(lambda: {"count": 0, "minutes": 0})

    for evt in event_list:
        cancelled = is_cancelled(evt)
        duration = event_duration_minutes(evt) or 0
        if cancelled:
            cancelled_count += 1
            by_day[evt.date]["cancelled_count"] += 1
            continue
        active_minutes += duration
        by_day[evt.date]["count"] += 1
        by_day[evt.date]["minutes"] += duration
        evt_type = evt.type or "AUTRE"
        by_type[evt_type]["count"] += 1
        by_type[evt_type]["minutes"] += duration

    per_day = [
        {
            "date": day_str,
            "active_count": stats["count"],
            "cancelled_count": stats["cancelled_count"],
            "active_hours": round(stats["minutes"] / 60.0, 2),
        }
        for day_str, stats in sorted(by_day.items())
    ]
    per_type = {
        evt_type: {
            "count": stats["count"],
            "hours": round(stats["minutes"] / 60.0, 2),
        }
        for evt_type, stats in sorted(by_type.items(), key=lambda kv: (-kv[1]["minutes"], kv[0]))
    }

    return {
        "total_events": total_events,
        "active_count": total_events - cancelled_count,
        "cancelled_count": cancelled_count,
        "total_active_hours": round(active_minutes / 60.0, 2),
        "by_day": per_day,
        "by_type": per_type,
    }


def compute_now_and_next(events: Iterable[Event], now: Optional[datetime] = None) -> dict:
    """Identify current class, next upcoming class, and remaining classes today."""
    ref = now.astimezone(PARIS_TZ) if now and now.tzinfo else (now.replace(tzinfo=PARIS_TZ) if now else now_paris())
    today = ref.date()
    tomorrow = today + timedelta(days=1)

    ordered = sort_events(events)
    current_entry: Optional[tuple[Event, datetime, datetime]] = None
    next_entry: Optional[tuple[Event, datetime, datetime]] = None
    remaining_today: list[Event] = []
    today_cancelled: list[Event] = []
    day_end_dt: Optional[datetime] = None

    for evt in ordered:
        bounds = event_bounds(evt)
        if bounds is None:
            continue
        start_dt, end_dt = bounds
        if is_cancelled(evt):
            if start_dt.date() == today:
                today_cancelled.append(evt)
            continue

        if start_dt.date() == today:
            if day_end_dt is None or end_dt > day_end_dt:
                day_end_dt = end_dt
            if end_dt > ref:
                remaining_today.append(evt)

        if start_dt <= ref < end_dt and current_entry is None:
            current_entry = (evt, start_dt, end_dt)
        elif start_dt > ref and next_entry is None:
            next_entry = (evt, start_dt, end_dt)

    current_payload = None
    if current_entry is not None:
        evt, _, end_dt = current_entry
        current_payload = {
            "event": format_event(evt),
            "minutes_remaining": max(0, int((end_dt - ref).total_seconds() // 60)),
        }

    next_payload = None
    if next_entry is not None:
        evt, start_dt, _ = next_entry
        next_payload = {
            "event": format_event(evt),
            "starts_in_minutes": max(0, int((start_dt - ref).total_seconds() // 60)),
            "is_today": start_dt.date() == today,
            "is_tomorrow": start_dt.date() == tomorrow,
        }

    return {
        "reference_time": ref.isoformat(),
        "timezone": str(PARIS_TZ),
        "current_event": current_payload,
        "next_event": next_payload,
        "remaining_today": [format_event(e) for e in remaining_today],
        "day_end_time": day_end_dt.strftime("%H:%M") if day_end_dt else None,
        "cancelled_today_count": len(today_cancelled),
        "cancelled_today": [format_event(e) for e in today_cancelled],
    }


def filter_events(
    events: Iterable[Event],
    *,
    query: Optional[str] = None,
    event_types: Optional[list[str]] = None,
    only_cancelled: bool = False,
    include_cancelled: bool = True,
) -> list[Event]:
    """Filter events with accent- and case-insensitive matching."""
    norm_query = normalize_text(query) if query else ""
    norm_types = {normalize_text(t) for t in event_types if t and t.strip()} if event_types else set()

    results: list[Event] = []
    for evt in sort_events(events):
        cancelled = is_cancelled(evt)
        if only_cancelled and not cancelled:
            continue
        if not include_cancelled and not only_cancelled and cancelled:
            continue
        if norm_types and normalize_text(evt.type) not in norm_types:
            continue
        if norm_query:
            haystack_parts = [
                evt.name or "",
                evt.room or "",
                evt.type or "",
                evt.status or "",
                evt.author or "",
                evt.projects or "",
                " ".join(evt.trainers or []),
                " ".join(evt.groups or []),
            ]
            if norm_query not in normalize_text(" ".join(haystack_parts)):
                continue
        results.append(evt)
    return results


def compute_free_slots(
    events: Iterable[Event],
    start_date: date,
    end_date: date,
    *,
    day_start: str = "08:00",
    day_end: str = "19:00",
    min_duration_minutes: int = 60,
    include_weekends: bool = False,
) -> list[dict]:
    """Compute merged busy intervals and free availability windows per day."""
    ws = _parse_hhmm(day_start)
    we = _parse_hhmm(day_end)
    if ws is None or we is None or ws >= we:
        raise ValueError(f"Fenêtre horaire invalide: {day_start!r} - {day_end!r} (format HH:MM).")
    min_dur = max(1, int(min_duration_minutes))

    busy_by_day: dict[date, list[tuple[int, int]]] = defaultdict(list)
    window_start_m = ws.hour * 60 + ws.minute
    window_end_m = we.hour * 60 + we.minute

    for evt in events:
        if is_cancelled(evt):
            continue
        bounds = event_bounds(evt)
        if bounds is None:
            continue
        s_dt, e_dt = bounds
        if not (start_date <= s_dt.date() <= end_date):
            continue
        s_m = max(window_start_m, s_dt.hour * 60 + s_dt.minute)
        e_m = min(window_end_m, e_dt.hour * 60 + e_dt.minute)
        if e_m > s_m:
            busy_by_day[s_dt.date()].append((s_m, e_m))

    def _fmt_m(minutes: int) -> str:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    output: list[dict] = []
    curr = start_date
    while curr <= end_date:
        if not include_weekends and curr.weekday() >= 5:
            curr += timedelta(days=1)
            continue

        raw_intervals = sorted(busy_by_day.get(curr, []))
        merged: list[tuple[int, int]] = []
        for s_m, e_m in raw_intervals:
            if merged and s_m <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e_m))
            else:
                merged.append((s_m, e_m))

        slots: list[dict] = []
        cursor = window_start_m
        busy_minutes = 0
        free_minutes = 0
        for s_m, e_m in merged:
            busy_minutes += e_m - s_m
            if s_m - cursor >= min_dur:
                dur = s_m - cursor
                slots.append({"start": _fmt_m(cursor), "end": _fmt_m(s_m), "duration_minutes": dur})
                free_minutes += dur
            cursor = max(cursor, e_m)
        if window_end_m - cursor >= min_dur:
            dur = window_end_m - cursor
            slots.append({"start": _fmt_m(cursor), "end": _fmt_m(window_end_m), "duration_minutes": dur})
            free_minutes += dur

        output.append(
            {
                "date": curr.isoformat(),
                "day_of_week": _FRENCH_WEEKDAYS[curr.weekday()],
                "busy_minutes": busy_minutes,
                "free_minutes": free_minutes,
                "free_slots": slots,
            }
        )
        curr += timedelta(days=1)

    return output


def match_user_calendar(
    calendars: list[Calendar],
    *,
    preferred_id: Optional[str] = None,
    cas_username: Optional[str] = None,
    cas_attributes: Optional[dict[str, list[str]]] = None,
) -> Optional[Calendar]:
    """Heuristically pick the user's own calendar from the available list."""
    if not calendars:
        return None

    if preferred_id:
        for cal in calendars:
            if cal.id == preferred_id:
                return cal

    user_cals = [c for c in calendars if c.id.startswith("USR") or c.category == "Utilisateurs"]
    if len(user_cals) == 1:
        return user_cals[0]

    candidates = user_cals if user_cals else calendars
    attrs = cas_attributes or {}

    tokens: list[str] = []
    for key in ("cn", "displayName", "sn", "givenName", "uid"):
        for val in attrs.get(key, []):
            norm = normalize_text(val)
            if norm:
                tokens.append(norm)
    if cas_username:
        norm_user = normalize_text(cas_username)
        if norm_user:
            tokens.append(norm_user)

    if tokens:
        best_cal: Optional[Calendar] = None
        best_score = 0
        for cal in candidates:
            cal_name = normalize_text(cal.name)
            cal_id = normalize_text(cal.id)
            score = 0
            for tok in tokens:
                if tok == cal_name or tok == cal_id:
                    score += 10
                elif len(tok) >= 3 and (tok in cal_name or all(part in cal_name for part in tok.split() if len(part) >= 2)):
                    score += 4
            if score > best_score:
                best_score = score
                best_cal = cal
        if best_cal is not None and best_score > 0:
            return best_cal

    if user_cals:
        return user_cals[0]
    return calendars[0]


def _ics_escape(value: str) -> str:
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def render_ical(events: Iterable[Event], *, calendar_name: str = "EDT SI-Écoles") -> str:
    """Render events as a clean RFC 5545 iCalendar string (UTC timestamps)."""
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//agendint-mcp//SI-Ecoles//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(calendar_name)}",
    ]

    for evt in sort_events(events):
        bounds = event_bounds(evt)
        if bounds is None:
            continue
        start_utc = bounds[0].astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        end_utc = bounds[1].astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        uid_base = f"{evt.id or 'evt'}-{evt.date}-{evt.start_time.replace(':', '')}"
        uid = f"{evt.calendar_id or 'si'}-{uid_base}@agendint-mcp"

        desc_parts: list[str] = []
        if evt.type:
            desc_parts.append(f"Type: {evt.type}")
        if evt.status:
            desc_parts.append(f"Statut: {evt.status}")
        if evt.trainers:
            desc_parts.append(f"Formateurs: {', '.join(evt.trainers)}")
        if evt.groups:
            desc_parts.append(f"Groupes: {', '.join(evt.groups)}")
        if evt.author:
            desc_parts.append(f"Auteur: {evt.author}")

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{_ics_escape(uid)}",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART:{start_utc}",
                f"DTEND:{end_utc}",
                f"SUMMARY:{_ics_escape(evt.name)}",
                f"STATUS:{'CANCELLED' if is_cancelled(evt) else 'CONFIRMED'}",
            ]
        )
        if evt.room:
            lines.append(f"LOCATION:{_ics_escape(evt.room)}")
        if desc_parts:
            lines.append(f"DESCRIPTION:{_ics_escape(chr(10).join(desc_parts))}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
