"""The Settings page's view of config.yaml: every block, its fields, and saving.

The page edits what config.yaml says, not what the running radar resolved. A
save is checked by ``load_config`` itself — the same checks as ``radar
validate`` — against a temporary copy next to the real file (relative paths
resolve the same), and only a config that loads is written. It is written back
with ruamel.yaml, so the file's comments and key order survive; the previous
file stays as config.yaml.bak, and the audit log keeps who changed what with
the diff. radar reads config.yaml once, at start: a saved change applies after
a restart (the page's Restart button).

The schema below names every key ``config.load_config`` reads. A key the form
does not know (a newer radar's, a typo) is kept as it is: the browser edits the
fields it knows inside the original value and sends the rest back untouched,
and the merge only touches what changed. The whole file is also editable as
YAML, for anything the form cannot say.
"""

from __future__ import annotations

import difflib
import hashlib
import io
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .config import AUTH_MODES, DEFAULT_LOG_TAIL_LINES, Config, ConfigError, load_config

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# ------------------------------------------------------------------ the schema
#
# A field: {key, label, help, type, ...}. Types:
#   str, text (multi-line), int, float, bool, choice (choices), list (strings,
#   one per line; `choices` makes it a set of checkboxes), map (string ->
#   string), yaml (any YAML value, for shapes with several spellings), object
#   (fields), objects (a list of objects; `scalar` names the one key an entry
#   may be written as on its own), keyed (a mapping name -> object), stages (a
#   pipeline: one stage per line, names separated by commas run in parallel).
# `default` is what radar uses when the key is absent; an emptied field removes
# the key, so the default applies again.


def _f(key: str, label: str, type_: str = "str", help_: str = "", **extra: Any) -> dict:
    return {"key": key, "label": label, "type": type_, "help": help_, **extra}


GATEWAY_FIELDS = [
    _f("base_url", "Gateway URL", "str",
       "Where model calls go, e.g. https://llm.example.com. radar pins every claude "
       "command to it, so a repository's own .claude/settings.json cannot redirect it."),
    _f("config_dir", "Claude config folder", "str",
       "The Claude Code config folder whose settings carry the gateway token, e.g. "
       "~/.claude-llmlabs. Relative paths are relative to config.yaml."),
]

