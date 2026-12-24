"""Tests for FastMCP tool registration, responses, and secret scrubbing."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

from agendint.models import Calendar, Event
from pydantic import SecretStr

import agendint_mcp.server as server
from agendint_mcp.config import Settings
from agendint_mcp.resilience import CacheMeta, CredentialError


async def test_all_nine_tools_registered():
    tools = await server.mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {
        "get_my_schedule",
        "get_now_and_next",
        "search_schedule",
        "find_free_slots",
        "get_event_details",
        "list_calendars",
        "get_resource_details",
        "export_schedule_ical",
        "get_connection_status",
    }


async def test_get_my_schedule_returns_clean_json(monkeypatch):
    fake_manager = AsyncMock()
    fake_manager.settings = Settings(cas_username="jdoe", cas_password=SecretStr("topsecret123"))
    fake_manager.resolve_default_calendar.return_value = ("USR123", CacheMeta(source="cache"))
    fake_manager.get_events_range.return_value = (
        [
            Event(
                id="1",
                calendar_id="USR123",
                name="Algorithmes",
                type="CM",
                date="2026-12-21",
                start_time="08:30",
                end_time="10:00",
                raw_time="08:30-10:00",
                room="A101",
                status="Actif",
            ),
            Event(
                id="2",
                calendar_id="USR123",
                name="Pause annulée",
                type="TD",
                date="2026-12-21",
                start_time="10:30",
                end_time="12:00",
                raw_time="10:30-12:00",
                status="Annulé",
            ),
        ],
        CacheMeta(source="live"),
    )
    monkeypatch.setattr(server, "_manager", fake_manager)

    raw = await server.get_my_schedule(period="custom", start_date="2026-12-21", end_date="2026-12-21")
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["calendar_id"] == "USR123"
    assert payload["summary"]["total_events"] == 2
    assert payload["summary"]["cancelled_count"] == 1
    assert len(payload["events"]) == 1
    assert payload["events"][0]["name"] == "Algorithmes"


async def test_error_response_scrubs_password(monkeypatch):
    fake_manager = AsyncMock()
    fake_manager.settings = Settings(cas_username="jdoe", cas_password=SecretStr("MySuperSecret!"))
    fake_manager.resolve_default_calendar.side_effect = CredentialError(
        "Login failed with MySuperSecret!"
    )
    monkeypatch.setattr(server, "_manager", fake_manager)

    raw = await server.get_my_schedule(period="today")
    assert "MySuperSecret!" not in raw
    payload = json.loads(raw)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "auth_failed"
    assert payload["error"]["retryable"] is False


async def test_list_calendars_filters_and_marks_default(monkeypatch):
    fake_manager = AsyncMock()
    fake_manager.settings = Settings(cas_username="jdoe", cas_password=SecretStr("pw"))
    fake_manager.get_calendars.return_value = (
        [
            Calendar(id="USR1", name="Alice Dupont", category="Utilisateurs"),
            Calendar(id="PRJ9", name="Projet IA", category="Projets"),
        ],
        CacheMeta(source="cache"),
    )
    fake_manager.resolve_default_calendar.return_value = ("USR1", CacheMeta(source="cache"))
    monkeypatch.setattr(server, "_manager", fake_manager)

    raw = await server.list_calendars(search="alice")
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["matched_count"] == 1
    assert payload["calendars"][0]["id"] == "USR1"
    assert payload["calendars"][0]["is_default"] is True
