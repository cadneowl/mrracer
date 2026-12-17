"""SQLite persistence — a thin, hand-written repository layer (no ORM).

Two kinds of state live here:

* ``events`` — the append-only source of truth. Writes are idempotent via a
  UNIQUE ``dedup_key`` and INSERT OR IGNORE.
* ``mr_snapshots`` / ``poll_state`` — current GitLab metadata and the
  updated_after high-water mark, used by the poller. These are caches, not
  truth; they can be rebuilt by re-polling.
* ``obligations`` — a derived snapshot rebuilt from events by ``recompute``.
  The dashboard derives live from events, so this table is for inspection and
  the statistics phases.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from .events import Event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key   TEXT NOT NULL UNIQUE,
    project_id  INTEGER NOT NULL,
    mr_iid      INTEGER NOT NULL,
    event_type  TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    actor       TEXT,
    reviewer    TEXT,
    payload     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_mr ON events (project_id, mr_iid);
CREATE INDEX IF NOT EXISTS idx_events_time ON events (occurred_at, id);

CREATE TABLE IF NOT EXISTS mr_snapshots (
    project_id     INTEGER NOT NULL,
    mr_iid         INTEGER NOT NULL,
    title          TEXT NOT NULL,
    author         TEXT,
    web_url        TEXT,
    source_branch  TEXT,
    target_branch  TEXT,
    head_sha       TEXT,
    description    TEXT NOT NULL DEFAULT '',
    labels         TEXT NOT NULL DEFAULT '[]',
    draft          INTEGER NOT NULL DEFAULT 0,
    state          TEXT NOT NULL DEFAULT 'opened',
    reviewers      TEXT NOT NULL DEFAULT '[]',
    created_at     TEXT,
    updated_at     TEXT,
    last_polled_at TEXT,
    PRIMARY KEY (project_id, mr_iid)
);

-- Stored skill results (e.g. QA test plans). Keyed by skill `kind` too, so
-- distinct storing skills keep separate results for the same MR.
CREATE TABLE IF NOT EXISTS test_plans (
    project_id   INTEGER NOT NULL,
    mr_iid       INTEGER NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'qa',
    jira_keys    TEXT NOT NULL DEFAULT '',
    content      TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    -- What the run that wrote it spent (a `RunStats` as JSON; see commands.py).
    -- Empty for a result stored before radar measured runs, and for one whose
    -- command reported no usage at all — the panel then shows no numbers.
    stats        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, mr_iid, kind)
);

-- Stored build-failure analyses, keyed by the build they explain. A new build
-- number is a new row rather than an overwrite: the analysis of #128 is about
-- #128's commits and #128's log, and showing it against #129 would be a
-- confident answer to a question nobody asked.
CREATE TABLE IF NOT EXISTS build_analyses (
    job_name     TEXT NOT NULL,
    build_number INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    content      TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    stats        TEXT NOT NULL DEFAULT '',   -- as in test_plans
    PRIMARY KEY (job_name, build_number, kind)
);

-- Polished versions of a run's answer: the same finding, rewritten to be sent
-- to a person. Kept apart from the answer it was made from rather than
-- replacing it, because the two are for different readers — the original is
-- the evidence, the polished one is the message — and a skill that rewrites
-- text is exactly the kind that can drop a detail.
--
-- Keyed by the run it polished: `source_kind` is 'mr' or 'build', and the two
-- id columns are (project_id, mr_iid) or (jenkins job name, build number).
-- `kind` is the skill whose answer this is, so one merge request can carry a
-- polished review and a polished QA plan at once.
--
-- `source_digest` is a fingerprint of the exact text it was made from. A run
-- can be started again over the same merge request, and a polished version of
-- the answer it replaced is not a polished version of the new one — shown as
-- such, not silently as current (see web.app._deslop_view).
CREATE TABLE IF NOT EXISTS deslopified (
    source_kind   TEXT NOT NULL,
    source_a      TEXT NOT NULL,
    source_b      TEXT NOT NULL,
    kind          TEXT NOT NULL,
    content       TEXT NOT NULL,
    source_digest TEXT NOT NULL DEFAULT '',
    generated_at  TEXT NOT NULL,
    stats         TEXT NOT NULL DEFAULT '',   -- as in test_plans
    PRIMARY KEY (source_kind, source_a, source_b, kind)
);

-- Every run of every skill, one row each, never overwritten by the next — the
-- record to compare models against. `test_plans` keeps the latest answer per
-- MR for the board; this keeps all of them, and the steps of a pipeline as
-- rows of their own (`parent_id` is the pipeline's run). Keyed by the job id,
-- so a pipeline whose step is retried updates its own row rather than adding
-- a second one for the same run.
--
-- `findings` is what the answer found, counted (see findings.py); `metrics`
-- the run's numbers flattened for comparison; `stats` the whole `RunStats`.
-- All JSON, so a new measure needs no migration and json_extract reads it.
CREATE TABLE IF NOT EXISTS runs (
    id           TEXT PRIMARY KEY,
    parent_id    TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL,
    label        TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT 'live',   -- or 'saved result' (backfilled)
    project_id   INTEGER,
    mr_iid       INTEGER,
    build_number INTEGER,
    subject      TEXT NOT NULL DEFAULT '',
    head_sha     TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL,
    error        TEXT NOT NULL DEFAULT '',
    started_at   TEXT NOT NULL DEFAULT '',
    ended_at     TEXT NOT NULL,
    model        TEXT NOT NULL DEFAULT '',
    gateway      TEXT NOT NULL DEFAULT '',
    cli_version  TEXT NOT NULL DEFAULT '',
    command      TEXT NOT NULL DEFAULT '',
    session_id   TEXT NOT NULL DEFAULT '',
    output       TEXT NOT NULL DEFAULT '',
    findings     TEXT NOT NULL DEFAULT '{}',
    metrics      TEXT NOT NULL DEFAULT '{}',
    stats        TEXT NOT NULL DEFAULT '',
    -- The account that pressed the button (a server with sign-in); empty on
    -- a board without accounts, and for runs recorded before there were any.
    started_by   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_runs_model ON runs (kind, model);
CREATE INDEX IF NOT EXISTS idx_runs_mr ON runs (project_id, mr_iid);
CREATE INDEX IF NOT EXISTS idx_runs_parent ON runs (parent_id);

-- Discussion threads, as GitLab currently has them. A cache like mr_snapshots,
-- not truth: `resolved` is mutable state radar cannot derive, so each poll
-- replaces an MR's rows outright rather than appending.
CREATE TABLE IF NOT EXISTS mr_threads (
    project_id    INTEGER NOT NULL,
    mr_iid        INTEGER NOT NULL,
    discussion_id TEXT NOT NULL,
    author        TEXT,
    created_at    TEXT,
    updated_at    TEXT,
    resolvable    INTEGER NOT NULL DEFAULT 0,
    resolved      INTEGER NOT NULL DEFAULT 0,
    resolved_by   TEXT,
    resolved_at   TEXT,
    file_path     TEXT,
    line          INTEGER,
    notes         TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (project_id, mr_iid, discussion_id)
);
-- Covers thread_counts() outright: every column the board's tally reads is in
-- the index, so counting never touches the table and never pages in a comment
-- body. The (project_id, mr_iid) prefix serves threads_for()'s lookup too.
CREATE INDEX IF NOT EXISTS idx_mr_threads_counts
    ON mr_threads (project_id, mr_iid, author, resolvable, resolved);

-- Accounts, for a server (auth.mode: password). Passwords are scrypt hashes;
-- a session is stored only as the SHA-256 of its cookie, so a copied database
-- signs nobody in. `gitlab_username` is who this person is on GitLab: their
-- own view of the board opens by default.
CREATE TABLE IF NOT EXISTS users (
    name                 TEXT PRIMARY KEY,
    display_name         TEXT NOT NULL DEFAULT '',
    gitlab_username      TEXT NOT NULL DEFAULT '',
    password_hash        TEXT NOT NULL,
    is_admin             INTEGER NOT NULL DEFAULT 0,
    disabled             INTEGER NOT NULL DEFAULT 0,
    must_change_password INTEGER NOT NULL DEFAULT 1,
    created_by           TEXT,
    created_at           TEXT NOT NULL,
    password_changed_at  TEXT,
    last_login_at        TEXT,
    email                TEXT NOT NULL DEFAULT '',
    sso_subject          TEXT NOT NULL DEFAULT ''
);
-- A sign-in through the OIDC provider, between leaving radar and coming back:
-- single use, minutes long. The PKCE verifier never leaves the server.
CREATE TABLE IF NOT EXISTS oidc_logins (
    state        TEXT PRIMARY KEY,
    nonce        TEXT NOT NULL,
    verifier     TEXT NOT NULL,
    next         TEXT NOT NULL DEFAULT '/',
    created_at   TEXT NOT NULL,
    address      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash   TEXT PRIMARY KEY,
    user         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    user_agent   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (user);
CREATE TABLE IF NOT EXISTS login_failures (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL,
    address TEXT NOT NULL,
    at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_failures ON login_failures (name, address, at);

-- Every change saved from the Settings page and every account change: who,
-- when, and what. `detail` is JSON (the keys changed, never a password).
CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT NOT NULL,
    user   TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS poll_state (
    project_key        TEXT PRIMARY KEY,
    project_id         INTEGER,
    last_updated_after TEXT
);

CREATE TABLE IF NOT EXISTS obligations (
    project_id             INTEGER NOT NULL,
    mr_iid                 INTEGER NOT NULL,
    kind                   TEXT NOT NULL DEFAULT 'review',
    reviewer               TEXT NOT NULL,
    round                  INTEGER NOT NULL,
    requested_at           TEXT NOT NULL,
    state                  TEXT NOT NULL,
    phase                  TEXT,
    first_response_at      TEXT,
    resolved_at            TEXT,
    resolution_type        TEXT,
    within_sla             INTEGER,
    elapsed_business_hours REAL,
    thread_count           INTEGER NOT NULL DEFAULT 0,
    computed_at            TEXT,
    PRIMARY KEY (project_id, mr_iid, reviewer, round)
);
"""


