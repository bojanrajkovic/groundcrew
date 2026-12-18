from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from conftest import (
    add_origin_commit,
    clone,
    entry,
    git,
    make_repo,
    script,
    write_config,
    write_session,
)

from groundcrew import claude_api, claude_state, cli, config, github, supervise
from groundcrew.config import RepoSettings, _RegistryEntry
from groundcrew.daemon import (
    Daemon,
    JournalPriority,
    discover_unregistered,
    log_handler,
    next_nightly,
    notify,
)
from groundcrew.supervise import CrashTracker, WarningKind

# ── the notifier contract ───────────────────────────────────────────────────


def test_notify_passes_title_and_message_as_argv_and_env(sandbox: Path) -> None:
    out = sandbox / "out.txt"
    notifier = script(
        sandbox / "notifier", f'echo "$1|$2|$GROUNDCREW_TITLE|$GROUNDCREW_MESSAGE" > {out}'
    )

    notify((str(notifier),), "Title", "Body text")

    assert out.read_text().strip() == "Title|Body text|Title|Body text"


def test_notify_nonzero_exit_logged_not_raised(
    sandbox: Path, caplog: pytest.LogCaptureFixture
) -> None:
    notifier = script(sandbox / "notifier", "echo doom >&2\nexit 3")

    notify((str(notifier),), "T", "M")

    assert "notifier failed" in caplog.text
    assert "doom" in caplog.text


def test_notify_timeout_logged_not_raised(sandbox: Path, caplog: pytest.LogCaptureFixture) -> None:
    notifier = script(sandbox / "notifier", "sleep 5")

    notify((str(notifier),), "T", "M", timeout=0.2)

    assert "notifier failed" in caplog.text


