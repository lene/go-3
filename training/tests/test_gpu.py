import subprocess
import threading

from go3d_training import gpu
from go3d_training.gpu import FIELD, GpuLoad, parse_sample


def test_a_line_gets_the_average_since_the_last_line_and_none_without_a_sample():
    load = GpuLoad(sample=lambda: None)
    assert load.take() is None
    load.add((40, 1000, 15360))
    load.add((61, 3001, 15360))
    assert load.take() == "gpu 50% 2000/15360 MiB"
    assert load.take() is None


def test_the_field_is_what_the_log_parser_strips():
    load = GpuLoad(sample=lambda: None)
    load.add((7, 153, 15360))
    field = load.take()
    assert field is not None
    assert FIELD.fullmatch(field)


def test_a_sample_is_the_first_gpu_of_nvidia_smi():
    assert parse_sample("37, 1234, 15360\n12, 5, 8000\n") == (37, 1234, 15360)
    assert parse_sample("") is None
    assert parse_sample("[N/A], 1234, 15360\n") is None
    assert parse_sample("37, 1234\n") is None


def test_nvidia_smi_that_fails_or_is_missing_gives_no_sample(monkeypatch):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("nvidia-smi")

    def hung(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("nvidia-smi", 10)

    def failed(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 9, stdout="", stderr="no device")

    for run in (missing, hung, failed):
        monkeypatch.setattr(gpu.subprocess, "run", run)
        assert gpu.nvidia_smi() is None


def test_the_sampler_samples_in_the_background_until_stopped():
    sampled = threading.Event()

    def sample():
        sampled.set()
        return (90, 2000, 15360)

    load = GpuLoad(sample=sample, seconds=0.01).start()
    try:
        assert sampled.wait(5)
    finally:
        load.stop()
    assert load.take() == "gpu 90% 2000/15360 MiB"
