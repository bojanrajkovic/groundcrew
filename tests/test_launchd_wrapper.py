"""How `launchd/groundcrew-wrapper.sh` stops the daemon and which exit status it returns."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

WRAPPER = Path(__file__).parent.parent / "launchd" / "groundcrew-wrapper.sh"


def start_wrapper(home: Path, daemon: str) -> subprocess.Popen[bytes]:
    """Start the wrapper with a stand-in `groundcrew` that runs the shell code in `daemon`."""
    groundcrew = home / ".local/bin/groundcrew"
    groundcrew.parent.mkdir(parents=True)
    groundcrew.write_text(f"#!/bin/sh\n{daemon}\n")
    groundcrew.chmod(0o755)
    return subprocess.Popen([WRAPPER], env={**os.environ, "HOME": str(home)})


def test_sigterm_stops_the_daemon_before_the_wrapper_exits(tmp_path: Path) -> None:
    # The loop ends after 10 seconds so that the stand-in exits even if the test fails.
    wrapper = start_wrapper(
        tmp_path,
        """
        trap 'sleep 0.3; touch "$HOME/stopped"; exit 0' TERM
        touch "$HOME/started"
        i=0
        while [ $i -lt 200 ]; do sleep 0.05; i=$((i + 1)); done
        """,
    )
    deadline = time.monotonic() + 5
    while not (tmp_path / "started").exists():
        assert time.monotonic() < deadline, "the stand-in daemon didn't start within 5 seconds"
        time.sleep(0.02)

    wrapper.terminate()

    assert wrapper.wait(timeout=5) == 0
    assert (tmp_path / "stopped").exists()


@pytest.mark.parametrize(("daemon_status", "wrapper_status"), [(0, 0), (1, 1), (78, 0)])
def test_only_a_config_error_changes_the_exit_status(
    tmp_path: Path, daemon_status: int, wrapper_status: int
) -> None:
    wrapper = start_wrapper(tmp_path, f"exit {daemon_status}")

    assert wrapper.wait(timeout=5) == wrapper_status
