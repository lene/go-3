import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_state import FakeS3

from go3d_training import series
from go3d_training.gpu import FIELD
from go3d_training.loop import (
    DEFAULT_PARALLEL,
    INTERRUPTED_EXIT_CODE,
    STOPPED_EXIT_CODE,
    BotSeriesStep,
    Command,
    CycleStep,
    LoopError,
    LoopOptions,
    LoopOutput,
    MatchStep,
    PublishStep,
    RejectionsExceeded,
    SelfPlayStep,
    Step,
    Stopped,
    TrainStep,
    _stopped,
    _stopped_by_term,
    command,
    default_log,
    main,
    next_step,
    option_parser,
    parse_loop_options,
    run_command,
    run_id,
    run_loop,
    run_with_state,
    stamped,
    until_generation,
    with_promotions,
)
from go3d_training.runs import summarize
from go3d_training.state import PROGRESS_FILE
from go3d_training.store import (
    MODEL_FILE_NAME,
    candidate_dir,
    generation_dir,
    match_log_path,
    record_dir,
    rejected_dir,
)
from go3d_training.store import test_log_path as log_of_tests

SIZE = 5
GAMES = 4
# the time in front of each line of the loop's output
# a line's time, and the GPU's load after it on a machine with a GPU (a loop run as a process)
TIMED = re.compile(rf"\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ (?:{FIELD.pattern} )?(.*)")


def untimed(text: str) -> list[str]:
    """The lines of the loop's output without their times; each line must have one."""
    lines = []
    for line in text.splitlines():
        timed = TIMED.fullmatch(line)
        assert timed, f"a line without its time: {line!r}"
        lines.append(timed.group(1))
    return lines


@pytest.fixture
def options(tmp_path) -> LoopOptions:
    """A store with generation 0 and no records, and small batches."""
    models = tmp_path / "models"
    make_model(generation_dir(models, SIZE, 0))
    return LoopOptions(
        size=SIZE,
        promotions=1,
        models=models,
        records=tmp_path / "selfplay",
        repository=tmp_path,
        selfplay_games=GAMES,
        match_games=4,
        threshold=2,
        device="cpu",
    )


def make_model(directory: Path) -> None:
    directory.mkdir(parents=True)
    (directory / MODEL_FILE_NAME).write_text("model")


def add_records(options: LoopOptions, generation: int, count: int) -> None:
    directory = record_dir(options.records, SIZE, generation)
    directory.mkdir(parents=True, exist_ok=True)
    start = len(list(directory.glob("*.json")))
    for number in range(start, start + count):
        (directory / f"{number:06d}.json").write_text("{}")


def reject(options: LoopOptions, generation: int, attempt: int) -> None:
    make_model(rejected_dir(options.models, SIZE, generation, attempt))


