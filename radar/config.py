"""Configuration loading and validation.

Parses config.yaml into typed, validated objects with actionable error
messages. Secrets are never read from here — GitLab credentials come from the
GITLAB_URL and GITLAB_TOKEN environment variables (see gitlab_client).
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from urllib.parse import quote, unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .business_time import WorkCalendar, parse_hhmm, parse_weekday
from .skillcontext import (
    Input,
    SkillContextError,
    SourceSpec,
    parse_inputs,
    parse_source,
)


class ConfigError(Exception):
    """Raised when config.yaml is missing, malformed, or invalid."""


# How many lines of a broken build's console log go inline in the analysis
# bundle. Lives here, where the config default is, and is imported by the module
# that uses it: the two were separate numbers once, and lowering one left the
# documentation describing a value no unset config ever got.
DEFAULT_LOG_TAIL_LINES = 120


# The credential variables radar reads for itself. Named here once: they are
# stripped from every skill's environment (see ``commands._ENV_DENYLIST``) and
# refused in a skill's own ``env:`` block, so neither path can hand a skill
# radar's GitLab PAT or Jira login.
SECRET_ENV_NAMES = frozenset(
    {
        "GITLAB_TOKEN",
        "GITLAB_URL",
        "JIRA_BASE_URL",
        "JIRA_EMAIL",
        "JIRA_API_TOKEN",
        "JENKINS_USER",
        "JENKINS_TOKEN",
        "EKB_MCP_TOKEN",
        "RADAR_OIDC_CLIENT_SECRET",
        "OAUTH2_PROXY_CLIENT_SECRET",
        "OAUTH2_PROXY_COOKIE_SECRET",
        "RADAR_SERVICE_TOKENS",
    }
)


@dataclass(frozen=True)
class GitLabSettings:
    projects: list[str]
    poll_interval_minutes: int


@dataclass(frozen=True)
class CalendarConfig:
    calendar: WorkCalendar
    default_timezone: str
    reviewer_timezones: dict[str, str] = field(default_factory=dict)

    def tz_for(self, reviewer: str | None) -> ZoneInfo:
        """Timezone for a reviewer, falling back to the default."""
        name = self.reviewer_timezones.get(reviewer or "", self.default_timezone)
        return ZoneInfo(name)


@dataclass(frozen=True)
class SLAMatch:
    target_branch: str | None = None
    labels: tuple[str, ...] = ()

    @property
    def is_default(self) -> bool:
        return self.target_branch is None and not self.labels


@dataclass(frozen=True)
class SLARule:
    """Budgets for one class of merge request.

    ``assignment_business_hours`` is the budget for getting *any* reviewer onto
    an MR that has none. It is optional, and None means radar does not track
    unassigned MRs at all — the check is off until a config asks for it.
    """

    match: SLAMatch
    first_response_business_hours: float
    approval_business_hours: float
    assignment_business_hours: float | None = None


@dataclass(frozen=True)
class WaiveConfig:
    draft: bool = True
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class RelatedSource:
    """Another repository a skill may consult besides its own source, when needed.

    A backend change can break the UI that calls it, and a shared model lives in
    a third repository; reading only the merge request's own tree misses both.
    Each one is named, so the command can reach it as ``{source_<name>}`` (for
    ``--add-dir``, say), and said *why* it matters, because an agent given
    access to a directory with no reason to open it will not.

    ``ref`` pins it to a branch for the run — a template over the merge
    request's fields, so ``{target_branch}`` reads the UI at the release the
    change is going into rather than at whatever the checkout is sitting on.
    Empty means the directory as it is.
    """

    name: str
    path: str  # absolute, expanded at load
    about: str = ""
    ref: str = ""
    remote: str = "origin"  # where a pinned ref is fetched from

    @property
    def placeholder(self) -> str:
        return f"source_{self.name}"


# What a command template can name, filled per job (see commands.build_argv).
# Here rather than in `commands` so the config can refuse a related source that
# would shadow one of them.
PLACEHOLDER_KEYS = (
    "web_url",
    "mr_iid",
    "project_id",
    "source_branch",
    "target_branch",
    "title",
    "author",
    "jira_keys",       # space-separated, e.g. "PROJ-1 PROJ-2"
    "jira_keys_csv",   # comma-separated, e.g. "PROJ-1,PROJ-2"
    "head_sha",        # the MR's head commit, as of the last poll
    "source_root",     # the checkout for this job (see skillcontext / worktree)
    # Filled for the skill `jenkins.analysis.skill` names, instead of the MR
    # fields above. A skill only ever sees one set; the other substitutes to
    # empty, which is what an absent placeholder has always done.
    "jenkins_job",
    "build_number",
    "build_url",
)


@dataclass(frozen=True)
class Gateway:
    """Where a skill's model calls go, and the Claude config that signs them.

    Set once, under the top-level ``gateway:``, and held by radar rather than by
    whatever settings file the child happens to find. That distinction is the
    reason this exists: Claude Code merges the ``env`` block of a project's
    ``.claude/settings.json`` over both its user settings and the environment it
    was started with, so a skill run inside a merge request's checkout goes to
    whichever gateway *that repository* names — carrying the token from
    ``config_dir`` with it. The run fails with a 401 that reads exactly like a
    dead credential, and the token has been handed to a host nobody here chose.

    For a ``claude`` command radar therefore passes the gateway as
    ``--settings`` (the one source that outranks project and user settings) and
    loads settings from ``config_dir`` only (``--setting-sources user``); every
    command, ``claude`` or not, also gets both as environment variables.
    """

    base_url: str
    config_dir: str  # absolute, expanded at load

    @property
    def host(self) -> str:
        return urlparse(self.base_url).netloc


# The variables a gateway sets. A skill naming them in `env:` would be arguing
# with the gateway, and which one won would depend on code nobody reads.
GATEWAY_ENV_NAMES = ("ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR")

# The flags radar adds to a `claude` command to pin it to the gateway. A command
# that brings its own has said something radar would then contradict.
GATEWAY_FLAGS = ("--settings", "--setting-sources")


def is_claude_command(argv: list[str] | tuple[str, ...]) -> bool:
    """Whether argv runs the Claude Code CLI, the one command radar pins flags on."""
    if not argv:
        return False
    exe = os.path.basename(argv[0].strip("'\"")).lower()
    return exe in ("claude", "claude.exe", "claude.cmd")


@dataclass(frozen=True)
class SkillConfig:
    """One dashboard skill: an external command run for an MR, launched from a
    board button. The command is a template filled with MR context.

    ``name`` is the URL/id slug; ``button``/``label``/``icon`` drive the board
    button text, the panel heading, and the emoji. ``contexts`` names the backend
    fetches whose output is piped to the command on stdin when
    ``include_context`` is on — ``"gitlab_diff"`` (the MR diff) and/or ``"jira"``
    (the linked ticket(s)/epic) — so the skill needs no GitLab/Jira access of its
    own. ``stores_result`` persists the output so the board can re-open it later
    (used by the QA test plan).

    ``source`` and ``inputs`` are the skill's declared context bag (see
    ``skillcontext``): where this project's code is checked out, and any other
    input the skill needs. Both are resolved per job, because the source root
    varies by GitLab project. ``checkout: worktree`` gives each job its own
    detached worktree of that source at the MR's head commit (see ``worktree``);
    ``remote`` names the git remote to fetch the MR ref from.

    ``env`` is what this skill's subprocess gets on top of radar's own
    environment, and ``env_unset`` is what it must not inherit — including
    anything radar exports by default (``commands._DEFAULT_CHILD_ENV``).
    Credentials are refused in both: radar's own are stripped, and config files
    are not where secrets go.
    """

    name: str = ""
    label: str = ""  # panel heading / long name
    button: str = ""  # short board-button text
    icon: str = "▶"
    enabled: bool = False
    command: str = ""
    working_dir: str | None = None
    timeout_seconds: int = 600
    # What happens when that budget runs out. Rather than killing the run on the
    # stroke of the deadline, radar holds it — still alive, still spending — for
    # this long, says on the panel that it is out of time, and takes an answer:
    # more time, or stop. Nobody answers and it fails exactly as it used to, a
    # few minutes later. 0 turns the hold off and the deadline is the deadline.
    #
    # It exists because the cost of the two mistakes is not symmetrical. A run
    # killed at forty-three minutes takes everything it had done with it, and
    # the only way back is to pay for all of it again; a run held for five more
    # is five minutes of one model's time. See `commands.CommandRunner._execute`.
    timeout_grace_seconds: int = 300
    include_context: bool = False
    contexts: tuple[str, ...] = ()  # subset of {"gitlab_diff", "jira"}
    stores_result: bool = False
    source: SourceSpec | None = None
    inputs: tuple[Input, ...] = ()
    checkout: str = "none"  # "none" | "worktree"
    remote: str = "origin"
    # Other repositories to take into account, in the order declared — see
    # RelatedSource. Each is a `{source_<name>}` placeholder and a line in the
    # "## Related sources" section of the skill's STDIN.
    related_sources: tuple[RelatedSource, ...] = ()
    env: tuple[tuple[str, str], ...] = ()  # NAME -> value, exported to the child
    env_unset: tuple[str, ...] = ()  # names the child must NOT inherit
    # The top-level `gateway:` unless this skill names its own — see Gateway.
    gateway: Gateway | None = None
    # Stages of other skills' names, run in order; the steps of one stage run at
    # once. Set means this entry has no command of its own — see ``pipeline``.
    pipeline: tuple[tuple[str, ...], ...] = ()




# Backwards-compatible aliases (older names for the same shape).
CommandConfig = SkillConfig
ReviewConfig = SkillConfig


@dataclass(frozen=True)
class JiraConfig:
    """How to recognise and link the Jira issue(s) associated with an MR."""

    base_url: str | None = None  # e.g. https://yourco.atlassian.net (for browse links)
    project_keys: tuple[str, ...] = ()  # optional filter, e.g. ("PROJ", "BUG")


@dataclass(frozen=True)
class JenkinsJob:
    """One watched Jenkins job — a build or test suite shown on the CI strip."""

    name: str  # the key everything is filed under: chips, routes, saved analyses
    url: str  # absolute job page URL, no trailing slash (what a browser opens)
    # The version (release branch) this job belongs to, when `jenkins.versions`
    # is configured — the strip draws one group per version. Empty otherwise.
    version: str = ""
    # What the chip says. Defaults to `name`; inside a version group it is the
    # job's own name ("CI"), since the group already says which version.
    label: str = ""

    @property
    def chip(self) -> str:
        return self.label or self.name


@dataclass(frozen=True)
class JenkinsAnalysis:
    """Which skill the CI strip's analyse button runs, if any.

    Declared here, in the block where the pipelines are configured, rather than
    inferred from something about a skill: with a board carrying ten skills,
    which one a button runs should be a sentence you can read, not a property
    you have to know to look for.
    """

    enabled: bool = False
    skill: str = ""


@dataclass(frozen=True)
class JenkinsConfig:
    """Which Jenkins jobs the board watches, and how often to ask Jenkins."""

    jobs: tuple[JenkinsJob, ...] = ()
    analysis: JenkinsAnalysis = field(default_factory=JenkinsAnalysis)
    poll_interval_seconds: int = 60
    # An escape hatch for an internal Jenkins whose certificate chain radar
    # cannot be made to trust. It switches verification off for every Jenkins
    # call, so any host can present any certificate for these jobs — including
    # to a run carrying JENKINS_TOKEN. Trusting the CA instead (SSL_CERT_FILE,
    # see tls.py) keeps verification on and fixes every backend at once, so
    # `radar check` reports this as a warning for as long as it is set.
    verify_ssl: bool = True
    # How much of a broken build's console log is handed to an analysis skill.
    # The tail, because that is where a failure prints; big enough to hold a
    # stack trace and the test summary above it, small enough to leave an agent
    # room to think about it.
    log_tail_lines: int = DEFAULT_LOG_TAIL_LINES


@dataclass(frozen=True)
class DeslopifyConfig:
    """Which skill rewrites a finished answer into something sendable, if any.

    The same shape as ``jenkins.analysis`` and for the same reason: a button
    that appears on every finished run is a fact about the configuration, and it
    should be a sentence you can read rather than a property of a skill's name.

    The named skill is not a board skill. It never runs for a merge request or
    a build of its own — it is handed the text another run produced, on stdin,
    and its answer is filed against that run.
    """

    enabled: bool = False
    skill: str = ""
    # Where the rewritten answer is going: a merge-request comment, a chat
    # thread, an email. Named because a rewrite has no shape without it — the
    # channel decides the length, the formatting and whether a link beats a
    # paste — and because a skill told nothing has to either guess or stop and
    # ask, and there is nobody on the other end of a headless run to answer.
    #
    # Empty means radar's own default for whatever the answer was about: a
    # merge request's goes back to the merge request, a build's to the people
    # watching the build.
    destination: str = ""

    def destination_for(self, source_kind: str) -> str:
        """Where an answer about ``source_kind`` is headed, in words."""
        if self.destination:
            return self.destination
        if source_kind == "build":
            return "a chat message to the team watching this build"
        return "a comment on the merge request"


@dataclass(frozen=True)
class ModelChoice:
    """A model the board offers for the next run (see ``models:``).

    ``id`` is what the command is told to use — the name the gateway knows the
    model by — and ``label`` what the picker shows.
    """

    id: str
    label: str


@dataclass(frozen=True)
class Team:
    """A named group of GitLab usernames, used for board filters."""

    name: str
    members: tuple[str, ...]

    @property
    def member_set(self) -> frozenset[str]:
        return frozenset(self.members)


AUTH_MODES = ("none", "password", "oidc")


# The stages a release ticket moves through. TODO and DEV are the developer's;
# a ticket in VERIFY has moved to its QA owner; DONE is delivered.
RELEASE_STAGES = ("todo", "dev", "verify", "done")
RELEASE_MILESTONES = (
    ("kick_off", "Kick off", "KO"),
    ("feature_freeze", "Feature freeze", "FF"),
    ("code_freeze", "Code freeze", "CF"),
    ("internal_release", "Internal release", "IR"),
    ("release", "Release", "R"),
)
# HUB's workflow, grouped. A status not listed falls back on Jira's own status
# category (To Do / In Progress / Done), so a new status lands somewhere sane.
DEFAULT_RELEASE_STAGES: dict[str, tuple[str, ...]] = {
    "todo": ("To Do", "Open", "Ready for Development", "Reopened", "Parking Lot",
             "Requirements Gathering", "Product & Engineering Alignment", "Backlog"),
    "dev": ("In Progress", "In Development", "Code Review", "Development Done"),
    "verify": ("Needs Verification", "Requires Verification", "In QA", "E2E Acceptance"),
    "done": ("Done", "Closed", "Ready for Release", "Resolved", "Released"),
}


@dataclass(frozen=True)
class ReleaseVersion:
    """One tracked release: a Jira version by name. Its milestone dates are read
    from the Phases on the Jira release page; a date given here overrides that."""

    name: str
    kick_off: date | None = None
    feature_freeze: date | None = None
    code_freeze: date | None = None
    internal_release: date | None = None
    release: date | None = None


@dataclass(frozen=True)
class ReleaseManager:
    """A manager and the people (Jira display names) whose tickets are theirs."""

    name: str
    members: tuple[str, ...] = ()


DEFAULT_VERSION_PATTERN = r"^\d{4}\.\d+\.\d+$"
# An epic's PRD is a file uploaded to it (HUB-49051-requirements-working.pdf).
DEFAULT_PRD_PATTERN = r"(?i)(^|[^a-z])(prd|requirements?)([^a-z]|$)"
# The epic workflow is the sign-off: past Product & Engineering Alignment, the
# PRD is agreed. These statuses (and anything in progress or later) count.
DEFAULT_PRD_SIGNED = ("Ready for Development",)


@dataclass(frozen=True)
class ReleasesConfig:
    """The release-tracking page. On once a Jira project is named.

    Releases are found in Jira by themselves: every unreleased version whose
    name matches ``version_pattern``, nearest first, up to ``max_releases``.
    ``versions`` only pins one (or overrides its dates). Managers come from
    EKB's org chart (``ekb_url`` + EKB_MCP_TOKEN); ``managers`` overrides it.
    """

    project: str = ""
    poll_interval_minutes: int = 15
    external_release_field: str = "customfield_10116"
    qa_field: str = "customfield_10072"
    team_field: str = "customfield_10001"
    # Who works on a ticket when its assignee is not an engineer on the org
    # chart (an epic assigned to an executive or a product manager): the
    # Owner, then the Engineering Contact.
    owner_field: str = "customfield_10157"
    engineering_contact_field: str = "customfield_10183"
    versions: tuple[ReleaseVersion, ...] = ()
    managers: tuple[ReleaseManager, ...] = ()
    stages: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_RELEASE_STAGES)
    )
    auto: bool = True
    version_pattern: str = DEFAULT_VERSION_PATTERN
    max_releases: int = 4
    prd_pattern: str = DEFAULT_PRD_PATTERN
    prd_signed_statuses: tuple[str, ...] = DEFAULT_PRD_SIGNED
    ekb_url: str = ""
    ekb_ca_file: str = ""
    ekb_verify_ssl: bool = True
    org_refresh_hours: int = 6

    @property
    def enabled(self) -> bool:
        return bool(self.project and (self.auto or self.versions))


@dataclass(frozen=True)
class OidcConfig:
    """Sign-in through an OpenID Connect provider — the company's Auth0 tenant.

    radar is a "Regular Web Application" there: the authorization code flow
    with PKCE, the ID token checked against the tenant's keys. The client
    secret is never in this file: RADAR_OIDC_CLIENT_SECRET in the environment.
    """

    issuer: str = ""                      # e.g. https://your-tenant.auth0.com/
    client_id: str = ""
    label: str = "single sign-on"          # the button: "Sign in with ..."
    audience: str = ""                    # an API to ask a token for (rarely needed)
    redirect_uri: str = ""                # default: https://<this host>/oauth2/callback
    allowed_domains: tuple[str, ...] = ()  # e-mail domains let in; empty: any verified
    admins: tuple[str, ...] = ()          # e-mails made admins when they sign in
    auto_create: bool = True              # a first sign-in makes a member account
    password_login: bool = True           # radar's own passwords still work too


@dataclass(frozen=True)
class AuthConfig:
    """Who may open the board.

    ``none`` is one person on their own machine: no sign-in, as radar always
    was. ``password`` is a shared server: radar's own accounts, added by an
    admin (``radar users add``, then the Users page), and every page and every
    button needs a signed-in user. Settings and Users are for admins only.
    """

    mode: str = "none"
    session_days: int = 14
    # Addresses of the reverse proxy in front of radar (Caddy). Their
    # X-Forwarded-For and X-Forwarded-Proto are believed: the user's own
    # address (for sign-in limits) and https (for secure cookies).
    trusted_proxies: tuple[str, ...] = ()

    oidc: OidcConfig = field(default_factory=OidcConfig)

    @property
    def accounts(self) -> bool:
        return self.mode in ("password", "oidc")


@dataclass(frozen=True)
class Config:
    gitlab: GitLabSettings
    database_path: Path
    calendar: CalendarConfig
    slas: tuple[SLARule, ...]
    waive: WaiveConfig
    skills: tuple[SkillConfig, ...]
    jira: JiraConfig
    teams: tuple[Team, ...]
    gamification: dict  # consumed in Phase 3; carried verbatim for now
    # Defaulted: a config with no `jenkins:` block simply has no CI strip, and
    # every existing config predates the key.
    jenkins: JenkinsConfig = field(default_factory=JenkinsConfig)
    # Likewise: no `deslopify:` block means no polish button on any panel.
    deslopify: DeslopifyConfig = field(default_factory=DeslopifyConfig)
    # The models the board's picker offers. Empty means no picker: every run
    # uses whatever model its command's own settings name.
    models: tuple[ModelChoice, ...] = ()
    # The default gateway every skill inherits (see Gateway). None: each skill's
    # model calls go wherever its own settings — or its checkout's — say.
    gateway: Gateway | None = None
    # Sign-in. Absent: none, a board on one person's machine.
    auth: AuthConfig = field(default_factory=AuthConfig)
    # Release tracking. Absent: no Releases page.
    releases: ReleasesConfig = field(default_factory=ReleasesConfig)
    # The file this was read from, for the Settings page to edit and to read
    # again. None for a Config built in code.
    path: Path | None = None

    def team_by_name(self, name: str) -> Team | None:
        for team in self.teams:
            if team.name == name:
                return team
        return None

    @property
    def analysis_skill(self) -> SkillConfig | None:
        """The skill the CI strip's analyse button runs, or None if unwired.

        Resolved once, from the one place that decides it. Everything else asks
        this rather than testing a property of a skill: whether a button appears
        is a fact about the configuration, not about a skill's name or contexts.
        """
        if not self.jenkins.analysis.enabled:
            return None
        return self.skill_by_name(self.jenkins.analysis.skill)

    @property
    def deslopify_skill(self) -> SkillConfig | None:
        """The skill the panel's polish button runs, or None if unwired.

        As ``analysis_skill``: asked for rather than inferred, so nothing has to
        know that a skill called "deslopify" is special. Nothing here is.
        """
        if not self.deslopify.enabled:
            return None
        return self.skill_by_name(self.deslopify.skill)

    def skill_by_name(self, name: str) -> SkillConfig | None:
        """The skill declared under ``name``, or None if the config never names it.

        None means absent, and callers are expected to say so. An earlier version
        of this returned a disabled placeholder for ``review``/``qa`` so callers
        could dot into it unconditionally, which made a skill nobody configured
        indistinguishable from one deliberately turned off.
        """
        for skill in self.skills:
            if skill.name == name:
                return skill
        return None


# --- helpers ---------------------------------------------------------------


def _require(mapping: dict, key: str, ctx: str) -> object:
    if not isinstance(mapping, dict) or key not in mapping:
        raise ConfigError(f"{ctx}: missing required key '{key}'")
    return mapping[key]


def _validate_timezone(name: str, ctx: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"{ctx}: unknown timezone {name!r} ({exc})") from None
    return name


def _parse_calendar(raw: dict) -> CalendarConfig:
    ctx = "calendar"
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping")

    workday_names = _require(raw, "workdays", ctx)
    if not isinstance(workday_names, list) or not workday_names:
        raise ConfigError(f"{ctx}.workdays: expected a non-empty list of weekday names")
    try:
        workdays = frozenset(parse_weekday(str(d)) for d in workday_names)
    except ValueError as exc:
        raise ConfigError(f"{ctx}.workdays: {exc}") from None

    work_hours = _require(raw, "work_hours", ctx)
    if not isinstance(work_hours, dict):
        raise ConfigError(f"{ctx}.work_hours: expected a mapping with 'start' and 'end'")
    try:
        work_start = parse_hhmm(str(_require(work_hours, "start", f"{ctx}.work_hours")))
        work_end = parse_hhmm(str(_require(work_hours, "end", f"{ctx}.work_hours")))
    except ValueError as exc:
        raise ConfigError(f"{ctx}.work_hours: {exc}") from None

    try:
        calendar = WorkCalendar(workdays=workdays, work_start=work_start, work_end=work_end)
    except ValueError as exc:
        raise ConfigError(f"{ctx}: {exc}") from None

    default_tz = str(_require(raw, "default_timezone", ctx))
    _validate_timezone(default_tz, f"{ctx}.default_timezone")

    reviewer_tz_raw = raw.get("reviewer_timezones") or {}
    if not isinstance(reviewer_tz_raw, dict):
        raise ConfigError(f"{ctx}.reviewer_timezones: expected a mapping")
    reviewer_timezones: dict[str, str] = {}
    for user, tz_name in reviewer_tz_raw.items():
        tz_name = str(tz_name)
        _validate_timezone(tz_name, f"{ctx}.reviewer_timezones.{user}")
        reviewer_timezones[str(user)] = tz_name

    return CalendarConfig(
        calendar=calendar,
        default_timezone=default_tz,
        reviewer_timezones=reviewer_timezones,
    )


def _business_hours(value: object, ctx: str) -> float:
    """One SLA budget, in business hours.

    Booleans are refused rather than accepted as 1/0: YAML reads a bare `false`
    as a bool, and the obvious-looking way to switch a budget off would
    otherwise land as a zero-hour budget — the harshest setting there is, and
    silently. Off is expressed by omitting the key, which only the optional
    budgets allow.
    """
    if isinstance(value, bool):
        raise ConfigError(
            f"{ctx}: business-hours values must be numbers, not {str(value).lower()}. "
            "To switch a budget off, leave its key out entirely."
        )
    try:
        hours = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{ctx}: business-hours values must be numbers ({exc})") from None
    if hours < 0:
        raise ConfigError(f"{ctx}: business-hours values must be non-negative")
    return hours


def _parse_slas(raw: object) -> tuple[SLARule, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("slas: expected a non-empty list of rules")
    rules: list[SLARule] = []
    for i, entry in enumerate(raw):
        ctx = f"slas[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping")
        match_raw = entry.get("match", {})
        if not isinstance(match_raw, dict):
            raise ConfigError(f"{ctx}.match: expected a mapping (use {{}} for the default)")

        target_branch = match_raw.get("target_branch")
        if target_branch is not None:
            target_branch = str(target_branch)
        labels_raw = match_raw.get("labels", [])
        if not isinstance(labels_raw, list):
            raise ConfigError(f"{ctx}.match.labels: expected a list of strings")
        labels = tuple(str(x) for x in labels_raw)

        first = _business_hours(_require(entry, "first_response_business_hours", ctx), ctx)
        approval = _business_hours(_require(entry, "approval_business_hours", ctx), ctx)
        assignment_raw = entry.get("assignment_business_hours")
        assignment = None if assignment_raw is None else _business_hours(assignment_raw, ctx)

        rules.append(
            SLARule(
                match=SLAMatch(target_branch=target_branch, labels=labels),
                first_response_business_hours=first,
                approval_business_hours=approval,
                assignment_business_hours=assignment,
            )
        )

    if not any(r.match.is_default for r in rules):
        raise ConfigError(
            "slas: no default rule found; add a trailing rule with 'match: {}' "
            "so every obligation matches something"
        )
    if not rules[-1].match.is_default:
        raise ConfigError(
            "slas: the default rule (match: {}) must be last, since the first "
            "matching rule wins"
        )
    # All rules or none: the first matching rule wins outright, so a config that
    # sets the assignment budget on only some rules would quietly stop tracking
    # unassigned MRs whose branch or labels happen to match one of the others.
    missing = [i for i, r in enumerate(rules) if r.assignment_business_hours is None]
    if missing and len(missing) != len(rules):
        where = ", ".join(f"slas[{i}]" for i in missing)
        raise ConfigError(
            f"slas: assignment_business_hours is set on some rules but not on {where}. "
            "The first matching rule wins outright, so an MR matching one of those "
            "would not be checked for having no reviewers at all. Add the key to "
            "every rule, or to none of them to turn the check off."
        )
    return tuple(rules)


_VALID_CONTEXTS = {"gitlab_diff", "jira"}
_VALID_CHECKOUTS = {"none", "worktree"}

# A skill name is interpolated into dashboard routes and htmx URLs
# (/{name}/{project_id}/{mr_iid}), so it must be a URL-safe slug and must not
# shadow a fixed sub-path used within a skill's own route namespace.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# One entry per fixed sub-path the panel uses inside a skill's own namespace,
# whether or not a name could collide with it today: the set is what keeps the
# routes free to grow. `retry`, `stats` and `extend` were added with the routes
# that use them, which is the only moment anybody remembers this list exists.
_RESERVED_NAMES = frozenset({
    "status", "stream", "close", "stored", "health", "stop", "retry", "stats", "extend",
    # Top-level pages of a server with accounts (see web/accounts.py). A skill
    # of one of these names would put its routes under the sign-in or Settings
    # pages, which are matched first, so its button would never reach it.
    "login", "logout", "account", "admin", "settings", "users",
    # The release-tracking page (web/release_routes.py).
    "releases",
})

# Defaults carried by two well-known names. They are *not* skills in their own
# right — nothing exists until `skills:` declares it — but a skill that claims
# one of these names inherits the capability the generic machinery cannot infer
# from a command line: review pipes the MR diff to stdin; qa pipes the Jira
# ticket(s) and persists its output. Anything here can still be overridden
# per-skill; declaring `context:` or `stores_result:` explicitly always wins.
_BUILTIN_SKILLS: dict[str, dict] = {
    "review": {
        "label": "AI review", "button": "review", "icon": "🔍",
        "context": ["gitlab_diff"], "stores_result": False,
    },
    "qa": {
        "label": "QA test plan", "button": "QA plan", "icon": "🧪",
        "context": ["jira"], "stores_result": True,
    },
    # Cosmetics only. What makes a skill the CI strip's analyser is being named
    # in `jenkins.analysis.skill`, not what it is called — a board with ten
    # skills should not turn on a feature because one of them has a magic name.
    "analyze": {
        "label": "Build failure analysis", "button": "analyse", "icon": "🔎",
    },
}


def _parse_contexts(raw: object, ctx: str) -> tuple[str, ...]:
    """Parse ``context:`` — one backend fetch or several.

    A scalar is still accepted (it is what every config in the wild says), so
    ``context: gitlab_diff`` and ``context: [gitlab_diff, jira]`` both work: a
    review skill can be given the diff *and* the linked ticket.
    """
    if raw is None:
        return ()
    values = raw if isinstance(raw, list) else [raw]
    out: list[str] = []
    for value in values:
        value = str(value)
        if value not in _VALID_CONTEXTS:
            allowed = ", ".join(sorted(_VALID_CONTEXTS))
            raise ConfigError(
                f"{ctx}.context: unknown value {value!r} (expected one of {allowed}, "
                "or omit it for a skill that needs no backend fetch)"
            )
        if value not in out:  # de-dup, keep order
            out.append(value)
    return tuple(out)


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _env_name(raw_name: object, ctx: str) -> str:
    """Validate one environment variable name for a skill.

    Credentials are matched without regard to case: Windows looks variables up
    case-insensitively, so a lowercase ``gitlab_token`` here would reach the
    child as the real thing and quietly undo the strip in ``commands``.
    """
    name = str(raw_name)
    if not _ENV_NAME_RE.match(name):
        raise ConfigError(
            f"{ctx}: {name!r} is not a usable variable name (letters, digits and "
            "underscore, not starting with a digit)"
        )
    if name.upper() in SECRET_ENV_NAMES:
        raise ConfigError(
            f"{ctx}: refusing to name {name}. radar keeps its own credentials out of "
            "every skill's environment, and this file is not where secrets go — a skill "
            "that needs its own credential should read it from the environment radar was "
            "started with, under a different name."
        )
    return name


def _parse_env(raw: object, ctx: str) -> tuple[tuple[str, str], ...]:
    """Parse a skill's ``env:`` mapping into ordered (name, value) pairs.

    Values are written the way a shell would read them, not the way Python
    repr's them: a YAML ``true`` exports as ``true``. Anything that is not text
    or a number is refused rather than str()'d, because ``['--fast']`` reaching
    a child as the literal characters ``['--fast']`` is a config mistake worth
    a message, not a value worth passing on.
    """
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}.env: expected a mapping of NAME: value")
    out: list[tuple[str, str]] = []
    for key, value in raw.items():
        name = _env_name(key, f"{ctx}.env")
        if value is None:
            # `FOO:` and `FOO: null` are the same thing to YAML, so neither can
            # mean "remove" without the other silently meaning it too.
            raise ConfigError(
                f"{ctx}.env.{name}: no value. A key with nothing after it is a "
                f"half-finished edit — give it one, or list {name} under 'env_unset:' "
                "to keep the skill from inheriting it."
            )
        if isinstance(value, bool):
            out.append((name, "true" if value else "false"))
        elif isinstance(value, (str, int, float)):
            out.append((name, str(value)))
        else:
            raise ConfigError(
                f"{ctx}.env.{name}: expected text or a number, got "
                f"{type(value).__name__}. An environment variable is a string; quote it "
                "if the literal text is what you meant."
            )
    return tuple(out)


def _parse_env_unset(raw: object, ctx: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{ctx}.env_unset: expected a list of variable names")
    return tuple(_env_name(x, f"{ctx}.env_unset") for x in raw)


# Everything that says how one command is run. A pipeline runs no command of its
# own — each step brings its own — so these are refused on one rather than read
# and ignored.
_STEP_ONLY_KEYS = (
    "command", "working_dir", "include_context", "context", "source", "inputs",
    "checkout", "remote", "env", "env_unset", "timeout_grace_seconds", "related_sources",
    "gateway",
)


_GATEWAY_KEYS = frozenset({"base_url", "config_dir"})


def _expand_path(raw: object, base_dir: Path | None) -> str:
    """A configured path as an absolute one: ``~`` and ``$VARS`` expanded, and a
    relative path read against the config file's own directory — the way
    ``file:`` inputs already are — rather than whatever directory radar was
    started from. ``base_dir`` None keeps the old behaviour, for callers that
    have no file to be relative to."""
    path = Path(os.path.expandvars(str(raw))).expanduser()
    if base_dir is not None and not path.is_absolute():
        path = base_dir / path
    return str(path)


def _parse_gateway(raw: object, ctx: str, base_dir: Path | None = None) -> Gateway | None:
    """A ``gateway:`` block, or None when there is none.

    ``config_dir`` must exist now: it is where the token comes from, and a typo
    there would otherwise surface as the same 401 this block exists to end.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping with base_url and config_dir")
    _reject_unknown(raw, _GATEWAY_KEYS, ctx)
    base_url = _http_url(_require(raw, "base_url", ctx), f"{ctx}.base_url")
    raw_dir = str(_require(raw, "config_dir", ctx)).strip()
    config_dir = _expand_path(raw_dir, base_dir)
    if not Path(config_dir).is_dir():
        raise ConfigError(
            f"{ctx}.config_dir does not exist: {raw_dir} — it is the Claude config "
            "directory (CLAUDE_CONFIG_DIR) whose settings.json holds this gateway's token"
        )
    return Gateway(base_url=base_url, config_dir=config_dir)


