"""Release tracking: what each manager's people promised for a release, and how it stands.

A release is a Jira version. Its tickets are the ones whose fixVersion — or the
"External Release" field — names it. Each ticket sits in one of four stages
(``config.RELEASE_STAGES``): to do and in progress are the developer's; "verify"
means it has moved to its QA owner (the ticket's own QA Assignee field); done is
delivered. A ticket belongs to its assignee, and an assignee to the manager the
config lists them under. Everyone moves through a release on the same calendar,
so every manager's ring sits on today; its colour and arc are their people's work.

Jira is read by ``ReleaseMonitor`` on the scheduler, never while a page waits;
``release_view`` turns one snapshot into what the page draws: the timeline with
its milestones and today, and per manager (and per developer) a completion
figure, a risk figure and the colour between green and red that says it.

Risk is the outstanding work weighed against the time left before the freeze it
has to beat: tickets still to do count against feature freeze, anything not yet
with QA against code freeze. Both pressures start at zero on kick off and grow
with the square of the time gone, so a fresh release is green and one that sits
still turns red as the freezes come up. Being behind the straight line from kick
off to code freeze, and tickets that have not changed stage for a long time, add
to it.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from .config import RELEASE_MILESTONES, RELEASE_STAGES, ReleasesConfig, ReleaseVersion
from .jira import extract_keys
from .jira_client import JiraClient, JiraError

if TYPE_CHECKING:
    from .ekb_client import OrgDirectory

log = logging.getLogger("radar.releases")

# How far a ticket in each stage counts toward its release being delivered.
STAGE_WEIGHT = {"todo": 0.0, "dev": 0.35, "verify": 0.75, "done": 1.0}
STAGE_LABEL = {"todo": "To do", "dev": "In progress", "verify": "With QA", "done": "Done"}
# A ticket someone is working on (in development or with QA) that has not
# changed status for this long is "stuck". Work nobody has started is not: a
# to-do ticket sitting for months is a planning question, not a blocked one.
STUCK_DAYS = 10
IN_FLIGHT = ("dev", "verify")
SCHEMA = 2  # /releases/data payload shape; bump when fields change meaning or go away


def is_stuck(t: Ticket, today: date) -> bool:
    return bool(t.stage in IN_FLIGHT and t.since and (today - t.since).days >= STUCK_DAYS)
NO_MANAGER = "Not mapped"
NO_ASSIGNEE = "Unassigned"

_CATEGORY_STAGE = {"new": "todo", "indeterminate": "dev", "done": "done"}


@dataclass(frozen=True)
class Ticket:
    key: str
    summary: str
    issue_type: str
    status: str
    stage: str
    assignee: str
    qa_owner: str
    team: str
    since: date | None  # when it last changed status category
    parent_key: str = ""
    parent_summary: str = ""
    priority: str = ""
    # epics only: "signed" (past P&E alignment), "uploaded" (a PRD file is on
    # the epic, not signed off yet) or "missing"; and the PRD files found
    prd: str = ""
    prd_files: tuple[str, ...] = ()
    owner: str = ""        # Jira's Owner and Engineering Contact: who works on it
    eng_contact: str = ""  # when the assignee is not an engineer (see worker_of)


@dataclass(frozen=True)
class ReleaseData:
    """One tracked version as last read from Jira."""

    name: str
    version_id: str = ""
    start: date | None = None  # Jira's start date: kick off unless the config says otherwise
    release: date | None = None
    released: bool = False
    tickets: tuple[Ticket, ...] = ()
    error: str = ""
    # The release page's "Phases" list, as (label, from, to); and the
    # milestones read from it (kick_off ... release).
    phases: tuple[tuple[str, date | None, date | None], ...] = ()
    phase_dates: dict = field(default_factory=dict)
    phases_error: str = ""


@dataclass(frozen=True)
class ReleasesSnapshot:
    releases: tuple[ReleaseData, ...] = ()
    checked_at: datetime | None = None
    error: str = ""
    # person (casefolded name or email) -> manager, from EKB's org chart
    org: dict = field(default_factory=dict)
    # person (casefolded name or email) -> role on the chart: dev, sdet, manager, other
    roles: dict = field(default_factory=dict)
    org_error: str = ""
    org_as_of: str = ""


def _date(value: object) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _person(value: object) -> str:
    """A user-picker value — one user or a list of them — as a display name."""
    if isinstance(value, list):
        names = [_person(v) for v in value]
        return ", ".join(n for n in names if n)
    if isinstance(value, dict):
        return str(value.get("displayName") or value.get("name") or "").strip()
    return ""


def _named(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("title") or value.get("value") or "").strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def stage_of(status: str, category_key: str, stages: dict[str, tuple[str, ...]]) -> str:
    folded = status.casefold()
    for stage in RELEASE_STAGES:
        if any(folded == s.casefold() for s in stages.get(stage, ())):
            return stage
    return _CATEGORY_STAGE.get(category_key, "todo")


def issue_fields(cfg: ReleasesConfig) -> list[str]:
    return [
        "summary", "issuetype", "status", "assignee", "parent", "priority",
        "statuscategorychangedate", "attachment", cfg.qa_field, cfg.team_field,
        cfg.owner_field, cfg.engineering_contact_field,
    ]


def ticket_from_issue(issue: dict, cfg: ReleasesConfig) -> Ticket:
    f = issue.get("fields") or {}
    status = f.get("status") or {}
    parent = f.get("parent") or {}
    pf = parent.get("fields") or {}
    issue_type = _named(f.get("issuetype"))
    status_name = _named(status)
    stage = stage_of(status_name, str((status.get("statusCategory") or {}).get("key", "")),
                     cfg.stages)
    prd, prd_files = "", ()
    if issue_type.casefold() == "epic":
        prd, prd_files = prd_state(cfg, status_name, stage, f.get("attachment") or [])
    return Ticket(
        key=str(issue.get("key", "")),
        summary=str(f.get("summary") or ""),
        issue_type=issue_type,
        status=status_name,
        stage=stage,
        assignee=_person(f.get("assignee")),
        qa_owner=_person(f.get(cfg.qa_field)),
        team=_named(f.get(cfg.team_field)),
        since=_date(f.get("statuscategorychangedate")),
        parent_key=str(parent.get("key") or ""),
        parent_summary=str(pf.get("summary") or ""),
        priority=_named(f.get("priority")),
        prd=prd,
        prd_files=prd_files,
        owner=_person(f.get(cfg.owner_field)),
        eng_contact=_person(f.get(cfg.engineering_contact_field)),
    )


def prd_state(cfg: ReleasesConfig, status: str, stage: str,
              attachments: list) -> tuple[str, tuple[str, ...]]:
    """An epic's PRD: signed off once the epic is past Product & Engineering
    Alignment (a ``prd_signed_statuses`` status, or any work begun), else
    uploaded when a file named like a PRD is on it, else missing."""
    pattern = re.compile(cfg.prd_pattern)
    files = tuple(sorted({str(a.get("filename") or "") for a in attachments
                          if isinstance(a, dict) and pattern.search(str(a.get("filename") or ""))}))
    signed = {x.casefold() for x in cfg.prd_signed_statuses}
    if status.casefold() in signed or stage in ("dev", "verify", "done"):
        return "signed", files
    return ("uploaded" if files else "missing"), files


def _adf_text_and_dates(node: dict) -> tuple[str, list[date]]:
    text: list[str] = []
    dates: list[date] = []

    def walk(n: object) -> None:
        if isinstance(n, dict):
            if n.get("type") == "text":
                text.append(str(n.get("text") or ""))
            elif n.get("type") == "date":
                try:
                    ms = int((n.get("attrs") or {}).get("timestamp"))
                    dates.append(datetime.fromtimestamp(ms / 1000, UTC).date())
                except (TypeError, ValueError):
                    pass
            for c in n.get("content") or []:
                walk(c)

    walk(node)
    return "".join(text), dates


def parse_phases(content: list[dict]) -> list[tuple[str, date | None, date | None]]:
    """The Phases list — "feature freeze: <date>", "development: <date> - <date>"
    — as (label, from, to). Lines with no date or no "label:" are skipped."""
    out: list[tuple[str, date | None, date | None]] = []

    def line(n: dict) -> None:
        text, dates = _adf_text_and_dates(n)
        if ":" not in text or not dates:
            return
        label = text.split(":", 1)[0].strip()
        if label:
            out.append((label, dates[0], dates[-1]))

    def walk(nodes: list) -> None:
        for n in nodes:
            if not isinstance(n, dict):
                continue
            kind = n.get("type")
            if kind in ("orderedList", "bulletList"):
                walk(n.get("content") or [])
            elif kind in ("listItem", "paragraph", "heading"):
                line(n)

    walk(content)
    return out


def phase_milestones(phases: list[tuple[str, date | None, date | None]]) -> dict[str, date]:
    """Which phase is which milestone, by its label."""
    found: dict[str, date] = {}
    for label, start, _end in phases:
        low = " ".join(label.casefold().replace("-", " ").split())
        if ("kick" in low and "off" in low) or low == "kickoff":
            found["kick_off"] = start
        elif low == "development" or low.startswith("development "):
            found.setdefault("dev_start", start)
        elif "ready for development" in low:
            found.setdefault("ready", start)
        elif "feature freeze" in low:
            found["feature_freeze"] = start
        elif "code freeze" in low:
            found["code_freeze"] = start
        elif "internal release" in low:
            found["internal_release"] = start
        elif low in ("release", "ga", "general availability", "external release",
                     "release to market"):
            found["release"] = start
    if "kick_off" not in found:
        ko = found.get("dev_start") or found.get("ready")
        if ko:
            found["kick_off"] = ko
    found.pop("dev_start", None)
    found.pop("ready", None)
    return found


def release_jql(cfg: ReleasesConfig, version_id: str) -> str:
    cf = cfg.external_release_field.removeprefix("customfield_")
    return (
        f'project = "{cfg.project}" AND (fixVersion = {version_id} OR cf[{cf}] = {version_id}) '
        "ORDER BY key"
    )


def fetch_release(client: JiraClient, cfg: ReleasesConfig, wanted: ReleaseVersion,
                  versions: dict[str, dict]) -> ReleaseData:
    v = versions.get(wanted.name)
    if v is None:
        return ReleaseData(
            name=wanted.name,
            error=f"Jira project {cfg.project} has no version named {wanted.name!r}",
        )
    vid = str(v.get("id"))
    issues = client.search_all(release_jql(cfg, vid), issue_fields(cfg))
    phases: list = []
    phases_error = ""
    try:
        phases = parse_phases(client.version_phases(str(v.get("projectId") or ""), wanted.name))
    except JiraError as exc:  # an experimental API: the dates fall back, the page says why
        phases_error = str(exc)
        log.warning("releases %s: phases: %s", wanted.name, exc)
    return ReleaseData(
        name=wanted.name,
        version_id=vid,
        start=_date(v.get("startDate")),
        release=_date(v.get("releaseDate")),
        released=bool(v.get("released")),
        tickets=tuple(ticket_from_issue(i, cfg) for i in issues),
        phases=tuple(phases),
        phase_dates=phase_milestones(phases),
        phases_error=phases_error,
    )


def tracked_versions(cfg: ReleasesConfig, listed: list[dict], today: date) -> list[ReleaseVersion]:
    """The releases to show: every version the config pins, and — with ``auto``
    — every unreleased, unarchived version whose name matches the pattern and
    whose release date has not long passed, nearest first, up to
    ``max_releases``. A release added in Jira appears on the next refresh."""
    pinned = {v.name: v for v in cfg.versions}
    by_name = {str(v.get("name")): v for v in listed}
    picked: dict[str, ReleaseVersion] = {n: v for n, v in pinned.items()}
    if cfg.auto:
        pattern = re.compile(cfg.version_pattern)
        candidates = []
        for v in listed:
            name = str(v.get("name") or "")
            if name in picked or v.get("released") or v.get("archived"):
                continue
            if not pattern.search(name):
                continue
            rd = _date(v.get("releaseDate"))
            if rd is not None and (today - rd).days > 7:
                continue  # long past and still not marked released: not a live release
            candidates.append((rd or date.max, name))
        room = max(0, cfg.max_releases - len(picked))
        for _, name in sorted(candidates)[:room]:
            picked[name] = ReleaseVersion(name=name)

    def when(name: str) -> date:
        return _date((by_name.get(name) or {}).get("releaseDate")) or date.max

    return sorted(picked.values(), key=lambda v: (when(v.name), v.name))


class ReleaseMonitor:
    """The tracked releases as last read from Jira — and the org chart from EKB —
    refreshed in the background."""

    def __init__(self, cfg: ReleasesConfig, client: JiraClient, org: OrgDirectory | None = None):
        self._cfg = cfg
        self._client = client
        self._org = org
        self._lock = threading.Lock()
        # One pass at a time: the scheduler's and the page's refresh button.
        self._run_lock = threading.Lock()
        self._started = 0.0   # monotonic time the latest pass began
        self._finished = float("-inf")  # ... and ended
        self._snap = ReleasesSnapshot()

    @property
    def org_directory(self) -> OrgDirectory | None:
        return self._org

    def refresh(self) -> None:
        """One pass. Never raises; a version Jira cannot answer keeps what was
        last read for it, marked with the error."""
        with self._run_lock:
            try:
                self._refresh()
            finally:
                self._finished = time.monotonic()

    # A click right after a pass gets that pass; a click waits this long at most.
    REFRESH_COOLDOWN = 10.0
    REFRESH_WAIT = 120.0

    def refresh_now(self, asked: float | None = None) -> bool:
        """The page's refresh button: a pass that starts after the click. If one
        is under way, wait for it and run another (it may have read Jira before
        the edit being looked for); if a pass began after the click while we
        waited, that one will do, so many clicks cost one pass. A pass that
        ended moments ago will do too, so repeated clicks cannot hammer Jira.
        False if Jira was too slow to wait for: the page shows what it has."""
        asked = time.monotonic() if asked is None else asked
        if not self._run_lock.acquire(timeout=self.REFRESH_WAIT):
            return False
        try:
            if self._started > asked or 0 <= asked - self._finished < self.REFRESH_COOLDOWN:
                return True
            try:
                self._refresh()
            finally:
                self._finished = time.monotonic()
            return True
        finally:
            self._run_lock.release()

    def _refresh(self) -> None:
        self._started = time.monotonic()
        previous = {r.name: r for r in self.snapshot().releases}
        org, roles, org_error, org_as_of = {}, {}, "", ""
        if self._org is not None:
            try:
                org = self._org.managers()
                roles = org_roles(self._org.people())
                org_error, org_as_of = self._org.error, self._org.as_of
            except Exception as exc:  # noqa: BLE001 - a bad EKB answer must not stop Jira
                log.warning("releases: org chart: %r", exc)
                org, org_error = {}, f"EKB's org chart could not be read: {exc}"
        try:
            listed = self._client.project_versions(self._cfg.project)
            versions = {str(v.get("name")): v for v in listed}
        except JiraError as exc:
            log.warning("releases: %s", exc)
            with self._lock:
                self._snap = replace(self._snap, error=str(exc), org=org or self._snap.org,
                                     roles=roles or self._snap.roles, org_error=org_error)
            return
        out: list[ReleaseData] = []
        for wanted in tracked_versions(self._cfg, listed, date.today()):
            try:
                out.append(fetch_release(self._client, self._cfg, wanted, versions))
            except JiraError as exc:
                log.warning("releases %s: %s", wanted.name, exc)
                old = previous.get(wanted.name)
                out.append(
                    ReleaseData(name=wanted.name, error=str(exc)) if old is None
                    else replace(old, error=str(exc))
                )
            except Exception as exc:  # a bad pass must not take the scheduler down
                log.exception("releases %s failed", wanted.name)
                out.append(ReleaseData(name=wanted.name, error=repr(exc)))
        with self._lock:
            self._snap = ReleasesSnapshot(releases=tuple(out), checked_at=datetime.now(UTC),
                                          org=org, roles=roles, org_error=org_error,
                                          org_as_of=org_as_of)

    def snapshot(self) -> ReleasesSnapshot:
        with self._lock:
            return self._snap

    @property
    def has_org(self) -> bool:
        return self._org is not None


# --------------------------------------------------------------- the picture


def _frac(today: date, start: date | None, end: date | None) -> float:
    """How far ``today`` is from ``start`` to ``end``, clamped to 0..1."""
    if start is None or end is None:
        return 0.0
    span = (end - start).days
    if span <= 0:
        return 1.0 if today >= end else 0.0
    return min(1.0, max(0.0, (today - start).days / span))


def initials(name: str) -> str:
    words = [w for w in name.replace("-", " ").split() if w[:1].isalnum()]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[-1][0]).upper()


def risk_colour(risk: float) -> str:
    """Green (no risk) through amber to red (all risk)."""
    hue = round(135 * (1 - max(0.0, min(1.0, risk))))
    return f"hsl({hue}, 72%, 50%)"


@dataclass
class _Tally:
    counts: Counter = field(default_factory=Counter)
    stuck: int = 0
    no_mr: int = 0

    def add(self, t: Ticket, today: date, has_mr: bool) -> None:
        self.counts[t.stage] += 1
        if is_stuck(t, today):
            self.stuck += 1
        if t.stage == "dev" and not has_mr:
            self.no_mr += 1

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def health(tally: _Tally, today: date, dates: dict[str, date | None]) -> dict:
    """Completion, risk and colour for one group of tickets."""
    total = tally.total
    stats = {s: tally.counts.get(s, 0) for s in RELEASE_STAGES}
    if total == 0:
        return {"stats": stats, "total": 0, "completion": 0.0, "risk": 0.0,
                "colour": "hsl(220, 10%, 55%)", "stuck": 0, "no_mr": 0, "reasons": []}
    share = {s: stats[s] / total for s in RELEASE_STAGES}
    completion = sum(STAGE_WEIGHT[s] * share[s] for s in RELEASE_STAGES)
    ko = dates.get("kick_off")
    ff = dates.get("feature_freeze") or dates.get("code_freeze") or dates.get("release")
    cf = dates.get("code_freeze") or dates.get("release")
    p_ff = _frac(today, ko, ff) ** 2
    p_cf = _frac(today, ko, cf) ** 2
    expected = _frac(today, ko, cf)
    behind = max(0.0, expected - completion)
    open_share = 1 - share["done"]
    stuck_share = tally.stuck / max(1, stats["dev"] + stats["verify"])
    parts = {
        "to do near feature freeze": share["todo"] * p_ff * 1.6,
        "not with QA near code freeze": (share["todo"] + share["dev"]) * p_cf * 1.3,
        "behind schedule": behind * 0.8,
        "stuck tickets": stuck_share * 0.25 * min(1.0, open_share * 2),
    }
    risk = min(1.0, max(parts["to do near feature freeze"], parts["not with QA near code freeze"])
               + parts["behind schedule"] + parts["stuck tickets"])
    reasons = [k for k, v in sorted(parts.items(), key=lambda kv: -kv[1]) if v >= 0.08]
    return {
        "stats": stats,
        "total": total,
        "completion": round(completion, 3),
        "expected": round(expected, 3),
        "risk": round(risk, 3),
        "colour": risk_colour(risk),
        "stuck": tally.stuck,
        "no_mr": tally.no_mr,
        "reasons": reasons,
    }


def mr_index(rows: list[dict], project_keys: tuple[str, ...] = ()) -> dict[str, list[dict]]:
    """Jira key -> the merge requests that name it (title, branch or description)."""
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        keys = extract_keys([r.get("title"), r.get("source_branch"), r.get("description")],
                            project_keys or None)
        for k in keys:
            out[k].append({
                "iid": r.get("mr_iid"),
                "title": r.get("title") or "",
                "state": r.get("state") or "opened",
                "draft": bool(r.get("draft")),
                "url": r.get("web_url") or "",
            })
    return dict(out)


def milestone_dates(wanted: ReleaseVersion, data: ReleaseData) -> dict[str, date | None]:
    """A date entered in the config wins; then the release page's Phases; then,
    for kick off and release, the Jira version's own start and release dates."""
    ph = data.phase_dates or {}
    return {
        "kick_off": wanted.kick_off or ph.get("kick_off") or data.start,
        "feature_freeze": wanted.feature_freeze or ph.get("feature_freeze"),
        "code_freeze": wanted.code_freeze or ph.get("code_freeze"),
        "internal_release": wanted.internal_release or ph.get("internal_release"),
        "release": wanted.release or ph.get("release") or data.release,
    }


