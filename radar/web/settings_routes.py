"""Settings: every config.yaml block, editable from the browser, saved back to
config.yaml; a restart applies it. With accounts, only admins reach these
routes (see accounts.ADMIN_PREFIXES); every save is in the audit log, diff
included.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import settings as settingsvc
from .. import users as usersvc
from ..config import Config, ConfigError, load_config
from ..db import Database


def _json_script(value: Any) -> Markup:
    """JSON safe to put inside a <script type="application/json"> element."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return Markup(text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def install(
    app: FastAPI,
    config: Config,
    db_path: str,
    templates: Jinja2Templates,
    busy: Callable[[], list[str]],
) -> None:
    router = APIRouter()

    def _path() -> Path:
        if config.path is None:
            raise ValueError("this radar was not started from a config file")
        return config.path

    def _user(request: Request) -> str:
        account = getattr(request.state, "account", None)
        return account["name"] if account else "(no sign-in)"

    def _audit(user: str, action: str, detail: dict) -> None:
        with Database(db_path) as db:
            usersvc.audit(db, user, action, detail)

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> HTMLResponse:
        path = _path()
        data = settingsvc.view(path)
        with Database(db_path) as db:
            history = [e for e in usersvc.audit_log(db, 200)
                       if e["action"].startswith("settings.")][:30]
        return templates.TemplateResponse(request, "settings.html", {
            "data": _json_script(data),
            "path": str(path),
            "unknown": data["unknown"],
            "env": settingsvc.env_status(),
            "pending": settingsvc.pending(config, path),
            "can_restart": bool(getattr(app.state, "can_restart", False)),
            "busy": busy(),
            "history": history,
        })

    async def _body(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        return body

    def _problems(exc: settingsvc.SettingsError, status: int = 400) -> JSONResponse:
        conflict = isinstance(exc, settingsvc.Conflict)
        return JSONResponse(
            {"error": "not saved", "problems": exc.problems, "conflict": conflict},
            status_code=409 if conflict else status,
        )

    @router.post("/settings")
    async def save(request: Request) -> JSONResponse:
        body = await _body(request)
        path = _path()
        try:
            _, diff = settingsvc.save(
                path,
                user=_user(request),
                base_digest=str(body.get("digest") or ""),
                changes=body.get("changes") if body.get("text") is None else None,
                text=body.get("text"),
                on_audit=_audit,
            )
        except settingsvc.SettingsError as exc:
            return _problems(exc)
        text = settingsvc.read_text(path)
        return JSONResponse({
            "saved": True,
            "diff": diff,
            "digest": settingsvc.digest(text),
            "text": text,
            "pending": settingsvc.pending(config, path),
        })

    @router.post("/settings/check")
    async def check(request: Request) -> JSONResponse:
        """What a save would write, and whether radar would load it — writing nothing."""
        body = await _body(request)
        path = _path()
        before = settingsvc.read_text(path)
        try:
            text = body.get("text")
            if text is None:
                text = settingsvc.render(path, body.get("changes") or {})
            settingsvc._check(text if text.endswith("\n") else text + "\n", path)
        except settingsvc.SettingsError as exc:
            return _problems(exc)
        return JSONResponse({"ok": True, "diff": settingsvc._diff(before, text, path)})

    @router.post("/settings/restart")
    def restart(request: Request) -> JSONResponse:
        """Restart radar so it reads config.yaml again. Refused while a skill is
        running: a restart ends every run in progress (they live in this process)."""
        server = getattr(app.state, "server", None)
        if not getattr(app.state, "can_restart", False) or server is None:
            return JSONResponse(
                {"error": "this radar was not started by `radar serve`: restart it yourself"},
                status_code=400,
            )
        try:
            load_config(_path())
        except ConfigError as exc:
            return JSONResponse(
                {"error": "config.yaml does not load", "problems": [str(exc)]}, status_code=400
            )
        running = busy()
        if running:
            return JSONResponse(
                {"error": f"still running: {', '.join(running)}. Restart when they finish, "
                          "or stop them first — a restart ends every run in progress."},
                status_code=409,
            )
        _audit(_user(request), "settings.restart", {})
        app.state.restart_requested = True
        # answer first, then let uvicorn shut down cleanly; `radar serve` starts again
        threading.Timer(0.3, setattr, args=(server, "should_exit", True)).start()
        return JSONResponse({"restarting": True})

    app.include_router(router)