def _check_gateway_conflicts(
    gateway: Gateway | None,
    command: str,
    env: tuple[tuple[str, str], ...],
    env_unset: tuple[str, ...],
    ctx: str,
) -> None:
    """Refuse a skill that would contradict its gateway.

    Not quietly resolved in either direction: a skill that names its own
    ANTHROPIC_BASE_URL beside a gateway is one of two edits half-made, and
    whichever radar picked, the other one would be the one somebody believes.
    """
    if gateway is None:
        return
    named = {name.upper() for name, _ in env} | {name.upper() for name in env_unset}
    for name in GATEWAY_ENV_NAMES:
        if name in named:
            raise ConfigError(
                f"{ctx}: {name} is set by the gateway ({gateway.host}) — remove it from "
                "this skill's env:/env_unset:, or give the skill its own 'gateway:' "
                "block if it really goes somewhere else"
            )
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return  # build_argv reports an unsplittable command, with more context
    if not is_claude_command(tokens):
        return
    for token in tokens[1:]:
        flag = token.split("=", 1)[0]
        if flag in GATEWAY_FLAGS:
            raise ConfigError(
                f"{ctx}.command: drop {flag} — radar adds '--setting-sources user' and "
                f"'--settings' itself to keep this skill on {gateway.host}, so a "
                "repository's .claude/settings.json cannot send it (and its token) "
                "somewhere else"
            )


