"""Processes in a session of their own: started with their output to a log, ended with TERM to
their group and KILL if they ignore it."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess  # nosec B404: the dashboard's own commands, never a page's text
from collections.abc import Sequence
from pathlib import Path
from typing import IO

# a process that does not end this long after TERM is killed
STOP_SECONDS = 20


def spawn(args: Sequence[str], cwd: Path, output: IO[bytes]) -> subprocess.Popen[bytes]:
    """Start `args` in `cwd` in a session of its own, with no input and both outputs to
    `output`."""
    return subprocess.Popen(  # nosec B603: no shell, and the caller builds `args`
        list(args),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def spawn_to_log(args: Sequence[str], cwd: Path, log: Path) -> subprocess.Popen[bytes]:
    """`spawn` with the output appended to `log`."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as output:
        return spawn(args, cwd, output)


def signal_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    """`sig` to the group of `process`, if it is still there."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, sig)


def end(process: subprocess.Popen[bytes]) -> None:
    """TERM to the group of `process`, KILL if it has not ended `STOP_SECONDS` later."""
    if process.poll() is not None:
        return
    signal_group(process, signal.SIGTERM)
    try:
        process.wait(STOP_SECONDS)
    except subprocess.TimeoutExpired:
        signal_group(process, signal.SIGKILL)
        process.wait()
