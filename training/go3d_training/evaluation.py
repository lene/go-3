"""The generations of each size and the test matches of the training dashboard.

A size's generations are the promoted ones of the local store and of the model bucket
(`<size>/<g>/`). Each is shown with its promotion match and its rejected attempts, from the match
logs of the local store, of the bucket (`<size>/matches.jsonl`) and of the cloud state
(`training/state/<size>/models/matches.jsonl`), with the training metrics of its `training.json`,
its komi and its rating (`ratings.py`). The ratings are fitted again on every read, over every
game result of the match logs and of the test log `<store>/<size>/tests.jsonl`.

A test match plays a generation of the local store against `SetStrategy` bots or another
generation of the local store, and appends one line to the test log when it ends; it never writes
the match log, moves a candidate or promotes. It runs either

- on the engine: `go3d.engine.Versus` through sbt, many games at a time on the GPU, results only;
- or on a server: a `GoServer` on a free port of 127.0.0.1, saving to `runs/test-games/`, and two
  `BotClient`s per game, one game after the other, each game with its id, so that
  `GDXClient --replay` shows it from a `GoServer --save-dir runs/test-games`. The JVMs run on
  the engine's classpath, which sbt exports once per test match, since several sbt processes on
  one build at once get in each other's way.

Test matches run one at a time in a worker thread of their own; a stop sends TERM to the process
group of each of its processes, and a stopped match logs nothing.
"""

import contextlib
import json
import math
import os
import shlex
import signal
import socket
import subprocess  # nosec B404: the dashboard runs its own sbt, GoServer and BotClient
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Hashable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from go3d_training import cloud, loop, processes, ratings, series
from go3d_training.export import model_komi
from go3d_training.launches import (
    ACTIVE,
    RUNNING,
    STOPPED,
    Job,
    Stopped,
    job_json,
    run_job,
)
from go3d_training.records import BLACK_SYMBOL, WHITE_SYMBOL
from go3d_training.sources import (
    Bucket,
    DashboardError,
    iso,
    state_match_log_key,
    state_test_log_key,
    utc_now,
)
from go3d_training.store import (
    MATCH_LOG_FILE_NAME,
    METRICS_FILE_NAME,
    MODEL_FILE_NAME,
    match_log_path,
    metrics_path,
    model_path,
    promoted_generations,
    test_log_path,
)
from go3d_training.train import CUDA, TRAINING_SIZES

# `SetStrategy.Names` (src/main/scala/go3d/client/SetStrategy.scala), which a test compares
STRATEGIES = (
    "random",
    "closestToCenter",
    "onStarPoints",
    "closestToStarPoints",
    "maximizeOwnLiberties",
    "minimizeOpponentLiberties",
    "maximizeDistance",
    "prioritiseCapture",
)
ENGINE = "engine"
SERVER = "server"
MAX_GAMES = 1000
# a server game takes two JVMs and a game's time on the CPU: for a handful of games to replay
SERVER_MAX_GAMES = 10
MAX_SIMULATIONS = 10_000
TEST_GAMES_DIR = "test-games"
# the output of each test match's processes, in the run logs' directory
TEST_JOB_DIR = "tests"
JOB_LOG_LINES = 40
ERROR_LINES = 10
GO_SERVER = "go3d.server.GoServer"
# the test match's server is for this machine's bots and replays only
SERVER_HOST = "127.0.0.1"
BOT_CLIENT = "go3d.client.BotClient"
CLASSPATH_TASK = "export engine/Runtime/fullClasspath"
# GoServer's default port, which the replay command uses
REPLAY_PORT = 6030
SERVER_START_SECONDS = 180
POLL_SECONDS = 0.2
HTTP_SECONDS = 10
STATUS_TRIES = 10
# the server lets an address create or join 10 games a minute, and a game makes three such calls
GAMES_PER_MINUTE = 3
RATE_WINDOW_SECONDS = 60
# the most a generation's number can be, and of a seed: the largest whole number a page's
# JavaScript holds exactly
MAX_GENERATION = 10**6
MAX_SEED = 2**53 - 1
MATCH_FIELDS = (
    "generation",
    "opponent",
    "attempt",
    "games",
    "simulations",
    "threshold",
    "komi",
    "candidate_wins",
    "candidate_wins_as_black",
    "candidate_wins_as_white",
    "promoted",
    "finished",
)


def generation_player(generation: int) -> str:
    return f"generation {generation}"


def bot_player(strategy: str) -> str:
    return f"bot {strategy}"