def _parse_stage(raw: object, ctx: str) -> tuple[str, ...]:
    """One stage of a pipeline: ``name``, ``{skill: name}`` or ``{parallel: [...]}``."""
    if isinstance(raw, str):
        names: object = [raw]
    elif isinstance(raw, dict) and list(raw) == ["skill"]:
        names = [raw["skill"]]
    elif isinstance(raw, dict) and list(raw) == ["parallel"]:
        names = raw["parallel"]
        if not isinstance(names, list) or not names:
            raise ConfigError(f"{ctx}.parallel: expected a non-empty list of skill names")
    else:
        raise ConfigError(
            f"{ctx}: expected a skill name, {{skill: <name>}} or {{parallel: [<name>, ...]}}"
        )
    out = []
    for step in names:
        if not isinstance(step, str) or not step.strip():
            raise ConfigError(f"{ctx}: expected skill names, got {step!r}")
        out.append(step.strip())
    return tuple(out)


def _parse_pipeline(
    raw: dict, name: str, ctx: str, *, label: str, button: str, icon: str, stores_result: bool
) -> SkillConfig:
    """A skill that runs other skills (see ``pipeline``).

    Names are only checked for shape here; whether they exist, and what the run
    may cost, needs the whole list — see ``_check_pipelines``.
    """
    stray = [key for key in _STEP_ONLY_KEYS if key in raw]
    if stray:
        raise ConfigError(
            f"{ctx}: a pipeline runs other skills and has no command of its own, so "
            f"{', '.join(stray)} would do nothing here. Set "
            f"{'it' if len(stray) == 1 else 'them'} on the skills it runs instead."
        )
    stages_raw = raw["pipeline"]
    if not isinstance(stages_raw, list) or not stages_raw:
        raise ConfigError(f"{ctx}.pipeline: expected a non-empty list of stages")
    stages = tuple(_parse_stage(s, f"{ctx}.pipeline[{i}]") for i, s in enumerate(stages_raw))
    seen: set[str] = set()
    for step in (step for stage in stages for step in stage):
        if step == name:
            raise ConfigError(f"{ctx}.pipeline: {name!r} names itself as a step")
        if step in seen:
            # Every later step is told what each earlier one said, by name; two
            # runs of one skill over the same merge request would be one answer
            # given twice under a heading that cannot tell them apart.
            raise ConfigError(f"{ctx}.pipeline: {step!r} is listed twice — a step runs once")
        seen.add(step)

    timeout = 0  # none given: derived from the steps in _check_pipelines
    if "timeout_seconds" in raw:
        try:
            timeout = int(raw["timeout_seconds"])
        except (TypeError, ValueError):
            raise ConfigError(f"{ctx}.timeout_seconds: expected an integer") from None
        if timeout < 1:
            raise ConfigError(f"{ctx}.timeout_seconds: must be >= 1")

    return SkillConfig(
        name=name, label=label, button=button, icon=icon,
        enabled=bool(raw.get("enabled", False)), timeout_seconds=timeout,
        stores_result=stores_result, pipeline=stages,
    )


