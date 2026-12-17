"""Accounts for a shared server (``auth.mode: password``).

Ported from prder's ``services/users.py``. An admin adds people; each signs in
with a name and a password. Passwords are hashed with scrypt (stdlib, salted,
memory-hard). A session is a random token in an HttpOnly cookie, and only its
SHA-256 is stored, so a copied database signs nobody in. Repeated failures lock
a name, and an address, for a while.

Two roles: a member sees the board and runs skills; an admin also manages
accounts and changes Settings.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import Database

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")
GITLAB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
MIN_PASSWORD = 10
# scrypt cost: ~16 MB and ~50 ms per hash — slow for a guesser, quick for a sign-in.
_N, _R, _P = 2**14, 8, 1
SESSION_TOKEN_BYTES = 32
TOUCH_EVERY = timedelta(minutes=5)  # last_seen_at is a hint, not written on every request
LOCK_WINDOW = timedelta(minutes=15)
LOCK_AFTER_NAME = 5  # failures for one name from one address inside the window
LOCK_AFTER_ADDRESS = 30  # failures from one address inside the window


class AccountError(ValueError):
    """A refused account change; the message is for the person who asked."""


class LoginRefused(Exception):
    def __init__(self, message: str, *, locked: bool = False) -> None:
        super().__init__(message)
        self.locked = locked


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="microseconds")


def _now() -> str:
    return _iso(_utcnow())


def _parse(text: str) -> datetime:
    when = datetime.fromisoformat(text)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


# ------------------------------------------------------------------ passwords


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = base64.b64encode
    return f"scrypt${_N}${_R}${_P}${b64(salt).decode()}${b64(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(digest)
        got = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(want),
            maxmem=64 * 1024 * 1024,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


# Checked against when the name is unknown, so a miss takes as long as a wrong
# password and the timing does not tell which names exist.
_DUMMY = hash_password(secrets.token_urlsafe(16))


def check_password_rules(name: str, password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"a password needs at least {MIN_PASSWORD} characters")
    if password.strip().lower() == name.lower():
        raise AccountError("the password cannot be the user name")
    if len(password) > 1024:
        raise AccountError("that password is too long")


def temporary_password() -> str:
    """For a new account or a reset: shown once to the admin, changed at first sign-in."""
    return secrets.token_urlsafe(12)


# ------------------------------------------------------------------ rows


def _one(db: Database, sql: str, params: tuple = ()) -> dict[str, Any] | None:
    row = db.conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def _all(db: Database, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in db.conn.execute(sql, params)]


def _exec(db: Database, sql: str, params: tuple = ()) -> None:
    db.conn.execute(sql, params)
    db.conn.commit()


def _update(db: Database, name: str, values: dict[str, Any]) -> None:
    cols = ", ".join(f"{k} = ?" for k in values)
    _exec(db, f"UPDATE users SET {cols} WHERE name = ?", (*values.values(), name))


def audit(db: Database, user: str, action: str, detail: dict[str, Any] | None = None) -> None:
    """One line in the audit log: who did what. Never a password."""
    _exec(
        db,
        "INSERT INTO audit (at, user, action, detail) VALUES (?, ?, ?, ?)",
        (_now(), user or "", action, json.dumps(detail or {}, ensure_ascii=False, default=str)),
    )


def audit_log(db: Database, limit: int = 200) -> list[dict[str, Any]]:
    rows = _all(db, "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        try:
            r["detail"] = json.loads(r["detail"] or "{}")
        except ValueError:
            r["detail"] = {}
    return rows


# ------------------------------------------------------------------ accounts


def normalise_name(name: str) -> str:
    return (name or "").strip().lower()


def check_name(name: str) -> str:
    name = normalise_name(name)
    if not NAME_RE.match(name):
        raise AccountError(
            "a user name is 2 to 40 characters: lowercase letters, digits, '.', '-' or '_', "
            "starting with a letter or digit"
        )
    return name


def check_gitlab(username: str) -> str:
    username = (username or "").strip().lstrip("@")
    if username and not GITLAB_RE.match(username):
        raise AccountError(f"{username!r} is not a GitLab username")
    return username


def _public(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = {k: v for k, v in row.items() if k != "password_hash"}
    for flag in ("is_admin", "disabled", "must_change_password"):
        out[flag] = bool(out.get(flag))
    return out


def _raw(db: Database, name: str) -> dict[str, Any] | None:
    return _one(db, "SELECT * FROM users WHERE name = ?", (normalise_name(name),))


def get(db: Database, name: str) -> dict[str, Any] | None:
    return _public(_raw(db, name))


def list_(db: Database) -> list[dict[str, Any]]:
    return [_public(r) for r in _all(db, "SELECT * FROM users ORDER BY disabled, name")]  # type: ignore[misc]


def count(db: Database) -> int:
    return int(db.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def is_admin(db: Database, name: str) -> bool:
    row = get(db, name)
    return bool(row and row["is_admin"] and not row["disabled"])


def _admins(db: Database) -> list[str]:
    return [
        r["name"]
        for r in _all(
            db, "SELECT name FROM users WHERE is_admin = 1 AND disabled = 0 ORDER BY name"
        )
    ]


def _require(db: Database, name: str) -> dict[str, Any]:
    row = get(db, name)
    if row is None:
        raise AccountError(f"there is no user {normalise_name(name)!r}")
    return row


def add(
    db: Database,
    name: str,
    *,
    by: str | None,
    admin: bool = False,
    display_name: str = "",
    gitlab_username: str = "",
    password: str | None = None,
    email: str = "",
) -> tuple[dict[str, Any], str]:
    """(user, password). Without a password one is made up and must be changed
    at first sign-in; with one (the CLI, for the first admin) it is kept."""
    name = check_name(name)
    if _raw(db, name) is not None:
        raise AccountError(f"{name} already has an account")
    gitlab_username = check_gitlab(gitlab_username)
    email = check_email(db, name, email)
    chosen = password is not None
    if chosen:
        check_password_rules(name, password)  # type: ignore[arg-type]
    secret = password if chosen else temporary_password()
    now = _now()
    _exec(
        db,
        "INSERT INTO users (name, display_name, gitlab_username, password_hash, is_admin, "
        "disabled, must_change_password, created_by, created_at, password_changed_at, email) "
        "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
        (
            name,
            (display_name or "").strip()[:80],
            gitlab_username,
            hash_password(secret),  # type: ignore[arg-type]
            int(bool(admin)),
            int(not chosen),
            by,
            now,
            now if chosen else None,
            email,
        ),
    )
    audit(db, by or "(command line)", "user.add", {"name": name, "admin": bool(admin)})
    return get(db, name), secret  # type: ignore[return-value]


SSO_PASSWORD = "!sso"  # no password matches it: such an account signs in only through the provider


def _name_from_email(db: Database, email: str) -> str:
    base = re.sub(r"[^a-z0-9._-]+", "-", email.split("@", 1)[0].lower()).strip("._-")[:36]
    if len(base) < 2:
        base = (base + "user")[:36]
    name, n = base, 2
    while _raw(db, name) is not None:
        name, n = f"{base}-{n}", n + 1
    return name


def sso_sign_in(
    db: Database,
    *,
    subject: str,
    email: str,
    display_name: str = "",
    admin_emails: tuple[str, ...] = (),
    auto_create: bool = True,
) -> dict[str, Any]:
    """The radar account for someone the provider vouched for: the one already
    tied to this identity, else the one carrying this e-mail (an admin may have
    made it first), else — with ``auto_create`` — a new member account.
    Raises LoginRefused for a disabled account or a stranger without one."""
    email = email.strip().lower()
    row = _one(db, "SELECT * FROM users WHERE sso_subject = ? AND sso_subject != ''", (subject,))
    if row is None and email:
        row = _one(db, "SELECT * FROM users WHERE lower(email) = ?", (email,))
        if row is not None and row.get("sso_subject") and row["sso_subject"] != subject:
            # the address is already tied to another sign-in: a second identity
            # claiming it does not get that account (an admin can re-tie it by
            # setting the e-mail again, or merge)
            raise LoginRefused(f"{email} is already tied to another sign-in: ask an admin")
    make_admin = email in admin_emails
    if row is None:
        if not auto_create and not make_admin:
            raise LoginRefused(f"{email} has no radar account: ask an admin to add one")
        name = _name_from_email(db, email)
        now = _now()
        _exec(
            db,
            "INSERT INTO users (name, display_name, gitlab_username, password_hash, is_admin, "
            "disabled, must_change_password, created_by, created_at, email, sso_subject) "
            "VALUES (?, ?, '', ?, ?, 0, 0, ?, ?, ?, ?)",
            (name, (display_name or "").strip()[:80], SSO_PASSWORD, int(make_admin),
             "(sign-in)", now, email, subject),
        )
        audit(db, name, "user.add", {"name": name, "admin": make_admin, "via": "sso"})
        row = _raw(db, name)
    assert row is not None
    if row["disabled"]:
        raise LoginRefused("this account is disabled")
    changes: dict[str, Any] = {"last_login_at": _now()}
    if row["must_change_password"]:
        # a temporary password nobody used: the provider vouches for them now, so
        # retire it rather than make them type a password they never received
        changes["must_change_password"] = 0
        changes["password_hash"] = SSO_PASSWORD
    if not row.get("sso_subject"):
        changes["sso_subject"] = subject
    if email and not row.get("email"):
        changes["email"] = email
    if display_name and not row.get("display_name"):
        changes["display_name"] = display_name.strip()[:80]
    # auth.oidc.admins grants admin when the account is first tied to this
    # sign-in, not at every sign-in, so a demotion on the Users page sticks
    if make_admin and not row["is_admin"] and not row.get("sso_subject"):
        changes["is_admin"] = 1
        audit(db, row["name"], "user.admin", {"name": row["name"], "admin": True,
                                              "via": "auth.oidc.admins"})
    _update(db, row["name"], changes)
    audit(db, row["name"], "login", {"via": "sso"})
    return get(db, row["name"])  # type: ignore[return-value]


def reset_password(db: Database, name: str, *, by: str | None) -> str:
    """An admin's reset: a new temporary password, every session of theirs ended.
    Not your own (it would sign you out before you saw it)."""
    row = _require(db, name)
    if by is not None and row["name"] == normalise_name(by):
        raise AccountError("to change your own password use Account, under your name")
    secret = temporary_password()
    _update(db, row["name"], {"password_hash": hash_password(secret), "must_change_password": 1})
    end_all(db, row["name"])
    clear_failures(db, row["name"])
    audit(db, by or "(command line)", "user.reset_password", {"name": row["name"]})
    return secret


def set_password(db: Database, name: str, password: str) -> None:
    """The command line's way back in: a password the operator chose, kept as is."""
    row = _require(db, name)
    check_password_rules(row["name"], password)
    _update(
        db,
        row["name"],
        {
            "password_hash": hash_password(password),
            "must_change_password": 0,
            "password_changed_at": _now(),
        },
    )
    end_all(db, row["name"])
    clear_failures(db, row["name"])
    audit(db, "(command line)", "user.set_password", {"name": row["name"]})