def org_roles(people) -> dict[str, str]:
    """casefolded name and email -> the person's role on the org chart.

    EKB calls anyone with reports a "manager", directors and vice presidents
    included. Here only a manager with a developer or SDET reporting to them
    stays "manager" (an engineering manager); the rest become "director", who
    is not taken for the engineer on a ticket."""
    people = list(people)
    leads: set[str] = set()
    for p in people:
        if p.get("role") in ("dev", "sdet"):
            leads |= {str(p.get("manager") or "").casefold(),
                      str(p.get("manager_email") or "").casefold()} - {""}
    out: dict[str, str] = {}
    for p in people:
        name, email = str(p.get("name") or "").casefold(), str(p.get("email") or "")
        role = str(p.get("role") or "")
        if role == "manager" and not ({name, email} & leads):
            role = "director"
        for key in {name, email} - {""}:
            out[key] = role
    return out


ENGINEERING_ROLES = frozenset({"dev", "sdet", "manager"})


def worker_of(t: Ticket, manager_of, roles: dict[str, str],
              listed: frozenset[str] = frozenset()) -> str:
    """Whose ring and lane a ticket goes in.

    The assignee, when the org chart has them under an engineering manager. An
    epic is often assigned to an executive or a product manager, though, with
    the engineering people in its Owner and Engineering Contact fields: then
    the first of those who is an engineer on the chart, the engineer before
    their manager. Without such a person, still the assignee. Someone the
    config's ``managers`` lists (``listed``, casefolded) counts as an engineer
    whatever the chart says: that list is the override."""
    def engineer(person: str) -> bool:
        if not person or not manager_of(person):
            return False
        key = person.casefold()
        return not roles or key in listed or roles.get(key, "") in ENGINEERING_ROLES

    if engineer(t.assignee):
        return t.assignee
    picks = [p for p in (t.owner, t.eng_contact) if engineer(p)]
    picks.sort(key=lambda p: roles.get(p.casefold()) == "manager")  # stable: Owner first
    return picks[0] if picks else t.assignee


