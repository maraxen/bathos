"""Subprocess worker executing a single parity unit into an atomic unit directory."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos_parity_runner.adapter import (
    RUNTIME_FILE_NAME,
    ParsedAdapter,
    invoke_adapter,
    parse_adapter_manifest,
)
from bathos_parity_runner.entry_origin import entry_origin
from bathos_parity_runner.npy_writer import (
    atomic_write_bytes,
    canonical_digest_for_value,
    encode_npy,
    encode_npz,
    to_payload,
)
from bathos_parity_runner.runtime_state import NOT_SEEN, not_recorded


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def compute_unit_input_digest(
    *,
    cell_id: str,
    inputs: dict[str, Any],
    knobs: dict[str, Any],
    adapter_sha256: str,
    declaration_sha256: str,
    ref_adapter_sha256: str = "",
    ref_arrays_sha256: str = "",
) -> str:
    """Deterministic SHA-256 over all inputs governing a single cell execution unit."""
    payload = {
        "cell_id": cell_id,
        "inputs": inputs,
        "knobs": knobs,
        "adapter_sha256": adapter_sha256,
        "ref_adapter_sha256": ref_adapter_sha256,
        "declaration_sha256": declaration_sha256,
        "ref_arrays_sha256": ref_arrays_sha256,
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _write_side_arrays(
    side_dir: Path,
    arrays: dict[str, Any],
) -> tuple[dict[str, str], str]:
    """Write individual .npy files + combined outputs.npz; return (per_name_digests, side_digest)."""
    side_dir.mkdir(parents=True, exist_ok=True)
    per_name: dict[str, str] = {}
    for name in sorted(arrays):
        val = arrays[name]
        payload = to_payload(val)
        digest = canonical_digest_for_value(payload)
        per_name[name] = digest
        if hasattr(payload, "raw_bytes"):
            atomic_write_bytes(side_dir / f"{name}.npy", encode_npy(payload))
    atomic_write_bytes(side_dir / "outputs.npz", encode_npz(arrays))

    if len(per_name) == 1:
        side_digest = next(iter(per_name.values()))
    else:
        side_digest = hashlib.sha256(
            json.dumps(per_name, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    return per_name, side_digest


def _recorded_runtime(workdir: Path, declared: Sequence[str]) -> dict[str, Any]:
    """The framework state that the child wrote, or that it is not known."""
    try:
        return dict(json.loads((workdir / RUNTIME_FILE_NAME).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return not_recorded(declared, NOT_SEEN)


def execute_single_unit(spec: dict[str, Any]) -> dict[str, Any]:
    """Execute one cell unit in an isolated temp dir, write stamp, and atomically rename."""
    unit_dir = Path(spec["unit_dir"])
    tmp_dir = Path(spec["tmp_dir"])
    base_dir = Path(spec["base_dir"]) if spec.get("base_dir") else None
    ref_base_dir = Path(spec["ref_base_dir"]) if spec.get("ref_base_dir") else None
    frameworks: dict[str, list[str]] = spec.get("frameworks") or {}
    cell_id = str(spec["cell_id"])
    inputs = dict(spec["inputs"])
    knobs = dict(spec["knobs"])
    ours_adapter: ParsedAdapter = parse_adapter_manifest(
        spec["ours_adapter"], manifest_sha256=str(spec["adapter_sha256"])
    )
    ref_adapter: ParsedAdapter | None = (
        parse_adapter_manifest(
            spec["ref_adapter"], manifest_sha256=str(spec.get("ref_adapter_sha256") or "")
        )
        if spec.get("ref_adapter")
        else None
    )
    ref_preloaded: dict[str, Any] | None = spec.get("ref_arrays")
    determinism_k = max(1, int(spec.get("determinism_k", 2)))
    unit_timeout = float(spec.get("timeout_s") or ours_adapter.timeout_s)

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Persist normalized inputs inside the unit dir.
        atomic_write_bytes(
            tmp_dir / "inputs.json",
            _canonical_json_bytes({"cell_id": cell_id, "inputs": inputs, "knobs": knobs}),
        )

        # Invoke target adapter k times to measure determinism on identical inputs.
        rerun_digests: list[str] = []
        ours_arrays: dict[str, Any] = {}
        ours_per_name: dict[str, str] = {}
        ours_side_digest = ""
        origins: dict[str, Any] = {}
        runtimes: dict[str, Any] = {}
        for run_idx in range(determinism_k):
            run_work = tmp_dir / f"work_ours_{run_idx}"
            run_work.mkdir(parents=True, exist_ok=True)
            arrays = invoke_adapter(
                ours_adapter,
                inputs=inputs,
                knobs=knobs,
                workdir=run_work,
                base_dir=base_dir,
                timeout_s=unit_timeout,
                frameworks=frameworks.get("ours", ()),
            )
            per_name = {k: canonical_digest_for_value(arrays[k]) for k in sorted(arrays)}
            run_digest = (
                next(iter(per_name.values()))
                if len(per_name) == 1
                else hashlib.sha256(_canonical_json_bytes(per_name)).hexdigest()
            )
            rerun_digests.append(run_digest)
            if run_idx == 0:
                ours_arrays = arrays
                ours_per_name = per_name
                ours_side_digest = run_digest
                origins["ours"] = entry_origin(ours_adapter, workdir=run_work, base_dir=base_dir)
                runtimes["ours"] = _recorded_runtime(run_work, frameworks.get("ours", ()))
            shutil.rmtree(run_work, ignore_errors=True)

        _write_side_arrays(tmp_dir / "ours", ours_arrays)

        ref_per_name: dict[str, str] = {}
        ref_side_digest: str | None = None
        if ref_adapter is not None:
            ref_work = tmp_dir / "work_ref_0"
            ref_work.mkdir(parents=True, exist_ok=True)
            ref_out = invoke_adapter(
                ref_adapter,
                inputs=inputs,
                knobs=knobs,
                workdir=ref_work,
                base_dir=ref_base_dir,
                timeout_s=unit_timeout,
                frameworks=frameworks.get("reference", ()),
            )
            origins["reference"] = entry_origin(
                ref_adapter, workdir=ref_work, base_dir=ref_base_dir
            )
            runtimes["reference"] = _recorded_runtime(ref_work, frameworks.get("reference", ()))
            shutil.rmtree(ref_work, ignore_errors=True)
            ref_per_name, ref_side_digest = _write_side_arrays(tmp_dir / "reference", ref_out)
        elif ref_preloaded is not None:
            ref_per_name, ref_side_digest = _write_side_arrays(tmp_dir / "reference", ref_preloaded)

        stamp = {
            "schema_version": 1,
            "unit_id": str(spec["unit_id"]),
            "cell_id": cell_id,
            "input_digest": str(spec["input_digest"]),
            "entry_origin": {side: found for side, found in origins.items() if found},
            "runtime": runtimes,
            "completed_at": datetime.now(UTC).isoformat(),
            "output_digests": {
                "ours": ours_per_name,
                "ours_side": ours_side_digest,
                "reference": ref_per_name,
                "reference_side": ref_side_digest,
                "equal_output_shas": (
                    ref_side_digest is not None and ours_side_digest == ref_side_digest
                ),
            },
            "determinism_check": {
                "k": determinism_k,
                "deterministic": len(set(rerun_digests)) == 1,
                "digests": rerun_digests,
            },
        }
        atomic_write_bytes(tmp_dir / "completion.stamp.json", _canonical_json_bytes(stamp))

        if unit_dir.exists():
            shutil.rmtree(unit_dir)
        unit_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_dir, unit_dir)
        return stamp
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("Usage: python -m bathos_parity_runner._unit_worker <spec.json>\n")
        return 2
    spec_path = Path(args[0])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    execute_single_unit(spec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