class FakeSteps:
    """Does to the store what each step does, and records the steps; the matches promote or
    reject in the order of `outcomes`. With `interrupt_at`, that step is interrupted instead:
    a self-play batch writes half its records first."""

    def __init__(self, options: LoopOptions, outcomes: list[bool], interrupt_at: int = -1):
        self.options = options
        self.outcomes = list(outcomes)
        self.interrupt_at = interrupt_at
        self.steps: list[Step] = []

    def __call__(self, command: Command) -> int:
        step = command.step
        if len(self.steps) == self.interrupt_at:
            if isinstance(step, SelfPlayStep):
                add_records(self.options, step.generation, GAMES // 2)
            raise KeyboardInterrupt
        self.steps.append(step)
        match step:
            case SelfPlayStep(generation=generation):
                directory = record_dir(self.options.records, SIZE, generation)
                written = len(list(directory.glob("*.json"))) if directory.is_dir() else 0
                add_records(self.options, generation, step.seed * GAMES - written)
            case TrainStep(generation=generation):
                make_model(candidate_dir(self.options.models, SIZE, generation))
            case MatchStep(generation=generation, attempt=attempt):
                self.match(generation, attempt, self.outcomes.pop(0))
            case BotSeriesStep(generation=generation, bot=bot):
                line = {"player": generation, "opponent": {"strategy": bot}, "wins": 5, "games": 10}
                with log_of_tests(self.options.models, SIZE).open("a") as file:
                    file.write(json.dumps(line) + "\n")
            case CycleStep(generation=generation, attempt=attempt):
                line = {"player": generation, "attempt": attempt, "wins": 40, "games": 100}
                line["opponent"] = {"generation": generation - 2}
                with log_of_tests(self.options.models, SIZE).open("a") as file:
                    file.write(json.dumps(line) + "\n")
        return 0

    def match(self, generation: int, attempt: int, promoted: bool) -> None:
        models = self.options.models
        log = match_log_path(models, SIZE)
        line = {"generation": generation, "attempt": attempt, "promoted": promoted}
        with log.open("a") as file:
            file.write(json.dumps(line) + "\n")
        target = (
            generation_dir(models, SIZE, generation)
            if promoted
            else rejected_dir(models, SIZE, generation, attempt)
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(candidate_dir(models, SIZE, generation), target)


def test_no_promoted_generation_is_an_error(options, tmp_path):
    empty = LoopOptions(size=SIZE, promotions=1, models=tmp_path / "none")
    with pytest.raises(LoopError, match="export generation 0"):
        next_step(empty)


def test_generation_without_records_plays_the_first_batch(options):
    assert next_step(options) == SelfPlayStep(0, 1)


def test_interrupted_batch_is_played_again_to_finish_it(options):
    add_records(options, 0, GAMES - 1)
    assert next_step(options) == SelfPlayStep(0, 1)


def test_full_batch_trains_the_candidate(options):
    add_records(options, 0, GAMES)
    assert next_step(options) == TrainStep(1)


def test_candidate_plays_its_match(options):
    add_records(options, 0, GAMES)
    make_model(candidate_dir(options.models, SIZE, 1))
    assert next_step(options) == MatchStep(1, 1)


def test_rejection_asks_for_the_next_batch_then_training_then_the_next_attempt(options):
    add_records(options, 0, GAMES)
    reject(options, 1, 1)
    assert next_step(options) == SelfPlayStep(0, 2)
    add_records(options, 0, GAMES)
    assert next_step(options) == TrainStep(1)
    make_model(candidate_dir(options.models, SIZE, 1))
    assert next_step(options) == MatchStep(1, 2)


def test_promoted_generation_plays_its_own_first_batch(options):
    add_records(options, 0, GAMES)
    make_model(generation_dir(options.models, SIZE, 1))
    assert next_step(options) == SelfPlayStep(1, 1)


def test_rejections_of_other_generations_do_not_count(options):
    add_records(options, 0, GAMES)
    reject(options, 2, 1)
    reject(options, 11, 1)
    assert next_step(options) == TrainStep(1)


def test_self_play_command_resumes_its_batch_in_the_repository(options):
    step = SelfPlayStep(0, 2)
    run = command(step, options)
    assert run.cwd == options.repository
    assert run.args[0] == "sbt"
    [arguments] = run.args[1:]
    expected = (
        "engine/runMain go3d.engine.SelfPlay --size 5 --generation 0 --games 4 --seed 2 "
        f"--simulations 200 --parallel 32 --model-store {options.models.resolve()} --device cpu "
        f"--out {options.records.resolve()} --resume"
    )
    assert arguments == expected


def test_parallel_games_default_to_those_of_the_jvm():
    # SelfPlayOptions.DefaultParallel, the measured best: keep them in sync
    assert DEFAULT_PARALLEL == 32
    assert LoopOptions(size=SIZE, promotions=1).parallel == DEFAULT_PARALLEL


def test_parallel_games_of_the_command_line_default_to_those_of_the_jvm():
    # main builds LoopOptions from the parsed arguments, so the parser's default applies
    arguments = option_parser().parse_args(["--size", "5", "--promotions", "1"])
    assert arguments.parallel == DEFAULT_PARALLEL


@pytest.mark.parametrize("size", [7, 9, 11, 13])
def test_loop_runs_on_sizes_7_to_13(size):
    assert option_parser().parse_args(["--size", str(size), "--promotions", "1"]).size == size


@pytest.mark.parametrize("given", [["--promotions", "10"], ["--promotions=10"], ["--prom", "10"]])
def test_the_promotions_of_loop_arguments_are_replaced(given):
    args = with_promotions(["--size", "7", *given, "--bot-series", "--parallel=16"], 4)
    assert args == ("--size", "7", "--bot-series", "--parallel=16", "--promotions", "4")
    assert parse_loop_options(args).promotions == 4


def test_other_sizes_are_refused_naming_the_sizes(capsys):
    with pytest.raises(SystemExit) as exit_info:
        option_parser().parse_args(["--size", "15", "--promotions", "1"])
    assert exit_info.value.code == 2
    assert "5, 7, 9, 11, 13" in capsys.readouterr().err


def test_match_command_has_the_attempt_as_seed_and_resumes_its_games(options):
    run = command(MatchStep(1, 1), options)
    assert run.cwd == options.repository
    expected = (
        "engine/runMain go3d.engine.Match --size 5 --generation 1 --games 4 --threshold 2 "
        f"--seed 1 --simulations 200 --parallel 32 --model-store {options.models.resolve()} "
        "--device cpu --resume"
    )
    assert run.args == ["sbt", expected]


@pytest.mark.parametrize("attempt", [2, 3])
def test_a_match_after_a_rejection_has_twice_the_games_and_the_threshold(options, attempt):
    [arguments] = command(MatchStep(1, attempt), options).args[1:]
    assert f"--games 8 --threshold 4 --seed {attempt} " in arguments


@pytest.mark.parametrize("attempt", [1, 2])
def test_a_match_is_played_at_the_komi_fitted_to_the_last_one(options, attempt):
    first = replace(options, first_match_komi=-3.5)
    [arguments] = command(MatchStep(1, attempt), first).args[1:]
    assert " --komi=-3.5 " in arguments
    margins = {"margins_as_black": [-10] * 20, "margins_as_white": [-15] * 20}
    match_log_path(options.models, SIZE).write_text(json.dumps(margins) + "\n")
    [arguments] = command(MatchStep(1, attempt), first).args[1:]
    assert " --komi=-12.5 " in arguments


@pytest.mark.parametrize("komi", ["2", "125.5", "-125.5", "nan", "inf"])
def test_a_first_match_komi_that_the_engine_refuses_is_refused(komi):
    args = ["--size", "5", "--promotions", "1", f"--first-match-komi={komi}"]
    with pytest.raises(LoopError, match="--first-match-komi must be a half-integer"):
        parse_loop_options(args)


@pytest.mark.parametrize("komi", ['"-3.5; exit"', "2", "true", "[1]", "1e9"])
def test_a_progress_file_with_a_bad_komi_stops_the_loop(options, komi):
    # the state comes from the bucket, and the komi goes into the command line of sbt
    candidate = candidate_dir(options.models, SIZE, 1)
    make_model(candidate)
    (candidate / PROGRESS_FILE).write_text(f'{{"game": 0, "komi": {komi}}}\n')
    with pytest.raises(LoopError, match="no komi of size 5"):
        command(MatchStep(1, 1), options)


def test_a_negative_first_match_komi_is_an_option_value():
    args = ["--size", "5", "--promotions", "1", "--first-match-komi", "-13.5"]
    assert parse_loop_options(args).first_match_komi == -13.5


def test_publish_command_runs_publish_models_on_the_store(options):
    run = command(PublishStep(1, "go3d-models"), options)
    assert run.cwd == options.repository
    expected = (
        f"engine/runMain go3d.engine.PublishModels --model-store {options.models.resolve()} "
        "--bucket go3d-models --size 5"
    )
    assert run.args == ["sbt", expected]


def test_training_command_runs_train_generation(options):
    run = command(TrainStep(1), options)
    assert run.cwd is None
    assert run.args == [
        sys.executable,
        *("-m", "go3d_training.train", "--size", "5", "--generation", "1"),
        *("--models", str(options.models.resolve())),
        *("--records", str(options.records.resolve()), "--device", "cpu"),
    ]


LAUNCHER = "/opt/go3d/go-3/engine/target/universal/stage/bin/go-3d-engine"


@pytest.mark.parametrize(
    ("step", "main_class"),
    [
        (SelfPlayStep(0, 2), "SelfPlay"),
        (MatchStep(1, 3), "Match"),
        (PublishStep(1, "go3d-models"), "PublishModels"),
    ],
)
def test_the_engine_launcher_runs_the_jvm_steps_without_sbt(options, step, main_class):
    launched = LoopOptions(**{**vars(options), "engine": LAUNCHER})
    run = command(step, launched)
    through_sbt = command(step, options)
    assert run.cwd == options.repository
    assert run.args[:4] == [LAUNCHER, "-main", f"go3d.engine.{main_class}", "--"]
    # the same arguments as through sbt
    assert run.args[4:] == through_sbt.args[1].split()[2:]
    assert "sbt" not in run.args


def test_without_the_engine_launcher_the_jvm_steps_run_through_sbt():
    arguments = option_parser().parse_args(["--size", "5", "--promotions", "1"])
    assert arguments.engine is None
    parsed = parse_loop_options(["--size", "5", "--promotions", "1", "--engine", LAUNCHER])
    assert parsed.engine == LAUNCHER


def test_path_with_a_space_is_refused_for_sbt(options, tmp_path):
    spaced = LoopOptions(size=SIZE, promotions=1, models=tmp_path / "my models")
    with pytest.raises(LoopError, match="space"):
        command(MatchStep(1, 1), spaced)


def test_loop_promotes_from_the_kept_records(options):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [True])
    assert run_loop(options, steps) == 1
    assert steps.steps == [TrainStep(1), MatchStep(1, 1)]


def test_rejected_candidate_is_retrained_on_another_batch(options):
    steps = FakeSteps(options, [False, True])
    run_loop(options, steps)
    assert steps.steps == [
        SelfPlayStep(0, 1),
        TrainStep(1),
        MatchStep(1, 1),
        SelfPlayStep(0, 2),
        TrainStep(1),
        MatchStep(1, 2),
    ]
    assert len(list(record_dir(options.records, SIZE, 0).glob("*.json"))) == 2 * GAMES


def test_the_bot_series_plays_after_the_last_promotion_and_only_if_asked_for(options):
    add_records(options, 0, GAMES)
    plain = FakeSteps(options, [True])
    run_loop(options, plain)
    assert not any(isinstance(step, BotSeriesStep) for step in plain.steps)


def test_the_bot_series_plays_every_bot_after_the_promotion(options):
    add_records(options, 0, GAMES)
    asked = LoopOptions(**{**vars(options), "bot_series": True})
    steps = FakeSteps(asked, [True])
    assert run_loop(asked, steps) == 1
    assert steps.steps == [
        TrainStep(1),
        MatchStep(1, 1),
        *(BotSeriesStep(1, bot) for bot in series.BOTS),
    ]


def test_an_interrupted_bot_series_goes_on_with_the_bots_that_are_left(options):
    add_records(options, 0, GAMES)
    asked = LoopOptions(**{**vars(options), "bot_series": True})
    steps = FakeSteps(asked, [True], interrupt_at=3)
    with pytest.raises(KeyboardInterrupt):
        run_loop(asked, steps)
    assert next_step(asked) == BotSeriesStep(1, series.BOTS[1])
    # the rerun is a run of its own, which promotes once more after the series of generation 1
    again = FakeSteps(asked, [True])
    assert run_loop(asked, again) == 2
    left = [BotSeriesStep(1, bot) for bot in series.BOTS[1:]]
    assert again.steps[: len(left)] == left


def test_the_bot_series_step_runs_a_test_match_with_the_series_settings(options):
    asked = LoopOptions(**{**vars(options), "bot_series": True})
    # sbt gets the main class and its options as one argument
    args = " ".join(command(BotSeriesStep(1, "onStarPoints"), asked).args).split()
    assert "go3d.engine.Versus" in args
    assert args[args.index("--opponent") + 1] == "onStarPoints"
    assert args[args.index("--games") + 1] == str(series.GAMES)
    assert args[args.index("--simulations") + 1] == str(series.SIMULATIONS)
    assert BotSeriesStep(1, "onStarPoints").describe() == (
        "bot series of generation 1 against onStarPoints"
    )


def test_loop_goes_on_to_the_next_generation(options):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [True, True])
    two = LoopOptions(**{**vars(options), "promotions": 2})
    assert run_loop(two, steps) == 2
    assert steps.steps == [
        TrainStep(1),
        MatchStep(1, 1),
        SelfPlayStep(1, 1),
        TrainStep(2),
        MatchStep(2, 1),
    ]


