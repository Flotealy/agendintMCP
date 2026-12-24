"""Tests for pure schedule intelligence helpers."""

from __future__ import annotations

from datetime import date, datetime

import pytest
from agendint.models import Calendar, Event

from agendint_mcp.schedule import (
    PARIS_TZ,
    compute_free_slots,
    compute_now_and_next,
    filter_events,
    iter_year_months,
    match_user_calendar,
    render_ical,
    resolve_period,
    summarize_events,
)


def _evt(
    evt_id: str,
    name: str,
    day: str,
    start: str,
    end: str,
    *,
    evt_type: str = "CM",
    room: str | None = "A101",
    status: str | None = "Actif",
) -> Event:
    return Event(
        id=evt_id,
        calendar_id="USR1",
        name=name,
        type=evt_type,
        date=day,
        start_time=start,
        end_time=end,
        raw_time=f"{start}-{end}",
        room=room,
        status=status,
    )


def test_resolve_period_presets_and_limits():
    now = datetime(2026, 12, 23, 10, 0, tzinfo=PARIS_TZ)  # Wednesday
    assert resolve_period("today", now=now) == (date(2026, 12, 23), date(2026, 12, 23))
    assert resolve_period("tomorrow", now=now) == (date(2026, 12, 24), date(2026, 12, 24))
    assert resolve_period("this_week", now=now) == (date(2026, 12, 21), date(2026, 12, 27))
    assert resolve_period("next_week", now=now) == (date(2026, 12, 28), date(2027, 1, 3))
    assert resolve_period("this_month", now=now) == (date(2026, 12, 1), date(2026, 12, 31))
    assert resolve_period("next_7_days", now=now) == (date(2026, 12, 23), date(2026, 12, 29))

    assert iter_year_months(date(2026, 11, 20), date(2027, 2, 5)) == [
        (2026, 11),
        (2026, 12),
        (2027, 1),
        (2027, 2),
    ]

    with pytest.raises(ValueError, match="trop large"):
        resolve_period("custom", "2026-01-01", "2027-01-01")
    with pytest.raises(ValueError, match="postérieure"):
        resolve_period("custom", "2026-12-25", "2026-12-20")


def test_summarize_events_excludes_cancelled_hours():
    events = [
        _evt("1", "Algèbre", "2026-12-21", "08:30", "10:00", evt_type="CM"),
        _evt("2", "Réseaux", "2026-12-21", "10:15", "11:45", evt_type="TD"),
        _evt("3", "Anglais", "2026-12-21", "14:00", "16:00", evt_type="TD", status="Annulé"),
    ]
    summary = summarize_events(events)
    assert summary["total_events"] == 3
    assert summary["active_count"] == 2
    assert summary["cancelled_count"] == 1
    assert summary["total_active_hours"] == 3.0
    assert summary["by_type"]["CM"]["hours"] == 1.5
    assert summary["by_type"]["TD"]["count"] == 1


def test_compute_now_and_next_ignores_cancelled():
    now = datetime(2026, 12, 21, 9, 0, tzinfo=PARIS_TZ)
    events = [
        _evt("1", "Maths", "2026-12-21", "08:30", "10:00"),
        _evt("2", "Sport", "2026-12-21", "10:00", "11:00", status="Annulé"),
        _evt("3", "Physique", "2026-12-21", "13:30", "15:00"),
        _evt("4", "Info", "2026-12-22", "09:00", "11:00"),
    ]
    snap = compute_now_and_next(events, now=now)
    assert snap["current_event"]["event"]["name"] == "Maths"
    assert snap["current_event"]["minutes_remaining"] == 60
    assert snap["next_event"]["event"]["name"] == "Physique"
    assert snap["next_event"]["starts_in_minutes"] == 270
    assert snap["next_event"]["is_today"] is True
    assert snap["cancelled_today_count"] == 1
    assert snap["day_end_time"] == "15:00"
    assert len(snap["remaining_today"]) == 2


def test_filter_events_accent_insensitive():
    events = [
        _evt("1", "Électromagnétisme", "2026-12-21", "08:30", "10:00", evt_type="CM"),
        _evt("2", "Réseaux TCP/IP", "2026-12-22", "10:00", "12:00", evt_type="TP", status="Annulé"),
    ]
    assert len(filter_events(events, query="electromagnetisme")) == 1
    assert len(filter_events(events, query="reseaux", only_cancelled=True)) == 1
    assert len(filter_events(events, query="reseaux", include_cancelled=False)) == 0
    assert len(filter_events(events, event_types=["cm"])) == 1


def test_compute_free_slots_merges_overlaps_and_skips_weekends():
    events = [
        _evt("1", "A", "2026-12-21", "09:00", "11:00"),
        _evt("2", "B", "2026-12-21", "10:30", "12:00"),
        _evt("3", "C", "2026-12-21", "14:00", "16:00", status="Annulé"),
    ]
    days = compute_free_slots(
        events,
        date(2026, 12, 21),
        date(2026, 12, 27),
        day_start="08:00",
        day_end="18:00",
        min_duration_minutes=60,
        include_weekends=False,
    )
    assert len(days) == 5  # Mon-Fri
    mon = days[0]
    assert mon["busy_minutes"] == 180
    assert mon["free_slots"] == [
        {"start": "08:00", "end": "09:00", "duration_minutes": 60},
        {"start": "12:00", "end": "18:00", "duration_minutes": 360},
    ]


def test_match_user_calendar():
    cals = [
        Calendar(id="PRJ1", name="Projet Web", category="Projets"),
        Calendar(id="USR1", name="MARTIN Bob", category="Utilisateurs"),
        Calendar(id="USR2", name="DUPONT Alice", category="Utilisateurs"),
    ]
    assert match_user_calendar(cals, preferred_id="PRJ1").id == "PRJ1"
    assert match_user_calendar(cals, cas_attributes={"cn": ["dupont alice"]}).id == "USR2"
    assert match_user_calendar([cals[1]]).id == "USR1"


def test_render_ical_utc_and_escaping():
    events = [
        _evt("99", "Cours, TD; Spécial", "2026-12-21", "10:00", "12:00", room="Salle B, 102"),
        _evt("100", "Annulé", "2026-12-21", "14:00", "15:00", status="Annulé"),
    ]
    ics = render_ical(events, calendar_name="Mon EDT")
    assert "BEGIN:VCALENDAR" in ics
    assert "SUMMARY:Cours\\, TD\\; Spécial" in ics
    assert "LOCATION:Salle B\\, 102" in ics
    # 10:00 Europe/Paris in December (UTC+1) -> 09:00Z
    assert "DTSTART:20261221T090000Z" in ics
    assert "DTEND:20261221T110000Z" in ics
    assert "STATUS:CANCELLED" in ics
    assert "END:VCALENDAR" in ics
