"""Release tracking: config, stage mapping, grouping, risk, the Jira reader, the page."""
from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from radar.config import ConfigError, ReleasesConfig, ReleaseVersion, _parse_releases, load_config
from radar.db import Database
from radar.jira_client import JiraClient, JiraError
from radar.releases import (
    NO_MANAGER,
    ReleaseData,
    ReleaseMonitor,
    Ticket,
    _Tally,
    health,
    initials,
    mr_index,
    release_jql,
    release_view,
    stage_of,
    ticket_from_issue,
)
from radar.web.app import create_app
from tests.conftest import _BASE_CONFIG

KO, FF, CF, IR, REL = (date(2026, 11, 19), date(2026, 12, 18), date(2027, 1, 8),
                       date(2027, 1, 15), date(2027, 1, 21))
RELEASES_YAML = """
releases:
  project: hub
  versions:
    - name: "2027.1.0"
      feature_freeze: 2026-12-18
      code_freeze: 2027-01-08
      internal_release: 2027-01-15
  managers:
    - name: Dana Manager
      members: [Ann Dev]
"""


def _cfg(**over):
    raw = {"project": "HUB", "versions": [{"name": "2027.1.0", "feature_freeze": "2026-12-18",
                                           "code_freeze": "2027-01-08",
                                           "internal_release": "2027-01-15"}]}
    raw.update(over)
    return _parse_releases(raw)


def issue(key, status, cat="indeterminate", assignee="Ann Dev", qa=None, team="Team A",
          since="2026-12-10", parent=None, itype="Task"):
    f = {
        "summary": f"summary of {key}",
        "issuetype": {"name": itype},
        "status": {"name": status, "statusCategory": {"key": cat}},
        "assignee": {"displayName": assignee} if assignee else None,
        "customfield_10072": {"displayName": qa} if qa else None,
        "customfield_10001": {"name": team} if team else None,
        "statuscategorychangedate": f"{since}T10:00:00.000+0000",
        "priority": {"name": "Major"},
    }
    if parent:
        f["parent"] = {"key": parent, "fields": {"summary": "the epic"}}
    return {"key": key, "fields": f}


def data_of(cfg, issues):
    return ReleaseData(name="2027.1.0", version_id="60034", start=KO, release=REL,
                       tickets=tuple(ticket_from_issue(i, cfg) for i in issues))


# ------------------------------------------------------------------ config


def test_releases_block_is_parsed_and_defaults_apply():
    cfg = _cfg()
    assert cfg.enabled and cfg.project == "HUB"
    v = cfg.versions[0]
    assert (v.feature_freeze, v.code_freeze, v.internal_release) == (FF, CF, IR)
    assert v.kick_off is None and v.release is None  # from Jira
    assert cfg.qa_field == "customfield_10072"
    assert cfg.external_release_field == "customfield_10116"
    assert "Needs Verification" in cfg.stages["verify"]


def test_releases_block_is_validated():
    with pytest.raises(ConfigError, match="before"):
        _cfg(versions=[{"name": "x", "feature_freeze": "2027-01-10", "code_freeze": "2027-01-01"}])
    with pytest.raises(ConfigError, match="date like"):
        _cfg(versions=[{"name": "x", "code_freeze": "next week"}])
    with pytest.raises(ConfigError, match="twice"):
        _cfg(versions=["a", "a"])
    with pytest.raises(ConfigError, match="one manager"):
        _cfg(managers=[{"name": "M1", "members": ["Ann"]}, {"name": "M2", "members": ["ann"]}])
    with pytest.raises(ConfigError, match="unknown stage"):
        _cfg(stages={"blocked": ["Blocked"]})
    with pytest.raises(ConfigError, match="field id"):
        _cfg(qa_field="QA Assignee")
    with pytest.raises(ConfigError, match="unknown key"):
        _cfg(milestones={})
    assert not _parse_releases(None).enabled
    assert _cfg(versions=[]).enabled  # releases are found in Jira by themselves
    assert not _cfg(versions=[], auto=False).enabled
    assert not _parse_releases({"versions": ["x"]}).enabled  # no project
    with pytest.raises(ConfigError, match="regular expression"):
        _cfg(version_pattern="(")
    with pytest.raises(ConfigError, match="ekb_ca_file"):
        _cfg(ekb_ca_file="/nonexistent/ca.pem")


def test_moving_a_status_takes_it_out_of_its_default_stage():
    cfg = _cfg(stages={"verify": ["Code Review", "Needs Verification"]})
    assert "Code Review" in cfg.stages["verify"]
    assert "Code Review" not in cfg.stages["dev"]
    assert stage_of("Code Review", "indeterminate", cfg.stages) == "verify"


def test_load_config_reads_releases_and_the_name_is_reserved(tmp_path):
    from radar.config import _RESERVED_NAMES

    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG + RELEASES_YAML, encoding="utf-8")
    assert load_config(path).releases.versions[0].name == "2027.1.0"
    assert "releases" in _RESERVED_NAMES


# ------------------------------------------------------------------ stages and tickets


def test_statuses_map_to_stages_with_category_fallback():
    st = _cfg().stages
    assert stage_of("To Do", "new", st) == "todo"
    assert stage_of("code review", "indeterminate", st) == "dev"
    assert stage_of("In QA", "indeterminate", st) == "verify"
    assert stage_of("Closed", "done", st) == "done"
    assert stage_of("Some New Status", "indeterminate", st) == "dev"
    assert stage_of("Some New Status", "done", st) == "done"
    assert stage_of("Whatever", "", st) == "todo"


def test_ticket_reads_qa_owner_team_parent_and_since():
    raw = issue("HUB-1", "Needs Verification", qa="Quinn QA", parent="HUB-9")
    t = ticket_from_issue(raw, _cfg())
    assert (t.stage, t.qa_owner, t.team, t.parent_key) == ("verify", "Quinn QA", "Team A", "HUB-9")
    assert t.since == date(2026, 12, 10)
    multi = issue("HUB-2", "To Do", cat="new")
    multi["fields"]["customfield_10072"] = [{"displayName": "A"}, {"displayName": "B"}]
    assert ticket_from_issue(multi, _cfg()).qa_owner == "A, B"