# A related source's name becomes a placeholder, `{source_<name>}`, so it has to
# be one: no spaces or dashes for `str.replace` to half-match, and not `root`,
# which `{source_root}` already is.
_RELATED_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_RELATED_KEYS = frozenset({"path", "about", "ref", "remote"})
# The merge request fields a `ref:` may be built from. Branches only: a ref is
# fetched from the related repository's remote, where nothing else names one.
_REF_FIELDS = frozenset({"target_branch", "source_branch"})
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _parse_related_sources(
    raw: object, ctx: str, base_dir: Path | None = None,
) -> tuple[RelatedSource, ...]:
    """``related_sources:`` — name → path, or name → {path, about, ref}.

    Every path is checked here, not at the click: a directory that is not there
    reads to an agent exactly like an empty one, and "found nothing in the UI"
    from a run that never saw the UI is the confident wrong answer this exists
    to prevent.
    """
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError(
            f"{ctx}.related_sources: expected a mapping of name to path, e.g. "
            "related_sources: {ui: ~/src/hub-ui}"
        )
    out: list[RelatedSource] = []
    for name, entry in raw.items():
        where = f"{ctx}.related_sources.{name}"
        name = str(name)
        if not _RELATED_NAME.match(name):
            raise ConfigError(
                f"{where}: the name becomes the placeholder {{source_<name>}}, so it must "
                "be lowercase letters, digits and underscores"
            )
        if f"source_{name}" in PLACEHOLDER_KEYS:
            # {source_root} and {source_branch} already mean something, and the
            # related path would silently win over it in every command.
            raise ConfigError(
                f"{where}: {{source_{name}}} is already a placeholder radar fills "
                "itself — pick another name"
            )
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}: expected a path, or a mapping with 'path'")
        _reject_unknown(entry, _RELATED_KEYS, where)
        raw_path = entry.get("path")
        if not raw_path:
            raise ConfigError(f"{where}: missing 'path'")
        path = _expand_path(raw_path, base_dir)
        if not Path(path).is_dir():
            raise ConfigError(f"{where}.path does not exist: {raw_path}")
        ref = str(entry.get("ref") or "").strip()
        unknown = sorted(set(_PLACEHOLDER.findall(ref)) - _REF_FIELDS)
        if unknown:
            raise ConfigError(
                f"{where}.ref: {', '.join('{' + u + '}' for u in unknown)} cannot name a "
                f"branch — a ref is a branch name or built from "
                f"{', '.join('{' + f + '}' for f in sorted(_REF_FIELDS))}"
            )
        out.append(
            RelatedSource(
                name=name, path=path, about=str(entry.get("about") or "").strip(), ref=ref,
                remote=str(entry.get("remote") or "origin").strip() or "origin",
            )
        )
    return tuple(out)


def _check_source_placeholders(command: str, related: tuple[RelatedSource, ...], ctx: str) -> None:
    """Refuse ``{source_x}`` in a command when no related source is called x.

    An unknown placeholder is left in the argv verbatim, so ``--add-dir
    {source_iu}`` would hand the agent a directory literally named that, and the
    run would read the UI it was meant to as absent.
    """
    known = {r.placeholder for r in related} | set(PLACEHOLDER_KEYS)
    stray = sorted(
        {p for p in _PLACEHOLDER.findall(command) if p.startswith("source_")} - known
    )
    if stray:
        declared = ", ".join(r.name for r in related) or "none"
        raise ConfigError(
            f"{ctx}.command uses {', '.join('{' + p + '}' for p in stray)} but no related "
            f"source has that name (declared: {declared})"
        )


def _parse_skill(
    raw: object, name: str, ctx: str, base_dir: Path, default_gateway: Gateway | None = None,
) -> SkillConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping")
    builtin = _BUILTIN_SKILLS.get(name, {})

    label = str(raw.get("label", builtin.get("label", name)))
    button = str(raw.get("button", builtin.get("button", label)))
    icon = str(raw.get("icon", builtin.get("icon", "▶")))

    if "pipeline" in raw:
        return _parse_pipeline(
            raw, name, ctx, label=label, button=button, icon=icon,
            stores_result=bool(raw.get("stores_result", builtin.get("stores_result", False))),
        )

    enabled = bool(raw.get("enabled", False))
    command = str(raw.get("command", "")).strip()
    if enabled and not command:
        raise ConfigError(f"{ctx}.enabled is true but {ctx}.command is empty")

    working_dir = raw.get("working_dir")
    if working_dir is not None:
        # ~, $VARS and relative paths resolved once, here (see _expand_path):
        # Path and subprocess expand none of them on their own.
        raw_dir = str(working_dir)
        working_dir = _expand_path(raw_dir, base_dir)
        if not Path(working_dir).is_dir():
            raise ConfigError(f"{ctx}.working_dir does not exist: {raw_dir}")

    try:
        timeout = int(raw.get("timeout_seconds", 600))
    except (TypeError, ValueError):
        raise ConfigError(f"{ctx}.timeout_seconds: expected an integer") from None
    if timeout < 1:
        raise ConfigError(f"{ctx}.timeout_seconds: must be >= 1")

    default_grace = builtin.get("timeout_grace_seconds", SkillConfig.timeout_grace_seconds)
    try:
        grace = int(raw.get("timeout_grace_seconds", default_grace))
    except (TypeError, ValueError):
        raise ConfigError(f"{ctx}.timeout_grace_seconds: expected an integer") from None
    if grace < 0:
        raise ConfigError(
            f"{ctx}.timeout_grace_seconds: must be >= 0 (0 stops the run on its deadline)"
        )

    contexts = _parse_contexts(raw.get("context", builtin.get("context")), ctx)

    # Checked in `_check_analysis_wiring` rather than here: whether an empty
    # `context:` is a mistake depends on what this skill is wired to, and this
    # function is parsed before anything knows that. Telling the CI strip's
    # skill to "set context: gitlab_diff or jira" would be advice that is wrong
    # for it, and that quietens the message without changing anything.
    include_context = bool(raw.get("include_context", builtin.get("include_context", False)))

    stores_result = bool(raw.get("stores_result", builtin.get("stores_result", False)))

    # The declared context bag: where the code is, and any other input the skill
    # needs. Shape errors are config errors; a value that is merely unset is a
    # deployment problem, reported by `radar check` and refused at the click.
    try:
        source = parse_source(raw.get("source"), ctx, base_dir)
        inputs = parse_inputs(raw.get("inputs"), ctx, base_dir)
    except SkillContextError as exc:
        raise ConfigError(str(exc)) from None

    checkout = str(raw.get("checkout", "none"))
    if checkout not in _VALID_CHECKOUTS:
        allowed = ", ".join(sorted(_VALID_CHECKOUTS))
        raise ConfigError(f"{ctx}.checkout: unknown value {checkout!r} (expected one of {allowed})")
    if checkout == "worktree" and source is None:
        raise ConfigError(
            f"{ctx}.checkout is 'worktree' but no 'source:' is set, so there is no "
            "repository to make a worktree of"
        )
    if checkout == "worktree" and working_dir is not None:
        # Both set is a contradiction radar cannot resolve quietly: it would
        # fetch and build the worktree, tell the skill (via {source_root} and
        # the stdin bundle) that the code is there, and then run it somewhere
        # else — so a skill whose tools follow the working directory would read
        # one tree while being told about another.
        raise ConfigError(
            f"{ctx}: 'working_dir' and 'checkout: worktree' contradict each other — the "
            "worktree is where the merge request's code is, but working_dir would run the "
            "command elsewhere. Drop one."
        )
    remote = str(raw.get("remote", "origin")).strip() or "origin"

    related = _parse_related_sources(raw.get("related_sources"), ctx, base_dir)
    _check_source_placeholders(command, related, ctx)

    env = _parse_env(raw.get("env"), ctx)
    env_unset = _parse_env_unset(raw.get("env_unset"), ctx)
    gateway = (
        _parse_gateway(raw["gateway"], f"{ctx}.gateway", base_dir)
        if "gateway" in raw else default_gateway
    )
    _check_gateway_conflicts(gateway, command, env, env_unset, ctx)

    return SkillConfig(
        name=name, label=label, button=button, icon=icon, enabled=enabled,
        command=command, working_dir=working_dir, timeout_seconds=timeout,
        timeout_grace_seconds=grace,
        include_context=include_context, contexts=contexts, stores_result=stores_result,
        source=source, inputs=inputs, checkout=checkout, remote=remote,
        related_sources=related,
        env=env,
        env_unset=env_unset,
        gateway=gateway,
    )


