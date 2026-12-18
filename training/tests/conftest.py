import json
from collections.abc import Callable
from pathlib import Path

import pytest

from go3d_training.encoding import SCORING_RULE
from go3d_training.export import INITIAL_KOMI
from go3d_training.records import VISITS_RECORD_VERSION

FIXTURE_RESOURCES = Path(__file__).resolve().parents[2] / "engine/src/test/resources"
# The committed record that `TestSelfPlay` checks the JVM writer still writes: it pins the
# record format (docs/self-play-records.md) that training reads.
FIXTURE_RECORDS = FIXTURE_RESOURCES / "selfplay"
# The same game as a version-1 record, which stores policies instead of visits: the JVM no
# longer writes it, training still reads it.
FIXTURE_V1_RECORDS = FIXTURE_RESOURCES / "selfplay-v1"
FIXTURE_SIZE = 5
FIXTURE_GENERATION = 0


def _only_record(records: Path) -> Path:
    [path] = sorted((records / str(FIXTURE_SIZE) / str(FIXTURE_GENERATION)).glob("*.json"))
    return path


@pytest.fixture(autouse=True)
def no_gpu(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test samples the GPU of the machine it runs on: the loop's lines have no load."""
    monkeypatch.setattr("go3d_training.gpu.nvidia_smi", lambda: None)


@pytest.fixture(scope="session")
def fixture_records() -> Path:
    return FIXTURE_RECORDS


@pytest.fixture(scope="session")
def fixture_record_path() -> Path:
    return _only_record(FIXTURE_RECORDS)


@pytest.fixture(scope="session")
def fixture_v1_records() -> Path:
    return FIXTURE_V1_RECORDS


@pytest.fixture(scope="session")
def fixture_v1_record_path() -> Path:
    return _only_record(FIXTURE_V1_RECORDS)


def write_short_record(directory: Path, size: int, generation: int) -> Path:
    """A finished game of `size` played by `generation` in `directory`: a Black stone at
    (1, 1, 1), then two passes, which leaves Black every point."""
    stone = {"position": {"x": 1, "y": 1, "z": 1}, "color": {"color": "@"}}
    passes = [{"pass": True, "color": {"color": color}} for color in ("O", "@")]
    points = size**3
    stone_visits = [[0, 1]]
    pass_visits = [[points, 1]]
    record = {
        "contract_version": VISITS_RECORD_VERSION,
        "size": size,
        "generation": generation,
        "komi": INITIAL_KOMI,
        "scoring_rule": SCORING_RULE,
        "simulations": 1,
        "seed": 1,
        "game": {"size": size, "komi": INITIAL_KOMI, "moves": [stone, *passes], "captures": {}},
        "visits": [stone_visits, pass_visits, pass_visits],
        "winner": "black",
        "score": {"black": points, "white": 0},
    }
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "000000.json"
    path.write_text(json.dumps(record))
    return path


@pytest.fixture(scope="session")
def short_record() -> Callable[[Path, int, int], Path]:
    """`write_short_record`, for the tests of the sizes the fixture record is not of."""
    return write_short_record
