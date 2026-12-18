"""Settings that the training, the loop, the dashboard and the host's status writer share, in a
module that imports nothing heavy: the status writer runs on a host every few minutes, and must
not load PyTorch for them."""

from pathlib import Path

TRAINING_SIZES = (5, 7, 9, 11, 13)
DEFAULT_MODELS = Path("../models")
DEFAULT_RECORDS = Path("../selfplay")
DEFAULT_EPOCHS = 10
CUDA = "cuda"
CPU = "cpu"
# the time of a log line, a run's start and the ledger's entries (UTC)
LOG_TIME = "%Y-%m-%dT%H:%M:%SZ"
