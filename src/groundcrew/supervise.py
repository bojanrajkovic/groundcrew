"""The supervised repo: entity decisions plus supervisor process management.

The entity half follows ADR 0004: SupervisedRepo methods take world
observations as values and return decisions as values; the daemon (the
imperative shell) performs effects and feeds outcomes back. The process
half below it — spawn, adopt, liveness, termination — is the mechanics the
shell uses to execute those decisions.

Each managed repo gets one `claude remote-control` process launched with that
repo's effective settings. Children are spawned with start_new_session=True so
they survive a daemon restart (systemd KillMode=process); on startup the
daemon re-adopts them by scanning the process table (psutil) for matching
cmdline + cwd.

Restarting a supervisor always preserves dirty worktrees. It keeps the cloud
environment only when the repo runs with `create_session_in_dir` on, because a
replacement supervisor reconnects through that in-dir session. Without one, the
sessions of the outgoing environment are lost. See docs/restart-safety.md.
"""

from __future__ import annotations

import contextlib
import enum
import os
import re
import signal
import subprocess
import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psutil
from pydantic import BaseModel

from groundcrew.claude_state import proc_create_time, process_is
from groundcrew.config import (
    ANCHOR_GRACE_SECONDS,
    BACKOFF_SECONDS,
    CRASH_LIMIT,
    CRASH_WINDOW_SECONDS,
    LOG_MAX_BYTES,
    PULL_FAILURES_BEFORE_ALERT,
    STOP_DEFER_ALERT_SECONDS,
    TERMINATE_TIMEOUT,
    RepoSettings,
    state_dir,
)
from groundcrew.gitops import PullKind, PullOutcome, is_git_repo

# Suppresses the in-dir session, which is what a replacement supervisor
# reconnects to the previous environment through. See docs/restart-safety.md.
NO_IN_DIR_SESSION = "--no-create-session-in-dir"


def rc_args(settings: RepoSettings) -> tuple[str, ...]:
    """The remote-control argv for a repo's effective settings.

    Defaults are emitted explicitly so a supervisor's command line is
    self-describing: args-drift detection compares a live process's argv
    against this, and an implicit default would read as drift forever.
    """
    return (
        "remote-control",
        "--spawn",
        settings.spawn,
        "--capacity",
        str(settings.capacity),
        "--permission-mode",
        settings.permission_mode,
        "--create-session-in-dir" if settings.create_session_in_dir else NO_IN_DIR_SESSION,
    )


@dataclass(frozen=True)
class SessionCensus:
    """One read of a repo's sessions, answering every question a stop gate asks.

    `working` counts the sessions that have taken a turn. An unused
    `create_session_in_dir` anchor is live but has no turn to interrupt, so it
    belongs in `total` and not in `working`. `anchored` says a session still sits
    in the repo root for a replacement supervisor to reconnect through.
    """

    total: int = 0
    working: int = 0
    anchored: bool = field(default=False, kw_only=True)


@dataclass
class Supervisor:
    repo: Path
    pid: int
    created: float
    launched_version: str | None
    launched_args: tuple[str, ...]  # argv after the binary; real cmdline for adoptees
    spawned_at: float
    handle: subprocess.Popen[bytes] | None = None  # None for adopted processes

    def alive(self) -> bool:
        if self.handle is not None:
            self.handle.poll()  # reap if it exited, so no zombies linger
        return process_is(self.pid, self.created)


def log_path(repo: Path) -> Path:
    logs = state_dir() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs / (str(repo).strip("/").replace("/", "-") + ".log")


# `claude remote-control` draws an interactive status pane and repaints it on
# every change. On a terminal each frame overwrites the last; appended to a
# file, every repaint is kept, so the log is a stack of near-identical frames.
_CSI = r"\x1b\[[0-9;?]*[ -/]*[@-~]"  # cursor moves and erases: the repaint itself
_OSC = r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # hyperlink wrappers; the label survives
_ESCAPES = re.compile(f"{_CSI}|{_OSC}")

