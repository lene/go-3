import json
from collections.abc import Callable
from pathlib import Path

import pytest

from go3d_training.encoding import CONTRACT_VERSION, SCORING_RULE
from go3d_training.export import INITIAL_KOMI

# The committed record that `TestSelfPlay` checks the JVM writer still writes: it pins the
# record format (docs/self-play-records.md) that training reads.
FIXTURE_RECORDS = Path(__file__).resolve().parents[2] / "engine/src/test/resources/selfplay"
FIXTURE_SIZE = 5
FIXTURE_GENERATION = 0


@pytest.fixture(scope="session")
def fixture_records() -> Path:
    return FIXTURE_RECORDS


@pytest.fixture(scope="session")
def fixture_record_path() -> Path:
    [path] = sorted((FIXTURE_RECORDS / str(FIXTURE_SIZE) / str(FIXTURE_GENERATION)).glob("*.json"))
    return path


def write_short_record(directory: Path, size: int, generation: int) -> Path:
    """A finished game of `size` played by `generation` in `directory`: a Black stone at
    (1, 1, 1), then two passes, which leaves Black every point."""
    stone = {"position": {"x": 1, "y": 1, "z": 1}, "color": {"color": "@"}}
    passes = [{"pass": True, "color": {"color": color}} for color in ("O", "@")]
    points = size**3
    stone_policy = [1.0] + [0.0] * points
    pass_policy = [0.0] * points + [1.0]
    record = {
        "contract_version": CONTRACT_VERSION,
        "size": size,
        "generation": generation,
        "komi": INITIAL_KOMI,
        "scoring_rule": SCORING_RULE,
        "simulations": 1,
        "seed": 1,
        "game": {"size": size, "komi": INITIAL_KOMI, "moves": [stone, *passes], "captures": {}},
        "policies": [stone_policy, pass_policy, pass_policy],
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
