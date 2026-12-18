"""The GPU's load between two lines of the loop's log: a background thread samples `nvidia-smi`
every `SAMPLE_SECONDS`, and each line takes the average of the samples since the line before,
as `gpu <utilization>% <used>/<total> MiB` after its time. No GPU, or no sample since the last
line, gives no field. Light on purpose: `runs` (and so `status`) import it, without torch."""

import re
import subprocess
import threading
from collections.abc import Callable

SAMPLE_SECONDS = 10.0
# a wedged driver must not hold up the sampler for long
TIMEOUT_SECONDS = 10.0
QUERY = (
    "nvidia-smi",
    "--query-gpu=utilization.gpu,memory.used,memory.total",
    "--format=csv,noheader,nounits",
)
# the field as a line has it, which `runs.summarize` strips with the time
FIELD = re.compile(r"gpu \d+% \d+/\d+ MiB")

# utilization in %, memory used and total in MiB
Sample = tuple[int, int, int]


def parse_sample(text: str) -> Sample | None:
    """The first GPU's sample of `nvidia-smi`'s CSV, None if it has none."""
    lines = text.splitlines()
    if not lines:
        return None
    try:
        values = tuple(int(part.strip()) for part in lines[0].split(","))
    except ValueError:
        return None
    return (values[0], values[1], values[2]) if len(values) == 3 else None


def nvidia_smi() -> Sample | None:
    """A sample of the first GPU, None without a GPU or when `nvidia-smi` fails."""
    try:
        done = subprocess.run(
            QUERY, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_sample(done.stdout) if done.returncode == 0 else None


class GpuLoad:
    """The samples since the last `take`, filled by `start`'s thread until `stop`."""

    def __init__(
        self, sample: Callable[[], Sample | None] | None = None, seconds: float = SAMPLE_SECONDS
    ) -> None:
        # looked up when sampling, so that the tests can replace nvidia_smi
        self.sample = sample or (lambda: nvidia_smi())
        self.seconds = seconds
        self.samples: list[Sample] = []
        self.lock = threading.Lock()
        self.stopped = threading.Event()

    def add(self, sample: Sample) -> None:
        with self.lock:
            self.samples.append(sample)

    def take(self) -> str | None:
        """The average of the samples since the last take, as a line's field; None if none."""
        with self.lock:
            samples, self.samples = self.samples, []
        if not samples:
            return None
        load, used, total = (
            round(sum(values) / len(samples)) for values in zip(*samples, strict=True)
        )
        return f"gpu {load}% {used}/{total} MiB"

    def start(self) -> "GpuLoad":
        threading.Thread(target=self._sample, name="gpu-load", daemon=True).start()
        return self

    def stop(self) -> None:
        self.stopped.set()

    def _sample(self) -> None:
        while not self.stopped.is_set():
            sample = self.sample()
            if sample is not None:
                self.add(sample)
            self.stopped.wait(self.seconds)
