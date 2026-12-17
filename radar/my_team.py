"""Who someone's team is, worked out from EKB's org chart, so nobody configures it.

When the person signed in manages anyone on the chart, their team is their
direct reports, and the board offers "My team" filters built from those
people's GitLab usernames. From there they can open the team of any manager
below them, level by level, down the hierarchy. Someone who manages nobody gets no
team; their own GitLab username is still found the same way, so their personal
view works without an admin typing it in.

GitLab usernames come from the chart when EKB gives them (``gitlab``); else
from the e-mail's local part, or a name-based guess, accepted only when radar
has seen exactly that username on a merge request — never a made-up one.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from .config import Team
from .db import Database

VIEW_PREFIX = "myteam:"  # myteam:<authored|review>[:<manager e-mail or name>]


@dataclass(frozen=True)
class MyTeam:
    """One manager's direct reports, seen by someone at or above that manager."""

    manager: str                         # whose team this is
    members: tuple[dict[str, Any], ...]  # direct reports: name, email, gitlab ('' if unknown)
    viewer: str = ""                     # the signed-in person's name on the chart
    path: tuple[dict[str, str], ...] = ()  # managers from the viewer's report down to `manager`
    subs: tuple[dict[str, Any], ...] = ()  # members who manage people: name, key, size
    as_of: str = ""

    @property
    def mine(self) -> bool:
        return not self.path

    @property
    def label(self) -> str:
        return "your team" if self.mine else f"{self.manager}'s team"

    @property
    def usernames(self) -> tuple[str, ...]:
        return tuple(sorted({m["gitlab"] for m in self.members if m["gitlab"]}))

    @property
    def unmatched(self) -> tuple[str, ...]:
        return tuple(m["name"] for m in self.members if not m["gitlab"])

    def as_team(self) -> Team:
        return Team(name=self.label, members=self.usernames)


def known_gitlab_users(db: Database) -> set[str]:
    """Every GitLab username radar has seen: MR authors, reviewers, event actors."""
    rows = db.conn.execute(
        "SELECT author FROM mr_snapshots WHERE author IS NOT NULL AND author != '' "
        "UNION SELECT reviewer FROM obligations WHERE reviewer != '' "
        "UNION SELECT actor FROM events WHERE actor IS NOT NULL AND actor != ''"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def find_person(people: list[dict], account: dict) -> dict | None:
    """The chart's entry for a radar account, by its e-mail only: the one field a
    member cannot set themselves (the provider vouched for it, or an admin typed
    it). A display name or GitLab username would let anyone claim to be a manager."""
    email = _fold(account.get("email") or "")
    if not email:
        return None
    return next((p for p in people if p.get("email") == email), None)


def gitlab_for(person: dict, known: set[str]) -> str:
    """A person's GitLab username: the chart's, else a guess radar has seen on GitLab."""
    if person.get("gitlab"):
        return str(person["gitlab"])
    by_fold = {_fold(u): u for u in known}
    local = _fold((person.get("email") or "").split("@", 1)[0])
    if local and local in by_fold:
        return by_fold[local]
    words = [w for w in re.split(r"[^a-z0-9]+", _fold(person.get("name") or "")) if w]
    if len(words) < 2:
        return ""
    first, last = words[0], words[-1]
    guesses = {first[0] + last, last + first[0], first + last[0], first + last,
               first + "." + last, last, first[0] + "." + last}
    hits = {by_fold[g] for g in guesses if g in by_fold}
    return hits.pop() if len(hits) == 1 else ""


def person_key(p: dict) -> str:
    """How a view names a manager: their e-mail, else their name."""
    return p.get("email") or _fold(p.get("name", ""))


def direct_reports(people: list[dict], boss: dict) -> list[dict]:
    names = {_fold(boss.get("name", "")), boss.get("email", "")} - {""}
    return [p for p in people if p is not boss
            and (_fold(p.get("manager", "")) in names or p.get("manager_email") in names)]


def _path(people: list[dict], top: dict, target: dict) -> list[dict] | None:
    """The managers from ``top`` down to ``target`` (both included), or None if
    ``target`` is not below ``top``."""
    seen = {id(top)}
    frontier: list[list[dict]] = [[top]]
    while frontier:
        nxt = []
        for chain in frontier:
            if chain[-1] is target:
                return chain
            for p in direct_reports(people, chain[-1]):
                if id(p) not in seen:
                    seen.add(id(p))
                    nxt.append(chain + [p])
        frontier = nxt
    return None


def resolve(people: list[dict], account: dict | None, known: set[str],
            as_of: str = "", under: str = "") -> MyTeam | None:
    """The direct reports of whoever is signed in — or, with ``under`` (a manager's
    e-mail or name), of a manager anywhere below them. None if they manage nobody,
    or ``under`` is not in their part of the chart."""
    if not account or not people:
        return None
    me = find_person(people, account)
    if me is None:
        return None
    boss, path = me, []
    if under:
        want = _fold(under)
        target = next((p for p in people if person_key(p) == want), None) or next(
            (p for p in people if _fold(p.get("name", "")) == want), None)
        chain = _path(people, me, target) if target is not None else None
        if not chain or len(chain) < 2:
            return None
        boss, path = target, chain[1:]
    below = direct_reports(people, boss)
    if not below:
        return None
    members = tuple({"name": p.get("name", ""), "email": p.get("email", ""),
                     "gitlab": gitlab_for(p, known), "direct": True} for p in below)
    subs = tuple({"name": p.get("name", ""), "key": person_key(p),
                  "size": len(direct_reports(people, p))}
                 for p in below if direct_reports(people, p))
    return MyTeam(manager=boss.get("name", ""), members=members, viewer=me.get("name", ""),
                  path=tuple({"name": p.get("name", ""), "key": person_key(p)} for p in path),
                  subs=subs, as_of=as_of)


def own_gitlab(people: list[dict], account: dict | None, known: set[str]) -> str:
    """The signed-in person's GitLab username: theirs if set, else found on the chart."""
    if not account:
        return ""
    if account.get("gitlab_username"):
        return str(account["gitlab_username"])
    me = find_person(people, account) if people else None
    if me is not None:
        return gitlab_for(me, known)
    local = _fold((account.get("email") or "").split("@", 1)[0])
    return next((u for u in known if _fold(u) == local), "") if local else ""
