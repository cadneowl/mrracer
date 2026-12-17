"""Sign-in through an OpenID Connect provider (the company's Auth0 tenant).

The authorization code flow with PKCE, all on the server:

  /auth/login     a fresh state, nonce and PKCE verifier are kept in the
                  database (single use, ten minutes); the browser goes to the
                  provider's /authorize.
  /auth/callback  the provider sends the browser back with a code; radar trades
                  it at the token endpoint (with the client secret and the
                  verifier), checks the ID token — signature against the
                  provider's published keys, issuer, audience, expiry, nonce —
                  and the e-mail (verified, an allowed domain), then opens an
                  ordinary radar session.

No token from the provider is kept: after the callback, the user is signed in
to radar exactly as with a password.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from .. import users as usersvc
from ..config import OidcConfig
from ..db import Database

log = logging.getLogger("radar.oidc")

LOGIN_TTL = timedelta(minutes=10)
# Ties a sign-in to the browser that started it: the callback is honoured only
# where this cookie carries the hash of its state (no "log in as me" links).
STATE_COOKIE = "radar_oidc_state"
# Sign-ins started and not yet finished, at most, per client address:
# /auth/login needs no account, so without a cap anyone could fill the table,
# and a cap for everyone at once would let one source switch sign-in off.
MAX_PENDING = 20
SECRET_ENV = "RADAR_OIDC_CLIENT_SECRET"
# the per-host secret file (~/.config/sso/oauth2-proxy.env) shared with the sign-in gateway
GATEWAY_SECRET_ENV = "OAUTH2_PROXY_CLIENT_SECRET"
CALLBACK_PATH = "/oauth2/callback"


class OidcError(Exception):
    """The provider could not be asked, or its answer does not hold up."""


def client_secret() -> str:
    return (os.environ.get(SECRET_ENV, "") or os.environ.get(GATEWAY_SECRET_ENV, "")).strip()


class Provider:
    """The provider's endpoints and keys, read once from its discovery document."""

    def __init__(self, cfg: OidcConfig, http: httpx.Client | None = None):
        self.cfg = cfg
        self._http = http or httpx.Client(timeout=15, follow_redirects=False)
        self._meta: dict[str, Any] | None = None
        self._jwks: jwt.PyJWKClient | None = None
        self._lock = threading.Lock()

    def meta(self) -> dict[str, Any]:
        with self._lock:
            if self._meta is None:
                url = self.cfg.issuer + ".well-known/openid-configuration"
                try:
                    resp = self._http.get(url)
                    resp.raise_for_status()
                    meta = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    raise OidcError(f"cannot read {url}: {exc}") from None
                if meta.get("issuer", "").rstrip("/") != self.cfg.issuer.rstrip("/"):
                    raise OidcError(f"the provider calls itself {meta.get('issuer')!r}, "
                                    f"not {self.cfg.issuer!r}")
                self._meta = meta
            return self._meta

    def signing_key(self, token: str) -> Any:
        if self._jwks is None:
            self._jwks = jwt.PyJWKClient(self.meta()["jwks_uri"], cache_keys=True, lifespan=3600)
        try:
            return self._jwks.get_signing_key_from_jwt(token).key
        except jwt.PyJWKClientError as exc:
            raise OidcError(f"the provider's signing keys: {exc}") from None

    def exchange(self, code: str, verifier: str, redirect_uri: str) -> dict[str, Any]:
        body = {
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": self.cfg.client_id, "client_secret": client_secret(),
            "code_verifier": verifier,
        }
        try:
            resp = self._http.post(self.meta()["token_endpoint"], data=body,
                                   headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise OidcError(f"the token endpoint: {exc}") from None
        try:
            out = resp.json()
        except ValueError:
            out = {}
        if resp.status_code != 200:
            why = out.get("error_description") or out.get("error") or f"HTTP {resp.status_code}"
            raise OidcError(f"the provider refused the sign-in: {why}")
        return out

    def check_id_token(self, token: str, nonce: str) -> dict[str, Any]:
        try:
            claims = jwt.decode(
                token, self.signing_key(token), algorithms=["RS256", "PS256"],
                audience=self.cfg.client_id, issuer=self.meta()["issuer"],
                options={"require": ["exp", "iat", "iss", "aud", "sub"]}, leeway=60,
            )
        except jwt.PyJWTError as exc:
            raise OidcError(f"the ID token does not hold up: {exc}") from None
        if not secrets.compare_digest(str(claims.get("nonce") or ""), nonce):
            raise OidcError("the ID token is not for this sign-in (nonce)")
        return claims


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _now() -> datetime:
    return datetime.now(UTC)


def redirect_uri(cfg: OidcConfig, request: Request) -> str:
    if cfg.redirect_uri:
        return cfg.redirect_uri
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") \
        or request.url.netloc
    return f"{request.url.scheme}://{host}{CALLBACK_PATH}"


def site_root(cfg: OidcConfig, request: Request) -> str:
    """Where the provider sends people after signing out: this site's root, as registered."""
    if cfg.redirect_uri:
        parts = urlsplit(cfg.redirect_uri)
        return f"{parts.scheme}://{parts.netloc}/"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") \
        or request.url.netloc
    return f"{request.url.scheme}://{host}/"


def logout_url(cfg: OidcConfig, provider: Provider | None, back_to: str) -> str | None:
    """The provider's own sign-out, coming back to radar's sign-in page."""
    if provider is None:
        return None
    try:
        end = provider.meta().get("end_session_endpoint")
    except OidcError:
        return None
    if not end:
        return None
    return end + "?" + urlencode({"client_id": cfg.client_id, "post_logout_redirect_uri": back_to})


def install(
    router: APIRouter,
    cfg: OidcConfig,
    db_path: str,
    provider: Provider,
    *,
    start_session: Callable[[Request, dict[str, Any], str], Response],
    refuse: Callable[[Request, str, int], Response],
    safe_next: Callable[[str | None], str],
) -> None:
    @router.get("/auth/login")
    def auth_login(request: Request) -> Response:
        if cfg.redirect_uri:
            # start where the provider will send people back, or the browser
            # holds the state cookie for one host and returns to another
            home = urlsplit(cfg.redirect_uri)
            here = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
            if here and here.lower() != home.netloc.lower():
                back = f"{home.scheme}://{home.netloc}{request.url.path}"
                if request.url.query:
                    back += "?" + request.url.query
                return RedirectResponse(back, status_code=303)
        if not client_secret():
            return refuse(request, f"Sign-in with {cfg.label} is not set up: "
                                   f"{SECRET_ENV} (or {GATEWAY_SECRET_ENV}) is missing "
                                   "on the server.", 503)
        try:
            authorize = provider.meta()["authorization_endpoint"]
        except (OidcError, KeyError) as exc:
            log.warning("oidc: %s", exc)
            return refuse(request, f"{cfg.label} cannot be reached right now. Try again.", 502)
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        with Database(db_path) as db:
            db.conn.execute("DELETE FROM oidc_logins WHERE created_at < ?",
                            ((_now() - LOGIN_TTL).isoformat(),))
            address = request.client.host if request.client else ""
            pending = db.conn.execute("SELECT COUNT(*) FROM oidc_logins WHERE address = ?",
                                      (address,)).fetchone()[0]
            if pending >= MAX_PENDING:
                db.conn.commit()
                log.warning("oidc: %d sign-ins pending from %s, refusing more for now",
                            pending, address)
                return refuse(request, "Too many sign-ins were started from here. "
                                       "Try again in a few minutes.", 429)
            db.conn.execute(
                "INSERT INTO oidc_logins (state, nonce, verifier, next, created_at, address) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (state, nonce, verifier, safe_next(request.query_params.get("next")),
                 _now().isoformat(), address),
            )
            db.conn.commit()
        params = {
            "response_type": "code", "client_id": cfg.client_id,
            "redirect_uri": redirect_uri(cfg, request), "scope": "openid profile email",
            "state": state, "nonce": nonce,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
        if cfg.audience:
            params["audience"] = cfg.audience
        response = RedirectResponse(authorize + "?" + urlencode(params), status_code=303)
        response.set_cookie(STATE_COOKIE, _state_hash(state),
                            max_age=int(LOGIN_TTL.total_seconds()), httponly=True,
                            samesite="lax", secure=request.url.scheme == "https", path="/")
        return response

    @router.get(CALLBACK_PATH)
    @router.get("/auth/callback")
    def auth_callback(request: Request) -> Response:
        q = request.query_params
        state = q.get("state") or ""
        mine = request.cookies.get(STATE_COOKIE) or ""
        if not state or not secrets.compare_digest(mine.encode(), _state_hash(state).encode()):
            return refuse(request, "That sign-in was started somewhere else (or this "
                                   "browser blocks cookies). Sign in again from here.", 400)
        with Database(db_path) as db:
            row = db.conn.execute("SELECT * FROM oidc_logins WHERE state = ?",
                                  (state,)).fetchone() if state else None
            if row is not None:
                db.conn.execute("DELETE FROM oidc_logins WHERE state = ?", (state,))
                db.conn.commit()
        if row is None or datetime.fromisoformat(row["created_at"]) < _now() - LOGIN_TTL:
            return refuse(request, "That sign-in had expired or was already used. "
                                   "Sign in again.", 400)
        if q.get("error"):
            # the provider's words come back in the URL, so anyone can write them:
            # they go to the log, and the page says only what happened
            log.warning("oidc: %s refused the sign-in: %s %s", cfg.label,
                        q.get("error", "")[:100], q.get("error_description", "")[:300])
            return refuse(request, f"{cfg.label} did not sign you in. Try again, or ask "
                                   "an admin if it keeps happening.", 401)
        started = time.monotonic()
        try:
            tokens = provider.exchange(q.get("code") or "", row["verifier"],
                                       redirect_uri(cfg, request))
            claims = provider.check_id_token(str(tokens.get("id_token") or ""), row["nonce"])
        except OidcError as exc:
            log.warning("oidc sign-in failed: %s", exc)
            return refuse(request, f"Sign-in with {cfg.label} failed: {exc}", 401)
        email = str(claims.get("email") or "").strip().lower()
        domain = email.rsplit("@", 1)[-1]
        # Verified means the provider says so. A provider that leaves the claim out
        # (some enterprise connections) is trusted only for the listed domains.
        said = claims.get("email_verified")
        verified = said is True or (isinstance(said, str) and said.lower() == "true") or (
            "email_verified" not in claims and domain in cfg.allowed_domains)
        if not email or not verified:
            return refuse(request, f"{cfg.label} did not vouch for an e-mail address.", 403)
        if cfg.allowed_domains and domain not in cfg.allowed_domains:
            return refuse(request, f"{email} is not allowed here.", 403)
        with Database(db_path) as db:
            try:
                account = usersvc.sso_sign_in(
                    db, subject=f"{cfg.issuer}|{claims['sub']}", email=email,
                    display_name=str(claims.get("name") or ""),
                    admin_emails=cfg.admins, auto_create=cfg.auto_create,
                )
            except usersvc.LoginRefused as exc:
                return refuse(request, str(exc).capitalize() + ".", 403)
        log.info("signed in %s through %s (%.1fs)", account["name"], cfg.label,
                 time.monotonic() - started)
        response = start_session(request, account, row["next"])
        response.delete_cookie(STATE_COOKIE, path="/")
        return response