def candidate_player(generation: int, attempt: int) -> str:
    """A rejected candidate: a network of its own, which is never the generation it was for."""
    return f"candidate {generation}-{attempt}"


def jsonl(text: str) -> list[dict[str, Any]]:
    """The JSON objects of a log, one per line; a line that is not one, such as a last line
    being written, is left out."""
    found = []
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            value = json.loads(line)
            if isinstance(value, dict):
                found.append(value)
    return found


def merged_matches(*logs: str) -> list[dict[str, Any]]:
    """The match lines of several copies of a size's match log, each match once, by its end."""
    seen: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for log in logs:
        for line in jsonl(log):
            seen.setdefault(
                (line.get("generation"), line.get("attempt"), line.get("finished")), line
            )
    return sorted(seen.values(), key=lambda line: str(line.get("finished")))


def merged_tests(*logs: str) -> list[dict[str, Any]]:
    """The test lines of this machine's test log and a host's in the cloud state, each once."""
    found: list[dict[str, Any]] = []
    for log in logs:
        # ponytail: a scan per line, fine for test logs of a few hundred lines
        found += [line for line in jsonl(log) if line not in found]
    return found


def opponent_player(opponent: Any) -> str | None:
    """The player of a test log's opponent, None if it is neither a generation nor a bot."""
    if isinstance(opponent, dict):
        if isinstance(opponent.get("generation"), int):
            return generation_player(opponent["generation"])
        if isinstance(opponent.get("strategy"), str):
            return bot_player(opponent["strategy"])
    return None


def rating_results(
    matches: Iterable[dict[str, Any]], tests: Iterable[dict[str, Any]]
) -> list[ratings.Result]:
    """The game results of the match lines and the test lines, as the rating fit takes them."""
    results = []
    for line in matches:
        generation, attempt = line.get("generation"), line.get("attempt")
        if not isinstance(generation, int) or not isinstance(attempt, int):
            continue
        promoted = line.get("promoted") is True
        candidate = (
            generation_player(generation) if promoted else candidate_player(generation, attempt)
        )
        parent = line.get("opponent", generation - 1)
        if not isinstance(parent, int):
            continue
        opponent = generation_player(parent)
        results.append(_result(candidate, opponent, line.get("candidate_wins"), line.get("games")))
    for line in tests:
        player, rival = line.get("player"), opponent_player(line.get("opponent"))
        if isinstance(player, int) and rival is not None:
            results.append(
                _result(generation_player(player), rival, line.get("wins"), line.get("games"))
            )
    return [result for result in results if result is not None]


def _result(player: str, opponent: str, wins: Any, games: Any) -> ratings.Result | None:
    if not isinstance(wins, int) or not isinstance(games, int) or not 0 <= wins <= games:
        return None
    return ratings.Result(player, opponent, wins, games)


@dataclass(frozen=True)
class StoredGeneration:
    """A promoted generation in a store: its `training.json`, None for generation 0, and the komi
    of its model if it was read."""

    metrics: dict[str, Any] | None = None
    komi: float | None = None


def _gain(metrics: dict[str, Any], baseline: str, loss: str) -> float | None:
    """How far the kept epoch's held-out `loss` of a `training.json` is below its `baseline`,
    the loss of a network that knows nothing; None if either was not measured."""
    kept = metrics.get("best_epoch")
    for epoch in metrics.get("losses") or []:
        if isinstance(epoch, dict) and epoch.get("epoch") == kept:
            worst, reached = metrics.get(baseline), epoch.get(loss)
            if isinstance(worst, int | float) and isinstance(reached, int | float):
                return worst - reached
    return None


