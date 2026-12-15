from types import SimpleNamespace

import pytest
from torch.cuda import OutOfMemoryError

from XBrainLab.backend.utils.cuda_errors import is_cuda_oom_error, release_cuda_cache


def test_is_cuda_oom_error_recognizes_typed_and_message_failures():
    assert is_cuda_oom_error(OutOfMemoryError("unrelated detail"))
    assert is_cuda_oom_error(RuntimeError("CUDA out of memory while allocating"))
    assert is_cuda_oom_error(RuntimeError("CUDA out of memory"))
    assert is_cuda_oom_error(RuntimeError("CUBLAS_STATUS_ALLOC_FAILED"))
    assert not is_cuda_oom_error(MemoryError("out of memory"))
    assert not is_cuda_oom_error(RuntimeError("CPU out of memory"))
    assert not is_cuda_oom_error(RuntimeError("CUDA driver is unavailable"))


@pytest.mark.parametrize(
    "mode", ["available", "unavailable", "probe_error", "release_error"]
)
def test_release_cuda_cache_only_attempts_release_after_successful_probe(mode):
    calls: list[str] = []

    def available():
        calls.append("probe")
        if mode == "probe_error":
            raise RuntimeError("probe")
        return mode != "unavailable"

    def release():
        calls.append("release")
        if mode == "release_error":
            raise RuntimeError("release")

    cuda = SimpleNamespace(is_available=available, empty_cache=release)
    release_cuda_cache(SimpleNamespace(cuda=cuda))

    if mode in {"available", "release_error"}:
        assert calls == ["probe", "release"]
    else:
        assert calls == ["probe"]
