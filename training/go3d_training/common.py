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
# the share of the training positions that each epoch trains on
DEFAULT_SAMPLE_SHARE = 0.125
# the policy heads of `network.py`
FLAT = "flat"
CONVOLUTIONAL = "convolutional"


@dataclass(frozen=True)
class Recipe:
    """The training settings that a size may have of its own."""

    learning_rate: float = DEFAULT_LEARNING_RATE
    policy_head: str | None = None  # None: the parent's
    epochs: int = DEFAULT_EPOCHS
    sample_share: float = DEFAULT_SAMPLE_SHARE
    value_weight: float = 1.0  # of the value loss, next to the policy loss


# With the usual recipe the policy of size 9 was still uniform after 9 generations, and candidate
# 10 was rejected 8 times. On the same games this one learned a policy, and its candidate won 93 of
# 100 games against generation 9 (`bakeoff.py`). The positions of a game share one result, which the
# network learns by heart: with a full value loss it stopped before it had learned much from the
# moves. With these epochs, share and weight a 13 won 54 of 100 games against generation 12, and 24
# of 74 without. None of this is tested on the other sizes.
RECIPES = {
    9: Recipe(
        learning_rate=1e-4,
        policy_head=CONVOLUTIONAL,
        epochs=2,
        sample_share=0.75,
        value_weight=0.1,
    )
}