def test_jql_takes_fix_version_or_external_release():
    jql = release_jql(_cfg(), "60034")
    assert 'project = "HUB"' in jql
    assert "fixVersion = 60034 OR cf[10116] = 60034" in jql


# ------------------------------------------------------------------ health


def _tally(**counts):
    t = _Tally()
    for stage, n in counts.items():
        t.counts[stage] = n
    return t


DATES = {"kick_off": KO, "feature_freeze": FF, "code_freeze": CF, "internal_release": IR,
         "release": REL}


def test_risk_starts_green_and_reddens_as_freezes_near_with_work_still_to_do():
    stuck_still = _tally(todo=6, dev=3, verify=1)
    at_ko = health(stuck_still, KO, DATES)["risk"]
    mid = health(stuck_still, date(2026, 12, 5), DATES)["risk"]
    at_ff = health(stuck_still, FF, DATES)["risk"]
    after_cf = health(stuck_still, date(2027, 1, 10), DATES)["risk"]
    assert at_ko < 0.1 < mid < at_ff <= after_cf
    assert after_cf == 1.0
    assert health(stuck_still, KO, DATES)["colour"].startswith("hsl(13")  # green


def test_delivered_work_is_low_risk_even_late():
    done = health(_tally(verify=2, done=8), date(2027, 1, 10), DATES)
    assert done["risk"] < 0.25
    assert done["completion"] == pytest.approx((2 * 0.75 + 8) / 10, abs=1e-3)


def test_empty_group_is_neutral():
    h = health(_tally(), FF, DATES)
    assert h["total"] == 0 and h["risk"] == 0


def test_initials():
    assert initials("Dana Maxfield") == "DM"
    assert initials("Mohammad Iliyas Sayyed") == "MS"
    assert initials("Ann") == "AN"
    assert initials("") == "?"


# ------------------------------------------------------------------ the view


def test_view_groups_by_manager_with_unmapped_people_kept():
    cfg = _cfg(managers=[{"name": "Dana Manager", "members": ["Ann Dev", "Bo Dev"]}])
    issues = [
        issue("HUB-1", "To Do", cat="new", assignee="Ann Dev"),
        issue("HUB-2", "In Progress", assignee="Bo Dev"),
        issue("HUB-3", "Needs Verification", assignee="Bo Dev", qa="Quinn QA"),
        issue("HUB-4", "In Progress", assignee="Stranger"),
        issue("HUB-5", "To Do", cat="new", assignee=None),
    ]
    v = release_view(cfg, cfg.versions[0], data_of(cfg, issues), FF, {}, "https://j")
    names = [m["name"] for m in v["managers"]]
    assert names == ["Dana Manager", NO_MANAGER]
    dana = v["managers"][0]
    assert dana["initials"] == "DM" and dana["total"] == 3
    assert {d["name"] for d in dana["devs"]} == {"Ann Dev", "Bo Dev"}
    unmapped = v["managers"][1]
    assert unmapped["unmapped"]
    assert {d["name"] for d in unmapped["devs"]} == {"Stranger", "Unassigned"}
    assert [(q["name"], q["count"]) for q in v["qa"]] == [("Quinn QA", 1)]
    assert v["qa"][0]["tickets"][0]["assignee"] == "Bo Dev"
    ms = {m["key"]: m for m in v["milestones"]}
    assert ms["kick_off"]["pos"] == 0 and ms["release"]["pos"] == 1
    assert 0 < ms["feature_freeze"]["pos"] < ms["code_freeze"]["pos"] < 1
    assert v["next"] == {"label": "Feature freeze", "days": 0}
    assert v["missing_milestones"] == []
    assert v["jira_url"].endswith("/projects/HUB/versions/60034/tab/release-report-all-issues")
    assert v["managers"][0]["devs"][0]["tickets"][0]["url"].startswith("https://j/browse/HUB-")


def test_without_managers_the_people_to_place_are_listed_not_teams():
    cfg = _cfg()
    issues = [issue("HUB-1", "To Do", cat="new", assignee="Ann Dev", team="Team A"),
              issue("HUB-2", "To Do", cat="new", assignee="Ann Dev", team="Team A"),
              issue("HUB-3", "Done", cat="done", assignee="Bo Dev", team="Team B"),
              issue("HUB-4", "To Do", cat="new", assignee=None)]
    v = release_view(cfg, cfg.versions[0], data_of(cfg, issues), FF)
    assert v["managers"] == []
    assert v["unmapped_people"] == [{"name": "Ann Dev", "tickets": 2, "team": "Team A"},
                                    {"name": "Bo Dev", "tickets": 1, "team": "Team B"}]
    assert v["overall"]["total"] == 4


def test_unmapped_people_are_named_alongside_the_managers():
    cfg = _cfg(managers=[{"name": "Dana Manager", "members": ["Ann Dev"]}])
    issues = [issue("HUB-1", "To Do", cat="new", assignee="Ann Dev"),
              issue("HUB-2", "To Do", cat="new", assignee="Stranger")]
    v = release_view(cfg, cfg.versions[0], data_of(cfg, issues), FF)
    assert [m["name"] for m in v["managers"]] == ["Dana Manager", NO_MANAGER]
    assert [p["name"] for p in v["unmapped_people"]] == ["Stranger"]


def test_stuck_tickets_and_missing_mrs_are_counted():
    cfg = _cfg(managers=[{"name": "Dana Manager", "members": ["Ann Dev"]}])
    issues = [issue("HUB-1", "In Progress", since="2026-11-20"),
              issue("HUB-2", "In Progress", since="2026-12-17")]
    mrs = {"HUB-2": [{"iid": 5, "title": "HUB-2 fix", "state": "opened", "draft": False,
                      "url": "u"}]}
    v = release_view(cfg, cfg.versions[0], data_of(cfg, issues), FF, mrs)
    dev = v["managers"][0]["devs"][0]
    assert dev["stuck"] == 1 and dev["no_mr"] == 1
    t = {t["key"]: t for t in dev["tickets"]}
    assert t["HUB-1"]["stuck"] and t["HUB-1"]["days"] == 28
    assert t["HUB-2"]["mrs"][0]["iid"] == 5