def change_own_password(
    db: Database, name: str, current: str, new: str, *, keep_token: str | None = None
) -> None:
    stored = _raw(db, name)
    if stored is None:
        raise AccountError("the current password is not right")
    # guesses here count like sign-in failures: a borrowed session cannot try passwords freely
    where = f"password-change:{stored['name']}"
    wait = _locked_for(db, stored["name"], where, address_wide=False)
    if wait:
        raise AccountError(f"too many wrong passwords: try again in {wait} minutes")
    if not verify_password(current, stored["password_hash"]):
        _fail(db, stored["name"], where)
        raise AccountError("the current password is not right")
    if new == current:
        raise AccountError("choose a password different from the current one")
    check_password_rules(stored["name"], new)
    _update(
        db,
        stored["name"],
        {
            "password_hash": hash_password(new),
            "must_change_password": 0,
            "password_changed_at": _now(),
        },
    )
    end_all(db, stored["name"], except_token=keep_token)  # signs out other browsers


def set_admin(db: Database, name: str, flag: bool, *, by: str | None) -> dict[str, Any]:
    row = _require(db, name)
    if not flag and row["is_admin"] and _admins(db) == [row["name"]]:
        raise AccountError(f"{row['name']} is the only admin: make someone else admin first")
    _update(db, row["name"], {"is_admin": int(bool(flag))})
    audit(db, by or "(command line)", "user.admin", {"name": row["name"], "admin": bool(flag)})
    return _require(db, name)