def training_summary(metrics: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the generations panel shows of a `training.json`: the training losses of the last
    epoch and the held-out gains of the kept one."""
    if metrics is None:
        return None
    losses = metrics.get("losses") or []
    final = losses[-1] if losses and isinstance(losses[-1], dict) else None
    return {
        "epochs": len(losses),
        "final_loss": (
            {key: final.get(key) for key in ("policy", "value", "total")} if final else None
        ),
        "policy_gain": _gain(metrics, "uniform_policy", "validation_policy"),
        "value_gain": _gain(metrics, "value_baseline", "validation_value"),
        "records": metrics.get("records"),
        "samples": metrics.get("samples"),
        "record_generations": metrics.get("record_generations"),
        "old_komi": metrics.get("old_komi"),
        "new_komi": metrics.get("new_komi"),
        "duration_seconds": metrics.get("duration_seconds"),
    }


def _match_json(line: dict[str, Any]) -> dict[str, Any]:
    return {key: line.get(key) for key in MATCH_FIELDS}


def size_view(
    size: int,
    local: dict[int, StoredGeneration],
    bucket: dict[int, StoredGeneration] | None,
    matches: list[dict[str, Any]],
    tests: list[dict[str, Any]],
) -> dict[str, Any]:
    """A size's generations, of the local store and of the bucket (None if it could not be
    read), with their promotion matches, metrics and ratings, and its bots and test matches."""
    fitted = ratings.fit(rating_results(matches, tests), generation_player(0))
    remote = bucket or {}
    rows = [
        _generation_row(
            generation,
            local.get(generation),
            remote.get(generation) if bucket is not None else None,
            bucket is not None,
            matches,
            tests,
            fitted,
        )
        for generation in sorted(set(local) | set(remote))
    ]
    newest = sorted(tests, key=lambda line: str(line.get("finished")), reverse=True)
    return {
        "size": size,
        "generations": rows,
        "bots": _bots(tests, fitted),
        "tests": newest,
        "series": series.view(tests, sorted(local)),
    }


def _generation_row(
    generation: int,
    here: StoredGeneration | None,
    there: StoredGeneration | None,
    bucket_read: bool,
    matches: list[dict[str, Any]],
    tests: list[dict[str, Any]],
    fitted: dict[Hashable, float],
) -> dict[str, Any]:
    """A generation's row: where it is stored (in the bucket None if it was not read), its
    promotion match and rejections, its training, komi, rating and test matches."""
    metrics = (here.metrics if here else None) or (there.metrics if there else None)
    lines = [line for line in matches if line.get("generation") == generation]
    promotion = next((line for line in lines if line.get("promoted") is True), None)
    if metrics:
        komi = metrics.get("new_komi")
    else:
        komi = here.komi if here else None
    return {
        "generation": generation,
        "local": here is not None,
        "bucket": there is not None if bucket_read else None,
        "promotion": _match_json(promotion) if promotion else None,
        "rejections": [_match_json(line) for line in lines if line.get("promoted") is not True],
        "training": training_summary(metrics),
        "komi": komi,
        "rating": fitted.get(generation_player(generation)),
        "bot_win_rate": series.bot_win_rate(tests, generation),
        "tests": [line for line in tests if line.get("player") == generation],
    }


def _bots(tests: list[dict[str, Any]], fitted: dict[Hashable, float]) -> list[dict[str, Any]]:
    """The bots of the test matches, with their ratings and the games they played."""
    strategies = sorted(
        {line["opponent"]["strategy"] for line in tests if _is_bot(line.get("opponent"))}
    )
    return [
        {
            "strategy": strategy,
            "rating": fitted.get(bot_player(strategy)),
            "games": sum(
                int(line.get("games", 0))
                for line in tests
                if opponent_player(line.get("opponent")) == bot_player(strategy)
            ),
        }
        for strategy in strategies
    ]


def _is_bot(opponent: Any) -> bool:
    return isinstance(opponent, dict) and isinstance(opponent.get("strategy"), str)


class Generations:
    """The generations of the local store and of the bucket, with their match and test logs."""

    def __init__(self, models: Path, bucket: Callable[[], Bucket]) -> None:
        self.models = models
        self.bucket = bucket
        self.komis: dict[Path, tuple[float, float | None]] = {}
        self.lock = threading.Lock()

    def view(self) -> dict[str, Any]:
        bucket: Bucket | None
        try:
            bucket, error = self.bucket(), None
        except cloud.CloudError as failure:
            bucket, error = None, str(failure)

        def remote_of(
            size: int,
        ) -> tuple[dict[int, StoredGeneration] | None, list[str], str, str | None]:
            if bucket is None:
                return None, [], "", None
            try:
                return *self._bucket(bucket, size), None
            except cloud.CloudError as failure:
                return None, [], "", str(failure)

        # the sizes' bucket reads at once: each AWS CLI call takes about a second
        with ThreadPoolExecutor(len(TRAINING_SIZES)) as pool:
            remotes = list(pool.map(remote_of, TRAINING_SIZES))
        sizes = []
        for size, remote_of_size in zip(TRAINING_SIZES, remotes, strict=True):
            remote, remote_logs, remote_tests, problem = remote_of_size
            error = problem or error
            matches = merged_matches(_read(match_log_path(self.models, size)), *remote_logs)
            tests = merged_tests(_read(test_log_path(self.models, size)), remote_tests)
            view = size_view(size, self.local(size), remote, matches, tests)
            sizes.append({**view, "generation_zero": self.generation_zero(size, remote)})
        return {"sizes": sizes, "bucket_error": error}

    def generation_zero(
        self, size: int, remote: dict[int, StoredGeneration] | None
    ) -> dict[str, bool | None]:
        """Where a size's generation 0 is, the model of it: in the local store, and in the
        bucket (None if it could not be read). The page offers to create a missing one."""
        return {
            "local": model_path(self.models, size, 0).is_file(),
            "bucket": 0 in remote if remote is not None else None,
        }

    def local(self, size: int) -> dict[int, StoredGeneration]:
        found = {}
        for generation in promoted_generations(self.models, size):
            text = _read(metrics_path(self.models, size, generation))
            metrics = _object(text)
            found[generation] = StoredGeneration(metrics, self.komi(size, generation))
        return found

    def komi(self, size: int, generation: int) -> float | None:
        """The komi of a generation's model in the local store, read again when it changes."""
        path = model_path(self.models, size, generation)
        try:
            modified = path.stat().st_mtime
        except OSError:
            return None
        with self.lock:
            cached = self.komis.get(path)
        if cached is not None and cached[0] == modified:
            return cached[1]
        try:
            komi: float | None = model_komi(path)
        except Exception:  # a model that onnx cannot read, or without a komi: shown as none
            komi = None
        with self.lock:
            self.komis[path] = (modified, komi)
        return komi

    def _bucket(
        self, bucket: Bucket, size: int
    ) -> tuple[dict[int, StoredGeneration], list[str], str]:
        """The generations of a size in the bucket, its match log there and in the cloud state,
        and the test log of the state."""
        keys = bucket.listing(f"{size}/")
        found = {}
        for key in keys:
            parts = key.split("/")
            if len(parts) == 3 and parts[1].isdigit() and parts[2] == MODEL_FILE_NAME:
                metrics_key = f"{size}/{parts[1]}/{METRICS_FILE_NAME}"
                text = bucket.read(metrics_key, keys) if metrics_key in keys else None
                found[int(parts[1])] = StoredGeneration(_object(text or ""))
        published = bucket.read(f"{size}/{MATCH_LOG_FILE_NAME}") or ""
        state_logs = [bucket.read(state_match_log_key(size)) or ""]
        return found, [published, *state_logs], bucket.read(state_test_log_key(size)) or ""

    def state_tests(self, size: int) -> str:
        """The test log of a size's cloud state, empty if the bucket cannot be read: then the
        view has no host's lines either."""
        try:
            return self.bucket().read(state_test_log_key(size)) or ""
        except cloud.CloudError:
            return ""


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# test matches