SKILL_FIELDS = [
    _f("name", "Name", "str", "The URL slug: lowercase letters, digits, '-' or '_'. Runs are "
       "recorded under it, so renaming starts a new history.", required=True),
    _f("label", "Label", "str", "The panel heading. Default: the name."),
    _f("button", "Button text", "str", "The board button. Default: the label."),
    _f("icon", "Icon", "str", "An emoji for the button.", default="▶"),
    _f("enabled", "Enabled", "bool", "Off: no button on the board.", default=False),
    _f("command", "Command", "text",
       "The command line, a template over the merge request: {web_url} {mr_iid} "
       "{project_id} {source_branch} {target_branch} {title} {author} {jira_keys} "
       "{jira_keys_csv} {head_sha} {source_root}, {source_<name>} for a related source, "
       "and {jenkins_job} {build_number} {build_url} for a build analysis. "
       "Runs on the server as radar's user.", group="Command"),
    _f("pipeline", "Pipeline", "stages",
       "Instead of a command: other skills, one stage per line. Names on one line, "
       "separated by commas, run in parallel; each stage sees what earlier ones said.",
       group="Command"),
    _f("timeout_seconds", "Timeout (s)", "int", "How long a run may take.", default=600,
       group="Command"),
    _f("timeout_grace_seconds", "Grace after the timeout (s)", "int",
       "The run is held this long past its timeout, so someone can give it more time "
       "or stop it. 0 stops it on the deadline.", default=300, group="Command"),
    _f("working_dir", "Working folder", "str",
       "Where the command runs. Not with checkout: worktree.", group="Where it runs"),
    _f("source", "Source checkout", "yaml",
       "The project's code: a folder, or a mapping of GitLab project -> folder with an "
       "optional `default:`, or a directive such as {env: HUB_BACKEND_DIR}.",
       group="Where it runs"),
    _f("checkout", "Checkout", "choice",
       "worktree: each run gets its own detached worktree of the source at the merge "
       "request's head commit. none: the source folder as it is.",
       choices=["none", "worktree"], default="none", group="Where it runs"),
    _f("remote", "Git remote", "str", "Where the merge request ref is fetched from.",
       default="origin", group="Where it runs"),
    _f("related_sources", "Related repositories", "keyed",
       "Other repositories the skill may read, each reachable in the command as "
       "{source_<name>}. `about` tells the agent when to open it.",
       fields=[
           _f("path", "Folder", "str", required=True),
           _f("about", "When to read it", "text"),
           _f("ref", "Pin to ref", "str",
              "A branch template, e.g. {target_branch}. Empty: as checked out."),
           _f("remote", "Remote", "str", default="origin"),
       ],
       group="Where it runs"),
    _f("include_context", "Pipe context on stdin", "bool",
       "Fetch the context below and send it to the command on stdin.", default=False,
       group="Context"),
    _f("context", "Context", "list", "What to pipe: the merge request diff, the Jira tickets.",
       choices=["gitlab_diff", "jira"], group="Context"),
    _f("inputs", "Inputs", "yaml",
       "Other values the skill needs: name -> a literal, {env: NAME} or {file: path}, "
       "optionally with required: true / secret: true.", group="Context"),
    _f("stores_result", "Keep the result", "bool",
       "Save the answer so the board can re-open it.", default=False, group="Context"),
    _f("env", "Environment", "map",
       "Variables for this skill's process. Credentials are refused here.",
       group="Environment"),
    _f("env_unset", "Variables to drop", "list",
       "Names the process must not inherit.", group="Environment"),
    _f("gateway", "Gateway for this skill", "object",
       "Overrides the top-level gateway for this skill only.", fields=GATEWAY_FIELDS,
       group="Environment"),
]

JOB_FIELDS = [
    _f("name", "Name", "str", "The chip's label. Default: the job's last path segment."),
    _f("path", "Path", "str",
       "Under jenkins.base_url (or inside each version folder), folders separated by /."),
    _f("url", "URL", "str", "The full job URL instead of a path (not with versions)."),
]

