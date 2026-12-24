"""Tests for response validation, circuit breaker, retries, and stale cache fallback."""

from __future__ import annotations

import asyncio
import time
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from agendint.models import Calendar, Event
from pydantic import SecretStr

from agendint_mcp.cache import ScheduleCache
from agendint_mcp.config import Settings
from agendint_mcp.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    CredentialError,
    RateLimitUpstreamError,
    ResilientAgendaManager,
    SessionExpiredError,
    SiteUnavailableError,
    validate_si_response,
)


def _settings(tmp_path: Path, **overrides) -> Settings:
    data = {
        "cas_username": "jdoe",
        "cas_password": SecretStr("super-secret-password"),
        "cache_dir": tmp_path,
        "max_retries": 3,
        "circuit_failure_threshold": 2,
        "circuit_cooldown_seconds": 30.0,
        "cache_ttl": 60,
    }
    data.update(overrides)
    return Settings(**data)


def _make_response(url: str, status: int = 200, text: str = "<html>ok</html>", headers=None) -> httpx.Response:
    req = httpx.Request("GET", url)
    return httpx.Response(status, text=text, headers=headers or {}, request=req)


def test_validate_si_response_classifications():
    # Valid response
    validate_si_response(_make_response("https://si-etudiants.imtbs-tsp.eu/Eplug/Agenda/Agenda.asp"))

    # 429 with Retry-After
    with pytest.raises(RateLimitUpstreamError) as exc_429:
        validate_si_response(
            _make_response("https://si-etudiants.imtbs-tsp.eu/a", status=429, headers={"Retry-After": "7"})
        )
    assert exc_429.value.retry_after == 7.0

    # 502 / 503
    with pytest.raises(SiteUnavailableError):
        validate_si_response(_make_response("https://si-etudiants.imtbs-tsp.eu/a", status=503))

    # Redirected to CAS
    with pytest.raises(SessionExpiredError):
        validate_si_response(_make_response("https://cas.imtbs-tsp.eu/cas/login"))

    # Redirected to OPErreur or Login.aspx
    with pytest.raises(SessionExpiredError):
        validate_si_response(_make_response("https://si-etudiants.imtbs-tsp.eu/OpDotNet/Noyau/OPErreur.aspx"))
    with pytest.raises(SessionExpiredError):
        validate_si_response(_make_response("https://si-etudiants.imtbs-tsp.eu/OpDotNet/Noyau/Login.aspx"))

    # Login form HTML
    with pytest.raises(SessionExpiredError):
        validate_si_response(
            _make_response(
                "https://si-etudiants.imtbs-tsp.eu/page",
                text='<input name="username"><input name="password">',
            )
        )

    # Maintenance / Alcuin error
    with pytest.raises(SiteUnavailableError):
        validate_si_response(
            _make_response("https://si-etudiants.imtbs-tsp.eu/page", text="<h1>alcuin - Error 500</h1>")
        )

    # Missing MajDet
    with pytest.raises(SiteUnavailableError):
        validate_si_response(
            _make_response("https://si-etudiants.imtbs-tsp.eu/Eplug/Agenda/Eve-Det.asp", text="<html>empty</html>"),
            expect_majdet=True,
        )


async def test_session_expired_triggers_single_relogin_under_concurrency(tmp_path: Path):
    fake_client = AsyncMock()
    fake_client.authenticated = True
    fake_client.user_attributes = {}
    login_calls = 0

    async def fake_login(u, p):
        nonlocal login_calls
        await asyncio.sleep(0.02)
        login_calls += 1
        fake_client.authenticated = True
        return True

    async def fake_reset_session():
        fake_client.authenticated = False

    fake_client.login.side_effect = fake_login
    fake_client.reset_session.side_effect = fake_reset_session
    fake_client.reset_http_client.side_effect = AsyncMock()

    attempts = {"a": 0, "b": 0}
    both_entered = asyncio.Event()
    entered_count = 0

    async def op(name: str) -> str:
        nonlocal entered_count
        attempts[name] += 1
        if attempts[name] == 1:
            entered_count += 1
            if entered_count == 2:
                both_entered.set()
            await both_entered.wait()
            raise SessionExpiredError("expired")
        return f"ok-{name}"

    manager = ResilientAgendaManager(_settings(tmp_path), client=fake_client, sleep_func=AsyncMock())
    res_a, res_b = await asyncio.gather(
        manager._execute_resilient("op_a", lambda: op("a")),
        manager._execute_resilient("op_b", lambda: op("b")),
    )

    assert res_a == "ok-a"
    assert res_b == "ok-b"
    assert login_calls == 1


