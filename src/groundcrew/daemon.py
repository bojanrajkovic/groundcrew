"""The daemon: the imperative shell around the supervised repo entities.

Loop shape:
- every POLL_SECONDS: reconcile the fleet against the registry (spawn missing,
  respawn dead with crash-loop backoff, retire unregistered when stopping is
  safe), then persist a state snapshot for `groundcrew status`.
- every TICK_SECONDS: per repo — freshness pull, the post-pull hook when the
  default branch moved in-tree, and a drift restart once stopping is safe.

Stopping a supervisor is safe when every session has been transcript-quiet for
QUIET_SECONDS and none would be lost by the stop; see docs/restart-safety.md.
- nightly at NIGHTLY_HOUR: `claude update` as a backstop for the auto-updater.

Per ADR 0004 the shell performs effects and observations; every decision
belongs to SupervisedRepo, which consumes observations as values and answers
with decision values this module executes. Fleet-wide policy stays here: the
spawn ramp throttles the execution of Spawn decisions, and the nightly update
and rollout tracking span repos.

The daemon exits without touching its children (systemd KillMode=process); a
new instance re-adopts them from the process table.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import ClassVar

from pydantic import BaseModel

from groundcrew import claude_api, claude_state, github, gitops, supervise
from groundcrew.config import (
    MAX_SPAWNS_PER_PASS,
    NOTIFY_TIMEOUT,
    POLL_SECONDS,
    UPDATE_TIMEOUT,
    Config,
    _RegistryEntry,
    atomic_write,
    effective,
    load_registry,
    state_dir,
)
from groundcrew.supervise import (
    Alert,
    Fresh,
    Plan,
    RepoState,
    Restart,
    Retire,
    RunHook,
    SupervisedRepo,
)

log = logging.getLogger("groundcrew")
glog = log.getChild("github")


def census(repo: Path, live: list[claude_state.SessionInfo]) -> supervise.SessionCensus:
    """Summarise one session read for the stop gates.

    An unused in-dir anchor counts in `total` — losing it is still losing a
    session — but not in `working`, because it has no turn to interrupt.
    """
    return supervise.SessionCensus(
        total=len(live),
        working=sum(1 for s in live if claude_state.has_turns(s)),
        anchored=any(s.cwd == repo for s in live),
    )


def notify(
    command: tuple[str, ...], title: str, message: str, timeout: float = NOTIFY_TIMEOUT
) -> None:
    """Run the configured notifier command; log-and-continue on any failure.

    The contract (ADR 0001): title and message arrive both as the two appended
    argv entries and as GROUNDCREW_TITLE / GROUNDCREW_MESSAGE in the
    environment, so one-line shell notifiers stay one line and future fields
    can be added without breaking anyone. Never retried, never fatal.
    """
    if not command:
        log.info("no notifier configured; suppressed: %s — %s", title, message)
        return
    try:
        subprocess.run(
            [*command, title, message],
            env={**os.environ, "GROUNDCREW_TITLE": title, "GROUNDCREW_MESSAGE": message},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        stderr = getattr(exc, "stderr", None)
        detail = stderr.decode(errors="replace") if isinstance(stderr, bytes) else (stderr or "")
        log.warning("notifier failed: %s · %s", exc, gitops.summarize(detail))


def next_nightly(after: float, hour: int) -> float:
    """Unix time of the next `hour` o'clock, local time, strictly after `after`.

    mktime with tm_isdst=-1 resolves each candidate date's own UTC offset, so
    DST transitions neither shift the hour nor double-run the update.
    """
    lt = time.localtime(after)
    for days_ahead in (0, 1):
        candidate = time.mktime(
            (lt.tm_year, lt.tm_mon, lt.tm_mday + days_ahead, hour, 0, 0, 0, 0, -1)
        )
        if candidate > after:
            return candidate
    raise AssertionError("no nightly slot within two days")


def discover_unregistered(registry: list[Path], root: Path) -> list[Path]:
    """Git repos at depth 1-2 under the projects root that nobody registered."""
    registered = set(registry)
    found: list[Path] = []
    candidates = [p for p in root.glob("*") if p.is_dir()] + [
        p for p in root.glob("*/*") if p.is_dir()
    ]
    for path in sorted(candidates):
        if not gitops.is_git_repo(path) or path in registered:
            continue
        if any(parent in registered for parent in path.parents):
            continue  # nested inside a managed repo (e.g. vendored clones)
        found.append(path)
    return found


class FleetState(BaseModel):
    """The snapshot written every poll pass and rendered by `groundcrew status`."""

    updated_at: float
    binary_version: str | None
    pending_rollout: str | None
    last_update_result: str
    registered: list[str]
    unregistered: list[str]
    repos: dict[str, RepoState]


class Daemon:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.fleet: dict[Path, SupervisedRepo] = {}
        self.stop = threading.Event()
        self.binary_version: str | None = None
        self.pending_rollout: str | None = None
        self.last_update_result = ""
        self.unregistered: list[str] = []
        self.github_state = load_github_state()
        self.slugs: dict[Path, github.Slug | None] = {}

    def repo(self, entry: _RegistryEntry) -> SupervisedRepo:
        """The entity for this directory, created the first time it is seen.

        Settings are read once, at creation: per-directory settings are
        restart-only, exactly like the globals. A daemon restart is free.
        """
        if entry.path not in self.fleet:
            self.fleet[entry.path] = SupervisedRepo(
                path=entry.path, settings=effective(self.cfg.defaults, entry)
            )
        return self.fleet[entry.path]

    def alert(self, a: Alert) -> None:
        notify(self.cfg.notify_command, a.title, a.message)

    # -- lifecycle ---------------------------------------------------------

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        registry = load_registry()
        entries = {e.path: e for e in registry}
        for path, sup in supervise.find_orphans(self.cfg.root, list(entries)).items():
            # An adopted supervisor in a directory nobody registered has no
            # entry to read; it runs on the globals until it is retired.
            self.repo(entries.get(path, _RegistryEntry(path=path))).supervisor = sup
            log.info("adopted supervisor pid=%d for %s", sup.pid, path)
        self.binary_version = claude_state.binary_version(self.cfg.claude_bin)
        log.info(
            "groundcrew up: %d repos registered, %d supervisors adopted, claude %s",
            len(registry),
            sum(1 for sr in self.fleet.values() if sr.supervisor),
            self.binary_version,
        )
        if not self.cfg.github.allowed_user_ids and any(
            effective(self.cfg.defaults, e).github for e in registry
        ):
            log.warning(
                "some repos opt in to GitHub triggers, but [github] allowed_user_ids is empty: "
                "no comment will start a session"
            )
        tick_due = 0.0  # first tick immediately
        nightly_due = next_nightly(time.time(), self.cfg.nightly_hour)
        while not self.stop.is_set():
            # One repo's (or one file's) bad day must never take the daemon down:
            # a crash here means Restart=on-failure wipes crash trackers,
            # failure counters, and launched versions every 10 seconds.
            try:
                now = time.time()
                try:
                    registry = load_registry()
                except Exception:
                    log.exception("registry unreadable; keeping previous registry")
                self.reconcile(registry, now)
                self.poll_github(registry)
                if now >= tick_due:
                    self.tick(registry, now)
                    tick_due = now + self.cfg.tick_seconds
                if now >= nightly_due:
                    self.nightly()
                    nightly_due = next_nightly(time.time(), self.cfg.nightly_hour)
                self.write_state(registry)
            except Exception:
                log.exception("daemon loop iteration failed; continuing")
            self.stop.wait(POLL_SECONDS)
        running = sum(1 for sr in self.fleet.values() if sr.supervisor)
        log.info("stopping; leaving %d supervisors running for re-adoption", running)
        self.write_state(load_registry())

    def _on_signal(self, signum: int, _frame: FrameType | None) -> None:
        log.info("received signal %d", signum)
        self.stop.set()

    # -- supervision -------------------------------------------------------

    def reconcile(self, registry: list[_RegistryEntry], now: float) -> None:
        trusted = claude_state.trusted_paths()
        spawned_this_pass = 0
        for entry in registry:
            path = entry.path
            sr = self.repo(entry)
            alive = sr.supervisor is not None and sr.supervisor.alive()
            if sr.supervisor is not None and not alive:
                log.warning("supervisor for %s died (pid=%d)", path, sr.supervisor.pid)
            decision = sr.plan_supervision(
                now,
                present=path.is_dir(),
                trusted=str(path) in trusted,
                git=gitops.is_git_repo(path),
                alive=alive,
            )
            if isinstance(decision, Alert):
                log.error("crash loop for %s; backing off", path)
                self.alert(decision)
                continue
            if decision is not Plan.SPAWN:
                continue
            if spawned_this_pass >= MAX_SPAWNS_PER_PASS:
                continue  # ramp: the rest spawn on the next pass, 30s from now
            try:
                sr.supervisor = supervise.spawn(
                    path, self.binary_version, sr.settings, self.cfg.claude_bin
                )
            except OSError:
                log.exception("could not spawn supervisor for %s", path)
                continue
            spawned_this_pass += 1
            log.info("spawned supervisor pid=%d for %s", sr.supervisor.pid, path)
        self.retire_unregistered([e.path for e in registry], now)

    def retire_unregistered(self, registry: list[Path], now: float) -> None:
        # Entities are kept (supervisor=None) rather than deleted so a repo that
        # is removed and re-added keeps its crash-tracker history.
        for path, sr in self.fleet.items():
            if path in registry or sr.supervisor is None:
                continue
            alive = sr.supervisor.alive()
            live = claude_state.repo_sessions(path) if alive else []
            quiet = alive and claude_state.all_quiet(live, self.cfg.quiet_seconds, now)
            decision = sr.plan_retirement(
                alive=alive, quiet=quiet, sessions=census(path, live), now=now
            )
            if isinstance(decision, Alert):
                log.warning("retirement of %s stuck: %s", path, decision.message)
                self.alert(decision)
            elif decision is Retire.FORGET:
                sr.supervisor = None
            elif decision is Retire.TERMINATE:
                log.info("retiring supervisor for unregistered %s", path)
                supervise.terminate(sr.supervisor)
                sr.supervisor = None

    # -- hourly tick -------------------------------------------------------

    def tick(self, registry: list[_RegistryEntry], now: float) -> None:
        self.refresh_binary_version()
        sessions = claude_state.live_sessions()
        for entry in registry:
            path = entry.path
            sr = self.repo(entry)
            if not path.is_dir():
                continue
            try:
                self.freshen(path, sr, now)
            except Exception:
                log.exception("pull failed unexpectedly for %s", path)
            try:
                self.converge(path, sr, sessions)
            except Exception:
                log.exception("drift check failed for %s", path)
        self.check_rollout_complete()
        # Discovery is a filesystem sweep; hourly freshness is plenty for a
        # status hint, so it lives here rather than on every 30 s state write.
        paths = [e.path for e in registry]
        self.unregistered = [str(p) for p in discover_unregistered(paths, self.cfg.root)]

    def refresh_binary_version(self) -> None:
        version = claude_state.binary_version(self.cfg.claude_bin)
        if version and version != self.binary_version:
            log.info("claude binary now %s (was %s)", version, self.binary_version)
            if self.binary_version is not None:
                self.pending_rollout = version
            self.binary_version = version

    def freshen(self, path: Path, sr: SupervisedRepo, now: float) -> None:
        # A pull rewrites the main checkout, so it must wait on sessions working
        # in it: same-dir sessions and the in-dir session alike. Their cwd
        # answers that directly; spawn mode only approximates it. Presence alone
        # overshoots: create_session_in_dir parks an idle anchor session in the
        # root for the supervisor's whole life, and deferring to it would retire
        # the pull altogether.
        #
        # Every session in the checkout counts, not just the supervisor's. A
        # pull rewrites files, so a cron `claude -p` run or a person working by
        # hand blocks one just as an engine does. Ownership answers a different
        # question: which sessions die with a restart.
        working = sum(
            1
            for s in claude_state.live_sessions()
            if s.cwd == path and not claude_state.session_quiet(s, self.cfg.quiet_seconds, now)
        )
        git = gitops.is_git_repo(path)
        if sr.plan_freshness(git=git, working_sessions=working) is Fresh.SKIP:
            if not git:
                sr.on_pull(gitops.NOT_A_REPO, now)  # so status reads "not-a-repo", not "-"
            return
        outcome = gitops.pull(path)
        decision = sr.on_pull(outcome, now)
        if isinstance(decision, Alert):
            log.warning("pull failing for %s: %s", path, outcome.detail)
            self.alert(decision)
            return
        if isinstance(decision, RunHook):
            log.info("%s: %s (default branch moved)", path.name, outcome.kind.value)
            error = self.run_hook(path, decision.command)
            hook_alert = sr.on_hook_result(error)
            if hook_alert is not None:
                log.warning("post_pull failed for %s: %s", path, error)
                self.alert(hook_alert)

    def run_hook(self, path: Path, command: tuple[str, ...]) -> str | None:
        """Execute a post-pull hook; the error summary is the observation fed back."""
        try:
            result = subprocess.run(
                command,
                cwd=path,
                capture_output=True,
                text=True,
                timeout=self.cfg.post_pull_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        if result.returncode == 0:
            return None
        return gitops.summarize(result.stderr) or "non-zero exit"

    def converge(
        self, path: Path, sr: SupervisedRepo, sessions: list[claude_state.SessionInfo]
    ) -> None:
        sup = sr.supervisor
        if sup is None or not sup.alive():
            return
        probed = None
        if sup.launched_version is None:
            probed = claude_state.process_version(sup.pid) or next(
                (s.version for s in claude_state.rc_sessions_for(path, sessions) if s.version),
                None,
            )
        # One fresh read answers every question the stop gates ask: is anything
        # mid-turn, would anything be lost with the outgoing environment, and is
        # any of it work worth reporting as interrupted.
        now = time.time()
        live = claude_state.repo_sessions(path)
        quiet = claude_state.all_quiet(live, self.cfg.quiet_seconds, now)
        decision = sr.plan_drift(
            self.binary_version, probed, quiet=quiet, sessions=census(path, live), now=now
        )
        if decision is None:
            return
        if isinstance(decision, Restart):
            log.info("stopping %s for drift (%s); ramp respawns it", path.name, decision.reason)
            if not supervise.terminate(sup):
                log.error("could not stop supervisor pid=%d for %s", sup.pid, path)
                return
            # Respawn happens via reconcile's spawn ramp so a fleet-wide update
            # cannot stampede the registration rate limit.
            sr.supervisor = None
        else:
            log.info("%s drifted (%s); restart deferred", path.name, decision.reason)
        if decision.alert is not None:
            self.alert(decision.alert)

    def check_rollout_complete(self) -> None:
        if self.pending_rollout is None or self.pending_rollout != self.binary_version:
            return
        fleet = [sr.supervisor for sr in self.fleet.values() if sr.supervisor is not None]
        if fleet and all(s.launched_version == self.pending_rollout for s in fleet):
            self.alert(
                Alert(
                    "groundcrew: fleet updated",
                    f"all {len(fleet)} supervisors now on claude {self.pending_rollout}",
                )
            )
            self.pending_rollout = None

    # -- nightly -----------------------------------------------------------

    def nightly(self) -> None:
        log.info("nightly claude update")
        try:
            result = subprocess.run(
                [str(self.cfg.claude_bin), "update"],
                capture_output=True,
                text=True,
                timeout=UPDATE_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.last_update_result = f"failed: {exc}"
            self.alert(Alert("groundcrew: claude update failed", str(exc)))
            return
        tail = (result.stdout + result.stderr).strip()[-300:]
        self.last_update_result = f"exit {result.returncode}: {tail}"
        if result.returncode != 0:
            self.alert(Alert("groundcrew: claude update failed", tail))
        self.refresh_binary_version()

    # -- state snapshot ----------------------------------------------------

    # -- GitHub triggers ---------------------------------------------------

    def poll_github(self, registry: list[_RegistryEntry]) -> None:
        if not self.cfg.github.allowed_user_ids:
            return
        watched: set[str] = set()
        for e in registry:
            sr = self.fleet.get(e.path)
            # Read from the registry entry, not sr.settings, so `add --github`
            # applies on the next pass. The opt-in doesn't touch the supervisor's
            # command line, so it needs no restart.
            if (
                sr is None
                or not effective(self.cfg.defaults, e).github
                or (slug := self.slug(sr.path)) is None
            ):
                continue
            watched.add(str(slug))
            # Errors are caught per repo, so a timeout or bad reply for one repo doesn't
            # stop polling the others.
            try:
                self.poll_repo(sr, slug)
            except github.GithubError as exc:
                glog.warning("polling %s failed: %s", slug, exc)
            except Exception:
                glog.exception("polling %s failed; continuing", slug)
        # Delete the cursors of repos no longer watched. A repo that opts in again
        # starts at the current time and skips comments posted while it was out.
        if stale := self.github_state.repos.keys() - watched:
            for key in stale:
                del self.github_state.repos[key]
            self.save_github_state()

    def poll_repo(self, sr: SupervisedRepo, slug: github.Slug) -> None:
        """Fetch new comments on one repo and act on its triggers.

        Skips a repo with no live supervisor, or whose supervisor hasn't logged
        its environment ID yet. The cursor stays put, so a later poll fetches
        those comments once there's an environment to start a session in.
        """
        sup = sr.supervisor
        if sup is None or not sup.alive():
            return
        log_file = supervise.log_path(sr.path)
        environment = supervise.environment_id(
            log_file.read_text(errors="replace") if log_file.exists() else "", since=sup.created
        )
        if environment is None:
            return

        key = str(slug)
        cursor = self.github_state.repos.get(key)
        if cursor is None:
            # The first poll only records the current time, so comments posted
            # before it never start a session.
            since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.github_state.repos[key] = github.RepoCursor(since=since)
            self.save_github_state()
            return
        page = github.fetch_comments(slug, cursor.since, cursor.etag)
        if page is None:
            return
        # The page is sorted oldest first, and the cursor moves past each comment
        # once it's handled. If a later comment raises, the next pass resumes at
        # that comment instead of replaying (and re-alerting on) the ones before.
        since = cursor.since
        for comment in page.comments:
            self.handle_comment(slug, environment, comment)
            since = comment.updated_at
            self.github_state.repos[key] = github.RepoCursor(since=since)
            self.save_github_state()
        self.github_state.repos[key] = github.RepoCursor(since=since, etag=page.etag)
        self.save_github_state()

    def slug(self, path: Path) -> github.Slug | None:
        """The repo's `owner/repo` on GitHub, read from `origin` once per daemon run.

        A failed git call isn't cached, so the next pass tries again.
        """
        if path not in self.slugs:
            url = gitops.origin_url(path)
            if url is None:
                return None
            self.slugs[path] = github.parse_remote(url)
            if self.slugs[path] is None:
                glog.warning("%s opts in to GitHub triggers but its origin isn't on GitHub", path)
        return self.slugs[path]

    def handle_comment(self, slug: github.Slug, environment: str, comment: github.Comment) -> None:
        """Start or continue the issue's session for a trigger; ignore everything else."""
        match github.decide(comment, self.cfg.github.allowed_user_ids):
            case github.Ignored(reason):
                glog.debug("%s comment %d ignored: %s", slug, comment.id, reason)
                return
            case github.Trigger(command):
                pass
        reaction = github.claim(slug, comment.id)
        if reaction is None:
            glog.info("%s comment %d already claimed; skipping", slug, comment.id)
            return

        issue = f"{slug}#{comment.issue_number}"
        text = github.prompt(comment.issue_link, command)
        try:
            creds = claude_api.parse_credentials(claude_api.credentials_text(), time.time())
            if (session_id := self.github_state.sessions.get(issue)) is not None:
                try:
                    claude_api.send_message(
                        creds,
                        session_id,
                        claude_api.message_request(session_id, text, model=command.model),
                    )
                except claude_api.ApiError as exc:
                    glog.info(
                        "session %s rejected comment %d (%s); starting a new one",
                        session_id,
                        comment.id,
                        exc,
                    )
                else:
                    glog.info("comment %d sent to %s's session %s", comment.id, issue, session_id)
                    return
            title = f"{issue}: {command.prompt.splitlines()[0] if command.prompt else 'start'}"
            session = claude_api.create_session(
                creds,
                claude_api.session_request(
                    environment,
                    text,
                    title=title[:80],
                    model=command.model or self.cfg.github.model,
                ),
            )
        except claude_api.ApiError as exc:
            glog.error("comment %d on %s: starting a session failed: %s", comment.id, issue, exc)
            self.alert(Alert(f"groundcrew: {issue} trigger failed", str(exc)))
            try:
                github.release(slug, comment.id, reaction)
            except github.GithubError:
                glog.exception("could not remove the claim on comment %d", comment.id)
            return

        self.github_state.sessions[issue] = session.id
        self.save_github_state()
        glog.info("comment %d started session %s for %s", comment.id, session.id, issue)

    def save_github_state(self) -> None:
        atomic_write(github_state_path(), self.github_state.model_dump_json(indent=2))

    def write_state(self, registry: list[_RegistryEntry]) -> None:
        registered = [e.path for e in registry]
        repos = {
            str(path): sr.to_state()
            for path, sr in self.fleet.items()
            # fully retired entities keep their crash history but leave status
            if path in registered or sr.supervisor is not None
        }
        state = FleetState(
            updated_at=time.time(),
            binary_version=self.binary_version,
            pending_rollout=self.pending_rollout,
            last_update_result=self.last_update_result,
            registered=[str(r) for r in registered],
            unregistered=self.unregistered,
            repos=repos,
        )
        atomic_write(state_dir() / "state.json", state.model_dump_json(indent=2))


