"""Standalone parity runner orchestrator and cisternal-core unit-pack bundle builder."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cisternal_core.pack import pack_unit, verify_unit_pack, write_unit_record

from bathos_parity_runner import __version__ as RUNNER_VERSION
from bathos_parity_runner.adapter import (
    ParsedAdapter,
    capture_foreign_env,
    load_adapter_manifest,
    parse_adapter_manifest,
    resolve_target_executable_sha256,
    target_in_folder,
)
from bathos_parity_runner.degradation import (
    RunnerPolicyError,
    build_establish_statement,
    enforce_use_restriction,
    find_unexposed_knobs,
    validate_stochastic_uses,
)
from bathos_parity_runner.npy_writer import (
    atomic_write_bytes,
    canonical_digest_for_value,
    encode_npz,
    to_payload,
)
from bathos_parity_runner.preview import compute_local_preview
from bathos_parity_runner.runtime_state import (
    FRAMEWORKS,
    OLDER_UNIT,
    is_complete,
    not_recorded,
    problems,
)
from bathos_parity_runner.schema_validator import (
    SchemaValidationResult,
    validate_cell_evidence_schema,
    validate_declaration_schema,
)
from bathos_parity_runner.unit_runner import (
    UnitOutcome,
    cleanup_abandoned_temp_dirs,
    digest_file,
    run_cell_unit,
)


class PlatformUnsupportedError(RuntimeError):
    """Raised when parity-run is invoked on a non-Unix/non-POSIX operating system."""


class DeclarationValidationError(ValueError):
    """Raised when the declaration fails schema validation before bundle execution."""


def require_unix_platform(
    *,
    os_name: str | None = None,
    platform_name: str | None = None,
) -> None:
    """Refuse execution on non-Unix platforms (Windows, etc.)."""
    cur_os = os.name if os_name is None else os_name
    cur_plat = sys.platform if platform_name is None else platform_name
    if cur_os != "posix" or cur_plat.startswith(("win", "cygwin")):
        raise PlatformUnsupportedError(
            f"bathos-parity-runner is Unix-only (POSIX atomic rename / flock / signals required); "
            f"refused on os.name={cur_os!r}, sys.platform={cur_plat!r}"
        )


def _canonical_json_str(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_json_bytes(obj: Any) -> bytes:
    return _canonical_json_str(obj).encode("utf-8")


def canonical_declaration_sha256(declaration: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_bytes(declaration)).hexdigest()


def load_declaration_file(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    raw_text = p.read_text(encoding="utf-8")
    data = tomllib.loads(raw_text) if p.suffix == ".toml" else json.loads(raw_text)
    if not isinstance(data, dict):
        raise DeclarationValidationError("Declaration root must be a JSON object / TOML table")
    return data


def load_judgements_jsonl(
    path: Path | str | None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], str]:
    """Load judgements.jsonl lines and return ``(records, by_id, raw_text)``."""
    if path is None:
        return [], {}, ""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"judgements.jsonl not found at {p}")
    raw_text = p.read_text(encoding="utf-8")
    records: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            raise ValueError(f"judgements.jsonl line {line_no} must be a JSON object")
        jid = obj.get("id")
        if isinstance(jid, str) and jid:
            by_id[jid] = obj
        records.append(obj)
    normalized_text = "".join(_canonical_json_str(rec) + "\n" for rec in records)
    return records, by_id, normalized_text


def _slug_unit_id(cell_id: str, idx: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", cell_id).strip("._-") or "cell"
    h = hashlib.sha256(cell_id.encode("utf-8")).hexdigest()[:8]
    return f"u{idx:03d}_{safe[:40]}_{h}"


def _cell_id_for_plan_cell(cell: Mapping[str, Any], idx: int) -> str:
    if all(
        k in cell
        for k in ("component_id", "use_id", "knob_setting", "axis_value", "data_tier", "pairing")
    ):
        payload = "|".join(
            [
                str(cell["component_id"]),
                str(cell["use_id"]),
                _canonical_json_str(cell["knob_setting"]),
                _canonical_json_str(cell["axis_value"]),
                str(cell["data_tier"]),
                str(cell["pairing"]),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    explicit = cell.get("cell_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return f"cell_{idx}"


def _resolve_cell_inputs(
    cell: Mapping[str, Any],
    inputs_map: Mapping[str, Any] | None,
    *,
    cell_id: str,
) -> dict[str, Any]:
    axis_val = cell.get("axis_value")
    axis_str = str(
        axis_val.get("input") if isinstance(axis_val, Mapping) and "input" in axis_val else ""
    )
    input_id = str(cell.get("input_id") or cell.get("input_slice") or axis_str or "")
    if isinstance(cell.get("inputs"), Mapping):
        base = dict(cell["inputs"])
    elif inputs_map is not None:
        if cell_id in inputs_map and isinstance(inputs_map[cell_id], Mapping):
            base = dict(inputs_map[cell_id])
        elif input_id in inputs_map and isinstance(inputs_map[input_id], Mapping):
            base = dict(inputs_map[input_id])
        elif "default" in inputs_map and isinstance(inputs_map["default"], Mapping):
            base = dict(inputs_map["default"])
        else:
            base = dict(inputs_map)
    else:
        base = {}
    base.setdefault("cell_id", cell_id)
    if axis_val is not None:
        base.setdefault("axis_value", axis_val)
    if input_id:
        base.setdefault("input_id", input_id)
    if "input_slice" in cell and cell["input_slice"] is not None:
        base.setdefault("input_slice", cell["input_slice"])
    if "precision" in cell and cell["precision"] is not None:
        base.setdefault("precision", cell["precision"])
    return base


def _resolve_cell_knobs(cell: Mapping[str, Any]) -> dict[str, Any]:
    knobs: dict[str, Any] = {}
    for field in ("knob_setting", "fixed_knobs", "knobs", "knob_overrides"):
        val = cell.get(field)
        if isinstance(val, Mapping):
            knobs.update({str(k): v for k, v in val.items()})
    for scalar_k in ("precision", "seed"):
        if scalar_k in cell and cell[scalar_k] is not None and scalar_k not in knobs:
            knobs[scalar_k] = cell[scalar_k]
    return knobs


def _declared_frameworks(declaration: Mapping[str, Any]) -> dict[str, list[str]]:
    env = declaration.get("environment")
    named = env.get("frameworks") if isinstance(env, Mapping) else None
    named = named if isinstance(named, Mapping) else {}
    return {
        side: [str(fw) for fw in named.get(side) or () if fw in FRAMEWORKS]
        for side in ("ours", "reference")
    }


def _shape_dtype_from_npy_file(path: Path) -> tuple[list[int], str]:
    from cisternal_core.compare.protocol import decode_npy_raw

    dtype, shape, _raw_bytes = decode_npy_raw(path.read_bytes())
    return list(shape), str(dtype)


def _arrays_metadata_from_side(
    side_dir: Path, per_name_digests: Mapping[str, str]
) -> dict[str, Any]:
    import io
    import zipfile

    from cisternal_core.compare.protocol import STRING_DTYPE, decode_string_npz_payload

    meta: dict[str, Any] = {}
    npz_path = side_dir / "outputs.npz"
    npz_bytes = npz_path.read_bytes() if npz_path.is_file() else b""
    for name in sorted(per_name_digests):
        npy_path = side_dir / f"{name}.npy"
        if npy_path.is_file():
            shape, dtype = _shape_dtype_from_npy_file(npy_path)
            meta[name] = {
                "canonical_digest": str(per_name_digests[name]),
                "dtype": dtype,
                "shape": shape,
                "member_name": f"{name}.npy",
            }
        else:
            off_k = f"{name}.offsets.npy"
            utf_k = f"{name}.utf8.npy"
            str_shape = [1]
            if npz_bytes:
                with zipfile.ZipFile(io.BytesIO(npz_bytes), "r") as zf:
                    if off_k in zf.namelist() and utf_k in zf.namelist():
                        mini = io.BytesIO()
                        with zipfile.ZipFile(mini, "w", compression=zipfile.ZIP_STORED) as mz:
                            mz.writestr(off_k, zf.read(off_k))
                            mz.writestr(utf_k, zf.read(utf_k))
                        sarr = decode_string_npz_payload(mini.getvalue(), name=name)
                        str_shape = [int(d) for d in sarr.shape]
            meta[name] = {
                "canonical_digest": str(per_name_digests[name]),
                "dtype": STRING_DTYPE,
                "shape": str_shape,
                "member_names": [off_k, utf_k],
            }
    return meta


@dataclass(frozen=True)
class BundleRunResult:
    """Return value from a completed standalone parity-run execution."""

    bundle_dir: Path
    work_dir: Path
    record_id: str
    declaration_sha256: str
    ours_run_id: str
    ref_run_id: str | None
    anchor: dict[str, Any]
    reused_units: tuple[dict[str, Any], ...]
    not_exposed_cells: tuple[dict[str, Any], ...]
    what_this_run_can_and_cannot_establish: dict[str, Any]
    previews: tuple[dict[str, Any], ...]


def run_standalone_bundle(
    *,
    declaration: Mapping[str, Any] | Path | str,
    adapter: ParsedAdapter | Path | str,
    out_dir: Path | str,
    reference_adapter: ParsedAdapter | Path | str | None = None,
    inputs_map: Mapping[str, Any] | None = None,
    reference_outputs: Mapping[str, Mapping[str, Any]] | None = None,
    judgements_path: Path | str | None = None,
    resume: bool = False,
    preview: bool = False,
    determinism_reruns: int | None = None,
    base_dir: Path | None = None,
) -> BundleRunResult:
    """Execute a parity declaration against target adapters and produce a packed unit bundle."""
    require_unix_platform()

    if isinstance(declaration, Mapping):
        decl_dict = dict(declaration)
        decl_raw_sha = canonical_declaration_sha256(decl_dict)
    else:
        decl_path_obj = Path(declaration)
        decl_raw_sha = hashlib.sha256(decl_path_obj.read_bytes()).hexdigest()
        decl_dict = load_declaration_file(decl_path_obj)
    ours_adapter = adapter if isinstance(adapter, ParsedAdapter) else load_adapter_manifest(adapter)
    resolved_base_dir = base_dir
    if resolved_base_dir is None and not isinstance(adapter, ParsedAdapter):
        resolved_base_dir = Path(adapter).resolve().parent

    ref_adapter: ParsedAdapter | None = None
    if reference_adapter is not None:
        ref_adapter = (
            reference_adapter
            if isinstance(reference_adapter, ParsedAdapter)
            else load_adapter_manifest(reference_adapter)
        )
    elif isinstance(ours_adapter.raw.get("reference_adapter"), Mapping):
        ref_raw = {
            **ours_adapter.raw["reference_adapter"],
            **(
                {"target": ours_adapter.raw["reference_target"]}
                if isinstance(ours_adapter.raw.get("reference_target"), Mapping)
                and "target" not in ours_adapter.raw["reference_adapter"]
                else {}
            ),
        }
        ref_adapter = parse_adapter_manifest(ref_raw)

    ref_base_dir = resolved_base_dir
    if base_dir is None and isinstance(reference_adapter, (str, Path)) and ref_adapter is not None:
        ref_base_dir = Path(reference_adapter).resolve().parent
        if (
            resolved_base_dir is not None
            and not target_in_folder(ref_adapter, ref_base_dir)
            and target_in_folder(ref_adapter, resolved_base_dir)
        ):
            ref_base_dir = resolved_base_dir  # where parity-run 0.1.0 always looked

    decl_sha = canonical_declaration_sha256(decl_dict)
    decl_validation: SchemaValidationResult = validate_declaration_schema(decl_dict)
    if not decl_validation.valid:
        detail = "; ".join(f"{e.path}: {e.message}" for e in decl_validation.errors[:5])
        raise DeclarationValidationError(
            f"Declaration failed parity_declaration.v1.json schema validation: {detail}"
        )

    parity_sec = decl_dict.get("parity", {})
    record_id = str(parity_sec.get("record_id") or "")
    _, judgements_by_id, judgements_text = load_judgements_jsonl(judgements_path)

    # Policy checks BEFORE touching units or invoking external targets.
    enforce_use_restriction(
        decl_dict,
        adapter_manifest=ours_adapter.raw,
        judgements_by_id=judgements_by_id,
    )
    if ref_adapter is not None:
        enforce_use_restriction(
            decl_dict,
            adapter_manifest=ref_adapter.raw,
            judgements_by_id=judgements_by_id,
        )
    validate_stochastic_uses(decl_dict, adapter_manifest=ours_adapter.raw)
    if ref_adapter is not None:
        validate_stochastic_uses(decl_dict, adapter_manifest=ref_adapter.raw)

    ours_git_hash = str(
        ours_adapter.target.get("commit") or ours_adapter.target.get("git_hash") or ""
    )
    ref_git_hash = (
        str(ref_adapter.target.get("commit") or ref_adapter.target.get("git_hash") or "")
        if ref_adapter is not None
        else ""
    )

    captured_ours_env = capture_foreign_env(ours_adapter, base_dir=resolved_base_dir)
    ours_env = {
        **captured_ours_env,
        "side": "ours",
        "groups": {
            **(captured_ours_env.get("groups") or {}),
            "git": {"commit": ours_git_hash, "dirty": False},
        },
    }
    ours_env_bytes = _canonical_json_bytes(ours_env)
    ours_env_sha = hashlib.sha256(ours_env_bytes).hexdigest()

    ref_env: dict[str, Any] | None = None
    ref_env_bytes: bytes | None = None
    ref_env_sha: str | None = None
    if ref_adapter is not None:
        captured_ref_env = capture_foreign_env(ref_adapter, base_dir=ref_base_dir)
        ref_env = {
            **captured_ref_env,
            "side": "reference",
            "groups": {
                **(captured_ref_env.get("groups") or {}),
                "git": {"commit": ref_git_hash, "dirty": False},
            },
        }
        ref_env_bytes = _canonical_json_bytes(ref_env)
        ref_env_sha = hashlib.sha256(ref_env_bytes).hexdigest()

    frameworks = _declared_frameworks(decl_dict)
    for side_label, side_adapter in (("ours", ours_adapter), ("reference", ref_adapter)):
        names = frameworks[side_label]
        if side_adapter is None:
            continue
        unread = [fw for fw in names if fw != "numpy"]
        if unread:
            why = f"parity-run does not read the state of {' or '.join(unread)}"
            way_out = "Record the cells in a script with bathos's compared_call"
        elif names and side_adapter.kind != "python_callable":
            why = f"parity-run cannot look inside a {side_adapter.kind} program"
            way_out = "Use a python_callable adapter"
        else:
            continue
        sys.stderr.write(
            f"warning: [environment] frameworks declares {', '.join(names)} for {side_label}. {why}, "
            f"so the cells will grade as inconclusive. {way_out}, or declare no framework for that "
            "side.\n"
        )

    decl_mode = str(parity_sec.get("mode") or "confirmatory").strip().lower()
    if decl_mode == "confirmatory":
        for side_label, side_env in (("ours", ours_env), ("reference", ref_env)):
            if side_env is None:
                continue
            comp = str(side_env.get("env_completeness") or "")
            if comp.startswith("failed:"):
                raise RunnerPolicyError(
                    f"Confirmatory parity run refused ({side_label} environment capture failed: {comp})"
                )

    work_dir = Path(out_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    units_root = work_dir / "units"
    anchor_file = work_dir / "bundle_anchor.json"

    # Own-anchor MUST be durably written BEFORE any unit starts.
    now_iso = datetime.now(UTC).isoformat()
    if resume and anchor_file.is_file():
        existing_anchor = json.loads(anchor_file.read_text(encoding="utf-8"))
        if existing_anchor.get("declaration_sha256") != decl_sha:
            raise RunnerPolicyError(
                "Existing bundle_anchor.json has a different declaration_sha256; refusing resume"
            )
        anchor = {
            **existing_anchor,
            "run_started_at": now_iso,
        }
    else:
        anchor = {
            "schema_version": 1,
            "kind": "standalone_bundle_anchor",
            "declaration_sha256": decl_sha,
            "declaration_raw_sha256": decl_raw_sha,
            "record_id": record_id,
            "anchored_at": now_iso,
            "run_started_at": now_iso,
        }
        atomic_write_bytes(anchor_file, _canonical_json_bytes(anchor))

    cleanup_abandoned_temp_dirs(units_root)

    ours_run_id = f"run_standalone_{uuid.uuid4().hex[:16]}"
    ref_run_id = (
        f"run_standalone_ref_{uuid.uuid4().hex[:16]}"
        if (ref_adapter or reference_outputs)
        else None
    )

    if ref_env is None and ref_run_id is not None:
        ref_env = {
            "schema_version": 1,
            "kind": "standalone_reference_fixtures_env",
            "side": "reference",
            "platform": ours_env["platform"],
            "groups": {"git": {"commit": "", "dirty": False}},
            "env_completeness": "complete",
        }
        ref_env_bytes = _canonical_json_bytes(ref_env)
        ref_env_sha = hashlib.sha256(ref_env_bytes).hexdigest()

    ours_exe_sha = resolve_target_executable_sha256(ours_adapter, base_dir=resolved_base_dir)
    ref_exe_sha = (
        resolve_target_executable_sha256(ref_adapter, base_dir=ref_base_dir)
        if ref_adapter is not None
        else ""
    )

    det_sec = ours_adapter.raw.get("determinism")
    det_map = det_sec if isinstance(det_sec, Mapping) else {}
    raw_reruns = (
        determinism_reruns
        if determinism_reruns is not None
        else det_map.get("determinism_reruns", ours_adapter.target.get("determinism_reruns", 2))
    )
    k_reruns = int(raw_reruns)
    stochastic = bool(det_map.get("stochastic", ours_adapter.target.get("stochastic", False)))
    seed_knob = (
        det_map.get("seed_knob")
        if det_map.get("seed_knob") is not None
        else ours_adapter.target.get("seed_knob")
    )
    has_seed_knob = isinstance(seed_knob, str) and bool(seed_knob.strip())
    if ref_adapter is not None:
        ref_det = ref_adapter.raw.get("determinism")
        ref_det_map = ref_det if isinstance(ref_det, Mapping) else {}
        ref_stochastic = bool(
            ref_det_map.get("stochastic", ref_adapter.target.get("stochastic", False))
        )
        ref_seed = (
            ref_det_map.get("seed_knob")
            if ref_det_map.get("seed_knob") is not None
            else ref_adapter.target.get("seed_knob")
        )
        ref_has_seed = isinstance(ref_seed, str) and bool(ref_seed.strip())
        if ref_stochastic:
            stochastic = True
            has_seed_knob = has_seed_knob and ref_has_seed
    exposed_knobs = list(ours_adapter.knobs.keys()) if ours_adapter.knobs is not None else None

    plan = decl_dict.get("cell_plan")
    if not isinstance(plan, Sequence) or not plan:
        raise DeclarationValidationError("declaration.cell_plan must be a non-empty list")

    unit_outcomes: list[UnitOutcome] = []
    reused_units: list[dict[str, Any]] = []
    not_exposed_cells: list[dict[str, Any]] = []
    previews: list[dict[str, Any]] = []
    cell_evidences: dict[str, dict[str, Any]] = {}
    cell_ev_validations: dict[str, dict[str, Any]] = {}
    unit_facts: list[dict[str, Any]] = []
    framework_gaps: dict[str, None] = {}

    for idx, cell in enumerate(plan):
        if not isinstance(cell, Mapping):
            continue
        cell_id = _cell_id_for_plan_cell(cell, idx)
        unexposed = (
            find_unexposed_knobs(cell, exposed_knobs=exposed_knobs)
            if ours_adapter.instrumentation == "black_box"
            else []
        )
        if ours_adapter.instrumentation == "black_box" and (
            bool(cell.get("not_exposed", False)) or unexposed
        ):
            not_exposed_cells.append(
                {
                    "cell_id": cell_id,
                    "not_exposed": True,
                    "unexposed_knobs": unexposed,
                }
            )
            continue

        unit_id = _slug_unit_id(cell_id, idx)
        inputs = _resolve_cell_inputs(cell, inputs_map, cell_id=cell_id)
        knobs = _resolve_cell_knobs(cell)
        cell_ref_arrays = (
            dict(reference_outputs[cell_id])
            if reference_outputs is not None and cell_id in reference_outputs
            else None
        )
        outcome = run_cell_unit(
            units_root=units_root,
            unit_id=unit_id,
            cell_id=cell_id,
            inputs=inputs,
            knobs=knobs,
            ours_adapter=ours_adapter,
            declaration_sha256=decl_sha,
            ref_adapter=ref_adapter,
            ref_arrays=cell_ref_arrays,
            base_dir=resolved_base_dir,
            ref_base_dir=ref_base_dir,
            frameworks=frameworks,
            determinism_k=k_reruns,
            resume=resume,
        )
        unit_outcomes.append(outcome)
        if outcome.reused:
            reused_units.append(
                {
                    "unit_id": outcome.unit_id,
                    "cell_id": cell_id,
                    "reused_from": outcome.reused_from,
                    "input_digest": outcome.stamp["input_digest"],
                }
            )

        out_digests = outcome.stamp["output_digests"]
        ours_bundle_sha = digest_file(outcome.unit_dir / "ours" / "outputs.npz")
        ours_arrays = _arrays_metadata_from_side(outcome.unit_dir / "ours", out_digests["ours"])

        ref_bundle_sha: str | None = None
        ref_arrays_meta: dict[str, Any] | None = None
        if (outcome.unit_dir / "reference" / "outputs.npz").is_file():
            ref_bundle_sha = digest_file(outcome.unit_dir / "reference" / "outputs.npz")
            ref_arrays_meta = _arrays_metadata_from_side(
                outcome.unit_dir / "reference", out_digests.get("reference", {})
            )

        input_digest = str(outcome.stamp["input_digest"])
        worker_pid = os.getpid()
        compared_calls: list[dict[str, Any]] = [
            {
                "schema": "bathos.compared_call/1",
                "side": "ours",
                "entry": {
                    "qualname": str(
                        ours_adapter.target.get("callable")
                        or ours_adapter.target.get("name")
                        or f"standalone.{ours_adapter.kind}"
                    ),
                    "file": str(ours_adapter.target.get("executable") or ours_adapter.kind),
                    "file_sha256": ours_exe_sha,
                },
                "input_sha256": input_digest,
                "outcome": "returned",
                "output_sha256": str(out_digests["ours_side"]),
                "exit_status": 0,
                "call_count": 1,
                "pid": worker_pid,
                "code_key": {
                    "status": "ok",
                    "provider": "standalone_runner",
                    "coverage": "executable_sha256",
                    "scope": "executable",
                    "code_digest": ours_exe_sha,
                },
            }
        ]
        if ref_adapter is not None and out_digests.get("reference_side"):
            compared_calls.append(
                {
                    "schema": "bathos.compared_call/1",
                    "side": "reference",
                    "entry": {
                        "qualname": str(
                            ref_adapter.target.get("callable")
                            or ref_adapter.target.get("name")
                            or f"standalone_ref.{ref_adapter.kind}"
                        ),
                        "file": str(ref_adapter.target.get("executable") or ref_adapter.kind),
                        "file_sha256": ref_exe_sha,
                    },
                    "input_sha256": input_digest,
                    "outcome": "returned",
                    "output_sha256": str(out_digests["reference_side"]),
                    "exit_status": 0,
                    "call_count": 1,
                    "pid": worker_pid,
                    "code_key": {
                        "status": "ok",
                        "provider": "standalone_runner",
                        "coverage": "executable_sha256",
                        "scope": "executable",
                        "code_digest": ref_exe_sha,
                    },
                }
            )

        for call in compared_calls:
            # Units finished by an older runner have no origin to state.
            origin = (outcome.stamp.get("entry_origin") or {}).get(call["side"])
            if origin:
                call["entry"]["origin"] = origin
            runtime = (outcome.stamp.get("runtime") or {}).get(call["side"])
            if runtime is None:
                runtime = not_recorded(frameworks[call["side"]], OLDER_UNIT)
            call["runtime"] = runtime
            call["runtime_complete"] = is_complete(runtime)
            for why in problems(runtime):
                framework_gaps[f"{call['side']}, {why}"] = None

        ev_payload: dict[str, Any] = {
            "schema_version": "cell_evidence.v1",
            "record_id": record_id,
            "cell_id": cell_id,
            "run_id": ours_run_id,
            "input_sha256": {
                "ours": [input_digest],
                "reference": [input_digest],
            },
            "ours_bundle_sha256": ours_bundle_sha,
            "ours_arrays": ours_arrays,
            "reference_bundle_sha256": ref_bundle_sha,
            "reference_arrays": ref_arrays_meta,
            "adapter": {
                "name": "bathos-parity-runner",
                "version": RUNNER_VERSION,
                "kind": ours_adapter.kind,
                "instrumentation": ours_adapter.instrumentation,
            },
            "ref_env_blob_sha256": ref_env_sha,
            "compared_calls": compared_calls,
            "witnesses": {
                "determinism_check": outcome.stamp["determinism_check"],
            },
            "evidence_level": "self_reported",
            "created_at": datetime.now(UTC).isoformat(),
        }
        ev_val = validate_cell_evidence_schema(ev_payload)
        if not ev_val.valid:
            detail = "; ".join(f"{e.path}: {e.message}" for e in ev_val.errors[:5])
            raise DeclarationValidationError(
                f"Generated cell_evidence for {cell_id!r} failed cell_evidence.v1.json: {detail}"
            )
        cell_evidences[cell_id] = ev_payload
        cell_ev_validations[cell_id] = ev_val.to_dict()

        unit_facts.append(
            {
                "unit_id": outcome.unit_id,
                "cell_id": cell_id,
                "reused": outcome.reused,
                "input_digest": input_digest,
                "equal_output_shas": bool(out_digests.get("equal_output_shas", False)),
                "ours_side_sha256": out_digests["ours_side"],
                "reference_side_sha256": out_digests.get("reference_side"),
                "determinism_check": outcome.stamp["determinism_check"],
            }
        )

        if preview:
            previews.append({"cell_id": cell_id, **compute_local_preview(outcome.unit_dir)})

    establish = build_establish_statement(
        instrumentation=ours_adapter.instrumentation,
        adapter_kind=ours_adapter.kind,
        stochastic=stochastic,
        has_seed_knob=has_seed_knob,
        not_exposed_count=len(not_exposed_cells),
        self_attested_ordering=True,
        determinism_k=k_reruns,
    )

    if framework_gaps:
        establish["cannot_establish"].append(
            "The state of every declared framework, so the cells grade as inconclusive "
            f"({'; '.join(framework_gaps)})."
        )

    # Stage an immutable cisternal-core packed bundle directory.
    bundle_dir = work_dir / "bundle"
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    atomic_write_bytes(bundle_dir / "declaration.json", _canonical_json_bytes(decl_dict))
    atomic_write_bytes(bundle_dir / "bundle_anchor.json", _canonical_json_bytes(anchor))
    atomic_write_bytes(bundle_dir / "judgements.jsonl", judgements_text.encode("utf-8"))
    atomic_write_bytes(
        bundle_dir / "adapter_manifest.json", _canonical_json_bytes(ours_adapter.raw)
    )
    if ref_adapter is not None:
        atomic_write_bytes(
            bundle_dir / "reference_adapter_manifest.json",
            _canonical_json_bytes(ref_adapter.raw),
        )
    atomic_write_bytes(bundle_dir / "env" / "ours_env.json", ours_env_bytes)
    if ref_env_bytes is not None:
        atomic_write_bytes(bundle_dir / "env" / "ref_env.json", ref_env_bytes)

    bundle_manifest = {
        "schema_version": "bathos.standalone_bundle.v1",
        "runner": {
            "name": "bathos-parity-runner",
            "version": RUNNER_VERSION,
            "adapter_kind": ours_adapter.kind,
            "adapter_manifest_sha256": ours_adapter.manifest_sha256,
            "ref_adapter_kind": ref_adapter.kind if ref_adapter is not None else None,
            "ref_adapter_manifest_sha256": ref_adapter.manifest_sha256
            if ref_adapter is not None
            else None,
            "instrumentation": ours_adapter.instrumentation,
        },
        "record_id": record_id,
        "declaration_sha256": decl_sha,
        "own_anchor": anchor,
        "ours_run": {
            "run_id": ours_run_id,
            "timestamp": anchor["run_started_at"],
            "git_hash": ours_git_hash,
            "executable_sha256": ours_exe_sha,
            "env_blob_sha256": ours_env_sha,
            "env_completeness": str(ours_env.get("env_completeness") or "complete"),
        },
        "ref_run": (
            {
                "run_id": ref_run_id,
                "timestamp": anchor["run_started_at"],
                "git_hash": ref_git_hash,
                "executable_sha256": ref_exe_sha,
                "env_blob_sha256": ref_env_sha,
                "env_completeness": str(
                    ref_env.get("env_completeness") if ref_env is not None else "complete"
                ),
            }
            if ref_run_id is not None
            else None
        ),
        "schema_validation": {
            "validator": "bathos-parity-runner.stdlib",
            "declaration": decl_validation.to_dict(),
            "cell_evidence": cell_ev_validations,
        },
        "cells": {outcome.cell_id: outcome.unit_id for outcome in unit_outcomes},
        "unit_facts": unit_facts,
        "not_exposed_cells": not_exposed_cells,
        "reused_units": reused_units,
        "what_this_run_can_and_cannot_establish": establish,
    }
    atomic_write_bytes(bundle_dir / "bundle_manifest.json", _canonical_json_bytes(bundle_manifest))

    for outcome in unit_outcomes:
        cell_dir = bundle_dir / "cells" / outcome.unit_id
        cell_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(
            cell_dir / "cell_evidence.json",
            _canonical_json_bytes(cell_evidences[outcome.cell_id]),
        )
        inputs_src = outcome.unit_dir / "inputs.json"
        if inputs_src.is_file():
            atomic_write_bytes(cell_dir / "inputs.json", inputs_src.read_bytes())
        for side_name in ("ours", "reference"):
            src_side = outcome.unit_dir / side_name
            if src_side.is_dir():
                dst_side = cell_dir / side_name
                dst_side.mkdir(parents=True, exist_ok=True)
                for item in sorted(src_side.iterdir()):
                    if item.is_file():
                        atomic_write_bytes(dst_side / item.name, item.read_bytes())

    write_unit_record(
        bundle_dir,
        input_digest=decl_sha,
        run_id=ours_run_id,
        input_payload={"record_id": record_id, "declaration_sha256": decl_sha},
        meta={
            "schema_version": "bathos.standalone_bundle.v1",
            "record_id": record_id,
            "declaration_sha256": decl_sha,
            "ours_run_id": ours_run_id,
            "ref_run_id": ref_run_id,
        },
        env=ours_env,
        committed_at=datetime.now(UTC).isoformat(),
    )
    pack_unit(bundle_dir)
    verify_unit_pack(bundle_dir)

    return BundleRunResult(
        bundle_dir=bundle_dir,
        work_dir=work_dir,
        record_id=record_id,
        declaration_sha256=decl_sha,
        ours_run_id=ours_run_id,
        ref_run_id=ref_run_id,
        anchor=anchor,
        reused_units=tuple(reused_units),
        not_exposed_cells=tuple(not_exposed_cells),
        what_this_run_can_and_cannot_establish=establish,
        previews=tuple(previews),
    )


def build_reference_array_digest_map(arrays: Mapping[str, Any]) -> dict[str, str]:
    """Compute canonical digests for in-memory arrays without numpy."""
    out: dict[str, str] = {}
    for k in sorted(arrays):
        payload = to_payload(arrays[k])
        out[k] = canonical_digest_for_value(payload)
    _ = encode_npz(arrays)
    return out