def test_notify_unconfigured_suppressed(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO", logger="groundcrew"):
        notify((), "T", "M")

    assert "suppressed" in caplog.text


# ── shell end-to-end: freshness through real git, hooks, and notifier ───────


def test_freshen_runs_hook_in_repo_after_branch_move(sandbox: Path) -> None:
    root = sandbox / "projects"
    origin = make_repo(root / "origin")
    repo = clone(origin, root / "repo")
    add_origin_commit(origin)
    marker = sandbox / "hook-ran"
    hook = script(sandbox / "hook", f"pwd > {marker}")
    write_config(sandbox, f'[hooks]\npost_pull = ["{hook}"]\n')
    daemon = Daemon(config.load())

    daemon.freshen(repo, daemon.repo(entry(repo)), time.time())

    assert marker.read_text().strip() == str(repo)


def test_freshen_skips_the_pull_while_a_session_works_in_the_main_checkout(
    sandbox: Path,
) -> None:
    """A session mid-turn in the checkout would have the tree moved under it."""
    root = sandbox / "projects"
    origin = make_repo(root / "origin")
    repo = clone(origin, root / "repo")
    add_origin_commit(origin)
    before = git(repo, "rev-parse", "HEAD").stdout.strip()
    daemon = Daemon(config.load())  # spawn defaults to worktree

    engine = subprocess.Popen(["sleep", "30"])
    try:
        write_session(
            engine.pid,
            "sess-indir",
            str(repo),
            int(time.time() * 1000),
            entrypoint="sdk-cli",
            bridgeSessionId="session_rc",
        )
        daemon.freshen(repo, daemon.repo(entry(repo)), time.time())
    finally:
        engine.kill()
        engine.wait()

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == before
    assert WarningKind.DEFERRED in daemon.repo(entry(repo)).warnings


def test_freshen_waits_on_a_headless_run_in_the_checkout(sandbox: Path) -> None:
    """A cron `claude -p` is not an engine, but a pull still rewrites its files.

    Restart safety asks who owns a session; a pull asks who is editing it. A
    routine working in the checkout blocks a pull just as an engine does.
    """
    root = sandbox / "projects"
    origin = make_repo(root / "origin")
    repo = clone(origin, root / "repo")
    add_origin_commit(origin)
    before = git(repo, "rev-parse", "HEAD").stdout.strip()
    daemon = Daemon(config.load())

    cron = subprocess.Popen(["sleep", "30"])
    try:
        # no bridgeSessionId: this is not the supervisor's session
        write_session(
            cron.pid, "sess-cron", str(repo), int(time.time() * 1000), entrypoint="sdk-cli"
        )
        daemon.freshen(repo, daemon.repo(entry(repo)), time.time())
    finally:
        cron.kill()
        cron.wait()

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == before
    assert WarningKind.DEFERRED in daemon.repo(entry(repo)).warnings


def test_freshen_pulls_past_an_idle_in_dir_session(sandbox: Path) -> None:
    """`create_session_in_dir` parks an anchor session in the root for the

    supervisor's whole life. Blocking on its presence would retire the pull
    entirely; only a session actually working there may block one.
    """
    root = sandbox / "projects"
    origin = make_repo(root / "origin")
    repo = clone(origin, root / "repo")
    add_origin_commit(origin)
    before = git(repo, "rev-parse", "HEAD").stdout.strip()
    daemon = Daemon(config.load())  # spawn defaults to worktree

    engine = subprocess.Popen(["sleep", "30"])
    try:
        # startedAt is written after the child exists, or live_sessions drops it
        # as a PID-reuse leftover. Idleness comes from advancing now instead.
        write_session(
            engine.pid,
            "sess-anchor",
            str(repo),
            int(time.time() * 1000),
            entrypoint="sdk-cli",
            bridgeSessionId="session_rc",
        )
        daemon.freshen(repo, daemon.repo(entry(repo)), time.time() + config.QUIET_SECONDS + 60)
    finally:
        engine.kill()
        engine.wait()

    assert git(repo, "rev-parse", "HEAD").stdout.strip() != before
    assert WarningKind.DEFERRED not in daemon.repo(entry(repo)).warnings


def test_freshen_hook_failure_reaches_the_real_notifier(sandbox: Path) -> None:
    root = sandbox / "projects"
    origin = make_repo(root / "origin")
    repo = clone(origin, root / "repo")
    add_origin_commit(origin)
    hook = script(sandbox / "hook", "echo kaboom >&2\nexit 1")
    sent = sandbox / "sent.txt"
    notifier = script(sandbox / "notifier", f'echo "$1|$2" > {sent}')
    write_config(
        sandbox,
        f'[notify]\ncommand = ["{notifier}"]\n\n[hooks]\npost_pull = ["{hook}"]\n',
    )
    daemon = Daemon(config.load())
    sr = daemon.repo(entry(repo))

    daemon.freshen(repo, sr, time.time())

    assert "post_pull failed" in sent.read_text()
    assert "kaboom" in sent.read_text()
    assert WarningKind.POST_PULL in sr.warnings


# ── shell end-to-end: the spawn ramp with real processes ────────────────────


def test_reconcile_ramps_spawns_across_passes(sandbox: Path) -> None:
    fake_claude = script(sandbox / "fake-claude", "exec sleep 30")
    write_config(sandbox, f'[claude]\nbin = "{fake_claude}"\n')
    # real repos: the default worktree spawn mode needs one
    registry = [make_repo(sandbox / "projects" / f"repo{i}") for i in range(5)]
    (sandbox / "claude.json").write_text("{}")
    claude_state.seed_trust(registry)
    daemon = Daemon(config.load())
    try:
        daemon.reconcile([entry(r) for r in registry], time.time())
        up_after_first = sum(1 for sr in daemon.fleet.values() if sr.supervisor)

        daemon.reconcile([entry(r) for r in registry], time.time())
        up_after_second = sum(1 for sr in daemon.fleet.values() if sr.supervisor)
    finally:
        for sr in daemon.fleet.values():
            if sr.supervisor and sr.supervisor.handle:
                sr.supervisor.handle.kill()
                sr.supervisor.handle.wait()

    assert up_after_first == config.MAX_SPAWNS_PER_PASS
    assert up_after_second == 5


def test_reconcile_skips_untrusted_repos(sandbox: Path) -> None:
    repo = sandbox / "projects" / "untrusted"
    repo.mkdir()
    (sandbox / "claude.json").write_text("{}")
    daemon = Daemon(config.load())

    daemon.reconcile([entry(repo)], time.time())

    sr = daemon.fleet[repo]
    assert sr.supervisor is None
    assert WarningKind.UNTRUSTED in sr.warnings


# ── shell end-to-end: drift restart terminates a real supervisor ────────────


def test_converge_restarts_a_real_drifted_supervisor(sandbox: Path) -> None:
    fake_claude = script(sandbox / "fake-claude", "exec sleep 30")
    repo = sandbox / "projects" / "repo"
    repo.mkdir()
    daemon = Daemon(config.load())
    sr = daemon.repo(entry(repo))
    # launched with default args; entity wants capacity 4 → args drift
    sr.settings = RepoSettings(capacity=4)
    sr.supervisor = supervise.spawn(repo, "1.0.0", RepoSettings(), binary=fake_claude)
    handle = sr.supervisor.handle
    assert handle is not None
    daemon.binary_version = "1.0.0"

    daemon.converge(repo, sr, sessions=[])

    # read through the fleet, not the narrowed local, so mypy doesn't
    # consider the assertion statically false
    assert daemon.fleet[repo].supervisor is None
    assert handle.poll() is not None  # the real process is gone


def test_converge_spares_a_supervisor_whose_session_waits_on_a_background_task(
    sandbox: Path,
) -> None:
    """Silence satisfies the quiet window; the task it started has still not ended."""
    write_config(sandbox, "[timing]\nquiet_seconds = 0\n")  # quiet is satisfied
    fake_claude = script(sandbox / "fake-claude", "exec sleep 30")
    repo = sandbox / "projects" / "repo"
    repo.mkdir()
    daemon = Daemon(config.load())  # create_session_in_dir on: only quiet is in play
    sr = daemon.repo(entry(repo))
    sr.supervisor = supervise.spawn(repo, "0.9.0", RepoSettings(), binary=fake_claude)
    handle = sr.supervisor.handle
    assert handle is not None
    daemon.binary_version = "1.0.0"  # version drift

    transcripts = config.claude_home() / "projects" / "-repo"
    transcripts.mkdir(parents=True)
    transcript = transcripts / "sess-waiting.jsonl"
    transcript.write_text('{"content": "Command running in background (ID: bwait1)."}\n')

    engine = subprocess.Popen(["sleep", "30"])
    try:
        write_session(
            engine.pid,
            "sess-waiting",
            str(repo / "wt"),
            int(time.time() * 1000),
            entrypoint="sdk-cli",
            bridgeSessionId="session_rc",
        )
        daemon.converge(repo, sr, sessions=[])
    finally:
        engine.kill()
        engine.wait()

    assert daemon.fleet[repo].supervisor is not None
    assert handle.poll() is None  # the wait was not mistaken for an idle session
    handle.terminate()


def test_converge_spares_a_drifted_supervisor_that_would_lose_its_sessions(
    sandbox: Path,
) -> None:
    """Without an in-dir session, a quiet session dies with the environment."""
    write_config(sandbox, "[timing]\nquiet_seconds = 0\n")  # quiet is satisfied
    fake_claude = script(sandbox / "fake-claude", "exec sleep 30")
    repo = sandbox / "projects" / "repo"
    repo.mkdir()
    settings = RepoSettings(create_session_in_dir=False)
    daemon = Daemon(config.load())
    sr = daemon.repo(entry(repo))
    sr.settings = settings
    sr.supervisor = supervise.spawn(repo, "0.9.0", settings, binary=fake_claude)
    handle = sr.supervisor.handle
    assert handle is not None
    daemon.binary_version = "1.0.0"  # version drift

    engine = subprocess.Popen(["sleep", "30"])
    try:
        write_session(
            engine.pid,
            "sess-rc",
            str(repo / "wt"),
            int(time.time() * 1000),
            entrypoint="sdk-cli",
            bridgeSessionId="session_rc",
        )
        daemon.converge(repo, sr, sessions=[])
    finally:
        engine.kill()
        engine.wait()

    assert daemon.fleet[repo].supervisor is not None
    assert handle.poll() is None  # still running: the environment was not lost
    assert "would lose" in sr.warnings[WarningKind.DRIFT]
    handle.terminate()


# ── snapshot round trip ─────────────────────────────────────────────────────


def test_state_round_trips_from_daemon_to_status(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config.load()
    daemon = Daemon(cfg)
    repo = sandbox / "projects" / "repo"
    repo.mkdir()
    sr = daemon.repo(entry(repo))
    pid = os.getpid()
    created = claude_state.proc_create_time(pid)
    assert created is not None
    sr.supervisor = supervise.Supervisor(
        repo=repo,
        pid=pid,
        created=created,
        launched_version="9.9.9",
        launched_args=("remote-control",),
        spawned_at=0.0,
    )
    sr.warnings[WarningKind.PARKED] = "parked: test warning"

    daemon.write_state([entry(repo)])

    assert cli.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert f"up {pid}" in out  # liveness via the shared process_is rule
    assert "9.9.9" in out
    assert "⚠ parked: test warning" in out


# ── registry, discovery, scheduling, crash tracking ─────────────────────────


def test_registry_round_trip(sandbox: Path) -> None:
    repos = [sandbox / "projects" / "b", sandbox / "projects" / "a"]
    config.save_registry([entry(r) for r in repos])

    loaded = config.load_registry()

    assert [e.path for e in loaded] == sorted(repos)
    # dedupe on save
    config.save_registry([*loaded, entry(repos[0])])
    assert [e.path for e in config.load_registry()] == sorted(repos)


def test_discover_unregistered_skips_registered_and_nested(sandbox: Path) -> None:
    root = config.load().root
    managed = make_repo(root / "managed")
    make_repo(root / "unmanaged")
    make_repo(root / "group" / "unmanaged-nested-group")
    make_repo(root / "managed" / "vendored")  # nested inside a managed repo

    found = discover_unregistered([managed], root)

    names = [p.name for p in found]
    assert "unmanaged" in names
    assert "unmanaged-nested-group" in names
    assert "managed" not in names
    assert "vendored" not in names


def test_next_nightly_lands_on_the_configured_hour() -> None:
    now = time.time()
    run_at = next_nightly(now, config.NIGHTLY_HOUR)

    assert run_at > now
    assert run_at - now <= 25 * 3600  # 25h: a fall-back DST day is that long
    local = datetime.fromtimestamp(run_at).astimezone()
    assert local.hour == config.NIGHTLY_HOUR
    assert local.minute == 0


def test_next_nightly_across_dst_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        # Day before spring-forward (2026-03-08) and before fall-back (2026-11-01)
        for day in ("2026-03-07", "2026-10-31"):
            after = time.mktime(time.strptime(f"{day} 12:00", "%Y-%m-%d %H:%M"))
            run_at = next_nightly(after, config.NIGHTLY_HOUR)
            assert time.localtime(run_at).tm_hour == config.NIGHTLY_HOUR
            # and the recomputation from that run must land on the NEXT day,
            # never the same day twice
            following = next_nightly(run_at, config.NIGHTLY_HOUR)
            assert time.localtime(following).tm_yday != time.localtime(run_at).tm_yday
    finally:
        monkeypatch.undo()
        time.tzset()


def test_crash_tracker_trips_after_limit_within_window() -> None:
    tracker = CrashTracker()
    now = time.time()

    assert not tracker.record(now)
    assert not tracker.record(now + 1)
    assert tracker.record(now + 2)  # third crash inside the window trips it
    assert tracker.in_backoff(now + 3)
    assert not tracker.in_backoff(now + config.BACKOFF_SECONDS + 10)


def test_crash_tracker_forgets_old_events() -> None:
    tracker = CrashTracker()
    now = time.time()

    assert not tracker.record(now)
    assert not tracker.record(now + 1)
    # third crash far outside the window does not trip the breaker
    assert not tracker.record(now + config.CRASH_WINDOW_SECONDS + 60)


# ── log formatting ──────────────────────────────────────────────────────────


def record(level: int, message: str) -> logging.LogRecord:
    return logging.LogRecord("groundcrew", level, __file__, 1, message, None, None)


def test_journal_formatter_maps_levels_to_syslog_priorities() -> None:
    fmt = JournalPriority("%(message)s")

    assert fmt.format(record(logging.INFO, "up")) == "<6>up"
    assert fmt.format(record(logging.WARNING, "pull failing")) == "<4>pull failing"
    assert fmt.format(record(logging.ERROR, "crash loop")) == "<3>crash loop"


def test_journal_formatter_prefixes_every_line_of_a_traceback() -> None:
    try:
        int("not a registry")
    except ValueError:
        exc_info = sys.exc_info()
    rec = logging.LogRecord("groundcrew", logging.ERROR, __file__, 1, "boom", None, exc_info)

    lines = JournalPriority("%(message)s").format(rec).splitlines()

    assert len(lines) > 1, "expected the traceback to be part of the formatted record"
    assert all(line.startswith("<3>") for line in lines)


def test_log_handler_uses_journal_priorities_only_under_systemd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    assert log_handler().format(record(logging.WARNING, "pull failing")) == "<4>pull failing"

    # launchd and a bare terminal get a flat line instead: no journald fields
    # are there to carry the level and the timestamp.
    monkeypatch.delenv("JOURNAL_STREAM")
    plain = log_handler().format(record(logging.WARNING, "pull failing"))
    assert plain.endswith("WARNING: pull failing")
    assert not plain.startswith("<")


def test_freshen_records_a_directory_git_does_not_manage(sandbox: Path) -> None:
    """The scratch-directory case: nothing to pull, and status says so rather than "-"."""
    scratch = sandbox / "projects" / "scratch"
    scratch.mkdir()
    daemon = Daemon(config.load())

    daemon.freshen(scratch, daemon.repo(entry(scratch)), time.time())

    assert daemon.repo(entry(scratch)).last_pull_kind == "not-a-repo"
    assert daemon.repo(entry(scratch)).warnings == {}


# ── the wiring the feature exists for: entry settings reach the supervisor ──


def test_an_entrys_settings_reach_the_supervisor_command_line(sandbox: Path) -> None:
    """A `[[repos]]` setting is only worth writing if it ends up in the argv."""
    fake_claude = script(sandbox / "fake-claude", "exec sleep 30")
    write_config(sandbox, f'[claude]\nbin = "{fake_claude}"\n')
    repo = make_repo(sandbox / "projects" / "repo")
    (sandbox / "claude.json").write_text("{}")
    claude_state.seed_trust([repo])
    daemon = Daemon(config.load())

    try:
        daemon.reconcile(
            [_RegistryEntry(path=repo, capacity=4, permission_mode="plan")], time.time()
        )
        sr = daemon.fleet[repo]
        assert sr.settings.capacity == 4  # not the global 32
        assert sr.settings.permission_mode == "plan"
        assert sr.supervisor is not None
        args = sr.supervisor.launched_args
        assert args[args.index("--capacity") + 1] == "4"
        assert args[args.index("--permission-mode") + 1] == "plan"
    finally:
        for supervised in daemon.fleet.values():
            if supervised.supervisor and supervised.supervisor.handle:
                supervised.supervisor.handle.kill()
                supervised.supervisor.handle.wait()


def test_an_adopted_supervisor_gets_its_registry_entrys_settings(sandbox: Path) -> None:
    """Adoption looks the path up in the registry; a restart must not lose its settings."""
    repo = make_repo(sandbox / "projects" / "repo")
    config.save_registry([_RegistryEntry(path=repo, capacity=4)])
    daemon = Daemon(config.load())
    daemon.stop.set()  # run() adopts, then falls straight through the loop
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    # A live process that looks like a supervisor left behind by a previous daemon.
    engine = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "remote-control"], cwd=repo
    )
    try:
        daemon.run()
    finally:
        engine.kill()
        engine.wait()
        for sig, handler in handlers.items():
            signal.signal(sig, handler)

    sr = daemon.fleet[repo]
    assert sr.supervisor is not None
    assert sr.supervisor.pid == engine.pid
    assert sr.settings.capacity == 4  # not the global 32


