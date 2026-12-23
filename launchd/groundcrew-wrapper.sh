#!/bin/sh
# launchd wrapper for the groundcrew daemon.
#
# launchd has no EnvironmentFile= and plists are effectively world-readable,
# so secrets (notifier credentials) live in ~/.config/groundcrew/env (0600)
# and this wrapper sources it. It also fixes PATH — launchd's default lacks
# everything — and converts groundcrew's config-error exit (78) into a
# successful exit, which is how a KeepAlive={SuccessfulExit=false} job says
# "stop relaunching me": a config typo halts the service until a human fixes
# it, mirroring systemd's RestartPreventExitStatus=78.

set -a
[ -f "$HOME/.config/groundcrew/env" ] && . "$HOME/.config/groundcrew/env"
set +a

# mise shims first (repo toolchains for sessions), then the native installers'
# bin, then Homebrew for git-lfs and friends.
export PATH="$HOME/.local/share/mise/shims:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# launchd sends SIGTERM only to this script. Without the trap, the script exits
# and the daemon keeps running. The next time launchd runs the script, the
# script starts a second daemon.
groundcrew daemon &
pid=$!
trap 'kill -TERM "$pid"' TERM
wait "$pid"
s=$?
# SIGTERM interrupts the `wait` command, so call `wait` again until the daemon
# has exited.
while kill -0 "$pid" 2>/dev/null; do
  wait "$pid"
  s=$?
done
[ "$s" = 78 ] && exit 0
exit "$s"
