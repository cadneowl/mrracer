"""Read-side services: assemble the dashboard and run recompute.

These sit above the repository and derivation layers and produce
template-ready view data.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

from .config import Config, Team
from .db import Database
from .derive import (
    CHIP_AT_RISK,
    CHIP_BREACHED,
    CHIP_IN_SLA,
    CHIP_PENDING,
    CHIP_WAIVED,
    KIND_REVIEW,
    ObligationState,
    derive_mr,
)
from .jira import browse_url, extract_keys

_CHIP_ORDER = [CHIP_BREACHED, CHIP_AT_RISK, CHIP_IN_SLA, CHIP_PENDING, CHIP_WAIVED]


def _fmt_hours(hours: float) -> str:
    if hours >= 24:
        return f"{hours / 8:.1f} business-days"  # 8h workday-ish, display only
    return f"{hours:.1f}h"


def _remaining_label(o: ObligationState) -> str:
    if o.chip_state == CHIP_WAIVED:
        return "—"
    if o.phase == "resolved":
        return "done"
    if o.paused:
        return "paused"
    if o.remaining_hours >= 0:
        return f"{_fmt_hours(o.remaining_hours)} left"
    return f"{_fmt_hours(-o.remaining_hours)} over"


def _safe_url(url: str | None) -> str | None:
    """Only allow http(s) links to be rendered as clickable (defence in depth
    against a javascript:/data: scheme reaching an href)."""
    if url and url.split(":", 1)[0].lower() in ("http", "https"):
        return url
    return None


def _wall_age(created_at: str | None, now: datetime) -> str:
    if not created_at:
        return "—"
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return "—"
    delta = now - created.astimezone(UTC)
    days = delta.days
    hours = delta.seconds // 3600
    if days > 0:
        return f"{days}d {hours}h"
    minutes = (delta.seconds % 3600) // 60
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _obligation_view(o: ObligationState, open_threads: int = 0) -> dict:
    return {
        # For an assignment obligation this is the author who owes one, not
        # somebody who was asked to review; the board reads `kind` to tell them
        # apart rather than putting a name on a chip nobody was given.
        "reviewer": o.reviewer,
        "kind": o.kind,
        # Threads this reviewer opened that nobody has resolved — the concrete
        # thing a "waiting on author" chip is waiting for.
        "open_threads": open_threads,
        "round": o.round,
        "chip_state": o.chip_state,
        "status_text": o.status_text,
        "phase": o.phase,
        "remaining_label": _remaining_label(o),
        "budget_hours": o.budget_hours,
        "elapsed_hours": o.elapsed_hours,
        "remaining_hours": o.remaining_hours,
        "fraction_pct": min(100, round(o.fraction * 100)) if math.isfinite(o.fraction) else 100,
        "paused": o.paused,
        "reviewer_tz": o.reviewer_tz,
        "thread_count": o.thread_count,
        "urgency": o.urgency,
    }


# Chip states that mean the reviewer is actively on the hook right now.
_WAITING_STATES = frozenset({CHIP_BREACHED, CHIP_AT_RISK, CHIP_IN_SLA})


def _row_min_urgency(obligations: list[dict]) -> float:
    return min((o["urgency"] for o in obligations), default=math.inf)


def _people_index(rows: list[dict]) -> list[dict]:
    """Everyone with an open obligation or an open MR of their own, with how
    many are waiting on them. Authors are listed too: a person's view shows the
    MRs they opened, so someone who only authors still needs a pill to click."""
    people: dict[str, dict] = {}

    def person(name: str) -> dict:
        return people.setdefault(name, {"username": name, "waiting": 0, "total": 0, "authored": 0})

    for row in rows:
        if row["author"]:
            person(row["author"])["authored"] += 1
        for o in row["obligations"]:
            name = o["reviewer"]
            if not name:  # an unassigned MR whose author GitLab did not report
                continue
            p = person(name)
            p["total"] += 1
            if o["chip_state"] in _WAITING_STATES:
                p["waiting"] += 1
    return sorted(people.values(), key=lambda p: (-p["waiting"], p["username"]))


def _filter_obligations(rows: list[dict], keep) -> list[dict]:
    """Keep only rows with an obligation matching ``keep``, narrowed to those."""
    out = []
    for row in rows:
        kept = [o for o in row["obligations"] if keep(o)]
        if kept:
            out.append({**row, "obligations": kept, "min_urgency": _row_min_urgency(kept)})
    return out


def _parse_view(
    token: str | None, config: Config, my_team: Team | None = None
) -> tuple[str, object, str]:
    """Resolve a view token to (kind, value, label).

    Tokens: "" -> all; "team:<name>:authored" / "team:<name>:review" ->
    team filters; anything else -> a reviewer username (personal view). Colons
    can't appear in GitLab usernames, so they're a safe team delimiter.
    """
    if not token:
        return "all", None, "All open MRs"
    if token.startswith("myteam:"):
        # the signed-in manager's team, or one below them: myteam:<mode>[:<manager>]
        # (resolved from the org chart by the caller, see my_team.py)
        mode = token.split(":", 2)[1]
        if my_team is not None and mode in ("authored", "review"):
            label = f"Opened by {my_team.name}" if mode == "authored" else \
                f"Review requested from {my_team.name}"
            return f"team_{mode}", my_team, label
        return "all", None, "All open MRs"
    if token.startswith("team:"):
        parts = token.split(":")
        if len(parts) == 3:
            _, name, mode = parts
            team = config.team_by_name(name)
            if team is not None and mode in ("authored", "review"):
                label = (
                    f"Opened by team {name}"
                    if mode == "authored"
                    else f"Review requested from team {name}"
                )
                return f"team_{mode}", team, label
        return "all", None, "All open MRs"  # unknown team/mode -> fall back
    return "reviewer", token, f"{token}'s MRs"


def _section(title: str | None, heading: str, rows: list[dict], empty: str | None = None) -> dict:
    rows.sort(key=lambda r: r["min_urgency"])
    return {"title": title, "heading": heading, "rows": rows, "empty": empty}


def build_dashboard(
    db: Database,
    config: Config,
    now: datetime | None = None,
    view: str | None = None,
    my_team: Team | None = None,
) -> dict:
    """Assemble the board, optionally filtered by a view token (a reviewer's
    personal view, or a team's authored / review-requested filter)."""
    now = now or datetime.now(UTC)
    thread_counts = db.thread_counts()

    all_rows: list[dict] = []
    # One read for the whole board, like the thread tallies above: the table
    # holds one short row per answer anyone has ever polished.
    polished = db.polished_runs()
    for snap in db.open_snapshots():
        events = list(db.iter_events(snap["project_id"], snap["mr_iid"]))
        obligations = derive_mr(events, snap, config, now)
        if not obligations:
            continue
        counts = thread_counts.get(
            (snap["project_id"], snap["mr_iid"]), {"total": 0, "open": 0, "by_author": {}}
        )
        by_author = counts["by_author"]
        views = [
            # Only a reviewer's own threads belong on their chip. An assignment
            # obligation names the author, whose threads are not what a missing
            # reviewer is waiting on.
            _obligation_view(o, by_author.get(o.reviewer, 0) if o.kind == KIND_REVIEW else 0)
            for o in obligations
        ]
        keys = extract_keys(
            [snap.get("title"), snap.get("source_branch"), snap.get("description")],
            config.jira.project_keys,
        )
        stored_kinds = db.stored_kinds(snap["project_id"], snap["mr_iid"])
        # Skills whose answer for this merge request has a sendable version
        # saved. Kept apart from `stored_kinds`: a polished answer can outlive
        # the answer it was made from — a review skill stores nothing — and
        # then this badge is the only way back to it.
        polished_kinds = sorted(
            kind for source, a, b, kind in polished
            if source == "mr"
            and (a, b) == (str(snap["project_id"]), str(snap["mr_iid"]))
        )
        all_rows.append(
            {
                "project_id": snap["project_id"],
                "mr_iid": snap["mr_iid"],
                "title": snap["title"],
                "web_url": _safe_url(snap["web_url"]),
                "author": snap["author"],
                "target_branch": snap["target_branch"],
                "labels": snap["labels"],
                "draft": snap["draft"],
                "age": _wall_age(snap.get("created_at"), now),
                "obligations": views,
                "min_urgency": _row_min_urgency(views),
                "jira": [{"key": k, "url": browse_url(config.jira.base_url, k)} for k in keys],
                "stored_kinds": stored_kinds,
                "polished_kinds": polished_kinds,
                "threads": {"total": counts["total"], "open": counts["open"]},
            }
        )

    people = _people_index(all_rows)
    kind, value, label = _parse_view(view, config, my_team)

    heading = "Review obligations (most overdue first)"
    if kind == "reviewer":
        # Personal view, in two lists: the MRs they opened (every chip on them —
        # who they are waiting on) and the reviews asked of them (narrowed to
        # their own chip — who is waiting on them). An MR they opened is listed
        # only under authored, where their chip still shows, so no MR appears
        # twice; that includes an unassigned one, whose assignment chip is theirs.
        authored = [r for r in all_rows if r["author"] == value]
        requested = _filter_obligations(
            [r for r in all_rows if r["author"] != value],
            lambda o: o["kind"] == KIND_REVIEW and o["reviewer"] == value,
        )
        sections = [
            _section(
                f"Authored by {value}", "Reviewers on it (most overdue first)",
                authored, f"No open MRs authored by {value}.",
            ),
            _section(
                f"Review requested from {value}", f"{value}'s review (most overdue first)",
                requested, f"No reviews requested from {value}.",
            ),
        ]
        rows = authored + requested
    elif kind == "team_review":
        # Requested reviewers only: an unassigned MR was never asked of anyone,
        # so it does not belong in a "review requested from team X" list even
        # though its assignment obligation is booked against its author.
        members = value.member_set
        rows = _filter_obligations(
            all_rows,
            lambda o: o["kind"] == KIND_REVIEW and o["reviewer"] in members,
        )
    elif kind == "team_authored":
        members = value.member_set
        rows = [r for r in all_rows if r["author"] in members]
    else:
        rows = all_rows
    if kind != "reviewer":
        sections = [_section(None, heading, rows)]

    summary = {chip: 0 for chip in _CHIP_ORDER}
    for row in rows:
        for o in row["obligations"]:
            summary[o["chip_state"]] = summary.get(o["chip_state"], 0) + 1

    return {
        "rows": rows,
        "sections": sections,
        "summary": summary,
        "breached": summary.get(CHIP_BREACHED, 0),
        "at_risk": summary.get(CHIP_AT_RISK, 0),
        "open_mrs": len(rows),
        "people": people,
        "teams": [t.name for t in config.teams],
        "view": {"token": view or "", "kind": kind, "label": label},
        "generated_at": now,
    }


def _note_view(note: dict, web_url: str | None, now: datetime) -> dict:
    return {
        "author": note.get("author"),
        "age": _wall_age(note.get("created_at"), now),
        "body": note.get("body") or "",
        "truncated": bool(note.get("truncated")),
        "url": f"{web_url}#note_{note['id']}" if web_url and note.get("id") else None,
    }


def _thread_view(thread: dict, web_url: str | None, now: datetime) -> dict:
    notes = [_note_view(n, web_url, now) for n in thread.get("notes", [])]
    location = thread.get("file_path")
    if location and thread.get("line"):
        location = f"{location}:{thread['line']}"
    return {
        "discussion_id": thread["discussion_id"],
        "author": thread.get("author"),
        "age": _wall_age(thread.get("created_at"), now),
        "created_at": thread.get("created_at") or "",
        "resolvable": thread["resolvable"],
        "resolved": thread["resolved"],
        "resolved_by": thread.get("resolved_by"),
        "open": thread["resolvable"] and not thread["resolved"],
        "location": location,
        # Deep-link to the first note: GitLab scrolls to the anchor, so "open in
        # GitLab" lands on the thread rather than the top of a long MR.
        "url": notes[0]["url"] if notes else web_url,
        "notes": notes,
    }


def build_threads(
    db: Database,
    project_id: int,
    mr_iid: int,
    author: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """The discussion on one MR, ready to render. None if the MR is unknown.

    Unresolved threads come first: the board sends you here to find out what a
    reviewer is still waiting on, and burying that under a settled argument from
    last week defeats the point. ``author`` narrows it to the threads one person
    opened — which is what clicking their chip asks for.
    """
    now = now or datetime.now(UTC)
    snap = db.get_snapshot(project_id, mr_iid)
    if snap is None:
        return None
    web_url = _safe_url(snap.get("web_url"))
    threads = [_thread_view(t, web_url, now) for t in db.threads_for(project_id, mr_iid)]
    threads.sort(key=lambda t: (not t["open"], t["created_at"]))
    shown = [t for t in threads if t["author"] == author] if author else threads
    return {
        "project_id": project_id,
        "mr_iid": mr_iid,
        "title": snap.get("title") or "",
        "web_url": web_url,
        "threads": shown,
        "total": len(threads),
        "open_total": sum(1 for t in threads if t["open"]),
        "filter_author": author,
    }


def recompute(db: Database, config: Config, now: datetime | None = None) -> dict:
    """Re-derive every obligation from the event log and persist a snapshot."""
    now = now or datetime.now(UTC)
    records: list[dict] = []
    summary = {chip: 0 for chip in _CHIP_ORDER}
    for snap in db.all_snapshots():
        events = list(db.iter_events(snap["project_id"], snap["mr_iid"]))
        for o in derive_mr(events, snap, config, now):
            records.append(o.to_record())
            summary[o.chip_state] = summary.get(o.chip_state, 0) + 1
    count = db.replace_obligations(records)
    return {"obligations": count, "summary": summary}
