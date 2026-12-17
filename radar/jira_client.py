"""Minimal Jira Cloud REST client for backend context fetches.

Used by the QA flow to download the linked ticket(s)/epic and hand the content
to the test-plan skill, so the skill needs no Jira access of its own. Uses the
stdlib (no extra dependency) and REST API v2 (description comes back as a
readable string rather than v3's Atlassian Document Format JSON).

Auth is HTTP Basic with the account email + an API token, from the
JIRA_BASE_URL / JIRA_EMAIL / JIRA_API_TOKEN environment variables.
"""

from __future__ import annotations

import base64
import json
import urllib.parse
import urllib.request
from collections.abc import Callable

from .config import jira_credentials

_ISSUE_FIELDS = "summary,description,issuetype,status,labels,parent"


class JiraError(Exception):
    """A Jira request failed."""


class JiraClient:
    def __init__(
        self, base_url: str, email: str, token: str,
        getter: Callable[[str], dict] | None = None,
        poster: Callable[..., dict] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        cred = base64.b64encode(f"{email}:{token}".encode()).decode()
        self._auth_header = f"Basic {cred}"
        self._getter = getter or self._http_get  # injectable for tests
        self._poster = poster or self._http_post

    @classmethod
    def from_env(cls) -> JiraClient:
        base_url, email, token = jira_credentials()
        return cls(base_url, email, token)

    def _http_get(self, path: str) -> dict:
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": self._auth_header, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed base_url
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise JiraError(f"Jira {exc.code} for {path}") from None
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise JiraError(f"Jira request failed for {path}: {exc}") from None

    def _http_post(self, path: str, body: dict, headers: dict[str, str] | None = None) -> dict:
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": self._auth_header,
                "Accept": "application/json",
                "Content-Type": "application/json",
                **(headers or {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed base_url
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read().decode("utf-8"))
                detail = "; ".join(payload.get("errorMessages") or [])
            except (ValueError, AttributeError):
                pass
            suffix = f": {detail}" if detail else ""
            raise JiraError(f"Jira {exc.code} for {path}{suffix}") from None
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise JiraError(f"Jira request failed for {path}: {exc}") from None

    def search_all(self, jql: str, fields: list[str], limit: int = 2000) -> list[dict]:
        """Every issue a JQL query matches (the paged /search/jql API), up to ``limit``."""
        issues: list[dict] = []
        token: str | None = None
        while len(issues) < limit:
            body: dict = {"jql": jql, "maxResults": 100, "fields": fields}
            if token:
                body["nextPageToken"] = token
            page = self._poster("/rest/api/3/search/jql", body)
            issues.extend(page.get("issues") or [])
            token = page.get("nextPageToken")
            if not token or page.get("isLast"):
                break
        return issues[:limit]

    def project_versions(self, project: str) -> list[dict]:
        """A project's versions (id, name, startDate, releaseDate, released)."""
        out = self._getter(f"/rest/api/3/project/{urllib.parse.quote(project)}/versions")
        return out if isinstance(out, list) else []

    def version_phases(self, project_id: str, version: str) -> list[dict]:
        """The "Phases" section of a Jira release page, as an ADF document.

        Jira keeps it outside the REST version resource: only its GraphQL
        gateway has it, behind two experimental opt-ins. Returns the document's
        top-level content, or [] when the version has no such section.
        """
        tenant = self._getter("/_edge/tenant_info")
        cloud = str(tenant.get("cloudId") or "")
        if not cloud:
            raise JiraError("Jira did not say its cloud id (/_edge/tenant_info)")
        query = (
            "query RadarVersionPhases($project: ID!, $name: String!) { jira { "
            "versionsForProject(jiraProjectId: $project, searchString: $name, first: 20) { "
            "edges { node { ... on JiraVersion { versionId name "
            'richTextSection @optIn(to: "JiraVersionRichTextSection") { title content { json } } '
            "} } } } } }"
        )
        out = self._poster(
            "/gateway/api/graphql",
            {"operationName": "RadarVersionPhases", "query": query,
             "variables": {"project": f"ari:cloud:jira:{cloud}:project/{project_id}",
                           "name": version}},
            {"X-ExperimentalApi": "JiraVersionResult,VersionsForProject"},
        )
        if out.get("errors"):
            raise JiraError("Jira GraphQL: " + "; ".join(
                str(e.get("message", e)) for e in out["errors"])[:300])
        edges = ((((out.get("data") or {}).get("jira") or {})
                  .get("versionsForProject") or {}).get("edges") or [])
        for edge in edges:
            node = edge.get("node") or {}
            if str(node.get("name")) == version:
                section = node.get("richTextSection") or {}
                doc = (section.get("content") or {}).get("json") or {}
                return (doc.get("content") or []) if isinstance(doc, dict) else []
        return []

    def myself(self) -> dict:
        """The authenticated account — used to validate credentials."""
        return self._getter("/rest/api/2/myself")

    def get_issue(self, key: str) -> dict:
        return self._getter(f"/rest/api/2/issue/{urllib.parse.quote(key)}?fields={_ISSUE_FIELDS}")

    def search(self, jql: str, max_results: int = 50) -> dict:
        query = urllib.parse.urlencode(
            {"jql": jql, "maxResults": max_results, "fields": _ISSUE_FIELDS}
        )
        return self._getter(f"/rest/api/2/search?{query}")

    def epic_children(self, key: str) -> list[dict]:
        """Best-effort: children of an epic (next-gen `parent`, classic `Epic Link`)."""
        jql = f'parent = {key} OR "Epic Link" = {key}'
        try:
            return self.search(jql).get("issues", []) or []
        except JiraError:
            return []