def github_state_path() -> Path:
    return state_dir() / "github.json"


def load_github_state() -> github.GithubState:
    """The poller's saved cursors and sessions; empty when missing or unreadable.

    An empty state is safe, because each repo's first poll starts at the current
    time and skips older comments. The poller misses comments posted between the
    last saved cursor and that first poll.
    """
    try:
        return github.GithubState.model_validate_json(github_state_path().read_text())
    except FileNotFoundError:
        return github.GithubState()
    except (OSError, ValueError):
        log.exception("%s unreadable; starting the GitHub poller fresh", github_state_path())
        return github.GithubState()


class JournalPriority(logging.Formatter):
    """Mark each line with journald's syslog level so `journalctl -p` filters.

    systemd reads a leading `<N>` on a line of stderr as that line's priority
    and strips it from the stored message. Every line carries the prefix, not
    just the first: `log.exception` emits a traceback, and its continuation
    lines would otherwise be filed at the default priority — visible only in
    an unfiltered read, right where the error that explains them is not.
    """

    PRIORITY: ClassVar[dict[int, int]] = {
        logging.CRITICAL: 2,
        logging.ERROR: 3,
        logging.WARNING: 4,
        logging.INFO: 6,
        logging.DEBUG: 7,
    }

    def format(self, record: logging.LogRecord) -> str:
        prefix = f"<{self.PRIORITY.get(record.levelno, 6)}>"
        return "\n".join(prefix + line for line in super().format(record).splitlines())


def log_handler() -> logging.Handler:
    """stderr, formatted for whichever sink systemd or launchd attached to it.

    journald stores level and timestamp as record fields, so repeating them in
    the message is noise; the launchd log file is a flat file that has neither.
    """
    handler = logging.StreamHandler()
    if os.environ.get("JOURNAL_STREAM"):  # set by systemd iff stderr is the journal
        handler.setFormatter(JournalPriority("%(message)s"))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
    return handler


def run_daemon(cfg: Config) -> None:
    logging.basicConfig(level=logging.INFO, handlers=[log_handler()])
    Daemon(cfg).run()