def test_the_loop_stops_at_its_target_generation(options):
    make_model(generation_dir(options.models, SIZE, 1))
    make_model(generation_dir(options.models, SIZE, 2))
    add_records(options, 2, GAMES)
    target = LoopOptions(**{**vars(options), "promotions": 5, "until_generation": 3})
    steps = FakeSteps(target, [True])
    assert run_loop(target, steps) == 3
    assert steps.steps == [TrainStep(3), MatchStep(3, 1)]


def test_a_loop_that_starts_at_its_target_plays_nothing_but_a_pending_bot_series(options):
    target = LoopOptions(**{**vars(options), "promotions": 5, "until_generation": 1})
    add_records(options, 0, GAMES)
    run_loop(target, FakeSteps(target, [True]))
    again = FakeSteps(target, [])
    assert run_loop(target, again) == 1
    assert again.steps == []
    asked = LoopOptions(**{**vars(target), "bot_series": True})
    series_left = FakeSteps(asked, [])
    assert run_loop(asked, series_left) == 1
    assert series_left.steps == [BotSeriesStep(1, bot) for bot in series.BOTS]


@pytest.mark.parametrize("given", [[], ["--until-generation", "12"], ["--until-generation=12"]])
def test_the_target_is_added_to_the_loop_arguments(given):
    args = until_generation(["--size", "9", *given, "--promotions", "5"], 15)
    assert args == ("--size", "9", "--promotions", "5", "--until-generation", "15")
    assert parse_loop_options(args).until_generation == 15