@dataclass(frozen=True)
class TestMatchRequest:
    """A test match: generation `player` of `size` against `opponent`, `{"generation": g}` or
    `{"strategy": "a,b"}`, `games` games with `simulations` per move of a generation, from
    `seed`, played on the engine or on a server."""

    __test__ = False  # not a test class for pytest

    size: int
    player: int
    opponent: dict[str, Any]
    games: int
    simulations: int
    seed: int
    played: str

    @property
    def opponent_argument(self) -> str:
        """The opponent as `Versus --opponent` and the test log name it."""
        return str(self.opponent.get("generation", self.opponent.get("strategy")))

    def describe(self) -> str:
        opponent = (
            f"generation {self.opponent['generation']}"
            if "generation" in self.opponent
            else f"the bot {self.opponent['strategy']}"
        )
        games = f"{self.games} games with {self.simulations} simulations on the {self.played}"
        return f"generation {self.player} of size {self.size} against {opponent}, {games}"


@dataclass(kw_only=True)
class TestJob(Job):
    """A test match in the worker thread: its request, the file its processes write to, the
    test log line it wrote, and its games on a server with their ids."""

    __test__ = False  # not a test class for pytest

    request: TestMatchRequest
    log: Path
    result: dict[str, Any] | None = None
    games: list[dict[str, Any]] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    processes: list[subprocess.Popen[bytes]] = field(default_factory=list)


def bot_seed(seed: int, number: int, color: str) -> int:
    """The seed of the bot of `color` in game `number` of a test match from `seed`."""
    digest = sha256(f"versus/{seed}/{number}/{color}".encode()).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind((SERVER_HOST, 0))
        return int(probe.getsockname()[1])


def _whole(value: Any, name: str, least: int, most: int) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise DashboardError(f"the {name} must be a number") from error
    if not number.is_integer() or not least <= number <= most:
        raise DashboardError(f"the {name} must be a whole number from {least} to {most}")
    return int(number)