SECTIONS: list[dict[str, Any]] = [
    {
        "id": "gitlab", "title": "GitLab", "root": "gitlab", "type": "object",
        "intro": "Which projects radar watches. The URL and token come from GITLAB_URL and "
                 "GITLAB_TOKEN in the environment, never from this file.",
        "fields": [
            _f("projects", "Projects", "list", "Project paths (group/name) or numeric ids.",
               required=True),
            _f("poll_interval_minutes", "Poll every (min)", "int", default=10),
        ],
    },
    {
        "id": "calendar", "title": "Business hours", "root": "calendar", "type": "object",
        "intro": "SLA clocks run only inside these hours, in each reviewer's timezone.",
        "fields": [
            _f("workdays", "Workdays", "list", choices=WEEKDAYS, required=True),
            _f("work_hours", "Work hours", "object", fields=[
                _f("start", "Start", "str", "HH:MM", required=True),
                _f("end", "End", "str", "HH:MM", required=True),
            ]),
            _f("default_timezone", "Default timezone", "str",
               "An IANA name, e.g. America/New_York.", required=True),
            _f("reviewer_timezones", "Reviewer timezones", "map",
               "GitLab username -> IANA timezone, for reviewers outside the default."),
        ],
    },
    {
        "id": "slas", "title": "SLA rules", "root": "slas", "type": "objects",
        "intro": "The first rule that matches a merge request sets its budgets, in business "
                 "hours. Keep a last rule with an empty match as the default.",
        "fields": [
            _f("match", "Match", "object", "Empty: every merge request.", fields=[
                _f("target_branch", "Target branch", "str", "A glob, e.g. main/*."),
                _f("labels", "Labels", "list", "All of these labels."),
            ]),
            _f("first_response_business_hours", "First response (h)", "float", required=True),
            _f("approval_business_hours", "Approval (h)", "float", required=True),
            _f("assignment_business_hours", "Finding a reviewer (h)", "float",
               "Empty: MRs with no reviewers are not tracked. Set it on every rule or none."),
        ],
        "title_key": "match",
    },
    {
        "id": "waive", "title": "Waivers", "root": "waive", "type": "object",
        "intro": "Merge requests whose clocks do not run.",
        "fields": [
            _f("draft", "Waive drafts", "bool", default=True),
            _f("labels", "Waive labels", "list"),
        ],
    },
    {
        "id": "teams", "title": "Teams", "root": "teams", "type": "objects",
        "intro": "Named groups of GitLab usernames, for the board's filters.",
        "fields": [
            _f("name", "Name", "str", required=True),
            _f("members", "Members", "list", "GitLab usernames.", required=True),
        ],
        "title_key": "name",
    },
    {
        "id": "models", "title": "Models", "root": "models", "type": "objects",
        "intro": "The models the board's picker offers. Empty: no picker; each run uses the "
                 "model its command's settings name.",
        "fields": [
            _f("id", "Model id", "str", required=True),
            _f("label", "Label", "str", "Default: the id without its provider prefix."),
        ],
        "title_key": "id",
        "scalar": "id",
    },
    {
        "id": "gateway", "title": "Gateway", "root": "gateway", "type": "object",
        "intro": "Where every skill's model calls go, unless a skill names its own.",
        "fields": GATEWAY_FIELDS,
    },
    {
        "id": "skills", "title": "Skills", "root": "skills", "type": "objects",
        "intro": "The board's buttons. Each runs a command on this server, as radar's user, "
                 "for a merge request (or a pipeline of other skills).",
        "fields": SKILL_FIELDS,
        "title_key": "name",
    },
    {
        "id": "deslopify", "title": "Polish", "root": "deslopify", "type": "object",
        "intro": "The panel's polish button: a skill that rewrites a finished answer for "
                 "sending to a person.",
        "fields": [
            _f("enabled", "Enabled", "bool", default=False),
            _f("skill", "Skill", "str", "One of the skills above."),
            _f("destination", "Destination", "str", "Who the rewrite is for."),
        ],
    },
    {
        "id": "jira", "title": "Jira", "root": "jira", "type": "object",
        "intro": "Ticket links on the board. The login for fetches comes from JIRA_BASE_URL, "
                 "JIRA_EMAIL and JIRA_API_TOKEN in the environment.",
        "fields": [
            _f("base_url", "Jira URL", "str", "For browse links, e.g. https://x.atlassian.net."),
            _f("project_keys", "Project keys", "list", "Only these keys are recognised."),
        ],
    },
    {
        "id": "jenkins", "title": "Jenkins", "root": "jenkins", "type": "object",
        "intro": "The CI strip above the board. The login, if any, comes from JENKINS_USER "
                 "and JENKINS_TOKEN in the environment.",
        "fields": [
            _f("base_url", "Jenkins URL", "str"),
            _f("poll_interval_seconds", "Poll every (s)", "int", "At least 15.", default=60),
            _f("verify_ssl", "Verify TLS", "bool", default=True),
            _f("log_tail_lines", "Log lines for analysis", "int",
               default=DEFAULT_LOG_TAIL_LINES),
            _f("analysis", "Analyse button", "object", fields=[
                _f("enabled", "Enabled", "bool", default=False),
                _f("skill", "Skill", "str", "The skill that explains a broken build."),
            ]),
            _f("versions", "Versions", "objects",
               "Release folders holding the same jobs; each job below is watched in each.",
               fields=[
                   _f("name", "Name", "str", required=True),
                   _f("path", "Path", "str"),
                   _f("url", "URL", "str"),
               ], title_key="name"),
            _f("jobs", "Jobs", "objects", fields=JOB_FIELDS, title_key="name"),
        ],
    },
    {
        "id": "releases", "title": "Releases", "root": "releases", "type": "object",
        "intro": "The Releases page: a timeline per Jira version with each manager's delivery "
                 "health. A release's tickets are those whose fixVersion or External Release "
                 "names it; its milestones come from the Phases on its Jira release page. "
                 "Uses the Jira login from JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN.",
        "fields": [
            _f("project", "Jira project", "str", "The project key, e.g. HUB. Empty: no page."),
            _f("poll_interval_minutes", "Read Jira every (min)", "int", "At least 5.", default=15),
            _f("auto", "Find releases in Jira", "bool",
               "Every unreleased version whose name matches the pattern, nearest first. A "
               "release added in Jira appears on the next read.", default=True),
            _f("version_pattern", "Release name pattern", "str", "A regular expression.",
               default=r"^\d{4}\.\d+\.\d+$"),
            _f("max_releases", "Releases shown", "int", "1 to 12.", default=4),
            _f("ekb_url", "EKB MCP URL", "str",
               "Managers come from EKB's org chart, e.g. https://ekb.example/mcp. The token is "
               "EKB_MCP_TOKEN in the environment."),
            _f("ekb_ca_file", "EKB CA certificate", "str",
               "A PEM file to trust for EKB's certificate (EKB signs its own)."),
            _f("ekb_verify_ssl", "Verify EKB's certificate", "bool", default=True),
            _f("org_refresh_hours", "Re-read the org chart every (h)", "int", default=6),
            _f("versions", "Pinned releases", "objects",
               "Optional. A release to show even if it is not found by itself, or whose dates "
               "to override. Dates come from the release page's Phases in Jira; one entered "
               "here (YYYY-MM-DD) wins.",
               fields=[
                   _f("name", "Jira version", "str", "e.g. 2027.1.0", required=True),
                   _f("kick_off", "Kick off", "str", "Default: Phases' development start."),
                   _f("feature_freeze", "Feature freeze", "str"),
                   _f("code_freeze", "Code freeze", "str"),
                   _f("internal_release", "Internal release", "str"),
                   _f("release", "Release", "str", "Default: Phases' release date."),
               ], title_key="name", scalar="name"),
            _f("managers", "Manager overrides", "objects",
               "Optional. Who reports to whom comes from EKB's org chart; a person listed here "
               "goes under this manager instead (Jira display names).",
               fields=[
                   _f("name", "Manager", "str", required=True),
                   _f("members", "People", "list", "Jira display names, one per line."),
               ], title_key="name"),
            _f("stages", "Stages", "object",
               "Which Jira statuses are which stage. A status listed nowhere falls back on "
               "its Jira category. Moving a status into one stage takes it out of the others.",
               fields=[
                   _f("todo", "To do", "list"),
                   _f("dev", "In progress", "list"),
                   _f("verify", "With QA", "list", "The ticket has moved to its QA owner."),
                   _f("done", "Done", "list"),
               ]),
            _f("prd_signed_statuses", "PRD signed off at", "list",
               "Epic statuses that mean the PRD is signed off (past Product & Engineering "
               "Alignment). Any epic with work in progress or done counts too.",
               default=["Ready for Development"]),
            _f("prd_pattern", "PRD file name", "str",
               "A regular expression: a file uploaded to an epic whose name matches is its PRD.",
               default=r"(?i)(^|[^a-z])(prd|requirements?)([^a-z]|$)"),
            _f("qa_field", "QA owner field", "str", default="customfield_10072"),
            _f("external_release_field", "External Release field", "str",
               default="customfield_10116"),
            _f("team_field", "Team field", "str", default="customfield_10001"),
            _f("owner_field", "Owner field", "str",
               "When a ticket's assignee is not an engineer on the org chart (an epic "
               "assigned to an executive or product manager), it goes to its Owner or "
               "its Engineering Contact, whichever is an engineer; if both are, the one "
               "who is not a manager.",
               default="customfield_10157"),
            _f("engineering_contact_field", "Engineering Contact field", "str",
               default="customfield_10183"),
        ],
    },
    {
        "id": "auth", "title": "Sign-in", "root": "auth", "type": "object",
        "intro": "none: no sign-in (one person's machine). password: radar's own accounts, "
                 "managed under Users. oidc: sign in with the company's OpenID Connect "
                 "provider (e.g. Auth0); accounts are made at first sign-in for the allowed "
                 "domains. Turning sign-in off on a server opens "
                 "radar to anyone who can reach it.",
        "fields": [
            _f("mode", "Mode", "choice", choices=list(AUTH_MODES), default="none"),
            _f("session_days", "Sign-in lasts (days)", "int", default=14),
            _f("trusted_proxies", "Trusted proxies", "list",
               "Addresses of the reverse proxy in front of radar: their X-Forwarded-For "
               "and X-Forwarded-Proto are believed."),
            _f("oidc", "Single sign-on (mode oidc)", "object",
               "radar as a Regular Web Application in Auth0. Its client secret is "
               "RADAR_OIDC_CLIENT_SECRET in the environment, never here.", fields=[
                   _f("issuer", "Issuer", "str", "The Auth0 tenant, e.g. "
                      "https://your-tenant.auth0.com/"),
                   _f("client_id", "Client ID", "str"),
                   _f("label", "Button label", "str", "Sign in with ...",
                      default="single sign-on"),
                   _f("allowed_domains", "E-mail domains let in", "list",
                      "Empty: anyone the tenant vouches for."),
                   _f("admins", "Admins", "list",
                      "E-mail addresses made admins when they sign in."),
                   _f("auto_create", "Make an account at first sign-in", "bool", default=True),
                   _f("password_login", "radar passwords still work", "bool",
                      "A way in if the provider is down.", default=True),
                   _f("redirect_uri", "Callback URL", "str",
                      "Default: https://<this host>/oauth2/callback — register it in Auth0."),
                   _f("audience", "Audience", "str", "Only if an API token is wanted."),
               ]),
        ],
    },
    {
        "id": "database", "title": "Database", "root": "database", "type": "object",
        "intro": "Where radar keeps its data. Moving it starts an empty database: copy the "
                 "file first.",
        "fields": [_f("path", "Database file", "str", default="radar.db")],
    },
    {
        "id": "gamification", "title": "Gamification", "root": "gamification", "type": "yaml",
        "intro": "Reserved for a later phase; carried as written.",
    },
]

