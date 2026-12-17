"""EKB over MCP: the org chart, for who reports to whom.

EKB (the engineering knowledge base) serves its tools over MCP's streamable
HTTP transport at ``<host>/mcp``, stateless, answering JSON — so one tool call
is one HTTP POST of a JSON-RPC request. Auth is ``Authorization: Bearer`` with
EKB_MCP_TOKEN (the shared token, or a personal ``ekb_pat_`` one with the mcp
permission).

Its ``org_chart`` tool comes from the Microsoft directory. Called with a role it
lists everyone of that role with their manager, so four calls (manager, dev,
sdet, other) give the whole person -> manager map; ``OrgDirectory`` keeps that
map and refreshes it every few hours.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import count

log = logging.getLogger("radar.ekb")

ROLES = ("manager", "dev", "sdet", "other")
_PROTOCOL = "2025-06-18"


class EkbError(Exception):
    """EKB could not be asked, or said no."""


def ekb_token() -> str:
    return os.environ.get("EKB_MCP_TOKEN", "").strip()


def _ssl_context(ca_file: str | None, verify: bool) -> ssl.SSLContext:
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    if ca_file:
        # EKB's certificate is signed by its own Caddy CA, whose root it never
        # sends: trusting the intermediate it does send must be enough.
        ctx.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    return ctx


class EkbClient:
    """Calls EKB's MCP tools."""

    def __init__(
        self,
        url: str,
        token: str,
        ca_file: str | None = None,
        verify: bool = True,
        poster: Callable[[dict, dict], tuple[dict, dict]] | None = None,
        timeout: float = 30,
    ):
        self.url = url.rstrip("/")
        self._token = token
        self._ctx = _ssl_context(ca_file, verify) if self.url.startswith("https") else None
        self._poster = poster or self._http_post
        self._timeout = timeout
        self._ids = count(1)
        self._session: str | None = None
        self._lock = threading.Lock()

    def _http_post(self, body: dict, headers: dict) -> tuple[dict, dict]:
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=self._ctx) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
                got = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            hint = {401: "EKB_MCP_TOKEN was refused", 403: "the token lacks the mcp permission",
                    404: "no MCP endpoint at this URL"}.get(exc.code, "")
            raise EkbError(f"EKB {exc.code}" + (f": {hint}" if hint else "")) from None
        except ssl.SSLError as exc:
            raise EkbError(f"EKB TLS: {exc.reason or exc} — set releases.ekb_ca_file") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ssl.SSLError):
                why = reason.reason or reason
                raise EkbError(f"EKB TLS: {why} — set releases.ekb_ca_file") from None
            raise EkbError(f"EKB unreachable: {reason}") from None
        if not raw.strip():
            return {}, got
        if got.get("content-type", "").startswith("text/event-stream"):
            # an SSE reply: the JSON-RPC message is the last `data:` event
            data = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
            raw = data[-1] if data else "{}"
        try:
            return json.loads(raw), got
        except ValueError:
            raise EkbError("EKB answered something that is not JSON") from None

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._token}",
            "MCP-Protocol-Version": _PROTOCOL,
        }
        if self._session:
            h["Mcp-Session-Id"] = self._session
        return h

    def _rpc(self, method: str, params: dict | None = None, notify: bool = False) -> dict:
        body: dict = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            body["id"] = next(self._ids)
        out, headers = self._poster(body, self._headers())
        if headers.get("mcp-session-id"):
            self._session = headers["mcp-session-id"]
        if notify:
            return {}
        if out.get("error"):
            err = out["error"]
            raise EkbError(f"EKB {method}: {err.get('message', err)}")
        return out.get("result") or {}

    def _ensure_session(self) -> None:
        if self._session is not None:
            return
        self._rpc("initialize", {
            "protocolVersion": _PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "radar", "version": "1"},
        })
        self._session = self._session or ""
        self._rpc("notifications/initialized", notify=True)

    def call(self, tool: str, arguments: dict) -> dict:
        """One tool call; its result as the dict the tool returned."""
        with self._lock:
            self._ensure_session()
            try:
                result = self._rpc("tools/call", {"name": tool, "arguments": arguments})
            except EkbError:
                if not self._session:
                    raise
                # EKB restarted and forgot our session: open a new one, once
                self._session = None
                self._ensure_session()
                result = self._rpc("tools/call", {"name": tool, "arguments": arguments})
        if result.get("isError"):
            text = " ".join(c.get("text", "") for c in result.get("content") or [])
            raise EkbError(f"EKB {tool}: {text.strip()[:300] or 'failed'}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured.get("result", structured) if set(structured) == {"result"} \
                else structured
        for c in result.get("content") or []:
            if c.get("type") == "text":
                try:
                    value = json.loads(c.get("text") or "")
                except ValueError:
                    continue
                if isinstance(value, dict):
                    return value
        raise EkbError(f"EKB {tool}: no result")


class OrgDirectory:
    """Person -> manager, from EKB's org chart, refreshed every few hours.

    Never raises from ``managers()``: an EKB that cannot be asked keeps the last
    map it gave (or none), with ``error`` saying why, so the release page still
    draws from whatever is known.
    """

    def __init__(self, client: EkbClient, refresh_hours: int = 6):
        self._client = client
        self._every = timedelta(hours=refresh_hours)
        self._lock = threading.Lock()
        self._map: dict[str, str] = {}
        self._people: tuple[dict[str, str], ...] = ()
        self._fetched: datetime | None = None
        self._tried: datetime | None = None
        self.error = ""
        self.as_of = ""

    def _fetch(self) -> tuple[dict[str, str], list[dict[str, str]]]:
        out: dict[str, str] = {}
        people: dict[str, dict[str, str]] = {}
        as_of = ""
        for role in ROLES:
            got = self._client.call("org_chart", {"role": role})
            if got.get("error"):
                raise EkbError(f"EKB org chart: {got['error']}")
            as_of = str(got.get("as_of") or as_of)
            for p in got.get("people") or []:
                name = str(p.get("name") or "").strip()
                manager = str(p.get("manager") or "").strip()
                if not name:
                    continue
                email = str(p.get("email") or "").strip().casefold()
                for key in {name.casefold(), email} - {""}:
                    out[key] = manager
                gitlab = p.get("gitlab") or p.get("gitlab_username") or ""
                if isinstance(gitlab, list):  # EKB sends a list; one name in practice
                    gitlab = next((g for g in gitlab if isinstance(g, str) and g.strip()), "")
                gitlab = str(gitlab).strip()
                people[email or name.casefold()] = {
                    "name": name, "email": email, "manager": manager,
                    "manager_email": str(p.get("manager_email") or "").strip().casefold(),
                    "gitlab": gitlab.lstrip("@"), "role": role,
                }
        self.as_of = as_of
        return out, list(people.values())

    def people(self) -> tuple[dict[str, str], ...]:
        """Everyone on the chart as last read: name, email, manager, gitlab, role.
        Never asks EKB itself (the release monitor keeps it fresh), so a page
        request never waits on it. The same tuple until the next read, so
        callers can index it once (see my_team); treat it as read-only."""
        with self._lock:
            return self._people

    def managers(self, now: datetime | None = None) -> dict[str, str]:
        """casefolded name or email -> manager's name ('' for the top of the chart)."""
        now = now or datetime.now(UTC)
        with self._lock:
            fresh = self._fetched and now - self._fetched < self._every
            # after a failure, wait a quarter of the interval before asking again
            backing_off = self._tried and not fresh and self.error and \
                now - self._tried < self._every / 4
            if fresh or backing_off:
                return dict(self._map)
            self._tried = now
        try:
            got, people = self._fetch()
        except (EkbError, AttributeError, TypeError, ValueError, KeyError) as exc:
            # an answer of the wrong shape counts as a failure too: keep the last
            # map and back off, like an EKB that cannot be reached
            log.warning("org chart: %s", exc)
            with self._lock:
                self.error = str(exc)
                return dict(self._map)
        with self._lock:
            self._map, self._people, self._fetched, self.error = got, tuple(people), now, ""
            return dict(self._map)