def test_missing_milestones_are_named():
    cfg = _parse_releases({"project": "HUB", "versions": ["2027.1.0"]})
    v = release_view(cfg, cfg.versions[0], data_of(cfg, []), FF)
    assert v["missing_milestones"] == ["Feature freeze", "Code freeze", "Internal release"]


def test_mr_index_reads_title_branch_and_description():
    rows = [
        {"mr_iid": 1, "title": "HUB-10: fix", "source_branch": "x", "description": "",
         "state": "merged", "draft": 0, "web_url": "u1"},
        {"mr_iid": 2, "title": "chore", "source_branch": "feature/HUB-10-more",
         "description": "see BDSCA-3", "state": "opened", "draft": 1, "web_url": "u2"},
    ]
    idx = mr_index(rows, ("HUB", "BDSCA"))
    assert [m["iid"] for m in idx["HUB-10"]] == [1, 2]
    assert idx["BDSCA-3"][0]["draft"] is True


# ------------------------------------------------------------------ the Jira reader


class FakeJira(JiraClient):
    def __init__(self, versions, issues, fail=False):
        super().__init__("https://j", "e", "t", getter=self._get, poster=self._post)
        self.versions, self.issues, self.fail, self.bodies = versions, issues, fail, []

    phases_doc: list = []

    def _get(self, path):
        if self.fail:
            raise JiraError("Jira 503")
        if path == "/_edge/tenant_info":
            return {"cloudId": "cloud-1"}
        assert path == "/rest/api/3/project/HUB/versions"
        return self.versions

    def _post(self, path, body, headers=None):
        if path == "/gateway/api/graphql":
            assert "VersionsForProject" in headers["X-ExperimentalApi"]
            assert body["variables"]["project"] == "ari:cloud:jira:cloud-1:project/10299"
            node = {"name": body["variables"]["name"],
                    "richTextSection": {"title": "Phases",
                                        "content": {"json": {"content": self.phases_doc}}}}
            return {"data": {"jira": {"versionsForProject": {"edges": [{"node": node}]}}}}
        assert path == "/rest/api/3/search/jql"
        self.bodies.append(body)
        if body.get("nextPageToken") is None:
            return {"issues": self.issues[:1], "nextPageToken": "p2"}
        return {"issues": self.issues[1:], "isLast": True}


def test_monitor_reads_versions_and_pages_through_issues():
    cfg = _cfg()
    client = FakeJira([{"id": "60034", "name": "2027.1.0", "startDate": "2026-11-19",
                        "releaseDate": "2027-01-21", "projectId": 10299}],
                      [issue("HUB-1", "To Do", cat="new"), issue("HUB-2", "Done", cat="done")])
    mon = ReleaseMonitor(cfg, client)
    mon.refresh()
    snap = mon.snapshot()
    r = snap.releases[0]
    assert (r.version_id, r.start, r.release) == ("60034", KO, REL)
    assert [t.key for t in r.tickets] == ["HUB-1", "HUB-2"]
    assert len(client.bodies) == 2 and "customfield_10072" in client.bodies[0]["fields"]
    assert snap.checked_at is not None


def test_monitor_names_a_missing_version_and_keeps_data_through_an_outage():
    cfg = _cfg()
    client = FakeJira([], [])
    mon = ReleaseMonitor(cfg, client)
    mon.refresh()
    assert "no version named '2027.1.0'" in mon.snapshot().releases[0].error
    client.versions = [{"id": "60034", "name": "2027.1.0", "projectId": 10299}]
    client.issues = [issue("HUB-1", "To Do", cat="new")]
    mon.refresh()
    client.fail = True
    mon.refresh()
    snap = mon.snapshot()
    assert snap.error == "Jira 503"
    assert [t.key for t in snap.releases[0].tickets] == ["HUB-1"]


# ------------------------------------------------------------------ the page


def _app(tmp_path, extra="", monitor=None):
    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG + extra, encoding="utf-8")
    config = load_config(path)
    db_path = str(tmp_path / "r.db")
    Database(db_path).close()
    return TestClient(create_app(config, db_path, releases=monitor)), config, db_path


def test_page_explains_how_to_turn_it_on(tmp_path):
    client, _, _ = _app(tmp_path)
    r = client.get("/releases")
    assert r.status_code == 200 and "Release tracking is off" in r.text
    assert client.get("/releases/data").status_code == 404
    assert "/releases" not in client.get("/").text


def test_page_and_data_with_a_monitor(tmp_path):
    cfg = _cfg(managers=[{"name": "Dana Manager", "members": ["Ann Dev"]}])
    client_jira = FakeJira([{"id": "60034", "name": "2027.1.0", "startDate": "2026-11-19",
                             "releaseDate": "2027-01-21", "projectId": 10299}],
                           [issue("HUB-1", "In Progress"), issue("HUB-2", "Needs Verification",
                                                                  qa="Quinn QA")])
    mon = ReleaseMonitor(cfg, client_jira)
    mon.refresh()
    client, config, db_path = _app(tmp_path, RELEASES_YAML, mon)
    with Database(db_path) as db:
        db.conn.execute(
            "INSERT INTO mr_snapshots (project_id, mr_iid, title, web_url, source_branch, state) "
            "VALUES (1, 7, 'HUB-1 the change', 'https://g/7', 'b', 'opened')")
        db.conn.commit()
    page = client.get("/releases")
    assert page.status_code == 200
    assert 'id="rel-data"' in page.text and "releases.js?v=" in page.text
    assert 'href="/releases"' in client.get("/").text
    data = client.get("/releases/data").json()
    rel = data["releases"][0]
    assert rel["name"] == "2027.1.0" and rel["overall"]["total"] == 2
    tickets = {t["key"]: t for d in rel["managers"][0]["devs"] for t in d["tickets"]}
    assert tickets["HUB-1"]["mrs"][0]["url"] == "https://g/7"
    assert rel["qa"][0]["name"] == "Quinn QA"
    # after an edit in Jira, the page's button reads it again at once
    client_jira.issues.append(issue("HUB-3", "To Do"))
    mon.REFRESH_COOLDOWN = 0
    again = client.post("/releases/refresh", headers={"origin": "http://testserver"}).json()
    assert again["releases"][0]["overall"]["total"] == 3


