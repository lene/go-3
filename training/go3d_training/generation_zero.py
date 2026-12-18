"""The training dashboard's "create generation 0" of a training size that has none in the bucket.

It runs, as a job of the dashboard's list, `export-generation --size S --generation 0 --out
<models>`, which draws the network's weights from the default seed in the contract's default
shape at the initial komi (`export.py`), and then `go3d.engine.PublishModels --size S --bucket
<model bucket>`: through the engine's launcher if the checkout has staged it (`sbt
engine/stage`), else through sbt. After that the size launches like any other. A failure of
either step ends the job with the step's output. A local generation 0 is never removed or
overwritten: one that a failed publish left is published by the next try, without an export.
"""

import os
import subprocess  # nosec B404: the dashboard's own commands, never a page's text
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from go3d_training import loop
from go3d_training.export import UNTRAINED_GENERATION
from go3d_training.sources import DashboardError
from go3d_training.store import model_path

# the engine's launcher in a checkout, which `sbt engine/stage` builds
STAGED_LAUNCHER = Path("engine/target/universal/stage/bin/go-3d-engine")
EXPORT_MODULE = "go3d_training.export"
PUBLISH_MAIN = "PublishModels"
# a Python step writes its lines as they come, not when its pipe's buffer is full
PYTHON_UNBUFFERED = "PYTHONUNBUFFERED"
# the last lines of a failed step's output that its error repeats
ERROR_LINES = 20

# a step's command, its directory, its environment on top of this process's, and where its
# output lines go; the exit code
Runner = Callable[[Sequence[str], Path, Mapping[str, str], Callable[[str], None]], int]


class StepFailed(DashboardError):
    """A step of the job that exited with an error, with the end of its output."""


def run_streamed(
    command: Sequence[str], cwd: Path, environment: Mapping[str, str], line: Callable[[str], None]
) -> int:
    """Run `command` in `cwd`, each line of its output and errors to `line` as it comes; the
    exit code."""
    with subprocess.Popen(  # nosec B603: no shell, and the dashboard builds `command`
        list(command),
        cwd=cwd,
        env={**os.environ, PYTHON_UNBUFFERED: "1", **environment},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        if process.stdout is not None:
            for raw in process.stdout:
                line(raw.decode(errors="replace").rstrip("\n"))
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

    def export_command(self, size: int) -> list[str]:
        out = str(self.models.resolve())
        generation = str(UNTRAINED_GENERATION)
        return [
            *(sys.executable, "-m", EXPORT_MODULE),
            *("--size", str(size), "--generation", generation, "--out", out),
        ]

    def publish_command(self, size: int, bucket: str) -> list[str]:
        store = loop.absolute(self.models)
        args = ["--model-store", store, "--bucket", bucket, "--size", str(size)]
        launcher = self.repository / STAGED_LAUNCHER
        if launcher.is_file():
            return loop.launcher_command(str(launcher), PUBLISH_MAIN, args)
        return loop.engine_command(self.sbt, PUBLISH_MAIN, args)

    def create(self, size: int, bucket: str, line: Callable[[str], None]) -> None:
        """Export generation 0 of `size` unless the local store has it, then publish it to
        `bucket`; the output of both goes to `line`."""
        local = model_path(self.models, size, UNTRAINED_GENERATION)
        if local.is_file():
            line(f"{local} is in the local store already: published without an export")
        else:
            self._step("export-generation", self.export_command(size), self.training_dir, line)
        self._step(PUBLISH_MAIN, self.publish_command(size, bucket), self.repository, line)

    def _step(self, name: str, command: list[str], cwd: Path, line: Callable[[str], None]) -> None:
        output: list[str] = []

        def both(text: str) -> None:
            output.append(text)
            line(text)

        line(f"{name}: {' '.join(command)}")
        code = self.run(command, cwd, self.environment, both)
        if code != 0:
            last = "\n".join(output[-ERROR_LINES:])
            raise StepFailed(f"{name} exited with code {code}: {last}")