def _ticket_view(t: Ticket, today: date, mrs: list[dict], browse: str,
                 worker: str = "") -> dict:
    return {
        "key": t.key,
        "summary": t.summary,
        "type": t.issue_type,
        "status": t.status,
        "stage": t.stage,
        "assignee": t.assignee or NO_ASSIGNEE,
        # who it is filed under, when that is not the assignee (Owner / Engineering Contact)
        "worker": worker if worker and worker != t.assignee else "",
        "owner": t.owner,
        "eng_contact": t.eng_contact,
        "qa": t.qa_owner,
        "days": (today - t.since).days if t.since else None,
        "stuck": is_stuck(t, today),
        "parent": t.parent_key,
        "parent_summary": t.parent_summary,
        "priority": t.priority,
        "url": f"{browse}/browse/{t.key}" if browse else "",
        "mrs": mrs,
        "prd": t.prd,
        "prd_files": list(t.prd_files),
    }


PRD_ORDER = {"missing": 0, "uploaded": 1, "signed": 2}


def mark_current(views: list[dict]) -> list[dict]:
    """Flag the one release radar treats as current (and opens first): the nearest
    feature release whose kick-off-to-release window contains today, else the
    nearest one in its window, else the nearest tracked release."""
    pick = (next((v for v in views if v["in_window"] and v["kind"] == "ga"), None)
            or next((v for v in views if v["in_window"]), None)
            or (views[0] if views else None))
    for v in views:
        v["current"] = v is pick
    return views