def test_without_jira_login_the_page_says_what_to_set(tmp_path):
    client, _, _ = _app(tmp_path, RELEASES_YAML, None)
    data = client.get("/releases/data").json()
    assert "JIRA_API_TOKEN" in data["error"]


# ------------------------------------------------------------------ Phases


def _ms(d: date) -> str:
    from datetime import UTC as _UTC
    from datetime import datetime as _dt
    return str(int(_dt(d.year, d.month, d.day, tzinfo=_UTC).timestamp() * 1000))


def _item(label, *dates):
    content = [{"type": "text", "text": f"{label}: "}]
    for i, d in enumerate(dates):
        if i:
            content.append({"type": "text", "text": "  - "})
        content.append({"type": "date", "attrs": {"timestamp": _ms(d)}})
    return {"type": "listItem", "content": [{"type": "paragraph", "content": content}]}


PHASES_DOC = [{"type": "orderedList", "attrs": {"order": 1}, "content": [
    _item("requirements gathering completed", date(2026, 9, 30)),
    _item("ready for development", date(2026, 11, 18)),
    _item("development", date(2026, 11, 18), date(2026, 12, 31)),
    _item("feature freeze", date(2026, 12, 31)),
    _item("code freeze", date(2027, 1, 14)),
    _item("internal release", date(2027, 1, 21)),
    _item("release", date(2027, 1, 28)),
]}, {"type": "paragraph", "content": []}]


def test_phases_are_read_as_milestones():
    from radar.releases import parse_phases, phase_milestones

    phases = parse_phases(PHASES_DOC)
    assert phases[2] == ("development", date(2026, 11, 18), date(2026, 12, 31))
    assert phase_milestones(phases) == {
        "kick_off": date(2026, 11, 18), "feature_freeze": date(2026, 12, 31),
        "code_freeze": date(2027, 1, 14), "internal_release": date(2027, 1, 21),
        "release": date(2027, 1, 28),
    }


def test_phases_beat_version_dates_and_config_beats_phases():
    cfg = _parse_releases({"project": "HUB", "versions": [
        {"name": "2027.1.0", "code_freeze": "2027-01-12"}]})
    client = FakeJira([{"id": "60034", "name": "2027.1.0", "startDate": "2026-11-19",
                        "releaseDate": "2027-01-21", "projectId": 10299}], [])
    client.phases_doc = PHASES_DOC
    mon = ReleaseMonitor(cfg, client)
    mon.refresh()
    data = mon.snapshot().releases[0]
    v = release_view(cfg, cfg.versions[0], data, date(2026, 12, 16))
    got = {m["key"]: m["date"] for m in v["milestones"]}
    assert got == {"kick_off": "2026-11-18", "feature_freeze": "2026-12-31",
                   "code_freeze": "2027-01-12",  # the config's
                   "internal_release": "2027-01-21", "release": "2027-01-28"}
    assert v["missing_milestones"] == [] and len(v["phases"]) == 7


def test_unreadable_phases_fall_back_and_say_why():
    cfg = _parse_releases({"project": "HUB", "versions": ["2027.1.0"]})

    class NoGraphQL(FakeJira):
        def _post(self, path, body, headers=None):
            if path == "/gateway/api/graphql":
                return {"errors": [{"message": "OptInException"}]}
            return super()._post(path, body, headers)

    client = NoGraphQL([{"id": "60034", "name": "2027.1.0", "startDate": "2026-11-19",
                         "releaseDate": "2027-01-21", "projectId": 10299}], [])
    mon = ReleaseMonitor(cfg, client)
    mon.refresh()
    data = mon.snapshot().releases[0]
    assert "OptInException" in data.phases_error
    v = release_view(cfg, cfg.versions[0], data, date(2026, 12, 16))
    assert v["milestones"][0]["date"] == "2026-11-19"  # the version's start date
    assert v["missing_milestones"] == ["Feature freeze", "Code freeze", "Internal release"]


# ------------------------------------------------------------------ every release, by itself


def test_releases_are_discovered_from_jira_nearest_first():
    from radar.releases import tracked_versions

    listed = [
        {"name": "2027.4.0", "releaseDate": "2027-04-29"},
        {"name": "2027.1.0", "releaseDate": "2027-01-21"},
        {"name": "2026.7.0", "releaseDate": "2026-08-06"},  # long past, never marked released
        {"name": "2026.11.0", "releaseDate": "2026-12-15", "released": True},
        {"name": "hub-backlog-1"},                                    # not a release name
        {"name": "2027.10.0"},                                        # no date yet: last
        {"name": "2027.7.0", "releaseDate": "2027-07-29", "archived": True},
    ]
    cfg = _parse_releases({"project": "HUB"})
    names = [v.name for v in tracked_versions(cfg, listed, date(2026, 12, 16))]
    assert names == ["2027.1.0", "2027.4.0", "2027.10.0"]
    few = _parse_releases({"project": "HUB", "max_releases": 1})
    assert [v.name for v in tracked_versions(few, listed, date(2026, 12, 16))] == ["2027.1.0"]
    pinned = _parse_releases({"project": "HUB", "auto": False,
                              "versions": [{"name": "2026.7.0", "code_freeze": "2026-07-01"}]})
    got = tracked_versions(pinned, listed, date(2026, 12, 16))
    assert [v.name for v in got] == ["2026.7.0"] and got[0].code_freeze == date(2026, 7, 1)


def test_monitor_tracks_new_releases_without_config():
    cfg = _parse_releases({"project": "HUB"})
    client = FakeJira([{"id": "60034", "name": "2027.1.0", "releaseDate": "2027-01-21",
                        "projectId": 10299},
                       {"id": "48641", "name": "2027.4.0", "releaseDate": "2027-04-29",
                        "projectId": 10299}], [issue("HUB-1", "To Do", cat="new")])
    client.phases_doc = PHASES_DOC
    mon = ReleaseMonitor(cfg, client)
    mon.refresh()
    assert [r.name for r in mon.snapshot().releases] == ["2027.1.0", "2027.4.0"]


# ------------------------------------------------------------------ managers from EKB


ORG = {"ann dev": "Dana Manager", "bo dev": "Dana Manager", "dana manager": "Vic Director",
       "cy dev": "Eve Manager", "eve manager": "Vic Director", "vic director": ""}


