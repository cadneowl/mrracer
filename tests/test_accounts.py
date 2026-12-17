"""Accounts (auth.mode: password): the service, signing in, CSRF, roles."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from radar import users as usersvc
from radar.config import ConfigError, load_config
from radar.db import Database
from radar.web.accounts import CSRF_COOKIE
from radar.web.app import create_app
from tests.conftest import _BASE_CONFIG

PASSWORD = "correct horse battery"


def _cfg(tmp_path, extra: str = "auth:\n  mode: password\n"):
    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG + extra, encoding="utf-8")
    return load_config(path)


@pytest.fixture
def db(tmp_path):
    with Database(tmp_path / "u.db") as d:
        yield d


# ------------------------------------------------------------------ the service


def test_password_hash_round_trip():
    stored = usersvc.hash_password(PASSWORD)
    assert stored.startswith("scrypt$")
    assert usersvc.verify_password(PASSWORD, stored)
    assert not usersvc.verify_password("wrong" + PASSWORD, stored)
    assert not usersvc.verify_password(PASSWORD, "garbage")


def test_new_account_gets_a_temporary_password(db):
    user, secret = usersvc.add(db, "Alice", by=None, gitlab_username="@alice.g")
    assert user["name"] == "alice"
    assert user["gitlab_username"] == "alice.g"
    assert user["must_change_password"] is True
    assert "password_hash" not in user
    got = usersvc.authenticate(db, "alice", secret, address="1.2.3.4")
    assert got["name"] == "alice"


def test_names_and_passwords_are_checked(db):
    with pytest.raises(usersvc.AccountError):
        usersvc.add(db, "x", by=None)
    with pytest.raises(usersvc.AccountError):
        usersvc.add(db, "bob", by=None, password="short")
    usersvc.add(db, "bob", by=None, password=PASSWORD)
    with pytest.raises(usersvc.AccountError, match="already"):
        usersvc.add(db, "BOB", by=None)


def test_wrong_passwords_lock_the_name_for_that_address_only(db):
    usersvc.add(db, "carol", by=None, password=PASSWORD)
    for _ in range(usersvc.LOCK_AFTER_NAME):
        with pytest.raises(usersvc.LoginRefused):
            usersvc.authenticate(db, "carol", "nope", address="9.9.9.9")
    with pytest.raises(usersvc.LoginRefused) as exc:
        usersvc.authenticate(db, "carol", PASSWORD, address="9.9.9.9")
    assert exc.value.locked
    # someone else's guesses do not lock carol out from her own address
    assert usersvc.authenticate(db, "carol", PASSWORD, address="1.1.1.1")["name"] == "carol"


def test_the_last_admin_stays(db):
    usersvc.add(db, "root", by=None, admin=True, password=PASSWORD)
    with pytest.raises(usersvc.AccountError, match="only admin"):
        usersvc.set_admin(db, "root", False, by=None)
    with pytest.raises(usersvc.AccountError, match="only admin"):
        usersvc.set_disabled(db, "root", True, by=None)
    with pytest.raises(usersvc.AccountError, match="your own"):
        usersvc.set_disabled(db, "root", True, by="root")


def test_sessions_end_on_expiry_disable_and_reset(db):
    usersvc.add(db, "admin", by=None, admin=True, password=PASSWORD)
    usersvc.add(db, "dan", by=None, password=PASSWORD)
    token = usersvc.start_session(db, "dan", days=1)
    assert usersvc.session_user(db, token)["name"] == "dan"
    usersvc.reset_password(db, "dan", by="admin")
    assert usersvc.session_user(db, token) is None

    token = usersvc.start_session(db, "dan", days=1)
    usersvc.set_disabled(db, "dan", True, by="admin")
    assert usersvc.session_user(db, token) is None

    usersvc.set_disabled(db, "dan", False, by="admin")
    token = usersvc.start_session(db, "dan", days=1)
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    db.conn.execute("UPDATE sessions SET expires_at = ?", (past,))
    db.conn.commit()
    assert usersvc.session_user(db, token) is None


def test_session_tokens_are_stored_hashed(db):
    usersvc.add(db, "erin", by=None, password=PASSWORD)
    token = usersvc.start_session(db, "erin", days=1)
    stored = [r[0] for r in db.conn.execute("SELECT token_hash FROM sessions")]
    assert token not in stored and len(stored) == 1


def test_account_changes_are_audited_without_passwords(db):
    usersvc.add(db, "fay", by=None, password=PASSWORD)
    usersvc.reset_password(db, "fay", by=None)
    log = usersvc.audit_log(db)
    assert [e["action"] for e in log] == ["user.reset_password", "user.add"]
    assert PASSWORD not in str(log)


# ------------------------------------------------------------------ config


def test_auth_block_is_validated(tmp_path):
    assert _cfg(tmp_path, "").auth.mode == "none"
    assert _cfg(tmp_path).auth.accounts
    with pytest.raises(ConfigError, match="auth.mode"):
        _cfg(tmp_path, "auth:\n  mode: ldap\n")
    with pytest.raises(ConfigError, match="unknown key"):
        _cfg(tmp_path, "auth:\n  mode: password\n  sesion_days: 3\n")


def test_skill_names_cannot_take_the_account_pages(tmp_path):
    with pytest.raises(ConfigError, match="reserved"):
        _cfg(tmp_path, "skills:\n  - name: settings\n    command: echo hi\n")


# ------------------------------------------------------------------ the web


def _app(tmp_path, extra: str = "auth:\n  mode: password\n"):
    config = _cfg(tmp_path, extra)
    db_path = tmp_path / "web.db"
    with Database(db_path) as d:
        usersvc.add(d, "admin", by=None, admin=True, password=PASSWORD)
        usersvc.add(d, "mia", by=None, password=PASSWORD, gitlab_username="mia.gl")
    return TestClient(create_app(config, str(db_path))), db_path


def _sign_in(client: TestClient, name: str, password: str = PASSWORD):
    client.get("/login")
    return client.post(
        "/login",
        data={"name": name, "password": password, "csrf": client.cookies.get(CSRF_COOKIE),
              "next": "/"},
        follow_redirects=False,
    )


def _headers(client: TestClient) -> dict:
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE)}


def test_without_accounts_nothing_changes(config, tmp_path):
    db_path = tmp_path / "plain.db"
    Database(db_path).close()
    client = TestClient(create_app(config, str(db_path)))
    assert client.get("/").status_code == 200
    assert client.get("/login", follow_redirects=False).status_code == 303
    # no CSRF on one person's own board, as before
    assert client.post("/model?model=").status_code == 204
    # Settings is open: there is nobody else to keep out
    assert client.get("/settings").status_code == 200


def test_pages_need_a_sign_in(tmp_path):
    client, _ = _app(tmp_path)
    resp = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/login"
    resp = client.get("/partials/board", headers={"hx-request": "true"})
    assert resp.status_code == 401 and resp.headers["hx-redirect"].startswith("/login")
    assert client.get("/healthz").status_code == 200
    assert client.get("/static/radar.css").status_code == 200


def test_sign_in_and_out(tmp_path):
    client, _ = _app(tmp_path)
    assert _sign_in(client, "mia", "wrong-password").status_code == 401
    resp = _sign_in(client, "mia")
    assert resp.status_code == 303 and resp.headers["location"] == "/"
    page = client.get("/")
    assert page.status_code == 200
    assert "mia" in page.text and 'hx-headers=' in page.text
    client.post("/logout", data={"csrf": client.cookies.get(CSRF_COOKIE)})
    again = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert again.status_code == 303


def test_a_temporary_password_must_be_changed_first(tmp_path):
    client, db_path = _app(tmp_path)
    with Database(db_path) as d:
        _, secret = usersvc.add(d, "neo", by="admin")
    resp = _sign_in(client, "neo", secret)
    assert resp.headers["location"] == "/account/password"
    assert client.get("/", headers={"accept": "text/html"},
                      follow_redirects=False).headers["location"] == "/account/password"
    resp = client.post("/account/password", data={
        "csrf": client.cookies.get(CSRF_COOKIE), "what": "password",
        "current": secret, "new": PASSWORD + "!", "confirm": PASSWORD + "!",
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert client.get("/").status_code == 200


def test_changes_need_the_csrf_header(tmp_path):
    client, _ = _app(tmp_path)
    _sign_in(client, "mia")
    assert client.post("/model?model=").status_code == 403
    assert client.post("/model?model=", headers=_headers(client)).status_code == 204


def test_members_cannot_reach_settings_or_users(tmp_path):
    client, _ = _app(tmp_path)
    _sign_in(client, "mia")
    assert client.get("/settings", headers={"accept": "text/html"}).status_code == 403
    assert client.get("/admin/users").status_code == 403
    resp = client.post("/admin/users", json={"name": "eve", "admin": True},
                       headers=_headers(client))
    assert resp.status_code == 403


def test_admin_manages_users(tmp_path):
    client, db_path = _app(tmp_path)
    _sign_in(client, "admin")
    assert "mia" in client.get("/admin/users").text
    resp = client.post("/admin/users", json={"name": "zoe", "gitlab_username": "zoe"},
                       headers=_headers(client))
    assert resp.status_code == 200 and len(resp.json()["password"]) >= 12
    resp = client.post("/admin/users/zoe/disabled", json={"disabled": True},
                       headers=_headers(client))
    assert resp.json()["user"]["disabled"] is True
    resp = client.post("/admin/users/admin/disabled", json={"disabled": True},
                       headers=_headers(client))
    assert resp.status_code == 400 and "your own" in resp.json()["error"]


def test_the_board_opens_on_your_own_view(tmp_path):
    client, _ = _app(tmp_path)
    _sign_in(client, "mia")
    assert "mia.gl" in client.get("/").text
    # "All" is remembered as a choice, not as the absence of one
    client.get("/?view=")
    assert client.cookies.get("radar_view") == "~all"


def test_runs_record_who_started_them(tmp_path):
    extra = ("auth:\n  mode: password\nskills:\n  - name: echo\n    enabled: true\n"
             "    command: echo hi\n")
    client, db_path = _app(tmp_path, extra)
    with Database(db_path) as d:
        d.upsert_mr_snapshot(
            project_id=1, mr_iid=7, title="t", author="a",
            web_url="https://gitlab.example/x/-/merge_requests/7", source_branch="s",
            target_branch="main", description="", labels=[], draft=False, state="opened",
            reviewers=[], created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        )
    _sign_in(client, "mia")
    assert client.post("/echo/1/7", headers=_headers(client)).status_code == 200
    deadline = time.monotonic() + 20
    row = None
    while time.monotonic() < deadline:
        with Database(db_path) as d:
            row = d.conn.execute("SELECT started_by, status FROM runs").fetchone()
        if row is not None:
            break
        time.sleep(0.1)
    assert row is not None and row["started_by"] == "mia"


def test_another_site_cannot_post_to_a_radar_without_accounts(config, tmp_path):
    db_path = tmp_path / "plain.db"
    Database(db_path).close()
    client = TestClient(create_app(config, str(db_path)))
    evil = {"origin": "https://evil.example"}
    assert client.post("/settings/restart", headers=evil).status_code == 403
    assert client.post("/model?model=", headers=evil).status_code == 403
    assert client.post("/model?model=", headers={"origin": "http://testserver"}).status_code == 204
    assert client.post("/model?model=").status_code == 204  # no Origin: curl, scripts


def test_csrf_cookie_is_lax_so_links_from_other_sites_do_not_break_open_tabs(tmp_path):
    client, _ = _app(tmp_path)
    resp = client.get("/login")
    cookie = next(h for h in resp.headers.get_list("set-cookie") if h.startswith(CSRF_COOKIE))
    assert "samesite=lax" in cookie.lower()


def test_a_stale_htmx_call_goes_back_to_its_page_not_to_the_post(tmp_path):
    client, _ = _app(tmp_path)
    _sign_in(client, "mia")
    resp = client.post("/refresh", headers={
        "hx-request": "true", "X-CSRF-Token": "stale",
        "hx-current-url": "http://testserver/mine?x=1"})
    assert resp.status_code == 403 and resp.headers["hx-redirect"] == "/mine?x=1"
    # a page on another host is never a target
    resp = client.post("/refresh", headers={
        "hx-request": "true", "X-CSRF-Token": "stale",
        "hx-current-url": "https://evil.example/x"})
    assert resp.headers["hx-redirect"] == "/"


def test_an_expired_session_signs_back_in_to_the_board_not_a_fragment(tmp_path):
    client, _ = _app(tmp_path)
    resp = client.get("/partials/board", headers={
        "hx-request": "true", "hx-current-url": "http://testserver/"})
    assert resp.status_code == 401 and resp.headers["hx-redirect"] == "/login"
    resp = client.get("/partials/board", headers={
        "hx-request": "true", "hx-current-url": "http://testserver/releases"})
    assert resp.headers["hx-redirect"] == "/login?next=%2Freleases"


def test_without_accounts_a_rebinding_page_cannot_change_anything(config, tmp_path):
    """DNS rebinding: evil.example resolves to 127.0.0.1, so its page's requests
    carry Origin and Host both evil.example — same-origin, yet another site."""
    db_path = tmp_path / "plain.db"
    Database(db_path).close()
    client = TestClient(create_app(config, str(db_path)))
    evil = {"host": "evil.example:8000", "origin": "http://evil.example:8000"}
    assert client.post("/model?model=", headers=evil).status_code == 403
    assert client.post("/settings/restart", headers=evil).status_code == 403
    for host in ("127.0.0.1:8000", "localhost:8000", "[::1]:8000", "mybox:8000"):
        mine = {"host": host, "origin": f"http://{host}"}
        assert client.post("/model?model=", headers=mine).status_code == 204, host
    page = client.get("/settings")
    assert page.headers["x-frame-options"] == "DENY"     # no framing without accounts either


def test_a_new_account_can_get_its_company_email(tmp_path):
    client, db_path = _app(tmp_path)
    _sign_in(client, "admin")
    resp = client.post("/admin/users", json={"name": "zoe", "email": "Zoe@Example.com"},
                       headers=_headers(client))
    assert resp.status_code == 200 and resp.json()["user"]["email"] == "zoe@example.com"
    dup = client.post("/admin/users", json={"name": "zed", "email": "zoe@example.com"},
                      headers=_headers(client))
    assert dup.status_code == 400