ROOTS = {s["root"]: s for s in SECTIONS}


# ------------------------------------------------------------------ YAML-typed fields
#
# The browser has no YAML parser, so a `yaml` field travels as its text:
# {"__yaml__": "<text>"} both ways, parsed here before anything is written.

YAML_MARK = "__yaml__"


def _dump_yaml(value: Any) -> str:
    if value is None:
        return ""
    text = yaml.safe_dump(value, sort_keys=False, allow_unicode=True, default_flow_style=False)
    # a bare scalar is dumped with a document-end marker nobody wrote
    return text[: -len("...\n")] if text.endswith("\n...\n") else text


def _encode(field: dict, value: Any) -> Any:
    kind = field["type"]
    if kind == "yaml":
        return {YAML_MARK: _dump_yaml(value)}
    subs = field.get("fields") or []
    if kind == "object" and isinstance(value, dict):
        return _encode_obj(subs, value)
    if kind == "objects" and isinstance(value, list):
        return [_encode_obj(subs, v) if isinstance(v, dict) else v for v in value]
    if kind == "keyed" and isinstance(value, dict):
        return {k: _encode_obj(subs, v) if isinstance(v, dict) else v for k, v in value.items()}
    return value


def _encode_obj(fields: list[dict], value: dict) -> dict:
    by_key = {f["key"]: f for f in fields}
    return {k: _encode(by_key[k], v) if k in by_key else v for k, v in value.items()}


