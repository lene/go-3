"""The promotion loop: self-play, training and the promotion match, until enough promotions.

Run from `training/`, `promotion-loop --size 5 --promotions 1` works out its next step from the
model store, the self-play records and the match log, so that a loop that was interrupted goes on
where it stopped when it is started again. With `p` the latest promoted generation, `g = p + 1`
and `attempt` one more than the highest attempt of `g` that a match rejected (1 if none):

- a candidate for `g` exists: its match against `p` (`go3d.engine.Match --resume`, which plays
  only the games that an interrupted match left unplayed), which promotes it or sets it aside,
  at a komi fitted to the match before it (`match_komi.py`);
- `p` has fewer than `attempt` batches of self-play records: the next batch, whose seed is its
  number (`go3d.engine.SelfPlay --resume`, which finishes an interrupted batch);
- else: training of the candidate for `g` on the larger record set (`train-generation`).

The JVM steps run as `sbt "engine/runMain ..."` in the repository root, one JVM per step, since
ONNX Runtime loads the CUDA provider once per JVM; with `--engine`, the engine's launcher that
`sbt engine/stage` built runs them with `java` instead, without sbt. Training runs in a Python
process of its own. With `--bucket`, each promotion is followed by `go3d.engine.PublishModels`,
which publishes the promoted generations and the match log to that S3 bucket, and the loop pulls
the size's state from the bucket before its first step and pushes it after every step and at its
end, as a cloud host does (`state.py`), unless `--host-syncs-state` says that the cloud host
does that itself; without it, nothing leaves the store. The loop stops
after `--promotions` promotions, once the candidates have stalled (`stall.py`: the best of them
plays its grandparent, then the loop ends with the diagnosis, the outcome "stalled" and exit code
1; a run started after that plays one attempt), once a match rejects the candidate for the
`--max-rejections`th time, counting its rejections in the runs before (the outcome "exceeded
rejections" of the dashboard, exit code 1; a run started past the limit plays one attempt), or at
the first step that fails.

Its lines and the output of its steps go to stdout and to the run log `--log`, by default
`../runs/<run id>.log` (`runs/` at the repository root), which the training dashboard reads, each
line with the time in front (`LOG_TIME`, UTC) and after it the GPU's average load since the line
before (`gpu.GpuLoad`), if there is a GPU. The log's first line names the loop's process; TERM
stops the step and the loop with a last line, and the next run goes on where it stopped.
"""

import argparse
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn, TextIO

from go3d_training import series, stall, state
from go3d_training.common import (
    CPU,
    CUDA,
    DEFAULT_MODELS,
    DEFAULT_RECORDS,
    LOG_TIME,
    TRAINING_SIZES,
)
from go3d_training.gpu import GpuLoad
from go3d_training.match_komi import is_komi, match_komi
from go3d_training.processes import STOP_SECONDS
from go3d_training.records import record_paths
from go3d_training.store import (
    candidate_dir,
    generation_dir,
    match_log_path,
    promoted_generations,
    rejected_attempts,
)