# Where `review:` and `qa:` used to be configurable, back when they were the
# only two buttons. Kept only to be refused by name: silently ignoring a block
# would take a working button off a dashboard without saying so.
_LEGACY_SKILL_BLOCKS = ("review", "qa")


def _parse_skills(
    raw_top: dict, base_dir: Path, gateway: Gateway | None = None,
) -> tuple[SkillConfig, ...]:
    """Build the skill list from ``skills:`` — the one place skills are declared.

    A skill exists because the config names it, and in the order the config
    names it. Nothing is contributed from anywhere else: two ways to declare the
    same skill meant one silently replaced the other, and a baseline nobody
    wrote meant ``config.skills`` did not match the file you were reading.
    """
    for name in _LEGACY_SKILL_BLOCKS:
        if name in raw_top:
            raise ConfigError(
                f"{name}: top-level '{name}:' blocks are no longer read — every skill "
                f"is declared in the 'skills:' list. Move this block there:\n\n"
                f"  skills:\n"
                f"    - name: {name}\n"
                f"      enabled: true\n"
                f"      command: ...\n\n"
                f"The fields are unchanged, and the name keeps what it means: review "
                f"defaults to context: gitlab_diff, qa to context: jira plus "
                f"stores_result: true (so the board can re-open its output). The two "
                f"context defaults only fetch anything when include_context is on."
            )

    skills_raw = raw_top.get("skills")
    if skills_raw is None:
        return ()
    if not isinstance(skills_raw, list):
        raise ConfigError("skills: expected a list of skill mappings")

    out: list[SkillConfig] = []
    seen: set[str] = set()
    for i, entry in enumerate(skills_raw):
        ctx = f"skills[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping")
        name = str(entry.get("name", "")).strip()
        if not name:
            raise ConfigError(f"{ctx}: missing 'name'")
        if not _NAME_RE.match(name):
            raise ConfigError(
                f"{ctx}: skill name {name!r} must be a slug — lowercase letters, "
                "digits, '-' or '_', starting with a letter or digit"
            )
        if name in _RESERVED_NAMES:
            raise ConfigError(f"{ctx}: skill name {name!r} is reserved")
        if name in seen:
            raise ConfigError(f"{ctx}: duplicate skill name {name!r}")
        seen.add(name)
        out.append(_parse_skill(entry, name, ctx, base_dir, gateway))

    return tuple(out)


def _parse_jira(raw: object) -> JiraConfig:
    if raw is None:
        return JiraConfig()
    if not isinstance(raw, dict):
        raise ConfigError("jira: expected a mapping")
    base_url = raw.get("base_url")
    if base_url is not None:
        base_url = str(base_url).strip()
    keys_raw = raw.get("project_keys", [])
    if not isinstance(keys_raw, list):
        raise ConfigError("jira.project_keys: expected a list of strings")
    return JiraConfig(base_url=base_url or None, project_keys=tuple(str(k) for k in keys_raw))


# Below this, a Jenkins fetch costs more than the answer is worth: one small
# JSON per job is cheap but not free, and nothing on a build board changes
# meaningfully inside a quarter of a minute.
_JENKINS_MIN_INTERVAL_S = 15


def _http_url(value: object, ctx: str) -> str:
    """An absolute http(s) URL, trailing slash trimmed, or a ConfigError saying why.

    The scheme is checked here rather than at render time because these URLs end
    up as links on the board.
    """
    url = str(value).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"{ctx}: expected an absolute http(s) URL, got {str(value)!r}")
    return url


def _job_url(entry: dict, base_url: str | None, ctx: str) -> str:
    """One job's page URL: ``url:`` verbatim, or ``path:`` joined onto base_url."""
    url, path = entry.get("url"), entry.get("path")
    if url and path:
        raise ConfigError(f"{ctx}: give either 'url' or 'path', not both")
    if url:
        return _http_url(url, f"{ctx}.url")
    if not path:
        raise ConfigError(
            f"{ctx}: missing 'url' (the job page as your browser shows it) or 'path' "
            "(the job path under jenkins.base_url, e.g. hub/backend/main)"
        )
    if not base_url:
        raise ConfigError(
            f"{ctx}.path: there is no jenkins.base_url to resolve it against — set one, "
            "or give this job its full 'url' instead"
        )
    segments = [seg for seg in str(path).split("/") if seg]
    if not segments:
        raise ConfigError(f"{ctx}.path: expected a job path, e.g. hub/backend/main")
    # Jenkins nests folders as /job/<a>/job/<b>, and a job name may contain spaces.
    return base_url + "".join(f"/job/{quote(seg)}" for seg in segments)


def _job_name(entry: dict, url: str) -> str:
    """The chip's label: what the config says, else the job's own last segment."""
    raw = entry.get("name")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    segments = [seg for seg in urlparse(url).path.split("/") if seg]
    return unquote(segments[-1]) if segments else url


# The button is spelled "analyse" everywhere it is written in prose, and the key
# is "analysis" — so a misspelling is the likeliest way to write this block, and
# an ignored key here reproduces the exact failure this wiring exists to remove.
_JENKINS_KEYS = frozenset(
    {
        "base_url",
        "poll_interval_seconds",
        "verify_ssl",
        "log_tail_lines",
        "analysis",
        "versions",
        "jobs",
    }
)
_VERSION_KEYS = frozenset({"name", "url", "path"})
_ANALYSIS_KEYS = frozenset({"enabled", "skill"})
_ANALYSIS_NAME = "analyze"


def _reject_unknown(raw: dict, known: frozenset[str], ctx: str) -> None:
    """Refuse keys this block does not read, naming the ones it does."""
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"{ctx}: unknown key(s) {', '.join(repr(k) for k in unknown)} — "
            f"this block reads {', '.join(sorted(known))}"
        )


def _parse_jenkins_analysis(raw: object) -> JenkinsAnalysis:
    """Parse ``jenkins.analysis`` — the analyse button's wiring.

    ``enabled`` defaults to true once a skill is named, because naming one is
    the intent; ``enabled: false`` turns the button off without unpicking the
    wiring, which is what someone wants when they are switching it off for a
    week rather than for good.
    """
    if raw is None:
        return JenkinsAnalysis()
    if not isinstance(raw, dict):
        raise ConfigError("jenkins.analysis: expected a mapping with 'skill' and 'enabled'")
    _reject_unknown(raw, _ANALYSIS_KEYS, "jenkins.analysis")

    skill = str(raw.get("skill", "") or "").strip()
    enabled = raw.get("enabled", bool(skill))
    if not isinstance(enabled, bool):
        raise ConfigError("jenkins.analysis.enabled: expected true or false")
    if enabled and not skill:
        raise ConfigError(
            "jenkins.analysis.enabled is true but no 'skill' is named, so there is "
            "nothing for the analyse button to run. Name a skill from the 'skills' "
            "list, or set enabled: false."
        )
    return JenkinsAnalysis(enabled=enabled, skill=skill)


def _plain_jobs(jobs_raw: list, base_url: str | None) -> list[JenkinsJob]:
    """``jenkins.jobs`` with no versions: each entry is one job, as written."""
    jobs: list[JenkinsJob] = []
    for i, entry in enumerate(jobs_raw):
        ctx = f"jenkins.jobs[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping with 'url' or 'path'")
        url = _job_url(entry, base_url, ctx)
        jobs.append(JenkinsJob(name=_job_name(entry, url), url=url))
    return jobs


def _parse_jenkins_versions(raw: object, base_url: str | None) -> list[tuple[str, str]]:
    """``jenkins.versions`` as (name, folder URL) pairs, in the order listed.

    A version is a Jenkins folder holding the same jobs as every other version
    (``Hub/Production/2026.7``, ``Hub/Production/Master``), so watching one more
    release is one line here rather than a copy of every job entry.
    """
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise ConfigError(
            "jenkins.versions: expected a non-empty list of version folders, e.g. "
            "- {name: master, path: hub/production/master}"
        )
    versions: list[tuple[str, str]] = []
    for i, entry in enumerate(raw):
        ctx = f"jenkins.versions[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping with 'name' and 'path' or 'url'")
        _reject_unknown(entry, _VERSION_KEYS, ctx)
        name_raw = entry.get("name")
        if name_raw is not None and not isinstance(name_raw, str):
            # YAML reads `name: 2026.10` as the float 2026.1 — a different
            # release, silently. Quoting it is the only safe spelling.
            raise ConfigError(
                f"{ctx}.name: expected text, got {name_raw!r} — quote version numbers "
                f'(name: "2026.10"), or YAML reads them as numbers and drops digits'
            )
        url = _job_url(entry, base_url, ctx)
        name = _job_name(entry, url)
        if "/" in name:
            # The name becomes part of every job key, and a key travels in the
            # analyse button's URL path — where a slash is a different route.
            raise ConfigError(f"{ctx}.name: {name!r} cannot contain '/'")
        if any(name == seen for seen, _ in versions):
            raise ConfigError(f"{ctx}: duplicate version name {name!r}")
        versions.append((name, url))
    return versions


def _expand_jobs(jobs_raw: list, versions: list[tuple[str, str]]) -> list[JenkinsJob]:
    """Every job under every version: ``path`` is relative to the version folder.

    Grouped by version, in the order the versions are listed, so the strip
    reads one release at a time. The key is "<version> <job>" — unique across
    versions, and readable where it surfaces (an analysis panel's heading).
    """
    templates: list[tuple[str, str]] = []
    for i, entry in enumerate(jobs_raw):
        ctx = f"jenkins.jobs[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping with 'path'")
        if entry.get("url"):
            raise ConfigError(
                f"{ctx}.url: with jenkins.versions set, a job is a 'path' inside each "
                "version folder (e.g. path: Hub - CI), not an absolute URL"
            )
        path = entry.get("path")
        segments = [seg for seg in str(path or "").split("/") if seg]
        if not segments:
            raise ConfigError(
                f"{ctx}: missing 'path' — the job's path inside each version folder, "
                "e.g. path: Hub - CI"
            )
        suffix = "".join(f"/job/{quote(seg)}" for seg in segments)
        label = _job_name(entry, "https://x" + suffix)
        templates.append((label, suffix))
    return [
        JenkinsJob(name=f"{version} {label}", url=folder + suffix, version=version, label=label)
        for version, folder in versions
        for label, suffix in templates
    ]