def decode(value: Any, where: str = "") -> Any:
    """Replace every {"__yaml__": text} with the value the text says."""
    if isinstance(value, dict):
        if list(value) == [YAML_MARK]:
            text = str(value[YAML_MARK] or "")
            if not text.strip():
                return None
            try:
                return yaml.safe_load(text)
            except yaml.YAMLError as exc:
                field = where or "a YAML field"
                raise SettingsError([f"{field}: not valid YAML ({exc})"]) from None
        out = {}
        for k, v in value.items():
            got = decode(v, f"{where}.{k}" if where else str(k))
            if got is not None or not (isinstance(v, dict) and list(v) == [YAML_MARK]):
                out[k] = got
        return out
    if isinstance(value, list):
        return [decode(v, f"{where}[{i}]") for i, v in enumerate(value)]
    return value


# ------------------------------------------------------------------ reading


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def view(path: Path) -> dict[str, Any]:
    """Everything the page needs: the schema, the file's values per block, the
    text as a whole, and its digest (to refuse saving over someone else's save)."""
    text = read_text(path)
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    known = set(ROOTS)
    return {
        "sections": SECTIONS,
        "values": {s["root"]: _encode(s, raw.get(s["root"])) for s in SECTIONS},
        "present": [s["root"] for s in SECTIONS if s["root"] in raw],
        "unknown": sorted(str(k) for k in raw if k not in known),
        "text": text,
        "digest": digest(text),
        "path": str(path),
    }