def test_rings_are_the_assignees_managers_from_the_org_chart():
    cfg = _parse_releases({"project": "HUB"})
    issues = [issue("HUB-1", "To Do", cat="new", assignee="Ann Dev"),
              issue("HUB-2", "In Progress", assignee="Bo Dev"),
              issue("HUB-3", "In Progress", assignee="Dana Manager"),   # a manager's own ticket
              issue("HUB-4", "Done", cat="done", assignee="Cy Dev"),
              issue("HUB-5", "To Do", cat="new", assignee="Nobody Known")]
    v = release_view(cfg, cfg.versions[0] if cfg.versions else __import__(
        "radar.config", fromlist=["ReleaseVersion"]).ReleaseVersion(name="2027.1.0"),
        data_of(cfg, issues), FF, org=ORG)
    rings = {m["name"]: m for m in v["managers"]}
    assert list(rings) == ["Dana Manager", "Eve Manager", NO_MANAGER]
    dana = {d["name"] for d in rings["Dana Manager"]["devs"]}
    assert dana == {"Ann Dev", "Bo Dev", "Dana Manager"}
    assert rings["Dana Manager"]["initials"] == "DM"
    assert {d["name"] for d in rings[NO_MANAGER]["devs"]} == {"Nobody Known"}
    assert [p["name"] for p in v["unmapped_people"]] == ["Nobody Known"]


def test_config_managers_override_the_org_chart():
    from radar.config import ReleaseVersion

    cfg = _parse_releases({"project": "HUB",
                           "managers": [{"name": "Zed Lead", "members": ["Bo Dev"]}]})
    issues = [issue("HUB-1", "To Do", cat="new", assignee="Ann Dev"),
              issue("HUB-2", "To Do", cat="new", assignee="Bo Dev")]
    v = release_view(cfg, ReleaseVersion(name="2027.1.0"), data_of(cfg, issues), FF, org=ORG)
    rings = {m["name"]: [d["name"] for d in m["devs"]] for m in v["managers"]}
    assert rings == {"Dana Manager": ["Ann Dev"], "Zed Lead": ["Bo Dev"]}


class FakeEkb:
    """EKB's MCP endpoint: initialize, then tools/call org_chart by role."""

    def __init__(self, people_by_role, sse=False, fail=None):
        self.people_by_role, self.sse, self.fail, self.calls = people_by_role, sse, fail, []

    def __call__(self, body, headers):
        assert headers["Authorization"] == "Bearer tok"
        self.calls.append(body["method"])
        if self.fail:
            from radar.ekb_client import EkbError
            raise EkbError(self.fail)
        if body["method"] == "initialize":
            return {"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "x"}}, \
                {"mcp-session-id": "s1"}
        if body["method"] == "notifications/initialized":
            return {}, {}
        assert headers.get("Mcp-Session-Id") == "s1"
        role = body["params"]["arguments"]["role"]
        payload = {"schema": "ekb.org_chart/1", "as_of": "2026-12-16", "role": role,
                   "people": self.people_by_role.get(role, [])}
        if self.sse:
            text = __import__("json").dumps(payload)
            return {"jsonrpc": "2.0", "id": body["id"],
                    "result": {"content": [{"type": "text", "text": text}]}}, {}
        return {"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": payload,
                                                              "content": []}}, {}


PEOPLE = {
    "manager": [{"name": "Dana Manager", "email": "dana@x", "manager": "Vic Director"}],
    "dev": [{"name": "Ann Dev", "email": "ann@x", "manager": "Dana Manager"},
            {"name": "Bo Dev", "email": "bo@x", "manager": "Dana Manager"}],
    "sdet": [{"name": "Quinn QA", "email": "q@x", "manager": "Tess QA Lead"}],
}


def test_org_directory_reads_the_whole_chart_in_four_calls_and_caches_it():
    from datetime import UTC, datetime, timedelta

    from radar.ekb_client import EkbClient, OrgDirectory

    for sse in (False, True):
        fake = FakeEkb(PEOPLE, sse=sse)
        org = OrgDirectory(EkbClient("https://ekb/mcp", "tok", poster=fake), refresh_hours=6)
        t0 = datetime(2026, 12, 16, tzinfo=UTC)
        got = org.managers(t0)
        assert got["ann dev"] == "Dana Manager" and got["ann@x"] == "Dana Manager"
        assert got["dana manager"] == "Vic Director" and got["quinn qa"] == "Tess QA Lead"
        assert fake.calls.count("tools/call") == 4 and fake.calls[0] == "initialize"
        org.managers(t0 + timedelta(hours=1))
        assert fake.calls.count("tools/call") == 4          # cached
        org.managers(t0 + timedelta(hours=7))
        assert fake.calls.count("tools/call") == 8          # refreshed
        assert org.as_of == "2026-12-16" and org.error == ""


def test_org_directory_keeps_the_last_chart_when_ekb_fails():
    from datetime import UTC, datetime, timedelta

    from radar.ekb_client import EkbClient, OrgDirectory

    fake = FakeEkb(PEOPLE)
    org = OrgDirectory(EkbClient("https://ekb/mcp", "tok", poster=fake), refresh_hours=6)
    t0 = datetime(2026, 12, 16, tzinfo=UTC)
    org.managers(t0)
    fake.fail = "EKB 401: EKB_MCP_TOKEN was refused"
    got = org.managers(t0 + timedelta(hours=7))
    assert got["ann dev"] == "Dana Manager"
    assert "401" in org.error


def test_ekb_tool_errors_surface():
    from radar.ekb_client import EkbClient, EkbError

    def poster(body, headers):
        if body["method"] == "tools/call":
            return {"jsonrpc": "2.0", "id": body["id"], "result": {
                "isError": True, "content": [{"type": "text", "text": "permission denied"}]}}, {}
        return {"jsonrpc": "2.0", "id": body.get("id"), "result": {}}, {}

    with pytest.raises(EkbError, match="permission denied"):
        EkbClient("https://ekb/mcp", "tok", poster=poster).call("org_chart", {"role": "dev"})


