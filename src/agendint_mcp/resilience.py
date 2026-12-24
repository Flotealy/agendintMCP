"""Resilient, rate-limited session manager around agendint and casint."""

from __future__ import annotations

import asyncio
import calendar as py_calendar
import logging
import random
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Optional, TypeVar

import httpx
from agendint import AgendaClient, AgendaView, Calendar, Event
from agendint.config import EVE_DET_URL, HEADERS, LIST_CAL_URL, RES_DET_URL
from agendint.endpoints.calendars import _categorise, _unwrap_majdiv
from agendint.endpoints.event_details import _parse_details, _unwrap_majdet
from agendint.endpoints.resource_details import _unwrap_majdet_or_html
from bs4 import BeautifulSoup
from casint.exceptions import CASConnectionError, CASLoginError

from .cache import CacheEntry, ScheduleCache
from .config import Settings
from .rate_limiter import RateLimitedTransport, TokenBucketRateLimiter
from .schedule import match_user_calendar

logger = logging.getLogger("agendint_mcp.resilience")

T = TypeVar("T")

_SI_HOST = "si-etudiants.imtbs-tsp.eu"
_SESSION_EXPIRED_MARKERS = (
    "session expir",
    "session a expir",
    "veuillez vous reconnecter",
    "votre session est termin",
)
_SITE_DOWN_MARKERS = (
    "alcuin - error",
    "service unavailable",
    "502 bad gateway",
    "503 service",
    "maintenance en cours",
    "site en maintenance",
)


# --- Typed error hierarchy ---------------------------------------------------


