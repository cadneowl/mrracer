"""The Settings page: config.yaml edited from the browser."""

from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient

from radar import settings as settingsvc
from radar import users as usersvc
from radar.config import load_config
from radar.db import Database
from radar.web.accounts import CSRF_COOKIE
from radar.web.app import create_app
from tests.conftest import _BASE_CONFIG

PASSWORD = "correct horse battery"
COMMENTED = "# radar's own config — keep this comment\n" + _BASE_CONFIG.replace(
    "  poll_interval_minutes: 10",
    "  poll_interval_minutes: 10  # minutes between polls",
)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(COMMENTED, encoding="utf-8")
    return p


def _digest(path) -> str:
    return settingsvc.digest(path.read_text(encoding="utf-8"))


def test_every_block_radar_reads_has_a_form():
    # the blocks load_config reads (config.py), each with an editor here
    read = {"gitlab", "database", "calendar", "slas", "waive", "gateway", "skills", "jira",
            "jenkins", "deslopify", "teams", "models", "gamification", "auth", "releases"}
    assert read == set(settingsvc.ROOTS)


def test_view_has_values_and_digest(path):
    data = settingsvc.view(path)
    assert data["values"]["gitlab"]["projects"] == ["group/hub-backend"]
    assert data["digest"] == _digest(path)
    # yaml-typed blocks travel as text
    assert "points" in data["values"]["gamification"][settingsvc.YAML_MARK]


def test_save_keeps_comments_and_unknown_keys(path):
    raw = yaml.safe_load(path.read_text())
    gitlab = {**raw["gitlab"], "poll_interval_minutes": 5, "someday": "kept"}
    audits = []
    cfg, diff = settingsvc.save(
        path, user="ann", base_digest=_digest(path), changes={"gitlab": gitlab},
        on_audit=lambda *a: audits.append(a),
    )
    text = path.read_text()
    assert cfg.gitlab.poll_interval_minutes == 5
    assert "# radar's own config — keep this comment" in text
    assert "# minutes between polls" in text
    assert "someday: kept" in text
    assert "-  poll_interval_minutes: 10" in diff and "+  poll_interval_minutes: 5" in diff
    assert path.with_name("config.yaml.bak").read_text() == COMMENTED
    assert audits[0][0] == "ann" and audits[0][2]["blocks"] == ["gitlab"]


def test_a_config_radar_would_not_load_is_not_written(path):
    with pytest.raises(settingsvc.SettingsError) as exc:
        settingsvc.save(path, user="ann", base_digest=_digest(path),
                        changes={"gitlab": {"projects": [], "poll_interval_minutes": 10}})
    assert "gitlab.projects" in exc.value.problems[0]
    assert path.read_text() == COMMENTED


def test_a_save_over_someone_elses_is_refused(path):
    stale = _digest(path)
    path.write_text(COMMENTED + "\n# edited on the server\n")
    with pytest.raises(settingsvc.Conflict):
        settingsvc.save(path, user="ann", base_digest=stale, text=COMMENTED)


def test_removing_a_block_brings_its_defaults_back(path):
    settingsvc.save(path, user="ann", base_digest=_digest(path), changes={"waive": None})
    assert "waive" not in yaml.safe_load(path.read_text())


def test_yaml_fields_are_parsed_on_the_server(path):
    skills = [{
        "name": "echo", "enabled": True, "command": "echo {source_root}",
        "source": {settingsvc.YAML_MARK: f"{path.parent}\n"},
    }]
    cfg, _ = settingsvc.save(path, user="ann", base_digest=_digest(path),
                             changes={"skills": skills})
    assert cfg.skill_by_name("echo").source is not None
    with pytest.raises(settingsvc.SettingsError, match="not valid YAML"):
        settingsvc.save(path, user="ann", base_digest=_digest(path), changes={
            "gamification": {settingsvc.YAML_MARK: "a: [unclosed"},
        })


def test_whole_file_save(path):
    new = COMMENTED.replace("draft: true", "draft: false")
    cfg, _ = settingsvc.save(path, user="ann", base_digest=_digest(path), text=new)
    assert cfg.waive.draft is False


def test_a_duplicate_key_is_explained(path):
    twice = "teams:\n  - {name: a, members: [x]}\nteams:\n  - {name: b, members: [y]}\n"
    path.write_text(COMMENTED + twice)
    with pytest.raises(settingsvc.SettingsError, match="twice"):
        settingsvc.render(path, {"waive": {"draft": False}})


def test_new_values_read_back_as_written(path):
    import yaml

    text = settingsvc.render(path, {"teams": [
        {"name": "no", "members": ["on", "yes", "17:30", "Smith, John", "plain"]}]})
    team = yaml.safe_load(text)["teams"][0]
    assert team == {"name": "no", "members": ["on", "yes", "17:30", "Smith, John", "plain"]}


def test_pending_says_when_a_restart_is_needed(path):
    running = load_config(path)
    assert settingsvc.pending(running, path) is None
    settingsvc.save(path, user="ann", base_digest=_digest(path), changes={"waive": None})
    assert settingsvc.pending(running, path)


# ------------------------------------------------------------------ the routes


def _admin_client(path, tmp_path):
    path.write_text(COMMENTED + "auth:\n  mode: password\n")
    db_path = tmp_path / "s.db"
    with Database(db_path) as d:
        usersvc.add(d, "root", by=None, admin=True, password=PASSWORD)
    client = TestClient(create_app(load_config(path), str(db_path)))
    client.get("/login")
    client.post("/login", data={"name": "root", "password": PASSWORD,
                                "csrf": client.cookies.get(CSRF_COOKIE)})
    return client, db_path


def test_settings_routes_save_and_audit(path, tmp_path):
    client, db_path = _admin_client(path, tmp_path)
    page = client.get("/settings")
    assert page.status_code == 200 and "settings-data" in page.text
    headers = {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE)}
    raw = yaml.safe_load(path.read_text())

    bad = client.post("/settings/check", headers=headers, json={
        "changes": {"calendar": {**raw["calendar"], "default_timezone": "Mars/Olympus"}}})
    assert bad.status_code == 400 and "Mars/Olympus" in bad.json()["problems"][0]

    ok = client.post("/settings", headers=headers, json={
        "digest": _digest(path), "changes": {"waive": {"draft": False, "labels": ["wip"]}}})
    assert ok.status_code == 200, ok.text
    assert ok.json()["pending"]
    assert yaml.safe_load(path.read_text())["waive"] == {"draft": False, "labels": ["wip"]}

    stale = client.post("/settings", headers=headers, json={
        "digest": "0" * 16, "changes": {"waive": None}})
    assert stale.status_code == 409 and stale.json()["conflict"]

    with Database(db_path) as d:
        log = usersvc.audit_log(d)
    assert log[0]["action"] == "settings.save" and log[0]["user"] == "root"
    assert "+  labels: [wip]" in log[0]["detail"]["diff"]
    assert "History" in client.get("/settings").text


def test_restart_needs_serve(path, tmp_path):
    client, _ = _admin_client(path, tmp_path)
    headers = {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE)}
    resp = client.post("/settings/restart", headers=headers)
    assert resp.status_code == 400 and "radar serve" in resp.json()["error"]
