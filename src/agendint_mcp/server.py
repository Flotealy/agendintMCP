"""MCP server (mcp 2.x) exposing smart, resilient, rate-limited SI-Écoles timetable tools."""

from __future__ import annotations

import json
import logging
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from mcp.server.mcpserver import MCPServer

from .config import Settings, load_settings
from .resilience import (
    AgendintMCPError,
    CacheMeta,
    ResilientAgendaManager,
    _merge_cache_metas,
)
from .schedule import (
    compute_free_slots,
    compute_now_and_next,
    filter_events,
    format_event,
    is_cancelled,
    normalize_text,
    now_paris,
    render_ical,
    resolve_period,
    summarize_events,
)

# Strictly log to stderr — stdout is reserved for MCP JSON-RPC frames.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("agendint_mcp.server")

_manager: Optional[ResilientAgendaManager] = None


def _get_manager() -> ResilientAgendaManager:
    global _manager
    if _manager is None:
        settings = load_settings()
        _manager = ResilientAgendaManager(settings)
    return _manager


def _scrub_secrets(text: str, settings: Optional[Settings]) -> str:
    if not text or settings is None:
        return text
    secret = settings.get_password_value()
    if secret and len(secret) >= 2:
        text = text.replace(secret, "***")
    return text


def _json_ok(payload: dict[str, Any]) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False, indent=2)


def _json_error(exc: Exception, settings: Optional[Settings] = None) -> str:
    if isinstance(exc, AgendintMCPError):
        body = {
            "ok": False,
            "error": {
                "code": exc.code,
                "message": _scrub_secrets(exc.message, settings),
                "retryable": exc.retryable,
                "hint": exc.hint,
            },
        }
    elif isinstance(exc, ValueError):
        body = {
            "ok": False,
            "error": {
                "code": "invalid_input",
                "message": _scrub_secrets(str(exc), settings),
                "retryable": False,
                "hint": "Vérifiez les paramètres fournis (dates YYYY-MM-DD, période, IDs).",
            },
        }
    else:
        logger.exception("Unexpected error in MCP tool")
        body = {
            "ok": False,
            "error": {
                "code": "internal_error",
                "message": _scrub_secrets(f"Erreur interne inattendue: {type(exc).__name__}: {exc}", settings),
                "retryable": False,
                "hint": "Consultez get_connection_status ou les logs stderr pour plus de détails.",
            },
        }
    return json.dumps(body, ensure_ascii=False, indent=2)


@asynccontextmanager
async def _lifespan(_server: MCPServer) -> AsyncIterator[None]:
    manager = _get_manager()
    logger.info(
        "agendint-mcp ready (max_rps=%.2f, burst=%d, concurrency=%d, cache_ttl=%ds).",
        manager.settings.max_rps,
        manager.settings.rate_burst,
        manager.settings.max_concurrency,
        manager.settings.cache_ttl,
    )
    try:
        yield
    finally:
        await manager.aclose()
        logger.info("agendint-mcp shut down cleanly.")


mcp = MCPServer("agendint", lifespan=_lifespan)


async def _resolve_cal_id(
    manager: ResilientAgendaManager,
    calendar_id: Optional[str],
    *,
    force_refresh: bool = False,
) -> tuple[str, Optional[CacheMeta]]:
    if calendar_id and calendar_id.strip():
        return calendar_id.strip(), None
    return await manager.resolve_default_calendar(force_refresh=force_refresh)