def test_monitor_carries_the_org_chart_to_the_page(tmp_path):
    from radar.ekb_client import EkbClient, OrgDirectory

    cfg = _parse_releases({"project": "HUB"})
    client = FakeJira([{"id": "60034", "name": "2027.1.0", "releaseDate": "2027-01-21",
                        "projectId": 10299}],
                      [issue("HUB-1", "To Do", cat="new", assignee="Ann Dev")])
    org = OrgDirectory(EkbClient("https://ekb/mcp", "tok", poster=FakeEkb(PEOPLE)))
    mon = ReleaseMonitor(cfg, client, org)
    mon.refresh()
    client_web, _, _ = _app(tmp_path, "\nreleases:\n  project: HUB\n", mon)
    data = client_web.get("/releases/data").json()
    assert data["org"]["source"] == "ekb" and data["org"]["error"] == ""
    assert data["releases"][0]["managers"][0]["name"] == "Dana Manager"


# ------------------------------------------------------------------ PRDs on epics


def _epic(key, status, cat="indeterminate", assignee="Ann Dev", files=()):
    i = issue(key, status, cat=cat, assignee=assignee)
    i["fields"]["issuetype"] = {"name": "Epic"}
    i["fields"]["attachment"] = [{"filename": f} for f in files]
    return i


def test_an_epics_prd_is_its_uploaded_file_and_its_workflow_sign_off():
    from radar.releases import ticket_from_issue

    cfg = _parse_releases({"project": "HUB"})
    t = lambda *a, **k: ticket_from_issue(_epic(*a, **k), cfg)  # noqa: E731
    assert t("HUB-1", "Requirements Gathering", cat="new").prd == "missing"
    up = t("HUB-2", "Product & Engineering Alignment", cat="new",
           files=["HUB-2-requirements-working.pdf", "logs.numbers", "screenshot.png"])
    assert up.prd == "uploaded" and up.prd_files == ("HUB-2-requirements-working.pdf",)
    prd_doc = t("HUB-3", "Product & Engineering Alignment", cat="new",
                files=["Feature PRD v2.docx"])
    assert prd_doc.prd == "uploaded"
    assert t("HUB-4", "Ready for Development", cat="new").prd == "signed"
    assert t("HUB-5", "In Development").prd == "signed"
    assert t("HUB-6", "Done", cat="done").prd == "signed"
    not_prd = t("HUB-7", "Requirements Gathering", cat="new", files=["prdx-notes.txt"])
    assert not_prd.prd == "missing"
    story = ticket_from_issue(issue("HUB-8", "To Do", cat="new"), cfg)
    assert story.prd == ""  # only epics carry a PRD
    custom = _parse_releases({"project": "HUB", "prd_signed_statuses": ["PRD Approved"]})
    assert ticket_from_issue(_epic("HUB-9", "PRD Approved", cat="new"), custom).prd == "signed"
    with pytest.raises(ConfigError, match="prd_pattern"):
        _parse_releases({"project": "HUB", "prd_pattern": "("})


def test_each_person_carries_their_epics_prd_state():
    from radar.config import ReleaseVersion

    cfg = _parse_releases({"project": "HUB"})
    story = issue("HUB-20", "In Progress", assignee="Bo Dev")
    story["fields"]["parent"] = {"key": "HUB-11", "fields": {"summary": "Epic B"}}
    issues = [_epic("HUB-10", "Ready for Development", cat="new", assignee="Ann Dev"),
              _epic("HUB-11", "Product & Engineering Alignment", cat="new", assignee="Ann Dev",
                    files=["HUB-11-requirements-working.md"]),
              _epic("HUB-12", "Requirements Gathering", cat="new", assignee="Cy Dev"),
              story]
    v = release_view(cfg, ReleaseVersion(name="2027.1.0"), data_of(cfg, issues), FF, org=ORG)
    devs = {d["name"]: d for m in v["managers"] for d in m["devs"]}
    assert [e["key"] for e in devs["Ann Dev"]["epics"]] == ["HUB-11", "HUB-10"]  # unsigned first
    assert devs["Ann Dev"]["prd"] == {"missing": 0, "uploaded": 1, "signed": 1}
    assert [(e["key"], e["prd"]) for e in devs["Bo Dev"]["epics"]] == [("HUB-11", "uploaded")]
    assert devs["Cy Dev"]["prd"]["missing"] == 1
    dana = next(m for m in v["managers"] if m["name"] == "Dana Manager")
    assert dana["prd"] == {"missing": 0, "uploaded": 1, "signed": 1}     # HUB-11 counted once
    assert v["prd"] == {"missing": 1, "uploaded": 1, "signed": 1}
    card = next(t for t in devs["Ann Dev"]["tickets"] if t["key"] == "HUB-11")
    assert card["prd"] == "uploaded" and card["prd_files"] == ["HUB-11-requirements-working.md"]


def test_ekb_opens_a_new_session_when_the_old_one_is_forgotten():
    from radar.ekb_client import EkbClient, EkbError

    sessions = iter(["s1", "s2"])
    live = set()
    calls = []

    def poster(body, headers):
        calls.append(body["method"])
        if body["method"] == "initialize":
            sid = next(sessions)
            live.add(sid)
            return {"jsonrpc": "2.0", "id": body["id"], "result": {}}, {"mcp-session-id": sid}
        if body["method"] == "notifications/initialized":
            return {}, {}
        if headers.get("Mcp-Session-Id") not in live:
            raise EkbError("EKB 404: no MCP endpoint at this URL")
        return {"jsonrpc": "2.0", "id": body["id"],
                "result": {"structuredContent": {"ok": True}}}, {}

    client = EkbClient("https://ekb/mcp", "tok", poster=poster)
    assert client.call("org_chart", {})["ok"]
    live.clear()                                   # EKB restarted
    assert client.call("org_chart", {})["ok"]
    assert calls.count("initialize") == 2


def test_a_phases_document_that_is_not_an_object_is_no_phases():
    from radar.jira_client import JiraClient

    def poster(path, body, headers=None):
        node = {"name": "2027.1.0", "richTextSection": {"content": {"json": "a string"}}}
        return {"data": {"jira": {"versionsForProject": {"edges": [{"node": node}]}}}}

    def getter(path, params=None):
        return {"cloudId": "c"}

    client = JiraClient("https://j.example", "e", "t", getter=getter, poster=poster)
    assert client.version_phases(10299, "2027.1.0") == []


# ------------------------------------------------------------------ for other services


