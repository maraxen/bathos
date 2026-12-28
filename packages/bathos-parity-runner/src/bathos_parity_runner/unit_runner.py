"""Preemption-safe per-cell unit execution and digest-verified resume coordinator."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cisternal_core.compare.protocol import (
    canonical_array_digest_from_npy,
    decode_string_npz_payload,
)

from bathos_parity_runner._unit_worker import compute_unit_input_digest
from bathos_parity_runner.adapter import AdapterExecutionError, ParsedAdapter
from bathos_parity_runner.npy_writer import canonical_digest_for_value


@dataclass(frozen=True)
class UnitOutcome:
    """Result metadata from executing or resuming one cell unit."""

    unit_id: str
    cell_id: str
    unit_dir: Path
    reused: bool
    reused_from: str | None
    stamp: dict[str, Any]


def _verify_side_on_disk(side_dir: Path, expected: dict[str, str]) -> bool:
    if not expected:
        return True
    if not side_dir.is_dir():
        return False
    npz_file = side_dir / "outputs.npz"
    if not npz_file.is_file():
        return False

    loose_actual: dict[str, str] = {}
    npz_actual: dict[str, str] = {}
    string_keys: set[str] = set()
    try:
        for npy_file in sorted(side_dir.glob("*.npy")):
            loose_actual[npy_file.stem] = canonical_array_digest_from_npy(npy_file.read_bytes())

        npz_bytes = npz_file.read_bytes()
        with zipfile.ZipFile(io.BytesIO(npz_bytes), "r") as zf:
            names = zf.namelist()
            offsets_bases = {m[: -len(".offsets.npy")] for m in names if m.endswith(".offsets.npy")}
            for base in sorted(offsets_bases):
                off_k = f"{base}.offsets.npy"
                utf_k = f"{base}.utf8.npy"
                if utf_k not in names:
                    return False
                mini = io.BytesIO()
                with zipfile.ZipFile(mini, "w", compression=zipfile.ZIP_STORED) as mz:
                    mz.writestr(off_k, zf.read(off_k))
                    mz.writestr(utf_k, zf.read(utf_k))
                arr = decode_string_npz_payload(mini.getvalue(), name=base)
                npz_actual[base] = canonical_digest_for_value(arr)
                string_keys.add(base)
            for m in names:
                if m.endswith((".offsets.npy", ".utf8.npy")):
                    continue
                if m.endswith(".npy"):
                    stem = m[:-4]
                    npz_actual[stem] = canonical_array_digest_from_npy(zf.read(m))
    except (ValueError, KeyError, OSError, zipfile.BadZipFile):
        return False

    if npz_actual != expected:
        return False
    numeric_expected = {k: v for k, v in expected.items() if k not in string_keys}
    return loose_actual == numeric_expected


def _verify_completed_unit(unit_dir: Path, expected_input_digest: str) -> dict[str, Any] | None:
    stamp_path = unit_dir / "completion.stamp.json"
    inputs_path = unit_dir / "inputs.json"
    if not stamp_path.is_file() or not inputs_path.is_file():
        return None
    try:
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stamp, dict):
        return None
    if stamp.get("input_digest") != expected_input_digest:
        return None
    out_digests = stamp.get("output_digests")
    if not isinstance(out_digests, dict):
        return None
    ours_expected = out_digests.get("ours")
    if not isinstance(ours_expected, dict) or not _verify_side_on_disk(
        unit_dir / "ours", ours_expected
    ):
        return None
    ref_expected = out_digests.get("reference")
    if (
        isinstance(ref_expected, dict)
        and ref_expected
        and not _verify_side_on_disk(unit_dir / "reference", ref_expected)
    ):
        return None
    return stamp


def cleanup_abandoned_temp_dirs(units_root: Path) -> list[str]:
    """Discard any unfinished per-unit temporary directories from interrupted runs."""
    removed: list[str] = []
    if not units_root.is_dir():
        return removed
    for entry in sorted(units_root.iterdir()):
        if entry.is_dir() and entry.name.startswith(".tmp_"):
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


def run_cell_unit(
    *,
    units_root: Path,
    unit_id: str,
    cell_id: str,
    inputs: dict[str, Any],
    knobs: dict[str, Any],
    ours_adapter: ParsedAdapter,
    declaration_sha256: str,
    ref_adapter: ParsedAdapter | None = None,
    ref_arrays: dict[str, Any] | None = None,
    base_dir: Path | None = None,
    ref_base_dir: Path | None = None,
    frameworks: Mapping[str, Sequence[str]] | None = None,
    determinism_k: int = 2,
    timeout_s: float | None = None,
    resume: bool = False,
) -> UnitOutcome:
    """Execute one unit in its own subprocess, or resume if stamp + digests verify."""
    units_root.mkdir(parents=True, exist_ok=True)
    unit_dir = units_root / unit_id
    ref_arrays_sha256 = ""
    if ref_arrays:
        per_name = {k: canonical_digest_for_value(ref_arrays[k]) for k in sorted(ref_arrays)}
        ref_arrays_sha256 = hashlib.sha256(
            json.dumps(per_name, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    input_digest = compute_unit_input_digest(
        cell_id=cell_id,
        inputs=inputs,
        knobs=knobs,
        adapter_sha256=ours_adapter.manifest_sha256,
        ref_adapter_sha256=ref_adapter.manifest_sha256 if ref_adapter is not None else "",
        declaration_sha256=declaration_sha256,
        ref_arrays_sha256=ref_arrays_sha256,
    )

    if resume and unit_dir.is_dir():
        verified_stamp = _verify_completed_unit(unit_dir, input_digest)
        if verified_stamp is not None:
            return UnitOutcome(
                unit_id=unit_id,
                cell_id=cell_id,
                unit_dir=unit_dir,
                reused=True,
                reused_from=str(unit_dir),
                stamp=verified_stamp,
            )
        shutil.rmtree(unit_dir, ignore_errors=True)

    tmp_dir = units_root / f".tmp_{unit_id}_{os.getpid()}"
    spec_path = units_root / f".spec_{unit_id}_{os.getpid()}.json"
    eff_timeout = float(timeout_s if timeout_s is not None else ours_adapter.timeout_s)
    process_timeout = max(eff_timeout * max(1, determinism_k) + 15.0, eff_timeout + 15.0)
    spec = {
        "unit_id": unit_id,
        "cell_id": cell_id,
        "unit_dir": str(unit_dir),
        "tmp_dir": str(tmp_dir),
        "base_dir": str(base_dir) if base_dir is not None else None,
        "ref_base_dir": str(ref_base_dir) if ref_base_dir is not None else None,
        "frameworks": {side: list(names) for side, names in (frameworks or {}).items()},
        "inputs": inputs,
        "knobs": knobs,
        "ours_adapter": ours_adapter.raw,
        "adapter_sha256": ours_adapter.manifest_sha256,
        "ref_adapter": ref_adapter.raw if ref_adapter is not None else None,
        "ref_adapter_sha256": ref_adapter.manifest_sha256 if ref_adapter is not None else "",
        "ref_arrays": ref_arrays,
        "declaration_sha256": declaration_sha256,
        "input_digest": input_digest,
        "determinism_k": determinism_k,
        "timeout_s": eff_timeout,
    }
    spec_path.write_text(json.dumps(spec, sort_keys=True), encoding="utf-8")

    env = dict(os.environ)
    pkg_src = str(Path(__file__).resolve().parents[1])
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pkg_src}{os.pathsep}{existing_pp}" if existing_pp else pkg_src

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "bathos_parity_runner._unit_worker", str(spec_path)],
            capture_output=True,
            text=True,
            timeout=process_timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise AdapterExecutionError(
            f"Unit {unit_id!r} (cell {cell_id!r}) timed out after {process_timeout:.1f}s"
        ) from exc
    finally:
        spec_path.unlink(missing_ok=True)

    if proc.returncode != 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise AdapterExecutionError(
            f"Unit {unit_id!r} (cell {cell_id!r}) failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )

    stamp = json.loads((unit_dir / "completion.stamp.json").read_text(encoding="utf-8"))
    return UnitOutcome(
        unit_id=unit_id,
        cell_id=cell_id,
        unit_dir=unit_dir,
        reused=False,
        reused_from=None,
        stamp=stamp,
    )


def digest_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