def _parse_jenkins(raw: object) -> JenkinsConfig:
    """Parse the optional ``jenkins:`` block behind the board's CI strip.

    Absent, or present with no jobs, means no strip at all — radar never asks
    Jenkins for anything it was not pointed at.
    """
    if raw is None:
        return JenkinsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("jenkins: expected a mapping")
    _reject_unknown(raw, _JENKINS_KEYS, "jenkins")

    base_raw = raw.get("base_url")
    base_url = _http_url(base_raw, "jenkins.base_url") if base_raw else None

    interval = raw.get("poll_interval_seconds", 60)
    try:
        interval = int(interval)
    except (TypeError, ValueError):
        raise ConfigError("jenkins.poll_interval_seconds: expected an integer") from None
    if interval < _JENKINS_MIN_INTERVAL_S:
        raise ConfigError(f"jenkins.poll_interval_seconds: must be >= {_JENKINS_MIN_INTERVAL_S}")

    analysis = _parse_jenkins_analysis(raw.get("analysis"))

    verify_ssl = raw.get("verify_ssl", True)
    if not isinstance(verify_ssl, bool):
        # Strictly a bool: YAML reads `verify_ssl: "false"` as a true string,
        # and silently verifying when the file says not to is the wrong way for
        # this particular setting to be wrong.
        raise ConfigError("jenkins.verify_ssl: expected true or false")

    log_tail_lines = raw.get("log_tail_lines", DEFAULT_LOG_TAIL_LINES)
    try:
        log_tail_lines = int(log_tail_lines)
    except (TypeError, ValueError):
        raise ConfigError("jenkins.log_tail_lines: expected an integer") from None
    if log_tail_lines < 1:
        raise ConfigError("jenkins.log_tail_lines: must be >= 1")

    jobs_raw = raw.get("jobs") or []
    if not isinstance(jobs_raw, list):
        raise ConfigError("jenkins.jobs: expected a list of job entries")
    versions = _parse_jenkins_versions(raw.get("versions"), base_url)
    jobs = _expand_jobs(jobs_raw, versions) if versions else _plain_jobs(jobs_raw, base_url)

    seen: set[str] = set()
    for i, job in enumerate(jobs):
        if job.name in seen:
            # Names key the strip's chips, and two chips with one name is a board
            # nobody can read. Say how to fix it: the default name is the job's
            # last path segment, so watching the `main` branch of two
            # multibranch projects collides without either entry looking wrong.
            raise ConfigError(
                f"jenkins.jobs[{i % len(jobs_raw)}]: duplicate job name {job.name!r} — give one of "
                "them an explicit 'name:' (the default is the job's last path "
                "segment, so two jobs ending in the same branch name collide)"
            )
        seen.add(job.name)
    return JenkinsConfig(
        jobs=tuple(jobs),
        analysis=analysis,
        poll_interval_seconds=interval,
        verify_ssl=verify_ssl,
        log_tail_lines=log_tail_lines,
    )


_DESLOPIFY_KEYS = frozenset({"enabled", "skill", "destination"})
# The conventional name for the polish skill, as `config.example.yaml` ships it.
# Nothing is true of a skill because it is called this — the wiring is what
# decides — but an enabled one wired to nothing is refused by name, exactly as
# the analyser is (see `_check_deslopify_wiring`).
_DESLOPIFY_NAME = "deslopify"


def _parse_deslopify(raw: object) -> DeslopifyConfig:
    """Parse the optional ``deslopify:`` block — the polish button's wiring.

    Mirrors ``jenkins.analysis``: naming a skill is the intent, so ``enabled``
    defaults to true once one is named, and ``enabled: false`` switches the
    button off for a week without unpicking the wiring.
    """
    if raw is None:
        return DeslopifyConfig()
    if not isinstance(raw, dict):
        raise ConfigError("deslopify: expected a mapping with 'skill' and 'enabled'")
    _reject_unknown(raw, _DESLOPIFY_KEYS, "deslopify")

    skill = str(raw.get("skill", "") or "").strip()
    enabled = raw.get("enabled", bool(skill))
    if not isinstance(enabled, bool):
        raise ConfigError("deslopify.enabled: expected true or false")
    if enabled and not skill:
        raise ConfigError(
            "deslopify.enabled is true but no 'skill' is named, so there is nothing for "
            "the polish button to run. Name a skill from the 'skills' list, or set "
            "enabled: false."
        )
    return DeslopifyConfig(
        enabled=enabled, skill=skill,
        destination=str(raw.get("destination", "") or "").strip(),
    )


def _parse_teams(raw: object) -> tuple[Team, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("teams: expected a list of {name, members}")
    teams: list[Team] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        ctx = f"teams[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping with 'name' and 'members'")
        name = str(entry.get("name", "")).strip()
        if not name:
            raise ConfigError(f"{ctx}: missing 'name'")
        if name in seen:
            raise ConfigError(f"{ctx}: duplicate team name {name!r}")
        seen.add(name)
        members_raw = entry.get("members", [])
        if not isinstance(members_raw, list) or not members_raw:
            raise ConfigError(f"{ctx}.members: expected a non-empty list of usernames")
        members = tuple(dict.fromkeys(str(m) for m in members_raw))  # de-dup, keep order
        teams.append(Team(name=name, members=members))
    return tuple(teams)


_RELEASES_KEYS = frozenset({
    "project", "poll_interval_minutes", "external_release_field", "qa_field",
    "team_field", "owner_field", "engineering_contact_field", "versions", "managers",
    "stages", "auto", "version_pattern",
    "max_releases", "ekb_url", "ekb_ca_file", "ekb_verify_ssl", "org_refresh_hours",
    "prd_pattern", "prd_signed_statuses",
})
_FIELD_ID = re.compile(r"^customfield_\d+$")


def _release_date(value: object, ctx: str) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise ConfigError(f"{ctx}: expected a date like 2027-01-21, got {value!r}") from None


def _parse_releases(raw: object, base_dir: Path | None = None) -> ReleasesConfig:
    """``releases:`` — which Jira versions the Releases page tracks, their
    milestone dates, the managers and their people, and the stage mapping."""
    if raw is None:
        return ReleasesConfig()
    if not isinstance(raw, dict):
        raise ConfigError("releases: expected a mapping")
    unknown = sorted(set(raw) - _RELEASES_KEYS)
    if unknown:
        raise ConfigError(f"releases: unknown key(s) {', '.join(unknown)}")
    project = str(raw.get("project") or "").strip().upper()
    try:
        interval = int(raw.get("poll_interval_minutes", 15))
    except (TypeError, ValueError):
        raise ConfigError("releases.poll_interval_minutes: expected an integer") from None
    if interval < 5:
        raise ConfigError("releases.poll_interval_minutes: at least 5 (Jira is not a feed)")
    fields: dict[str, str] = {}
    for key, default in (("external_release_field", "customfield_10116"),
                         ("qa_field", "customfield_10072"),
                         ("team_field", "customfield_10001"),
                         ("owner_field", "customfield_10157"),
                         ("engineering_contact_field", "customfield_10183")):
        value = str(raw.get(key) or default).strip()
        if not _FIELD_ID.match(value):
            raise ConfigError(f"releases.{key}: expected a Jira field id like customfield_10116")
        fields[key] = value

    versions_raw = raw.get("versions") or []
    if not isinstance(versions_raw, list):
        raise ConfigError("releases.versions: expected a list of {name, feature_freeze, ...}")
    versions: list[ReleaseVersion] = []
    seen: set[str] = set()
    for i, entry in enumerate(versions_raw):
        ctx = f"releases.versions[{i}]"
        if isinstance(entry, (str, int, float)) and not isinstance(entry, bool):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a version name or a mapping")
        extra = sorted(set(entry) - {"name", *(k for k, _, _ in RELEASE_MILESTONES)})
        if extra:
            raise ConfigError(f"{ctx}: unknown key(s) {', '.join(extra)}")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ConfigError(f"{ctx}: missing 'name' (the Jira version, e.g. 2027.1.0)")
        if name in seen:
            raise ConfigError(f"{ctx}: {name!r} is listed twice")
        seen.add(name)
        dates = {k: _release_date(entry.get(k), f"{ctx}.{k}") for k, _, _ in RELEASE_MILESTONES}
        given = [(k, d) for k, d in dates.items() if d is not None]
        for (k1, d1), (k2, d2) in zip(given, given[1:], strict=False):
            if d2 < d1:
                raise ConfigError(f"{ctx}: {k2} ({d2}) is before {k1} ({d1})")
        versions.append(ReleaseVersion(name=name, **dates))

    managers_raw = raw.get("managers") or []
    if not isinstance(managers_raw, list):
        raise ConfigError("releases.managers: expected a list of {name, members}")
    managers: list[ReleaseManager] = []
    owner: dict[str, str] = {}
    for i, entry in enumerate(managers_raw):
        ctx = f"releases.managers[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx}: expected a mapping with 'name' and 'members'")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ConfigError(f"{ctx}: missing 'name'")
        members_raw = entry.get("members") or []
        if not isinstance(members_raw, list):
            raise ConfigError(f"{ctx}.members: expected a list of Jira display names")
        members = tuple(dict.fromkeys(str(m).strip() for m in members_raw if str(m).strip()))
        for m in members:
            if m.casefold() in owner and owner[m.casefold()] != name:
                raise ConfigError(
                    f"{ctx}: {m!r} is already under {owner[m.casefold()]!r} — "
                    "a person has one manager"
                )
            owner[m.casefold()] = name
        if any(mg.name == name for mg in managers):
            raise ConfigError(f"{ctx}: manager {name!r} is listed twice")
        managers.append(ReleaseManager(name=name, members=members))

    stages_raw = raw.get("stages")
    stages = dict(DEFAULT_RELEASE_STAGES)
    if stages_raw is not None:
        if not isinstance(stages_raw, dict):
            raise ConfigError("releases.stages: expected a mapping of stage -> list of statuses")
        bad = sorted(set(stages_raw) - set(RELEASE_STAGES))
        if bad:
            raise ConfigError(
                f"releases.stages: unknown stage(s) {', '.join(bad)} — "
                f"use {', '.join(RELEASE_STAGES)}"
            )
        where: dict[str, str] = {}
        for stage, statuses in stages_raw.items():
            if not isinstance(statuses, list):
                raise ConfigError(f"releases.stages.{stage}: expected a list of Jira statuses")
            stages[stage] = tuple(str(x).strip() for x in statuses if str(x).strip())
        # A status moved into a stage the config names leaves the default it
        # came from: moving "Code Review" to verify needs no second edit.
        named = {st.casefold() for stage in stages_raw for st in stages[stage]}
        for stage in RELEASE_STAGES:
            if stage not in stages_raw:
                stages[stage] = tuple(st for st in stages[stage] if st.casefold() not in named)
        for stage in RELEASE_STAGES:
            for st in stages[stage]:
                if st.casefold() in where and where[st.casefold()] != stage:
                    raise ConfigError(
                        f"releases.stages: {st!r} is in both {where[st.casefold()]} and {stage}"
                    )
                where[st.casefold()] = stage

    auto = raw.get("auto", True)
    if not isinstance(auto, bool):
        raise ConfigError("releases.auto: expected true or false")
    pattern = str(raw.get("version_pattern") or DEFAULT_VERSION_PATTERN)
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ConfigError(f"releases.version_pattern: not a regular expression ({exc})") from None
    try:
        max_releases = int(raw.get("max_releases", 4))
        org_hours = int(raw.get("org_refresh_hours", 6))
    except (TypeError, ValueError):
        raise ConfigError("releases.max_releases / org_refresh_hours: expected integers") from None
    if not 1 <= max_releases <= 12:
        raise ConfigError("releases.max_releases: between 1 and 12")
    if not 1 <= org_hours <= 168:
        raise ConfigError("releases.org_refresh_hours: between 1 and 168")
    prd_pattern = str(raw.get("prd_pattern") or DEFAULT_PRD_PATTERN)
    try:
        re.compile(prd_pattern)
    except re.error as exc:
        raise ConfigError(f"releases.prd_pattern: not a regular expression ({exc})") from None
    signed_raw = raw.get("prd_signed_statuses", list(DEFAULT_PRD_SIGNED))
    if isinstance(signed_raw, str):
        signed_raw = [signed_raw]
    if not isinstance(signed_raw, list) or not all(isinstance(x, str) for x in signed_raw):
        raise ConfigError("releases.prd_signed_statuses: expected a list of Jira statuses")
    prd_signed = tuple(x.strip() for x in signed_raw if x.strip())
    ekb_url = str(raw.get("ekb_url") or "").strip()
    if ekb_url:
        ekb_url = _http_url(ekb_url, "releases.ekb_url")
    ca_raw = str(raw.get("ekb_ca_file") or "").strip()
    ca_file = ""
    if ca_raw:
        ca_path = Path(ca_raw).expanduser()
        if not ca_path.is_absolute() and base_dir is not None:
            ca_path = base_dir / ca_path
        if not ca_path.is_file():
            raise ConfigError(f"releases.ekb_ca_file does not exist: {ca_raw}")
        ca_file = str(ca_path)
    verify = raw.get("ekb_verify_ssl", True)
    if not isinstance(verify, bool):
        raise ConfigError("releases.ekb_verify_ssl: expected true or false")

    return ReleasesConfig(
        project=project, poll_interval_minutes=interval, versions=tuple(versions),
        managers=tuple(managers), stages=stages, auto=auto, version_pattern=pattern,
        max_releases=max_releases, ekb_url=ekb_url, ekb_ca_file=ca_file, ekb_verify_ssl=verify,
        org_refresh_hours=org_hours, prd_pattern=prd_pattern, prd_signed_statuses=prd_signed,
        **fields,
    )


