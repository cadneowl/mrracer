"""radar command-line interface.

    python -m radar poll-once     one polling pass, then exit
    python -m radar serve         run the dashboard + background poller
    python -m radar recompute     re-derive all obligations from the event log
    python -m radar validate      check config.yaml and exit
    python -m radar check         validate config + GitLab/Jira/DB connectivity
    python -m radar serve --capture        …and keep every run's raw event
                                  stream, for diagnose-stream to read back
    python -m radar diagnose-stream        read back the last captured run
                                  (or a file, or a whole directory)

Secrets come only from the environment: GITLAB_URL / GITLAB_TOKEN, and (for QA
context fetch) JIRA_BASE_URL / JIRA_EMAIL / JIRA_API_TOKEN. A Jenkins that does
not allow anonymous reads takes JENKINS_USER / JENKINS_TOKEN as well.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .commands import _CAPTURE_ENV, DEFAULT_CAPTURE_DIR
from .config import ConfigError, gitlab_credentials, load_config
from .db import Database
from .dotenv import load_dotenv
from .poller import poll_once
from .service import recompute as run_recompute
from .tls import sync_ca_bundle

log = logging.getLogger("radar")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
    )


def _make_source(config):
    from .gitlab_client import GitLabSource

    url, token = gitlab_credentials()
    return GitLabSource(url, token)


def _make_jenkins_monitor(config):
    """The CI strip's cache, or None when the config names no Jenkins jobs.

    Credentials are optional here, unlike GitLab's: an anonymous read is how
    most internal Jenkins instances are set up, and `radar check` is where a
    job that turns out to need a login gets reported.
    """
    if not config.jenkins.jobs:
        return None
    from .jenkins import JenkinsClient, JenkinsMonitor

    if not config.jenkins.verify_ssl:
        # Said out loud on every start, not just in `radar check`: a setting that
        # weakens a connection should not be discoverable only by reading the
        # config file someone else wrote months ago.
        log.warning(
            "jenkins.verify_ssl is false — Jenkins certificates are NOT verified; "
            "any host can present any certificate for these jobs"
        )
    client = JenkinsClient.from_env(verify_ssl=config.jenkins.verify_ssl)
    return JenkinsMonitor(config.jenkins.jobs, client)


def _make_release_monitor(config):
    """The Releases page's Jira reader, or None when no release is tracked or
    there is no Jira login (the page then says which variables to set)."""
    if not config.releases.enabled:
        return None
    from .jira_client import JiraClient
    from .releases import ReleaseMonitor

    try:
        client = JiraClient.from_env()
    except ConfigError as exc:
        log.warning("release tracking disabled: %s", exc.args[0].splitlines()[0])
        return None
    org = None
    rc = config.releases
    if rc.ekb_url:
        from .ekb_client import EkbClient, OrgDirectory, ekb_token

        token = ekb_token()
        if not token:
            log.warning("releases: ekb_url is set but EKB_MCP_TOKEN is not — no managers from EKB")
        else:
            if not rc.ekb_verify_ssl:
                log.warning("releases.ekb_verify_ssl is false — EKB's certificate is NOT verified")
            org = OrgDirectory(
                EkbClient(rc.ekb_url, token, ca_file=rc.ekb_ca_file or None,
                          verify=rc.ekb_verify_ssl),
                refresh_hours=rc.org_refresh_hours,
            )
    return ReleaseMonitor(rc, client, org)


def cmd_poll_once(args) -> int:
    config = load_config(args.config)
    with Database(str(config.database_path)) as db:
        result = poll_once(db, config, _make_source(config), full=args.full)
        summary = run_recompute(db, config)
    print(
        f"polled {result.projects} project(s): {result.mrs_seen} MRs seen, "
        f"{result.new_events} new events."
    )
    print(
        "obligation states — "
        + ", ".join(f"{k.lower()}={v}" for k, v in summary["summary"].items())
    )
    return 0


def cmd_recompute(args) -> int:
    config = load_config(args.config)
    with Database(str(config.database_path)) as db:
        summary = run_recompute(db, config)
    print(f"recomputed {summary['obligations']} obligation(s) from the event log.")
    print(", ".join(f"{k.lower()}={v}" for k, v in summary["summary"].items()))
    return 0


def _enable_capture(capture: str | None) -> str:
    """Turn stream capturing on for the skills this process will launch.

    Set here rather than per job, because the workers read the environment when
    they start one. An explicit variable wins over the flag: whoever exported
    it said what they wanted, and `--capture` is the convenient way to say the
    same thing, not a way to overrule them.
    """
    if capture and not os.environ.get(_CAPTURE_ENV):
        os.environ[_CAPTURE_ENV] = capture
    return os.environ.get(_CAPTURE_ENV, "")


def cmd_serve(args) -> int:
    import uvicorn

    from .scheduler import PollRunner, add_jenkins_job, add_poll_job, make_scheduler
    from .web.app import create_app

    config = load_config(args.config)
    db_path = str(config.database_path)
    # Ensure schema exists before the first request.
    Database(db_path).close()

    captured = _enable_capture(getattr(args, "capture", None))
    if captured:
        log.info(
            "capturing every run's raw event stream to %s — read one back with "
            "`radar diagnose-stream`", Path(captured).absolute()
        )

    scheduler = make_scheduler()

    # The poller is built first: the board's "refresh now" button runs the same
    # pass on demand, so the app needs a handle on it. No credentials -> no
    # runner -> the app serves read-only and hides the button.
    runner = None
    try:
        source = _make_source(config)
        runner = PollRunner(config, db_path, lambda: source)
        add_poll_job(scheduler, runner, config.gitlab.poll_interval_minutes)
        log.info("background poller enabled (every %d min)", config.gitlab.poll_interval_minutes)
    except ConfigError as exc:
        log.warning("background poller disabled: %s", exc.args[0].splitlines()[0])
        log.warning("serving read-only from existing data; set GITLAB_URL/GITLAB_TOKEN to poll")

    # Deliberately not inside that try: the CI strip has nothing to do with
    # GitLab credentials, and a board that cannot poll can still watch Jenkins.
    monitor = _make_jenkins_monitor(config)
    if monitor is not None:
        add_jenkins_job(scheduler, monitor, config.jenkins.poll_interval_seconds)
        log.info(
            "watching %d Jenkins job(s) (every %ds)",
            len(config.jenkins.jobs),
            config.jenkins.poll_interval_seconds,
        )

    releases = _make_release_monitor(config)
    if releases is not None:
        from .scheduler import add_releases_job

        add_releases_job(scheduler, releases, config.releases.poll_interval_minutes)
        rc = config.releases
        log.info(
            "tracking releases of %s: %s, every %d min; managers from %s",
            rc.project,
            f"up to {rc.max_releases} found in Jira" if rc.auto
            else f"{len(rc.versions)} pinned",
            rc.poll_interval_minutes,
            "EKB's org chart" if releases.has_org
            else ("the config" if rc.managers else "nowhere yet"),
        )

    if scheduler.get_jobs():
        scheduler.start()

    app = create_app(
        config, db_path, poll_now=runner.run if runner else None, jenkins=monitor,
        releases=releases,
    )
    _warn_about_accounts(config, db_path, args.host)

    # Single worker on purpose: the poller (APScheduler) and the in-memory
    # command-job registry live in this process. Running multiple workers
    # would start N pollers and split job state across processes.
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            log_level="warning",
            timeout_graceful_shutdown=3,
            # Behind Caddy: believe X-Forwarded-For/-Proto from it only, so
            # sign-in limits see each user's own address and cookies are Secure.
            proxy_headers=bool(config.auth.trusted_proxies),
            forwarded_allow_ips=list(config.auth.trusted_proxies) or None,
        )
    )
    app.state.server = server  # the Settings page's Restart asks it to stop
    app.state.can_restart = True
    try:
        server.run()
    finally:
        # `running` rather than a None check: with neither GitLab credentials nor
        # Jenkins jobs there is nothing to schedule, and shutting down a
        # scheduler that was never started raises.
        if scheduler.running:
            scheduler.shutdown(wait=False)
    if getattr(app.state, "restart_requested", False):
        # Settings saved and Restart pressed: start again in this process, with
        # the same command line and environment, so config.yaml is read anew.
        log.warning("restarting to apply config.yaml")
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
    return 0


def _warn_about_accounts(config, db_path: str, host: str) -> None:
    from . import users as usersvc

    if not config.auth.accounts:
        if host not in ("127.0.0.1", "localhost", "::1"):
            log.warning(
                "serving on %s with no sign-in (auth.mode: none): anyone who can reach this "
                "port can run skills and change Settings. On a server set auth.mode: password.",
                host,
            )
        return
    with Database(db_path) as db:
        if usersvc.count(db) == 0:
            log.warning(
                "sign-in is on and there are no accounts yet — create the first admin with "
                "`radar users add <name> --admin`"
            )
    if not config.auth.trusted_proxies:
        log.warning(
            "auth.trusted_proxies is empty — behind a reverse proxy, name it there so "
            "sign-in limits see each user's own address and cookies are marked Secure"
        )


def cmd_users(args) -> int:
    """Accounts from the server's command line: the first admin, and a way back
    in for an admin who lost their password."""
    import getpass

    from . import users as usersvc

    config = load_config(args.config)
    if not config.auth.accounts:
        print("note: auth.mode is not 'password' in config.yaml, so radar does not ask anyone "
              "to sign in yet", file=sys.stderr)
    with Database(str(config.database_path)) as db:
        try:
            if args.action == "list":
                for u in usersvc.list_(db):
                    flags = [f for f, on in (("admin", u["is_admin"]), ("disabled", u["disabled"]),
                             ("temporary password", u["must_change_password"])) if on]
                    gitlab = f" @{u['gitlab_username']}" if u["gitlab_username"] else ""
                    print(f"{u['name']}{gitlab}  {u['display_name']}  {', '.join(flags)}".rstrip())
                return 0
            if not args.name:
                print("a user name is needed", file=sys.stderr)
                return 2
            if args.action == "add":
                password = None
                if args.password:
                    password = getpass.getpass(f"password for {args.name}: ")
                    if password != getpass.getpass("again: "):
                        print("the two passwords are not the same", file=sys.stderr)
                        return 2
                user, secret = usersvc.add(
                    db, args.name, by=None, admin=args.admin,
                    display_name=args.display_name or "", gitlab_username=args.gitlab or "",
                    password=password,
                )
                role = "admin" if user["is_admin"] else "member"
                if password is None:
                    print(f"added {user['name']} ({role}). "
                          f"Temporary password, shown once: {secret}")
                    print("They choose their own at first sign-in.")
                else:
                    print(f"added {user['name']} ({role}).")
            elif args.action == "reset":
                secret = usersvc.reset_password(db, args.name, by=None)
                print(f"new temporary password for {args.name}, shown once: {secret}")
            elif args.action == "set-password":
                password = getpass.getpass(f"new password for {args.name}: ")
                if password != getpass.getpass("again: "):
                    print("the two passwords are not the same", file=sys.stderr)
                    return 2
                usersvc.set_password(db, args.name, password)
                print(f"password set for {args.name}; their other sign-ins are ended.")
            elif args.action in ("disable", "enable"):
                usersvc.set_disabled(db, args.name, args.action == "disable", by=None)
                print(f"{args.name} {args.action}d.")
            elif args.action in ("admin", "member"):
                usersvc.set_admin(db, args.name, args.action == "admin", by=None)
                print(f"{args.name} is now {'an admin' if args.action == 'admin' else 'a member'}.")
        except usersvc.AccountError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    return 0


def cmd_validate(args) -> int:
    config = load_config(args.config)
    print(f"config OK: {len(config.gitlab.projects)} project(s), {len(config.slas)} SLA rule(s).")
    print(f"default timezone: {config.calendar.default_timezone}")
    return 0


_CHECK_SYMBOL = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "skip": "skip"}


def cmd_check(args) -> int:
    """Validate config, DB, and external connectivity (GitLab, Jira, commands)."""
    from .diagnostics import run_checks

    config = load_config(args.config)
    checks = run_checks(config, config_path=args.config)
    width = max(len(c.name) for c in checks)
    failed = warned = 0
    for c in checks:
        print(f"[{_CHECK_SYMBOL.get(c.status, '?')}] {c.name.ljust(width)}  {c.detail}")
        failed += c.status == "fail"
        warned += c.status == "warn"
    print()
    if failed:
        print(f"{failed} check(s) FAILED, {warned} warning(s).")
        return 1
    print(f"all checks passed ({warned} warning(s))." if warned else "all checks passed.")
    return 0


def cmd_diagnose_stream(args) -> int:
    """Read back captured runs and say what happened to them.

    Takes no config and touches no network: the files are the whole input, so a
    stream captured on the machine that saw the problem can be read anywhere.

    With no path it reads the newest capture in the default directory, because
    the run someone wants to look at is almost always the one that just went
    wrong. A directory compares its runs side by side — which is the shape of
    the question when a pipeline's steps behave differently from each other.
    """
    from .streamdiag import compare, diagnose, newest

    path = Path(args.file or os.environ.get(_CAPTURE_ENV) or DEFAULT_CAPTURE_DIR)
    try:
        if path.is_dir():
            files = sorted(path.glob("*.jsonl"))
            if not files:
                print(f"no captured runs in {path}. Start radar with "
                      f"`serve --capture` and run a skill.", file=sys.stderr)
                return 1
            if args.all or len(files) == 1:
                print(compare(files) if len(files) > 1 else diagnose(files[0], args.rows))
                return 0
            latest = newest(files)
            print(f"{len(files)} captured runs in {path}; reading the newest. "
                  f"Use --all to compare them.\n")
            print(diagnose(latest, rows=args.rows))
            return 0
        print(diagnose(path, rows=args.rows))
    except OSError as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1
    except (ValueError, TypeError, KeyError) as exc:
        # The file is the whole input and it may not have been written by radar
        # — a stream redirected to disk by hand, or edited on the way here. A
        # field of the wrong shape is worth saying plainly; a traceback from a
        # diagnostic is one more thing to diagnose.
        print(f"{path} is not a stream this can read ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="radar", description=__doc__)
    parser.add_argument("-c", "--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    poll = sub.add_parser("poll-once", help="one polling pass then exit")
    poll.add_argument(
        "--full",
        action="store_true",
        help="re-fetch every open MR, ignoring the last-polled watermark "
        "(use once after upgrading, to backfill discussion threads)",
    )
    poll.set_defaults(func=cmd_poll_once)
    sub.add_parser("recompute", help="re-derive obligations from events").set_defaults(
        func=cmd_recompute
    )
    sub.add_parser("validate", help="validate config.yaml").set_defaults(func=cmd_validate)
    sub.add_parser(
        "check", help="validate config, DB, and GitLab/Jira connectivity"
    ).set_defaults(func=cmd_check)

    stream = sub.add_parser(
        "diagnose-stream",
        help="read back a captured run (default: the newest one)",
    )
    stream.add_argument(
        "file", nargs="?",
        help="a captured .jsonl, a raw stream-json dump, or a directory of them "
        "(default: the capture directory)",
    )
    stream.add_argument(
        "--all", action="store_true",
        help="compare every run in the directory instead of reading the newest",
    )
    stream.add_argument(
        "--rows", type=int, default=40,
        help="how many requests to table, head and tail (default 40; 0 for all)",
    )
    stream.set_defaults(func=cmd_diagnose_stream)

    serve = sub.add_parser("serve", help="run dashboard + background poller")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument(
        "--capture", nargs="?", const=DEFAULT_CAPTURE_DIR, metavar="DIR",
        help="keep every run's raw event stream in DIR (default: "
        f"./{DEFAULT_CAPTURE_DIR}) for `radar diagnose-stream` to read back",
    )
    serve.set_defaults(func=cmd_serve)

    users = sub.add_parser(
        "users", help="manage sign-in accounts (auth.mode: password)",
        description="Accounts for a radar server. Create the first admin here; after that, "
        "admins manage accounts on the Users page.",
    )
    users.add_argument(
        "action",
        choices=["list", "add", "reset", "set-password", "disable", "enable", "admin", "member"],
    )
    users.add_argument("name", nargs="?")
    users.add_argument("--admin", action="store_true", help="add: make them an admin")
    users.add_argument("--display-name", help="add: the name shown on the page")
    users.add_argument("--gitlab", help="add: their GitLab username (their default board view)")
    users.add_argument(
        "--password", action="store_true",
        help="add: type a password now instead of a temporary one",
    )
    users.set_defaults(func=cmd_users)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(getattr(args, "verbose", False))
    # Order matters: the CA bundle is one of the things a .env is most likely to
    # carry, so the file has to be read before anything is propagated from the
    # environment — otherwise there is nothing there to propagate.
    dotenv = load_dotenv(getattr(args, "config", None))
    for problem in dotenv.problems:
        log.warning("%s", problem)
    if dotenv.files:
        log.debug(".env: %s", dotenv.summary())
    # Before anything opens a socket, and after logging exists so the result is
    # reported the same way as everything else.
    bundle = sync_ca_bundle()
    if bundle and bundle.problem:
        log.warning("%s", bundle.problem)
    elif bundle and bundle.applied:
        log.debug("CA bundle: %s", bundle.summary())
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