# One frame is a handful of lines, so a line recurring within a window this
# size is the pane redrawn rather than the same event happening twice.
FRAME_WINDOW = 40


def readable_log(text: str) -> Iterator[str]:
    """Strip the repaint control codes and drop lines the pane merely redrew.

    Recency, not adjacency: the frame is a repeating cycle of lines, so
    consecutive-duplicate collapsing would keep every copy of all of them.

    The window counts lines read, not lines kept. A frame collapses to a few
    survivors, so a window over the output would barely advance while hundreds
    of repaints scrolled past, and the second occurrence of a real event —
    a session failing the same way twice — would be swallowed as a redraw.
    """
    last_seen: dict[str, int] = {}
    for position, raw in enumerate(text.splitlines()):
        line = _ESCAPES.sub("", raw).rstrip()
        if not line:
            continue
        previous = last_seen.get(line)
        # Refresh on every sighting, including skipped ones: while the pane
        # keeps redrawing a line, it has not scrolled away and must stay quiet.
        last_seen[line] = position
        if previous is not None and position - previous <= FRAME_WINDOW:
            continue
        yield line


# psutil computes a start time from the boot time, which Linux reports in whole
# seconds, so the start time can be off by about a second.
START_TIME_SLACK = 2.0
_STARTUP = re.compile(
    r"^\[(?P<stamp>[^\]]+)\] Serving .* Environment ID: (?P<env>env_\w+)", re.MULTILINE
)


def environment_id(log_text: str, since: float) -> str | None:
    """The cloud environment the repo's supervisor registered, read from its startup line.

    `since` is the supervisor process's start time. A startup line older than
    `since` came from an earlier supervisor. A supervisor started by hand
    writes its output elsewhere, so the last startup line in the groundcrew
    log can belong to a supervisor that has exited. The server still lists
    that supervisor's environment as active and accepts sessions there, but
    those sessions never start.
    """
    # Escape codes from the pane's repaints can precede a line's timestamp.
    matches = list(_STARTUP.finditer(_ESCAPES.sub("", log_text)))
    if not matches:
        return None
    last = matches[-1]
    try:
        stamp = datetime.fromisoformat(last["stamp"]).timestamp()
    except ValueError:  # a line without a timestamp may predate the supervisor
        return None
    return last["env"] if stamp >= since - START_TIME_SLACK else None


def previous_log(path: Path) -> Path:
    return path.with_name(path.name + ".1")  # the mangled name carries dots of its own


def rotate_log(repo: Path, limit: int = LOG_MAX_BYTES) -> None:
    """Retire an oversized log to `.1`, discarding whatever was there before.

    Spawn is the only safe moment: the previous child is dead and the next has
    not opened the file yet. Renaming it out from under a live supervisor would
    leave that process writing to an unlinked inode, and the log every later
    reader opens would sit empty while the fleet ran on.

    ponytail: enforced per spawn, so a supervisor that never restarts keeps
    growing. Nightly `claude update` restarts the fleet on version drift, which
    makes that rare; move the check into the poll loop if a repo outlives it.
    """
    path = log_path(repo)
    if path.exists() and path.stat().st_size > limit:
        path.replace(previous_log(path))