def _parse_models(raw: object) -> tuple[ModelChoice, ...]:
    """``models:`` — a list of model ids, or of ``{id, label}`` mappings."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("models: expected a list of model ids")
    out: list[ModelChoice] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        ctx = f"models[{i}]"
        raw_id, raw_label = (entry.get("id"), entry.get("label")) if isinstance(entry, dict) \
            else (entry, None)
        if not isinstance(raw_id, (str, int, float)) or isinstance(raw_id, bool):
            raise ConfigError(f"{ctx}: missing model id")
        model_id = str(raw_id).strip()
        label = str(raw_label).strip() if isinstance(raw_label, (str, int, float)) else ""
        if not model_id:
            raise ConfigError(f"{ctx}: missing model id")
        if any(c.isspace() for c in model_id):
            raise ConfigError(f"{ctx}: {model_id!r} — a model id has no spaces")
        if model_id in seen:
            raise ConfigError(f"{ctx}: {model_id!r} is listed twice")
        seen.add(model_id)
        # "fireworks_ai/glm-5p3" reads as "glm-5p3": the provider prefix is the
        # same on every entry and the picker is narrow.
        out.append(ModelChoice(id=model_id, label=label or model_id.rsplit("/", 1)[-1]))
    return tuple(out)


_AUTH_KEYS = frozenset({"mode", "session_days", "trusted_proxies", "oidc"})
_OIDC_KEYS = frozenset({
    "issuer", "client_id", "label", "audience", "redirect_uri", "allowed_domains", "admins",
    "auto_create", "password_login",
})


def _parse_oidc(raw: object, mode: str) -> OidcConfig:
    if raw is None:
        if mode == "oidc":
            raise ConfigError("auth.mode oidc needs auth.oidc: issuer and client_id")
        return OidcConfig()
    if not isinstance(raw, dict):
        raise ConfigError("auth.oidc: expected a mapping")
    _reject_unknown(raw, _OIDC_KEYS, "auth.oidc")
    issuer = str(raw.get("issuer") or "").strip()
    client_id = str(raw.get("client_id") or "").strip()
    if mode == "oidc" and not (issuer and client_id):
        raise ConfigError("auth.oidc: issuer and client_id are both needed")
    if issuer:
        issuer = _http_url(issuer, "auth.oidc.issuer")
        if not issuer.startswith("https://"):
            raise ConfigError("auth.oidc.issuer: must be https")
        issuer = issuer.rstrip("/") + "/"
    redirect = str(raw.get("redirect_uri") or "").strip()
    if redirect:
        redirect = _http_url(redirect, "auth.oidc.redirect_uri")

    def strings(key: str) -> tuple[str, ...]:
        v = raw.get(key) or []
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            raise ConfigError(f"auth.oidc.{key}: expected a list")
        return tuple(str(x).strip().lower().lstrip("@") for x in v if str(x).strip())

    flags = {}
    for key in ("auto_create", "password_login"):
        v = raw.get(key, True)
        if not isinstance(v, bool):
            raise ConfigError(f"auth.oidc.{key}: expected true or false")
        flags[key] = v
    domains = strings("allowed_domains")
    if flags["auto_create"] and not domains:
        # new accounts can run skills on this server: never for anyone at all
        raise ConfigError("auth.oidc.allowed_domains: list your company's domains, or set "
                          "auto_create: false so only people an admin added can sign in")
    return OidcConfig(
        issuer=issuer, client_id=client_id,
        label=str(raw.get("label") or "single sign-on").strip(),
        audience=str(raw.get("audience") or "").strip(), redirect_uri=redirect,
        allowed_domains=domains, admins=strings("admins"), **flags,
    )


def _parse_auth(raw: object) -> AuthConfig:
    if raw is None:
        return AuthConfig()
    if not isinstance(raw, dict):
        raise ConfigError("auth: expected a mapping")
    _reject_unknown(raw, _AUTH_KEYS, "auth")
    mode = str(raw.get("mode", "none")).strip()
    if mode not in AUTH_MODES:
        raise ConfigError(f"auth.mode: {mode!r} — expected one of {', '.join(AUTH_MODES)}")
    days = raw.get("session_days", 14)
    if isinstance(days, bool):
        raise ConfigError("auth.session_days: expected a number of days")
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise ConfigError("auth.session_days: expected a number of days") from None
    if not 1 <= days <= 365:
        raise ConfigError("auth.session_days: between 1 and 365")
    proxies = raw.get("trusted_proxies") or []
    if not isinstance(proxies, list):
        raise ConfigError("auth.trusted_proxies: expected a list of addresses")
    return AuthConfig(
        mode=mode,
        session_days=days,
        trusted_proxies=tuple(str(p).strip() for p in proxies if str(p).strip()),
        oidc=_parse_oidc(raw.get("oidc"), mode),
    )


def _parse_waive(raw: object) -> WaiveConfig:
    if raw is None:
        return WaiveConfig()
    if not isinstance(raw, dict):
        raise ConfigError("waive: expected a mapping")
    draft = bool(raw.get("draft", True))
    labels_raw = raw.get("labels", [])
    if not isinstance(labels_raw, list):
        raise ConfigError("waive.labels: expected a list of strings")
    return WaiveConfig(draft=draft, labels=tuple(str(x) for x in labels_raw))


def _check_analysis_wiring(jenkins: JenkinsConfig, skills: tuple[SkillConfig, ...]) -> None:
    """Refuse a wiring that would silently produce no button.

    Every way this can be wrong used to show up as a strip that looked entirely
    normal and simply offered nothing — the worst way for configuration to fail,
    because there is nothing to notice and nothing to search for.
    """
    wiring = jenkins.analysis

    for skill in skills:
        # Deferred from `_parse_skill`, which cannot know what a skill is wired
        # to (see the note there). An MR skill that fetches nothing has nothing
        # to include; the wired skill is handled below.
        if skill.include_context and not skill.contexts and skill.name != wiring.skill:
            raise ConfigError(
                f"skills[{skill.name}].include_context is true but no 'context' source is "
                "set, so radar wouldn't know what to fetch. Set context: gitlab_diff or "
                "jira, or drop include_context."
            )

    if not wiring.enabled:
        # A skill radar itself gives build-analysis cosmetics to, enabled and
        # wired to nothing, is a button on every merge-request row running a
        # command written for a build. That is the shape the previous release
        # documented, so it is refused with the line that fixes it rather than
        # left to be discovered on the board.
        stray = next((s for s in skills if s.name == _ANALYSIS_NAME and s.enabled), None)
        if stray is not None:
            raise ConfigError(
                f"a skill named {_ANALYSIS_NAME!r} is enabled but nothing wires it to the "
                "CI strip, so it would appear as a button on every merge request instead. "
                "Point at it from the jenkins block:\n\n"
                "  jenkins:\n"
                "    analysis:\n"
                "      enabled: true\n"
                f"      skill: {_ANALYSIS_NAME}\n\n"
                "or rename the skill if it really is a merge-request one."
            )
        return

    named = next((s for s in skills if s.name == wiring.skill), None)
    if named is None:
        available = ", ".join(s.name for s in skills) or "none are declared"
        raise ConfigError(
            f"jenkins.analysis.skill: no skill named {wiring.skill!r} — the 'skills' "
            f"list has {available}"
        )
    if not named.enabled:
        raise ConfigError(
            f"jenkins.analysis.skill names {wiring.skill!r}, but that skill has "
            "enabled: false, so the analyse button would have nothing to run. Enable the "
            "skill, or set jenkins.analysis.enabled: false."
        )
    if named.checkout == "worktree":
        # A worktree is made from a merge request's ref at its head commit, and a
        # build analysis has no merge request.
        raise ConfigError(
            f"jenkins.analysis.skill names {wiring.skill!r}, which uses 'checkout: "
            "worktree' — that needs a merge request to make a worktree of, and this skill "
            "analyses a build. Use a plain 'source:' checkout."
        )
    if not jenkins.jobs:
        raise ConfigError(
            "jenkins.analysis is enabled but no jenkins.jobs are configured, so there is "
            "no chip for the analyse button to appear on."
        )

    # Settings that describe a merge-request skill and do nothing here. Refused
    # rather than ignored: a value radar reads and disregards is indistinguish-
    # able from one it honours until someone depends on it.
    inert = [
        name
        for name, is_set in (
            ("context", bool(named.contexts)),
            ("include_context", named.include_context),
            ("stores_result", named.stores_result),
        )
        if is_set
    ]
    if inert:
        raise ConfigError(
            f"jenkins.analysis.skill names {wiring.skill!r}, which sets "
            f"{', '.join(inert)} — those describe a merge-request skill and do nothing "
            "for a build analysis. Being named here is what gets this skill the build's "
            "commits and console log, and its answer is always saved against the build "
            "number. Remove them."
        )


def _check_deslopify_wiring(
    wiring: DeslopifyConfig, skills: tuple[SkillConfig, ...], jenkins: JenkinsConfig
) -> None:
    """Refuse a polish wiring that would produce no button, or a wrong one.

    Same failure mode as the analyse button, and the same answer: every way of
    getting this wrong showed up as a panel that looked entirely normal and
    simply offered nothing to click.
    """
    if not wiring.enabled:
        # A skill called `deslopify`, enabled, wired to nothing, is a button on
        # every merge-request row running a command that expects an answer to
        # rewrite and would be handed none. `config.example.yaml` ships that
        # skill with `enabled: false`, so turning it on and leaving the block
        # commented out is the likeliest way into this — refused with the line
        # that fixes it rather than left to be found on the board.
        stray = next((s for s in skills if s.name == _DESLOPIFY_NAME and s.enabled), None)
        if stray is not None:
            raise ConfigError(
                f"a skill named {_DESLOPIFY_NAME!r} is enabled but nothing wires it to the "
                "polish button, so it would appear as a button on every merge request "
                "instead. Point at it from the deslopify block:\n\n"
                "  deslopify:\n"
                "    enabled: true\n"
                f"    skill: {_DESLOPIFY_NAME}\n\n"
                "or rename the skill if it really is a merge-request one."
            )
        return

    named = next((s for s in skills if s.name == wiring.skill), None)
    if named is None:
        available = ", ".join(s.name for s in skills) or "none are declared"
        raise ConfigError(
            f"deslopify.skill: no skill named {wiring.skill!r} — the 'skills' list has "
            f"{available}"
        )
    if not named.enabled:
        raise ConfigError(
            f"deslopify.skill names {wiring.skill!r}, but that skill has enabled: false, "
            "so the polish button would have nothing to run. Enable the skill, or set "
            "deslopify.enabled: false."
        )
    if named.pipeline:
        raise ConfigError(
            f"deslopify.skill names {wiring.skill!r}, which is a pipeline — polishing is "
            "one pass over one answer. Name a skill with a command."
        )
    if jenkins.analysis.enabled and named.name == jenkins.analysis.skill:
        raise ConfigError(
            f"deslopify.skill and jenkins.analysis.skill both name {wiring.skill!r}. One "
            "reads a broken build, the other rewrites an answer that already exists — a "
            "skill cannot be handed both on the same stdin. Use two skills."
        )
    if named.checkout == "worktree":
        # A worktree is made from a merge request's ref, and a polish run is
        # about a piece of text that may have come from a build.
        raise ConfigError(
            f"deslopify.skill names {wiring.skill!r}, which uses 'checkout: worktree' — "
            "that needs a merge request to make a worktree of, and this skill rewrites "
            "text that may have come from a build. Use a plain 'source:' checkout."
        )

    # Settings that describe a board skill and do nothing here — refused rather
    # than read and disregarded (see `_check_analysis_wiring` for the same rule).
    inert = [
        name
        for name, is_set in (
            ("context", bool(named.contexts)),
            ("include_context", named.include_context),
            ("stores_result", named.stores_result),
        )
        if is_set
    ]
    if inert:
        raise ConfigError(
            f"deslopify.skill names {wiring.skill!r}, which sets {', '.join(inert)} — "
            "those describe a merge-request skill and do nothing for a polish run. Being "
            "named here is what gets this skill the answer to rewrite, on stdin, and its "
            "own answer is always saved against the run it polished. Remove them."
        )


def _check_pipelines(
    skills: tuple[SkillConfig, ...], jenkins: JenkinsConfig,
    deslopify: DeslopifyConfig | None = None,
) -> tuple[SkillConfig, ...]:
    """Resolve every pipeline against the skills it names, and set its budget.

    Deferred from ``_parse_pipeline`` because a step may be declared after the
    pipeline that runs it. The budget is derived rather than trusted: each step
    stops on its own timeout and nothing stops it sooner, so the longest a run
    can take is the slowest step of each stage, summed — and a smaller figure
    would be a countdown that reaches zero while the review is still working.
    """
    by_name = {s.name: s for s in skills}
    analyser = jenkins.analysis.skill if jenkins.analysis.enabled else ""
    polisher = deslopify.skill if deslopify is not None and deslopify.enabled else ""
    out: list[SkillConfig] = []
    for skill in skills:
        if not skill.pipeline:
            out.append(skill)
            continue
        ctx = f"skills[{skill.name}]"
        if skill.name == analyser:
            raise ConfigError(
                f"jenkins.analysis.skill names {skill.name!r}, which is a pipeline — the "
                "analyse button runs one skill over one build. Name a skill with a command."
            )
        if skill.name == polisher:
            # Also refused by `_check_deslopify_wiring`; caught here too so the
            # message names the pipeline being declared rather than the wiring.
            raise ConfigError(
                f"deslopify.skill names {skill.name!r}, which is a pipeline — polishing is "
                "one pass over one answer. Name a skill with a command."
            )
        budget = 0
        for stage in skill.pipeline:
            slowest = 0
            for step in stage:
                target = by_name.get(step)
                if target is None:
                    available = ", ".join(s.name for s in skills if s is not skill)
                    raise ConfigError(
                        f"{ctx}.pipeline: no skill named {step!r} — the 'skills' list has "
                        f"{available or 'nothing else'}"
                    )
                if target.pipeline:
                    raise ConfigError(
                        f"{ctx}.pipeline: {step!r} is itself a pipeline, and pipelines do "
                        "not nest. List its stages here instead."
                    )
                if not target.command:
                    raise ConfigError(
                        f"{ctx}.pipeline: {step!r} has no command, so that step would have "
                        "nothing to run"
                    )
                if step == analyser:
                    raise ConfigError(
                        f"{ctx}.pipeline: {step!r} is the skill jenkins.analysis.skill names. "
                        "It analyses a build, and a pipeline runs for a merge request, so it "
                        "would start with no build to read."
                    )
                if step == polisher:
                    raise ConfigError(
                        f"{ctx}.pipeline: {step!r} is the skill deslopify.skill names. It "
                        "rewrites an answer it is handed on stdin, and a step is given the "
                        "merge request instead, so it would start with nothing to rewrite. "
                        "The polish button is offered on a finished run, which is where a "
                        "pipeline's own answer gets one too."
                    )
                slowest = max(slowest, target.timeout_seconds)
            budget += slowest
        if skill.timeout_seconds and skill.timeout_seconds < budget:
            raise ConfigError(
                f"{ctx}.timeout_seconds is {skill.timeout_seconds}, but its steps may take "
                f"up to {budget}s (the slowest step of each stage, summed). Each step stops "
                "on its own timeout, not the pipeline's — raise it to at least "
                f"{budget}, or leave it out and radar uses {budget}."
            )
        out.append(replace(skill, timeout_seconds=max(skill.timeout_seconds, budget)))
    return tuple(out)


def load_config(path: str | Path) -> Config:
    """Load and validate config.yaml, raising ConfigError with context."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"config file not found: {path}\n"
            "Copy config.example.yaml to config.yaml and edit it."
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")

    gitlab_raw = _require(raw, "gitlab", "config")
    if not isinstance(gitlab_raw, dict):
        raise ConfigError("gitlab: expected a mapping")
    projects_raw = _require(gitlab_raw, "projects", "gitlab")
    if not isinstance(projects_raw, list) or not projects_raw:
        raise ConfigError("gitlab.projects: expected a non-empty list of project paths or IDs")
    projects = [str(p) for p in projects_raw]
    poll_interval = gitlab_raw.get("poll_interval_minutes", 10)
    try:
        poll_interval = int(poll_interval)
    except (TypeError, ValueError):
        raise ConfigError("gitlab.poll_interval_minutes: expected an integer") from None
    if poll_interval < 1:
        raise ConfigError("gitlab.poll_interval_minutes: must be >= 1")

    db_raw = raw.get("database") or {}
    if not isinstance(db_raw, dict):
        raise ConfigError("database: expected a mapping")
    database_path = Path(str(db_raw.get("path", "radar.db")))

    calendar = _parse_calendar(_require(raw, "calendar", "config"))
    slas = _parse_slas(_require(raw, "slas", "config"))
    waive = _parse_waive(raw.get("waive"))
    # Paths in the file (`file:` inputs, working_dir, related sources, the
    # gateway's config_dir) are written relative to the config that names them.
    base_dir = path.resolve().parent
    gateway = _parse_gateway(raw.get("gateway"), "gateway", base_dir)
    skills = _parse_skills(raw, base_dir, gateway)
    jira = _parse_jira(raw.get("jira"))
    jenkins = _parse_jenkins(raw.get("jenkins"))
    deslopify = _parse_deslopify(raw.get("deslopify"))
    teams = _parse_teams(raw.get("teams"))
    models = _parse_models(raw.get("models"))
    auth = _parse_auth(raw.get("auth"))
    releases = _parse_releases(raw.get("releases"), base_dir)
    gamification = raw.get("gamification") or {}
    if not isinstance(gamification, dict):
        raise ConfigError("gamification: expected a mapping")

    skills = _check_pipelines(skills, jenkins, deslopify)
    _check_analysis_wiring(jenkins, skills)
    _check_deslopify_wiring(deslopify, skills, jenkins)

    return Config(
        gitlab=GitLabSettings(projects=projects, poll_interval_minutes=poll_interval),
        database_path=database_path,
        calendar=calendar,
        slas=slas,
        waive=waive,
        skills=skills,
        jira=jira,
        teams=teams,
        gamification=gamification,
        jenkins=jenkins,
        deslopify=deslopify,
        models=models,
        gateway=gateway,
        auth=auth,
        releases=releases,
        path=path.resolve(),
    )


