"""A manager's team, found on EKB's org chart at sign-in, with nothing configured."""

from __future__ import annotations

from fastapi.testclient import TestClient

from radar import users as usersvc
from radar.config import load_config
from radar.db import Database
from radar.ekb_client import EkbClient, OrgDirectory
from radar.my_team import find_person, gitlab_for, own_gitlab, resolve
from radar.releases import ReleaseMonitor
from radar.web.accounts import CSRF_COOKIE
from radar.web.app import create_app
from tests.conftest import _BASE_CONFIG
from tests.test_releases import RELEASES_YAML, FakeEkb, FakeJira, _cfg

PEOPLE = [
    {"name": "Casey Lead", "email": "clead@example.com", "manager": "Big Boss"},
    {"name": "Jo Tanaka", "email": "jtanaka@example.com", "manager": "Casey Lead"},
    {"name": "Jay Fisk", "email": "jfisk@example.com", "manager": "Casey Lead"},
    {"name": "Nia Grey", "email": "niag@example.com", "manager": "Jo Tanaka"},
    {"name": "Kim Lone", "email": "klone@example.com", "manager": "Casey Lead"},
    {"name": "Other Lead", "email": "olead@example.com", "manager": "Big Boss"},
    {"name": "Sam Else", "email": "selse@example.com", "manager": "Other Lead",
     "gitlab": "sam.else"},
    {"name": "Deep Dev", "email": "ddev@example.com", "manager": "Nia Grey"},
]
CHART = [dict(p, email=p["email"].casefold(), manager_email="", gitlab=p.get("gitlab", ""))
         for p in PEOPLE]
KNOWN = {"tanaka", "fiskj", "niag", "sam.else", "clead", "someone"}


ME = {"email": "clead@example.com"}


def test_a_manager_gets_their_direct_reports():
    team = resolve(CHART, ME, KNOWN)
    assert team is not None and team.manager == "Casey Lead" and team.mine
    assert {m["name"] for m in team.members} == {"Jo Tanaka", "Jay Fisk", "Kim Lone"}
    assert team.usernames == ("fiskj", "tanaka")
    assert team.unmatched == ("Kim Lone",)        # never a made-up username
    assert team.label == "your team"
    assert [(t["name"], t["key"], t["size"]) for t in team.subs] == [
        ("Jo Tanaka", "jtanaka@example.com", 1)]


def test_teams_below_open_level_by_level():
    jo = resolve(CHART, ME, KNOWN, under="jtanaka@example.com")
    assert jo.manager == "Jo Tanaka" and jo.label == "Jo Tanaka's team"
    assert [m["name"] for m in jo.members] == ["Nia Grey"]
    assert [p["name"] for p in jo.path] == ["Jo Tanaka"]
    assert [t["name"] for t in jo.subs] == ["Nia Grey"]
    nia = resolve(CHART, ME, KNOWN, under="niag@example.com")   # two levels down
    assert [p["name"] for p in nia.path] == ["Jo Tanaka", "Nia Grey"]
    assert [m["name"] for m in nia.members] == ["Deep Dev"] and not nia.subs
    assert resolve(CHART, ME, KNOWN, under="Jo Tanaka").manager == "Jo Tanaka"  # by name


def test_only_teams_below_you_open():
    assert resolve(CHART, ME, KNOWN, under="olead@example.com") is None   # a peer
    assert resolve(CHART, ME, KNOWN, under="clead@example.com") is None  # yourself
    assert resolve(CHART, ME, KNOWN, under="nobody@example.com") is None
    assert resolve(CHART, {"email": "jtanaka@example.com"}, KNOWN,
                   under="clead@example.com") is None              # your boss
    assert resolve(CHART, ME, KNOWN, under="ddev@example.com") is None   # manages nobody


def test_someone_who_manages_nobody_has_no_team():
    assert resolve(CHART, {"email": "klone@example.com"}, KNOWN) is None
    assert resolve(CHART, {"email": "stranger@example.com"}, KNOWN) is None
    assert resolve([], {"email": "clead@example.com"}, KNOWN) is None


def test_people_are_found_by_their_email_only():
    assert find_person(CHART, {"email": "JFisk@Example.com"})["name"] == "Jay Fisk"
    # fields a member types in themselves cannot make them someone on the chart
    assert find_person(CHART, {"gitlab_username": "sam.else"}) is None
    assert find_person(CHART, {"display_name": "Casey Lead"}) is None
    assert resolve(CHART, {"display_name": "Casey Lead", "gitlab_username": "x"},
                   KNOWN) is None


def test_the_view_mode_survives_moving_around_the_hierarchy(tmp_path):
    client = _app(tmp_path)
    _sign_in(client, "cad")
    page = client.get("/?view=myteam:review").text
    assert "myteam:review:jtanaka%40example.com" in page
    assert "myteam:authored:jtanaka%40example.com" not in page


def test_gitlab_usernames_come_from_the_chart_or_a_seen_guess():
    assert gitlab_for(CHART[6], KNOWN) == "sam.else"                # EKB said so
    assert gitlab_for(CHART[3], KNOWN) == "niag"                  # e-mail local part
    assert gitlab_for(CHART[2], KNOWN) == "fiskj"                 # last name + initial
    assert gitlab_for(CHART[4], KNOWN) == ""                        # nothing seen
    assert gitlab_for(CHART[2], KNOWN | {"jfisk", "fisk"}) == "jfisk"  # e-mail first
    assert gitlab_for({"name": "Ann Bee"}, {"abee", "beea"}) == ""  # ambiguous: no guess
    assert own_gitlab(CHART, {"email": "jtanaka@example.com"}, KNOWN) == "tanaka"
    assert own_gitlab(CHART, {"gitlab_username": "mine"}, KNOWN) == "mine"