class TestMatches:
    """The test matches started from the page, run one at a time by `work_once`."""

    __test__ = False  # not a test class for pytest

    def __init__(
        self,
        models: Path,
        runs: Path,
        repository: Path,
        sbt: str = loop.DEFAULT_SBT,
        device: str = CUDA,
        parallel: int = loop.DEFAULT_PARALLEL,
        jvm: Sequence[str] | None = None,
        clock: Callable[[], datetime] | None = None,
        state_tests: Callable[[int], str] = lambda size: "",
    ) -> None:
        self.models = models
        self.runs = runs
        # the test log of a size's cloud state, which a host's bot series writes to
        self.state_tests = state_tests
        self.repository = repository
        self.sbt = sbt
        self.device = device
        self.parallel = parallel
        # the command that runs a main class of the engine's classpath; None: export it with sbt
        self.jvm = list(jvm) if jvm is not None else None
        self.clock = clock or utc_now
        self.jobs: list[TestJob] = []
        self.queue: list[TestJob] = []
        self.ready = threading.Condition()
        self.lock = threading.Lock()

    @property
    def save_dir(self) -> Path:
        """Where the server of a test match saves its games, for `GDXClient --replay`."""
        return self.runs / TEST_GAMES_DIR

    def replay_server(self) -> str:
        """The command that serves the saved test games, from the repository root."""
        directory = self.save_dir
        with contextlib.suppress(ValueError):
            directory = directory.relative_to(self.repository.resolve())
        return f'sbt "runMain {GO_SERVER} --save-dir {shlex.quote(str(directory))}"'

    @staticmethod
    def replay_client(game_id: str) -> str:
        flags = f"--server localhost --port {REPLAY_PORT} --game-id {game_id} --replay"
        # not a Flask route: the command that replays a game
        return f'sbt "runMain go3d.client.GDXClient {flags}"'  # nosemgrep

    def request(self, form: dict[str, Any]) -> TestMatchRequest:
        """The test match of a form, refused with the reason if the store does not allow it."""
        size = _whole(form.get("size"), "size", min(TRAINING_SIZES), max(TRAINING_SIZES))
        if size not in TRAINING_SIZES:
            raise DashboardError(f"the size must be one of {', '.join(map(str, TRAINING_SIZES))}")
        player = _whole(form.get("generation"), "generation", 0, MAX_GENERATION)
        self._local(size, player)
        opponent = self._opponent(size, player, form.get("opponent"))
        played = form.get("played", ENGINE)
        if played not in (ENGINE, SERVER):
            raise DashboardError(f"a test match is played on the {ENGINE} or on a {SERVER}")
        most = SERVER_MAX_GAMES if played == SERVER else MAX_GAMES
        games = _whole(form.get("games"), "games", 2, most)
        if games % 2:
            raise DashboardError("the games must be even: each side is Black in half of them")
        simulations = _whole(form.get("simulations"), "simulations", 1, MAX_SIMULATIONS)
        seed_value = form.get("seed")
        seed = (
            int(self.clock().timestamp())
            if seed_value in (None, "")
            else _whole(seed_value, "seed", 0, MAX_SEED)
        )
        return TestMatchRequest(size, player, opponent, games, simulations, seed, played)

    def _local(self, size: int, generation: int) -> None:
        if not model_path(self.models, size, generation).is_file():
            raise DashboardError(
                f"generation {generation} of size {size} is not in the local store {self.models}"
            )

    def _opponent(self, size: int, player: int, opponent: Any) -> dict[str, Any]:
        if not isinstance(opponent, dict):
            raise DashboardError("the opponent is a generation or a list of strategies")
        if "generation" in opponent:
            generation = _whole(opponent["generation"], "opponent generation", 0, MAX_GENERATION)
            if generation == player:
                raise DashboardError(f"generation {player} cannot play itself")
            self._local(size, generation)
            return {"generation": generation}
        names = [name.strip() for name in str(opponent.get("strategy", "")).split(",")]
        unknown = [name for name in names if name not in STRATEGIES]
        if unknown:
            raise DashboardError(
                f"no strategy {', '.join(map(repr, unknown))}: one of {', '.join(STRATEGIES)}"
            )
        return {"strategy": ",".join(names)}

    def start(self, form: dict[str, Any]) -> dict[str, Any]:
        """Queue the test match of a form."""
        request = self.request(form)
        job_id = os.urandom(8).hex()
        log = self.runs / TEST_JOB_DIR / f"{job_id}{loop.LOG_SUFFIX}"
        job = TestJob(job_id, "test", request.describe(), request=request, log=log)
        with self.ready:
            self.jobs.append(job)
            self.queue.append(job)
            self.ready.notify()
        return self.job_json(job)

    def start_series(self, size_text: Any) -> dict[str, Any]:
        """Queue the bot series (`series.py`) of the generation that the panel offers it for: one
        test match per bot that the generation has not played and that is not queued or running
        for it. Only the user starts it, since the games load the machine."""
        size = _whole(size_text, "size", min(TRAINING_SIZES), max(TRAINING_SIZES))
        # with a host's bot series, as the panel that offers it has them
        tests = merged_tests(_read(test_log_path(self.models, size)), self.state_tests(size))
        generation = series.offer(tests, promoted_generations(self.models, size))
        if generation is None:
            raise DashboardError(f"no bot series is offered for size {size}")
        under_way = {
            job.request.opponent.get("strategy")
            for job in self.jobs.copy()
            if job.state in ACTIVE and (job.request.size, job.request.player) == (size, generation)
        }
        bots = [bot for bot in series.missing(tests, generation) if bot not in under_way]
        jobs = [
            self.start(
                {
                    "size": size,
                    "generation": generation,
                    "opponent": {"strategy": bot},
                    "games": series.GAMES,
                    "simulations": series.SIMULATIONS,
                    "played": ENGINE,
                }
            )
            for bot in bots
        ]
        return {"size": size, "generation": generation, "jobs": jobs}

    def stop(self, job_id: str) -> dict[str, Any]:
        """Stop a queued or running test match: TERM to each of its processes' groups."""
        job = next((job for job in self.jobs if job.job_id == job_id), None)
        if job is None:
            raise DashboardError(f"no test match {job_id}")
        if job.state not in ACTIVE:
            raise DashboardError(f"the test match has ended: {job.state}")
        job.stop.set()
        with self.ready:
            if job in self.queue:
                self.queue.remove(job)
                job.state = STOPPED
        with self.lock:
            running = list(job.processes)
        for process in running:
            processes.signal_group(process, signal.SIGTERM)
        return self.job_json(job)

    def stop_all(self) -> None:
        """Stop every test match, as the dashboard ends: their processes have sessions of their
        own and would play on."""
        # copies: the page's requests add jobs meanwhile
        for job in self.jobs.copy():
            if job.state in ACTIVE:
                self.stop(job.job_id)
        # the worker is a daemon that ends with the dashboard: a process that ignores TERM is killed
        for job in self.jobs.copy():
            self._end_all(job)

    def view(self) -> dict[str, Any]:
        return {
            "jobs": [self.job_json(job) for job in reversed(self.jobs)],
            "replay_server": self.replay_server(),
            "save_dir": str(self.save_dir),
        }

    def job_json(self, job: TestJob) -> dict[str, Any]:
        text = _read(job.log)
        games = [
            {**game, "replay": self.replay_client(game["game_id"])} for game in job.games.copy()
        ]
        return {
            **job_json(job),
            "lines": text.splitlines()[-JOB_LOG_LINES:],
            "request": asdict(job.request),
            "result": job.result,
            "games": games,
        }

    def work_once(self, timeout: float | None = None) -> bool:
        """Play the next test match; False if none came within `timeout`."""
        with self.ready:
            if not self.queue:
                self.ready.wait(timeout)
            if not self.queue:
                return False
            job = self.queue.pop(0)
            job.state = RUNNING
        try:
            run_job(job, lambda: self._play(job))
        finally:
            self._end_all(job)
        return True

    def _play(self, job: TestJob) -> None:
        job.log.parent.mkdir(parents=True, exist_ok=True)
        if job.request.played == ENGINE:
            self._on_engine(job, job.request)
        else:
            self._on_server(job, job.request)

    # the engine

    def engine_args(self, request: TestMatchRequest) -> list[str]:
        """The options of `go3d.engine.Versus` for `request`."""
        return [
            *("--size", str(request.size), "--generation", str(request.player)),
            *("--opponent", request.opponent_argument, "--games", str(request.games)),
            *("--simulations", str(request.simulations), "--seed", str(request.seed)),
            *("--parallel", str(min(self.parallel, request.games))),
            *("--model-store", loop.absolute(self.models), "--device", self.device),
        ]

    def _on_engine(self, job: TestJob, request: TestMatchRequest) -> None:
        command = loop.engine_command(self.sbt, "Versus", self.engine_args(request))
        process = self._spawn(job, command)
        self._check(job, process.wait(), "the test match")
        job.result = self._logged(request)

    def _logged(self, request: TestMatchRequest) -> dict[str, Any]:
        """The test log line of `request`, the last one with its players, games and seed."""
        lines = jsonl(_read(test_log_path(self.models, request.size)))
        mine = [
            line
            for line in lines
            if (line.get("player"), line.get("opponent"), line.get("seed"), line.get("games"))
            == (request.player, request.opponent, request.seed, request.games)
            and line.get("played") == request.played
        ]
        if not mine:
            raise DashboardError(f"the test match left no line in its test log: {lines[-1:]}")
        return mine[-1]

    # the server

    def _on_server(self, job: TestJob, request: TestMatchRequest) -> None:
        started = time.monotonic()
        komi = model_komi(model_path(self.models, request.size, request.player))
        jvm = self._jvm(job)
        port = free_port()
        self.save_dir.mkdir(parents=True, exist_ok=True)
        server_args = [
            *(GO_SERVER, "--host", SERVER_HOST, "--port", str(port)),
            *("--save-dir", str(self.save_dir)),
        ]
        server = self._spawn(job, [*jvm, *server_args])
        self._wait_for_server(job, server, port)
        # when the bots of each game had ended: they made the game's calls before then
        ended: list[float] = []
        for number in range(request.games):
            self._space_out(job, ended)
            game_id = self._new_game(port, request.size, komi)
            player_is_black = number % 2 == 0
            game: dict[str, Any] = {
                "number": number,
                "game_id": game_id,
                "player_is_black": player_is_black,
                "player_won": None,
            }
            job.games.append(game)
            bots = [
                self._spawn(job, [*jvm, BOT_CLIENT, *self.bot_args(request, port, game, color)])
                for color in ("b", "w")
            ]
            self._wait_all(job, bots, f"a bot of game {game_id}")
            ended.append(time.monotonic())
            game["player_won"] = self._winner(port, game_id) == (
                BLACK_SYMBOL if player_is_black else WHITE_SYMBOL
            )
        processes.end(server)
        line = server_line(request, komi, job.games, time.monotonic() - started, self.clock())
        _append(test_log_path(self.models, request.size), line)
        job.result = line

    def bot_args(
        self, request: TestMatchRequest, port: int, game: dict[str, Any], color: str
    ) -> list[str]:
        """The options of the `BotClient` of `color` (`b` or `w`) in `game`."""
        player_is_black = game["player_is_black"]
        plays_generation = (color == "b") == player_is_black
        opponent = request.opponent
        if plays_generation or "generation" in opponent:
            generation = request.player if plays_generation else opponent["generation"]
            strategy = [
                *("--strategy", f"model:{generation}", "--model-store", loop.absolute(self.models)),
                *("--simulations", str(request.simulations)),
            ]
        else:
            strategy = ["--strategy", opponent["strategy"]]
        seed = bot_seed(request.seed, game["number"], color)
        return [
            *("--server", SERVER_HOST, "--port", str(port), "--game-id", game["game_id"]),
            *("--color", color, *strategy, "--seed", str(seed)),
        ]

    def _jvm(self, job: TestJob) -> list[str]:
        """The command that runs a main class on the engine's classpath, which sbt exports."""
        if self.jvm is not None:
            return self.jvm
        output = job.log.with_suffix(".classpath")
        command = [*shlex.split(self.sbt), "-batch", "-Dsbt.log.noformat=true", CLASSPATH_TASK]
        with output.open("wb") as out:
            process = self._spawn(job, command, out)
        code = process.wait()
        text = _read(output)
        with job.log.open("ab") as log:
            log.write(text.encode())
        self._check(job, code, "sbt's export of the classpath")
        lines = [line for line in text.splitlines() if line.strip() and not line.startswith("[")]
        if not lines or ".jar" not in lines[-1]:
            raise DashboardError(f"sbt exported no classpath: {text.splitlines()[-ERROR_LINES:]}")
        return ["java", "--enable-native-access=ALL-UNNAMED", "-cp", lines[-1]]

    def _wait_for_server(self, job: TestJob, server: subprocess.Popen[bytes], port: int) -> None:
        deadline = time.monotonic() + SERVER_START_SECONDS
        while time.monotonic() < deadline:
            if job.stop.is_set():
                raise Stopped()
            if server.poll() is not None:
                self._check(job, server.returncode or 1, "the server")
            with contextlib.suppress(OSError, ValueError):
                _get(port, "/health")
                return
            job.stop.wait(POLL_SECONDS)
        raise DashboardError(f"the server did not answer within {SERVER_START_SECONDS} s")

    def _space_out(self, job: TestJob, ended: list[float]) -> None:
        """Wait until a new game keeps within the server's rate limit: a minute after the end of
        the game `GAMES_PER_MINUTE` before it, so that any minute has the calls of at most
        `GAMES_PER_MINUTE` games."""
        if len(ended) >= GAMES_PER_MINUTE:
            wait = ended[-GAMES_PER_MINUTE] + RATE_WINDOW_SECONDS - time.monotonic()
            if wait > 0 and job.stop.wait(wait):
                raise Stopped()

    def _new_game(self, port: int, size: int, komi: float) -> str:
        answer = _get(port, f"/new/{size}?komi={komi}")
        game_id = answer.get("id")
        if not isinstance(game_id, str):
            raise DashboardError(f"the server created no game: {answer}")
        return game_id

    def _winner(self, port: int, game_id: str) -> str:
        status: dict[str, Any] = {}
        # a game that has just ended can be briefly unknown while the server archives it
        for _ in range(STATUS_TRIES):
            try:
                status = _get(port, f"/status/{game_id}")
                break
            except DashboardError:
                time.sleep(POLL_SECONDS)
        else:
            status = _get(port, f"/status/{game_id}")
        winner = (status.get("winner") or {}).get("color")
        if status.get("over") is not True or winner not in (BLACK_SYMBOL, WHITE_SYMBOL):
            raise DashboardError(
                f"game {game_id} ended without a winner: over {status.get('over')}"
            )
        return str(winner)

    # processes

    def _spawn(
        self, job: TestJob, command: list[str], output: Any = None
    ) -> subprocess.Popen[bytes]:
        """Start `command` in the repository root in a session of its own, its output to the
        job's log (or to `output`)."""
        if job.stop.is_set():
            raise Stopped()
        if output is not None:
            process = processes.spawn(command, self.repository, output)
        else:
            process = processes.spawn_to_log(command, self.repository, job.log)
        with self.lock:
            job.processes.append(process)
        if job.stop.is_set():
            processes.signal_group(process, signal.SIGTERM)
        return process

    def _wait_all(self, job: TestJob, waited: list[subprocess.Popen[bytes]], what: str) -> None:
        """Wait until every one of `waited` has ended; one that fails fails the job."""
        while True:
            codes = [process.poll() for process in waited]
            for code in codes:
                if code not in (None, 0):
                    self._check(job, code, what)
            if all(code == 0 for code in codes):
                return
            if job.stop.wait(POLL_SECONDS):
                raise Stopped()

    def _check(self, job: TestJob, code: int, what: str) -> None:
        if job.stop.is_set():
            raise Stopped()
        if code != 0:
            last = _read(job.log).splitlines()[-ERROR_LINES:]
            raise DashboardError(f"{what} exited with code {code}: " + "\n".join(last))

    def _end_all(self, job: TestJob) -> None:
        with self.lock:
            running = list(job.processes)
        for process in running:
            processes.end(process)


