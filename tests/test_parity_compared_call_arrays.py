"""Array digest device rule and the entry-file hash cache (WP12c review 2, items 6 and 7).

No JAX import: the array objects are small fakes with the attributes ``_array_digest`` reads.
"""

from __future__ import annotations

import array
import hashlib
import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

import bathos.parity.compared_call as ccm
from bathos.parity.compared_call import compared_call


class _Dev:
    """A device object whose string form is whatever the test says (a JAX device prints this way)."""

    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


class _HostArray(array.array):
    """A host buffer that exposes the dtype, shape and device attributes an array library would."""

    dtype = "<f8"
    shape = (4,)


def _host(device: Any) -> _HostArray:
    arr = _HostArray("d", [1.0, 2.0, 3.0, 4.0])
    arr.device = device
    return arr


class _NoBuffer:
    """An array-like with dtype, shape and device, and no host buffer."""

    dtype = "<f8"
    shape = (4,)

    def __init__(self, device: Any) -> None:
        self.device = device


class _Spy(_HostArray):
    """Fails the test if its buffer is ever requested."""

    def __buffer__(self, flags: int) -> memoryview:  # pragma: no cover - reached only on a regression
        raise AssertionError("the host buffer was touched for a non-CPU device")


def test_device_string_cpu_is_digested() -> None:
    assert ccm._array_digest(_host("cpu")) == ccm._array_digest(_host(None))


def test_cpu_like_device_with_a_host_buffer_is_digested() -> None:
    assert ccm._array_digest(_host(_Dev("TFRT_CPU_0"))) == ccm._array_digest(_host(None))


def test_cpu_like_device_without_a_host_buffer_is_failed_not_host() -> None:
    assert ccm._safe(lambda: ccm._array_digest(_NoBuffer(_Dev("TFRT_CPU_0")))) == f"failed:{ccm.NOT_HOST}"


def test_non_cpu_device_is_refused_without_touching_the_buffer() -> None:
    spy = _Spy("d", [1.0, 2.0, 3.0, 4.0])
    spy.device = "cuda:0"
    with pytest.raises(TypeError, match=ccm.NOT_HOST):
        ccm._array_digest(spy)


def _load_worker(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(f"entry_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_entry_file_is_hashed_once_across_calls_and_a_changed_file_is_rehashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "cached_worker.py"
    path.write_text("def worker(x):\n    return x + 1\n", encoding="utf-8")
    mod = _load_worker(path)
    calls: list[Path] = []
    real_hash = ccm._hash_file

    def counting(p: Path) -> str:
        calls.append(p)
        return real_hash(p)

    monkeypatch.setattr(ccm, "_hash_file", counting)
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(mod.worker, 1)
        cc.call(mod.worker, 2)
    assert len(calls) == 1
    assert cc.records[0]["entry"]["file_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()

    path.write_text("def worker(x):\n    return x + 3\n", encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    with compared_call(side="ours", frameworks=["none"]) as cc2:
        cc2.call(mod.worker, 1)
    assert len(calls) == 2
    assert cc2.records[0]["entry"]["file_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