def with_bucket(options: LoopOptions, **changes) -> LoopOptions:
    return LoopOptions(**{**vars(options), "bucket": "go3d-models", **changes})


def test_without_a_bucket_nothing_is_published(options):
    assert options.bucket is None
    assert option_parser().parse_args(["--size", "5", "--promotions", "1"]).bucket is None


@pytest.mark.parametrize("bucket", ["s3://go3d-models", "Models", ""])
def test_bucket_that_is_not_a_bucket_name_is_refused_at_the_start(bucket, capsys):
    with pytest.raises(SystemExit) as exit_info:
        option_parser().parse_args(["--size", "5", "--promotions", "1", "--bucket", bucket])
    assert exit_info.value.code == 2
    assert "not the name of an S3 bucket" in capsys.readouterr().err


def test_promotion_with_a_bucket_publishes_the_store(options):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [True, True])
    assert run_loop(with_bucket(options, promotions=2), steps) == 2
    assert steps.steps == [
        TrainStep(1),
        MatchStep(1, 1),
        PublishStep(1, "go3d-models"),
        SelfPlayStep(1, 1),
        TrainStep(2),
        MatchStep(2, 1),
        PublishStep(2, "go3d-models"),
    ]


def test_rejection_with_a_bucket_publishes_only_after_the_promotion(options):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [False, True])
    run_loop(with_bucket(options), steps)
    assert [step for step in steps.steps if isinstance(step, PublishStep)] == [
        PublishStep(1, "go3d-models")
    ]
    assert steps.steps[-2:] == [MatchStep(1, 2), PublishStep(1, "go3d-models")]


def test_failing_publish_stops_the_loop(options):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [True])

    def failing_publish(command: Command) -> int:
        return 1 if isinstance(command.step, PublishStep) else steps(command)

    with pytest.raises(LoopError, match="publish of generation 1 to s3://go3d-models failed"):
        run_loop(with_bucket(options), failing_publish)


def test_main_passes_the_bucket_to_the_loop(options, capsys):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [True])
    extra = ["--match-games", "4", "--threshold", "2", "--bucket", "go3d-models"]
    main(args(options, *extra), steps, FakeS3())
    assert steps.steps[-1] == PublishStep(1, "go3d-models")
    assert "publish of generation 1 to s3://go3d-models took " in capsys.readouterr().out


class SyncedSteps(FakeSteps):
    """FakeSteps that note, in `events`, each step and each sync of the state (`aws`)."""

    def __init__(self, options: LoopOptions, outcomes: list[bool], s3: FakeS3) -> None:
        super().__init__(options, outcomes)
        self.events: list[str] = []
        self.s3 = s3

    def aws(self, arguments, timeout=None) -> str:
        if arguments[:2] == ["s3", "sync"]:
            self.events.append("push" if arguments[-1].startswith("s3://") else "pull")
        return self.s3(arguments, timeout)

    def __call__(self, command: Command) -> int:
        self.events.append(type(command.step).__name__)
        return super().__call__(command)