def spawn(repo: Path, version: str | None, settings: RepoSettings, binary: Path) -> Supervisor:
    args = rc_args(settings)
    rotate_log(repo)
    # Append: a respawn must not erase the previous run's output — that is
    # exactly the crash evidence a crash-loop alert sends you to read.
    with log_path(repo).open("ab") as log:
        handle = subprocess.Popen(
            [str(binary), *args],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    created = proc_create_time(handle.pid)
    if created is None:  # died instantly; alive() will report it on the next pass
        created = -1.0
    return Supervisor(
        repo=repo,
        pid=handle.pid,
        created=created,
        launched_version=version,
        launched_args=args,
        spawned_at=time.time(),
        handle=handle,
    )


@dataclass(frozen=True)
class ProcRecord:
    """What adoption needs to know about one live process."""

    pid: int
    argv: tuple[str, ...]
    cwd: str
    created: float | None  # None: the process died between listing and inspection


def match_orphans(
    procs: Iterable[ProcRecord], root: Path, repos: list[Path]
) -> dict[Path, Supervisor]:
    """Re-adopt supervisors left running by a previous daemon instance.

    Adopts any remote-control process — regardless of spawn mode — whose cwd
    is a registered repo OR any git repo under the projects root; the latter so
    a repo unregistered across a daemon restart still gets retired instead of
    leaking forever. A hand-started remote-control in a registered repo is
    deliberately adopted too: args-drift converges it to the configured flags
    at the next quiet window.
    """
    wanted = {str(r): r for r in repos}
    adopted: dict[Path, Supervisor] = {}
    for proc in procs:
        if "remote-control" not in proc.argv or proc.created is None:
            continue
        repo = wanted.get(proc.cwd)
        if repo is None:
            candidate = Path(proc.cwd)
            if candidate.is_relative_to(root) and is_git_repo(candidate):
                repo = candidate
        if repo is None or repo in adopted:
            continue
        adopted[repo] = Supervisor(
            repo=repo,
            pid=proc.pid,
            created=proc.created,
            launched_version=None,  # resolved later from the process exe or engine metadata
            launched_args=proc.argv[1:],  # drop the binary path
            # The process's own start, not this adoption: a daemon restart
            # re-adopts the fleet, and dating adoptees from that would make every
            # supervisor look freshly started to the checks that wait out startup.
            spawned_at=proc.created,
            handle=None,
        )
    return adopted


def _proc_records() -> Iterator[ProcRecord]:
    attrs = ["pid", "cmdline", "cwd", "create_time"]
    for proc in psutil.process_iter(attrs):
        info = proc.info
        cmdline = info.get("cmdline") or []
        cwd = info.get("cwd")
        if not cmdline or not cwd:  # kernel threads, permission-denied, races
            continue
        yield ProcRecord(
            pid=info["pid"],
            argv=tuple(cmdline),
            cwd=cwd,
            created=info.get("create_time"),
        )


def find_orphans(root: Path, repos: list[Path]) -> dict[Path, Supervisor]:
    return match_orphans(_proc_records(), root, repos)


def terminate(sup: Supervisor, timeout: float = TERMINATE_TIMEOUT) -> bool:
    """SIGTERM, escalating to SIGKILL. Returns True once the process is gone.

    SIGTERM is the verified-clean path (environment preserved, dirty worktrees
    kept). SIGKILL as a last resort: session state lives server-side and dirty
    worktrees are only removed by the CLI's own cleanup, so a hard kill loses
    nothing durable.
    """
    with contextlib.suppress(ProcessLookupError):
        os.kill(sup.pid, signal.SIGTERM)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not sup.alive():
            return True
        time.sleep(0.5)
    with contextlib.suppress(ProcessLookupError):
        os.kill(sup.pid, signal.SIGKILL)
    deadline = time.time() + 10
    while time.time() < deadline:
        if not sup.alive():
            return True
        time.sleep(0.5)
    return False


@dataclass
class CrashTracker:
    events: deque[float] = field(default_factory=deque)
    backoff_until: float = 0.0

    def record(self, now: float) -> bool:
        """Record a death; True if this trips the crash-loop breaker."""
        self.events.append(now)
        while self.events and now - self.events[0] > CRASH_WINDOW_SECONDS:
            self.events.popleft()
        if len(self.events) >= CRASH_LIMIT:
            self.backoff_until = now + BACKOFF_SECONDS
            self.events.clear()
            return True
        return False

    def in_backoff(self, now: float) -> bool:
        return now < self.backoff_until


# ── the supervised repo entity (ADR 0004) ────────────────────────────────────


class WarningKind(enum.Enum):
    """Identity and lifecycle key for a repo warning.

    Each kind has exactly one producer, and that producer owns the full
    lifecycle: it clears its kinds at the top of its pass and sets them for
    conditions that hold. No function touches another producer's kinds, so
    warning correctness never depends on call ordering.
    """

    PARKED = "parked"  # freshness
    DIRTY = "dirty"
    DIVERGED = "diverged"
    PULL = "pull"
    POST_PULL = "post_pull"
    DEFERRED = "deferred"
    DRIFT = "drift"  # plan_drift
    ANCHOR = "anchor"
    UNTRUSTED = "untrusted"  # plan_supervision
    MISSING = "missing"
    NO_GIT = "no_git"


class RepoState(BaseModel):
    """One repo's row in the fleet snapshot `status` reads."""

    pid: int | None
    created: float | None
    version: str | None
    spawned_at: float | None
    last_pull_at: float
    last_pull_kind: str
    last_pull_detail: str
    pull_failures: int
    backoff_until: float
    warnings: list[str]

    def alive(self) -> bool:
        return (
            self.pid is not None and self.created is not None and process_is(self.pid, self.created)
        )


class Plan(enum.Enum):
    SPAWN = "spawn"
    WAIT = "wait"


class Retire(enum.Enum):
    TERMINATE = "terminate"
    FORGET = "forget"  # supervisor already dead; just release it
    WAIT = "wait"


class Fresh(enum.Enum):
    PULL = "pull"
    SKIP = "skip"


@dataclass(frozen=True)
class Alert:
    title: str
    message: str


@dataclass(frozen=True)
class RunHook:
    command: tuple[str, ...]


@dataclass(frozen=True)
class Restart:
    reason: str
    alert: Alert | None = None


@dataclass(frozen=True)
class Defer:
    reason: str
    alert: Alert | None = None


@dataclass
class SupervisedRepo:
    """The unit of supervision: decisions over values, bookkeeping as the only mutation.

    Methods observe the world through parameters (never by reaching out) and
    answer with decision values the shell executes. See ADR 0004.
    """

    path: Path
    settings: RepoSettings
    supervisor: Supervisor | None = None
    crashes: CrashTracker = field(default_factory=CrashTracker)
    pull_failures: int = 0
    pull_alerted: bool = False
    last_pull_at: float = 0.0
    last_pull_kind: str = ""
    last_pull_detail: str = ""
    stop_deferred_since: float = 0.0
    stop_alerted: bool = False
    # (pid, created) of the supervisor already swapped out for a lost anchor
    anchor_replaced: tuple[int, float] | None = None
    warnings: dict[WarningKind, str] = field(default_factory=dict)

    def strands_sessions(self, census: SessionCensus) -> bool:
        """Would stopping this supervisor lose sessions rather than interrupt them?

        Both halves have to hold for a restart to be recoverable: the supervisor
        was launched to create an in-dir session, and one is still there. argv
        alone answers only the first — it records what was asked for at startup,
        not what survived, and archiving the anchor through the web UI leaves the
        flag behind with nothing under it. `settings` answers neither, since
        changing config does not add an anchor to a running supervisor.
        See docs/restart-safety.md.
        """
        sup = self.supervisor
        if sup is None:
            return False
        launched_anchored = NO_IN_DIR_SESSION not in sup.launched_args
        return bool(census.total) and not (launched_anchored and census.anchored)

    def _anchor_lost(self, sup: Supervisor, census: SessionCensus, now: float) -> bool:
        """Was this supervisor launched to hold an anchor, and does it hold none?

        The anchor is created once, at startup, and never re-created. It is lost
        when its engine fails on resume, or when the session is archived from the
        web UI. Either leaves a supervisor still running
        `--create-session-in-dir` with no anchor behind it, and only a
        replacement restores one. Until then every restart loses the environment.

        The grace window covers startup, when a supervisor has not created its
        anchor yet because it has not finished connecting.
        """
        if NO_IN_DIR_SESSION in sup.launched_args or census.anchored:
            return False
        return now - sup.spawned_at >= ANCHOR_GRACE_SECONDS

    def _retry_spent(self, sup: Supervisor) -> bool:
        """Did the one anchor restart already produce a replacement, anchorless too?

        Spent means a different process is running now. Identity is
        (pid, created) rather than a bare pid, for the same reason every other
        process check here uses the pair: a recycled pid reads as the same
        supervisor and would re-arm the restart this stops. A failed termination
        leaves the original process in place, which is not a replacement, so it
        still gets its retry.
        """
        return self.anchor_replaced is not None and self.anchor_replaced != (sup.pid, sup.created)

    # -- supervision ------------------------------------------------------

    def plan_supervision(
        self, now: float, *, present: bool, trusted: bool, git: bool, alive: bool
    ) -> Plan | Alert:
        """Should the shell spawn a supervisor here? Alert = crash breaker tripped."""
        self.warnings.pop(WarningKind.UNTRUSTED, None)
        self.warnings.pop(WarningKind.MISSING, None)
        self.warnings.pop(WarningKind.NO_GIT, None)
        if not present:
            self.warnings[WarningKind.MISSING] = "missing: directory does not exist"
            return Plan.WAIT
        if self.supervisor is not None and alive:
            return Plan.WAIT
        if self.supervisor is not None:
            self.supervisor = None
            if self.crashes.record(now):
                return Alert(
                    "groundcrew: crash loop",
                    f"{self.path.name} supervisor crash-looping; backing off",
                )
        if self.crashes.in_backoff(now):
            return Plan.WAIT
        return self._spawn_gate(trusted=trusted, git=git)

    def _spawn_gate(self, *, trusted: bool, git: bool) -> Plan:
        """What has to hold about the directory itself before a supervisor starts.

        Checked here rather than alongside `present`, so that a repo losing its
        trust entry or its `.git` under a live supervisor still books that
        supervisor's death as a crash instead of swallowing it.
        """
        if not trusted:
            self.warnings[WarningKind.UNTRUSTED] = (
                "untrusted: run `groundcrew add` to seed workspace trust"
            )
            return Plan.WAIT
        if not git and self.settings.spawn == "worktree":
            self.warnings[WarningKind.NO_GIT] = (
                "no git: worktree spawns need a repository; "
                "run `groundcrew add --spawn same-dir` on it"
            )
            return Plan.WAIT
        return Plan.SPAWN

    def plan_retirement(
        self, *, alive: bool, quiet: bool, sessions: SessionCensus, now: float
    ) -> Retire | Alert:
        """Retiring stops a supervisor, so it uses the same two gates as drift."""
        if self.supervisor is None:
            return Retire.WAIT
        if not alive:
            self.stop_deferred_since = 0.0
            self.stop_alerted = False
            return Retire.FORGET
        if not quiet or self.strands_sessions(sessions):
            stuck = self._stuck_alert(now, "retirement", f"{sessions.total} live session(s)")
            return stuck if stuck is not None else Retire.WAIT
        self.stop_deferred_since = 0.0
        self.stop_alerted = False
        return Retire.TERMINATE

    # -- freshness --------------------------------------------------------

    def plan_freshness(self, *, git: bool, working_sessions: int) -> Fresh:
        """May the shell pull? Two things stop one.

        Without a git repository there is nothing to pull, and nothing to warn
        about either. Otherwise what blocks a pull is a session *working* in the
        checkout a pull rewrites. `spawn` only approximates that: same-dir puts
        every session there, and worktree mode still leaves the in-dir session
        there. Presence alone overshoots in the other direction, since
        `create_session_in_dir` parks an idle anchor session in the root and
        never takes it away. The shell counts every session in the root that is
        not quiet, whoever owns it, so neither a launch setting nor an idle
        anchor is re-derived here.
        """
        for kind in (
            WarningKind.PARKED,
            WarningKind.DIRTY,
            WarningKind.DIVERGED,
            WarningKind.PULL,
            WarningKind.POST_PULL,
            WarningKind.DEFERRED,
        ):
            self.warnings.pop(kind, None)
        if not git:
            return Fresh.SKIP
        if working_sessions:
            self.warnings[WarningKind.DEFERRED] = (
                f"deferred: pull skipped, {working_sessions} session(s) working in the tree"
            )
            return Fresh.SKIP
        return Fresh.PULL

    def on_pull(self, outcome: PullOutcome, now: float) -> RunHook | Alert | None:
        self.last_pull_at = now
        self.last_pull_kind = outcome.kind.value
        self.last_pull_detail = outcome.detail
        if outcome.parked:
            self.warnings[WarningKind.PARKED] = (
                "parked: HEAD does not track origin's default branch; spawns base on HEAD"
            )
        if outcome.kind is PullKind.FETCHED_DIRTY:
            self.warnings[WarningKind.DIRTY] = f"dirty: {outcome.detail}"
        if outcome.kind is PullKind.DIVERGED:
            # A repo state needing a human; not an infrastructure failure, so it
            # neither counts toward nor masks the consecutive-failure alert.
            self.warnings[WarningKind.DIVERGED] = f"diverged: {outcome.detail}"
            return None
        if outcome.kind is PullKind.FAILED:
            self.pull_failures += 1
            self.warnings[WarningKind.PULL] = (
                f"pull failing x{self.pull_failures}: {outcome.detail}"
            )
            if self.pull_failures >= PULL_FAILURES_BEFORE_ALERT and not self.pull_alerted:
                self.pull_alerted = True
                return Alert("groundcrew: pull failing", f"{self.path.name}: {outcome.detail}")
            return None
        self.pull_failures = 0
        self.pull_alerted = False
        if outcome.moved and not outcome.parked and self.settings.post_pull:
            # Parked repos get ref-only updates; the working tree didn't change,
            # so refreshing its toolchain would act on a tree the pull never touched.
            return RunHook(self.settings.post_pull)
        return None

    def on_hook_result(self, error: str | None) -> Alert | None:
        if error is None:
            return None
        self.warnings[WarningKind.POST_PULL] = f"post_pull failed: {error}"
        return Alert("groundcrew: post_pull failed", f"{self.path.name}: {error}")

    # -- drift ------------------------------------------------------------

    def plan_drift(
        self,
        binary_version: str | None,
        probed_version: str | None,
        *,
        quiet: bool,
        sessions: SessionCensus,
        now: float,
    ) -> Restart | Defer | None:
        """Is the supervisor still the one this repo wants? None = converged.

        Three things make it the wrong one: a stale binary, stale launch
        arguments, and a lost in-dir anchor. All three are fixed by replacing
        the supervisor and pass the same gates, so they are one decision with up
        to three reasons.

        probed_version fills a hole adoption leaves open (adoptees carry no
        launched_version); the shell observes it, the owner records it here.

        Two conditions gate the restart. `quiet` asks whether a session is
        mid-turn; losing that costs the turn. `sessions` asks whether any would
        be lost outright, which happens whenever the supervisor runs without an
        in-dir session, however idle they look. See docs/restart-safety.md.
        """
        self.warnings.pop(WarningKind.DRIFT, None)
        self.warnings.pop(WarningKind.ANCHOR, None)
        sup = self.supervisor
        if sup is None or binary_version is None:
            return None
        if sup.launched_version is None and probed_version is not None:
            sup.launched_version = probed_version
        if sessions.anchored:
            self.anchor_replaced = None
        reasons = []
        if sup.launched_version != binary_version:
            reasons.append(f"version {sup.launched_version} -> {binary_version}")
        if sup.launched_args != rc_args(self.settings):
            reasons.append("args")
        anchor_lost = self._anchor_lost(sup, sessions, now)
        if anchor_lost:
            reasons.append("anchor lost")
        if not reasons:
            self.stop_deferred_since = 0.0
            self.stop_alerted = False
            return None
        reason = " + ".join(reasons)
        blocked = self._blocked(
            reason,
            spent_anchor_retry=anchor_lost and len(reasons) == 1 and self._retry_spent(sup),
            quiet=quiet,
            sessions=sessions,
            now=now,
        )
        if blocked is not None:
            return blocked
        self.stop_deferred_since = 0.0
        self.stop_alerted = False
        # The environment survives, but each session that has taken a turn loses
        # the one it was in, and a session waiting on a background task reads as
        # quiet while it waits. An anchor session has taken no turn at all, so
        # discarding one is not worth an alert.
        interrupted = (
            Alert(
                "groundcrew: sessions interrupted",
                f"{self.path.name}: restarting for {reason}; "
                f"{sessions.working} session(s) interrupted",
            )
            if sessions.working
            else None
        )
        if anchor_lost:
            self.anchor_replaced = (sup.pid, sup.created)
        return Restart(reason, interrupted)

    def _blocked(
        self,
        reason: str,
        *,
        spent_anchor_retry: bool,
        quiet: bool,
        sessions: SessionCensus,
        now: float,
    ) -> Defer | None:
        """What stops this restart, if anything. Costliest objection first."""
        if spent_anchor_retry:
            # The replacement came up anchorless too, so the session it keeps
            # reattaching is broken and another restart changes nothing.
            # Archiving it is the repair, but nothing here can observe one: an
            # anchorless supervisor and a repo with nothing left to reattach both
            # read as zero sessions. The brake holds until a restart for some
            # other reason picks the change up.
            self.warnings[WarningKind.ANCHOR] = (
                "anchor lost: a replacement supervisor came up without one either "
                "— archive the repo's session; the next restart then creates one"
            )
            stuck = self._stuck_alert(now, "anchor restart", "the replacement had no anchor either")
            return Defer(reason, stuck)
        if self.strands_sessions(sessions):
            self.warnings[WarningKind.DRIFT] = (
                f"drift ({reason}): restart deferred, would lose {sessions.total} session(s) "
                "— no in-dir session to reconnect through"
            )
            stuck = self._stuck_alert(now, "drift restart", f"{sessions.total} session(s) blocking")
            return Defer(reason, stuck)
        if not quiet:
            self.warnings[WarningKind.DRIFT] = (
                f"drift ({reason}): restart deferred, session(s) active"
            )
            return Defer(reason, self._stuck_alert(now, "drift restart", "session(s) busy"))
        return None

    def _stuck_alert(self, now: float, what: str, detail: str) -> Alert | None:
        """The alert for a stop deferred past the threshold, once per deferral."""
        if not self.stop_deferred_since:
            self.stop_deferred_since = now
        if self.stop_alerted or now - self.stop_deferred_since < STOP_DEFER_ALERT_SECONDS:
            return None
        self.stop_alerted = True
        return Alert(
            f"groundcrew: {what} stuck",
            f"{self.path.name}: {what} deferred over 24h — {detail}",
        )

    # -- snapshot ---------------------------------------------------------

    def to_state(self) -> RepoState:
        sup = self.supervisor
        return RepoState(
            pid=sup.pid if sup else None,
            created=sup.created if sup else None,
            version=sup.launched_version if sup else None,
            spawned_at=sup.spawned_at if sup else None,
            last_pull_at=self.last_pull_at,
            last_pull_kind=self.last_pull_kind,
            last_pull_detail=self.last_pull_detail,
            pull_failures=self.pull_failures,
            backoff_until=self.crashes.backoff_until,
            warnings=list(self.warnings.values()),
        )