def set_disabled(db: Database, name: str, flag: bool, *, by: str | None) -> dict[str, Any]:
    """`by`: the admin acting, or None for the server's command line."""
    row = _require(db, name)
    if flag and by is not None and row["name"] == normalise_name(by):
        raise AccountError("you cannot disable your own account")
    if flag and row["is_admin"] and _admins(db) == [row["name"]]:
        raise AccountError(f"{row['name']} is the only admin: make someone else admin first")
    _update(db, row["name"], {"disabled": int(bool(flag))})
    if flag:
        end_all(db, row["name"])
    audit(
        db, by or "(command line)", "user.disabled", {"name": row["name"], "disabled": bool(flag)}
    )
    return _require(db, name)


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def check_email(db: Database, name: str, email: str) -> str:
    """A company e-mail for an account: what single sign-on matches it by. Blank clears it."""
    email = (email or "").strip().lower()
    if not email:
        return ""
    if len(email) > 254 or not _EMAIL.match(email):
        raise AccountError(f"{email!r} is not an e-mail address")
    other = _one(db, "SELECT name FROM users WHERE lower(email) = ? AND name != ?",
                 (email, normalise_name(name)))
    if other:
        raise AccountError(f"{email} already belongs to {other['name']}: "
                           f"merge the two accounts instead")
    return email