def test_a_loop_with_a_bucket_pulls_first_and_pushes_after_every_step_and_at_the_end(options):
    s3 = FakeS3()
    s3.objects[f"s3://go3d-models/training/state/{SIZE}/selfplay/0/000000.json"] = "{}"
    steps = SyncedSteps(options, [True], s3)
    extra = ["--match-games", "4", "--threshold", "2", "--bucket", "go3d-models"]
    main(args(options, *extra), steps, steps.aws)
    # the pulled record counts: the batch plays the other GAMES - 1
    assert len(list(record_dir(options.records, SIZE, 0).glob("*.json"))) == GAMES
    # the two match logs, the generations, the records and the store
    pulls, pushes = ["pull"] * 5, ["push"] * 2
    assert steps.events == [
        *pulls,
        *("SelfPlayStep", *pushes, "TrainStep", *pushes, "MatchStep", *pushes),
        *("PublishStep", *pushes, *pushes),
    ]
    state = f"s3://go3d-models/training/state/{SIZE}"
    assert f"{state}/models/1/model.onnx" in s3.objects
    assert f"{state}/selfplay/0/000003.json" in s3.objects
    assert "state: 1 self-play records, 0 interrupted matches" in log_path(options).read_text()


def test_a_loop_on_a_host_that_syncs_the_state_only_publishes(options):
    s3 = FakeS3()
    steps = SyncedSteps(options, [True], s3)
    extra = ["--match-games", "4", "--threshold", "2", "--bucket", "go3d-models"]
    main(args(options, *extra, "--host-syncs-state"), steps, steps.aws)
    assert steps.events == ["SelfPlayStep", "TrainStep", "MatchStep", "PublishStep"]
    assert s3.calls == []


def test_the_engine_launcher_is_taken_as_an_absolute_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    parsed = parse_loop_options(["--size", "5", "--promotions", "1", "--engine", "bin/engine"])
    assert parsed.engine == str(tmp_path / "bin" / "engine")


def test_a_loop_whose_state_cannot_be_pulled_ends_before_its_first_step(options, capsys):
    s3 = FakeS3()
    s3.failing.add("list-objects-v2")
    steps = FakeSteps(options, [True])
    with pytest.raises(SystemExit) as exit_info:
        main(args(options, "--bucket", "go3d-models"), steps, s3)
    assert exit_info.value.code == 1
    assert steps.steps == []
    assert (
        "the state cannot be pulled: aws s3api list-objects-v2: AccessDenied"
        in capsys.readouterr().err
    )
    assert not [call for call in s3.calls if "--delete" in call]


def test_a_stopped_loop_with_a_bucket_pushes_its_state(options):
    s3 = FakeS3()
    first = FakeSteps(options, [True], interrupt_at=0)
    with pytest.raises(KeyboardInterrupt):
        run_with_state(with_bucket(options), first, LoopOutput(), s3)
    # half the batch reached the state
    state = f"s3://go3d-models/training/state/{SIZE}/selfplay/0/"
    assert len([uri for uri in s3.objects if uri.startswith(state)]) == GAMES // 2


def test_every_line_has_the_time_in_front():
    at = datetime(2026, 12, 18, 17, 0, 0, tzinfo=UTC)
    expected = "2026-12-18T17:00:00Z promotion-loop: x\n2026-12-18T17:00:00Z y"
    assert stamped("promotion-loop: x\ny", at) == expected
    assert stamped("", at) == ""


def test_every_line_has_the_gpu_load_since_the_last_line_after_its_time():
    at = datetime(2026, 12, 18, 17, 0, 0, tzinfo=UTC)
    loads = iter(["gpu 43% 153/15360 MiB", None])
    stream = io.StringIO()
    output = LoopOutput(clock=lambda: at, gpu=lambda: next(loads))
    output.write("promotion-loop: x\n", stream)
    output.write("40 of 200 games played\n", stream)
    assert stream.getvalue() == (
        "2026-12-18T17:00:00Z gpu 43% 153/15360 MiB promotion-loop: x\n"
        "2026-12-18T17:00:00Z 40 of 200 games played\n"
    )


def test_rejections_in_a_row_stop_the_loop_with_the_last_match(options):
    add_records(options, 0, GAMES)
    steps = FakeSteps(options, [False, False])
    twice = LoopOptions(**{**vars(options), "max_rejections": 2})
    with pytest.raises(RejectionsExceeded) as error:
        run_loop(twice, steps)
    assert "candidate 1 was rejected 2 times in a row" in str(error.value)
    assert '"attempt": 2' in str(error.value)
    assert steps.steps[-1] == MatchStep(1, 2)


def test_the_rejections_of_an_earlier_run_count_towards_the_limit(options):
    add_records(options, 0, GAMES)
    reject(options, 1, 1)
    reject(options, 1, 2)
    steps = FakeSteps(options, [False, False])
    thrice = LoopOptions(**{**vars(options), "max_rejections": 3})
    with pytest.raises(RejectionsExceeded) as error:
        run_loop(thrice, steps)
    assert "candidate 1 was rejected 3 times in a row" in str(error.value)
    assert [s for s in steps.steps if isinstance(s, MatchStep)] == [MatchStep(1, 3)]


def test_a_run_started_past_the_limit_plays_one_attempt(options):
    add_records(options, 0, GAMES)
    for attempt in (1, 2, 3):
        reject(options, 1, attempt)
    steps = FakeSteps(options, [False, False])
    twice = LoopOptions(**{**vars(options), "max_rejections": 2})
    with pytest.raises(RejectionsExceeded, match="rejected 4 times in a row"):
        run_loop(twice, steps)
    assert [s for s in steps.steps if isinstance(s, MatchStep)] == [MatchStep(1, 4)]