def env_status() -> list[dict[str, Any]]:
    """The environment radar reads its credentials from: set or not, never the value."""
    names = [
        ("GITLAB_URL", "GitLab URL"),
        ("GITLAB_TOKEN", "GitLab token (read_api)"),
        ("JIRA_BASE_URL", "Jira URL (fetches)"),
        ("JIRA_EMAIL", "Jira e-mail"),
        ("JIRA_API_TOKEN", "Jira API token"),
        ("JENKINS_USER", "Jenkins user"),
        ("JENKINS_TOKEN", "Jenkins API token"),
        ("EKB_MCP_TOKEN", "EKB MCP token (org chart for Releases)"),
        ("RADAR_OIDC_CLIENT_SECRET", "Auth0 client secret (sign-in, mode oidc)"),
    ]
    return [{"name": n, "label": label, "set": bool(os.environ.get(n, "").strip())}
            for n, label in names]


# ------------------------------------------------------------------ writing


class SettingsError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class Conflict(SettingsError):
    """config.yaml changed since the page read it."""


def _round_trip() -> YAML:
    rt = YAML()
    rt.preserve_quotes = True
    rt.width = 4096
    rt.indent(mapping=2, sequence=4, offset=2)
    return rt


def _merge(old: Any, new: Any) -> Any:
    """``new``, built by changing ``old`` in place where both are maps or lists,
    so the comments attached to what stays survive."""
    if isinstance(old, CommentedMap) and isinstance(new, dict):
        for k in [k for k in old if k not in new]:
            del old[k]
        for k, v in new.items():
            old[k] = _merge(old[k], v) if k in old else _plain(v)
        return old
    if isinstance(old, CommentedSeq) and isinstance(new, list):
        if len(old) == len(new) and all(not isinstance(v, (dict, list)) for v in new):
            for i, v in enumerate(new):
                if old[i] != v:
                    old[i] = v
            return old
        if all(isinstance(v, dict) for v in new) and all(isinstance(v, dict) for v in old):
            # entries are matched by position: reordering on the page moves values,
            # and comments stay with the slot (a fair price for keeping them at all)
            keep = min(len(old), len(new))
            for i in range(keep):
                old[i] = _merge(old[i], new[i])
            del old[keep:]
            for v in new[keep:]:
                old.append(_plain(v))
            return old
    return _plain(new)


def _plain(value: Any) -> Any:
    """A JSON value as ruamel nodes, with short scalar lists written inline."""
    if isinstance(value, dict):
        out = CommentedMap()
        for k, v in value.items():
            out[k] = _plain(v)
        return out
    if isinstance(value, list):
        seq = CommentedSeq(_plain(v) for v in value)
        if value and all(isinstance(v, (str, int, float)) and not isinstance(v, bool)
                         for v in value) and sum(len(str(v)) for v in value) < 60:
            seq.fa.set_flow_style()
        return seq
    if isinstance(value, str) and _reads_as_other(value):
        return DoubleQuotedScalarString(value)
    return value