def set_profile(
    db: Database,
    name: str,
    *,
    display_name: str | None = None,
    gitlab_username: str | None = None,
    email: str | None = None,
    by: str | None = None,
) -> dict[str, Any]:
    row = _require(db, name)
    values: dict[str, Any] = {}
    if display_name is not None:
        values["display_name"] = display_name.strip()[:80]
    if gitlab_username is not None:
        values["gitlab_username"] = check_gitlab(gitlab_username)
    if email is not None:
        values["email"] = check_email(db, row["name"], email)
        if values["email"] != (row.get("email") or "").lower():
            values["sso_subject"] = ""  # the next sign-in ties the account to the new address
        else:
            del values["email"]
    if values:
        _update(db, row["name"], values)
        if by is not None and normalise_name(by) != row["name"]:
            audit(db, by, "user.profile", {"name": row["name"], **values})
    return _require(db, name)


def merge(db: Database, source: str, into: str, *, by: str | None) -> dict[str, Any]:
    """Fold ``source`` into ``into``: a second account someone got by signing in
    with the provider before their old account carried their e-mail. ``into``
    keeps its name, role, password and history and takes over the sign-in
    identity; the runs ``source`` started move with it; ``source`` is removed."""
    src, dst = _require(db, source), _require(db, into)
    if src["name"] == dst["name"]:
        raise AccountError("pick two different accounts")
    if by is not None and normalise_name(by) == src["name"]:
        raise AccountError("you are signed in as " + src["name"]
                           + ": sign in as an admin of the account that stays")
    if src["is_admin"] and len(_admins(db)) <= 1:
        raise AccountError(f"{src['name']} is the last admin")
    values: dict[str, Any] = {}
    for key in ("email", "sso_subject", "display_name", "gitlab_username"):
        if src.get(key) and not dst.get(key):
            values[key] = src[key]
    if src["is_admin"] and not dst["is_admin"]:
        values["is_admin"] = 1
    _exec(db, "UPDATE users SET email = '', sso_subject = '' WHERE name = ?", (src["name"],))
    if values:
        _update(db, dst["name"], values)
    db.conn.execute("UPDATE runs SET started_by = ? WHERE started_by = ?",
                    (dst["name"], src["name"]))
    db.conn.execute("DELETE FROM sessions WHERE user = ?", (src["name"],))
    db.conn.execute("DELETE FROM login_failures WHERE name = ?", (src["name"],))
    db.conn.execute("DELETE FROM users WHERE name = ?", (src["name"],))
    db.conn.commit()
    audit(db, by or "(admin)", "user.merge", {"name": src["name"], "into": dst["name"],
                                              "took": sorted(values)})
    return _require(db, dst["name"])


# ------------------------------------------------------------------ signing in


def _failures_since(db: Database, where: str, params: tuple, since: str) -> list[str]:
    return [
        r["at"]
        for r in _all(
            db, f"SELECT at FROM login_failures WHERE {where} AND at >= ? ORDER BY at",
            (*params, since),
        )
    ]