PROGRAM = "promotion-loop"
FAILURE_EXIT_CODE = 1
# the outcome of a run that gave up after `--max-rejections` rejections, and its log line's tag
EXCEEDED_REJECTIONS = "exceeded rejections"
# the same of a run that gave up because more games are not expected to help (`stall.py`)
STALLED = "stalled"
DEFAULT_REPOSITORY = Path("..")
DEFAULT_SBT = "sbt"
DEFAULT_AWS = "aws"
DEFAULT_MAX_REJECTIONS = 5
DEFAULT_SELFPLAY_GAMES = 200
DEFAULT_MATCH_GAMES = 100
DEFAULT_THRESHOLD = 55
DEFAULT_SIMULATIONS = 200
# games at the same time in the JVM, sharing batches of the network: as the JVM's own default
# (SelfPlayOptions.DefaultParallel), the most games per hour measured within ten cores
DEFAULT_PARALLEL = 32
ENGINE_PACKAGE = "go3d.engine"
ENGINE_MAIN = f"engine/runMain {ENGINE_PACKAGE}"
# the launcher's option for the main class; its arguments follow `--`, which it passes on unread
LAUNCHER_MAIN = "-main"
LAUNCHER_ARGUMENTS = "--"
# the name of an S3 bucket without the s3://, as PublishOptions in the JVM checks it
BUCKET_NAME = re.compile("[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
TRAINING_MODULE = "go3d_training.train"
# the run logs of the loops run on this machine, as the training dashboard finds them
DEFAULT_RUNS = Path("../runs")
LOG_SUFFIX = ".log"
# the commit part of the id of a run on this machine, which runs the checkout as it is
LOCAL_LABEL = "local"
RUN_ID_TIME = "%Y%m%dT%H%M%SZ"
# a run id: its start time, its size and its label (`run_id`)
RUN_ID = re.compile(r"(\d{8}T\d{6}Z)-(\d+)-(.+)")
# the exit code of a loop stopped by TERM or Ctrl-C: 128 plus the signal number
STOPPED_EXIT_CODE = 128 + signal.SIGTERM
INTERRUPTED_EXIT_CODE = 128 + signal.SIGINT


class LoopError(Exception):
    """A loop that cannot go on: a step failed, or the store does not allow the next one."""


class RejectionsExceeded(LoopError):
    """A loop that gave up after `--max-rejections` rejections in a row."""


class Stalled(LoopError):
    """A loop that gave up because the candidates have stalled, with the diagnosis."""


class Stopped(Exception):
    """The loop got TERM: the step is stopped, and the next run goes on from where it was."""


@dataclass(frozen=True)
class LoopOptions:
    size: int
    promotions: int
    # the generation at which the loop ends even with fewer promotions: the hosts of a cloud
    # run, each with a loop of its own, share it
    until_generation: int | None = None
    max_rejections: int = DEFAULT_MAX_REJECTIONS
    models: Path = DEFAULT_MODELS
    records: Path = DEFAULT_RECORDS
    repository: Path = DEFAULT_REPOSITORY
    selfplay_games: int = DEFAULT_SELFPLAY_GAMES
    match_games: int = DEFAULT_MATCH_GAMES
    threshold: int = DEFAULT_THRESHOLD
    # the komi of the first match of a size, before one has the margins to fit it to
    first_match_komi: float | None = None
    simulations: int = DEFAULT_SIMULATIONS
    parallel: int = DEFAULT_PARALLEL
    device: str = CUDA
    sbt: str = DEFAULT_SBT
    # the engine's launcher (`sbt engine/stage`), which runs the JVM steps without sbt
    engine: str | None = None
    bucket: str | None = None
    # the AWS CLI that pulls and pushes the state of a loop with a bucket
    aws: str = DEFAULT_AWS
    # a cloud host pulls and pushes the state itself (cloud_bootstrap.sh): the loop does not
    host_syncs_state: bool = False
    # a bot series (`series.py`) after each promotion: a cloud host's, which the launch asks for
    bot_series: bool = False
    log: Path | None = None


def run_id(started: datetime, size: int, label: str) -> str:
    """The id of a run: its start time, its size and the commit it runs (`label`)."""
    return f"{started:{RUN_ID_TIME}}-{size}-{label}"


def run_size(run_id: str) -> int | None:
    """The size of a run from its id, None if it is not a run id."""
    match = RUN_ID.fullmatch(run_id)
    return int(match.group(2)) if match else None


def default_log(runs: Path, started: datetime, size: int) -> Path:
    """The run log of a loop run on this machine, which runs no particular commit."""
    return runs / f"{run_id(started, size, LOCAL_LABEL)}{LOG_SUFFIX}"


def _same_file(stream: TextIO, log: TextIO) -> bool:
    """Whether `stream` writes to the file `log` already, as the host's log captures stdout."""
    try:
        return os.path.sameopenfile(stream.fileno(), log.fileno())
    except (OSError, ValueError):  # io.UnsupportedOperation is both
        return False


def utc_now() -> datetime:
    return datetime.now(UTC)


def stamped(text: str, at: datetime, gpu: str | None = None) -> str:
    """`text` with the time `at` in front of each of its lines, and after it the GPU's load
    `gpu` if there is one."""
    prefix = f"{at:{LOG_TIME}} {gpu} " if gpu else f"{at:{LOG_TIME}} "
    return "".join(f"{prefix}{line}" for line in text.splitlines(keepends=True))


class LoopOutput:
    """The loop's lines and its steps' output, each line with the time in front and the GPU's
    average load since the line before (`gpu`, `gpu.GpuLoad.take`): to stdout (errors to
    stderr) and to the run log, unless the stream is that file already."""

    def __init__(
        self,
        log: TextIO | None = None,
        clock: Callable[[], datetime] = utc_now,
        gpu: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.log = log
        self.clock = clock
        self.gpu = gpu

    def line(self, text: str) -> None:
        self.write(f"{text}\n", sys.stdout)

    def error(self, text: str) -> None:
        self.write(f"{text}\n", sys.stderr)

    def write(self, text: str, stream: TextIO) -> None:
        timed = stamped(text, self.clock(), self.gpu())
        stream.write(timed)
        stream.flush()
        if self.log is not None and not _same_file(stream, self.log):
            self.log.write(timed)
            self.log.flush()


@dataclass(frozen=True)
class SelfPlayStep:
    """Batch `seed` of self-play records of the promoted generation `generation`."""

    generation: int
    seed: int

    def describe(self) -> str:
        return f"self-play of generation {self.generation}, batch {self.seed}"


@dataclass(frozen=True)
class TrainStep:
    """Training of the candidate for `generation`."""

    generation: int

    def describe(self) -> str:
        return f"training of candidate {self.generation}"


@dataclass(frozen=True)
class MatchStep:
    """Attempt `attempt` of the candidate for `generation` in its promotion match."""

    generation: int
    attempt: int

    def describe(self) -> str:
        return f"match of candidate {self.generation}, attempt {self.attempt}"


@dataclass(frozen=True)
class PublishStep:
    """Publishing the store, after the promotion of `generation`, to the model bucket `bucket`."""

    generation: int
    bucket: str

    def describe(self) -> str:
        return f"publish of generation {self.generation} to s3://{self.bucket}"


@dataclass(frozen=True)
class BotSeriesStep:
    """The test match of the promoted generation `generation` against the bot `bot`, a part of
    its bot series (`series.py`)."""

    generation: int
    bot: str

    def describe(self) -> str:
        return f"bot series of generation {self.generation} against {self.bot}"


@dataclass(frozen=True)
class CycleStep:
    """The test match of the best rejected candidate for `generation`, that of `attempt`, against
    its grandparent once the candidates have stalled (`stall.py`)."""

    generation: int
    attempt: int

    def describe(self) -> str:
        candidate = f"{self.generation}-{self.attempt}"
        return f"test match of candidate {candidate} against generation {self.generation - 2}"


Step = SelfPlayStep | TrainStep | MatchStep | PublishStep | BotSeriesStep | CycleStep


@dataclass(frozen=True)
class Command:
    """The process that runs `step`: `args`, started in `cwd` (the current directory if None)."""

    step: Step
    args: list[str]
    cwd: Path | None


Runner = Callable[[Command], int]


def run_command(command: Command, output: LoopOutput | None = None) -> int:
    """Run `command` and return its exit code. Its output goes to the loop's stdout and stderr,
    or with `output`, through the loop, which times each line, to stdout and the run log. An
    exception, a TERM among them, stops it."""
    capture = output is not None
    pipe = subprocess.PIPE if capture else None
    try:
        process = subprocess.Popen(
            command.args,
            cwd=command.cwd,
            # a Python step writes each line as it prints it, also into a pipe or the log
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
            stdout=pipe,
            stderr=subprocess.STDOUT if capture else None,
        )
    except OSError as error:
        raise LoopError(f"{command.step.describe()} could not start: {error}") from error
    try:
        if output is not None and process.stdout is not None:
            reader = io.TextIOWrapper(process.stdout, encoding="utf-8", errors="replace")
            for text in reader:
                output.write(text, sys.stdout)
        return process.wait()
    except BaseException:
        _stop(process, output)
        raise


def _stop(process: subprocess.Popen[bytes], output: LoopOutput | None) -> None:
    """TERM to a step, KILL if it has not ended `STOP_SECONDS` later; what it wrote meanwhile
    goes to the output."""
    process.terminate()
    try:
        rest, _ = process.communicate(timeout=STOP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        rest, _ = process.communicate()
    if output is not None and rest:
        output.write(rest.decode("utf-8", errors="replace"), sys.stdout)


def next_step(options: LoopOptions) -> Step:
    """The step that the store, the records and the match log call for next."""
    promoted = promoted_generations(options.models, options.size)
    if not promoted:
        directory = options.models / str(options.size)
        raise LoopError(f"no promoted generation in {directory}: export generation 0 first")
    parent = promoted[-1]
    if options.bot_series and parent > 0:
        pending = series.missing(series.test_lines(options.models, options.size), parent)
        if pending:
            return BotSeriesStep(parent, pending[0])
    generation = parent + 1
    attempt = max(rejected_attempts(options.models, options.size, generation), default=0) + 1
    if candidate_dir(options.models, options.size, generation).is_dir():
        return MatchStep(generation, attempt)
    best = stall.cycle_match(options.models, options.size, generation)
    if best is not None:
        return CycleStep(generation, best)
    records = len(record_paths(options.records, options.size, parent))
    if records < attempt * options.selfplay_games:
        return SelfPlayStep(parent, records // options.selfplay_games + 1)
    return TrainStep(generation)


def command(step: Step, options: LoopOptions) -> Command:
    """The process that runs `step` with `options`."""
    models = absolute(options.models)
    common = ["--size", str(options.size), "--generation", str(step.generation)]
    engine = [
        *("--simulations", str(options.simulations), "--parallel", str(options.parallel)),
        *("--model-store", models, "--device", options.device),
    ]
    match step:
        case SelfPlayStep(seed=seed):
            out = absolute(options.records)
            games = ["--games", str(options.selfplay_games), "--seed", str(seed)]
            return _engine(step, options, "SelfPlay", [*common, *games, *engine, "--out", out])
        case TrainStep():
            records = absolute(options.records)
            stores = ["--models", models, "--records", records, "--device", options.device]
            return Command(step, [sys.executable, "-m", TRAINING_MODULE, *common, *stores], None)
        case MatchStep(attempt=attempt):
            # an equal player wins more than 55 of 100 games in 14% of the matches, and more than
            # 110 of 200 in 7%: each further attempt is one more chance to be promoted by luck
            scale = 1 if attempt == 1 else 2
            games = ["--games", str(scale * options.match_games)]
            games += ["--threshold", str(scale * options.threshold)]
            games += ["--seed", str(attempt)]
            first = options.first_match_komi
            try:
                komi = match_komi(options.models, options.size, step.generation, first)
            except ValueError as error:
                raise LoopError(str(error)) from error
            if komi is not None:
                games.append(f"--komi={komi}")
            return _engine(step, options, "Match", [*common, *games, *engine])
        case BotSeriesStep(bot=bot):
            games = ["--opponent", bot, "--games", str(series.GAMES)]
            sims = ["--simulations", str(series.SIMULATIONS), "--parallel", str(options.parallel)]
            store = ["--model-store", models, "--device", options.device]
            return _engine(step, options, "Versus", [*common, *games, *sims, *store])
        case CycleStep(attempt=attempt):
            games = ["--opponent", str(step.generation - 2), "--games", str(stall.CYCLE_GAMES)]
            player = [*common, "--attempt", str(attempt)]
            return _engine(step, options, "Versus", [*player, *games, *engine])
        case PublishStep(bucket=bucket):
            publish = ["--model-store", models, "--bucket", bucket, "--size", str(options.size)]
            return _engine(step, options, "PublishModels", publish)


def absolute(path: Path) -> str:
    """`path` as the JVM gets it in an sbt command, which splits its arguments at spaces."""
    absolute = str(path.resolve())
    if any(character.isspace() for character in absolute):
        raise LoopError(f"{absolute} has a space, which an sbt command cannot pass")
    return absolute


def engine_command(sbt: str, main: str, args: Sequence[str]) -> list[str]:
    """The command that runs `go3d.engine.<main>` with `args` through `sbt`, in the repository
    root; sbt takes the program and its arguments as one argument."""
    return [*shlex.split(sbt), " ".join([f"{ENGINE_MAIN}.{main}", *args])]


def launcher_command(launcher: str, main: str, args: Sequence[str]) -> list[str]:
    """The command that runs `go3d.engine.<main>` with `args` through the engine's launcher,
    which runs `java` on the staged classpath with the engine's JVM options (build.sbt)."""
    main_class = f"{ENGINE_PACKAGE}.{main}"
    return [launcher, LAUNCHER_MAIN, main_class, LAUNCHER_ARGUMENTS, *args]


def _engine(step: Step, options: LoopOptions, main: str, args: list[str]) -> Command:
    # self-play and the match go on where an interrupted run of the same step stopped
    resume = ["--resume"] if isinstance(step, SelfPlayStep | MatchStep) else []
    if options.engine is not None:
        launched = launcher_command(options.engine, main, [*args, *resume])
        return Command(step, launched, options.repository)
    return Command(step, engine_command(options.sbt, main, [*args, *resume]), options.repository)


def last_match(options: LoopOptions, step: MatchStep) -> dict[str, Any]:
    """The last line of the match log, which the match of `step` wrote."""
    log = match_log_path(options.models, options.size)
    lines = log.read_text().splitlines() if log.is_file() else []
    match: dict[str, Any] = json.loads(lines[-1]) if lines else {}
    if (match.get("generation"), match.get("attempt")) != (step.generation, step.attempt):
        raise LoopError(f"the {step.describe()} left no line in {log}")
    return match


def run_loop(
    options: LoopOptions,
    runner: Runner = run_command,
    output: LoopOutput | None = None,
    after_step: Callable[[], None] | None = None,
) -> int:
    """Run steps until `options.promotions` promotions, or the generation
    `options.until_generation` if it comes first; return the latest promoted generation.
    `after_step` runs after each step that succeeded."""
    out = LoopOutput() if output is None else output
    done = after_step or (lambda: None)
    promotions = 0

    def reached() -> bool:
        target = options.until_generation
        latest = promoted_generations(options.models, options.size)
        return promotions >= options.promotions or (
            target is not None and bool(latest) and latest[-1] >= target
        )

    # the bot series of the last promotion plays after it, and of an interrupted run on its restart
    while not reached() or isinstance(next_step(options), BotSeriesStep):
        step = next_step(options)
        _run(command(step, options), runner, out)
        done()
        if next_step(options) == step:
            raise LoopError(f"{step.describe()} ended without changing the store")
        if isinstance(step, MatchStep):
            match = last_match(options, step)
            if generation_dir(options.models, options.size, step.generation).is_dir():
                promotions += 1
                if options.bucket is not None:
                    publish = PublishStep(step.generation, options.bucket)
                    _run(command(publish, options), runner, out)
                    done()
                continue
            _give_up_if_stalled(options, step.generation)
            # attempt k rejected is the candidate's k-th rejection, also of the runs before this
            # one; a run started at or past the limit plays one attempt
            if step.attempt >= options.max_rejections and not _cycle_is_next(options):
                times = f"{step.attempt} times in a row"
                raise RejectionsExceeded(
                    f"candidate {step.generation} was rejected {times}, last match: "
                    + json.dumps(match)
                )
        elif isinstance(step, CycleStep):
            _give_up_if_stalled(options, step.generation)
    return promoted_generations(options.models, options.size)[-1]


def _cycle_is_next(options: LoopOptions) -> bool:
    return isinstance(next_step(options), CycleStep)


def _give_up_if_stalled(options: LoopOptions, generation: int) -> None:
    """Raise Stalled once the candidates for `generation` have stalled and the match that the
    diagnosis needs is played."""
    rejections = stall.rejections_of(options.models, options.size, generation)
    if stall.stalled(rejections) and not _cycle_is_next(options):
        raise Stalled(stall.diagnosis(options.models, options.records, options.size, generation))


def _run(command: Command, runner: Runner, output: LoopOutput) -> None:
    """Run `command`, with its duration, or raise a LoopError if it fails."""
    description = command.step.describe()
    output.line(f"{PROGRAM}: {description}: {' '.join(command.args)}")
    started = time.monotonic()
    code = runner(command)
    if code != 0:
        raise LoopError(f"{description} failed with exit code {code}")
    output.line(f"{PROGRAM}: {description} took {time.monotonic() - started:.0f} s")


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"{value} is not 1 or more")
    return value


def absolute_path(text: str) -> str:
    """`text` as an absolute path, for an option of a parser: the steps run in the repository."""
    return str(Path(text).absolute())


def bucket_name(text: str) -> str:
    """`text` if it is the name of an S3 bucket, for an option of a parser."""
    if not BUCKET_NAME.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text} is not the name of an S3 bucket, without s3://")
    return text


class _RaisingParser(argparse.ArgumentParser):
    """A parser that raises a LoopError instead of printing the usage and exiting."""

    def error(self, message: str) -> NoReturn:
        raise LoopError(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        raise LoopError(message or f"{self.prog} exited with {status}")


def option_parser(
    parser_class: type[argparse.ArgumentParser] = argparse.ArgumentParser,
) -> argparse.ArgumentParser:
    """The parser of the loop's options, whose names are the fields of LoopOptions."""
    parser = parser_class(
        prog=PROGRAM,
        description="Run self-play, training and promotion matches until <promotions> "
        "candidates are promoted; a rerun goes on where an interrupted run stopped.",
    )
    sizes = ", ".join(map(str, TRAINING_SIZES))
    parser.add_argument("--size", type=int, required=True, choices=TRAINING_SIZES, help=sizes)
    parser.add_argument("--promotions", type=positive_int, required=True, help="1 or more")
    parser.add_argument(
        "--until-generation",
        type=positive_int,
        help="end once this generation is promoted, even with fewer promotions (default: none)",
    )
    parser.add_argument(
        "--max-rejections",
        type=positive_int,
        default=DEFAULT_MAX_REJECTIONS,
        help="give up once a candidate has this many rejections, also of earlier runs",
    )
    parser.add_argument("--models", type=Path, default=DEFAULT_MODELS, help="the model store")
    parser.add_argument(
        "--records", type=Path, default=DEFAULT_RECORDS, help="the self-play records"
    )
    parser.add_argument(
        "--repository", type=Path, default=DEFAULT_REPOSITORY, help="where sbt runs"
    )
    parser.add_argument(
        "--selfplay-games",
        type=positive_int,
        default=DEFAULT_SELFPLAY_GAMES,
        help="games of a self-play batch; keep it the same across runs",
    )
    parser.add_argument(
        "--match-games",
        type=positive_int,
        default=DEFAULT_MATCH_GAMES,
        help="games of a promotion match, even: each side is Black in half of them; twice as "
        "many, with twice the threshold, from a candidate's second attempt on",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=DEFAULT_THRESHOLD,
        help="a candidate is promoted with more wins than this",
    )
    parser.add_argument(
        "--first-match-komi",
        type=float,
        help="the komi of a match while the match log has no margins to fit one to, e.g. -13.5 "
        "(default: the candidate's)",
    )
    parser.add_argument(
        "--simulations",
        type=positive_int,
        default=DEFAULT_SIMULATIONS,
        help="search simulations per move, in self-play and in matches",
    )
    parser.add_argument(
        "--parallel",
        type=positive_int,
        default=DEFAULT_PARALLEL,
        help="games at the same time in the JVM; 1 to reproduce a run on the CPU",
    )
    parser.add_argument(
        "--device", choices=(CUDA, CPU), default=CUDA, help="cuda falls back to the CPU"
    )
    parser.add_argument("--sbt", default=DEFAULT_SBT, help="the sbt command, e.g. 'sbt --client'")
    parser.add_argument(
        "--engine",
        type=absolute_path,
        help="the engine's launcher, engine/target/universal/stage/bin/go-3d-engine after "
        "`sbt engine/stage`, which runs the JVM steps without sbt (default: sbt)",
    )
    parser.add_argument(
        "--bucket",
        type=bucket_name,
        help="the S3 model bucket that each promotion is published to, and that the size's "
        "state is pulled from and pushed to (default: none)",
    )
    parser.add_argument(
        "--aws", default=DEFAULT_AWS, help="the AWS CLI command that pulls and pushes the state"
    )
    parser.add_argument(
        "--host-syncs-state",
        action="store_true",
        help="the cloud host pulls and pushes the size's state itself: the loop with --bucket "
        "only publishes",
    )
    parser.add_argument(
        "--bot-series",
        action="store_true",
        help="after each promotion, play the promoted generation against the bots of the bot "
        "series (go3d_training/series.py) and log the results to the test log",
    )
    parser.add_argument(
        "--log",
        type=Path,
        help=f"the run log (default: {DEFAULT_RUNS}/<start time>-<size>-{LOCAL_LABEL}.log)",
    )
    return parser


def parse_loop_options(args: Sequence[str]) -> LoopOptions:
    """The loop options of `args`, or a LoopError naming what is wrong with them."""
    options = LoopOptions(**vars(option_parser(_RaisingParser).parse_args(args)))
    problem = invalid_options(options)
    if problem is not None:
        raise LoopError(problem)
    return options


def with_promotions(args: Sequence[str], promotions: int) -> tuple[str, ...]:
    """The loop arguments `args` with `promotions` in place of their `--promotions`."""
    return _with_option(args, "--promotions", promotions)


def until_generation(args: Sequence[str], generation: int) -> tuple[str, ...]:
    """The loop arguments `args` with `generation` as their `--until-generation`."""
    return _with_option(args, "--until-generation", generation)


def _with_option(args: Sequence[str], option: str, value: int) -> tuple[str, ...]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(option)
    _, others = parser.parse_known_args(args)
    return (*others, option, str(value))


def invalid_options(options: LoopOptions) -> str | None:
    """Why the parsed `options` cannot run together, or None if they can."""
    if options.match_games % 2:
        return "--match-games must be even: each side is Black in half the games"
    if not 0 <= options.threshold < options.match_games:
        return "--threshold must be from 0 to one less than --match-games"
    first = options.first_match_komi
    if first is not None and not is_komi(first, options.size):
        return "--first-match-komi must be a half-integer within the points of the board"
    return None


def _stopped(signum: int, frame: FrameType | None) -> NoReturn:
    # a second TERM while the step stops must not cut short its KILL fallback
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Stopped


@contextmanager
def _stopped_by_term() -> Iterator[None]:
    """TERM raises Stopped in the loop while it runs."""
    previous = signal.signal(signal.SIGTERM, _stopped)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _run_log(options: LoopOptions, started: datetime) -> Iterator[TextIO]:
    path = default_log(DEFAULT_RUNS, started, options.size) if options.log is None else options.log
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        yield log


def run_with_state(
    options: LoopOptions,
    runner: Runner,
    output: LoopOutput,
    aws: state.Aws | None = None,
) -> int:
    """`run_loop`, and with a bucket, the size's state pulled from it before the first step and
    pushed to it after every step and at the end, however the loop ends; a pull that fails
    ends the loop before its first step. On a cloud host, which syncs the state itself, the loop
    only publishes."""
    if options.bucket is None or options.host_syncs_state:
        return run_loop(options, runner, output)
    sync = state.StateSync(
        aws or state.aws_command(options.aws),
        options.bucket,
        options.size,
        options.models,
        options.records,
    )

    def say(text: str) -> None:
        output.line(f"{PROGRAM}: {text}")

    try:
        sync.pull(say)
    except state.StateError as error:
        raise LoopError(f"the state cannot be pulled: {error}") from error
    try:
        return run_loop(options, runner, output, lambda: sync.push(say))
    finally:
        sync.push(say)


def main(
    argv: Sequence[str] | None = None,
    runner: Runner | None = None,
    aws: state.Aws | None = None,
) -> None:
    parser = option_parser()
    arguments = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(arguments)
    # every option of the parser is a field of LoopOptions under the same name
    options = LoopOptions(**vars(args))
    problem = invalid_options(options)
    if problem is not None:
        parser.error(problem)
    started = datetime.now(UTC)
    # ponytail: a daemon thread, which ends with the loop's process
    load = GpuLoad().start()
    with _run_log(options, started) as log:
        output = LoopOutput(log, gpu=load.take)
        steps = runner or (lambda command: run_command(command, output))
        pid_line = f"{PROGRAM}: pid {os.getpid()} started at {started:{LOG_TIME}}"
        try:
            with _stopped_by_term():
                # the arguments are the operator's own command line, which the loop runs by design
                output.line(f"{pid_line}: {shlex.join(arguments)}")  # NOSONAR
                latest = run_with_state(options, steps, output, aws)
        except RejectionsExceeded as error:
            output.error(f"{PROGRAM}: {EXCEEDED_REJECTIONS}: {error}")
            sys.exit(FAILURE_EXIT_CODE)
        except Stalled as error:
            output.error(f"{PROGRAM}: {STALLED}: {error}")
            sys.exit(FAILURE_EXIT_CODE)
        except LoopError as error:
            output.error(f"{PROGRAM}: error: {error}")
            sys.exit(FAILURE_EXIT_CODE)
        except Stopped:
            output.line(f"{PROGRAM}: stopped by TERM: the next run goes on from here")
            sys.exit(STOPPED_EXIT_CODE)
        except KeyboardInterrupt:
            # run_command has stopped the step as on TERM
            output.line(f"{PROGRAM}: stopped by Ctrl-C: the next run goes on from here")
            sys.exit(INTERRUPTED_EXIT_CODE)
        output.line(f"{PROGRAM}: {options.promotions} promoted, generation {latest} is the latest")


if __name__ == "__main__":
    main()