def test_work_nobody_started_is_not_stuck():
    cfg = _cfg(managers=[{"name": "Dana Manager", "members": ["Ann Dev"]}])
    issues = [issue("HUB-1", "To Do", cat="new", since="2025-03-01"),
              issue("HUB-2", "In Progress", since="2026-11-20"),
              issue("HUB-3", "Needs Verification", qa="Quinn QA", since="2026-11-20")]
    v = release_view(cfg, cfg.versions[0], data_of(cfg, issues), FF)
    tickets = {t["key"]: t for d in v["managers"][0]["devs"] for t in d["tickets"]}
    assert not tickets["HUB-1"]["stuck"]
    assert tickets["HUB-2"]["stuck"] and tickets["HUB-3"]["stuck"]
    assert v["overall"]["stuck"] == 2


def test_releases_say_which_is_current_and_what_kind():
    from radar.releases import mark_current
    views = [{"name": "2026.7.3", "kind": "maintenance", "in_window": True},
             {"name": "2027.1.0", "kind": "ga", "in_window": True},
             {"name": "2027.4.0", "kind": "ga", "in_window": False}]
    assert [v["name"] for v in mark_current(views) if v["current"]] == ["2027.1.0"]
    views = [{"name": "2026.7.3", "kind": "maintenance", "in_window": False},
             {"name": "2027.4.0", "kind": "ga", "in_window": False}]
    assert [v["current"] for v in mark_current(views)] == [True, False]
    cfg = _cfg()
    v = release_view(cfg, cfg.versions[0], data_of(cfg, []), FF)
    assert v["kind"] == "ga" and v["in_window"] is True


def _service_app(tmp_path, monkeypatch, token):
    cfg = _cfg(managers=[{"name": "Dana Manager", "members": ["Ann Dev"]}])
    mon = ReleaseMonitor(cfg, FakeJira(
        [{"id": "60034", "name": "2027.1.0", "startDate": "2026-11-19",
          "releaseDate": "2027-01-21", "projectId": 10299}], [issue("HUB-1", "In Progress")]))
    mon.refresh()
    monkeypatch.setenv("RADAR_SERVICE_TOKENS", token)
    client, _, _ = _app(tmp_path, "auth:\n  mode: password\n" + RELEASES_YAML, mon)
    return client


def test_another_service_reads_release_data_with_its_token(tmp_path, monkeypatch):
    good = "s" * 40
    client = _service_app(tmp_path, monkeypatch, f"{'x' * 40}, {good}")
    assert client.get("/releases/data").status_code == 401
    bearer = {"Authorization": f"Bearer {good}"}
    data = client.get("/releases/data", headers=bearer).json()
    assert data["schema"] >= 2 and data["releases"][0]["current"] is True
    one = client.get("/releases/data?release=2027.1.0", headers=bearer).json()
    assert [r["name"] for r in one["releases"]] == ["2027.1.0"]
    assert client.get("/releases/data?release=1999.1.0", headers=bearer).status_code == 404
    # the token opens that one read-only endpoint and nothing else
    wrong = {"Authorization": "Bearer wrong"}
    assert client.get("/releases/data", headers=wrong).status_code == 401
    for path in ("/releases", "/settings", "/admin/users", "/"):
        assert client.get(path, headers=bearer, follow_redirects=False).status_code in (401, 303)
    assert client.post("/releases/data", headers=bearer).status_code in (401, 403, 405)


def test_short_service_tokens_are_ignored(tmp_path, monkeypatch):
    client = _service_app(tmp_path, monkeypatch, "short")
    assert client.get("/releases/data", headers={"Authorization": "Bearer short"}
                      ).status_code == 401


def test_today_is_marked_even_before_a_release_date_is_set():
    from radar.releases import ReleaseData, ticket_from_issue
    cfg = _cfg()
    data = ReleaseData(name="2027.1.0", version_id="60034", start=KO, release=None,
                       tickets=tuple(ticket_from_issue(i, cfg) for i in []))
    v = release_view(cfg, cfg.versions[0], data, FF)
    assert v["today_pos"] is not None and 0 < v["today_pos"] < 1
    assert v["in_window"] is False           # no release date: no window to be in


def test_an_org_chart_of_the_wrong_shape_does_not_stop_jira():
    class BrokenOrg:
        error, as_of = "", ""

        def managers(self):
            raise AttributeError("'list' object has no attribute 'get'")

    jira = FakeJira([{"id": "60034", "name": "2027.1.0", "startDate": "2026-11-19",
                      "releaseDate": "2027-01-21", "projectId": 10299}],
                    [issue("HUB-1", "In Progress")])
    mon = ReleaseMonitor(_cfg(), jira, org=BrokenOrg())
    mon.refresh()
    snap = mon.snapshot()
    assert [t.key for t in snap.releases[0].tickets] == ["HUB-1"]
    assert "org chart" in snap.org_error


def test_an_ekb_answer_of_the_wrong_shape_backs_off_like_a_failure():
    from radar.ekb_client import EkbClient, OrgDirectory
    fake = FakeEkb({"dev": ["not a person entry"]})
    org = OrgDirectory(EkbClient("https://ekb/mcp", "tok", poster=fake))
    assert org.managers() == {} and org.error


def _owned_epic(key, assignee="", owner="", contact="", stage="todo"):
    return Ticket(key=key, summary="s", issue_type="Epic", status="Backlog", stage=stage,
                  assignee=assignee, qa_owner="", team="", since=None,
                  owner=owner, eng_contact=contact)