def _locked_for(db: Database, name: str, address: str, *, address_wide: bool = True) -> int:
    """Minutes left on a lock (0: not locked).

    A name is locked only for the address that keeps failing it: someone else's
    guesses cannot lock a person out. An address that fails across many names is
    locked too, but that lock only stops wrong passwords (`address_wide=False`
    leaves it out): behind a proxy everyone may share one address, and one
    guesser must not lock out everyone.
    """
    now = _utcnow()
    since = _iso(now - LOCK_WINDOW)
    waits = []
    checks: list[tuple[str, tuple, int]] = [
        ("name = ? AND address = ?", (name, address), LOCK_AFTER_NAME)
    ]
    if address_wide:
        checks.append(("address = ?", (address,), LOCK_AFTER_ADDRESS))
    for where, params, limit in checks:
        recent = _failures_since(db, where, params, since)
        if len(recent) >= limit:
            # unlocks when the oldest failure that counts leaves the window
            free_at = _parse(recent[-limit]) + LOCK_WINDOW
            waits.append(max(1, int((free_at - now).total_seconds() // 60) + 1))
    return max(waits, default=0)


def clear_failures(db: Database, name: str, address: str | None = None) -> None:
    if address is None:
        _exec(db, "DELETE FROM login_failures WHERE name = ?", (name,))
    else:
        _exec(db, "DELETE FROM login_failures WHERE name = ? AND address = ?", (name, address))


def _fail(db: Database, name: str, address: str) -> None:
    _exec(
        db, "INSERT INTO login_failures (name, address, at) VALUES (?, ?, ?)",
        (name, address, _now()),
    )
    # keep the table small: nothing older than the window matters
    _exec(db, "DELETE FROM login_failures WHERE at < ?", (_iso(_utcnow() - LOCK_WINDOW * 4),))


def _refuse_locked(wait: int) -> LoginRefused:
    return LoginRefused(
        f"too many failed sign-ins: try again in {wait} minute{'s' if wait != 1 else ''}, "
        "or ask an admin to reset your password",
        locked=True,
    )


def authenticate(
    db: Database, name: str, password: str, *, address: str, shared: bool = False
) -> dict[str, Any]:
    """The account, or LoginRefused with a message that does not say which half
    was wrong. `shared`: the address is a proxy's, so many people may stand
    behind it; then the address-wide lock only stops wrong passwords."""
    name = normalise_name(name)
    wait = _locked_for(db, name, address, address_wide=not shared)
    if wait:
        raise _refuse_locked(wait)
    stored = _raw(db, name) if name else None
    ok = verify_password(password, stored["password_hash"] if stored else _DUMMY)
    if not ok or stored is None or stored["disabled"]:
        wait = _locked_for(db, name, address)
        _fail(db, name, address)
        if wait:
            raise _refuse_locked(wait)
        raise LoginRefused("wrong user name or password")
    clear_failures(db, name, address)
    purge_expired(db)
    _update(db, name, {"last_login_at": _now()})
    return get(db, name)  # type: ignore[return-value]


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(db: Database, name: str, *, days: int, user_agent: str = "") -> str:
    token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    now = _utcnow()
    _exec(
        db,
        "INSERT INTO sessions (token_hash, user, created_at, last_seen_at, expires_at, "
        "user_agent) VALUES (?, ?, ?, ?, ?, ?)",
        (
            _token_hash(token),
            normalise_name(name),
            _iso(now),
            _iso(now),
            _iso(now + timedelta(days=days)),
            user_agent[:200],
        ),
    )
    return token


def session_user(db: Database, token: str | None) -> dict[str, Any] | None:
    """The signed-in account for a cookie, or None (unknown, expired or disabled)."""
    if not token:
        return None
    key = _token_hash(token)
    row = _one(db, "SELECT * FROM sessions WHERE token_hash = ?", (key,))
    if row is None:
        return None
    now = _utcnow()
    if _parse(row["expires_at"]) <= now:
        _exec(db, "DELETE FROM sessions WHERE token_hash = ?", (key,))
        return None
    user = get(db, row["user"])
    if user is None or user["disabled"]:
        return None
    if now - _parse(row["last_seen_at"]) >= TOUCH_EVERY:
        _exec(db, "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (_iso(now), key))
    return user


def end_session(db: Database, token: str | None) -> None:
    if token:
        _exec(db, "DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def end_all(db: Database, name: str, *, except_token: str | None = None) -> None:
    keep = _token_hash(except_token) if except_token else ""
    _exec(db, "DELETE FROM sessions WHERE user = ? AND token_hash != ?", (name, keep))


def purge_expired(db: Database) -> None:
    _exec(db, "DELETE FROM sessions WHERE expires_at <= ?", (_now(),))