@mcp.tool()
async def get_my_schedule(
    period: str = "this_week",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    calendar_id: Optional[str] = None,
    include_cancelled: bool = False,
    include_details: bool = False,
    force_refresh: bool = False,
) -> str:
    """Récupère intelligemment l'emploi du temps (EDT) avec résumés par jour et par type.

    Utilise un cache mensuel persistant (1 seule requête SI-Écoles par mois non caché)
    et sert le cache de secours si le site est temporairement inaccessible.

    Args:
        period: today, tomorrow, this_week, next_week, this_month, next_7_days, next_14_days.
        start_date: Date de début optionnelle (YYYY-MM-DD). Remplace period si renseignée.
        end_date: Date de fin optionnelle (YYYY-MM-DD).
        calendar_id: ID de calendrier SI-Écoles (ex: USR12345). Auto-détecté si omis.
        include_cancelled: Inclure les cours annulés dans la liste retournée.
        include_details: Hydrater les détails (profs, groupes, salle exacte), plafonné pour éviter le spam.
        force_refresh: Ignorer le cache frais et interroger SI-Écoles.
    """
    manager = _get_manager()
    try:
        start, end = resolve_period(period, start_date, end_date)
        cal_id, cal_meta = await _resolve_cal_id(manager, calendar_id, force_refresh=False)
        events, evt_meta = await manager.get_events_range(
            cal_id, start, end, force_refresh=force_refresh
        )
        metas = [m for m in (cal_meta, evt_meta) if m is not None]
        merged_meta = _merge_cache_metas(metas)

        summary = summarize_events(events)
        visible = events if include_cancelled else [e for e in events if not is_cancelled(e)]

        extra_warnings: list[str] = []
        if include_details and visible:
            visible, extra_warnings = await manager.hydrate_events_polite(
                visible,
                calendar_id=cal_id,
                force_refresh=force_refresh,
            )

        meta_dict = merged_meta.to_dict()
        for w in extra_warnings:
            if w not in meta_dict["warnings"]:
                meta_dict["warnings"].append(w)

        return _json_ok(
            {
                "calendar_id": cal_id,
                "period": {
                    "label": "custom" if (start_date or end_date) else period,
                    "start_date": start.isoformat(),
                    "end_date": end.isoformat(),
                },
                "include_cancelled": include_cancelled,
                "summary": summary,
                "events": [format_event(e) for e in visible],
                "cache": meta_dict,
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def get_now_and_next(
    calendar_id: Optional[str] = None,
    lookahead_days: int = 14,
    include_details: bool = True,
    force_refresh: bool = False,
) -> str:
    """Indique le cours en cours, le prochain cours et le reste de la journée (heure de Paris).

    Si include_details=True, seuls le cours actuel et le prochain cours sont hydratés
    (au maximum 2 requêtes, mises en cache).

    Args:
        calendar_id: ID de calendrier (auto-détecté si omis).
        lookahead_days: Nombre de jours d'horizon pour trouver le prochain cours (1 à 60).
        include_details: Charger profs/groupes du cours actuel et du prochain cours.
        force_refresh: Forcer la mise à jour depuis SI-Écoles.
    """
    manager = _get_manager()
    try:
        horizon = max(1, min(60, int(lookahead_days)))
        now = now_paris()
        start = now.date()
        end = start + timedelta(days=horizon - 1)

        cal_id, cal_meta = await _resolve_cal_id(manager, calendar_id)
        events, evt_meta = await manager.get_events_range(
            cal_id, start, end, force_refresh=force_refresh
        )
        merged_meta = _merge_cache_metas([m for m in (cal_meta, evt_meta) if m is not None])

        snapshot = compute_now_and_next(events, now=now)
        extra_warnings: list[str] = []

        if include_details:
            for slot_key in ("current_event", "next_event"):
                slot = snapshot.get(slot_key)
                if not slot:
                    continue
                evt_data = slot["event"]
                evt_id = evt_data.get("id")
                evt_date = evt_data.get("date")
                if not evt_id or not evt_date:
                    continue
                try:
                    detail, d_meta = await manager.get_event_details(
                        cal_id, str(evt_id), str(evt_date), force_refresh=force_refresh
                    )
                    if detail.details_loaded:
                        evt_data["details_loaded"] = True
                        evt_data["trainers"] = detail.trainers or []
                        evt_data["groups"] = detail.groups or []
                        evt_data["author"] = detail.author
                        evt_data["projects"] = detail.projects
                        if detail.room and not evt_data.get("room"):
                            evt_data["room"] = detail.room
                    if d_meta.warnings:
                        extra_warnings.extend(d_meta.warnings)
                except AgendintMCPError as exc:
                    extra_warnings.append(f"Détails indisponibles pour {evt_data.get('name')}: {exc.message}")

        meta_dict = merged_meta.to_dict()
        for w in extra_warnings:
            if w not in meta_dict["warnings"]:
                meta_dict["warnings"].append(w)

        return _json_ok(
            {
                "calendar_id": cal_id,
                **snapshot,
                "cache": meta_dict,
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def search_schedule(
    query: Optional[str] = None,
    event_types: Optional[list[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    only_cancelled: bool = False,
    include_cancelled: bool = True,
    calendar_id: Optional[str] = None,
    force_refresh: bool = False,
) -> str:
    """Recherche dans l'EDT (insensible aux accents et à la casse) par mot-clé, type ou annulation.

    Par défaut, cherche sur les 30 prochains jours si aucune date n'est précisée.

    Args:
        query: Texte recherché dans le titre, la salle, le type, le statut, etc.
        event_types: Liste de types (ex: ["CM", "TD", "EXA"]).
        start_date: Début optionnel (YYYY-MM-DD).
        end_date: Fin optionnelle (YYYY-MM-DD).
        only_cancelled: Ne retourner que les cours annulés.
        include_cancelled: Inclure les cours annulés dans les résultats.
        calendar_id: ID de calendrier (auto-détecté si omis).
        force_refresh: Forcer la mise à jour depuis SI-Écoles.
    """
    manager = _get_manager()
    try:
        now = now_paris().date()
        if not start_date and not end_date:
            start = now
            end = now + timedelta(days=29)
        else:
            start, end = resolve_period("custom", start_date, end_date)

        cal_id, cal_meta = await _resolve_cal_id(manager, calendar_id)
        events, evt_meta = await manager.get_events_range(
            cal_id, start, end, force_refresh=force_refresh
        )
        matched = filter_events(
            events,
            query=query,
            event_types=event_types,
            only_cancelled=only_cancelled,
            include_cancelled=include_cancelled,
        )
        merged_meta = _merge_cache_metas([m for m in (cal_meta, evt_meta) if m is not None])
        return _json_ok(
            {
                "calendar_id": cal_id,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "query": query,
                "event_types": event_types,
                "count": len(matched),
                "summary": summarize_events(matched),
                "events": [format_event(e) for e in matched],
                "cache": merged_meta.to_dict(),
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def find_free_slots(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    day_start: str = "08:00",
    day_end: str = "19:00",
    min_duration_minutes: int = 60,
    include_weekends: bool = False,
    calendar_id: Optional[str] = None,
) -> str:
    """Trouve les créneaux libres dans l'emploi du temps sur une période donnée.

    Les cours annulés sont ignorés lors du calcul des créneaux occupés.
    Par défaut, analyse la semaine en cours (lundi à vendredi si include_weekends=False).
    """
    manager = _get_manager()
    try:
        start, end = resolve_period("this_week", start_date, end_date)
        cal_id, cal_meta = await _resolve_cal_id(manager, calendar_id)
        events, evt_meta = await manager.get_events_range(cal_id, start, end)
        days = compute_free_slots(
            events,
            start,
            end,
            day_start=day_start,
            day_end=day_end,
            min_duration_minutes=min_duration_minutes,
            include_weekends=include_weekends,
        )
        merged_meta = _merge_cache_metas([m for m in (cal_meta, evt_meta) if m is not None])
        total_free_minutes = sum(d["free_minutes"] for d in days)
        return _json_ok(
            {
                "calendar_id": cal_id,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "day_window": {"start": day_start, "end": day_end},
                "min_duration_minutes": min_duration_minutes,
                "total_free_hours": round(total_free_minutes / 60.0, 2),
                "days": days,
                "cache": merged_meta.to_dict(),
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def get_event_details(
    event_id: str,
    event_date: str,
    calendar_id: Optional[str] = None,
    include_learners: bool = False,
    force_refresh: bool = False,
) -> str:
    """Récupère les détails complets d'un cours (formateurs, groupes, salle, auteur, apprenants)."""
    manager = _get_manager()
    try:
        # Validate event_date format early.
        resolve_period("custom", event_date, event_date)
        cal_id, cal_meta = await _resolve_cal_id(manager, calendar_id)
        event, detail_meta = await manager.get_event_details(
            cal_id,
            str(event_id).strip(),
            event_date.strip(),
            include_learners=include_learners,
            force_refresh=force_refresh,
        )
        merged_meta = _merge_cache_metas([m for m in (cal_meta, detail_meta) if m is not None])
        return _json_ok(
            {
                "calendar_id": cal_id,
                "event": format_event(event, include_learners=include_learners),
                "full_details": event.full_details or {},
                "cache": merged_meta.to_dict(),
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def list_calendars(
    search: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 50,
    force_refresh: bool = False,
) -> str:
    """Liste et recherche les agendas SI-Écoles disponibles (utilisateurs, projets, ressources)."""
    manager = _get_manager()
    try:
        calendars, meta = await manager.get_calendars(force_refresh=force_refresh)
        default_id: Optional[str] = None
        try:
            default_id, _ = await manager.resolve_default_calendar(force_refresh=False)
        except AgendintMCPError:
            default_id = None

        filtered = calendars
        if category and category.strip():
            norm_cat = normalize_text(category)
            filtered = [c for c in filtered if norm_cat in normalize_text(c.category)]
        if search and search.strip():
            norm_q = normalize_text(search)
            filtered = [
                c for c in filtered if norm_q in normalize_text(f"{c.id} {c.name} {c.category}")
            ]

        cap = max(1, min(200, int(limit)))
        items = [
            {
                "id": c.id,
                "name": c.name,
                "category": c.category,
                "is_default": c.id == default_id,
            }
            for c in filtered[:cap]
        ]
        return _json_ok(
            {
                "default_calendar_id": default_id,
                "total_available": len(calendars),
                "matched_count": len(filtered),
                "returned_count": len(items),
                "calendars": items,
                "cache": meta.to_dict(),
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def get_resource_details(
    resource_id: int,
    force_refresh: bool = False,
) -> str:
    """Récupère les informations d'une ressource SI-Écoles (salle, matériel, etc.)."""
    manager = _get_manager()
    try:
        details, meta = await manager.get_resource_details(
            int(resource_id), force_refresh=force_refresh
        )
        return _json_ok(
            {
                "resource_id": int(resource_id),
                "details": details,
                "cache": meta.to_dict(),
            }
        )
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def export_schedule_ical(
    period: str = "this_week",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    calendar_id: Optional[str] = None,
    include_cancelled: bool = False,
    output_path: Optional[str] = None,
) -> str:
    """Exporte l'emploi du temps au format RFC 5545 iCalendar (.ics)."""
    manager = _get_manager()
    try:
        start, end = resolve_period(period, start_date, end_date)
        cal_id, cal_meta = await _resolve_cal_id(manager, calendar_id)
        events, evt_meta = await manager.get_events_range(cal_id, start, end)
        visible = events if include_cancelled else [e for e in events if not is_cancelled(e)]
        ics_content = render_ical(visible, calendar_name=f"EDT {cal_id}")
        merged_meta = _merge_cache_metas([m for m in (cal_meta, evt_meta) if m is not None])

        saved_to: Optional[str] = None
        if output_path and output_path.strip():
            target = Path(output_path.strip()).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(ics_content, encoding="utf-8")
            saved_to = str(target.resolve())

        payload: dict[str, Any] = {
            "calendar_id": cal_id,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "event_count": len(visible),
            "saved_to": saved_to,
            "cache": merged_meta.to_dict(),
        }
        if saved_to is None:
            payload["ical"] = ics_content
        return _json_ok(payload)
    except Exception as exc:
        return _json_error(exc, manager.settings)


@mcp.tool()
async def get_connection_status(
    probe_site: bool = False,
    clear_cache: bool = False,
) -> str:
    """Retourne l'état de connexion, du rate limiter, du circuit breaker et du cache."""
    manager = _get_manager()
    try:
        status = await manager.get_status(probe_site=probe_site, clear_cache=clear_cache)
        return json.dumps(status, ensure_ascii=False, indent=2)
    except Exception as exc:
        return _json_error(exc, manager.settings)


def main() -> None:
    """Entrypoint for the ``agendint-mcp`` console script (stdio transport)."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
