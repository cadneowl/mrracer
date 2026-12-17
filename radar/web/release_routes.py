"""The Releases page: each tracked release as a timeline, its managers as rings
on it, their people and tickets one click away.

Everyone who can see the board can see this page. The data is the
``ReleaseMonitor``'s last read of Jira (refreshed on the scheduler, never while a
request waits) joined with the merge requests radar already stores, so a
ticket's MRs come from radar's own GitLab data.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from ..config import Config, ReleaseVersion
from ..db import Database
from ..releases import (
    SCHEMA,
    ReleaseData,
    ReleaseMonitor,
    mark_current,
    mr_index,
    release_view,
)
from .settings_routes import _json_script

_MR_SQL = (
    "SELECT project_id, mr_iid, title, source_branch, description, state, draft, web_url "
    "FROM mr_snapshots"
)


def install(
    app: FastAPI,
    config: Config,
    db_path: str,
    templates: Jinja2Templates,
    monitor: ReleaseMonitor | None,
) -> None:
    cfg = config.releases
    router = APIRouter()
    browse = (config.jira.base_url or "").rstrip("/")

    def _today():
        return datetime.now(ZoneInfo(config.calendar.default_timezone)).date()

    def _mrs() -> dict:
        with Database(db_path) as db:
            rows = [dict(r) for r in db.conn.execute(_MR_SQL).fetchall()]
        return mr_index(rows, config.jira.project_keys)

    def _payload() -> dict:
        snap = monitor.snapshot() if monitor else None
        pinned = {v.name: v for v in cfg.versions}
        mrs = _mrs()
        today = _today()
        releases = [
            release_view(cfg, pinned.get(r.name) or ReleaseVersion(name=r.name), r, today, mrs,
                         browse, org=snap.org, roles=snap.roles)
            for r in (snap.releases if snap else ())
        ]
        if snap is None:
            releases = [release_view(cfg, v, ReleaseData(name=v.name), today, mrs, browse)
                        for v in cfg.versions]
        org_status = (
            {"source": "ekb", "as_of": snap.org_as_of, "error": snap.org_error}
            if monitor and monitor.has_org else
            {"source": "config" if cfg.managers else "none", "as_of": "",
             "error": "" if cfg.managers else (
                 "EKB_MCP_TOKEN is not set, so EKB's org chart cannot be read"
                 if cfg.ekb_url else
                 "Managers come from EKB's org chart: set releases.ekb_url and EKB_MCP_TOKEN")}
        )
        if snap and monitor and monitor.has_org and snap.org_error:
            org_status["error"] = snap.org_error
        return {
            "schema": SCHEMA,
            "releases": mark_current(releases),
            "org": org_status,
            "checked_at": snap.checked_at.isoformat() if snap and snap.checked_at else None,
            "error": (snap.error if snap else "")
            or ("" if monitor else "Jira is not configured: set JIRA_BASE_URL, JIRA_EMAIL "
                                   "and JIRA_API_TOKEN, then restart radar"),
            "loading": bool(monitor and snap and snap.checked_at is None and not snap.error),
            "poll_minutes": cfg.poll_interval_minutes,
        }

    def _need_enabled() -> None:
        if not cfg.enabled:
            raise HTTPException(status_code=404, detail="release tracking is not configured")

    @router.get("/releases", response_class=HTMLResponse)
    def releases_page(request: Request) -> HTMLResponse:
        if not cfg.enabled:
            return templates.TemplateResponse(request, "releases.html", {
                "enabled": False, "data": _json_script({}),
            })
        return templates.TemplateResponse(request, "releases.html", {
            "enabled": True, "data": _json_script(_payload()),
        })

    @router.get("/releases/data")
    def releases_data(release: str | None = None) -> JSONResponse:
        """Everything the page shows, as JSON. ``?release=2027.1.0`` keeps just that one;
        another service may read it with a token (see accounts.SERVICE_PATHS)."""
        _need_enabled()
        payload = _payload()
        if release:
            payload["releases"] = [r for r in payload["releases"] if r["name"] == release]
            if not payload["releases"]:
                raise HTTPException(status_code=404, detail=f"radar does not track {release}")
        return JSONResponse(payload)

    @router.post("/releases/refresh")
    def releases_refresh() -> JSONResponse:
        """Read Jira again now (after an edit there), then answer like /releases/data.
        Runs in the thread pool; the page waits on it for the few seconds a pass
        takes (at most ReleaseMonitor.REFRESH_WAIT, then 202 with what it has).
        The org chart keeps its own schedule."""
        _need_enabled()
        if monitor is None:
            raise HTTPException(status_code=409, detail="Jira is not configured")
        done = monitor.refresh_now()
        return JSONResponse(_payload(), status_code=200 if done else 202)

    app.include_router(router)