def test_failing_step_stops_the_loop(options):
    add_records(options, 0, GAMES)
    ran: list[Step] = []

    def failing(command: Command) -> int:
        ran.append(command.step)
        return 2

    with pytest.raises(LoopError, match="training of candidate 1 failed with exit code 2"):
        run_loop(options, failing)
    assert ran == [TrainStep(1)]


def test_step_that_changes_nothing_stops_the_loop(options):
    with pytest.raises(LoopError, match="without changing the store"):
        run_loop(options, lambda command: 0)


def test_match_line_of_an_earlier_attempt_is_not_this_match(options):
    add_records(options, 0, GAMES)
    reject(options, 1, 1)
    add_records(options, 0, GAMES)
    log = match_log_path(options.models, SIZE)
    log.write_text(json.dumps({"generation": 1, "attempt": 1, "promoted": False}) + "\n")
    make_model(candidate_dir(options.models, SIZE, 1))

    def unlogged(command: Command) -> int:
        os.rename(candidate_dir(options.models, SIZE, 1), rejected_dir(options.models, SIZE, 1, 2))
        return 0

    with pytest.raises(LoopError, match="match of candidate 1, attempt 2 left no line"):
        run_loop(options, unlogged)


def test_generation_directory_without_a_model_counts_as_promoted(options):
    # as for the JVM's Match: a partial 5/1/ is not matched again
    add_records(options, 0, GAMES)
    generation_dir(options.models, SIZE, 1).mkdir()
    assert next_step(options) == SelfPlayStep(1, 1)


def test_missing_sbt_stops_the_loop_naming_the_step(options):
    add_records(options, 0, GAMES)
    make_model(candidate_dir(options.models, SIZE, 1))
    missing = LoopOptions(**{**vars(options), "sbt": str(options.repository / "no-sbt")})
    with pytest.raises(LoopError, match="match of candidate 1, attempt 1 could not start"):
        run_loop(missing)


def test_sbt_command_may_have_arguments(options):
    client = LoopOptions(**{**vars(options), "sbt": "sbt --client"})
    run = command(MatchStep(1, 1), client)
    assert run.args[:2] == ["sbt", "--client"]
    assert run.args[2].startswith("engine/runMain go3d.engine.Match ")


def test_match_that_logs_nothing_stops_the_loop(options):
    add_records(options, 0, GAMES)
    make_model(candidate_dir(options.models, SIZE, 1))

    def unlogged(command: Command) -> int:
        os.rename(candidate_dir(options.models, SIZE, 1), generation_dir(options.models, SIZE, 1))
        return 0

    with pytest.raises(LoopError, match="left no line"):
        run_loop(options, unlogged)


UNINTERRUPTED = [
    SelfPlayStep(0, 1),
    TrainStep(1),
    MatchStep(1, 1),
    SelfPlayStep(0, 2),
    TrainStep(1),
    MatchStep(1, 2),
]


@pytest.mark.parametrize("interrupted", range(len(UNINTERRUPTED)))
def test_rerun_after_an_interruption_repeats_and_skips_no_step(options, interrupted):
    first = FakeSteps(options, [False, True], interrupt_at=interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_loop(options, first)
    second = FakeSteps(options, first.outcomes)
    run_loop(options, second)
    assert second.steps[0] == UNINTERRUPTED[interrupted]
    assert first.steps + second.steps == UNINTERRUPTED


def test_rerun_after_training_starts_with_the_match(options):
    add_records(options, 0, GAMES)
    make_model(candidate_dir(options.models, SIZE, 1))
    steps = FakeSteps(options, [True])
    run_loop(options, steps)
    assert steps.steps == [MatchStep(1, 1)]


def log_path(options: LoopOptions) -> Path:
    return options.repository / "runs" / "run.log"


def args(options: LoopOptions, *extra: str) -> list[str]:
    stores = ["--models", str(options.models), "--records", str(options.records)]
    log = ["--log", str(log_path(options))]
    games = ["--selfplay-games", str(GAMES)]
    return ["--size", "5", "--promotions", "1", *stores, *games, *log, *extra]


def test_main_reports_the_latest_generation(options, capsys):
    add_records(options, 0, GAMES)
    main(args(options, "--match-games", "4", "--threshold", "2"), FakeSteps(options, [True]))
    out = capsys.readouterr().out
    assert "training of candidate 1 took " in out
    assert "promotion-loop: 1 promoted, generation 1 is the latest" in out


def test_main_exits_with_1_on_a_loop_error(options, capsys):
    add_records(options, 0, GAMES)
    with pytest.raises(SystemExit) as exit_info:
        main(args(options, "--match-games", "4", "--threshold", "2"), lambda command: 3)
    assert exit_info.value.code == 1
    assert "failed with exit code 3" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [["--match-games", "5", "--threshold", "2"], ["--match-games", "4", "--threshold", "4"]],
)
def test_main_refuses_a_match_that_cannot_be_played(options, extra):
    with pytest.raises(SystemExit) as exit_info:
        main(args(options, *extra), lambda command: 0)
    assert exit_info.value.code == 2


