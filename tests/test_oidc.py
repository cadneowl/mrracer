"""Sign-in through an OIDC provider (auth.mode: oidc), against a fake Auth0."""

from __future__ import annotations

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from radar import users as usersvc
from radar.config import ConfigError, _parse_auth, load_config
from radar.db import Database
from radar.web.accounts import CSRF_COOKIE, SESSION_COOKIE
from radar.web.app import create_app
from radar.web.oidc import Provider
from tests.conftest import _BASE_CONFIG

ISSUER = "https://id.example.com/"
CLIENT = "radar-client"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

OIDC_YAML = f"""
auth:
  mode: oidc
  oidc:
    issuer: {ISSUER}
    client_id: {CLIENT}
    allowed_domains: [example.com]
    admins: [boss@example.com]
"""


class FakeAuth0:
    """The token endpoint: hands out an ID token for whoever `who` says."""

    def __init__(self):
        self.who = {"sub": "auth0|1", "email": "ann.dev@example.com", "email_verified": True,
                    "name": "Ann Dev"}
        self.key = KEY
        self.nonce_override = None
        self.challenges: dict[str, str] = {}   # state -> code_challenge seen at /authorize
        self.last_form: dict = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER, "authorization_endpoint": ISSUER + "authorize",
                "token_endpoint": ISSUER + "oauth/token", "jwks_uri": ISSUER + "jwks.json",
                "end_session_endpoint": ISSUER + "oidc/logout"})
        if request.url.path == "/oauth/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.last_form = form
            code = form["code"]                         # the code is "<state>:<nonce>"
            state, nonce = code.split(":", 1)
            want = base64.urlsafe_b64encode(
                hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if form.get("client_secret") != "s3cret" or self.challenges.get(state) != want:
                return httpx.Response(403, json={"error": "invalid_grant",
                                                 "error_description": "PKCE or secret"})
            now = int(time.time())
            claims = {**self.who, "iss": ISSUER, "aud": CLIENT, "iat": now, "exp": now + 300,
                      "nonce": self.nonce_override or nonce}
            return httpx.Response(200, json={"id_token": jwt.encode(claims, self.key,
                                                                    algorithm="RS256")})
        return httpx.Response(404)


class KeyedProvider(Provider):
    def signing_key(self, token):
        return KEY.public_key()


def _app(tmp_path, monkeypatch, extra=OIDC_YAML):
    monkeypatch.setenv("RADAR_OIDC_CLIENT_SECRET", "s3cret")
    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG + extra, encoding="utf-8")
    config = load_config(path)
    db_path = tmp_path / "web.db"
    with Database(db_path) as d:
        usersvc.add(d, "cad", by=None, admin=True, password="correct horse battery")
    fake = FakeAuth0()
    provider = KeyedProvider(config.auth.oidc, http=httpx.Client(
        transport=httpx.MockTransport(fake.handler)))
    client = TestClient(create_app(config, str(db_path), oidc_provider=provider),
                        base_url="https://radar.example")
    return client, fake, db_path


def _sign_in(client, fake, nxt="/releases"):
    resp = client.get(f"/auth/login?next={nxt}", follow_redirects=False)
    assert resp.status_code == 303
    to = urlsplit(resp.headers["location"])
    q = {k: v[0] for k, v in parse_qs(to.query).items()}
    assert to.netloc == "id.example.com" and to.path == "/authorize"
    assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
    assert q["redirect_uri"] == "https://radar.example/oauth2/callback"
    assert "openid" in q["scope"] and "email" in q["scope"]
    fake.challenges[q["state"]] = q["code_challenge"]
    return client.get(f"/oauth2/callback?code={q['state']}:{q['nonce']}&state={q['state']}",
                      follow_redirects=False)