# Named so a test can check its query plan: this runs on every board render and
# is only cheap while idx_mr_threads_counts covers it (see Database.thread_counts).
THREAD_COUNT_SQL = (
    "SELECT project_id, mr_iid, author, resolvable, resolved, count(*) AS n "
    "FROM mr_threads GROUP BY project_id, mr_iid, author, resolvable, resolved"
)


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    """Owns a SQLite connection and exposes repository methods."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        try:
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.init_schema()
        except Exception:
            self.conn.close()  # don't leak the handle if setup/migration fails
            raise

    def init_schema(self) -> None:
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a DB was first created."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(mr_snapshots)")}
        if "description" not in cols:
            self.conn.execute(
                "ALTER TABLE mr_snapshots ADD COLUMN description TEXT NOT NULL DEFAULT ''"
            )
        if "head_sha" not in cols:
            # Nullable: an MR polled before this column existed has no recorded
            # head commit until its next poll, and a skill must treat it as absent
            # rather than as "no changes".
            self.conn.execute("ALTER TABLE mr_snapshots ADD COLUMN head_sha TEXT")

        # obligations gained `kind`: an assignment obligation records the author
        # who owes it in `reviewer`, so without this a stats query grouping by
        # that column would count them as reviews nobody was asked for.
        obl_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(obligations)")}
        if obl_cols and "kind" not in obl_cols:
            self.conn.execute(
                "ALTER TABLE obligations ADD COLUMN kind TEXT NOT NULL DEFAULT 'review'"
            )

        # test_plans gained `kind` in the primary key so multiple storing skills
        # don't share one row. SQLite can't ALTER a PK, so rebuild the table;
        # existing rows are all QA plans (the only skill that stored before).
        tp_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(test_plans)")}
        if tp_cols and "kind" not in tp_cols:
            self.conn.executescript(
                """
                ALTER TABLE test_plans RENAME TO test_plans_old;
                CREATE TABLE test_plans (
                    project_id   INTEGER NOT NULL,
                    mr_iid       INTEGER NOT NULL,
                    kind         TEXT NOT NULL DEFAULT 'qa',
                    jira_keys    TEXT NOT NULL DEFAULT '',
                    content      TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, mr_iid, kind)
                );
                INSERT INTO test_plans
                    (project_id, mr_iid, kind, jira_keys, content, generated_at)
                    SELECT project_id, mr_iid, 'qa', jira_keys, content, generated_at
                    FROM test_plans_old;
                DROP TABLE test_plans_old;
                """
            )

        # Both stores gained `stats`: what the run that produced the result
        # spent. Added rather than rebuilt, so results stored before radar
        # measured anything keep their content and simply carry no numbers.
        for table in ("test_plans", "build_analyses"):
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if cols and "stats" not in cols:
                self.conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN stats TEXT NOT NULL DEFAULT ''"
                )

        # users gained the identity they sign in with through the OIDC provider
        user_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}
        if user_cols and "email" not in user_cols:
            self.conn.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        if user_cols and "sso_subject" not in user_cols:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN sso_subject TEXT NOT NULL DEFAULT ''"
            )

        # pending sign-ins remember who started them, to cap them per address
        login_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(oidc_logins)")}
        if login_cols and "address" not in login_cols:
            self.conn.execute(
                "ALTER TABLE oidc_logins ADD COLUMN address TEXT NOT NULL DEFAULT ''"
            )

        run_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(runs)")}
        if run_cols and "started_by" not in run_cols:
            self.conn.execute("ALTER TABLE runs ADD COLUMN started_by TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- events ------------------------------------------------------------

    def insert_events(self, events: Iterable[Event]) -> int:
        """Insert events idempotently. Returns the number newly inserted."""
        rows = [
            (
                e.dedup_key,
                e.project_id,
                e.mr_iid,
                e.event_type,
                e.occurred_at.astimezone(UTC).isoformat(),
                e.actor,
                e.reviewer,
                e.payload_json(),
            )
            for e in events
        ]
        if not rows:
            return 0
        before = self.conn.total_changes
        self.conn.executemany(
            "INSERT OR IGNORE INTO events "
            "(dedup_key, project_id, mr_iid, event_type, occurred_at, actor, reviewer, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()
        return self.conn.total_changes - before

    def iter_events(
        self, project_id: int | None = None, mr_iid: int | None = None
    ) -> Iterator[Event]:
        sql = "SELECT * FROM events"
        clauses, params = [], []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if mr_iid is not None:
            clauses.append("mr_iid = ?")
            params.append(mr_iid)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY occurred_at, id"
        for row in self.conn.execute(sql, params):
            yield _row_to_event(row)

    def all_events(self) -> list[Event]:
        return list(self.iter_events())

    def event_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # --- MR snapshots ------------------------------------------------------

    def upsert_mr_snapshot(
        self,
        *,
        project_id: int,
        mr_iid: int,
        title: str,
        author: str | None,
        web_url: str | None,
        source_branch: str | None,
        target_branch: str | None,
        description: str,
        labels: list[str],
        draft: bool,
        state: str,
        reviewers: list[str],
        created_at: str | None,
        updated_at: str | None,
        head_sha: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO mr_snapshots
                (project_id, mr_iid, title, author, web_url, source_branch,
                 target_branch, head_sha, description, labels, draft, state, reviewers,
                 created_at, updated_at, last_polled_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, mr_iid) DO UPDATE SET
                title=excluded.title, author=excluded.author, web_url=excluded.web_url,
                source_branch=excluded.source_branch, target_branch=excluded.target_branch,
                head_sha=excluded.head_sha,
                description=excluded.description, labels=excluded.labels, draft=excluded.draft,
                state=excluded.state, reviewers=excluded.reviewers, created_at=excluded.created_at,
                updated_at=excluded.updated_at, last_polled_at=excluded.last_polled_at
            """,
            (
                project_id,
                mr_iid,
                title,
                author,
                web_url,
                source_branch,
                target_branch,
                head_sha,
                description or "",
                json.dumps(labels),
                1 if draft else 0,
                state,
                json.dumps(reviewers),
                created_at,
                updated_at,
                _now_utc_iso(),
            ),
        )
        self.conn.commit()

    # --- discussion threads (a cache of GitLab's current state) ------------

    def replace_threads(self, project_id: int, mr_iid: int, threads: Iterable) -> int:
        """Make this MR's stored threads exactly ``threads``.

        Delete-then-insert, not upsert: a thread that was resolved or deleted on
        GitLab is gone from the fetch, and leaving a stale row behind would show
        an open thread nobody can act on. One transaction, so a reader never
        sees the empty middle.
        """
        rows = [
            (
                t.project_id,
                t.mr_iid,
                t.discussion_id,
                t.author,
                t.created_at,
                t.updated_at,
                1 if t.resolvable else 0,
                1 if t.resolved else 0,
                t.resolved_by,
                t.resolved_at,
                t.file_path,
                t.line,
                json.dumps(t.notes),
            )
            for t in threads
        ]
        with self.conn:
            self.conn.execute(
                "DELETE FROM mr_threads WHERE project_id=? AND mr_iid=?", (project_id, mr_iid)
            )
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO mr_threads
                    (project_id, mr_iid, discussion_id, author, created_at, updated_at,
                     resolvable, resolved, resolved_by, resolved_at, file_path, line, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def threads_for(self, project_id: int, mr_iid: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM mr_threads WHERE project_id=? AND mr_iid=? "
            "ORDER BY created_at, discussion_id",
            (project_id, mr_iid),
        )
        return [_thread_row(r) for r in rows]

    def thread_counts(self) -> dict[tuple[int, int], dict]:
        """Per-MR thread tallies for the board, in one query.

        The board needs a count for every row and a per-reviewer count for every
        chip, on every render — so this must not read comment bodies to produce
        a handful of numbers. It doesn't: the column list is exactly
        ``idx_mr_threads_counts``, which SQLite answers as a covering-index scan.
        Adding a column here that the index lacks would silently turn this back
        into a full table scan.
        """
        rows = self.conn.execute(THREAD_COUNT_SQL)
        counts: dict[tuple[int, int], dict] = {}
        for row in rows:
            entry = counts.setdefault(
                (row["project_id"], row["mr_iid"]), {"total": 0, "open": 0, "by_author": {}}
            )
            entry["total"] += row["n"]
            if row["resolvable"] and not row["resolved"]:
                entry["open"] += row["n"]
                if row["author"]:
                    by_author = entry["by_author"]
                    by_author[row["author"]] = by_author.get(row["author"], 0) + row["n"]
        return counts

    # --- stored skill results (QA test plans, etc.) ------------------------

    def save_test_plan(
        self,
        project_id: int,
        mr_iid: int,
        kind: str,
        jira_keys: str,
        content: str,
        stats: str = "",
    ) -> None:
        """Store a skill's result, and what the run that produced it spent.

        ``stats`` is a ``RunStats`` as JSON (see ``commands.stats_to_json``);
        a run that reported no usage stores the empty string it defaults to.
        """
        self.conn.execute(
            """
            INSERT INTO test_plans
                (project_id, mr_iid, kind, jira_keys, content, generated_at, stats)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, mr_iid, kind) DO UPDATE SET
                jira_keys=excluded.jira_keys, content=excluded.content,
                generated_at=excluded.generated_at, stats=excluded.stats
            """,
            (project_id, mr_iid, kind, jira_keys, content, _now_utc_iso(), stats),
        )
        self.conn.commit()

    # --- build analyses ----------------------------------------------------

    def save_build_analysis(
        self, job_name: str, build_number: int, kind: str, content: str, stats: str = ""
    ) -> None:
        """As ``save_test_plan``, for the analysis of one build."""
        self.conn.execute(
            """
            INSERT INTO build_analyses
                (job_name, build_number, kind, content, generated_at, stats)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_name, build_number, kind) DO UPDATE SET
                content=excluded.content, generated_at=excluded.generated_at,
                stats=excluded.stats
            """,
            (job_name, build_number, kind, content, _now_utc_iso(), stats),
        )
        self.conn.commit()

    def get_build_analysis(self, job_name: str, build_number: int, kind: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM build_analyses WHERE job_name=? AND build_number=? AND kind=?",
            (job_name, build_number, kind),
        ).fetchone()
        return dict(row) if row else None

    def analysed_builds(self) -> set[tuple[str, int, str]]:
        """Every (job, build, skill) that has a stored analysis.

        One read for the whole strip: it is asked on every render, and the table
        holds one short row per build anyone has ever analysed.
        """
        return {
            (r["job_name"], r["build_number"], r["kind"])
            for r in self.conn.execute(
                "SELECT job_name, build_number, kind FROM build_analyses"
            )
        }

    # --- polished answers --------------------------------------------------

    def save_deslopified(
        self,
        source_kind: str,
        source_a: str,
        source_b: str,
        kind: str,
        content: str,
        source_digest: str,
        stats: str = "",
    ) -> None:
        """Store the polished version of one run's answer.

        One row per (run, skill): polishing again replaces what was there. The
        answer it was made from is untouched — this table never writes to the
        stores the original lives in.
        """
        self.conn.execute(
            """
            INSERT INTO deslopified
                (source_kind, source_a, source_b, kind, content, source_digest,
                 generated_at, stats)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_kind, source_a, source_b, kind) DO UPDATE SET
                content=excluded.content, source_digest=excluded.source_digest,
                generated_at=excluded.generated_at, stats=excluded.stats
            """,
            (
                source_kind, str(source_a), str(source_b), kind,
                content, source_digest, _now_utc_iso(), stats,
            ),
        )
        self.conn.commit()

    # --- runs ----------------------------------------------------------------

    _RUN_COLUMNS = (
        "id", "parent_id", "kind", "label", "source", "project_id", "mr_iid",
        "build_number", "subject", "head_sha", "status", "error", "started_at",
        "ended_at", "model", "gateway", "cli_version", "command", "session_id",
        "output", "findings", "metrics", "stats", "started_by",
    )

    def save_run(self, row: dict, replace: bool = True) -> None:
        """Record one run; ``replace`` False leaves an existing row alone (for a
        backfill that must never overwrite what a live run recorded)."""
        cols = [c for c in self._RUN_COLUMNS if c in row]
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        self.conn.execute(
            f"{verb} INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [row[c] for c in cols],
        )
        self.conn.commit()

    def runs(self, since: str | None = None) -> list[dict]:
        """Every recorded run, oldest first."""
        sql, params = "SELECT * FROM runs", []
        if since:
            sql += " WHERE ended_at >= ?"
            params.append(since)
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY ended_at, id", params)]

    def runs_for(self, kind: str, project_id: int, mr_iid: int) -> list[dict]:
        """Every recorded run of one skill on one MR, newest first — as a step
        of a pipeline too (a QA plan written by a full review is a QA plan)."""
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM runs WHERE kind = ? AND project_id = ? AND mr_iid = ? "
            "ORDER BY ended_at DESC, id DESC",
            (kind, project_id, mr_iid),
        )]

    def get_run(self, run_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def saved_results(self) -> list[dict]:
        """Every stored MR result, for backfilling ``runs``."""
        return [dict(r) for r in self.conn.execute("SELECT * FROM test_plans")]

    def get_deslopified(
        self, source_kind: str, source_a: str, source_b: str, kind: str
    ) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM deslopified WHERE source_kind=? AND source_a=? "
            "AND source_b=? AND kind=?",
            (source_kind, str(source_a), str(source_b), kind),
        ).fetchone()
        return dict(row) if row else None

    def polished_runs(self) -> set[tuple[str, str, str, str]]:
        """Every run that has a polished answer, for the board's badges.

        One read for the whole board, like ``analysed_builds``: the table holds
        one short row per answer anyone has ever polished.
        """
        return {
            (r["source_kind"], r["source_a"], r["source_b"], r["kind"])
            for r in self.conn.execute(
                "SELECT source_kind, source_a, source_b, kind FROM deslopified"
            )
        }

    def get_test_plan(self, project_id: int, mr_iid: int, kind: str = "qa") -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM test_plans WHERE project_id=? AND mr_iid=? AND kind=?",
            (project_id, mr_iid, kind),
        ).fetchone()
        return dict(row) if row else None

    def stored_kinds(self, project_id: int, mr_iid: int) -> list[str]:
        """Skill kinds that have a stored result for this MR (for board badges)."""
        rows = self.conn.execute(
            "SELECT kind FROM test_plans WHERE project_id=? AND mr_iid=?",
            (project_id, mr_iid),
        ).fetchall()
        return [r["kind"] for r in rows]

    def get_snapshot(self, project_id: int, mr_iid: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM mr_snapshots WHERE project_id=? AND mr_iid=?",
            (project_id, mr_iid),
        ).fetchone()
        return _snapshot_row(row) if row else None

    def open_snapshots(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM mr_snapshots WHERE state='opened' ORDER BY project_id, mr_iid"
        )
        return [_snapshot_row(r) for r in rows]

    def all_snapshots(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM mr_snapshots ORDER BY project_id, mr_iid")
        return [_snapshot_row(r) for r in rows]

    # --- poll state --------------------------------------------------------

    def get_poll_state(self, project_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM poll_state WHERE project_key=?", (project_key,)
        ).fetchone()
        return dict(row) if row else None

    def set_poll_state(
        self, project_key: str, project_id: int | None, last_updated_after: str | None
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO poll_state (project_key, project_id, last_updated_after)
            VALUES (?, ?, ?)
            ON CONFLICT(project_key) DO UPDATE SET
                project_id=excluded.project_id,
                last_updated_after=excluded.last_updated_after
            """,
            (project_key, project_id, last_updated_after),
        )
        self.conn.commit()

    # --- derived obligations (rebuilt by recompute) ------------------------

    def replace_obligations(self, obligations: Iterable[dict]) -> int:
        cur = self.conn.cursor()
        cur.execute("DELETE FROM obligations")
        rows = [
            (
                o["project_id"],
                o["mr_iid"],
                o.get("kind", "review"),
                o["reviewer"],
                o["round"],
                o["requested_at"],
                o["state"],
                o.get("phase"),
                o.get("first_response_at"),
                o.get("resolved_at"),
                o.get("resolution_type"),
                None if o.get("within_sla") is None else (1 if o["within_sla"] else 0),
                o.get("elapsed_business_hours"),
                o.get("thread_count", 0),
                _now_utc_iso(),
            )
            for o in obligations
        ]
        cur.executemany(
            """
            INSERT INTO obligations
                (project_id, mr_iid, kind, reviewer, round, requested_at, state, phase,
                 first_response_at, resolved_at, resolution_type, within_sla,
                 elapsed_business_hours, thread_count, computed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self.conn.commit()
        return len(rows)


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        project_id=row["project_id"],
        mr_iid=row["mr_iid"],
        event_type=row["event_type"],
        occurred_at=datetime.fromisoformat(row["occurred_at"]),
        dedup_key=row["dedup_key"],
        actor=row["actor"],
        reviewer=row["reviewer"],
        payload=json.loads(row["payload"]),
    )


def _thread_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["notes"] = json.loads(data.get("notes") or "[]")
    data["resolvable"] = bool(data.get("resolvable"))
    data["resolved"] = bool(data.get("resolved"))
    return data


def _snapshot_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["labels"] = json.loads(data.get("labels") or "[]")
    data["reviewers"] = json.loads(data.get("reviewers") or "[]")
    data["draft"] = bool(data.get("draft"))
    return data
