# Install

```sh
uv tool install git+https://github.com/bojanrajkovic/groundcrew
```

That command installs the newest commit on `main`. To pin a release, add its
version to the URL, as in `git+https://github.com/bojanrajkovic/groundcrew@0.2.0`.
Each GitHub release has a tag named for its version, such as `0.2.0`, and a
changelog. With mise, pin the version the same way:
`"pypi:bojanrajkovic/groundcrew" = "0.2.0"`. mise passes the pin to uv as a git
ref, so tags carry no `v` prefix.

(Developing groundcrew itself? `uv tool install --editable <checkout>`.)
Service templates referenced below live in the repo's `systemd/` and
`launchd/` directories — grab them from the repo even without a checkout.
After the service is running, see [Configuration](configuration.md) for the
config file, notifier commands, and the post-pull hook.

## Linux (systemd)

```sh
mkdir -p ~/.config/systemd/user ~/.config/groundcrew
curl -fsSL -o ~/.config/systemd/user/groundcrew.service \
  https://raw.githubusercontent.com/bojanrajkovic/groundcrew/main/systemd/groundcrew.service
systemctl --user daemon-reload
systemctl --user enable --now groundcrew
```

One-time host preparation:

- `loginctl enable-linger <user>` so the unit runs without a login session
- `mise settings set trusted_config_paths ~/Projects` so headless
  `mise install` never blocks on a trust prompt (mise users only)
- optional `~/.config/groundcrew/env` (mode 0600) for secrets the notifier
  needs and environment overrides:

```
PUSHOVER_TOKEN=...   # read by contrib/notify-pushover, not by groundcrew
PUSHOVER_USER=...
# SSH_AUTH_SOCK=/run/user/1000/... if ssh-agent auth is needed for pulls
# CLAUDE_CODE_ARTIFACT=1 to give sessions the Artifact tool
```

Every session inherits this environment. systemd loads the file into the
daemon, the daemon passes it to each supervisor, and each supervisor passes it
to the headless `claude --print` child it runs for every session. Headless
sessions leave the Artifact tool off unless `CLAUDE_CODE_ARTIFACT=1` is set,
and the `enableArtifact` setting doesn't override that.

A change takes a daemon restart, and reaches a repo only when its supervisor
is next spawned. Re-adopted supervisors keep the environment they started
with, and an environment change isn't args-drift. The nightly `claude update`
respawns the fleet whenever the version changes.

### Reading the logs

groundcrew installs as a **user** unit, so its journal is in the user scope.
`journalctl -u groundcrew` searches the system scope and reports no entries:

```sh
journalctl --user -u groundcrew -f          # follow
journalctl --user -u groundcrew -p warning  # warnings and errors only
```

The daemon logs state changes — spawns, deaths, retirements, drift, pull
failures — not ticks. A healthy fleet is quiet between them; `groundcrew
status` prints how long ago the last poll wrote state, which is the liveness
check the journal deliberately does not repeat every 30 seconds.

Supervisor output is separate. Each `claude remote-control` child writes to
`~/.local/state/groundcrew/logs/<repo-path>.log`, keeping the fleet's own
records out of the daemon's journal, where the volume would trip journald's
per-unit rate limit and drop the daemon's lines with it.

```sh
groundcrew logs ~/Projects/thing          # last 50 lines, readable
groundcrew logs ~/Projects/thing -n 200
groundcrew logs ~/Projects/thing --raw    # the bytes as written
```

The child draws an interactive status pane and repaints it whenever capacity
or a session changes. A terminal overwrites the old frame; a file keeps it, so
the raw log is overwhelmingly stacked copies of one screen. `groundcrew logs`
removes the control codes and the redrawn lines, which is what makes entries
like `Session failed:` and `Environment preserved.` findable at all. Use
`--raw` when the escape sequences themselves are what you need.

A log past 2 MB is retired to `<repo-path>.log.1` at the next spawn, replacing
whatever generation was there. `groundcrew logs` reads both, so a rotation
does not hide the history around it. Rotation happens only at spawn, because
a live supervisor holds the file open and renaming it would leave that process
writing where no reader can follow; the nightly `claude update` restarts the
fleet on version drift, which is what gives the check its cadence.

### Starting a session from a script

`groundcrew spawn` starts a session in a fleet repo. The session appears in
claude.ai and the Claude app like a session you started there, and the repo's
supervisor runs it in a fresh worktree.

```sh
groundcrew spawn ~/Projects/thing "fix the flaky test in test_sync.py"
echo "$long_prompt" | groundcrew spawn ~/Projects/thing - --model claude-opus-5-5 --json
```