# ── GitHub triggers ─────────────────────────────────────────────────────────

ME = 110747
SLUG = github.Slug("o", "r")


def trigger_comment(body: str = "/claude\n\nfix it") -> github.Comment:
    return github.Comment.model_validate(
        {
            "id": 9001,
            "user": {"id": ME, "login": "me"},
            "body": body,
            "created_at": "2026-12-18T22:00:00Z",
            "updated_at": "2026-12-18T22:00:00Z",
            "html_url": "https://github.com/o/r/issues/12#issuecomment-9001",
            "issue_url": "https://api.github.com/repos/o/r/issues/12",
        }
    )


class FakeApis:
    """GitHub and claude.ai stand-ins that record what the daemon asked of them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, claimed: int | None = 77) -> None:
        self.created: list[dict[str, object]] = []
        self.sent: list[str] = []
        self.released: list[int] = []
        self.alerts: list[str] = []
        self.send_fails = False
        self.create_fails = False
        creds = claude_api.Credentials.model_validate(
            {"accessToken": "t", "organizationUuid": "o", "expiresAt": 0}
        )
        monkeypatch.setattr(github, "claim", lambda _slug, _cid: claimed)
        monkeypatch.setattr(github, "release", lambda _slug, _cid, rid: self.released.append(rid))
        monkeypatch.setattr(claude_api, "credentials_text", lambda: "")
        monkeypatch.setattr(claude_api, "parse_credentials", lambda _text, _now: creds)
        monkeypatch.setattr(claude_api, "send_message", self.send)
        monkeypatch.setattr(claude_api, "create_session", self.create)

    def send(self, _creds: object, session_id: str, _body: object) -> None:
        if self.send_fails:
            raise claude_api.ApiError("session archived")
        self.sent.append(session_id)

    def create(self, _creds: object, body: dict[str, object]) -> claude_api.Session:
        if self.create_fails:
            raise claude_api.ApiError("server error")
        self.created.append(body)
        return claude_api.Session(id="cse_new", session_url="https://claude.ai/code/x")


def github_daemon(sandbox: Path, fakes: FakeApis) -> Daemon:
    write_config(sandbox, f"[github]\nallowed_user_ids = [{ME}]\n")
    daemon = Daemon(config.load())
    daemon.alert = lambda a: fakes.alerts.append(a.title)  # type: ignore[method-assign]
    return daemon


def test_a_trigger_on_a_new_issue_starts_a_session_and_remembers_it(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = FakeApis(monkeypatch)
    daemon = github_daemon(sandbox, fakes)

    daemon.handle_comment(SLUG, "env_1", trigger_comment())

    [body] = fakes.created
    assert body["environment_id"] == "env_1"
    assert daemon.github_state.sessions == {"o/r#12": "cse_new"}


def test_a_follow_up_goes_to_the_issues_running_session(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = FakeApis(monkeypatch)
    daemon = github_daemon(sandbox, fakes)
    daemon.github_state.sessions["o/r#12"] = "cse_old"

    daemon.handle_comment(SLUG, "env_1", trigger_comment())

    assert fakes.sent == ["cse_old"]
    assert not fakes.created


def test_a_follow_up_that_the_old_session_rejects_starts_a_new_one(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = FakeApis(monkeypatch)
    fakes.send_fails = True
    daemon = github_daemon(sandbox, fakes)
    daemon.github_state.sessions["o/r#12"] = "cse_old"

    daemon.handle_comment(SLUG, "env_1", trigger_comment())

    assert len(fakes.created) == 1
    assert daemon.github_state.sessions == {"o/r#12": "cse_new"}
    assert not fakes.released


def test_a_failed_start_releases_the_claim_and_alerts(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = FakeApis(monkeypatch)
    fakes.create_fails = True
    daemon = github_daemon(sandbox, fakes)

    daemon.handle_comment(SLUG, "env_1", trigger_comment())

    assert fakes.released == [77]
    assert len(fakes.alerts) == 1
    assert not daemon.github_state.sessions


def test_a_comment_that_another_machine_claimed_is_skipped(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = FakeApis(monkeypatch, claimed=None)
    daemon = github_daemon(sandbox, fakes)

    daemon.handle_comment(SLUG, "env_1", trigger_comment())

    assert not fakes.created
    assert not fakes.sent


def test_a_repo_no_longer_watched_loses_its_cursor(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = github_daemon(sandbox, FakeApis(monkeypatch))
    daemon.github_state.repos["o/r"] = github.RepoCursor(since="2026-01-01T00:00:00Z")

    daemon.poll_github([])

    assert not daemon.github_state.repos


def test_opting_in_takes_effect_on_the_next_pass_without_a_restart(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = github_daemon(sandbox, FakeApis(monkeypatch))
    repo = sandbox / "projects" / "repo"
    daemon.repo(_RegistryEntry(path=repo))  # the entity exists from before the opt-in
    polled: list[Path] = []
    monkeypatch.setattr(daemon, "slug", lambda _path: SLUG)
    monkeypatch.setattr(daemon, "poll_repo", lambda sr, _slug: polled.append(sr.path))

    daemon.poll_github([_RegistryEntry(path=repo, github=True)])

    assert polled == [repo]