def _reads_as_other(text: str) -> bool:
    """True when PyYAML (YAML 1.1, as radar loads config.yaml) would read this
    string, written bare, as something else: 17:30, on, no, 1e3, null..."""
    try:
        return not isinstance(yaml.safe_load(text), str)
    except yaml.YAMLError:
        return True


def _check(text: str, path: Path) -> Config:
    """Load ``text`` exactly as radar would load config.yaml at ``path``."""
    fd, tmp = tempfile.mkstemp(prefix=".settings-check-", suffix=".yaml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return load_config(tmp)
    except ConfigError as exc:
        raise SettingsError([str(exc)]) from None
    finally:
        Path(tmp).unlink(missing_ok=True)


def _diff(before: str, after: str, path: Path) -> str:
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"{path.name} (before)", tofile=f"{path.name} (after)", n=2,
    )
    out = "".join(lines)
    return out if len(out) < 20000 else out[:20000] + "\n… (diff cut at 20,000 characters)\n"


def render(path: Path, changes: dict[str, Any]) -> str:
    """config.yaml's text with each changed top-level block replaced; a block
    set to None is removed (its defaults apply)."""
    rt = _round_trip()
    text = read_text(path)
    try:
        doc = rt.load(text) if text.strip() else None
    except Exception as exc:  # ruamel raises several unrelated types
        found = str(exc)
        if "duplicate key" in found:
            # PyYAML (what radar loads with) quietly keeps the last copy; the
            # round-trip writer cannot know which one was meant, and guessing
            # would write the other one.
            key = found.split("duplicate key", 1)[1].split('"')[1:2]
            raise SettingsError([
                f"config.yaml has the key {key[0] if key else ''!r} twice at the same level; "
                "radar uses the last one. Remove the other in the YAML tab (whole file), "
                "then the form can save."
            ]) from None
        raise SettingsError([f"config.yaml cannot be read as YAML: {found}"]) from None
    if doc is None:
        doc = CommentedMap()
    if not isinstance(doc, CommentedMap):
        raise SettingsError(["config.yaml: the top level must be a mapping"])
    problems = [f"{k}: not a block radar reads" for k in changes if k not in ROOTS]
    if problems:
        raise SettingsError(problems)
    for key, value in changes.items():
        value = decode(value, key)
        if value is None or value == {} or value == []:
            if key in doc:
                del doc[key]
            continue
        doc[key] = _merge(doc[key], value) if key in doc else _plain(value)
    buf = io.StringIO()
    rt.dump(doc, buf)
    return buf.getvalue()


def save(
    path: Path,
    *,
    user: str,
    base_digest: str,
    changes: dict[str, Any] | None = None,
    text: str | None = None,
    on_audit: Any = None,
) -> tuple[Config, str]:
    """Write config.yaml from changed blocks (``changes``) or as a whole
    (``text``). Refuses, writing nothing, if the file changed since the page
    read it, or if radar would not load the result. Returns (config, diff)."""
    before = read_text(path)
    if base_digest != digest(before):
        raise Conflict([
            "config.yaml changed since this page was opened (another admin, or an edit on "
            "the server). Reload the page: your changes here are not saved."
        ])
    if text is None:
        if not changes:
            raise SettingsError(["nothing to save"])
        text = render(path, changes)
    elif not text.strip():
        raise SettingsError(["config.yaml cannot be empty"])
    if not text.endswith("\n"):
        text += "\n"
    if text == before:
        raise SettingsError(["nothing changed"])
    cfg = _check(text, path)
    diff = _diff(before, text, path)
    if path.exists():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    if on_audit is not None:
        on_audit(user, "settings.save", {
            "blocks": sorted(changes) if changes else ["(whole file)"],
            "diff": diff,
        })
    return cfg, diff


def pending(running: Config, path: Path) -> str | None:
    """Why the running radar differs from config.yaml, or None if it does not."""
    if not path.exists():
        return None
    try:
        on_disk = load_config(path)
    except ConfigError as exc:
        return f"config.yaml does not load: {str(exc).splitlines()[0]}"
    if on_disk == running:
        return None
    return "config.yaml has changes the running radar does not use yet"