def _epic_view(t: Ticket, browse: str) -> dict:
    return {"key": t.key, "summary": t.summary, "status": t.status, "prd": t.prd,
            "files": list(t.prd_files), "url": f"{browse}/browse/{t.key}" if browse else ""}


def _prd_counts(epics: list[dict]) -> dict:
    return {k: sum(1 for e in epics if e["prd"] == k) for k in PRD_ORDER}


def release_view(
    cfg: ReleasesConfig,
    wanted: ReleaseVersion,
    data: ReleaseData,
    today: date,
    mrs_by_key: dict[str, list[dict]] | None = None,
    browse: str = "",
    org: dict[str, str] | None = None,
    roles: dict[str, str] | None = None,
) -> dict:
    """Everything the Releases page draws for one version, as plain JSON.

    A ticket belongs to its assignee (or, when the assignee is no engineer, to
    its Owner or Engineering Contact: see ``worker_of``), and that person to
    their manager: the config's ``managers`` list first (an override), then
    EKB's org chart. A manager with tickets of their own keeps them in their
    own ring."""
    mrs_by_key = mrs_by_key or {}
    dates = milestone_dates(wanted, data)
    start = dates["kick_off"]
    end = dates["release"] or max((d for d in dates.values() if d), default=None)

    def pos(d: date | None) -> float | None:
        if d is None or start is None or end is None or end <= start:
            return None
        return round((d - start).days / (end - start).days, 4)

    milestones = [
        {"key": k, "label": label, "short": short,
         "date": dates[k].isoformat() if dates[k] else None, "pos": pos(dates[k]),
         "passed": bool(dates[k] and today >= dates[k])}
        for k, label, short in RELEASE_MILESTONES
    ]
    # Every manager's ring sits on today: the release is one calendar for
    # everybody. What differs is the state of their people's tickets, which
    # is the ring's colour and arc.
    org = org or {}
    roles = roles or {}
    by_member = {m.casefold(): mg.name for mg in cfg.managers for m in mg.members}

    def manager_of(person: str) -> str:
        key = person.casefold()
        return by_member.get(key) or org.get(key, "")

    listed = frozenset(by_member)
    worker = {t.key: worker_of(t, manager_of, roles, listed) for t in data.tickets}
    assignees = {w for w in worker.values() if w}

    # People who manage someone else on this release lead their own ring.
    leads = {manager_of(a).casefold() for a in assignees if manager_of(a)}
    leads |= {mg.name.casefold() for mg in cfg.managers}

    def group_of(t: Ticket) -> str:
        who = worker[t.key]
        if not who:
            return NO_MANAGER
        if who.casefold() in leads:
            return who
        return manager_of(who) or NO_MANAGER

    groups: dict[str, dict[str, list[Ticket]]] = defaultdict(lambda: defaultdict(list))
    for t in data.tickets:
        groups[group_of(t)][worker[t.key] or NO_ASSIGNEE].append(t)

    known = bool(org or cfg.managers)
    order = sorted((g for g in groups if g != NO_MANAGER),
                   key=lambda g: (-sum(len(v) for v in groups[g].values()), g)) if known else []
    if known and NO_MANAGER in groups:
        order.append(NO_MANAGER)

    # Who has tickets here but no manager anyone knows of.
    unmapped = Counter()
    team_of: dict[str, str] = {}
    for t in data.tickets:
        who = worker[t.key]
        if who and who.casefold() not in leads and not manager_of(who):
            unmapped[who] += 1
            team_of.setdefault(who, t.team)
    unmapped_people = [{"name": n, "tickets": c, "team": team_of.get(n, "")}
                       for n, c in sorted(unmapped.items(), key=lambda kv: (-kv[1], kv[0]))]

    # A person's epics: those they own, and those their tickets roll up to.
    epics_by_key = {t.key: t for t in data.tickets if t.prd}

    def epics_of(tickets: list[Ticket]) -> list[dict]:
        keys = {t.key for t in tickets if t.prd} | {t.parent_key for t in tickets
                                                     if t.parent_key in epics_by_key}
        return sorted((_epic_view(epics_by_key[k], browse) for k in keys),
                      key=lambda e: (PRD_ORDER[e["prd"]], e["key"]))

    managers_out = []
    for name in order:
        devs = groups.get(name, {})
        m_tally = _Tally()
        devs_out = []
        m_epics: dict[str, dict] = {}
        for dev, tickets in sorted(devs.items(), key=lambda kv: (kv[0] == NO_ASSIGNEE, kv[0])):
            d_tally = _Tally()
            d_epics = epics_of(tickets)
            m_epics.update({e["key"]: e for e in d_epics})
            for t in tickets:
                has_mr = bool(mrs_by_key.get(t.key))
                d_tally.add(t, today, has_mr)
                m_tally.add(t, today, has_mr)
            h = health(d_tally, today, dates)
            devs_out.append({
                "name": dev, "initials": "?" if dev == NO_ASSIGNEE else initials(dev), **h,
                "epics": d_epics, "prd": _prd_counts(d_epics),
                "tickets": [_ticket_view(t, today, mrs_by_key.get(t.key, []), browse,
                                         worker[t.key])
                            for t in sorted(tickets, key=lambda t: (RELEASE_STAGES.index(t.stage),
                                                                    t.parent_key, t.key))],
            })
        devs_out.sort(key=lambda d: (d["name"] == NO_ASSIGNEE, -d["risk"], d["name"]))
        h = health(m_tally, today, dates)
        managers_out.append({
            "name": name, "initials": initials(name) if name != NO_MANAGER else "?",
            "unmapped": name == NO_MANAGER, **h,
            "devs": devs_out,
            "prd": _prd_counts(list(m_epics.values())),
        })

    qa: dict[str, list[Ticket]] = defaultdict(list)
    for t in data.tickets:
        if t.stage == "verify":
            qa[t.qa_owner or "QA owner not set"].append(t)
    qa_out = [
        {"name": n, "initials": initials(n) if n != "QA owner not set" else "?",
         "count": len(ts),
         "oldest": max(((today - t.since).days for t in ts if t.since), default=None),
         "tickets": [_ticket_view(t, today, mrs_by_key.get(t.key, []), browse, worker[t.key])
                    for t in ts]}
        for n, ts in sorted(qa.items(), key=lambda kv: (kv[0] == "QA owner not set", -len(kv[1])))
    ]

    overall = _Tally()
    for t in data.tickets:
        overall.add(t, today, bool(mrs_by_key.get(t.key)))
    upcoming = next(((m["label"], (dates[m["key"]] - today).days) for m in milestones
                     if dates[m["key"]] and dates[m["key"]] >= today), None)
    window_from, window_to = dates.get("kick_off"), dates.get("release")
    return {
        "name": wanted.name,
        # x.y.0 is a feature (GA) release; x.y.z with z > 0 a maintenance one
        "kind": "maintenance" if wanted.name.rsplit(".", 1)[-1] not in ("0", "") else "ga",
        "in_window": bool(window_from and window_to and window_from <= today <= window_to),
        "current": False,  # set by current_release() across all tracked releases
        "version_id": data.version_id,
        "error": data.error,
        "released": data.released,
        "today": today.isoformat(),
        "today_pos": pos(today),
        "milestones": milestones,
        "missing_milestones": [m["label"] for m in milestones if m["date"] is None],
        "phases": [{"label": lb, "from": a.isoformat() if a else None,
                    "to": b.isoformat() if b else None} for lb, a, b in data.phases],
        "phases_error": data.phases_error,
        "unmapped_people": unmapped_people,
        "overall": health(overall, today, dates),
        "next": {"label": upcoming[0], "days": upcoming[1]} if upcoming else None,
        "managers": managers_out,
        "prd": _prd_counts([_epic_view(t, browse) for t in epics_by_key.values()]),
        "qa": qa_out,
        "jira_url": (f"{browse}/projects/{cfg.project}/versions/{data.version_id}"
                     "/tab/release-report-all-issues") if browse and data.version_id else "",
    }