It prints the session's URL, or `{"id", "url"}` with `--json`. The title
defaults to the prompt's first line; `--title` overrides it. Without
`--model`, the server picks the model, and it can differ from the model the
Claude app picks.

The command needs three things. If one is missing, it exits 1 with an error
that says which:

- **A running supervisor.** `spawn` reads the environment ID from the
  supervisor log that groundcrew writes. A supervisor you started by hand
  writes its output elsewhere, so `spawn` can't find its environment. Restart
  it through groundcrew.
- **A current claude login.** `spawn` reads the token that `claude` stores in
  `~/.claude/.credentials.json` on Linux or the Keychain on macOS. `spawn`
  never refreshes the token, because writing a new one would race `claude`
  writing the same file. When the token has expired, run any `claude` command
  and retry.
- **The session API.** claude.ai starts sessions through this API, which is
  undocumented. A Claude Code release can change it and break `spawn`. The
  error message then includes the server's response.

### Starting sessions from GitHub comments

A comment on an issue or PR can start a session in that repo, the same way
`spawn` does. Turn it on with the `[github]` table and a repo's `--github`
opt-in (see `docs/configuration.md`), then comment:

```
/claude opus

Fix the flaky test in test_sync.py and open a PR.
```

The first line is `/claude`, optionally followed by a model name and nothing
else. A model name is an alias (`opus`, `sonnet`, `haiku`) or a full ID that
starts with `claude-`. Without one, the session uses `[github].model`, or the
server's default if that's unset. Any
other text on the first line is part of the prompt, so `/claude fix the
build` works too. A bare `/claude` asks the session to start working on the
issue.

The daemon checks each opted-in repo for new comments every 30 seconds. A
comment starts work when all of these hold:

- Its first line starts with `/claude`.
- Its author's numeric user ID is in `allowed_user_ids`.
- Nobody has edited it. A maintainer can edit someone else's comment without
  changing its author, so the daemon ignores edited comments. To fix a typo,
  post a new comment.

The daemon then adds a 👀 reaction to claim the comment. If the issue already
has a session, the daemon sends the comment to it as a new message. A model
name on the comment's first line switches that session to the model. If the
issue has no session, or its session rejects the message, the daemon starts a
new session. The session reads
the issue itself with `gh`, and it posts its own results.

```mermaid
sequenceDiagram
    participant GH as GitHub
    participant D as groundcrew daemon
    participant API as claude.ai session API
    participant S as supervisor
    D->>GH: new comments since the last poll (ETag)
    GH-->>D: /claude comment
    D->>D: allowed user ID? unedited?
    D->>GH: react 👀
    alt 201, claimed
        alt issue has a session
            D->>API: send the message to that session
        else no session, or it rejected the message
            D->>API: create a session in the supervisor's environment
            API->>S: work item
        end
    else 200, already claimed
        D->>D: skip
    end
```

**When something fails.** If the session can't start, the daemon removes its
👀, logs the error, and sends an alert through `[notify]`. It tries once,
so post the comment again after you fix the cause. The usual causes are the
same as for `spawn`: an expired claude login or a change in the session API. If the daemon stops between
adding 👀 and starting the session, the 👀 stays and the daemon drops the
comment without an alert. Remove the reaction or post the comment again.

**Several machines.** Opt a repo in on one machine. If two machines watch the
same repo, GitHub returns 201 to the first machine that adds 👀, and that
machine starts the session. The other machine receives a 200 and skips the
comment. Each machine stores only the sessions it started. If the other
machine claims a follow-up comment, it starts a new session instead of
continuing the first one.

**What a session can reach.** A triggered session runs like any other
session on that machine. It uses the machine's `gh` and claude.ai logins and
the repo's `permission_mode`. The session also reads other people's comments
in the thread, and any of them can contain a prompt injection: text written to
make the session follow it instead of you. `auto` mode checks
risky actions, but it doesn't stop instructions hidden in text the session
reads.

Sessions post to GitHub with the machine's `gh` login. If that login is in
`allowed_user_ids`, a session's own `/claude` comment can start another
session. A session taken over by a prompt injection could post a `/claude` comment, and
the daemon would run the attacker's text as if you'd written it. To prevent
this, give sessions a GitHub login that isn't in `allowed_user_ids`.

### Get alerted when the daemon halts

A config error exits the daemon with status 78, and the unit deliberately does
not restart it. Nothing supervises the fleet until you fix the file and restart
the service, and the daemon is dead, so it can't send its own notification.
Systemd can: `OnFailure=` starts another unit once the service gives up.