def test_training_module_runs_as_the_loop_starts_it():
    result = subprocess.run(
        [sys.executable, "-m", "go3d_training.train", "--help"], capture_output=True, text=True
    )
    assert result.returncode == 0
    assert "train-generation" in result.stdout


# the run log


def test_run_id_is_the_start_time_size_and_commit():
    started = datetime(2026, 12, 14, 9, 5, 0, tzinfo=UTC)
    assert run_id(started, 9, "be4b25e") == "20261214T090500Z-9-be4b25e"
    assert default_log(Path("../runs"), started, 5) == Path("../runs/20261214T090500Z-5-local.log")


def test_main_writes_its_lines_to_the_run_log_as_well(options, capsys):
    add_records(options, 0, GAMES)
    main(args(options, "--match-games", "4", "--threshold", "2"), FakeSteps(options, [True]))
    out = capsys.readouterr().out
    log = log_path(options).read_text()
    assert log == out
    first, *_, last = untimed(log)
    assert first.startswith(f"promotion-loop: pid {os.getpid()} started at ")
    assert first.endswith(": " + " ".join(args(options, "--match-games", "4", "--threshold", "2")))
    assert "promotion-loop: training of candidate 1 took " in log
    assert last == "promotion-loop: 1 promoted, generation 1 is the latest"
    assert untimed(log)


def test_main_writes_its_error_to_the_run_log(options, capsys):
    add_records(options, 0, GAMES)
    with pytest.raises(SystemExit):
        main(args(options, "--match-games", "4", "--threshold", "2"), lambda command: 3)
    assert "failed with exit code 3" in capsys.readouterr().err
    assert untimed(log_path(options).read_text())[-1].startswith("promotion-loop: error: ")


def test_main_ends_after_the_rejections_with_its_own_line(options, capsys):
    add_records(options, 0, GAMES)
    with pytest.raises(SystemExit) as exit_info:
        main(
            args(options, "--match-games", "4", "--threshold", "2", "--max-rejections", "2"),
            FakeSteps(options, [False, False]),
        )
    assert exit_info.value.code == 1
    last = untimed(log_path(options).read_text())[-1]
    assert last.startswith(
        "promotion-loop: exceeded rejections: candidate 1 was rejected 2 times in a row, "
    )
    assert summarize(log_path(options).read_text()).loop_end == "exceeded rejections"


class LosingSteps(FakeSteps):
    """Steps whose candidates all lose, with the metrics and match lines that a stall is seen by,
    and whose self-play games have an opening."""

    def __call__(self, command: Command) -> int:
        code = super().__call__(command)
        step = command.step
        if isinstance(step, MatchStep):
            metrics = {"learning_rate": 1e-3}
            directory = rejected_dir(self.options.models, SIZE, step.generation, step.attempt)
            (directory / "training.json").write_text(json.dumps(metrics))
            log = match_log_path(self.options.models, SIZE)
            *others, last = log.read_text().splitlines()
            line = {**json.loads(last), "candidate_wins": 45, "games": 100, "threshold": 55}
            log.write_text("\n".join([*others, json.dumps(line)]) + "\n")
        for path in record_dir(self.options.records, SIZE, 1).glob("*.json"):
            path.write_text(json.dumps({"game": {"moves": [{"color": {"color": "@"}}]}}))
        return code


def test_a_stall_ends_the_loop_with_the_diagnosis_after_the_match_against_the_grandparent(
    options, capsys
):
    make_model(generation_dir(options.models, SIZE, 1))
    steps = LosingSteps(options, [False] * 4)
    # the limit of rejections is reached at the same time: the stall tells more
    arguments = args(options, "--match-games", "4", "--threshold", "2", "--max-rejections", "3")
    with pytest.raises(SystemExit) as exit_info:
        main(arguments, steps)
    assert exit_info.value.code == 1
    assert steps.steps[-2:] == [MatchStep(2, 3), CycleStep(2, 1)]
    last = untimed(log_path(options).read_text())[-1]
    assert last.startswith("promotion-loop: stalled: candidate 2 won 135 of 300 games")
    assert "won 40 of 100 games against generation 0" in last
    summary = summarize(log_path(options).read_text())
    assert (summary.loop_end, summary.end_line) == ("stalled", last)
    assert summary.stage == "test match of candidate 2-1 against generation 0"
    # a run after the stall plays one attempt and no further match against the grandparent
    with pytest.raises(SystemExit):
        main(arguments, steps)
    assert steps.steps[-3:] == [SelfPlayStep(1, 4), TrainStep(2), MatchStep(2, 4)]


def test_an_interrupted_loop_plays_the_match_against_the_grandparent_when_it_goes_on(options):
    make_model(generation_dir(options.models, SIZE, 1))
    steps = LosingSteps(options, [False] * 3, interrupt_at=9)
    with pytest.raises(KeyboardInterrupt):
        run_loop(options, steps)
    assert steps.steps[-1] == MatchStep(2, 3)
    assert next_step(options) == CycleStep(2, 1)


def test_the_match_against_the_grandparent_is_a_test_match_of_the_candidate(options):
    [arguments] = command(CycleStep(10, 7), options).args[1:]
    assert arguments == (
        "engine/runMain go3d.engine.Versus --size 5 --generation 10 --attempt 7 --opponent 8 "
        f"--games 100 --simulations 200 --parallel 32 --model-store {options.models.resolve()} "
        "--device cpu"
    )


