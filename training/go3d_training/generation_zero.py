"""The training dashboard's "create generation 0" of a training size that has none in the bucket.

It runs, as a job of the dashboard's list, `export-generation --size S --generation 0 --out
<models>`, which draws the network's weights from the default seed in the contract's default
shape at the initial komi (`export.py`), and then `go3d.engine.PublishModels --size S --bucket
<model bucket>`: through the engine's launcher if the checkout has staged it (`sbt
engine/stage`), else through sbt. After that the size launches like any other. A failure of
either step ends the job with the step's output, and so does a step still running after
`STEP_LIMIT_SECONDS`, which is killed: the job holds the launches' worker until it ends. A local
generation 0 is never removed or overwritten: one that a failed publish left is published by the
next try, without an export, and one without its model or its checkpoint is refused until it is
removed.
"""

import os
import signal
import subprocess  # nosec B404: the dashboard's own commands, never a page's text
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from go3d_training import loop, processes
from go3d_training.export import UNTRAINED_GENERATION
from go3d_training.sources import DashboardError
from go3d_training.store import CHECKPOINT_FILE_NAME, MODEL_FILE_NAME, generation_dir

# the engine's launcher in a checkout, which `sbt engine/stage` builds
STAGED_LAUNCHER = Path("engine/target/universal/stage/bin/go-3d-engine")
EXPORT_MODULE = "go3d_training.export"
PUBLISH_MAIN = "PublishModels"
# a Python step writes its lines as they come, not when its pipe's buffer is full
PYTHON_UNBUFFERED = "PYTHONUNBUFFERED"
# the last lines of a failed step's output that its error repeats
ERROR_LINES = 20
# a step that runs longer, as an sbt waiting for its boot lock, is killed: the job holds the
# launches' worker, and with it the relaunches and queued launches, until it ends
STEP_LIMIT_SECONDS = 15 * 60

# a step's command, its directory, its environment on top of this process's, where its output
# lines go, and its time limit in seconds; the exit code, or TimeoutExpired once it was killed
Runner = Callable[[Sequence[str], Path, Mapping[str, str], Callable[[str], None], float], int]


class StepFailed(DashboardError):
    """A step of the job that exited with an error, with the end of its output."""


def run_streamed(
    command: Sequence[str],
    cwd: Path,
    environment: Mapping[str, str],
    line: Callable[[str], None],
    limit: float,
) -> int:
    """Run `command` in `cwd` in a session of its own, each line of its output and errors to
    `line` as it comes; the exit code. A run longer than `limit` seconds is killed, its whole
    group, and raises TimeoutExpired."""
    expired = threading.Event()
    with subprocess.Popen(  # nosec B603: no shell, and the dashboard builds `command`
        list(command),
        cwd=cwd,
        env={**os.environ, PYTHON_UNBUFFERED: "1", **environment},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as process:

        def kill() -> None:
            expired.set()
            processes.signal_group(process, signal.SIGKILL)

        timer = threading.Timer(limit, kill)
        timer.start()
        try:
            if process.stdout is not None:
                for raw in process.stdout:
                    line(raw.decode(errors="replace").rstrip("\n"))
            process.wait()
        finally:
            timer.cancel()
    if expired.is_set():
        raise subprocess.TimeoutExpired(list(command), limit)
    return process.returncode


@dataclass(frozen=True)
class GenerationZero:
    """The export and the publish of a size's generation 0 from the local store `models`, in
    the checkout `repository`, the JVM step with `sbt` unless the checkout has the launcher;
    `environment` gives the publish the dashboard's AWS profile and region."""

    models: Path
    repository: Path
    sbt: str
    environment: Mapping[str, str]
    training_dir: Path
    run: Runner = run_streamed
    limit_seconds: float = STEP_LIMIT_SECONDS

    def store(self) -> str:
        """The local store as both steps get it: absolute, without a space, which an sbt
        command cannot pass."""
        try:
            return loop.absolute(self.models)
        except loop.LoopError as error:
            raise DashboardError(str(error)) from error

    def export_command(self, size: int) -> list[str]:
        generation = str(UNTRAINED_GENERATION)
        return [
            *(sys.executable, "-m", EXPORT_MODULE),
            *("--size", str(size), "--generation", generation, "--out", self.store()),
        ]

    def publish_command(self, size: int, bucket: str) -> list[str]:
        args = ["--model-store", self.store(), "--bucket", bucket, "--size", str(size)]
        launcher = self.repository / STAGED_LAUNCHER
        if launcher.is_file():
            return loop.launcher_command(str(launcher), PUBLISH_MAIN, args)
        return loop.engine_command(self.sbt, PUBLISH_MAIN, args)

    def create(self, size: int, bucket: str, line: Callable[[str], None]) -> None:
        """Export generation 0 of `size` unless the local store has it, then publish it to
        `bucket`; the output of both goes to `line`. A local generation 0 without its model or
        its checkpoint, from which training goes on, is refused: it must be removed first."""
        export, publish = self.export_command(size), self.publish_command(size, bucket)
        directory = generation_dir(self.models, size, UNTRAINED_GENERATION)
        if directory.exists():
            missing = [
                name
                for name in (MODEL_FILE_NAME, CHECKPOINT_FILE_NAME)
                if not (directory / name).is_file()
            ]
            if missing:
                raise DashboardError(
                    f"{directory} is an incomplete generation 0 without {' and '.join(missing)}:"
                    " remove it, then create generation 0 again"
                )
            line(f"{directory} is in the local store already: published without an export")
        else:
            self._step("export-generation", export, self.training_dir, line)
        self._step(PUBLISH_MAIN, publish, self.repository, line)

    def _step(self, name: str, command: list[str], cwd: Path, line: Callable[[str], None]) -> None:
        output: list[str] = []

        def both(text: str) -> None:
            output.append(text)
            line(text)

        line(f"{name}: {' '.join(command)}")
        try:
            code = self.run(command, cwd, self.environment, both, self.limit_seconds)
        except subprocess.TimeoutExpired as expired:
            limit = f"{self.limit_seconds:g} s"
            raise StepFailed(f"{name} did not end within {limit} and was killed") from expired
        if code != 0:
            last = "\n".join(output[-ERROR_LINES:])
            raise StepFailed(f"{name} exited with code {code}: {last}")