def gitlab_credentials() -> tuple[str, str]:
    """Read GitLab URL and token from the environment.

    Returns (url, token). Raises ConfigError if either is missing. The token is
    never logged or persisted.
    """
    url = os.environ.get("GITLAB_URL", "").strip()
    token = os.environ.get("GITLAB_TOKEN", "").strip()
    missing = [name for name, val in (("GITLAB_URL", url), ("GITLAB_TOKEN", token)) if not val]
    if missing:
        raise ConfigError(
            "missing environment variable(s): "
            + ", ".join(missing)
            + "\nSet GITLAB_URL (e.g. https://gitlab.example.com) and GITLAB_TOKEN "
            "(a personal access token with the read_api scope)."
        )
    return url, token


def jenkins_credentials() -> tuple[str, str] | None:
    """Jenkins API login from the environment, or None for an anonymous read.

    Returns (user, api_token) only when both are set: anonymous read access is
    how most internal Jenkins instances are configured, and radar only ever
    reads. Unlike GitLab, the *URL* is not read from here — a job URL is an
    identifier rather than a secret, it belongs next to the job it names in
    config.yaml, and JENKINS_URL is a name Jenkins sets inside its own agents.
    """
    user = os.environ.get("JENKINS_USER", "").strip()
    secret = os.environ.get("JENKINS_TOKEN", "").strip()
    return (user, secret) if user and secret else None


def jira_credentials() -> tuple[str, str, str]:
    """Read Jira Cloud credentials from the environment for backend fetches.

    Returns (base_url, email, api_token). Raises ConfigError if any is missing.
    Jira Cloud REST uses HTTP Basic auth with the account email + an API token.
    Secrets are never logged or persisted.
    """
    base_url = os.environ.get("JIRA_BASE_URL", "").strip()
    email = os.environ.get("JIRA_EMAIL", "").strip()
    token = os.environ.get("JIRA_API_TOKEN", "").strip()
    missing = [
        name
        for name, val in (
            ("JIRA_BASE_URL", base_url),
            ("JIRA_EMAIL", email),
            ("JIRA_API_TOKEN", token),
        )
        if not val
    ]
    if missing:
        raise ConfigError(
            "missing environment variable(s): "
            + ", ".join(missing)
            + "\nSet JIRA_BASE_URL (e.g. https://yourco.atlassian.net), JIRA_EMAIL, and "
            "JIRA_API_TOKEN (create one at id.atlassian.com → Security → API tokens)."
        )
    return base_url, email, token