# ------------------------------------------------------------------ the board


def _app(tmp_path):
    cfg = _cfg()
    by_role = {"manager": [p for p in PEOPLE if p["name"] in ("Casey Lead",
                                                               "Other Lead", "Jo Tanaka")],
               "dev": [p for p in PEOPLE if p["name"] not in ("Casey Lead",
                                                              "Other Lead", "Jo Tanaka")]}
    org = OrgDirectory(EkbClient("https://ekb/mcp", "tok", poster=FakeEkb(by_role)))
    mon = ReleaseMonitor(cfg, FakeJira([], []), org=org)
    mon.refresh()
    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG + "auth:\n  mode: password\n" + RELEASES_YAML,
                    encoding="utf-8")
    config = load_config(path)
    db_path = str(tmp_path / "t.db")
    with Database(db_path) as db:
        for i, (author, title) in enumerate([("tanaka", "team work"),
                                             ("someone", "not the team"),
                                             ("niag", "a level down")], 1):
            db.conn.execute(
                "INSERT INTO mr_snapshots (project_id, mr_iid, title, author, web_url, "
                "source_branch, target_branch, state, created_at) "
                "VALUES (1, ?, ?, ?, 'https://g/1', 'b', 'main', 'opened', "
                "'2026-12-10T10:00:00+00:00')", (i, title, author))
            db.conn.execute(
                "INSERT INTO events (dedup_key, project_id, mr_iid, event_type, occurred_at, "
                "actor, reviewer) VALUES (?, 1, ?, 'review_requested', "
                "'2026-12-10T10:00:00+00:00', ?, 'reviewer1')", (f"k{i}", i, author))
        db.conn.commit()
        usersvc.add(db, "cad", by=None, admin=True, password="correct horse battery")
        usersvc.set_profile(db, "cad", email="clead@example.com")
        usersvc.add(db, "kim", by=None, password="correct horse battery")
        usersvc.set_profile(db, "kim", email="klone@example.com")
        for name in ("cad", "kim"):
            db.conn.execute("UPDATE users SET must_change_password = 0 WHERE name = ?", (name,))
        db.conn.commit()
    return TestClient(create_app(config, db_path, releases=mon))


def _sign_in(client, name):
    client.get("/login")
    client.post("/login", data={"name": name, "password": "correct horse battery",
                                "csrf": client.cookies.get(CSRF_COOKIE), "next": "/"})


def test_a_manager_lands_on_their_team_without_configuring_it(tmp_path):
    client = _app(tmp_path)
    _sign_in(client, "cad")
    page = client.get("/").text
    assert "My team · authored" in page and "Opened by your team" in page
    assert "team work" in page and "not the team" not in page
    assert "a level down" not in page                  # direct reports only
    assert "no GitLab account found for: " in page and "Kim Lone" in page
    assert "Teams under you:" in page and "myteam:authored:jtanaka%40example.com" in page
    jo = client.get("/?view=myteam:authored:jtanaka%40example.com").text
    assert "Opened by Jo Tanaka&#39;s team" in jo or "Opened by Jo Tanaka's team" in jo
    assert "a level down" in jo and "team work" not in jo
    peer = client.get("/?view=myteam:authored:olead%40example.com").text
    assert "not the team" in peer and "Opened by" not in peer  # not below you: unfiltered
    everything = client.get("/?view=").text
    assert "not the team" in everything
    assert "not the team" in client.get("/").text     # "All" is remembered


def test_someone_without_reports_sees_no_team_pills(tmp_path):
    client = _app(tmp_path)
    _sign_in(client, "kim")
    page = client.get("/").text
    assert "My team" not in page and "not the team" in page


def test_a_manager_whose_reports_have_no_open_mrs_starts_on_their_own_view(tmp_path):
    client = _app(tmp_path)
    with Database(str(tmp_path / "t.db")) as db:
        db.conn.execute("UPDATE mr_snapshots SET state = 'merged' WHERE author = 'tanaka'")
        db.conn.commit()
    _sign_in(client, "cad")
    page = client.get("/").text
    assert "Opened by your team" not in page and "My team · authored" in page


def test_a_team_view_that_cannot_be_shown_says_why(tmp_path):
    client = _app(tmp_path)
    _sign_in(client, "kim")                       # manages nobody
    assert "Nobody reports to you" in client.get("/?view=myteam:authored").text
    _sign_in(client, "cad")
    page = client.get("/?view=myteam:authored:olead%40example.com").text
    assert "not below you" in page
    with Database(str(tmp_path / "t.db")) as db:
        db.conn.execute("UPDATE users SET email = '' WHERE name = 'cad'")
        db.conn.commit()
    assert "no company e-mail" in client.get("/?view=myteam:authored").text


def test_a_large_chart_resolves_quickly():
    import time
    big = [{"name": f"P{i}", "email": f"p{i}@example.com", "manager": f"P{(i - 1) // 8}",
            "manager_email": "", "gitlab": ""} for i in range(1, 5000)]
    big.insert(0, {"name": "P0", "email": "p0@example.com", "manager": "", "manager_email": "",
                   "gitlab": ""})
    me = {"email": "p0@example.com"}
    resolve(big, me, set())                       # builds the index once
    started = time.perf_counter()
    for _ in range(50):
        deep = resolve(big, me, set(), under="p400@example.com")   # three levels down
        assert deep.manager == "P400" and len(deep.path) == 3
        assert resolve(big, me, set()).manager == "P0"
    assert time.perf_counter() - started < 1.0
