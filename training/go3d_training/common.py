"""Settings that the training, the loop, the dashboard and the host's status writer share, in a
module that imports nothing heavy: the status writer runs on a host every few minutes, and must
not load PyTorch for them."""

from dataclasses import dataclass
from pathlib import Path

TRAINING_SIZES = (5, 7, 9, 11, 13)
DEFAULT_MODELS = Path("../models")
DEFAULT_RECORDS = Path("../selfplay")
DEFAULT_EPOCHS = 10
CUDA = "cuda"
CPU = "cpu"
# the time of a log line, a run's start and the ledger's entries (UTC)
LOG_TIME = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_LEARNING_RATE = 1e-3
# the policy heads of `network.py`
FLAT = "flat"
CONVOLUTIONAL = "convolutional"


@dataclass(frozen=True)
class Recipe:
    """The training settings that a size may have of its own."""

    learning_rate: float = DEFAULT_LEARNING_RATE
    policy_head: str | None = None  # None: the parent's


# With the usual recipe the policy of size 9 was still uniform after 9 generations, and candidate
# 10 was rejected 8 times. On the same games this one learned a policy, and its candidate won 93 of
# 100 games against generation 9 (`bakeoff.py`). It is not tested on the other sizes.
RECIPES = {9: Recipe(learning_rate=1e-4, policy_head=CONVOLUTIONAL)}