class AgendintMCPError(Exception):
    """Base error returned cleanly by MCP tools."""

    code: str = "internal_error"
    retryable: bool = False

    def __init__(self, message: str, *, hint: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class CredentialError(AgendintMCPError):
    """Missing or rejected CAS credentials. NEVER retried automatically."""

    code = "auth_failed"
    retryable = False


class SessionExpiredError(AgendintMCPError):
    """SI-Écoles session expired or redirected back to login/error."""

    code = "session_expired"
    retryable = True


class SiteUnavailableError(AgendintMCPError):
    """SI-Écoles or CAS unreachable, timed out, returning 5xx or error HTML."""

    code = "site_down"
    retryable = True


class RateLimitUpstreamError(AgendintMCPError):
    """Upstream returned HTTP 429 Too Many Requests."""

    code = "rate_limited"
    retryable = True

    def __init__(self, message: str, *, retry_after: Optional[float] = None) -> None:
        super().__init__(
            message,
            hint="Ralentissez les requêtes ou attendez quelques secondes avant de réessayer.",
        )
        self.retry_after = retry_after


class CircuitOpenError(AgendintMCPError):
    """Circuit breaker is open after repeated upstream failures."""

    code = "circuit_open"
    retryable = False

    def __init__(self, retry_after: float) -> None:
        super().__init__(
            f"SI-Écoles semble indisponible (circuit ouvert, nouvelle tentative dans ~{retry_after:.0f}s).",
            hint="Les données en cache récentes restent utilisables si disponibles.",
        )
        self.retry_after = retry_after


# --- Response validation -----------------------------------------------------


def _parse_retry_after(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    raw = raw.strip()
    if raw.isdigit():
        return max(1.0, min(60.0, float(raw)))
    return None


def validate_si_response(response: httpx.Response, *, expect_majdet: bool = False) -> None:
    """Validate an SI-Écoles HTTP response and classify common failure modes."""
    status = response.status_code
    if status == 429:
        retry_after = _parse_retry_after(response.headers.get("Retry-After"))
        raise RateLimitUpstreamError("SI-Écoles a renvoyé HTTP 429 (trop de requêtes).", retry_after=retry_after)
    if 500 <= status <= 599:
        raise SiteUnavailableError(
            f"SI-Écoles a renvoyé HTTP {status}.",
            hint="Le serveur est probablement instable ou en maintenance.",
        )
    if status in (401, 403):
        raise SessionExpiredError(f"SI-Écoles a renvoyé HTTP {status} (session expirée ou refusée).")

    host = (response.url.host or "").lower()
    path_lower = (response.url.path or "").lower()
    if host and host != _SI_HOST:
        raise SessionExpiredError(
            f"Redirigé hors de SI-Écoles vers {host}{response.url.path} (session probablement expirée)."
        )
    if "login.aspx" in path_lower or "operreur" in path_lower:
        raise SessionExpiredError(f"Redirigé vers {response.url.path} (session expirée ou erreur SI).")

    body = response.text or ""
    body_lower = body.lower()

    has_login_form = 'name="username"' in body_lower and 'name="password"' in body_lower
    if has_login_form or any(marker in body_lower for marker in _SESSION_EXPIRED_MARKERS):
        raise SessionExpiredError("Page de connexion ou de session expirée détectée.")

    if any(marker in body_lower for marker in _SITE_DOWN_MARKERS):
        raise SiteUnavailableError(
            "Page d'erreur ou de maintenance SI-Écoles détectée.",
            hint="Réessayez plus tard ; le cache local peut servir de secours.",
        )

    if status >= 400:
        raise SiteUnavailableError(f"SI-Écoles a renvoyé HTTP {status}.")

    if expect_majdet and "parent.MajDet('" not in body:
        raise SiteUnavailableError(
            "Réponse de détail SI-Écoles inattendue (bloc MajDet manquant)."
        )


# --- Circuit breaker ---------------------------------------------------------


class CircuitBreaker:
    """Trips after consecutive upstream failures to avoid hammering a down server."""

    def __init__(self, threshold: int = 3, cooldown_seconds: float = 30.0) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self.consecutive_failures = 0
        self.opened_at: Optional[float] = None
        self.last_error: Optional[str] = None

    def check(self) -> None:
        if self.opened_at is None:
            return
        elapsed = time.monotonic() - self.opened_at
        if elapsed < self.cooldown_seconds:
            raise CircuitOpenError(self.cooldown_seconds - elapsed)
        # Cooldown elapsed: allow a single half-open probe.

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None
        self.last_error = None

    def record_failure(self, error_message: Optional[str] = None) -> None:
        self.consecutive_failures += 1
        self.last_error = error_message
        if self.consecutive_failures >= self.threshold:
            self.opened_at = time.monotonic()

    def status(self) -> dict:
        if self.opened_at is None:
            state = "closed"
            retry_after = 0.0
        else:
            remaining = self.cooldown_seconds - (time.monotonic() - self.opened_at)
            if remaining > 0:
                state = "open"
                retry_after = round(remaining, 1)
            else:
                state = "half_open"
                retry_after = 0.0
        return {
            "state": state,
            "consecutive_failures": self.consecutive_failures,
            "threshold": self.threshold,
            "retry_after_seconds": retry_after,
            "last_error": self.last_error,
        }


# --- Rate-limited AgendaClient subclass --------------------------------------


class RateLimitedAgendaClient(AgendaClient):
    """AgendaClient that forces ALL SI and CAS HTTP calls through one rate limiter."""

    def __init__(
        self,
        cas_server: str,
        rate_limiter: TokenBucketRateLimiter,
        *,
        cookies: Optional[httpx.Cookies] = None,
        timeout: float = 25.0,
        transport_factory: Optional[Callable[[], httpx.AsyncBaseTransport]] = None,
    ) -> None:
        super().__init__(cas_server, cookies=cookies, timeout=timeout)
        self._rate_limiter = rate_limiter
        self._transport_factory = transport_factory
        self.user_attributes: dict[str, list[str]] = {}

    def _make_transport(self) -> RateLimitedTransport:
        inner = self._transport_factory() if self._transport_factory else None
        return RateLimitedTransport(self._rate_limiter, transport=inner)

    @asynccontextmanager
    async def get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                cookies=self.cookies,
                headers=HEADERS,
                follow_redirects=True,
                timeout=self.timeout,
                transport=self._make_transport(),
            )
        try:
            yield self._client
        finally:
            self.cookies.update(self._client.cookies)

    async def reset_http_client(self) -> None:
        """Close the HTTP pool (flushing stale sockets after Wi-Fi/VPN switch) while keeping cookies."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def reset_session(self) -> None:
        """Drop HTTP pool, cookies, and SI session state for a clean re-login."""
        await self.reset_http_client()
        self.cookies = httpx.Cookies()
        self.base_url = None
        self.id_groupe = None
        self.real_agenda_url = None
        self.authenticated = False

    async def login(
        self, username: Optional[str] = None, password: Optional[str] = None
    ) -> bool:
        if not username or not password:
            raise CredentialError(
                "Identifiants CAS manquants.",
                hint="Renseignez CAS_USERNAME et CAS_PASSWORD dans le fichier .env (ou les variables d'environnement).",
            )

        from casint import AsyncCASClient

        cas = AsyncCASClient(self.cas_server, timeout=self.timeout)
        # Swap CAS's internal httpx client to route through the shared rate limiter.
        old_client = cas._client
        cas._client = httpx.AsyncClient(
            headers=cas._headers,
            follow_redirects=True,
            timeout=cas._timeout,
            cookies=old_client.cookies,
            transport=self._make_transport(),
        )
        await old_client.aclose()

        try:
            async with cas:
                try:
                    result = await cas.login(username, password)
                except CASLoginError as exc:
                    raise CredentialError(
                        f"Échec d'authentification CAS: {exc}",
                        hint="Vérifiez CAS_USERNAME et CAS_PASSWORD dans .env. Aucun retry automatique n'est effectué pour éviter de bloquer votre compte.",
                    ) from exc
                except CASConnectionError as exc:
                    raise SiteUnavailableError(
                        f"Serveur CAS inaccessible: {exc}",
                        hint="Vérifiez votre connexion internet / VPN ou réessayez plus tard.",
                    ) from exc
                self.user_attributes = dict(result.attributes or {})
                self.cookies.update(cas.cookies)
        except CredentialError:
            raise
        except SiteUnavailableError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise SiteUnavailableError(f"Erreur réseau lors de la connexion CAS: {exc}") from exc

        await self._bootstrap_si()
        if not self.authenticated:
            raise SessionExpiredError("Authentification CAS réussie, mais la session SI-Écoles n'a pas pu être initialisée.")
        return True

    async def list_calendars_strict(self) -> list[Calendar]:
        """Fetch calendars with full SI response validation before parsing."""
        self._require_auth()
        async with self.get_client() as c:
            r = await c.get(LIST_CAL_URL, timeout=self.timeout)
        validate_si_response(r)
        html = r.text
        soup = BeautifulSoup(_unwrap_majdiv(html), "html.parser")
        calendars: list[Calendar] = []
        seen: set[str] = set()
        for element in soup.find_all(onclick=re.compile(r"ModCal")):
            match = re.search(r"ModCal\('(?P<id>[^']+)'\)", element.get("onclick", ""))
            if not match:
                continue
            cal_id = match.group("id")
            if cal_id in seen:
                continue
            seen.add(cal_id)
            calendars.append(
                Calendar(id=cal_id, name=element.get_text(strip=True), category=_categorise(cal_id))
            )
        if not calendars:
            for match in re.finditer(r"ModCal\('(?P<id>[^']+)'\)", html):
                cal_id = match.group("id")
                if cal_id in seen:
                    continue
                seen.add(cal_id)
                calendars.append(
                    Calendar(id=cal_id, name=f"Agenda {cal_id}", category=_categorise(cal_id))
                )
        return calendars

    async def fetch_event_detail_strict(
        self, event: Event, *, include_learners: bool = False
    ) -> Event:
        """Fetch and parse Eve-Det.asp without silently swallowing HTTP/session errors."""
        self._require_auth()
        if not event.id or not event.calendar_id:
            return event

        await self.init_agenda_session()
        params = {
            "NumEve": event.id,
            "DatSrc": event.date.replace("-", ""),
            "NomCal": event.calendar_id,
        }
        async with self.get_client() as c:
            r = await c.get(EVE_DET_URL, params=params, timeout=self.timeout)
            if "submit()" in r.text:
                r = await self._follow_autosubmit(c, r.text, r.url)
        validate_si_response(r, expect_majdet=True)

        clean_html = _unwrap_majdet(r.text)
        if clean_html is None:
            raise SiteUnavailableError("Bloc MajDet invalide dans la réponse de détail SI-Écoles.")
        soup = BeautifulSoup(clean_html, "html.parser")
        event.full_details = _parse_details(soup, event, include_learners)
        event.details_loaded = True
        return event

    async def fetch_resource_strict(self, resource_id: int) -> dict[str, Any]:
        """Fetch and parse Vis-Res.asp with strict response validation."""
        self._require_auth()
        if not isinstance(resource_id, int) or resource_id <= 0:
            raise ValueError("resource_id must be a positive integer.")

        await self.init_agenda_session()
        async with self.get_client() as c:
            r = await c.get(RES_DET_URL, params={"NumRes": str(resource_id)}, timeout=self.timeout)
            if "submit()" in r.text:
                r = await self._follow_autosubmit(c, r.text, r.url)
        validate_si_response(r)

        clean_html = _unwrap_majdet_or_html(r.text)
        if not clean_html:
            return {}
        soup = BeautifulSoup(clean_html, "html.parser")
        details: dict[str, Any] = {}
        title_tag = soup.find("td", class_="opcontenttopcellpagesouligne")
        if title_tag:
            title_text = title_tag.get_text(strip=True).replace("\xa0", " ")
            details["Nom"] = title_text.split(":", 1)[1].strip() if ":" in title_text else title_text
        if "Nom" not in details:
            alt_title = soup.find("tr", class_="FondMoyen")
            if alt_title:
                details["Nom"] = alt_title.get_text(strip=True).replace("\xa0", " ")
        for tr in soup.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) >= 2 and tds[0].get("align") == "right":
                key = tds[0].get_text(strip=True).replace(":", "").replace("\xa0", " ").strip()
                val_text = tds[1].get_text(separator="\n", strip=True).replace("\xa0", " ")
                if "\n" in val_text:
                    lines = [line.strip() for line in val_text.split("\n") if line.strip()]
                    details[key] = lines if len(lines) > 1 else (lines[0] if lines else "")
                else:
                    details[key] = val_text.strip()
        return details


# --- Cache metadata ----------------------------------------------------------


@dataclass
class CacheMeta:
    source: str  # "live" | "cache" | "stale_cache"
    cached_at: Optional[str] = None
    age_seconds: Optional[float] = None
    stale: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "cached_at": self.cached_at,
            "age_seconds": round(self.age_seconds, 1) if self.age_seconds is not None else None,
            "stale": self.stale,
            "warnings": list(self.warnings),
        }


def _merge_cache_metas(metas: list[CacheMeta]) -> CacheMeta:
    if not metas:
        return CacheMeta(source="live")
    stale = any(m.stale for m in metas)
    warnings: list[str] = []
    for m in metas:
        for w in m.warnings:
            if w not in warnings:
                warnings.append(w)
    if stale:
        source = "stale_cache"
    elif all(m.source == "cache" for m in metas):
        source = "cache"
    else:
        source = "live"
    oldest_age = max((m.age_seconds for m in metas if m.age_seconds is not None), default=None)
    cached_dates = [m.cached_at for m in metas if m.cached_at]
    return CacheMeta(
        source=source,
        cached_at=min(cached_dates) if cached_dates else None,
        age_seconds=oldest_age,
        stale=stale,
        warnings=warnings,
    )


def _is_redirect_runtime_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("redirected away", "login.aspx", "operreur", "authentication failed"))


# --- Resilient manager -------------------------------------------------------


class ResilientAgendaManager:
    """High-level resilient façade combining rate limiting, retries, circuit breaker, and caching."""

    def __init__(
        self,
        settings: Settings,
        *,
        rate_limiter: Optional[TokenBucketRateLimiter] = None,
        cache: Optional[ScheduleCache] = None,
        circuit_breaker: Optional[CircuitBreaker] = None,
        client: Optional[RateLimitedAgendaClient] = None,
        sleep_func: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(
            rate=settings.max_rps,
            burst=settings.rate_burst,
            max_concurrency=settings.max_concurrency,
        )
        self.cache = cache or ScheduleCache(settings.cache_dir)
        self.circuit_breaker = circuit_breaker or CircuitBreaker(
            threshold=settings.circuit_failure_threshold,
            cooldown_seconds=settings.circuit_cooldown_seconds,
        )
        self.client = client or RateLimitedAgendaClient(
            settings.cas_server,
            self.rate_limiter,
            timeout=settings.timeout,
        )
        self._sleep = sleep_func
        self._auth_lock = asyncio.Lock()
        self._session_generation = 0
        self._resolved_calendar_id: Optional[str] = settings.calendar_id
        self._last_success_at: Optional[str] = None
        self._last_error: Optional[str] = None

    async def aclose(self) -> None:
        await self.client.aclose()

    def _require_credentials(self) -> tuple[str, str]:
        username = self.settings.cas_username
        password = self.settings.get_password_value()
        if not username or not password:
            raise CredentialError(
                "Identifiants CAS non configurés.",
                hint="Créez/complétez le fichier .env avec CAS_USERNAME et CAS_PASSWORD.",
            )
        return username, password

    async def ensure_authenticated(
        self,
        *,
        force_relogin: bool = False,
        failed_generation: Optional[int] = None,
    ) -> int:
        """Authenticate under a lock; avoid duplicate CAS logins from concurrent calls."""
        async with self._auth_lock:
            if not force_relogin and self.client.authenticated:
                return self._session_generation
            if (
                force_relogin
                and failed_generation is not None
                and self._session_generation > failed_generation
                and self.client.authenticated
            ):
                # Another coroutine already refreshed the session.
                return self._session_generation

            username, password = self._require_credentials()
            if force_relogin:
                logger.info("Resetting SI-Écoles session before re-login.")
                await self.client.reset_session()

            await self.client.login(username, password)
            self._session_generation += 1
            return self._session_generation

    async def _execute_resilient(
        self,
        operation_name: str,
        fn: Callable[[], Awaitable[T]],
    ) -> T:
        """Execute an authenticated SI operation with retry, backoff, reset, and circuit breaker."""
        self.circuit_breaker.check()

        relogged_once = False
        last_exc: Optional[AgendintMCPError] = None
        max_attempts = max(1, self.settings.max_retries)

        for attempt in range(max_attempts):
            try:
                gen = await self.ensure_authenticated()
                result = await fn()
            except CredentialError as exc:
                self._last_error = exc.message
                # Never retry bad credentials and never trip circuit breaker for them.
                raise
            except SessionExpiredError as exc:
                last_exc = exc
                self._last_error = exc.message
                if not relogged_once:
                    relogged_once = True
                    logger.warning("%s hit expired session; re-authenticating once.", operation_name)
                    try:
                        await self.ensure_authenticated(force_relogin=True, failed_generation=gen)
                    except CredentialError:
                        raise
                    except AgendintMCPError as auth_exc:
                        last_exc = auth_exc
                        self._last_error = auth_exc.message
                        if attempt + 1 >= max_attempts:
                            break
                        await self._sleep(self._backoff_delay(attempt))
                    continue
                break
            except (httpx.HTTPStatusError,) as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if status == 429:
                    last_exc = RateLimitUpstreamError(
                        "SI-Écoles a renvoyé HTTP 429 (trop de requêtes).",
                        retry_after=_parse_retry_after(exc.response.headers.get("Retry-After")),
                    )
                elif status in (401, 403):
                    last_exc = SessionExpiredError(f"HTTP {status} lors de {operation_name}.")
                    if not relogged_once:
                        relogged_once = True
                        await self.ensure_authenticated(force_relogin=True, failed_generation=gen)
                        continue
                    break
                else:
                    last_exc = SiteUnavailableError(f"HTTP {status} lors de {operation_name}.")
                self._last_error = last_exc.message
                if attempt + 1 >= max_attempts:
                    break
                await self.client.reset_http_client()
                delay = (
                    last_exc.retry_after
                    if isinstance(last_exc, RateLimitUpstreamError) and last_exc.retry_after
                    else self._backoff_delay(attempt)
                )
                await self._sleep(delay)
            except (RateLimitUpstreamError, SiteUnavailableError, httpx.HTTPError, OSError, RuntimeError) as exc:
                if isinstance(exc, RuntimeError) and _is_redirect_runtime_error(exc):
                    last_exc = SessionExpiredError(f"Session redirigée lors de {operation_name}: {exc}")
                    self._last_error = last_exc.message
                    if not relogged_once:
                        relogged_once = True
                        await self.ensure_authenticated(force_relogin=True, failed_generation=gen)
                        continue
                    break

                if isinstance(exc, AgendintMCPError):
                    last_exc = exc
                else:
                    last_exc = SiteUnavailableError(
                        f"Erreur réseau/serveur lors de {operation_name}: {exc}",
                        hint="Possible changement de réseau, timeout ou panne temporaire de SI-Écoles.",
                    )
                self._last_error = last_exc.message
                if attempt + 1 >= max_attempts:
                    break
                logger.warning(
                    "%s failed (attempt %d/%d): %s — resetting HTTP pool and retrying.",
                    operation_name,
                    attempt + 1,
                    max_attempts,
                    last_exc.message,
                )
                await self.client.reset_http_client()
                # If retrying after a network drop on the last attempt, refresh session in case IP changed.
                if attempt + 2 == max_attempts and not relogged_once:
                    relogged_once = True
                    try:
                        await self.ensure_authenticated(force_relogin=True, failed_generation=gen)
                    except CredentialError:
                        raise
                    except AgendintMCPError as auth_exc:
                        last_exc = auth_exc
                delay = (
                    last_exc.retry_after
                    if isinstance(last_exc, RateLimitUpstreamError) and last_exc.retry_after
                    else self._backoff_delay(attempt)
                )
                await self._sleep(delay)
            else:
                self.circuit_breaker.record_success()
                self._last_success_at = datetime.now(timezone.utc).isoformat()
                return result

        error = last_exc or SiteUnavailableError(f"Échec de {operation_name} après {max_attempts} tentatives.")
        self.circuit_breaker.record_failure(error.message)
        raise error

    def _backoff_delay(self, attempt: int) -> float:
        base = min(15.0, 1.5 * (2 ** attempt))
        return base + random.uniform(0.0, 0.5)

    async def _fetch_cached(
        self,
        key: str,
        ttl: int,
        fetcher: Callable[[], Awaitable[Any]],
        *,
        operation_name: str,
        force_refresh: bool = False,
    ) -> tuple[Any, CacheMeta]:
        entry: Optional[CacheEntry] = await self.cache.get(key)
        if not force_refresh and entry is not None and entry.is_fresh:
            return entry.value, CacheMeta(
                source="cache",
                cached_at=entry.cached_at_iso,
                age_seconds=entry.age_seconds,
                stale=False,
            )

        try:
            fresh_value = await self._execute_resilient(operation_name, fetcher)
        except CredentialError:
            raise
        except AgendintMCPError as exc:
            if entry is not None:
                warning = (
                    f"SI-Écoles indisponible ({exc.message}) — données issues du cache local "
                    f"(âge: {int(entry.age_seconds)}s)."
                )
                return entry.value, CacheMeta(
                    source="stale_cache",
                    cached_at=entry.cached_at_iso,
                    age_seconds=entry.age_seconds,
                    stale=True,
                    warnings=[warning],
                )
            raise

        await self.cache.set(key, fresh_value, ttl)
        return fresh_value, CacheMeta(
            source="live",
            cached_at=datetime.now(timezone.utc).isoformat(),
            age_seconds=0.0,
            stale=False,
        )

    # -- High-level cached endpoints -----------------------------------------

    async def get_calendars(self, *, force_refresh: bool = False) -> tuple[list[Calendar], CacheMeta]:
        raw, meta = await self._fetch_cached(
            "calendars:all",
            self.settings.calendar_cache_ttl,
            lambda: self._fetch_calendars_serialized(),
            operation_name="list_calendars",
            force_refresh=force_refresh,
        )
        return [Calendar(**item) for item in raw], meta

    async def _fetch_calendars_serialized(self) -> list[dict]:
        cals = await self.client.list_calendars_strict()
        return [c.model_dump() for c in cals]

    async def resolve_default_calendar(self, *, force_refresh: bool = False) -> tuple[str, CacheMeta]:
        if self.settings.calendar_id and not force_refresh:
            self._resolved_calendar_id = self.settings.calendar_id
            return self.settings.calendar_id, CacheMeta(source="cache")

        calendars, meta = await self.get_calendars(force_refresh=force_refresh)
        chosen = match_user_calendar(
            calendars,
            preferred_id=self.settings.calendar_id,
            cas_username=self.settings.cas_username,
            cas_attributes=self.client.user_attributes,
        )
        if chosen is None:
            raise SiteUnavailableError(
                "Aucun calendrier trouvé sur SI-Écoles.",
                hint="Vérifiez votre compte ou précisez AGENDINT_CALENDAR_ID dans .env.",
            )
        self._resolved_calendar_id = chosen.id
        return chosen.id, meta

    async def get_month_events(
        self,
        calendar_id: str,
        year: int,
        month: int,
        *,
        force_refresh: bool = False,
    ) -> tuple[list[Event], CacheMeta]:
        key = f"month:{calendar_id}:{year:04d}-{month:02d}"
        ref_date = date(year, month, 1)
        last_day = py_calendar.monthrange(year, month)[1]
        month_prefix = f"{year:04d}-{month:02d}-"

        async def _fetch() -> list[dict]:
            events = await self.client.get_view(calendar_id, ref_date, AgendaView.TABLE)
            # Keep only events belonging to this calendar month (deduplicated by id+date).
            seen: set[tuple[Optional[str], str, str]] = set()
            result: list[dict] = []
            for evt in events:
                if evt.date and not evt.date.startswith(month_prefix):
                    continue
                sig = (evt.id, evt.date, evt.start_time)
                if sig in seen:
                    continue
                seen.add(sig)
                result.append(evt.model_dump())
            return result

        _ = last_day
        raw, meta = await self._fetch_cached(
            key,
            self.settings.cache_ttl,
            _fetch,
            operation_name=f"fetch_month({calendar_id}, {year:04d}-{month:02d})",
            force_refresh=force_refresh,
        )
        return [Event(**item) for item in raw], meta

    async def get_events_range(
        self,
        calendar_id: str,
        start_date: date,
        end_date: date,
        *,
        force_refresh: bool = False,
    ) -> tuple[list[Event], CacheMeta]:
        """Fetch events covering [start_date, end_date] using cached monthly tables."""
        from .schedule import iter_year_months, sort_events

        start_iso = start_date.isoformat()
        end_iso = end_date.isoformat()
        all_events: list[Event] = []
        seen: set[tuple[Optional[str], str, str]] = set()
        metas: list[CacheMeta] = []

        for year, month in iter_year_months(start_date, end_date):
            month_events, meta = await self.get_month_events(
                calendar_id, year, month, force_refresh=force_refresh
            )
            metas.append(meta)
            for evt in month_events:
                if not (start_iso <= evt.date <= end_iso):
                    continue
                sig = (evt.id, evt.date, evt.start_time)
                if sig in seen:
                    continue
                seen.add(sig)
                all_events.append(evt)

        return sort_events(all_events), _merge_cache_metas(metas)

    async def get_event_details(
        self,
        calendar_id: str,
        event_id: str,
        event_date: str,
        *,
        include_learners: bool = False,
        force_refresh: bool = False,
    ) -> tuple[Event, CacheMeta]:
        base_key = f"detail:{calendar_id}:{event_id}:{event_date}:0"
        learners_key = f"detail:{calendar_id}:{event_id}:{event_date}:1"
        target_key = learners_key if include_learners else base_key

        # If learners aren't needed, reuse a fresh learners-included entry if present.
        if not include_learners and not force_refresh:
            rich = await self.cache.get(learners_key)
            if rich is not None and rich.is_fresh:
                return Event(**rich.value), CacheMeta(
                    source="cache",
                    cached_at=rich.cached_at_iso,
                    age_seconds=rich.age_seconds,
                    stale=False,
                )

        async def _fetch() -> dict:
            stub = Event(
                id=str(event_id),
                calendar_id=calendar_id,
                name="",
                type="",
                date=event_date,
                start_time="00:00",
                end_time="00:00",
                raw_time="",
            )
            hydrated = await self.client.fetch_event_detail_strict(
                stub, include_learners=include_learners
            )
            return hydrated.model_dump()

        raw, meta = await self._fetch_cached(
            target_key,
            self.settings.detail_cache_ttl,
            _fetch,
            operation_name=f"event_detail({event_id})",
            force_refresh=force_refresh,
        )
        return Event(**raw), meta

    async def hydrate_events_polite(
        self,
        events: list[Event],
        *,
        calendar_id: str,
        max_count: Optional[int] = None,
        include_learners: bool = False,
        force_refresh: bool = False,
    ) -> tuple[list[Event], list[str]]:
        """Politely hydrate events sequentially via the cache + rate limiter."""
        cap = min(max_count or self.settings.max_hydrate_per_call, self.settings.max_hydrate_per_call)
        warnings: list[str] = []
        hydrated_count = 0

        for evt in events:
            if not evt.id:
                continue
            if hydrated_count >= cap:
                warnings.append(
                    f"Hydratation plafonnée à {cap} événements pour protéger SI-Écoles "
                    f"(utilisez get_event_details pour un cours précis)."
                )
                break
            try:
                detail, meta = await self.get_event_details(
                    evt.calendar_id or calendar_id,
                    evt.id,
                    evt.date,
                    include_learners=include_learners,
                    force_refresh=force_refresh,
                )
                evt.details_loaded = detail.details_loaded
                evt.trainers = detail.trainers
                evt.groups = detail.groups
                evt.group_ids = detail.group_ids
                evt.author = detail.author
                evt.projects = detail.projects
                evt.full_details = detail.full_details
                if detail.room and not evt.room:
                    evt.room = detail.room
                if detail.status and not evt.status:
                    evt.status = detail.status
                if include_learners:
                    evt.learners = detail.learners
                    evt.learner_ids = detail.learner_ids
                if meta.warnings:
                    warnings.extend(meta.warnings)
                hydrated_count += 1
            except AgendintMCPError as exc:
                warnings.append(f"Détails indisponibles pour {evt.name} ({evt.date}): {exc.message}")
                if isinstance(exc, (CredentialError, CircuitOpenError)):
                    break

        return events, warnings

    async def get_resource_details(
        self, resource_id: int, *, force_refresh: bool = False
    ) -> tuple[dict[str, Any], CacheMeta]:
        return await self._fetch_cached(
            f"resource:{resource_id}",
            self.settings.resource_cache_ttl,
            lambda: self.client.fetch_resource_strict(resource_id),
            operation_name=f"resource_detail({resource_id})",
            force_refresh=force_refresh,
        )

    async def get_status(
        self, *, probe_site: bool = False, clear_cache: bool = False
    ) -> dict:
        cleared = await self.cache.clear() if clear_cache else 0
        probe_result: Optional[dict] = None
        if probe_site:
            try:
                cal_id, meta = await self.resolve_default_calendar(force_refresh=True)
                probe_result = {"ok": True, "calendar_id": cal_id, "cache": meta.to_dict()}
            except AgendintMCPError as exc:
                probe_result = {"ok": False, "code": exc.code, "message": exc.message, "hint": exc.hint}

        return {
            "ok": True,
            "authenticated": self.client.authenticated,
            "session_generation": self._session_generation,
            "resolved_calendar_id": self._resolved_calendar_id,
            "last_success_at": self._last_success_at,
            "last_error": self._last_error,
            "settings": self.settings.public_summary(),
            "rate_limiter": self.rate_limiter.stats(),
            "circuit_breaker": self.circuit_breaker.status(),
            "cache": await self.cache.stats(),
            "cache_cleared_entries": cleared,
            "probe": probe_result,
        }