def test_run_log_defaults_to_the_runs_directory_of_the_repository(options, monkeypatch):
    training = options.repository / "training"
    training.mkdir()
    monkeypatch.chdir(training)
    add_records(options, 0, GAMES)
    stores = ["--models", str(options.models), "--records", str(options.records)]
    extra = ["--selfplay-games", str(GAMES), "--match-games", "4", "--threshold", "2"]
    main(["--size", "5", "--promotions", "1", *stores, *extra], FakeSteps(options, [True]))
    [log] = (options.repository / "runs").iterdir()
    assert log.name.endswith("-5-local.log")
    assert "1 promoted" in log.read_text()


def test_a_step_writes_its_output_to_the_run_log_and_stdout(tmp_path, capsys):
    script = "import sys; print('to stdout'); print('to stderr', file=sys.stderr)"
    step = Command(TrainStep(1), [sys.executable, "-c", script], None)
    with (tmp_path / "run.log").open("a") as log:
        assert run_command(step, LoopOutput(log)) == 0
    text = (tmp_path / "run.log").read_text()
    assert "to stdout\n" in text
    assert "to stderr\n" in text
    assert capsys.readouterr().out == text


def test_a_step_writes_unbuffered_into_the_run_log(tmp_path):
    script = "import os; print(os.environ.get('PYTHONUNBUFFERED'))"
    step = Command(TrainStep(1), [sys.executable, "-c", script], None)
    with (tmp_path / "run.log").open("a") as log:
        assert run_command(step, LoopOutput(log)) == 0
    assert untimed((tmp_path / "run.log").read_text()) == ["1"]


def test_a_failing_step_returns_its_exit_code_through_the_run_log(tmp_path):
    step = Command(TrainStep(1), [sys.executable, "-c", "raise SystemExit(4)"], None)
    with (tmp_path / "run.log").open("a") as log:
        assert run_command(step, LoopOutput(log)) == 4


def test_output_to_the_run_log_goes_there_once(tmp_path, monkeypatch):
    path = tmp_path / "run.log"
    with path.open("a") as stdout, path.open("a") as log:
        monkeypatch.setattr(sys, "stdout", stdout)
        output = LoopOutput(log, lambda: datetime(2026, 12, 18, 17, 0, 0, tzinfo=UTC))
        output.line("once")
    assert path.read_text() == "2026-12-18T17:00:00Z once\n"


def test_loop_options_are_parsed_without_exiting():
    assert parse_loop_options(["--size", "7", "--promotions", "2"]).promotions == 2
    with pytest.raises(LoopError, match="required"):
        parse_loop_options(["--size", "7"])
    with pytest.raises(LoopError, match="must be even"):
        parse_loop_options(["--size", "7", "--promotions", "1", "--match-games", "3"])


# the sbt of a step that prints its pid and sleeps
SLEEP = 'import os,time; print("step", os.getpid(), flush=True); time.sleep(60)'
SLEEPER = f"{sys.executable} -c '{SLEEP}'"


def start_sleeping_loop(options: LoopOptions, **popen) -> tuple[subprocess.Popen[bytes], int]:
    """The loop in a process of its own, with a step that sleeps; and the step's pid."""
    process = subprocess.Popen(
        [sys.executable, "-m", "go3d_training.loop", *args(options), "--sbt", SLEEPER],
        stdout=subprocess.DEVNULL,
        **popen,
    )
    log = log_path(options)
    started = time.monotonic()
    # the GPU's load may stand between the time and the text of a line
    step = re.compile(rf"Z (?:{FIELD.pattern} )?step \d+\n")
    while not (log.is_file() and step.search(log.read_text())):
        assert time.monotonic() - started < 60, "the step did not start"
        time.sleep(0.1)
    lines = untimed(log.read_text())
    [pid] = [line.split()[1] for line in lines if line.startswith("step ")]
    return process, int(pid)


def ended(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_term_to_the_process_group_stops_the_step_and_the_loop_with_a_last_line(options):
    process, step = start_sleeping_loop(options, start_new_session=True)
    os.killpg(process.pid, signal.SIGTERM)
    assert process.wait(timeout=30) == STOPPED_EXIT_CODE
    lines = untimed(log_path(options).read_text())
    assert lines[-1] == "promotion-loop: stopped by TERM: the next run goes on from here"
    assert "promotion-loop: self-play of generation 0, batch 1: " in "\n".join(lines)
    assert ended(step)


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_term_to_the_loop_alone_stops_its_step(options):
    process, step = start_sleeping_loop(options)
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=30) == STOPPED_EXIT_CODE
    assert ended(step)


@pytest.mark.skipif(os.name != "posix", reason="signals")
def test_a_second_term_while_stopping_is_ignored():
    # after the first TERM, the loop ignores TERM until the context restores the handler
    with _stopped_by_term():
        with pytest.raises(Stopped):
            _stopped(signal.SIGTERM, None)
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN


@pytest.mark.skipif(os.name != "posix", reason="signals")
def test_ctrl_c_stops_the_step_and_the_loop_with_a_last_line(options):
    process, step = start_sleeping_loop(options)
    process.send_signal(signal.SIGINT)
    assert process.wait(timeout=30) == INTERRUPTED_EXIT_CODE
    lines = untimed(log_path(options).read_text())
    assert lines[-1] == "promotion-loop: stopped by Ctrl-C: the next run goes on from here"
    assert ended(step)
