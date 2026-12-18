# Architecture

```mermaid
flowchart TD
    SD["systemd --user<br/>groundcrew.service<br/>KillMode=process"] --> D["groundcrew daemon"]
    D -->|"spawn / adopt / restart"| S1["claude remote-control<br/>(repo A)"]
    D -->|"spawn / adopt / restart"| S2["claude remote-control<br/>(repo B)"]
    D -->|"..."| SN["claude remote-control<br/>(repo N)"]
    S1 --> E1["session engine<br/>(repo root)"]
    S1 --> E2["session engine<br/>(.claude/worktrees/bridge-cse-...)"]
    D -. "state.json" .-> ST["groundcrew status"]
    D -. "failures / rollouts" .-> NO["notifier command"]
```

Each supervisor connects its repo to a cloud environment; sessions requested
from claude.ai run as engine child processes, each in an isolated git worktree
under `<repo>/.claude/worktrees/`. `groundcrew spawn` asks the server for a
session in a repo's environment the same way claude.ai does, so the repo's
supervisor starts and runs it like a session from claude.ai.

## What a restart costs

Session identity lives server-side. Restarting a supervisor in the same
directory reconnects the same cloud environment **only while
`create_session_in_dir` is on**, because the replacement reconnects through
that in-dir session. Without one, every restart registers a new environment and
abandons the previous one's sessions, leaving their worktrees on disk with
nothing that owns them. The CLI garbage-collects *clean* worktrees on shutdown
but preserves *dirty* ones (and their branches), so uncommitted in-flight work
is orphaned rather than destroyed.

A drift restart therefore passes two gates: every session transcript-quiet for
the quiet window (15 minutes by default, since remote-control engines never
populate the session `status` field), and an environment that survives — there
is an in-dir session, or no sessions at all. See
[restart-safety.md](restart-safety.md).

## Inside the daemon

The supervision core is a functional core in an imperative shell (ADR 0004).
Each registered repository is a **supervised repo** entity whose methods take
world observations as values — a pull outcome, a quiet flag, a probed
version — and return decisions as values (spawn, restart, run-hook, alert);
the entity's own bookkeeping (warnings, crash history, pull counters) is its
only mutation. The daemon is the shell: it performs effects and
observations, feeds outcomes back in, and executes the decisions it is
handed. Fleet policy lives in the shell — the spawn ramp throttles the
*execution* of spawn decisions, and the nightly update and rollout tracking
span repos. Behavior is tested as values in / values out; the plumbing is
tested against real substrate (git repos, processes, scripts).

## The loop

| Cadence (defaults; tick and nightly hour are config) | Work |
|---|---|
| 30 s | Reconcile: spawn missing supervisors, respawn dead ones (crash-loop breaker: 3 deaths in 10 min → 30 min backoff + a notification), retire unregistered repos once stopping them is safe |
| 30 s | GitHub triggers: for each opted-in repo with a live supervisor, fetch new comments and start or continue a session for each `/claude` command (see `docs/install.md`) |
| hourly | Per repo: freshness pull → the post-pull hook when the default branch moved in-tree → drift restart once stopping is safe |
| nightly 04:00 | `claude update` as a backstop for the native auto-updater |

Spawns are rate-limited to a few per reconcile pass: registering many
environments at once trips the API's 429 rate limit and the rejected
supervisors exit. Cold starts, mass restarts, and fleet-wide drift updates all
ramp through this gate. Supervisors all run the one binary configured as
`[claude].bin` (default: the native installer's `~/.local/bin/claude`), never
a PATH/shim lookup — a repo's mise config may pin its own `claude`, which
must not become the supervisor.

**Drift** covers both the binary version and the launch arguments. Each
supervisor's argv is derived from its repo's effective settings with defaults
emitted explicitly, so a live process's command line always states its
configuration; a supervisor differing from the desired (version, args) pair
restarts once quiet, through the ramp. That makes "edit `config.toml` or
`repos.toml`, restart the daemon" the entire reconfiguration story — there is no
hot reload for either file, because a daemon restart is free (children survive
and are re-adopted, hand-started supervisors included, whatever their spawn
mode) and adopted supervisors with stale arguments converge as args-drift.

A freshness pull rewrites the main checkout, so it is skipped whenever a live
session is working *in* that checkout — every session under `spawn =
"same-dir"`, and the in-dir session under `spawn = "worktree"`. The session's
own cwd decides which sessions are candidates; no launch setting is re-derived.

Sharing the directory is not enough to block one. `create_session_in_dir` parks
an anchor session in the repo root for the supervisor's whole life, so deferring
to its mere presence would stop the fleet pulling at all. A root session blocks
the pull only while it is not quiet, by the same measure drift restarts use.

Pull policy: HEAD tracks `origin/<default>` and is clean → `git pull
--ff-only`; parked (HEAD tracks anything else, or nothing) → `git fetch origin
<default>:<default>` (updates the ref, never touches the working tree), or a
plain fetch when the local `<default>` is itself the parked HEAD; HEAD tracks
`origin/<default>` but is dirty → fetch only, plus a status warning. The check
uses the upstream, not the branch name, so a fork's `fork-main` tracking
`origin/main` pulls normally, and a `main` tracking another remote is parked. Only modified *tracked* files count as dirty. A diverged local
default branch is classified as `diverged` — a warning for a human, not an
infrastructure failure, so it never triggers the consecutive-failure alert. A
registered directory git does not manage reports `not-a-repo` and is never
pulled; under `spawn = "worktree"` it never gets a supervisor either, since
remote-control needs a repository to create worktrees in.

The daemon exits without touching its children (`KillMode=process`,
`start_new_session`); the next daemon instance re-adopts them from the
process table by cmdline + cwd, so groundcrew's own restarts never bounce
the fleet. All process inspection — adoption, liveness, version detection,
session PID-reuse guarding — goes through psutil, one code path on Linux
and macOS; PID reuse is detected by inequality (a process created after a
session's recorded `startedAt` must be a recycler), never by decoding the
CLI's platform-specific `procStart` value.

The GitHub poller stores its state in `github.json`, next to `state.json`.
For each repo it stores a cursor, which is a `since` timestamp and an ETag.
For each issue it stores the session that works on it. The daemon writes
`state.json` for `groundcrew status` and never reads it back. It reads
`github.json` back when it starts.

A lost or stale cursor can't start a session twice. The daemon claims each
comment with a 👀 reaction before it acts. GitHub returns 200 instead of 201
for a second claim, and the daemon skips the comment. A repo's first poll
starts at the current time, so comments posted before that never start a
session. When a repo stops being watched, the daemon deletes its cursor, so a
repo that opts in again also starts at the current time.

The poll runs inside the daemon's loop, one call at a time, so a slow GitHub
or session API delays the next reconcile. Each call times out after 30
seconds.

## Known limits

- Worktree sessions spawn from the repo's current HEAD, not the default
  branch — keep each repo's HEAD tracking `origin/<default>`; `status` warns
  when one doesn't.
- A session running a *foreground* tool for longer than the quiet window can
  still be mistaken for idle and restarted, losing that turn's remaining work.
  Backgrounded runs are covered: an unfinished task id in the transcript keeps
  the session busy. Dirty files survive either way; the session itself may not.
- `create_session_in_dir = false` costs version convergence: drift restarts
  wait for the repo's sessions to end, because without an in-dir session a
  restart would lose them. `status` reports the deferral, and archiving the
  sessions releases it.