def test_config_needs_issuer_and_client():
    with pytest.raises(ConfigError, match="issuer and client_id"):
        _parse_auth({"mode": "oidc"})
    with pytest.raises(ConfigError, match="https"):
        _parse_auth({"mode": "oidc", "oidc": {"issuer": "http://x.example", "client_id": "c"}})
    with pytest.raises(ConfigError, match="allowed_domains"):   # open sign-up for anyone
        _parse_auth({"mode": "oidc", "oidc": {"issuer": "https://x.example", "client_id": "c"}})
    assert not _parse_auth({"mode": "oidc", "oidc": {
        "issuer": "https://x.example", "client_id": "c", "auto_create": False}}).oidc.auto_create
    a = _parse_auth({"mode": "oidc", "oidc": {"issuer": "https://x.example", "client_id": "c",
                                              "allowed_domains": ["x.com"],
                                              "admins": ["Boss@X.com"]}})
    assert a.accounts and a.oidc.issuer == "https://x.example/" and a.oidc.admins == ("boss@x.com",)


def test_sign_in_makes_a_member_account_and_a_session(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    page = client.get("/login")
    assert "Sign in with single sign-on" in page.text and 'name="password"' in page.text
    resp = _sign_in(client, fake)
    assert resp.status_code == 303 and resp.headers["location"] == "/releases"
    assert client.cookies.get(SESSION_COOKIE)
    assert client.get("/releases", follow_redirects=False).status_code == 200
    with Database(db_path) as d:
        u = usersvc.get(d, "ann.dev")
    assert u["email"] == "ann.dev@example.com" and u["display_name"] == "Ann Dev"
    assert not u["is_admin"] and not u["must_change_password"]
    # the same person again: the same account
    client.cookies.clear()
    fake.who["name"] = "Ann D."
    _sign_in(client, fake)
    with Database(db_path) as d:
        assert usersvc.count(d) == 2
    # and no radar password opens it
    with Database(db_path) as d, pytest.raises(usersvc.LoginRefused):
        usersvc.authenticate(d, "ann.dev", usersvc.SSO_PASSWORD, address="1.1.1.1")


def test_listed_admins_become_admins(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    fake.who = {"sub": "auth0|9", "email": "Boss@example.com", "email_verified": True}
    _sign_in(client, fake)
    with Database(db_path) as d:
        assert usersvc.get(d, "boss")["is_admin"]
    assert client.get("/settings", follow_redirects=False).status_code == 200


def test_an_existing_account_is_found_by_its_email(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    with Database(db_path) as d:
        d.conn.execute("UPDATE users SET email = 'ann.dev@example.com' WHERE name = 'cad'")
        d.conn.commit()
    _sign_in(client, fake)
    with Database(db_path) as d:
        assert usersvc.count(d) == 1
        assert usersvc.get(d, "cad")["sso_subject"].endswith("|auth0|1")


@pytest.mark.parametrize("change, why", [
    ({"email": "eve@evil.example"}, "not allowed"),
    ({"email_verified": False}, "did not vouch"),
])
def test_strangers_are_refused(tmp_path, monkeypatch, change, why):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    fake.who.update(change)
    resp = _sign_in(client, fake)
    assert resp.status_code == 403 and why in resp.text
    assert not client.cookies.get(SESSION_COOKIE)


def test_a_forged_or_replayed_token_is_refused(tmp_path, monkeypatch):
    client, fake, _ = _app(tmp_path, monkeypatch)
    fake.key = OTHER_KEY                       # signed by someone else
    assert _sign_in(client, fake).status_code == 401
    fake.key = KEY
    fake.nonce_override = "another sign-in"    # a token minted for another login
    assert _sign_in(client, fake).status_code == 401
    assert not client.cookies.get(SESSION_COOKIE)


def test_a_state_is_good_once(tmp_path, monkeypatch):
    client, fake, _ = _app(tmp_path, monkeypatch)
    resp = client.get("/auth/login", follow_redirects=False)
    q = {k: v[0] for k, v in parse_qs(urlsplit(resp.headers["location"]).query).items()}
    fake.challenges[q["state"]] = q["code_challenge"]
    url = f"/auth/callback?code={q['state']}:{q['nonce']}&state={q['state']}"
    assert client.get(url, follow_redirects=False).status_code == 303
    client.cookies.clear()
    assert client.get(url, follow_redirects=False).status_code == 400
    assert client.get("/auth/callback?code=x&state=made-up").status_code == 400


def test_disabled_accounts_and_closed_sign_up(tmp_path, monkeypatch):
    closed = OIDC_YAML + "    auto_create: false\n"
    client, fake, db_path = _app(tmp_path, monkeypatch, closed)
    resp = _sign_in(client, fake)
    assert resp.status_code == 403 and "no radar account" in resp.text
    fake.who = {"sub": "auth0|9", "email": "boss@example.com", "email_verified": True}
    assert _sign_in(client, fake).status_code == 303          # listed admins always get in
    with Database(db_path) as d:
        usersvc.set_disabled(d, "boss", True, by="cad")
    client.cookies.clear()
    assert _sign_in(client, fake).status_code == 403


def test_passwords_can_be_turned_off(tmp_path, monkeypatch):
    client, _, _ = _app(tmp_path, monkeypatch, OIDC_YAML + "    password_login: false\n")
    page = client.get("/login")
    assert 'name="password"' not in page.text
    client.get("/login")
    resp = client.post("/login", data={"name": "cad", "password": "correct horse battery",
                                       "csrf": client.cookies.get(CSRF_COOKIE), "next": "/"},
                       follow_redirects=False)
    assert resp.status_code == 403


def test_without_the_secret_sign_in_says_so(tmp_path, monkeypatch):
    client, _, _ = _app(tmp_path, monkeypatch)
    monkeypatch.delenv("RADAR_OIDC_CLIENT_SECRET")
    resp = client.get("/auth/login", follow_redirects=False)
    assert resp.status_code == 503 and "RADAR_OIDC_CLIENT_SECRET" in resp.text


def test_sign_out_also_signs_out_of_the_provider(tmp_path, monkeypatch):
    client, fake, _ = _app(tmp_path, monkeypatch)
    _sign_in(client, fake)
    resp = client.post("/logout", data={"csrf": client.cookies.get(CSRF_COOKIE)},
                       follow_redirects=False)
    to = urlsplit(resp.headers["location"])
    q = parse_qs(to.query)
    assert to.netloc == "id.example.com" and to.path == "/oidc/logout"
    assert q["client_id"] == [CLIENT] and q["post_logout_redirect_uri"] == [
        "https://radar.example/"]


def test_the_gateway_secret_file_is_enough(tmp_path, monkeypatch):
    """On the servers the secret is in ~/.config/sso/oauth2-proxy.env, shared with the gateway."""
    client, fake, _ = _app(tmp_path, monkeypatch)
    monkeypatch.delenv("RADAR_OIDC_CLIENT_SECRET")
    monkeypatch.setenv("OAUTH2_PROXY_CLIENT_SECRET", "s3cret")
    assert _sign_in(client, fake).status_code == 303


def test_the_old_callback_path_still_works(tmp_path, monkeypatch):
    client, fake, _ = _app(tmp_path, monkeypatch)
    resp = client.get("/auth/login", follow_redirects=False)
    q = {k: v[0] for k, v in parse_qs(urlsplit(resp.headers["location"]).query).items()}
    fake.challenges[q["state"]] = q["code_challenge"]
    done = client.get(f"/auth/callback?code={q['state']}:{q['nonce']}&state={q['state']}",
                      follow_redirects=False)
    assert done.status_code == 303 and "/login" not in done.headers["location"]


def _admin_client(client):
    """Signs in as the password admin 'cad' and returns the CSRF header to post with."""
    client.get("/login")
    client.post("/login", data={"name": "cad", "password": "correct horse battery",
                                "csrf": client.cookies.get(CSRF_COOKIE)})
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE)}


def test_an_admin_gives_an_old_account_its_email_before_sign_in(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    with Database(db_path) as d:
        usersvc.add(d, "ann", by="cad", password="another horse battery")
    h = _admin_client(client)
    ok = client.post("/admin/users/ann/profile", json={"email": "Ann.Dev@example.com"}, headers=h)
    assert ok.status_code == 200 and ok.json()["user"]["email"] == "ann.dev@example.com"
    taken = client.post("/admin/users/cad/profile", json={"email": "ann.dev@example.com"},
                        headers=h)
    assert taken.status_code == 400 and "merge" in taken.json()["error"]
    other = TestClient(client.app, base_url="https://radar.example")
    assert _sign_in(other, fake).status_code == 303
    with Database(db_path) as d:
        assert [u["name"] for u in usersvc.list_(d)] == ["ann", "cad"]
        assert usersvc.get(d, "ann")["sso_subject"]


def test_a_duplicate_from_sso_merges_into_the_old_account(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    with Database(db_path) as d:
        usersvc.add(d, "ann", by="cad", password="another horse battery")
    other = TestClient(client.app, base_url="https://radar.example")
    _sign_in(other, fake)                     # ann gets a second account, "ann.dev"
    with Database(db_path) as d:
        dup = next(u["name"] for u in usersvc.list_(d) if u["sso_subject"])
    assert dup != "ann"
    h = _admin_client(client)
    resp = client.post(f"/admin/users/{dup}/merge", json={"into": "ann"}, headers=h)
    assert resp.status_code == 200 and resp.json()["user"]["email"] == "ann.dev@example.com"
    with Database(db_path) as d:
        assert [u["name"] for u in usersvc.list_(d)] == ["ann", "cad"]
        assert any(e["action"] == "user.merge" for e in usersvc.audit_log(d))
    assert other.get("/").status_code in (401, 303)   # the duplicate's session is gone
    again = TestClient(client.app, base_url="https://radar.example")
    _sign_in(again, fake)
    with Database(db_path) as d:
        assert [u["name"] for u in usersvc.list_(d)] == ["ann", "cad"]   # lands in ann now


def test_an_admin_cannot_merge_the_account_they_are_using(tmp_path, monkeypatch):
    client, _, db_path = _app(tmp_path, monkeypatch)
    with Database(db_path) as d:
        usersvc.add(d, "ann", by="cad", password="another horse battery")
    h = _admin_client(client)
    resp = client.post("/admin/users/cad/merge", json={"into": "ann"}, headers=h)
    assert resp.status_code == 400


def test_a_sign_in_link_from_someone_else_does_not_sign_you_in(tmp_path, monkeypatch):
    """Login CSRF: the attacker starts a sign-in, stops before the callback and
    sends the callback URL to a victim, whose browser must not take it."""
    attacker, fake, _ = _app(tmp_path, monkeypatch)
    resp = attacker.get("/auth/login", follow_redirects=False)
    q = {k: v[0] for k, v in parse_qs(urlsplit(resp.headers["location"]).query).items()}
    fake.challenges[q["state"]] = q["code_challenge"]
    url = f"/oauth2/callback?code={q['state']}:{q['nonce']}&state={q['state']}"
    victim = TestClient(attacker.app, base_url="https://radar.example")
    refused = victim.get(url, follow_redirects=False)
    assert refused.status_code == 400 and "started somewhere else" in refused.text
    assert not victim.cookies.get(SESSION_COOKIE)
    assert attacker.get(url, follow_redirects=False).status_code == 303   # the starter can


def test_an_email_nobody_vouched_for_is_refused_unless_the_domain_is_trusted(
        tmp_path, monkeypatch):
    untrusted = OIDC_YAML.replace("    allowed_domains: [example.com]\n",
                                  "    auto_create: false\n")
    client, fake, db_path = _app(tmp_path, monkeypatch, untrusted)
    with Database(db_path) as d:
        usersvc.set_profile(d, "cad", email="ann.dev@example.com")
    del fake.who["email_verified"]
    assert _sign_in(client, fake).status_code == 403
    (tmp_path / "t").mkdir()
    client, fake, _ = _app(tmp_path / "t", monkeypatch)    # example.com is listed
    del fake.who["email_verified"]
    assert _sign_in(client, fake).status_code == 303


def test_a_second_identity_cannot_take_an_account_by_its_email(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    _sign_in(client, fake)                                  # ann.dev, tied to auth0|1
    other = TestClient(client.app, base_url="https://radar.example")
    fake.who = dict(fake.who, sub="google-oauth2|999")      # same e-mail, other identity
    resp = _sign_in(other, fake)
    assert resp.status_code == 403 and "another sign-in" in resp.text


def test_sso_retires_an_unused_temporary_password(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    with Database(db_path) as d:
        _, temp = usersvc.add(d, "ann", by="cad")             # temporary password, unused
        usersvc.set_profile(d, "ann", email="ann.dev@example.com", by="cad")
    assert _sign_in(client, fake).headers["location"] == "/releases"   # not /account/password
    with Database(db_path) as d:
        assert not usersvc.get(d, "ann")["must_change_password"]
        with pytest.raises(usersvc.LoginRefused):
            usersvc.authenticate(d, "ann", temp, address="t")


def test_the_providers_error_text_is_not_shown_on_the_page(tmp_path, monkeypatch):
    client, _, _ = _app(tmp_path, monkeypatch)
    resp = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]
    page = client.get(f"/oauth2/callback?state={state}&error=access_denied"
                      "&error_description=Call+0800-SCAM+to+unlock+your+account")
    assert page.status_code == 401 and "SCAM" not in page.text
    assert "did not sign you in" in page.text


def test_pending_sign_ins_are_capped_per_address(tmp_path, monkeypatch):
    from radar.web import oidc
    monkeypatch.setattr(oidc, "MAX_PENDING", 3)
    client, _, db_path = _app(tmp_path, monkeypatch)
    with Database(db_path) as d:      # someone elsewhere filling their share
        for i in range(10):
            d.conn.execute("INSERT INTO oidc_logins (state, nonce, verifier, next, created_at, "
                           "address) VALUES (?, 'n', 'v', '/', ?, 'elsewhere')",
                           (f"s{i}", oidc._now().isoformat()))
        d.conn.commit()
    codes = [client.get("/auth/login", follow_redirects=False).status_code for _ in range(4)]
    assert codes == [303, 303, 303, 429]


def test_a_sign_in_starts_on_the_registered_host(tmp_path, monkeypatch):
    pinned = OIDC_YAML + "    redirect_uri: https://radar.example/oauth2/callback\n"
    client, _, _ = _app(tmp_path, monkeypatch, pinned)
    other = TestClient(client.app, base_url="https://10.0.0.5")
    resp = other.get("/auth/login?next=/releases", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "https://radar.example/auth/login?next=/releases"
    assert client.get("/auth/login", follow_redirects=False).headers["location"].startswith(
        "https://id.example.com/authorize")


def test_email_verified_may_come_as_a_string(tmp_path, monkeypatch):
    untrusted = OIDC_YAML.replace("    allowed_domains: [example.com]\n",
                                  "    auto_create: false\n")
    client, fake, db_path = _app(tmp_path, monkeypatch, untrusted)
    with Database(db_path) as d:
        usersvc.set_profile(d, "cad", email="ann.dev@example.com")
    fake.who["email_verified"] = "true"
    assert _sign_in(client, fake).status_code == 303


def test_a_demoted_config_admin_stays_demoted(tmp_path, monkeypatch):
    client, fake, db_path = _app(tmp_path, monkeypatch)
    fake.who = {"sub": "auth0|9", "email": "boss@example.com", "email_verified": True}
    _sign_in(client, fake)
    with Database(db_path) as d:
        name = next(u["name"] for u in usersvc.list_(d) if u["email"] == "boss@example.com")
        assert usersvc.get(d, name)["is_admin"]
        usersvc.set_admin(d, name, False, by="cad")
    again = TestClient(client.app, base_url="https://radar.example")
    _sign_in(again, fake)
    with Database(db_path) as d:
        assert not usersvc.get(d, name)["is_admin"]


def test_an_sso_account_is_not_offered_a_password_form(tmp_path, monkeypatch):
    client, fake, _ = _app(tmp_path, monkeypatch)
    _sign_in(client, fake)
    page = client.get("/account/password").text
    assert "no radar password" in page and 'name="current"' not in page
