"""Signing in, CSRF, your own account, and the admin's Users page.

Only active with ``auth.mode: password`` (a server). Without it radar is one
person's board, as it always was: no sign-in, no CSRF token, every page open.

With it:

* every page and every button needs a signed-in account; an unsigned page
  load goes to /login, and an htmx call is told to go there (HX-Redirect);
* every change (POST and the like) carries the CSRF token, double-submitted:
  a cookie the page's own script reads, and an ``X-CSRF-Token`` header htmx
  sends on every request (``hx-headers`` on <body>) — another site's page
  can make the browser send the cookie but cannot read it to send the header;
* a temporary password (a new account, an admin's reset) must be changed
  before anything else opens;
* Settings and Users are for admins only.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from .. import users as usersvc
from ..config import Config
from ..db import Database

CSRF_COOKIE = "radar_csrf"
SESSION_COOKIE = "radar_session"
SAFE = {"GET", "HEAD", "OPTIONS"}
# Open without signing in. /logout too: signing out must work from a stale page.
PUBLIC_PATHS = ("/login", "/logout", "/healthz", "/auth/login", "/auth/callback",
                "/oauth2/callback")
PUBLIC_PREFIXES = ("/static/",)
# Read-only data another service may fetch with a token from RADAR_SERVICE_TOKENS
# (comma-separated) instead of a person's session: GET only, nothing else.
SERVICE_PATHS = ("/releases/data",)
SERVICE_TOKENS_ENV = "RADAR_SERVICE_TOKENS"
MIN_SERVICE_TOKEN = 32
# Plain HTML forms (they work before any script runs): the route checks the
# form's csrf field, since a middleware cannot read a form and leave it for the route.
FORM_CSRF_PATHS = ("/login", "/logout", "/account/password")
# Open while a temporary password waits to be changed.
PASSWORD_CHANGE_PATHS = ("/account/password", "/logout")
# Admins only.
ADMIN_PREFIXES = ("/settings", "/admin/")


def is_https(request: Request) -> bool:
    """uvicorn rewrites the scheme from X-Forwarded-Proto for a trusted proxy only."""
    return request.url.scheme == "https"


def safe_next(target: str | None) -> str:
    """Where to go after signing in: a path on this site, never another site."""
    target = (target or "").strip()
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


def service_tokens() -> list[str]:
    raw = os.environ.get(SERVICE_TOKENS_ENV, "")
    return [t for t in (x.strip() for x in raw.split(",")) if len(t) >= MIN_SERVICE_TOKEN]


def _service_allowed(request: Request) -> bool:
    if request.method != "GET" or request.url.path not in SERVICE_PATHS:
        return False
    auth = request.headers.get("authorization", "")
    scheme, _, sent = auth.partition(" ")
    if scheme.lower() != "bearer" or not sent.strip():
        return False
    sent = sent.strip()
    # compare against every token, so the time taken says nothing about which matched
    hits = [secrets.compare_digest(sent.encode(), t.encode()) for t in service_tokens()]
    return any(hits)


def _is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def _wants_html(request: Request) -> bool:
    return (
        request.method in ("GET", "HEAD")
        and "text/html" in request.headers.get("accept", "")
        and request.headers.get("hx-request") != "true"
    )


def _current_page(request: Request) -> str:
    """The page the user is looking at — for htmx, the page that made the call
    (HX-Current-URL), else the Referer — when it is on this host; else "/"."""
    for header in ("hx-current-url", "referer"):
        raw = request.headers.get(header) or ""
        if not raw:
            continue
        u = urlsplit(raw)
        if u.netloc and u.netloc != request.headers.get("host", request.url.netloc):
            continue
        page = (u.path or "/") + (f"?{u.query}" if u.query else "")
        if not page.startswith("/partials/"):
            return page
    return "/"


def _same_origin(request: Request) -> bool:
    """False only when the browser says the request came from another site."""
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return origin != "null"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlsplit(origin).netloc in {host, request.url.netloc}


def _direct_host(request: Request) -> bool:
    """True when the browser addressed radar by an IP address, localhost, or a
    one-word machine name. A DNS-rebinding page reaches radar under its own
    public domain name (Origin and Host then agree, so the same-origin check
    alone cannot tell), which always has a dot."""
    host = request.headers.get("host", "").strip().lower()
    if host.startswith("["):
        name = host[1:].split("]", 1)[0]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name in ("localhost", "") or name.endswith(".localhost") or "." not in name:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def _hardening(response: Response) -> Response:
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def _go_sign_in(request: Request, target: str, message: str, status: int) -> Response:
    if _wants_html(request):
        return RedirectResponse(target, status_code=303)
    if request.headers.get("hx-request") == "true":
        # htmx follows HX-Redirect with a full page load
        return Response(message, status_code=status, headers={"HX-Redirect": target})
    return JSONResponse({"error": message}, status_code=status)


def install(
    app: FastAPI, config: Config, db_path: str, templates: Jinja2Templates,
    provider: Any = None,
) -> None:
    """The middleware and the routes. Called first in create_app, so these routes
    are matched before the skill routes' catch-alls (/{kind}/...)."""
    accounts = config.auth.accounts
    sso = config.auth.mode == "oidc"
    oidc_cfg = config.auth.oidc
    passwords = not sso or oidc_cfg.password_login
    if sso and provider is None:
        from .oidc import Provider

        provider = Provider(oidc_cfg)

    @app.middleware("http")
    async def sign_in_and_csrf(request: Request, call_next: Callable) -> Response:
        request.state.account = None
        request.state.accounts = accounts
        sent = request.cookies.get(CSRF_COOKIE)
        request.state.csrf = sent or secrets.token_urlsafe(24)
        if not accounts:
            # One person's radar, no sign-in: still refuse another site's
            # form posts (restart, settings, skill runs), and changes asked
            # under a domain name, which is how a rebinding page arrives.
            if request.method not in SAFE and not (_same_origin(request)
                                                   and _direct_host(request)):
                return JSONResponse(
                    {"error": "refused: without sign-in, radar takes changes only from a page "
                              "opened at localhost or an IP address (and from that page)"},
                    status_code=403)
            return _hardening(await call_next(request))
        response = _hardening(await _guard(request, call_next))
        already = any(
            h.startswith(CSRF_COOKIE + "=") for h in response.headers.getlist("set-cookie")
        )
        if not sent and not already:
            # Not HttpOnly: the page's script reads nothing from it, but htmx's
            # header comes from the template, which got it from here.
            response.set_cookie(
                CSRF_COOKIE, request.state.csrf, samesite="lax", secure=is_https(request)
            )
        return response

    async def _guard(request: Request, call_next: Callable) -> Response:
        path = request.url.path
        token = request.cookies.get(CSRF_COOKIE)
        if request.method not in SAFE and path not in FORM_CSRF_PATHS:
            got = request.headers.get("x-csrf-token")
            if not token or not got or not secrets.compare_digest(token, got):
                return _go_sign_in(
                    request, _current_page(request),
                    "the page is out of date (CSRF check failed) — reload it and try again",
                    403,
                )
        if _is_public(path):
            return await call_next(request)
        if _service_allowed(request):
            return await call_next(request)
        with Database(db_path) as db:
            account = usersvc.session_user(db, request.cookies.get(SESSION_COOKIE))
        if account is None:
            if request.method in SAFE and not request.headers.get("hx-request") \
                    and not path.startswith("/partials/"):
                target = path + (f"?{request.url.query}" if request.url.query else "")
            else:  # an htmx call or a post: come back to the page it came from
                target = _current_page(request)
            query = "" if target == "/" else "?" + urlencode({"next": target})
            return _go_sign_in(request, "/login" + query, "sign in first", 401)
        request.state.account = account
        if account["must_change_password"] and path not in PASSWORD_CHANGE_PATHS:
            return _go_sign_in(
                request, "/account/password", "choose your own password first", 403
            )
        if path.startswith(ADMIN_PREFIXES) and not account["is_admin"]:
            if _wants_html(request):
                return _plain(request, "refused.html", 403,
                              text="Only an admin can open this page.")
            return JSONResponse({"error": "only an admin can do that"}, status_code=403)
        return await call_next(request)

    def _plain(request: Request, template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, template, ctx, status_code=status)

    def _form_csrf(request: Request, form: Any) -> bool:
        cookie = request.cookies.get(CSRF_COOKIE) or ""
        got = str(form.get("csrf") or "")
        return bool(cookie and got and secrets.compare_digest(cookie, got))

    def _address(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def _need_accounts() -> None:
        if not accounts:
            raise usersvc.AccountError("accounts are used only when auth.mode is password")

    router = APIRouter()

    # ------------------------------------------------------------------ sign in / out

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Response:
        if not accounts:
            return RedirectResponse("/", status_code=303)
        nxt = safe_next(request.query_params.get("next"))
        with Database(db_path) as db:
            if usersvc.session_user(db, request.cookies.get(SESSION_COOKIE)):
                return RedirectResponse(nxt, status_code=303)
            none_yet = usersvc.count(db) == 0
        return _login_page(request, 200, next=nxt, name="", error=request.query_params.get("why"),
                           no_accounts=none_yet)

    @router.post("/login", response_class=HTMLResponse)
    async def login(request: Request) -> Response:
        if not accounts:
            return RedirectResponse("/", status_code=303)
        form = await request.form()
        name = usersvc.normalise_name(str(form.get("name") or ""))
        nxt = safe_next(str(form.get("next") or ""))
        with Database(db_path) as db:
            none_yet = usersvc.count(db) == 0

            def again(error: str, status: int) -> HTMLResponse:
                return _login_page(request, status, next=nxt, name=name, error=error,
                                   no_accounts=none_yet)

            if not passwords:
                return again(f"Sign in with {oidc_cfg.label}.", 403)

            if not _form_csrf(request, form):
                return again("The page was out of date. Try again.", 403)
            address = _address(request)
            try:
                account = usersvc.authenticate(
                    db, name, str(form.get("password") or ""), address=address,
                    shared=address in config.auth.trusted_proxies,
                )
            except usersvc.LoginRefused as exc:
                return again(str(exc).capitalize() + ".", 429 if exc.locked else 401)
            token = usersvc.start_session(
                db, account["name"], days=config.auth.session_days,
                user_agent=request.headers.get("user-agent", ""),
            )
        target = "/account/password" if account["must_change_password"] else nxt
        return _signed_in(request, token, target)

    def _signed_in(request: Request, token: str, target: str) -> Response:
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=config.auth.session_days * 86400, httponly=True,
            samesite="lax", secure=is_https(request), path="/",
        )
        # a fresh CSRF token per sign-in: one planted before it is of no use after
        response.set_cookie(
            CSRF_COOKIE, secrets.token_urlsafe(24), samesite="lax", secure=is_https(request)
        )
        return response

    def _login_page(request: Request, status: int, **ctx: Any) -> HTMLResponse:
        return _plain(request, "login.html", status, sso=sso and oidc_cfg.label,
                      passwords=passwords, **ctx)

    if sso:
        from . import oidc

        def _sso_session(request: Request, account: dict[str, Any], target: str) -> Response:
            with Database(db_path) as db:
                token = usersvc.start_session(
                    db, account["name"], days=config.auth.session_days,
                    user_agent=request.headers.get("user-agent", ""),
                )
            return _signed_in(request, token, safe_next(target))

        def _sso_refused(request: Request, message: str, status: int) -> Response:
            with Database(db_path) as db:
                none_yet = usersvc.count(db) == 0
            return _login_page(request, status, next="/", name="", error=message,
                               no_accounts=none_yet)

        oidc.install(router, oidc_cfg, db_path, provider, start_session=_sso_session,
                     refuse=_sso_refused, safe_next=safe_next)

    @router.post("/logout")
    def logout(request: Request) -> Response:
        """Always signs out, even from a stale page: a forged sign-out cannot
        happen anyway (the Lax session cookie is not sent on another site's POST)."""
        if accounts:
            with Database(db_path) as db:
                usersvc.end_session(db, request.cookies.get(SESSION_COOKIE))
        target = "/login" if accounts else "/"
        if sso:
            from .oidc import logout_url, site_root

            # also end the provider's session, or "Sign in" walks straight back in;
            # it comes back to the site root, the logout URL registered with the provider
            target = logout_url(oidc_cfg, provider, site_root(oidc_cfg, request)) or target
        response = RedirectResponse(target, status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # ------------------------------------------------------------------ your account

    def _account_page(request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        with Database(db_path) as db:
            fresh = usersvc.get(db, request.state.account["name"])
        ctx.setdefault("error", None)
        ctx.setdefault("done", None)
        return _plain(request, "password.html", status, account=fresh,
                      min_password=usersvc.MIN_PASSWORD, **ctx)

    @router.get("/account/password", response_class=HTMLResponse)
    def password_page(request: Request) -> Response:
        if not accounts:
            return RedirectResponse("/", status_code=303)
        return _account_page(request)

    @router.post("/account/password", response_class=HTMLResponse)
    async def change_password(request: Request) -> Response:
        _need_accounts()
        account = request.state.account
        form = await request.form()
        if not _form_csrf(request, form):
            return _account_page(request, 403, error="The page was out of date. Try again.")
        if form.get("what") == "profile":
            if account["must_change_password"]:
                return _account_page(request, 400, error="Choose your own password first.")
            try:
                with Database(db_path) as db:
                    usersvc.set_profile(
                        db, account["name"],
                        display_name=str(form.get("display_name") or ""),
                        gitlab_username=str(form.get("gitlab_username") or ""),
                    )
            except usersvc.AccountError as exc:
                return _account_page(request, 400, error=str(exc).capitalize() + ".")
            return _account_page(request, done="Saved.")
        new = str(form.get("new") or "")
        if new != str(form.get("confirm") or ""):
            return _account_page(request, 400, error="The two new passwords are not the same.")
        try:
            with Database(db_path) as db:
                usersvc.change_own_password(
                    db, account["name"], str(form.get("current") or ""), new,
                    keep_token=request.cookies.get(SESSION_COOKIE),
                )
        except usersvc.AccountError as exc:
            return _account_page(request, 400, error=str(exc).capitalize() + ".")
        if account["must_change_password"]:
            return RedirectResponse("/", status_code=303)
        return _account_page(request, done="Your password is changed.")

    # ------------------------------------------------------------------ admin: users

    @router.get("/admin/users", response_class=HTMLResponse)
    def users_page(request: Request) -> HTMLResponse:
        _need_accounts()
        with Database(db_path) as db:
            people = usersvc.list_(db)
            log = [e for e in usersvc.audit_log(db, 100) if e["action"].startswith("user.")]
        return _plain(request, "admin_users.html", users=people, log=log,
                      min_password=usersvc.MIN_PASSWORD)

    async def _body(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    def _me(request: Request) -> str:
        return request.state.account["name"]

    @router.post("/admin/users")
    async def add_user(request: Request) -> JSONResponse:
        _need_accounts()
        body = await _body(request)
        with Database(db_path) as db:
            user, password = usersvc.add(
                db, str(body.get("name") or ""), by=_me(request), admin=bool(body.get("admin")),
                display_name=str(body.get("display_name") or ""),
                gitlab_username=str(body.get("gitlab_username") or ""),
                email=str(body.get("email") or ""),
            )
        return JSONResponse({"user": user, "password": password})

    @router.post("/admin/users/{name}/reset")
    def reset(request: Request, name: str) -> JSONResponse:
        _need_accounts()
        with Database(db_path) as db:
            password = usersvc.reset_password(db, name, by=_me(request))
        return JSONResponse({"password": password})

    @router.post("/admin/users/{name}/admin")
    async def make_admin(request: Request, name: str) -> JSONResponse:
        _need_accounts()
        body = await _body(request)
        with Database(db_path) as db:
            user = usersvc.set_admin(db, name, bool(body.get("admin")), by=_me(request))
        return JSONResponse({"user": user})

    @router.post("/admin/users/{name}/disabled")
    async def disable(request: Request, name: str) -> JSONResponse:
        _need_accounts()
        body = await _body(request)
        with Database(db_path) as db:
            user = usersvc.set_disabled(db, name, bool(body.get("disabled")), by=_me(request))
        return JSONResponse({"user": user})

    @router.post("/admin/users/{name}/profile")
    async def profile(request: Request, name: str) -> JSONResponse:
        _need_accounts()
        body = await _body(request)
        with Database(db_path) as db:
            user = usersvc.set_profile(
                db, name,
                display_name=body.get("display_name"),
                gitlab_username=body.get("gitlab_username"),
                email=body.get("email"),
                by=_me(request),
            )
        return JSONResponse({"user": user})

    @router.post("/admin/users/{name}/merge")
    async def merge(request: Request, name: str) -> JSONResponse:
        _need_accounts()
        body = await _body(request)
        with Database(db_path) as db:
            user = usersvc.merge(db, name, str(body.get("into") or ""), by=_me(request))
        return JSONResponse({"user": user})

    @app.exception_handler(usersvc.AccountError)
    async def account_error(request: Request, exc: usersvc.AccountError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=400)

    app.include_router(router)