async def test_network_error_resets_http_client_and_retries(tmp_path: Path):
    fake_client = AsyncMock()
    fake_client.authenticated = True
    fake_client.user_attributes = {}
    fake_client.reset_http_client = AsyncMock()
    fake_client.reset_session = AsyncMock()
    fake_client.login = AsyncMock(return_value=True)

    call_count = 0

    async def flaky():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise httpx.ConnectError("network changed")
        return "recovered"

    sleeps: list[float] = []

    async def fake_sleep(d: float) -> None:
        sleeps.append(d)

    manager = ResilientAgendaManager(_settings(tmp_path), client=fake_client, sleep_func=fake_sleep)
    result = await manager._execute_resilient("flaky", flaky)

    assert result == "recovered"
    assert call_count == 2
    assert fake_client.reset_http_client.await_count == 1
    assert len(sleeps) == 1


async def test_credential_error_never_retried_and_does_not_trip_circuit(tmp_path: Path):
    fake_client = AsyncMock()
    fake_client.authenticated = False
    fake_client.user_attributes = {}
    fake_client.login.side_effect = CredentialError("bad password")
    fake_client.reset_http_client = AsyncMock()
    fake_client.reset_session = AsyncMock()

    manager = ResilientAgendaManager(_settings(tmp_path), client=fake_client, sleep_func=AsyncMock())

    with pytest.raises(CredentialError):
        await manager._execute_resilient("op", lambda: AsyncMock()())

    assert fake_client.login.await_count == 1
    assert manager.circuit_breaker.consecutive_failures == 0
    assert manager.circuit_breaker.status()["state"] == "closed"


async def test_stale_cache_fallback_when_site_is_down(tmp_path: Path):
    cache = ScheduleCache(tmp_path)
    evt = Event(
        id="42",
        calendar_id="USR123",
        name="Analyse",
        type="CM",
        date="2026-12-22",
        start_time="08:30",
        end_time="10:00",
        raw_time="08:30-10:00",
    )
    await cache.set("month:USR123:2026-12", [evt.model_dump()], ttl=1)
    cache._store["month:USR123:2026-12"]["cached_at"] = time.time() - 600

    fake_client = AsyncMock()
    fake_client.authenticated = True
    fake_client.user_attributes = {}
    fake_client.get_view.side_effect = SiteUnavailableError("SI down 503")
    fake_client.reset_http_client = AsyncMock()
    fake_client.reset_session = AsyncMock()
    fake_client.login = AsyncMock(return_value=True)

    manager = ResilientAgendaManager(
        _settings(tmp_path, max_retries=1),
        cache=cache,
        client=fake_client,
        sleep_func=AsyncMock(),
    )

    events, meta = await manager.get_month_events("USR123", 2026, 12)
    assert len(events) == 1
    assert events[0].name == "Analyse"
    assert meta.source == "stale_cache"
    assert meta.stale is True
    assert meta.warnings


async def test_circuit_breaker_opens_after_repeated_failures(tmp_path: Path):
    cb = CircuitBreaker(threshold=2, cooldown_seconds=30.0)
    cb.record_failure("err1")
    cb.check()  # still closed
    cb.record_failure("err2")
    with pytest.raises(CircuitOpenError):
        cb.check()
    assert cb.status()["state"] == "open"

    cb.record_success()
    assert cb.status()["state"] == "closed"
    cb.check()


async def test_resolve_default_calendar_uses_cas_attributes(tmp_path: Path):
    fake_client = AsyncMock()
    fake_client.authenticated = True
    fake_client.user_attributes = {"cn": ["DUPONT Alice"]}
    fake_client.list_calendars_strict.return_value = [
        Calendar(id="USR100", name="MARTIN Bob", category="Utilisateurs"),
        Calendar(id="USR200", name="DUPONT Alice", category="Utilisateurs"),
        Calendar(id="PRJ1", name="Projet X", category="Projets"),
    ]
    manager = ResilientAgendaManager(_settings(tmp_path), client=fake_client, sleep_func=AsyncMock())
    cal_id, meta = await manager.resolve_default_calendar()
    assert cal_id == "USR200"
    assert meta.source == "live"