def _get(port: int, path: str) -> dict[str, Any]:
    """The JSON answer of the test match's server to a GET of `path`."""
    # the test match's own server on loopback, which serves no TLS
    url = f"http://{SERVER_HOST}:{port}{path}"  # NOSONAR
    try:
        with urllib.request.urlopen(url, timeout=HTTP_SECONDS) as response:  # noqa: S310  # nosec B310
            value = json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        body = error.read().decode(errors="replace")
        raise DashboardError(f"the server answered {path} with {error.code}: {body}") from error
    return value if isinstance(value, dict) else {"value": value}


def _append(path: Path, line: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as log:
        log.write(json.dumps(line) + "\n")


def server_line(
    request: TestMatchRequest,
    komi: float,
    games: list[dict[str, Any]],
    seconds: float,
    finished: datetime,
) -> dict[str, Any]:
    """The test log line of a test match played on a server (`docs/model-contract.md`)."""
    won = [game for game in games if game["player_won"]]
    return {
        "size": request.size,
        "player": request.player,
        "opponent": request.opponent,
        "games": request.games,
        "simulations": request.simulations,
        "seed": request.seed,
        "komi": komi,
        "wins": len(won),
        "wins_as_black": sum(1 for game in won if game["player_is_black"]),
        "wins_as_white": sum(1 for game in won if not game["player_is_black"]),
        "played": SERVER,
        "game_ids": [game["game_id"] for game in games],
        "duration_seconds": seconds if math.isfinite(seconds) else None,
        "finished": iso(finished),
    }