def test_an_epic_assigned_to_an_executive_goes_to_its_engineer():
    from radar.releases import release_view, worker_of
    org = {"kim dev": "Lee Lead", "lee lead": "Vee Pee", "pat pm": "Pro Duct", "vee pee": ""}
    roles = {"kim dev": "dev", "lee lead": "manager", "pat pm": "other", "vee pee": "manager"}
    mgr = lambda p: org.get(p.casefold(), "")  # noqa: E731
    # the top of the chart has no manager: Owner (the engineer) before the contact
    assert worker_of(_owned_epic("A-1", "Vee Pee", "Kim Dev", "Lee Lead"), mgr, roles) == "Kim Dev"
    # a product manager as assignee and Owner: the Engineering Contact
    assert worker_of(_owned_epic("A-2", "Pat PM", "Pat PM", "Lee Lead"), mgr, roles) == "Lee Lead"
    # an engineer assignee keeps it; nobody better leaves it with the assignee
    assert worker_of(_owned_epic("A-3", "Kim Dev", "", "Lee Lead"), mgr, roles) == "Kim Dev"
    assert worker_of(_owned_epic("A-4", "Pat PM"), mgr, roles) == "Pat PM"
    assert worker_of(_owned_epic("A-5", "", "", "Lee Lead"), mgr, roles) == "Lee Lead"
    data = ReleaseData(name="1.0.0", tickets=(_owned_epic("A-1", "Vee Pee", "Kim Dev", "Lee Lead"),
                                              _owned_epic("A-6", "Kim Dev")))
    view = release_view(ReleasesConfig(project="P"), ReleaseVersion(name="1.0.0"), data,
                        date(2026, 1, 1), org=org, roles=roles)
    ring = next(m for m in view["managers"] if m["name"] == "Lee Lead")
    cards = {t["key"]: t for d in ring["devs"] for t in d["tickets"]}
    assert set(cards) == {"A-1", "A-6"}
    assert cards["A-1"]["worker"] == "Kim Dev" and cards["A-1"]["assignee"] == "Vee Pee"
    assert cards["A-6"]["worker"] == ""
    assert not view["unmapped_people"]


def test_owner_and_engineering_contact_are_read_from_jira():
    from radar.releases import issue_fields, ticket_from_issue
    cfg = ReleasesConfig(project="P")
    assert {"customfield_10157", "customfield_10183"} <= set(issue_fields(cfg))
    t = ticket_from_issue({"key": "P-1", "fields": {
        "issuetype": {"name": "Epic"}, "status": {"name": "Backlog"},
        "assignee": {"displayName": "Vee Pee"},
        "customfield_10157": {"displayName": "Kim Dev"},
        "customfield_10183": {"displayName": "Lee Lead"}}}, cfg)
    assert (t.owner, t.eng_contact) == ("Kim Dev", "Lee Lead")


def test_refresh_now_runs_one_pass_for_many_clicks():
    import threading
    import time

    from radar.releases import ReleaseMonitor
    calls, entered, gate = [], threading.Event(), threading.Event()

    class Slow:
        def project_versions(self, project):
            calls.append(1)
            entered.set()
            gate.wait(5)
            return []

    mon = ReleaseMonitor(ReleasesConfig(project="P"), Slow())
    first = threading.Thread(target=mon.refresh)
    first.start()
    assert entered.wait(5)
    asked = time.monotonic()                  # three clicks while that pass runs
    clicks = [threading.Thread(target=mon.refresh_now, args=(asked,)) for _ in range(3)]
    for c in clicks:
        c.start()
    gate.set()
    for th in [first, *clicks]:
        th.join(5)
    assert len(calls) == 2   # the pass under way, then one more for all three clicks
    assert mon.refresh_now() and len(calls) == 2   # moments later: that pass will do
    mon.REFRESH_COOLDOWN = 0
    assert mon.refresh_now() and len(calls) == 3


def test_refresh_gives_up_waiting_on_a_stuck_jira():
    import threading

    from radar.releases import ReleaseMonitor
    mon = ReleaseMonitor(ReleasesConfig(project="P"), None)
    mon.REFRESH_WAIT = 0.05
    with mon._run_lock:                       # a pass that never ends
        result = []
        th = threading.Thread(target=lambda: result.append(mon.refresh_now()))
        th.start()
        th.join(2)
    assert result == [False]


def test_refresh_endpoint_needs_tracking_and_jira(tmp_path):
    client, _, _ = _app(tmp_path, RELEASES_YAML, None)
    assert client.post("/releases/refresh",
                       headers={"origin": "http://testserver"}).status_code == 409


def test_the_qa_strip_and_config_members_follow_the_same_rule():
    org = {"kim dev": "Lee Lead", "lee lead": "Vee Pee", "vee pee": ""}
    roles = {"kim dev": "dev", "lee lead": "manager"}
    cfg = ReleasesConfig(project="P", managers=(
        __import__("radar.config", fromlist=["ReleaseManager"]).ReleaseManager(
            name="Lee Lead", members=("Sam Contractor",)),))
    verify = Ticket(key="A-1", summary="s", issue_type="Epic", status="Verify", stage="verify",
                    assignee="Vee Pee", qa_owner="Quinn", team="", since=None, owner="Kim Dev")
    contractor = _owned_epic("A-2", "Sam Contractor", owner="Kim Dev")
    view = release_view(cfg, ReleaseVersion(name="1.0.0"),
                        ReleaseData(name="1.0.0", tickets=(verify, contractor)),
                        date(2026, 1, 1), org=org, roles=roles)
    assert view["qa"][0]["tickets"][0]["worker"] == "Kim Dev"
    lanes = {d["name"]: [t["key"] for t in d["tickets"]]
             for m in view["managers"] for d in m["devs"]}
    assert lanes["Sam Contractor"] == ["A-2"]          # the config's list is the override


def test_an_executive_in_the_middle_of_the_chart_is_not_the_engineer():
    from radar.releases import org_roles, worker_of
    people = [
        {"name": "Cee Eo", "email": "ceo@x.com", "manager": "", "role": "manager"},
        {"name": "Vee Pee", "email": "vp@x.com", "manager": "Cee Eo", "role": "manager"},
        {"name": "Lee Lead", "email": "lee@x.com", "manager": "Vee Pee", "role": "manager"},
        {"name": "Kim Dev", "email": "kim@x.com", "manager": "Lee Lead", "role": "dev"},
    ]
    roles = org_roles(people)
    assert roles["vee pee"] == "director" and roles["lee lead"] == "manager"
    org = {p["name"].casefold(): p["manager"] for p in people}
    mgr = lambda p: org.get(p.casefold(), "")  # noqa: E731
    epic = _owned_epic("A-1", "Vee Pee", "", "Lee Lead")
    assert worker_of(epic, mgr, roles) == "Lee Lead"
    assert worker_of(_owned_epic("A-2", "Vee Pee"), mgr, roles) == "Vee Pee"  # nobody better