```sh
cp systemd/groundcrew-failed.service ~/.config/systemd/user/
# edit ExecStart in that file to point at your notifier
sed -i 's/^#OnFailure=/OnFailure=/' ~/.config/systemd/user/groundcrew.service
systemctl --user daemon-reload
```

The helper sends your notifier a title and the last three journal lines, which
usually include the key that failed validation. It names the notifier itself
instead of reading `[notify].command`, because a broken `config.toml` is the
likeliest reason the daemon halted. A crash that systemd restarts on its own
doesn't trigger it.

## macOS (launchd)

Setup uses the two templates in `launchd/`: a LaunchAgent plist and a
wrapper script that sources `~/.config/groundcrew/env` (0600) for notifier
secrets, fixes PATH, and stops the relaunch loop on a config error — the
comments in both files explain each choice.

```sh
mkdir -p ~/.config/groundcrew ~/Library/Logs
cp launchd/groundcrew-wrapper.sh ~/.config/groundcrew/
chmod 755 ~/.config/groundcrew/groundcrew-wrapper.sh
sed "s/CHANGEME/$USER/g" launchd/com.groundcrew.daemon.plist \
  > ~/Library/LaunchAgents/com.groundcrew.daemon.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.groundcrew.daemon.plist
```

Stop/start with `launchctl kickstart -k gui/$(id -u)/com.groundcrew.daemon`
(the `-k` restart never bounces supervisors — `AbandonProcessGroup` is the
`KillMode=process` equivalent, and the next instance re-adopts them);
remove with `launchctl bootout gui/$(id -u)/com.groundcrew.daemon`.

After you edit the plist, unload the agent and load it again. `bootstrap` fails
while the old daemon is still stopping, so pass `--wait` to `bootout`. The wait
lasts up to 60 seconds, the longest stop timeout that launchd allows. If the
nightly `claude update` takes longer, the old daemon runs next to the new one
until the update finishes.

```sh
launchctl bootout --wait "gui/$(id -u)/com.groundcrew.daemon"
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.groundcrew.daemon.plist
```

Honest caveats:

- **No linger equivalent.** LaunchAgents run inside a login session; a
  headless Mac needs either an auto-login user or a system LaunchDaemon —
  and a LaunchDaemon runs as root outside the user context, which breaks
  Claude's per-user credentials and keychain. Practical answer: keep the
  user logged in.
- **Sleep is not a restart.** launchd does not re-run jobs on wake; the
  daemon's poll loop tolerates sleep fine, but hourly ticks slip by however
  long the lid was closed.
- **Homebrew paths.** The native `claude` installer uses `~/.local/bin` on
  macOS too, but a Homebrew-installed `claude` lands in `/opt/homebrew/bin`
  — point `[claude].bin` at it in [config.toml](configuration.md).
- **No journald.** Logs go to `~/Library/Logs/groundcrew.log`; rotate it
  yourself (`newsyslog.d`) if the fleet is chatty. Because a flat file has no
  record fields, lines there carry their own timestamp and level, where the
  journald format leaves both to the journal.

## Upgrading to settings in the registry

Per-repo settings moved from `config.toml` into `repos.toml`. The first run
after the upgrade moves any `[repos."<path>"]` tables into their registry
entries, drops them from `config.toml`, and leaves the original as
`config.toml.bak`. The move reports what it did, including any table naming an
unregistered directory — those are dropped. A few table shapes abort the
migration instead, and the daemon exits 78. See
[Migrating settings out of `config.toml`](configuration.md#migrating-settings-out-of-configtoml).

## Upgrading from a pre-config version

The registry moved out of the groundcrew checkout, and Pushover/mise
built-ins became config. Do this **before** restarting the daemon on the
new version — a daemon that finds no registry sees an empty fleet and
retires adopted supervisors once they go quiet:

```sh
mkdir -p ~/.config/groundcrew
mv <old-checkout>/repos.toml ~/.config/groundcrew/repos.toml
cat > ~/.config/groundcrew/config.toml <<'EOF'
[notify]
command = ["notify-pushover"]        # or an absolute path to the script

[hooks]
post_pull = ["mise", "install"]
EOF
systemctl --user daemon-reload && systemctl --user restart groundcrew
```

The restart is safe: supervisors survive and are re-adopted. They then show
args-drift (their command lines predate explicit flags) and converge one by
one through the quiet gate and spawn ramp — expect the fleet to roll over
the following hours without losing any session. The written config above is
the minimal migration; [Configuration](configuration.md) has the full
surface.
