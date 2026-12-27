from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from collections.abc import Sequence
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb

from bathos.catalog import write_run
from bathos.checker import hash_dependency_lock
from bathos.dependency_provenance import _strip_wrapper_prefix
from bathos.git import capture_run_git_state, git_state_as_dict
from bathos.git_pin import (
    MANIFEST_RELPATH_LINE,
    ensure_bookkeeping_ignored,
    ignored_committed_provenance_paths,
    pin_result_as_dict,
    pin_run,
)
from bathos.git_pin import repo_root as git_repo_root
from bathos.lock_config import LockConfigError, resolve_lock_settings, select_lock_repo
from bathos.lock_ref import write_lock_ref
from bathos.passthrough_hints import passthrough_warnings
from bathos.prereg import (
    AgentMode,
    GateErrorCode,
    SidecarBundle,
    _gate_failure_payload,
    _stem_has_prior_runs,
    drift_only_under_other_project,
    gate_check,
    resolve_agent_mode,
    resolve_sidecar,
)
from bathos.progress import progress_path_for
from bathos.run_clock import (
    SAMPLE_INTERVAL_S,
    ClockWatch,
    boot_s,
    merge_run_order,
    run_order_facts,
)
from bathos.runlog.emit import (
    RunNotLaunchedError as RunLogNotLaunchedError,
)
from bathos.runlog.emit import (
    apply_run_finished_exit_semantics,
    current_mode,
    emit_event,
    run_event_data,
    sidecar_declaration_for_event,
    unit_of_work,
)
from bathos.runlog.resolve import UnaffiliatedProjectError, require_affiliated
from bathos.runlog.writer import resolve_write_project_id
from bathos.schema import Run
from bathos.sidecar import (
    DifferentialBlock,
    SanityBlock,
    Sidecar,
    SidecarError,
    SidecarKind,
    breakdown_summary_columns,
    effective_label,
    evaluate_invariants,
    evaluate_outcome,
    evaluate_sanity_assertions,
    evaluate_stage_outcomes,
    is_in_enforced_dir,
    is_pass_direction_outcome,
    label_names_nonresidual_outcome,
    missing_breakdown_columns,
    missing_result_schema_fields,
    parse_sidecar,
    pass_direction_labels,
    resolve_epistemic_class,
    single_row_projection,
    uncovered_aggregate_message,
    uncovered_aggregates,
)
from bathos.telemetry import event, init_telemetry, run_advisories_var, run_uuid_var

logger = logging.getLogger(__name__)

# Set by run_script before returning so MCP / CLI JSON callers (`run_tool` / `run_cli_tool`)
# can surface the resolved outcome and outcome_error_reason without re-querying the catalog.
run_outcome_var: ContextVar[tuple[str, str] | None] = ContextVar("bathos_run_outcome", default=None)


def _slurm_array_task_count() -> int | None:
    """Size of the SLURM array this run belongs to, if it is an array task (else None)."""
    raw = os.environ.get("SLURM_ARRAY_TASK_COUNT", "").strip()
    if not raw:
        return None
    try:
        count = int(raw)
    except ValueError:
        return None
    return count if count > 0 else None


def _stepback_after_run(campaign_id: str | None, catalog_dir: Path, cwd: Path | None) -> None:
    """Post-run step-back trigger evaluation for the run's campaign (FR-12, Decision D1).

    Advisory and non-blocking: a failure here is logged and ignored so it can never change a
    run's exit code or lose a persisted run. An array task passes the array size as
    `proposed_tasks`, which feeds the scale-up trigger.
    """
    if not campaign_id:
        return
    try:
        from bathos.campaigns import run_stepback_triggers_nonblocking

        run_stepback_triggers_nonblocking(
            campaign_id,
            catalog_dir,
            cwd=cwd,
            proposed_tasks=_slurm_array_task_count(),
            source="runner_completion",
        )
    except Exception as exc:  # pragma: no cover - the helper already swallows; belt and braces
        logger.warning(
            "post-run step-back evaluation skipped for campaign %s: %s", campaign_id, exc
        )


def _lookup_campaign(catalog_dir: Path, campaign_id: str):
    """Best-effort read-only campaign lookup returning ``(campaign, error)``."""
    import duckdb

    from bathos.campaigns import CampaignError, connect_catalog_db, get_campaign

    db = None
    try:
        # The flag-aware connection: the folded index after cut-over, else `bathos.db`.
        db = connect_catalog_db(catalog_dir, read_only=True)
        return get_campaign(db, campaign_id, catalog_dir=catalog_dir), None
    except (duckdb.Error, OSError, CampaignError) as e:
        return None, e
    finally:
        if db is not None:
            db.close()


def _campaign_is_claim_bound(catalog_dir: Path, campaign_id: str) -> bool:
    """Is the campaign claim-bound (`claim_path IS NOT NULL`)? A READ failure (unreadable catalog,
    unknown campaign) answers False and is reported loudly (log, stderr and the advisory
    channel): the gate then stays advisory, per spec D3, rather than refusing on a catalog it
    could not read. Anything else is a bug and propagates."""
    campaign, err = _lookup_campaign(catalog_dir, campaign_id)
    if err is not None:
        message = (
            f"could not read the claim binding of campaign {campaign_id[:8]} ({err}); the "
            "breakdown gate for a claim-bound campaign is NOT applied to this run"
        )
        logger.warning(message)
        _advise("claim_binding_unreadable", message, campaign_id=campaign_id)
        return False
    return bool(campaign and campaign.claim_path)


def _campaign_is_confirmatory(catalog_dir: Path, campaign_id: str) -> bool:
    """Return True when ``campaign_id`` is a confirmatory (``mode == 'confirmation'``) campaign."""
    campaign, err = _lookup_campaign(catalog_dir, campaign_id)
    if err is not None:
        return False
    return bool(campaign and campaign.mode == "confirmation")


def _advise(code: str, message: str, **fields: object) -> None:
    """Print a runner advisory to stderr and, when a caller is collecting (the MCP `run` tool,
    which cannot see stderr), append it as `{"code", "message", **fields}`."""
    print(f"WARNING: {message}", file=sys.stderr)
    collected = run_advisories_var.get(None)
    if collected is not None:
        collected.append({"code": code, "message": message, **fields})


def _notify_if_slurm_ingest_skipped(run_id: str) -> None:
    """Emit an explicit stderr + advisory notice when warm/index ingest is skipped under SLURM (#3658).

    Under SLURM (`SLURM_JOB_ID` set), `bth run` writes only to the runlog segment / cool-tier
    Parquet fragment and skips warm/index ingest so cluster jobs never take catalog locks or
    touch shared DuckDB files (`#2297`). Surface that skip visibly without affecting stdout
    JSON or the wrapped script's exit code.
    """
    slurm_job_id = os.environ.get("SLURM_JOB_ID", "").strip()
    if not slurm_job_id:
        return
    msg = (
        f"Run {run_id[:8]} recorded to segment/cool tier only (not ingested under SLURM); "
        "run `bth compact` off-cluster to index this run."
    )
    _advise(
        "slurm_ingest_skipped",
        msg,
        run_id=run_id,
        slurm_job_id=slurm_job_id,
        reason="SLURM_JOB_ID",
    )
    event("run.slurm_ingest_skipped", run_uuid=run_id, slurm_job_id=slurm_job_id)


def _resolve_env_parity_store(cwd: Path) -> tuple[Path | None, str]:
    """Return ``(resolved_root_or_none, resolution_source)`` for ``cwd`` + ``os.environ``."""
    from bathos.parity.store import ParityStoreConfigError, resolve_parity_store

    try:
        res = resolve_parity_store(start_dir=cwd, env=os.environ)
    except ParityStoreConfigError:
        return None, "config_error"
    except Exception:
        return None, "error"
    return (res.path.resolve() if res.path is not None else None), res.source


def _resolve_store_path_arg(raw: str, cwd: Path) -> Path | None:
    s = raw.strip()
    if not s or s.lower() == "none":
        return None
    p = Path(os.path.expanduser(s))
    return p.resolve() if p.is_absolute() else (cwd / p).resolve()


def _extract_all_argv_parity_stores(
    argv: Sequence[str], cwd: Path
) -> list[tuple[str, Path | None]]:
    """Return ``(raw_value, resolved_path_or_None)`` for every ``--parity-store`` flag in *argv*."""
    args = list(argv[1:]) if len(argv) > 1 else []
    found: list[tuple[str, Path | None]] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok.startswith("--parity-store="):
            raw_val = tok.split("=", 1)[1]
            found.append((raw_val, _resolve_store_path_arg(raw_val, cwd)))
        elif tok == "--parity-store" and idx + 1 < len(args):
            raw_val = args[idx + 1]
            found.append((raw_val, _resolve_store_path_arg(raw_val, cwd)))
            idx += 1
        idx += 1
    return found


def _extract_argv_parity_store(argv: Sequence[str], cwd: Path) -> Path | None:
    found = _extract_all_argv_parity_stores(argv, cwd)
    return found[-1][1] if found else None


def _extract_store_from_evidence_path(raw_path: str | Path, cwd: Path) -> Path | None:
    p = Path(os.path.expanduser(str(raw_path)))
    resolved = p.resolve() if p.is_absolute() else (cwd / p).resolve()
    parts = resolved.parts
    for idx, part in enumerate(parts):
        if part == "evidence" and idx > 0:
            candidate = Path(*parts[:idx])
            if (
                (candidate / "evidence").is_dir()
                or (candidate / "declarations").is_dir()
                or (candidate / "ledger").is_dir()
            ):
                return candidate
    return None


def _emit_parity_store_mismatch(
    *,
    run_id: str,
    env_store_path: Path | None,
    env_store_source: str,
    target_store_path: Path | None,
    target_source: str,
    warned_pairs: set[tuple[Path | None, Path | None]],
) -> None:
    pair = (env_store_path, target_store_path)
    if pair in warned_pairs:
        return
    warned_pairs.add(pair)
    event(
        "run.parity_store_mismatch",
        run_uuid=run_id,
        env_store=str(env_store_path) if env_store_path is not None else None,
        env_store_source=env_store_source,
        target_store=str(target_store_path) if target_store_path is not None else None,
        target_source=target_source,
    )
    if env_store_path is None:
        if target_store_path is not None:
            msg = (
                f"Parity store mismatch: bth run resolved no parity store for env/loaded records "
                f"(source={env_store_source}; BTH_PARITY_STORE is unset or disabled), while "
                f"{target_source} uses parity store {target_store_path}. Set BTH_PARITY_STORE="
                f"{target_store_path} so env blobs and loaded_files are stored alongside evidence."
            )
        else:
            msg = (
                f"Parity store mismatch: bth run resolved no parity store for env/loaded records "
                f"(source={env_store_source}; BTH_PARITY_STORE is unset or disabled) for a "
                f"parity-bound run ({target_source}); env blobs were stored inline and loaded_files "
                "capture was skipped. Set BTH_PARITY_STORE to the target parity store."
            )
    elif target_store_path is None:
        msg = (
            f"Parity store mismatch: bth run resolved {env_store_path} (via {env_store_source}) "
            f"for env/loaded records, while {target_source} resolved no parity store."
        )
    else:
        msg = (
            f"Parity store mismatch: bth run resolved {env_store_path} (via {env_store_source}) "
            f"for env/loaded records, which differs from {target_source} parity store "
            f"{target_store_path}. Set BTH_PARITY_STORE={target_store_path} so env blobs and "
            "loaded_files match."
        )
    _advise(
        "parity_store_mismatch",
        msg,
        env_store=str(env_store_path) if env_store_path is not None else None,
        env_store_source=env_store_source,
        target_store=str(target_store_path) if target_store_path is not None else None,
        target_source=target_source,
    )


def _check_pre_run_parity_store_mismatch(
    *,
    run_id: str,
    cwd: Path,
    argv: Sequence[str],
    script_path: Path | None,
    bundle_path: Path | None,
    sidecar: Any,
    no_sidecar: bool,
    prereg: Any,
    env_store_path: Path | None,
    env_store_source: str,
    warned_pairs: set[tuple[Path | None, Path | None]],
) -> None:
    from bathos.parity.store import ParityStoreConfigError, resolve_parity_store, resolve_start_dir

    if (
        not no_sidecar
        and sidecar is not None
        and sidecar.parity_declaration
        and bundle_path is not None
    ):
        decl_path = (bundle_path.parent / sidecar.parity_declaration).resolve()
        try:
            decl_res = resolve_parity_store(start_dir=resolve_start_dir(decl_path), env=os.environ)
        except (ParityStoreConfigError, OSError):
            decl_res = None
        if decl_res is not None and decl_res.path is not None:
            decl_store = decl_res.path.resolve()
            if decl_store != env_store_path:
                _emit_parity_store_mismatch(
                    run_id=run_id,
                    env_store_path=env_store_path,
                    env_store_source=env_store_source,
                    target_store_path=decl_store,
                    target_source="script declaration",
                    warned_pairs=warned_pairs,
                )
        if (
            getattr(prereg, "store_mismatch", False)
            and decl_res is not None
            and decl_res.path is not None
        ):
            try:
                sc_res = resolve_parity_store(
                    start_dir=resolve_start_dir(bundle_path), env=os.environ
                )
            except (ParityStoreConfigError, OSError):
                sc_res = None
            if (
                sc_res is not None
                and sc_res.path is not None
                and sc_res.path.resolve() != decl_res.path.resolve()
            ):
                _emit_parity_store_mismatch(
                    run_id=run_id,
                    env_store_path=sc_res.path.resolve(),
                    env_store_source=sc_res.source,
                    target_store_path=decl_res.path.resolve(),
                    target_source="script declaration",
                    warned_pairs=warned_pairs,
                )

    anchor = bundle_path if bundle_path is not None else script_path
    if anchor is not None:
        try:
            script_res = resolve_parity_store(start_dir=resolve_start_dir(anchor), env=os.environ)
        except (ParityStoreConfigError, OSError):
            script_res = None
        if script_res is not None and script_res.path is not None:
            script_store = script_res.path.resolve()
            if script_store != env_store_path:
                _emit_parity_store_mismatch(
                    run_id=run_id,
                    env_store_path=env_store_path,
                    env_store_source=env_store_source,
                    target_store_path=script_store,
                    target_source="script directory",
                    warned_pairs=warned_pairs,
                )

    for _raw_arg, arg_store in _extract_all_argv_parity_stores(argv, cwd):
        if arg_store is not None and arg_store != env_store_path:
            _emit_parity_store_mismatch(
                run_id=run_id,
                env_store_path=env_store_path,
                env_store_source=env_store_source,
                target_store_path=arg_store,
                target_source="script --parity-store argument",
                warned_pairs=warned_pairs,
            )

    if (
        not warned_pairs
        and not no_sidecar
        and sidecar is not None
        and bool(getattr(sidecar, "parity_record", ""))
        and env_store_path is None
    ):
        _emit_parity_store_mismatch(
            run_id=run_id,
            env_store_path=None,
            env_store_source=env_store_source,
            target_store_path=None,
            target_source=f"parity record {sidecar.parity_record!r}",
            warned_pairs=warned_pairs,
        )


def _resolve_enforced_declaration_parity_store(
    *,
    cwd: Path,
    argv: Sequence[str],
    bundle_path: Path | None,
    sidecar: Any,
    no_sidecar: bool,
) -> tuple[Path | None, str | None]:
    """Resolve and enforce `[parity].parity_store` / top-level `parity_store` from the bound declaration (#4122)."""
    if no_sidecar or sidecar is None or not sidecar.parity_declaration or bundle_path is None:
        return None, None
    decl_path = (bundle_path.parent / sidecar.parity_declaration).resolve()
    if not decl_path.is_file():
        return None, None

    from bathos.errors import ParityStoreError
    from bathos.parity.schema import extract_declaration_parity_store
    from bathos.parity.store import ParityStoreConfigError, resolve_parity_store

    try:
        decl_data = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        raw_decl_store = extract_declaration_parity_store(decl_data)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:
        return None, f"Invalid parity declaration {decl_path} while resolving parity_store: {exc}"

    if raw_decl_store is None:
        return None, None

    declared_store = _resolve_store_path_arg(raw_decl_store, decl_path.parent)
    if declared_store is None:
        return (
            None,
            f"Declared parity_store in {decl_path} could not be resolved: {raw_decl_store!r}",
        )
    if declared_store.exists() and not declared_store.is_dir():
        return None, f"Declared parity_store {declared_store} in {decl_path} is not a directory"

    try:
        resolve_parity_store(explicit=str(declared_store), start_dir=decl_path.parent)
    except (ParityStoreError, ParityStoreConfigError) as exc:
        return None, str(exc)

    if "BTH_PARITY_STORE" in os.environ:
        raw_env = os.environ["BTH_PARITY_STORE"].strip()
        if not raw_env or raw_env.lower() == "none":
            return (
                None,
                f"Parity store mismatch (fail-closed): declaration {decl_path} requires "
                f"parity_store={declared_store}, but BTH_PARITY_STORE is disabled/empty ({raw_env!r}). "
                f"Unset BTH_PARITY_STORE or set BTH_PARITY_STORE={declared_store}.",
            )
        env_path = _resolve_store_path_arg(raw_env, cwd)
        if env_path != declared_store:
            return (
                None,
                f"Parity store mismatch (fail-closed): BTH_PARITY_STORE={env_path} differs from "
                f"declaration {decl_path} parity_store={declared_store}. "
                f"Unset BTH_PARITY_STORE or set BTH_PARITY_STORE={declared_store}.",
            )
    else:
        cfg_store_path, cfg_source = _resolve_env_parity_store(cwd)
        if cfg_store_path is not None and cfg_store_path != declared_store:
            return (
                None,
                f"Parity store mismatch (fail-closed): {cfg_source} resolved {cfg_store_path}, which "
                f"differs from declaration {decl_path} parity_store={declared_store}. "
                f"Set BTH_PARITY_STORE={declared_store} or align the store configuration.",
            )

    for raw_arg, arg_store in _extract_all_argv_parity_stores(argv, cwd):
        if arg_store is None or arg_store != declared_store:
            return (
                None,
                f"Parity store mismatch (fail-closed): script --parity-store={raw_arg!r} "
                f"(resolved={arg_store}) differs from declaration {decl_path} "
                f"parity_store={declared_store}.",
            )

    return declared_store, None


def _check_post_run_parity_store_mismatch(
    *,
    run_id: str,
    cwd: Path,
    evidence_stores_temp_path: Path,
    metadata: str,
    output_paths: Sequence[str],
    env_store_path: Path | None,
    env_store_source: str,
    warned_pairs: set[tuple[Path | None, Path | None]],
) -> list[tuple[Path | None, str]]:
    mismatches: list[tuple[Path | None, str]] = []
    if evidence_stores_temp_path.is_file():
        with suppress(OSError):
            lines = evidence_stores_temp_path.read_text(encoding="utf-8").splitlines()
            for raw_line in lines:
                ev_store = _resolve_store_path_arg(raw_line, cwd)
                if ev_store is not None and ev_store != env_store_path:
                    mismatches.append((ev_store, "written cell evidence"))
                    _emit_parity_store_mismatch(
                        run_id=run_id,
                        env_store_path=env_store_path,
                        env_store_source=env_store_source,
                        target_store_path=ev_store,
                        target_source="written cell evidence",
                        warned_pairs=warned_pairs,
                    )

    parsed = _parse_result_dict(metadata)
    if parsed:
        for key in ("parity_store", "parity_store_root", "evidence_store"):
            val = parsed.get(key)
            raw_store = val.get("path") if isinstance(val, dict) else val
            if isinstance(raw_store, str) and raw_store.strip():
                res_store = _resolve_store_path_arg(raw_store, cwd)
                if res_store is not None and res_store != env_store_path:
                    mismatches.append((res_store, f"result {key}"))
                    _emit_parity_store_mismatch(
                        run_id=run_id,
                        env_store_path=env_store_path,
                        env_store_source=env_store_source,
                        target_store_path=res_store,
                        target_source=f"result {key}",
                        warned_pairs=warned_pairs,
                    )
        for key in ("evidence_path", "manifest_path"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                inferred = _extract_store_from_evidence_path(val, cwd)
                if inferred is not None and inferred != env_store_path:
                    mismatches.append((inferred, f"result {key}"))
                    _emit_parity_store_mismatch(
                        run_id=run_id,
                        env_store_path=env_store_path,
                        env_store_source=env_store_source,
                        target_store_path=inferred,
                        target_source=f"result {key}",
                        warned_pairs=warned_pairs,
                    )

    for out_p in output_paths:
        inferred = _extract_store_from_evidence_path(out_p, cwd)
        if inferred is not None and inferred != env_store_path:
            mismatches.append((inferred, "output evidence path"))
            _emit_parity_store_mismatch(
                run_id=run_id,
                env_store_path=env_store_path,
                env_store_source=env_store_source,
                target_store_path=inferred,
                target_source="output evidence path",
                warned_pairs=warned_pairs,
            )
    return mismatches


def _find_script_path(argv: list[str], cwd: Path) -> Path | None:
    """Extract script path from argv. Returns None if not a file-based script."""
    if not argv:
        return None

    # Look through command wrappers (`env FOO=1 ...`, `timeout 900 ...`, `nice -n 5 ...`):
    # without this the script is never bound, silently skipping sidecar binding, the prereg
    # gate and outcome evaluation (debt #2725).
    wrapped = _strip_wrapper_prefix(argv)
    if wrapped is not None:
        return _find_script_path(wrapped, cwd)

    # If first arg is not python/python3, assume it's the script
    first = argv[0].lower()
    if not any(first.endswith(exe) for exe in ("python", "python3", "uv")):
        candidate = cwd / argv[0] if not Path(argv[0]).is_absolute() else Path(argv[0])
        if candidate.exists() and candidate.suffix == ".py":
            return candidate.resolve()
        return None

    # First arg is python/uv; look for script file in subsequent args
    # Handle: python script.py, python -c "...", python -m module, etc.
    # Also handle: uv run python script.py (skip 'run' and 'python' tokens)
    # Also handle: uv run --prerelease=allow python script.py, uv run --python=3.12 script.py
    # (single `--opt=value` tokens and valueless flags like `uv run --no-sync script.py`),
    # debt #1946 -- every branch below must `continue` its own advance. Previously the
    # "-c"/"-m"/"-W" branch fell through to an unconditional `i += 1` at the bottom of the
    # loop *on top of* its own `i += 2`, advancing by 3 instead of 2 and skipping straight
    # over the script token; the same fallthrough double-advanced every other flag branch
    # too (single-token `--opt`/`--opt=value` flags advanced by 2 instead of 1), silently
    # skipping whatever token followed. Only the passthrough branch's explicit `continue`
    # avoided it, which is why bare `uv run python script.py` never showed the bug.
    _UV_PASSTHROUGH = {"run", "python", "python3"}
    # Options that take their value as the NEXT argv token (python's -c/-m/-W/-X and uv run's
    # value options). Without this, `uv run --with numpy python x.py` would treat `numpy` as
    # the script.
    _VALUE_FLAGS = {
        "-c",
        "-m",
        "-W",
        "-X",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--project",
        "--directory",
        "--python",
        "-p",
        "--extra",
        "--group",
        "--only-group",
        "--no-group",
        "--package",
        "--from",
        "--index",
        "--default-index",
        "--index-url",
        "--extra-index-url",
        "--env-file",
        "--config-file",
        "--cache-dir",
        "--prerelease",
        "--resolution",
    }
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in _UV_PASSTHROUGH:
            i += 1
            continue
        if arg in _VALUE_FLAGS:
            # These take a separate value argument (`-m module`, `-W ignore`,
            # `uv run --with numpy`, `uv run --project .`): skip flag and value.
            i += 2
            continue
        if arg.startswith("-"):
            # Valueless flags (`--no-sync`, `--quiet`) and single-token `--opt=value`
            # flags (`--prerelease=allow`, `--python=3.12`) are both exactly one argv
            # token.
            i += 1
            continue
        # First non-flag arg after python is the script
        candidate = cwd / arg if not Path(arg).is_absolute() else Path(arg)
        if candidate.exists() and candidate.suffix == ".py":
            return candidate.resolve()
        return None
    return None


def _unbound_enforced_scripts(argv: list[str], cwd: Path) -> list[str]:
    """`.py` files named in argv that sit in a sidecar-enforced dir or have an adjacent sidecar.

    Used only for the "script could not be bound" warning, so it must never raise: an invalid
    `[enforcement]` config is reported by the real gate path, not here.
    """
    from bathos.sidecar import find_sidecar

    found: list[str] = []
    for tok in argv:
        if not tok.endswith(".py"):
            continue
        candidate = Path(tok) if Path(tok).is_absolute() else cwd / tok
        if not candidate.is_file():
            continue
        try:
            governed = is_in_enforced_dir(candidate) or find_sidecar(candidate) is not None
        except Exception:
            governed = False
        if governed:
            found.append(str(candidate))
    return found


@dataclasses.dataclass
class ResultEmission:
    """Result of `_read_result_emission`: the JSON text plus provenance for freshness checks.

    `source` is one of:
      - "env_var": the per-run BTH_RESULTS_PATH temp file. Its filename is unique per run id
        (`results_temp_path`) and therefore never pre-exists -- inherently fresh, no mtime
        check needed (`mtime` is always None for this source).
      - "adjacent_fallback": `<script_stem>.bth-results.json` next to the script.
      - "out_fallback": the single registered `--out` JSON path.
      - "none": nothing found, or found but unparseable.

    Sources 2 and 3 are not written fresh per run -- a prior invocation's file can still be
    sitting there when the current run starts. `mtime` (that file's `st_mtime`) lets callers
    on the non-zero-exit path (debt #1977 CRITICAL) refuse to trust a payload that predates
    this run's own subprocess spawn.
    """

    content: str
    source: str
    mtime: float | None


def _read_result_emission(
    env_var_path: Path,
    script_path: Path | None,
    output_paths: list[str] | None = None,
    cwd: Path | None = None,
) -> ResultEmission:
    """
    Read result emission from, in order:
    1. env_var_path (set by BTH_RESULTS_PATH env var)
    2. <script_stem>.bth-results.json adjacent to script (fallback)
    3. a single registered --out JSON path (fallback for scripts that only write
       their result to --out and never to $BTH_RESULTS_PATH — this was the root
       cause of outcome staying 'unknown' for otherwise-passing runs; debt #485/#487/#369)

    Returns a ResultEmission. `content` is "{}" if none exist or none parse as valid JSON.
    """
    # Try env var path first
    if env_var_path.exists():
        try:
            content = env_var_path.read_text()
            # Validate it's valid JSON
            json.loads(content)
            return ResultEmission(content, "env_var", None)
        except (json.JSONDecodeError, OSError):
            return ResultEmission("{}", "none", None)

    # Try fallback path adjacent to script
    if script_path is not None:
        fallback_path = script_path.parent / f"{script_path.stem}.bth-results.json"
        if fallback_path.exists():
            try:
                content = fallback_path.read_text()
                # Validate it's valid JSON
                json.loads(content)
                mtime = fallback_path.stat().st_mtime
                return ResultEmission(content, "adjacent_fallback", mtime)
            except (json.JSONDecodeError, OSError):
                return ResultEmission("{}", "none", None)

    # Try a single registered --out JSON path. Only applied when exactly one
    # candidate exists — with zero or multiple, guessing which one is "the"
    # result file would be more likely to mislead than help.
    if output_paths:
        json_outs = [p for p in output_paths if p.endswith(".json")]
        if len(json_outs) == 1:
            out_path = Path(json_outs[0])
            if not out_path.is_absolute() and cwd is not None:
                out_path = cwd / out_path
            if out_path.exists():
                try:
                    content = out_path.read_text()
                    json.loads(content)
                    mtime = out_path.stat().st_mtime
                    return ResultEmission(content, "out_fallback", mtime)
                except (json.JSONDecodeError, OSError):
                    return ResultEmission("{}", "none", None)

    return ResultEmission("{}", "none", None)


def _result_schema_complete(meta: object, sidecar: Sidecar) -> bool:
    """Did the emitted result payload contain every declared [result_schema] field?

    Only top-level scalar fields count (nested sub-tables, e.g. `[result_schema.provenance]`,
    are TOML sub-dicts rather than a type string and are skipped -- same filter as
    `validate.py`'s dummy-table builder). A sidecar with no scalar result_schema fields at
    all can never be judged "complete" here: there is nothing to verify was actually
    produced, so the exit-code guard falls back to its default (conservative) behavior.
    """
    if not isinstance(meta, dict):
        return False
    # [breakdown] summary columns are emitted only on a clean run's verdict path, so a crashed
    # run never owes them (spec 261026 D1): they do not count toward completeness.
    summary_cols = breakdown_summary_columns(sidecar)
    schema_keys = [
        k for k, v in sidecar.result_schema.items() if isinstance(v, str) and k not in summary_cols
    ]
    if not schema_keys:
        return False
    return all(k in meta for k in schema_keys)


def _error_outcome_for_failed_run(
    prior_outcome: str, prior_reason: str | None, cause: str
) -> tuple[str, str]:
    """Outcome for a run that a post-evaluation step turned into a failure (exit code != 0).

    The stored outcome becomes ``error`` whatever the evaluated label was, so a failed run never
    keeps an outcome. The reason names the cause and the label that would otherwise have been
    recorded, so the evaluated fact is kept. Consequence: a run whose label was ``fail`` (or any
    other non-pass label) and whose outputs are then refused is stored as ``error``, with
    ``fail`` in the reason.
    """
    if prior_outcome == "error":
        return "error", f"{cause}; {prior_reason}" if prior_reason else cause
    reason = f"{cause}; run would otherwise have recorded outcome {prior_outcome!r}"
    if prior_reason:
        reason += f" ({prior_reason})"
    return "error", reason


def _tentative_for_failed_run(sidecar: Sidecar | None, tentative: str | None) -> str | None:
    """A failed run keeps no pass-direction label, not even a tentative one."""
    if tentative == "pass" or (sidecar and tentative in pass_direction_labels(sidecar)):
        return None
    return tentative


def _evaluate_sidecar_outcome(
    sidecar: Sidecar,
    metadata: str,
    resolved_mode: str,
) -> tuple[str, str]:
    """Parse `metadata` and evaluate it against `sidecar`'s outcome conditions.

    Returns (outcome, outcome_error_reason). A malformed condition (SidecarError) is reported
    as outcome="error" with a JSON gate-failure payload as the reason -- never propagated as an
    exception, since a bad SQL fragment must not fail a run whose subprocess otherwise
    succeeded. Any other exception is re-raised, matching the historical behavior of the
    zero-exit-code evaluation path this factors out of.
    """
    out_label, out_reason, _ = _evaluate_sidecar_outcome_with_metadata(
        sidecar, metadata, resolved_mode
    )
    return out_label, out_reason


def _evaluate_sidecar_outcome_with_metadata(
    sidecar: Sidecar,
    metadata: str,
    resolved_mode: str,
) -> tuple[str, str, str]:
    """Evaluate ``[stages.<name>.outcomes]`` then top-level ``[outcomes]``, updating metadata (#7096 P2)."""
    try:
        meta = json.loads(metadata)
    except (json.JSONDecodeError, TypeError):
        meta = {}
    updated_metadata = metadata
    try:
        if getattr(sidecar, "stages", None) and isinstance(meta, dict) and meta:
            st_outcomes, failed_stage = evaluate_stage_outcomes(sidecar, meta)
            if st_outcomes:
                updated_metadata = _with_metadata_key(
                    updated_metadata, "stage_outcomes", st_outcomes
                )
            if failed_stage is not None:
                updated_metadata = _with_metadata_key(
                    updated_metadata, "failed_stage", failed_stage
                )
        return evaluate_outcome(sidecar, meta), "", updated_metadata
    except SidecarError as e:
        payload = _gate_failure_payload(
            error_code=GateErrorCode.OUTCOME_EVALUATION_ERROR,
            phase="post_execution",
            errors=[str(e)],
            agent_mode=resolved_mode,
        )
        event("run.error", phase="evaluate", exc_type=type(e).__name__, exc_msg=str(e))
        return "error", json.dumps(dataclasses.asdict(payload)), updated_metadata
    except Exception as e:
        event("run.error", phase="evaluate", exc_type=type(e).__name__, exc_msg=str(e))
        raise


def _resolve_run_epistemic_class(
    sidecar: Sidecar | None,
    script_path: Path | None,
    catalog_dir: Path,
) -> str | None:
    """Epistemic class stored on the run at start (spec §3.1). None when there is no sidecar.

    An invalid new-stem shape (``resolve_epistemic_class`` returns None) fails closed to
    ``confirmatory``. The prior-run lookup is only needed for an exploration/calibration stage,
    where it decides between ``legacy`` and an invalid shape; every other stage ignores it.
    """
    if sidecar is None:
        return None
    needs_lookup = sidecar.stage_name_raw in ("exploration", "calibration")
    stem_has_runs = (
        script_path is not None and needs_lookup and _stem_has_prior_runs(script_path, catalog_dir)
    )
    resolved = resolve_epistemic_class(sidecar, stem_has_prior_runs=stem_has_runs)
    return resolved if resolved is not None else "confirmatory"


_INTERNAL_METADATA_KEYS = frozenset(
    {
        "pushed_gate",
        "requires_waiver",
        "derived_from_observation",
        "holdout",
        "holdout_verified",
        "sanity_check",
        "outcome_values",
        "run_label",
        "metadata",
        "warnings",
        "bathos",
        "parity_regime",
        "parity_scope",
        "port_provenance",
    }
)


def _sidecar_port_provenance_dict(sidecar: Sidecar | None) -> dict[str, Any] | None:
    """Serialize `[port_provenance]` for Run.metadata persistence (#2314, D1)."""
    if sidecar is None or getattr(sidecar, "port_provenance", None) is None:
        return None
    pp = sidecar.port_provenance
    assert pp is not None

    def _entry_dict(entry: Any) -> dict[str, Any]:
        d: dict[str, Any] = {}
        for key in (
            "module",
            "upstream",
            "relationship",
            "revision",
            "licence",
            "licence_sha256",
            "waiver_reason",
            "cleanroom_record_id",
        ):
            val = str(getattr(entry, key, "") or "").strip()
            if val:
                d[key] = val
        rus = getattr(entry, "read_upstream_source", None)
        if rus is not None:
            d["read_upstream_source"] = bool(rus)
        return d

    out = _entry_dict(pp)
    mods = [_entry_dict(m) for m in (getattr(pp, "modules", ()) or ())]
    mods = [m for m in mods if m]
    if mods:
        out["modules"] = mods
    return out or None


def _sidecar_parity_scope_dict(sidecar: Sidecar | None) -> dict[str, str]:
    """Extract non-empty `[parity]` non-record scope fields (`#2322`) for Run metadata."""
    if sidecar is None or sidecar.parity_record:
        return {}
    scope: dict[str, str] = {}
    if sidecar.parity_comparison_kind:
        scope["comparison_kind"] = sidecar.parity_comparison_kind
    if sidecar.parity_layer_under_test:
        scope["layer_under_test"] = sidecar.parity_layer_under_test
    if sidecar.parity_oracle:
        scope["oracle"] = sidecar.parity_oracle
    return scope


def extract_numeric_outcome_values(
    result: object,
    sidecar: Sidecar | None = None,  # noqa: ARG001
) -> dict[str, int | float]:
    """Extract finite numeric values from an emitted result JSON object (#2218).

    Booleans (``isinstance(True, int)`` in Python) and non-finite floats (NaN/inf)
    are excluded. Nested dicts are flattened using dotted keys (e.g. ``metrics.loss``).
    Internal bathos envelope keys are skipped so only measured values are emitted.
    """
    if not isinstance(result, dict):
        return {}

    extracted: dict[str, int | float] = {}

    def _walk(obj: dict, prefix: str = "") -> None:
        for key, val in obj.items():
            if not prefix and key in _INTERNAL_METADATA_KEYS:
                continue
            dotted = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(val, dict):
                _walk(val, dotted)
            elif isinstance(val, bool):
                continue
            elif isinstance(val, int) or (isinstance(val, float) and math.isfinite(val)):
                extracted[dotted] = val

    _walk(result)
    return extracted


def _resolve_explicit_run_label(tags: list[str] | None) -> str:
    """Resolve an explicit planned run label from ``BTH_RUN_LABEL`` or ``tags`` (#2220)."""
    env_label = (os.environ.get("BTH_RUN_LABEL") or "").strip()
    if env_label:
        return env_label
    for tag in tags or ():
        for prefix in ("planned_run_label:", "run_label:", "planned_run:"):
            if tag.startswith(prefix):
                val = tag[len(prefix) :].strip()
                if val:
                    return val
    return ""


def _parse_result_dict(metadata: str) -> dict:
    """Parse the result payload; anything that is not a JSON object reads as an empty result."""
    try:
        parsed = json.loads(metadata) if metadata else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _merge_prereg_anchor(metadata: str, anchor: dict[str, object]) -> str:
    """Put the run's prereg anchor into the metadata, whatever the script's result is (WP19).

    An object gets ``prereg_anchor`` set, overwriting any key of that name the script wrote. A
    non-object result (a list, a string, invalid JSON) is kept under ``script_result`` beside the
    anchor, so the anchor is never dropped and the script cannot remove or replace it.
    """
    try:
        parsed: object = json.loads(metadata) if metadata else {}
    except (json.JSONDecodeError, TypeError):
        parsed = metadata
    if isinstance(parsed, dict):
        parsed["prereg_anchor"] = anchor
        return json.dumps(parsed)
    return json.dumps({"prereg_anchor": anchor, "script_result": parsed})


def _merge_parity_regime(metadata: str, parity_regime: dict[str, Any]) -> str:
    """Unconditionally merge `parity_regime` into metadata, surviving non-dict/string payloads."""
    try:
        parsed: object = json.loads(metadata) if metadata else {}
    except (json.JSONDecodeError, TypeError):
        parsed = metadata
    if isinstance(parsed, dict):
        parsed["parity_regime"] = dict(parity_regime)
        return json.dumps(parsed)
    return json.dumps({"parity_regime": dict(parity_regime), "script_result": parsed})


def _with_metadata_key(
    metadata: str,
    key: str,
    value: object,
    *,
    append: bool = False,
    preserve_non_dict: bool = False,
) -> str:
    """Return `metadata` with `key` set (or `value` appended to a list at `key`).

    When ``preserve_non_dict=False`` (default), a payload that is not a JSON object is returned
    untouched. When ``preserve_non_dict=True``, a non-object JSON payload is preserved under
    ``"result"`` alongside ``key``.
    """
    try:
        parsed: object = json.loads(metadata) if metadata else {}
    except (json.JSONDecodeError, TypeError):
        if not preserve_non_dict:
            return metadata
        return json.dumps({"result": metadata, key: [value] if append else value})
    if not isinstance(parsed, dict):
        if not preserve_non_dict:
            return metadata
        return json.dumps({"result": parsed, key: [value] if append else value})
    if append:
        existing = parsed.get(key)
        items = list(existing) if isinstance(existing, list) else []
        items.append(value)
        parsed[key] = items
    else:
        parsed[key] = value
    return json.dumps(parsed)


def _without_metadata_keys(metadata: str, *keys: str) -> str:
    """Return `metadata` with runner-owned *keys* stripped if it is a JSON object."""
    try:
        parsed = json.loads(metadata) if metadata else {}
    except (json.JSONDecodeError, TypeError):
        return metadata
    if not isinstance(parsed, dict):
        return metadata
    changed = False
    for key in keys:
        if key in parsed:
            del parsed[key]
            changed = True
    return json.dumps(parsed) if changed else metadata


def _sanity_failures(sanity_exprs: list[str], result: dict) -> list[str]:
    """Return ``sanity:<expr>`` for each `[observe].sanity` entry that is false, NULL, or unevaluable.

    Evaluated exactly as outcome conditions are (`single_row_projection` over the result dict,
    DuckDB ``SELECT (<expr>)``). A missing field raises in DuckDB and counts as a failure, as
    does an empty result: nothing was measured, so no instrument check can have passed.
    """
    failures: list[str] = []
    if not sanity_exprs:
        return failures
    if not result:
        return [f"sanity:{expr}" for expr in sanity_exprs]
    con = duckdb.connect(":memory:")
    try:
        for expr in sanity_exprs:
            ok = False
            try:
                rows = con.execute(
                    f"SELECT ({expr}) FROM (SELECT {single_row_projection(result)})"
                ).fetchall()
                value = rows[0][0] if rows else None
                ok = value is not None and bool(value)
            except Exception as e:
                logger.debug(f"sanity expression {expr!r} did not evaluate: {e}")
            if not ok:
                failures.append(f"sanity:{expr}")
    finally:
        con.close()
    return failures


def _apply_observation_precedence(
    sidecar: Sidecar,
    epistemic_class: str,
    metadata: str,
    bth_output_dir: Path,
    resolved_mode: str,
) -> tuple[str, str, str | None, str]:
    """Outcome precedence for exploratory and calibrating runs that exited 0 (spec §3.2, rows 3-5).

    Returns (outcome, outcome_error_reason, tentative_outcome, metadata). A failed sanity check
    short-circuits to ``invalid_measurement`` with no tentative label. Otherwise the run is
    ``observed``, and any `[outcomes]` label is kept as ``tentative_outcome`` only. A declared
    `[observe].outputs` file that is missing is a warning in metadata and changes nothing else.
    """
    observe = sidecar.observe
    if epistemic_class == "exploratory" and observe is not None and observe.sanity:
        failures = _sanity_failures(observe.sanity, _parse_result_dict(metadata))
        if failures:
            reason = "; ".join(failures)
            metadata = _with_metadata_key(metadata, "sanity_failed", reason)
            return "invalid_measurement", reason, None, metadata

    if epistemic_class == "exploratory" and observe is not None and observe.outputs:
        present = {p.name for p in bth_output_dir.rglob("*") if p.is_file()}
        for name in observe.outputs:
            if name not in present:
                metadata = _with_metadata_key(
                    metadata, "warnings", f"missing_output:{name}", append=True
                )

    tentative: str | None = None
    reason = ""
    if sidecar.outcomes or getattr(sidecar, "stages", None):
        tentative, reason, metadata = _evaluate_sidecar_outcome_with_metadata(
            sidecar, metadata, resolved_mode
        )
        if tentative != "error":
            reason = ""
    return "observed", reason, tentative, metadata


def _unresolved_outcome_warning(
    sidecar: Sidecar,
    outcome: str,
    outcome_error_reason: str,
    emission_source: str,
    output_paths: list[str],
    *,
    epistemic_class: str | None = None,
) -> str | None:
    """One-line stderr WARNING for a sidecar run that finished with exit 0 but whose outcome is
    'unknown' or 'error', or None when there is nothing to say (debt #2343/#2241/#2244/#3326).

    Never changes the exit code -- it only stops the condition from being silent. A result file
    that was found but matched no outcome condition is reported too, with a distinct reason.
    """
    if outcome not in ("unknown", "error"):
        return None
    if not sidecar.outcomes:
        if epistemic_class in ("exploratory", "calibrating"):
            return None
        return (
            f"WARNING: outcome {outcome!r} (exit code left at 0): sidecar declares no [outcomes] "
            "branches, so no verdict could be evaluated."
        )
    if outcome in sidecar.outcomes and not outcome_error_reason:
        # The user declared this label ([outcomes.unknown] / [outcomes.error]) and it matched.
        return None
    if outcome == "error":
        try:
            parsed = json.loads(outcome_error_reason)
            errors = parsed.get("errors") if isinstance(parsed, dict) else None
            detail = "; ".join(str(e) for e in errors) if errors else outcome_error_reason
        except (json.JSONDecodeError, TypeError, AttributeError):
            detail = outcome_error_reason
        return (
            f"WARNING: outcome 'error' (exit code left at 0): {detail or 'no reason recorded'}. "
            "Fix the [outcomes] condition in the sidecar, or check the result file it is "
            "evaluated against."
        )
    json_outs = [p for p in output_paths if p.endswith(".json")]
    if emission_source == "none" and len(json_outs) > 1:
        return (
            "WARNING: outcome 'unknown': no result was written to $BTH_RESULTS_PATH and "
            f"{len(json_outs)} --out JSON files were registered ({', '.join(json_outs)}); "
            "bathos will not guess which one is the result. Pass a single "
            "--output-paths <result.json>, or write the result to $BTH_RESULTS_PATH."
        )
    if emission_source == "none":
        return (
            "WARNING: outcome 'unknown': no usable result file was found, so the sidecar "
            "[outcomes] could not be evaluated. Pass --output-paths <result.json>, or write the "
            "result JSON to $BTH_RESULTS_PATH."
        )
    return (
        f"WARNING: outcome 'unknown': a result was read (from {emission_source}) but no [outcomes] "
        "condition matched it. Add a catch-all outcome or check the result fields."
    )


def _emit_unresolved_outcome_warning(
    outcome_label: str,
    reason: str,
    warning_text: str,
) -> None:
    """Emit telemetry + stderr WARNING + MCP advisory for an unresolved/error outcome."""
    event("run.outcome_unresolved", outcome=outcome_label, reason=reason)
    msg = warning_text[len("WARNING: ") :] if warning_text.startswith("WARNING: ") else warning_text
    _advise("outcome_unresolved", msg, outcome=outcome_label, reason=reason)


def _bookkeeping_roots(script_path: Path | None, cwd: Path) -> list[Path]:
    """Distinct repo roots whose bookkeeping ignores must hold: the script's checkout, then cwd's.

    They differ when a run is launched from another repo than its script (backlog #5609).
    """
    roots: list[Path] = []
    for start in (script_path.parent if script_path is not None else None, cwd):
        if start is None:
            continue
        root = git_repo_root(start)
        if root is not None and root.resolve() not in [r.resolve() for r in roots]:
            roots.append(root)
    return roots


_LEGACY_BOOKKEEPING_WARNED = False


def _warn_legacy_bookkeeping_once(root: Path) -> None:
    """One stderr warning per process when the script's repo tracks the manifest or holds untracked locks.

    Two bounded git calls, never a filesystem walk (spec 261026 P3). Names the command that cleans each up.
    """
    global _LEGACY_BOOKKEEPING_WARNED  # noqa: PLW0603 - once per process by design
    if _LEGACY_BOOKKEEPING_WARNED:
        return
    _LEGACY_BOOKKEEPING_WARNED = True
    manifest_rel = ".bth/refs/manifest.jsonl"
    try:
        tracked = (
            subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", manifest_rel],
                cwd=root,
                capture_output=True,
                timeout=30,
            ).returncode
            == 0
        )
        others = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "--", "*.bth.lock.toml"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return
    if tracked:
        print(
            f"warning: {manifest_rel} is tracked in {root}, so every run modifies it. `bth lock untrack` "
            "stages its removal (caveat: G31 clean-run proof reads this file per worktree; the command "
            "prints the consequences).",
            file=sys.stderr,
        )
    if others:
        print(
            f"warning: {len(others)} untracked *.bth.lock.toml file(s) in {root} from earlier runs. "
            "`bth lock relocate` classifies them and gives each a lock ref; it never deletes.",
            file=sys.stderr,
        )


def _safe_component(text: str) -> str:
    """One path component from ``text``: separators, ``..``, absolute prefixes and other odd characters become ``_``."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", text or "")
    cleaned = cleaned.lstrip(".") or "_"
    return cleaned


def _write_lock_fallback(lock_dir: Path, project_slug: str, run_id: str, body: bytes) -> Path:
    """Atomically write the lock to ``<lock_dir>/<project_slug>/<run_id>.bth.lock.toml``; never into the tree.

    The slug and run id are sanitised to single path components and the final path is checked to lie under
    ``lock_dir``, so a hostile or odd slug (``../..``, an absolute path) cannot write elsewhere.
    """
    root = lock_dir.resolve()
    target = (
        root / _safe_component(project_slug) / f"{_safe_component(run_id)}.bth.lock.toml"
    ).resolve()
    if not target.is_relative_to(root):
        raise OSError(f"lock path {target} escapes lock_dir {root}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(body)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def _write_manifest(
    run: Run,
    sidecar_path: Path | None,
    sidecar_sha256: str,
    catalog_dir: Path,
    *,
    repo_root: Path | None = None,
    lock_location: str | None = None,
    lock_dir: Path | str | None = None,
    cwd: Path | None = None,
) -> tuple[str, str]:
    """Write the pre-execution lock and return (manifest_sha256, manifest_path).

    ``lock_location = "git"`` (default) stores the lock as a commit under
    ``refs/bathos/locks/<run_id>`` in the sidecar's repo and returns a ``git:`` URI as the path
    (see :mod:`bathos.lock_ref`). ``"tree"`` writes ``<sidecar_dir>/<stem>.<run_id>.bth.lock.toml``
    as before. When the ref path is unavailable (no repo, sentinel hash, sidecar outside the repo,
    or a failed write/read-back) the lock goes to ``<lock_dir>/<project_slug>/<run_id>.bth.lock.toml``
    and ``ref_error`` names why; it is never written beside the sidecar in that case. Settings come
    from :func:`bathos.lock_config.resolve_lock_settings` and a malformed config raises
    ``LockConfigError``. Emits ``run.lock_written``.

    Returns:
        Tuple of (manifest_sha256 hex string, manifest_path: absolute path or ``git:`` URI)

    Raises:
        RuntimeError if the lock cannot be placed anywhere in --agent-mode autonomous; logs a
        warning and returns ("", "") otherwise.
    """
    import hashlib
    from datetime import UTC, datetime

    if sidecar_path is None:
        return "", ""

    settings = resolve_lock_settings(
        lock_location=lock_location,
        lock_dir=lock_dir,
        cwd=cwd,
        catalog_dir=catalog_dir,
        tolerate_malformed_project_config=True,  # same contract as the up-front resolution in _run_script_impl
    )
    manifest_filename = f"{sidecar_path.stem}.{run.id}.bth.lock.toml"
    manifest_path = sidecar_path.parent / manifest_filename

    manifest_content = (
        f"# {sidecar_path.stem}.{run.id}.bth.lock.toml — written at run time, never modified\n"
        f"[manifest]\n"
        f'written_at = "{datetime.now(UTC).isoformat()}"\n'
        f'sidecar_sha256 = "{sidecar_sha256}"\n'
        f'sidecar_path = "{str(sidecar_path.resolve())}"\n'
        f'git_sha = "{run.git_hash}"\n'
        f'script_sha256 = "{run.script_sha256}"\n'
        f'run_id = "{run.id}"\n'
        # No agent_id key: TOML has no null, and `agent_id = null` made this file
        # unparseable (debt 2318). Absent means "no agent recorded".
    )
    body = manifest_content.encode("utf-8")
    manifest_sha = hashlib.sha256(body).hexdigest()

    if settings.lock_location == "tree":
        try:
            manifest_path.write_text(manifest_content)
            event(
                "run.lock_written",
                run_uuid=run.id,
                location="tree",
                ref_error=None,
                parentless=False,
                layers=settings.layers,
            )
            return manifest_sha, str(manifest_path.resolve())
        except Exception as e:
            if run.agent_mode == "autonomous":
                raise RuntimeError(f"Failed to write manifest: {e}") from e
            logger.warning(f"Failed to write manifest {manifest_path}: {e}")
            return "", ""

    # lock_location == "git": the commit-ref path, with a fallback directory outside the tree.
    choice = select_lock_repo(sidecar_path, run.git_hash, root=repo_root)
    ref_error = choice.ref_error
    if choice.root is not None:
        try:
            result = write_lock_ref(
                choice.root,
                run.git_hash,
                run.id,
                choice.lock_relpath(sidecar_path.stem, run.id),
                body,
            )
        except Exception as e:  # bookkeeping must not fail a run: fall back, and say why
            ref_error = f"ref_write_failed: {e}"
        else:
            event(
                "run.lock_written",
                run_uuid=run.id,
                location="ref",
                ref_error=None,
                parentless=result.parentless,
                layers=settings.layers,
            )
            return manifest_sha, result.uri

    if settings.lock_dir is not None:
        try:
            target = _write_lock_fallback(settings.lock_dir, run.project_slug, run.id, body)
        except Exception as e:
            ref_error = f"{ref_error}; fallback_write_failed: {e}"
        else:
            event(
                "run.lock_written",
                run_uuid=run.id,
                location="fallback",
                ref_error=ref_error,
                parentless=False,
                layers=settings.layers,
            )
            return manifest_sha, str(target)
    else:
        ref_error = f"{ref_error}; lock_dir disabled"

    if run.agent_mode == "autonomous":
        raise RuntimeError(f"Failed to write manifest: {ref_error}")
    logger.warning(f"Lock for run {run.id} not written: {ref_error}")
    print(
        f"warning: no lock was written for run {run.id[:8]} ({ref_error}); its manifest_sha256 and "
        "manifest_path are empty, so the run cannot be verified against a lock.",
        file=sys.stderr,
    )
    event(
        "run.lock_written",
        run_uuid=run.id,
        location="none",
        ref_error=ref_error,
        parentless=False,
        layers=settings.layers,
    )
    return "", ""


@dataclasses.dataclass
class DifferentialResult:
    """Outcome of the [differential] instrument-sensitivity pre-flight (debt #1071)."""

    ok: bool
    off_metadata: str
    on_metadata: str
    effect: float | None
    reason: str


def _run_differential_preflight(
    differential: DifferentialBlock,
    argv: list[str],
    cwd: Path,
    base_env: dict,
    results_temp_dir: Path,
    run_id: str,
) -> DifferentialResult:
    """Run `argv` once with the [differential] knob set to `off`, once to `on`, and assert
    the results `expect` (differ / are identical).

    Neither sub-execution becomes a catalogued Run row -- they are plumbing to prove the
    measurement can detect a real effect, not scientific results in their own right, and
    would otherwise pollute `bth ls`/first-of-kind/residual-rate logic that assumes every
    catalog Run is a real experiment attempt.
    """

    def _run_phase(value: str, phase: str, results_path: Path, output_dir: Path) -> dict:
        env = base_env.copy()
        env["BTH_RESULTS_PATH"] = str(results_path)
        output_dir.mkdir(parents=True, exist_ok=True)
        env["BTH_OUTPUT_DIR"] = str(output_dir)
        env["BTH_DIFFERENTIAL_KNOB"] = differential.knob
        env["BTH_DIFFERENTIAL_VALUE"] = value
        env["BTH_DIFFERENTIAL_PHASE"] = phase
        proc = subprocess.Popen(argv, cwd=cwd, env=env)
        exit_code = proc.wait()
        raw = _read_result_emission(results_path, None, None).content
        try:
            meta = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            meta = {}
        results_path.unlink(missing_ok=True)
        return {"exit_code": exit_code, "metadata": meta, "raw": raw}

    off_path = results_temp_dir / f"{run_id}.differential-off.bth-results.json"
    on_path = results_temp_dir / f"{run_id}.differential-on.bth-results.json"
    off_output_dir = results_temp_dir / f"{run_id}.differential-off-outputs"
    on_output_dir = results_temp_dir / f"{run_id}.differential-on-outputs"

    off_result = _run_phase(differential.off, "off", off_path, off_output_dir)
    on_result = _run_phase(differential.on, "on", on_path, on_output_dir)

    # A crashed arm (debt #1939) must never be masked by metadata that happens to "differ"
    # (e.g. a crashed arm emitting no results at all trivially differs from a healthy one).
    # Check exit codes before touching the metadata at all -- a nonzero exit on either arm
    # means the pre-flight measured nothing, so it always fails, regardless of `expect`.
    failed_phases = [
        (phase, result["exit_code"])
        for phase, result in (("off", off_result), ("on", on_result))
        if result["exit_code"] != 0
    ]
    if failed_phases:
        reason = (
            f"[differential] knob={differential.knob!r} off={differential.off!r} "
            f"on={differential.on!r} — "
            + "; ".join(f"{phase} arm exited with code {code}" for phase, code in failed_phases)
        )
        return DifferentialResult(
            ok=False,
            off_metadata=off_result["raw"],
            on_metadata=on_result["raw"],
            effect=None,
            reason=reason,
        )

    effect: float | None = None
    if differential.metric:
        off_val = off_result["metadata"].get(differential.metric)
        on_val = on_result["metadata"].get(differential.metric)
        is_numeric = (
            isinstance(off_val, (int, float))
            and not isinstance(off_val, bool)
            and isinstance(on_val, (int, float))
            and not isinstance(on_val, bool)
        )
        if is_numeric:
            effect = abs(float(on_val) - float(off_val))
            differs = effect >= (differential.min_effect or 0.0)
        else:
            differs = off_val != on_val
    else:
        differs = json.dumps(off_result["metadata"], sort_keys=True) != json.dumps(
            on_result["metadata"], sort_keys=True
        )

    ok = differs if differential.expect == "differs" else not differs

    reason = ""
    if not ok:
        reason = (
            f"[differential] knob={differential.knob!r} expect={differential.expect!r} "
            f"off={differential.off!r} on={differential.on!r}"
        )
        if differential.metric:
            reason += (
                f" metric={differential.metric!r} effect={effect!r} "
                f"min_effect={differential.min_effect!r}"
            )
        reason += f" — invariant did not fire (differs={differs})"

    return DifferentialResult(
        ok=ok,
        off_metadata=off_result["raw"],
        on_metadata=on_result["raw"],
        effect=effect,
        reason=reason,
    )


@dataclasses.dataclass
class SanityPreflightResult:
    """Outcome of the confirmatory `[sanity]` synthetic-ground-truth pre-flight (spec 260707 §7)."""

    ok: bool
    violated: list[str]
    reason: str
    cached: bool = False


def _has_cached_sanity_pass(catalog_dir: Path, script_sha256: str, sidecar_sha256: str) -> bool:
    """Return True if a prior non-invalid run with identical script+sidecar SHAs passed `[sanity]`."""
    if not script_sha256 or not sidecar_sha256:
        return False

    def _meta_passed(meta_str: str | None, outcome: str | None) -> bool:
        if outcome == "invalid_measurement" or not meta_str:
            return False
        parsed = _parse_result_dict(meta_str)
        sc_info = parsed.get("sanity_check")
        return (
            isinstance(sc_info, dict)
            and sc_info.get("status") in ("passed", "cached")
            and sc_info.get("sidecar_sha256") == sidecar_sha256
        )

    try:
        from bathos.catalog import read_runs

        for r in read_runs(catalog_dir):
            if r.script_sha256 == script_sha256 and _meta_passed(r.metadata, r.outcome):
                return True
    except Exception as exc:
        logger.debug("Cool sanity preflight cache check failed: %s", exc)

    try:
        from bathos.index import catalog_readable, connect_read

        if catalog_readable(catalog_dir):
            db = connect_read(catalog_dir, read_only=True, wire_validity=False)
            try:
                rows = db.execute(
                    "SELECT metadata, outcome FROM runs WHERE script_sha256 = ?",
                    [script_sha256],
                ).fetchall()
                for meta_str, outcome in rows:
                    if _meta_passed(meta_str, outcome):
                        return True
            finally:
                db.close()
    except Exception as exc:
        logger.debug("Warm sanity preflight cache check failed: %s", exc)
    return False


def _run_sanity_preflight(
    sanity: SanityBlock,
    argv: list[str],
    cwd: Path,
    base_env: dict,
    results_temp_dir: Path,
    run_id: str,
    *,
    catalog_dir: Path,
    script_sha256: str,
    sidecar_sha256: str,
) -> SanityPreflightResult:
    """Run `[*argv, *sanity.argv_suffix]` and assert every `[sanity.assertions.*]` holds."""
    if _has_cached_sanity_pass(catalog_dir, script_sha256, sidecar_sha256):
        return SanityPreflightResult(ok=True, violated=[], reason="", cached=True)

    sanity_path = results_temp_dir / f"{run_id}.sanity.bth-results.json"
    sanity_output_dir = results_temp_dir / f"{run_id}.sanity-outputs"
    sanity_output_dir.mkdir(parents=True, exist_ok=True)

    env = base_env.copy()
    env["BTH_RESULTS_PATH"] = str(sanity_path)
    env["BTH_OUTPUT_DIR"] = str(sanity_output_dir)
    env["BTH_SANITY_CHECK"] = "1"

    sanity_argv = [*argv, *sanity.argv_suffix]
    proc = subprocess.Popen(sanity_argv, cwd=cwd, env=env)
    exit_code = proc.wait()
    raw = _read_result_emission(sanity_path, None, None).content
    sanity_path.unlink(missing_ok=True)

    if exit_code != 0:
        return SanityPreflightResult(
            ok=False,
            violated=[],
            reason=(f"[sanity] pre-flight command {sanity_argv!r} exited with code {exit_code}"),
        )

    meta = _parse_result_dict(raw)
    violated = evaluate_sanity_assertions(sanity, meta)
    if violated:
        return SanityPreflightResult(
            ok=False,
            violated=violated,
            reason=f"[sanity] assertions failed: {', '.join(violated)}",
        )
    return SanityPreflightResult(ok=True, violated=[], reason="")


def _is_ephemeral_path(path: str) -> bool:
    """Return True if path resolves under a system temp directory."""
    p = Path(path)
    temp_root = Path(tempfile.gettempdir()).resolve()
    try:
        p.resolve().relative_to(temp_root)
        return True
    except ValueError:
        pass
    for root in (Path("/tmp"), Path("/var/tmp")):
        if root.exists():
            try:
                p.resolve().relative_to(root.resolve())
                return True
            except ValueError:
                pass
    return False


def _portable_sidecar_path(path: Path, cwd: Path) -> str:
    """Return a workspace-relative POSIX sidecar path when inside a repo/project root, else str(path)."""
    from bathos.workspace import resolve_workspace

    resolved = path.resolve()
    for start in (resolved.parent, cwd):
        ws = resolve_workspace(start)
        if ws.source == "cwd":
            continue
        try:
            return resolved.relative_to(ws.fs_root.resolve()).as_posix()
        except ValueError:
            continue
    return str(path)


_REAL_INPUT_EXACT_FLAGS: frozenset[str] = frozenset(
    {
        "--real",
        "--real-dir",
        "--real_dir",
        "--real-data",
        "--real_data",
        "--real-data-dir",
        "--real_data_dir",
        "--real-path",
        "--real_path",
        "--real-inputs",
        "--real_inputs",
        "--real-input",
        "--real_input",
        "--input",
        "--inputs",
        "--input-dir",
        "--input_dir",
        "--input-path",
        "--input_path",
        "--input-file",
        "--input_file",
        "--data-dir",
        "--data_dir",
        "--data-path",
        "--data_path",
        "--dataset",
        "--dataset-dir",
        "--dataset_dir",
    }
)
_REAL_INPUT_PREFIXES: tuple[str, ...] = (
    "--real-",
    "--real_",
    "--input-",
    "--input_",
    "--data-",
    "--data_",
    "--dataset-",
    "--dataset_",
)


def _detect_synthetic_and_real_input_flags(argv: list[str]) -> tuple[bool, list[str]]:
    """Detect ``--synthetic`` and real input-path CLI flags in ``argv`` (#6872)."""
    tokens = argv[1:] if len(argv) > 1 else []
    has_synthetic = False
    real_flags: list[str] = []
    for tok in tokens:
        if tok == "--synthetic":
            has_synthetic = True
            continue
        if tok.startswith("--synthetic="):
            val = tok.split("=", 1)[1].strip().lower()
            if val in ("1", "true", "yes", "on"):
                has_synthetic = True
            continue
        flag_name = tok.split("=", 1)[0] if "=" in tok else tok
        if not flag_name.startswith("--"):
            continue
        if flag_name in _REAL_INPUT_EXACT_FLAGS or flag_name.startswith(_REAL_INPUT_PREFIXES):
            if "=" in tok and not tok.split("=", 1)[1].strip():
                continue
            if flag_name not in real_flags:
                real_flags.append(flag_name)
    return has_synthetic, real_flags


def _check_synthetic_cli_guard(sidecar: Sidecar | None, argv: list[str]) -> None:
    """Fail closed if ``synthetic = 'bool'`` is declared and ``--synthetic`` is passed with real
    input-path flags (#6872).
    """
    if sidecar is None or sidecar.result_schema.get("synthetic") != "bool":
        return
    has_synthetic, real_flags = _detect_synthetic_and_real_input_flags(argv)
    if has_synthetic and real_flags:
        from bathos.errors import SyntheticGuardError

        raise SyntheticGuardError(
            f"--synthetic cannot be passed alongside real input-path flag(s) "
            f"({', '.join(real_flags)}) when [result_schema] declares synthetic = 'bool'."
        )


def _stream_redirect_targets(stream: object, fd_num: int) -> list[str]:
    """Return file paths that ``stream`` or OS file descriptor ``fd_num`` is redirected to, if any."""
    targets: list[str] = []
    fds: list[int] = [fd_num]
    try:
        fileno_fn = getattr(stream, "fileno", None)
        if callable(fileno_fn):
            stream_fd = fileno_fn()
            if isinstance(stream_fd, int) and stream_fd >= 0 and stream_fd not in fds:
                fds.append(stream_fd)
    except Exception as exc:
        logger.debug("Could not inspect stream fileno for fd %d: %s", fd_num, exc)
    for fd in fds:
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        proc_fd = Path(f"/proc/self/fd/{fd}")
        try:
            if proc_fd.is_symlink():
                link_target = os.readlink(proc_fd)
                if link_target.endswith(" (deleted)"):
                    link_target = link_target[: -len(" (deleted)")]
                if link_target and link_target not in targets:
                    targets.append(link_target)
        except OSError:
            pass
    name = getattr(stream, "name", None)
    if (
        isinstance(name, str)
        and name
        and not (name.startswith("<") and name.endswith(">"))
        and name not in targets
    ):
        targets.append(name)
    return targets


def _check_outputs_write_isolation(
    *,
    declared_roots: list[str],
    fs_root: Path,
    cwd: Path,
    argv: list[str],
    catalog_dir: Path,
    lock_dir: Path | None,
) -> None:
    """Refuse fail-closed if redirected stdout/stderr or runner-managed log paths resolve inside
    a declared ``[outputs]`` root (#6870).
    """
    from bathos.errors import OutputWriteIsolationError
    from bathos.output_tiers.reference import extract_log_flag_paths, path_in_declared_roots

    if not declared_roots:
        return

    candidates: list[tuple[str, Path]] = []
    for stream_name, stream_obj, fd_num in (
        ("redirected stdout", sys.stdout, 1),
        ("redirected stderr", sys.stderr, 2),
    ):
        for target in _stream_redirect_targets(stream_obj, fd_num):
            p = Path(target)
            candidates.append((stream_name, p if p.is_absolute() else (cwd / p)))

    for flag, val in extract_log_flag_paths(argv[1:] if len(argv) > 1 else ()):
        p = Path(val)
        candidates.append((f"CLI flag {flag}", p if p.is_absolute() else (cwd / p)))

    candidates.append(("catalog_dir", catalog_dir))
    candidates.append(("runner temp dir", Path(tempfile.gettempdir())))
    candidates.append(("project run log (.bth/log)", fs_root / ".bth" / "log"))
    if lock_dir is not None:
        candidates.append(("lock_dir", lock_dir))

    for env_key in (
        "BTH_RESULTS_PATH",
        "BTH_PROGRESS_PATH",
        "BTH_TELEMETRY_DIR",
        "BTH_SHADOW_LOG_DIR",
        "BTH_LOG_DIR",
        "SLURM_JOB_STDOUT",
        "SLURM_JOB_STDERR",
    ):
        env_val = (os.environ.get(env_key) or "").strip()
        if env_val:
            p = Path(env_val)
            candidates.append((f"${env_key}", p if p.is_absolute() else (cwd / p)))

    for source_label, cand_path in candidates:
        matched_root = path_in_declared_roots(cand_path, declared_roots, fs_root)
        if matched_root is not None:
            raise OutputWriteIsolationError(
                f"{source_label} ({cand_path}) resolves inside declared [outputs] root "
                f"{matched_root!r}; redirect logs and runner-managed paths outside [outputs] roots "
                "to preserve write isolation."
            )


def _is_remote_launch_context(cwd: Path) -> bool:
    """True when running under a remote launch context requiring runtime output binding."""
    if os.environ.get("BTH_REMOTE_LAUNCH") == "1" or os.environ.get("BTH_REQUIRE_OUTPUTS") == "1":
        return True
    if (cwd / ".bth" / "remote_launch").exists():
        return True
    try:
        from bathos.workspace import resolve_workspace

        ws_root = resolve_workspace(cwd).fs_root
        if (ws_root / ".bth" / "remote_launch").exists():
            return True
    except Exception as exc:
        logger.debug("Could not resolve workspace for remote launch check: %s", exc)
    return False


def _cache_sidecar_bytes(sidecar_path: Path, sidecar_sha256: str) -> None:
    """Best-effort content-addressed cache of raw sidecar TOML under ~/.bth/sidecar-cache/<sha[:2]>/."""
    if not sidecar_sha256:
        return
    try:
        cache_dir = Path.home() / ".bth" / "sidecar-cache" / sidecar_sha256[:2]
        cache_file = cache_dir / f"{sidecar_sha256}.bth.toml"
        if cache_file.is_file():
            return
        raw = sidecar_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sidecar_sha256:
            return
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_name(f".{cache_file.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(raw)
            os.replace(tmp, cache_file)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    except OSError:
        pass


def run_script(
    argv: list[str],
    project_slug: str,
    catalog_dir: Path,
    output_paths: list[str],
    tags: list[str],
    cwd: Path | None = None,
    agent_mode: str | None = None,
    no_sidecar: bool = False,
    sidecar_path: str | Path | None = None,
    allow_stale: bool = False,
    derived_from: str | None = None,
    campaign_id: str | None = None,
    component_id: str | None = None,
    component_sidecar_sha256: str | None = None,
    seed: int | None = None,
    from_observation: str | None = None,
    allow_unbound_outputs: bool = False,
    on_remote: str | None = None,
    remote_worktree: str | None = None,
    push_bundle: bool = False,
    remote_bth: str | None = None,
    coverage_validation: bool = False,
    deciding_check_for: str | None = None,
    inputs: Sequence[str] | None = None,
    require_clean: bool = False,
    allow_dirty_reason: str = "",
    pristine: bool = False,
    pristine_root: str = "",
    pristine_share: Sequence[str] | None = None,
    heldout_fast_path: bool = False,
    allow_unpushed_reason: str = "",
) -> int:
    """Public entry point: one call is one `bth run` unit of work (runlog
    Mode section). `unit_of_work()` fixes the log-mode flag for the whole
    call -- resolved once here, before `_run_script_impl`'s first write site
    (run.started) and held through its last (run.finished) -- so a
    long-running script can never straddle a cut-over mid-process."""
    init_telemetry()
    # Passthrough args go to the script unchanged; warn (never reject) on a mistyped bth option (#4299).
    for mistake in passthrough_warnings(argv):
        _advise(
            "run.passthrough_mistake",
            mistake.message(),
            token=mistake.token,
            option=mistake.option,
        )
    effective_cwd = Path.cwd() if cwd is None else cwd
    if on_remote:
        if pristine:
            from bathos.errors import PristineUnsupportedError

            raise PristineUnsupportedError(
                "--bth-pristine cannot be combined with --bth-on-remote; push a clean commit and run remotely instead."
            )
        if heldout_fast_path:
            from bathos.errors import RemoteLaunchError

            raise RemoteLaunchError("--heldout-fast-path cannot be combined with --bth-on-remote.")
        from bathos.errors import PushedGateConfigError, UnpushedRunCodeError
        from bathos.remote_run import launch_remote_run

        # The pushed-branch gate runs inside launch_remote_run, once per launch (#4272, FR-8).
        try:
            res = launch_remote_run(
                script_path=argv[0] if argv else "",
                args=argv[1:] if len(argv) > 1 else [],
                remote_name=on_remote,
                project_slug=project_slug,
                catalog_dir=catalog_dir,
                output_paths=output_paths,
                tags=tags,
                cwd=effective_cwd,
                agent_mode=agent_mode,
                no_sidecar=no_sidecar,
                sidecar_path=sidecar_path,
                allow_stale=allow_stale,
                derived_from=derived_from,
                campaign_id=campaign_id,
                component_id=component_id,
                component_sidecar_sha256=component_sidecar_sha256,
                seed=seed,
                from_observation=from_observation,
                allow_unbound_outputs=allow_unbound_outputs,
                remote_worktree=remote_worktree,
                push_bundle=push_bundle,
                remote_bth=remote_bth,
                deciding_check_for=(deciding_check_for or "").strip(),
                allow_unpushed_reason=allow_unpushed_reason,
            )
        except UnpushedRunCodeError as exc:
            from bathos.pushed_gate import short_refusal

            print(json.dumps(short_refusal(exc.payload or {"error": str(exc)})), file=sys.stderr)
            return 1
        except PushedGateConfigError as exc:
            from bathos.errors import BathosErrorCode

            print(
                json.dumps(
                    {
                        "error_code": BathosErrorCode.INVALID_PARAM.value,
                        "error": str(exc),
                        "resolution_hint": exc.hint,
                    }
                ),
                file=sys.stderr,
            )
            return 1
        for adv in res.get("advisories") or []:
            _pushed_collect(adv)
        run_uuid_var.set(res["run_id"])
        run_outcome_var.set((res.get("outcome") or "", ""))
        return int(res["exit_code"])
    # Log mode: the unit's outermost exit folds this run's events into index.db
    # (debt #2811); there is no separate ingest call here, so one per command.
    with unit_of_work(catalog_dir):
        exit_code = _run_script_impl(
            argv,
            project_slug,
            catalog_dir,
            output_paths,
            tags,
            cwd=effective_cwd,
            agent_mode=agent_mode,
            no_sidecar=no_sidecar,
            sidecar_path=sidecar_path,
            allow_stale=allow_stale,
            derived_from=derived_from,
            campaign_id=campaign_id,
            component_id=component_id,
            component_sidecar_sha256=component_sidecar_sha256,
            seed=seed,
            from_observation=from_observation,
            allow_unbound_outputs=allow_unbound_outputs,
            coverage_validation=coverage_validation,
            deciding_check_for=deciding_check_for,
            inputs=inputs,
            require_clean=require_clean,
            allow_dirty_reason=allow_dirty_reason,
            pristine=pristine,
            pristine_root=pristine_root,
            pristine_share=pristine_share,
            heldout_fast_path=heldout_fast_path,
            allow_unpushed_reason=allow_unpushed_reason,
        )
    # After the unit of work exits (the log-mode index is folded by then): non-blocking.
    _stepback_after_run(campaign_id, catalog_dir, effective_cwd)
    return exit_code


# ── Pushed-branch gate (#4272, FR-5). The decision logic is in bathos.pushed_gate. ───────────

_PUSHED_NO_ENTRY_NOTICE = "note: pushed-gate: this run has no entry file, so no script was checked against a pushed commit"


def _pushed_collect(advisory: dict) -> None:
    """Append one gate advisory to the caller's list (the MCP `run` tool cannot see stderr)."""
    collected = run_advisories_var.get(None)
    if collected is not None:
        collected.append(advisory)


def _pushed_node_sha(script: Path | None, cwd: Path) -> tuple[str, str]:
    """The sha this node runs and its source, `"git"` or `"claimed"` (FR-7, `head_match`)."""
    if script is None:
        return "", ""
    state = capture_run_git_state(script, cwd)
    if state.sha:
        # A myxcel copy without .git reports the commit of its push manifest. Its files were compared
        # with that manifest, but the commit itself is what the push claimed.
        return state.sha, "git" if state.provenance_source == "git" else "claimed"
    for d in (script.resolve().parent, *script.resolve().parents):
        prov = d / ".myxcel_provenance.json"
        if prov.is_file():
            try:
                claimed = str(json.loads(prov.read_text(encoding="utf-8")).get("git_sha") or "")
            except (OSError, ValueError, AttributeError):
                claimed = ""
            return (claimed, "claimed") if claimed else ("", "")
    return "", ""


def _adjacent_sidecar_of(script: Path) -> tuple[Sidecar | None, Path | None]:
    """The sidecar next to ``script``, parsed; (None, None) when there is none or it is bad. A
    bad one is reported, because the run is then classified without it."""
    from bathos.pushed_gate import adjacent_sidecar

    path = adjacent_sidecar(script)
    if path is None:
        return None, None
    try:
        return parse_sidecar(path), path
    except Exception as exc:  # noqa: BLE001 - a bad sidecar here is not this run's sidecar error
        print(
            f"pushed-gate: {path} does not parse, so nothing was checked from it: {exc}",
            file=sys.stderr,
        )
        return None, None


def _is_quoted_command(argv: list[str]) -> bool:
    shell = bool(argv) and Path(argv[0]).name in ("bash", "sh", "zsh")
    return shell and any(re.fullmatch(r"-[a-z]*c", a) for a in argv[1:-1])


def _pushed_gate_decide(
    *,
    argv: list[str],
    cwd: Path,
    sidecar: Sidecar | None,
    sidecar_file: Path | None,
    campaign: str,
    deciding_check_for: str,
    override_reason: str,
    use_adjacent: bool = False,
) -> tuple[dict | None, bool]:
    """Apply the pushed-branch gate to one `bth run`, before any worktree, subprocess or run record.

    Returns ``(record, failed)``. ``record`` is ``Run.metadata["pushed_gate"]`` (None for a `none`
    run). ``failed`` means the run must stop with exit 1; the refusal or config error is printed first.
    """
    from bathos.errors import BathosErrorCode, PushedGateConfigError
    from bathos.pushed_gate import (
        attestation_mismatch,
        check,
        classify,
        emit_no_remote_notice,
        entry_files,
        gate_lines,
        gate_record,
        load_config,
        match_attestation,
        refusal_payload,
        short_refusal,
        surface_var,
    )

    found = entry_files(argv, cwd)
    if sidecar is None and use_adjacent and found:
        # A launcher the sidecar binding does not know (`bin/launch fin.py`) must not skip the
        # gate: take the sidecar next to the script, as `bth submit` does.
        sidecar, sidecar_file = _adjacent_sidecar_of(found[0].path)
    entries = [dataclasses.replace(e, sidecar=sidecar_file) for e in found]
    try:
        config = load_config(entries[0].path if entries else cwd)
    except PushedGateConfigError as exc:
        payload = {
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "error": str(exc),
            "resolution_hint": exc.hint,
        }
        print(json.dumps(payload), file=sys.stderr)
        _pushed_collect({"code": "pushed_gate_config_invalid", **payload})
        return None, True
    cls = classify(
        sidecars=[sidecar] if sidecar is not None else [],
        entries=[e.path for e in entries],
        config=config,
        campaign=campaign,
        deciding_check_for=deciding_check_for,
        override_reason=override_reason,
    )
    if cls.level == "none":
        # Locally the arguments are already resolved, so no notice here (Condition B covers
        # submitted command lines only). A quoted command is the exception: nothing was read.
        if not found and _is_quoted_command(argv):
            _advise(
                "pushed_gate_unchecked",
                "pushed-gate: nothing was checked: the script is inside a quoted command; run it "
                "as `bth run -- python <script.py>`",
            )
        return None, False

    on_host = bool(os.environ.get("SLURM_JOB_ID", "").strip()) or (
        os.environ.get("BTH_REMOTE_LAUNCH", "") == "1"
    )
    if cls.exempt_reason or config.policy == "off":
        record = gate_record(cls, config)
    else:
        value = os.environ.get("BTH_PUSHED_ATTESTATION", "")
        attested = (
            match_attestation(value, entries, cwd=cwd, level=cls.level, config=config)
            if value and entries
            else None
        )
        if attested is not None:
            node_sha, node_src = _pushed_node_sha(entries[0].path, cwd)
            record = gate_record(
                cls, config, attested=attested, node_sha=node_sha, node_sha_source=node_src
            )
        else:
            result = check(
                entries,
                cwd=cwd,
                config=config,
                level=cls.level,
                on_host=on_host,
                sidecar=sidecar_file,
            )
            host = ("mismatch" if value else "absent") if on_host else ""
            if host and not entries:
                host = "no_entry"
            record = gate_record(
                cls,
                config,
                result=result,
                host_attestation=host,
                mismatch=attestation_mismatch(value, entries, cwd=cwd, config=config)
                if host == "mismatch"
                else [],
            )

    status = str(record["status"])
    # MCP collects advisories and must not write to stdout (its protocol channel).
    collecting = run_advisories_var.get(None) is not None
    surface = surface_var.get() or ("mcp" if collecting else "cli")
    if status == "refused":
        payload = refusal_payload(record, surface=surface)
        event(
            "run.preflight_unpushed_refused", error_code=payload["error_code"], pushed_gate=record
        )
        print(payload["summary"], file=sys.stderr)
        print(payload["resolution_hint"], file=sys.stderr)
        # A collector (run_tool) prints the one result object itself.
        if not collecting:
            compact = short_refusal(payload)
            del compact["resolution_hint"]  # already on stderr
            print(json.dumps(compact))
        _pushed_collect(
            {
                "code": BathosErrorCode.UNPUSHED_RUN_CODE.value,
                "message": payload["error"],
                "resolution_hint": payload["resolution_hint"],
                "refusal": short_refusal(payload),
            }
        )
        return record, True

    event("run.pushed_gate", pushed_gate=record)
    line_printed = False
    for code, msg in gate_lines(config, record, cls.level):
        line_printed = True
        print(msg, file=sys.stderr)
        _pushed_collect({"code": code, "message": msg})
    if status == "no_remote" and config.no_remote == "warn":
        # One stderr line per process; the advisory is appended on every run (FR-10).
        line_printed = True
        emit_no_remote_notice()
        _pushed_collect({"code": "pushed_gate_no_remote", "message": "pushed-gate: no_remote"})
    if not entries and not line_printed:
        print(_PUSHED_NO_ENTRY_NOTICE, file=sys.stderr)
    return record, False


def _run_script_impl(
    argv: list[str],
    project_slug: str,
    catalog_dir: Path,
    output_paths: list[str],
    tags: list[str],
    cwd: Path | None = None,
    agent_mode: str | None = None,
    no_sidecar: bool = False,
    sidecar_path: str | Path | None = None,
    allow_stale: bool = False,
    derived_from: str | None = None,
    campaign_id: str | None = None,
    component_id: str | None = None,
    component_sidecar_sha256: str | None = None,
    seed: int | None = None,
    from_observation: str | None = None,
    allow_unbound_outputs: bool = False,
    coverage_validation: bool = False,
    deciding_check_for: str | None = None,
    inputs: Sequence[str] | None = None,
    require_clean: bool = False,
    allow_dirty_reason: str = "",
    pristine: bool = False,
    pristine_root: str = "",
    pristine_share: Sequence[str] | None = None,
    heldout_fast_path: bool = False,
    allow_unpushed_reason: str = "",
) -> int:
    cwd = Path.cwd() if cwd is None else cwd
    # Resolve the lock/ignore settings FIRST, before any run record or event is written: a malformed config or an
    # invalid BTH_LOCK_LOCATION / BTH_IGNORE_OUTPUTS must fail the run cleanly, not leave a started run with no
    # terminal record (spec 261026 P1). Never swallowed with the best-effort pin errors below.
    try:
        # A broken cwd/.bth.toml has always been tolerated by the runner (regression guard in
        # test_enforced_dirs_config); it is reported on stderr and its layer skipped. Everything else is strict.
        lock_settings = resolve_lock_settings(
            cwd=cwd, catalog_dir=catalog_dir, tolerate_malformed_project_config=True
        )
    except LockConfigError as e:
        print(f"Error: invalid provenance configuration: {e}", file=sys.stderr)
        return 1
    for note in lock_settings.warnings:
        print(f"warning: {note}", file=sys.stderr)

    # A slug-bearing log-mode run whose log root resolves to unaffiliated would silently land in
    # ~/.bth/log/unaffiliated/ with project_id null (debt #3201). Refuse here, before any run id,
    # telemetry event or git capture exists, so no caller sees a run_id for a run never persisted.
    if project_slug and current_mode():
        try:
            affiliated_root = require_affiliated(project_slug, cwd)
        except UnaffiliatedProjectError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        # An affiliated root whose .bth.toml has no [project] id (and no BTH_PROJECT_ID under SLURM)
        # still records project_id null, invisible to project_id-keyed reads (debt #3211). Warn
        # rather than refuse: refusing would break projects that predate ids.
        if resolve_write_project_id(affiliated_root) is None:
            print(
                f"warning: {affiliated_root.main_root}/.bth.toml has no [project] id; this run "
                "will be recorded with project_id null. Run `bth init --assign-id` there and "
                "commit the result.",
                file=sys.stderr,
            )

    # Resolve --campaign up front (fail fast, before running the subprocess) and
    # store the full UUID — never the raw prefix — on the run record.
    resolved_campaign_id: str | None = None
    if campaign_id:
        from bathos.campaigns import CampaignError, _resolve_campaign_id, connect_catalog_db

        db_path = catalog_dir / "bathos.db"
        campaign_db = None
        try:
            # read_only: SLURM array tasks otherwise take exclusive locks on the same
            # bathos.db and fail with "Conflicting lock is held". After cut-over this is the
            # folded index (campaigns are event-only there, and `bathos.db` is frozen), the
            # same connection `campaign add` resolves against.
            campaign_db = connect_catalog_db(catalog_dir, read_only=True)
            resolved_campaign_id = _resolve_campaign_id(
                campaign_db, campaign_id, catalog_dir=catalog_dir
            )
        except CampaignError as e:
            print(f"Error: {e}", file=sys.stderr)
            cool_dir = catalog_dir / "campaigns"
            has_cool = cool_dir.exists() and any(cool_dir.glob("*.json"))
            if not db_path.exists() and not has_cool:
                print("(run `bth campaign create` first)", file=sys.stderr)
            return 1
        finally:
            if campaign_db is not None:
                campaign_db.close()

    # Warn if any registered output path is ephemeral
    ephemeral_outs = [p for p in output_paths if _is_ephemeral_path(p)]
    if ephemeral_outs:
        for ep in ephemeral_outs:
            print(
                f"Warning: --out {ep!r} is in a temp directory and will be lost on reboot. "
                "Use a persistent project path (e.g. outputs/) instead.",
                file=sys.stderr,
            )

    script_path = _find_script_path(argv, cwd)

    if no_sidecar and sidecar_path:
        print("Error: cannot pass both --sidecar and --no-sidecar", file=sys.stderr)
        return 1

    # debt #2725: no script bound, yet a .py file that IS under sidecar enforcement is named in
    # argv -> sidecar binding, the prereg gate and outcome evaluation are all silently skipped.
    # Say so rather than proceeding as if nothing were wrong.
    if script_path is None and not no_sidecar and not sidecar_path:
        unbound = _unbound_enforced_scripts(argv, cwd)
        if unbound:
            print(
                "WARNING: could not determine which script this command runs, so sidecar "
                "binding, the pre-registration gate and outcome evaluation are SKIPPED for it. "
                f"Sidecar-governed file(s) named in the command: {', '.join(unbound)}. "
                "Invoke it as `python <script>` / `uv run python <script>` (optionally behind "
                "env/timeout/nice/taskset) so bathos can bind it.",
                file=sys.stderr,
            )

    # Calculate script SHA-256 at runtime
    script_sha256_val = ""
    if script_path is not None and script_path.exists():
        try:
            h = hashlib.sha256()
            with open(script_path, "rb") as f:
                while chunk := f.read(8192):
                    h.update(chunk)
            script_sha256_val = h.hexdigest()
        except Exception as e:
            logger.warning(f"Failed to compute script SHA-256 for {script_path}: {e}")

    # Sidecar resolution
    bundle = None
    sidecar = None
    if sidecar_path:
        explicit_path = Path(sidecar_path)
        if not explicit_path.is_absolute():
            explicit_path = cwd / explicit_path
        if not explicit_path.is_file():
            event(
                "run.error",
                phase="validate",
                exc_type="FileNotFoundError",
                exc_msg=f"Sidecar not found: {explicit_path}",
            )
            print(f"Error: sidecar not found: {explicit_path}", file=sys.stderr)
            return 1
        resolved_explicit = explicit_path.resolve()
        bundle = SidecarBundle(
            path=resolved_explicit,
            sha256=hashlib.sha256(resolved_explicit.read_bytes()).hexdigest(),
            found=True,
        )
        try:
            sidecar = parse_sidecar(resolved_explicit)
        except SidecarError as e:
            event("run.error", phase="validate", exc_type=type(e).__name__, exc_msg=str(e))
            print(f"Error: invalid sidecar — {e}", file=sys.stderr)
            return 1
    elif script_path is not None:
        bundle = resolve_sidecar(script_path)
        if bundle.found and bundle.path is not None:
            try:
                sidecar = parse_sidecar(bundle.path)
            except SidecarError as e:
                event("run.error", phase="validate", exc_type=type(e).__name__, exc_msg=str(e))
                print(f"Error: invalid sidecar — {e}", file=sys.stderr)
                return 1

    # Spec 261026 D2: a worst-case aggregate that gates a verdict with no [breakdown] is said
    # out loud before the run, in every directory (the prereg gate that logs sidecar warnings
    # only runs for enforced ones, and its warnings never reach a terminal).
    is_confirmatory_campaign = bool(
        resolved_campaign_id and _campaign_is_confirmatory(catalog_dir, resolved_campaign_id)
    )
    if sidecar is not None:
        sidecar_cls = (
            None if no_sidecar else _resolve_run_epistemic_class(sidecar, script_path, catalog_dir)
        )
        uncovered_list = uncovered_aggregates(sidecar)
        for uncovered in uncovered_list:
            message = uncovered_aggregate_message(uncovered)
            event("run.aggregate_uncovered", column=uncovered.column, sources=uncovered.sources)
            _advise("aggregate_uncovered", message, column=uncovered.column)
        # #6872 (rule STAT-005): enforce fail-closed before compute at confirmatory gate-readiness
        # time (attached to a confirmation campaign), while standalone non-campaign runs warn only.
        confirmatory_uncovered = [
            u
            for u in uncovered_list
            if is_confirmatory_campaign
            and sidecar_cls == "confirmatory"
            and any(src.startswith("outcomes.") for src in u.sources)
        ]
        if confirmatory_uncovered and not no_sidecar:
            errors = [
                f"[breakdown.aggregates.{u.column}] {uncovered_aggregate_message(u)}"
                for u in confirmatory_uncovered
            ]
            payload_dict = dataclasses.asdict(
                _gate_failure_payload(
                    error_code=GateErrorCode.SIDECAR_INVALID,
                    phase="pre_execution",
                    errors=errors,
                    agent_mode="collaborative",
                    taxonomy_label="aggregate_uncovered",
                )
            )
            event(
                "prereg.gate_deny",
                reason="aggregate_uncovered",
                columns=[u.column for u in confirmatory_uncovered],
            )
            print(json.dumps(payload_dict), file=sys.stderr)
            return 1
        # Spec 261026 D3: `bth run --campaign` into a claim-bound campaign refuses before compute
        # is spent. No result exists yet, so only the aggregate half of the gate applies here
        # (the summary-column half runs at add, register and conclude). The campaign connection
        # opened above is closed by now, so read the claim binding on a fresh one.
        if (
            resolved_campaign_id
            and uncovered_aggregates(sidecar)
            and _campaign_is_claim_bound(catalog_dir, resolved_campaign_id)
        ):
            from bathos.breakdown_gate import breakdown_gate

            reasons = breakdown_gate(
                SimpleNamespace(outcome=None, tentative_outcome=None, metadata=""),
                sidecar,
                check_columns=False,
            )
            refusal = (
                f"campaign {resolved_campaign_id[:8]} is claim-bound and this run would be "
                f"cited, but: {'; '.join(reasons)}"
            )
            event(
                "run.error",
                phase="breakdown_gate",
                exc_type="BreakdownRefused",
                exc_msg=refusal,
            )
            print(f"Error: breakdown_missing: {refusal}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append({"code": "breakdown_missing", "message": refusal})
            return 1

    # Read project config for agent_mode default
    project_config_mode = ""
    try:
        bth_config_path = cwd / ".bth.toml"
        if bth_config_path.exists():
            project_config = tomllib.loads(bth_config_path.read_text()).get("defaults", {})
            project_config_mode = project_config.get("agent_mode", "")
    except Exception as exc:
        logger.debug("Could not read agent_mode from project .bth.toml: %s", exc)

    global_config_mode = ""
    try:
        global_config_path = Path.home() / ".bth" / "config.toml"
        if global_config_path.exists():
            global_config = tomllib.loads(global_config_path.read_text()).get("defaults", {})
            global_config_mode = global_config.get("agent_mode", "")
    except Exception as exc:
        logger.debug("Could not read agent_mode from global config.toml: %s", exc)

    resolved_mode = resolve_agent_mode(
        cli_flag=agent_mode,
        sidecar=sidecar,
        project_config={"defaults": {"agent_mode": project_config_mode}}
        if project_config_mode
        else None,
        global_config={"defaults": {"agent_mode": global_config_mode}}
        if global_config_mode
        else None,
    )

    durable_root = cwd
    orig_script_path = script_path
    orig_bundle = bundle

    # #4146: Ensure bookkeeping paths are ignored in `.git/info/exclude` STRICTLY BEFORE
    # cleanliness assessment and `capture_run_git_state`, so pre-existing bookkeeping files
    # never poison `git_dirty` on run #1.
    preflight_ignore_failures: list[tuple[Path, str]] = []
    for ignore_root in _bookkeeping_roots(orig_script_path, durable_root):
        for ignore_line, ignored in ensure_bookkeeping_ignored(
            ignore_root, ignore_outputs=lock_settings.ignore_outputs
        ).items():
            if not ignored:
                preflight_ignore_failures.append((ignore_root, ignore_line))
                print(
                    f"warning: could not ensure {ignore_line} is ignored in {ignore_root} -- a "
                    "future run's git-dirty state may be polluted by this run's own provenance "
                    "bookkeeping. Check .gitignore for a rule (e.g. a `!` negation) that "
                    "un-ignores it.",
                    file=sys.stderr,
                )

    for prov_root in _bookkeeping_roots(orig_script_path, durable_root):
        ignored_prov = ignored_committed_provenance_paths(prov_root)
        if ignored_prov:
            event(
                "run.preflight_provenance_ignored",
                cwd=str(prov_root),
                paths=[h.probe_path for h in ignored_prov],
            )
        break

    # #4134: Preflight cleanliness attribution + `--bth-pristine` isolated execution.
    from bathos.errors import RESOLUTION_HINTS, BathosErrorCode, PristineUnsupportedError
    from bathos.pristine import (
        PristineContext,
        assess_tree_cleanliness,
        cleanup_pristine_worktree,
        format_cleanliness_summary,
        load_run_pristine_config,
        prepare_pristine_worktree,
        should_refuse_dirty,
    )

    try:
        run_pristine_cfg = load_run_pristine_config(durable_root)
    except PristineUnsupportedError as exc:
        hint = RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM]
        print(
            json.dumps(
                {
                    "error_code": BathosErrorCode.INVALID_PARAM.value,
                    "error": str(exc),
                    "resolution_hint": hint,
                }
            ),
            file=sys.stderr,
        )
        return 1

    effective_pristine = pristine or run_pristine_cfg.default_pristine
    cleanliness_root = (
        git_repo_root(orig_script_path.parent)
        if orig_script_path is not None
        else git_repo_root(durable_root)
    ) or durable_root
    cleanliness_report = assess_tree_cleanliness(cleanliness_root)
    is_cited_run = bool(
        resolved_campaign_id or (sidecar is not None and not no_sidecar and sidecar.parity_record)
    )
    if (not effective_pristine or require_clean) and should_refuse_dirty(
        cleanliness_report,
        require_clean=require_clean,
        config=run_pristine_cfg,
        is_cited=is_cited_run,
        allow_dirty_reason=allow_dirty_reason,
    ):
        summary = format_cleanliness_summary(cleanliness_report)
        dirty_msg = (
            f"Refusing run on dirty working tree ({summary}). "
            "Clean/commit changes, run `bth doctor --fix-ignores`, or pass --bth-pristine."
        )
        dirty_code = BathosErrorCode.DIRTY_WORKING_TREE.value
        dirty_hint = RESOLUTION_HINTS[BathosErrorCode.DIRTY_WORKING_TREE]
        event(
            "run.preflight_dirty_refused",
            error_code=dirty_code,
            summary=summary,
            cleanliness=cleanliness_report.as_dict(),
        )
        print(
            json.dumps(
                {
                    "error_code": dirty_code,
                    "error": dirty_msg,
                    "resolution_hint": dirty_hint,
                    "cleanliness": cleanliness_report.as_dict(),
                }
            ),
            file=sys.stderr,
        )
        collected = run_advisories_var.get(None)
        if collected is not None:
            collected.append(
                {
                    "code": dirty_code,
                    "message": dirty_msg,
                    "resolution_hint": dirty_hint,
                    "cleanliness": cleanliness_report.as_dict(),
                }
            )
        return 1

    # #4272 / FR-5: the pushed-branch gate runs after the dirty-tree refusal and before the pristine
    # worktree, subprocess, run record or refs/bathos/runs ref exist. It records its decision.
    pushed_record, pushed_failed = _pushed_gate_decide(
        argv=argv,
        cwd=cwd,
        sidecar=sidecar,
        sidecar_file=bundle.path if bundle is not None and bundle.found else None,
        use_adjacent=not no_sidecar,
        campaign=campaign_id or "",
        deciding_check_for=(deciding_check_for or "").strip(),
        override_reason=allow_unpushed_reason,
    )
    if pushed_failed:
        return 1

    pristine_ctx: PristineContext | None = None
    exec_root = durable_root
    run_id_pre: str | None = None
    if effective_pristine:
        declared_out_roots = list(sidecar.outputs.roots) if sidecar and sidecar.outputs else []
        run_id_pre = str(uuid.uuid4())
        pristine_ctx = prepare_pristine_worktree(
            durable_root=durable_root,
            argv=argv,
            script_path=script_path,
            sidecar_path=bundle.path if bundle and bundle.found else None,
            run_id=run_id_pre,
            project_slug=project_slug,
            base_env=os.environ.copy(),
            pristine_root=pristine_root or None,
            cli_share_untracked=list(pristine_share or ()),
            declared_output_roots=declared_out_roots,
            allow_dirty_reason=allow_dirty_reason,
        )
        argv = pristine_ctx.argv
        script_path = pristine_ctx.script_path
        if bundle is not None and bundle.found and pristine_ctx.sidecar_path is not None:
            bundle = dataclasses.replace(bundle, path=pristine_ctx.sidecar_path)
        exec_root = pristine_ctx.exec_root

    try:
        return _run_script_body(
            argv=argv,
            project_slug=project_slug,
            catalog_dir=catalog_dir,
            output_paths=output_paths,
            tags=tags,
            cwd=exec_root,
            durable_root=durable_root,
            orig_script_path=orig_script_path,
            orig_bundle=orig_bundle,
            script_path=script_path,
            script_sha256_val=script_sha256_val,
            bundle=bundle,
            sidecar=sidecar,
            no_sidecar=no_sidecar,
            allow_stale=allow_stale,
            derived_from=derived_from,
            resolved_campaign_id=resolved_campaign_id,
            is_confirmatory_campaign=is_confirmatory_campaign,
            component_id=component_id,
            component_sidecar_sha256=component_sidecar_sha256,
            seed=seed,
            from_observation=from_observation,
            allow_unbound_outputs=allow_unbound_outputs,
            coverage_validation=coverage_validation,
            deciding_check_for=deciding_check_for,
            inputs=inputs,
            lock_settings=lock_settings,
            resolved_mode=resolved_mode,
            pristine_ctx=pristine_ctx,
            run_id_pre=run_id_pre,
            preflight_ignore_failures=preflight_ignore_failures,
            heldout_fast_path=heldout_fast_path,
            pushed_gate_record=pushed_record,
        )
    finally:
        if pristine_ctx is not None:
            cleanup_pristine_worktree(pristine_ctx.src_repo, pristine_ctx.exec_root)


def _run_script_body(
    *,
    argv: list[str],
    project_slug: str,
    catalog_dir: Path,
    output_paths: list[str],
    tags: list[str],
    cwd: Path,
    durable_root: Path,
    orig_script_path: Path | None,
    orig_bundle: SidecarBundle | None,
    script_path: Path | None,
    script_sha256_val: str,
    bundle: SidecarBundle | None,
    sidecar: Sidecar | None,
    no_sidecar: bool,
    allow_stale: bool,
    derived_from: str | None,
    resolved_campaign_id: str | None,
    is_confirmatory_campaign: bool,
    component_id: str | None,
    component_sidecar_sha256: str | None,
    seed: int | None,
    from_observation: str | None,
    allow_unbound_outputs: bool,
    coverage_validation: bool,
    deciding_check_for: str | None,
    inputs: Sequence[str] | None,
    lock_settings: Any,
    resolved_mode: AgentMode,
    pristine_ctx: Any,
    run_id_pre: str | None,
    preflight_ignore_failures: list[tuple[Path, str]],
    heldout_fast_path: bool = False,
    pushed_gate_record: dict | None = None,
) -> int:
    # Git provenance (hash/branch/dirty and the lock file's git_sha) comes from the checkout
    # the executed script lives in, not necessarily the run's cwd (backlog #5609).
    git = capture_run_git_state(script_path, cwd)

    # Dependency-lock provenance (debt #1071): captured unconditionally on every run, not
    # just differential ones -- the incident this guards against (a package re-pin silently
    # invalidating every prior differential/SC result) is a general provenance gap.
    dependency_lock_sha256 = hash_dependency_lock(cwd)

    # Per-package provenance (debt #2946): opt-in via `track_packages`. A malformed setting
    # refuses the run before anything launches, like [enforcement]: a typo in a setting that
    # opts INTO provenance must not silently record nothing.
    from bathos.dependency_provenance import (
        DependencyProvenanceConfigError,
        capture_dependency_provenance,
        resolve_tracked_packages,
        shadowed_packages,
    )

    try:
        tracked_packages = resolve_tracked_packages(
            bundle.path if bundle and bundle.found else None,
            script_path.parent if script_path is not None else cwd,
        )
    except DependencyProvenanceConfigError as e:
        print(
            json.dumps(
                {
                    "error_code": "invalid_param",
                    "error": f"invalid track_packages config: {e}",
                    "resolution_hint": (
                        "track_packages must be a list of distribution names, e.g. "
                        'track_packages = ["aminx"] under [provenance] in the sidecar or '
                        ".bth.toml, or under [tool.bathos] in pyproject.toml"
                    ),
                }
            ),
            file=sys.stderr,
        )
        return 1

    # Run gate check for enforced dirs (built-in ENFORCED_DIRS plus `.bth.toml [enforcement] dirs`).
    # An invalid [enforcement] block refuses the run BEFORE anything is launched: a typo in a setting that
    # adds enforcement must not silently leave the gate off (protamer #1960 / bathos #2210).
    from bathos.config import EnforcementConfigError

    try:
        enforced = script_path is not None and not no_sidecar and is_in_enforced_dir(script_path)
    except EnforcementConfigError as e:
        print(
            json.dumps(
                {
                    "error_code": "invalid_param",
                    "error": f"invalid project enforcement config: {e}",
                    "resolution_hint": (
                        "Fix [enforcement] in .bth.toml: 'dirs' must be a list of directory names or "
                        'project-root-relative paths (e.g. "scripts/method")'
                    ),
                }
            ),
            file=sys.stderr,
        )
        return 1
    requires_waiver_reason: str | None = None
    if enforced:
        assert script_path is not None  # narrowed by `enforced`
        assert bundle is not None  # narrowed by `sidecar_path` or `script_path is not None`
        gate_result = gate_check(
            script_path=script_path,
            bundle=bundle,
            mode=resolved_mode,
            catalog_dir=catalog_dir,
            git_hash=git.hash,
            allow_stale=allow_stale,
            enforce_stat005=is_confirmatory_campaign,
            project_slug=project_slug,
        )
        if not gate_result.ok:
            # Serialize error payload to dict for JSON output
            payload_dict = (
                dataclasses.asdict(gate_result.error_payload) if gate_result.error_payload else {}
            )
            print(json.dumps(payload_dict), file=sys.stderr)
            return 1
        requires_waiver_reason = gate_result.waiver_reason
        if catalog_dir and drift_only_under_other_project(
            script_path, catalog_dir, bundle.sha256, project_slug
        ):
            _advise(
                "sidecar_drift.not_enforced",
                f"sidecar drift not enforced: project {project_slug!r} has no earlier run of "
                f"{script_path}, but the catalog has one with a different sidecar under another "
                "project name. If the project was renamed or --project-slug changed, check the "
                "sidecar edit.",
            )

    # Epistemic class (spec §3.1) and agent session are fixed at run start and never rewritten:
    # editing the sidecar afterwards must not change what this run was recorded as.
    epistemic_class = (
        None if no_sidecar else _resolve_run_epistemic_class(sidecar, script_path, catalog_dir)
    )

    # #3831 & #2322: validate [parity.regime] and non-record [parity] scope preflight
    # (strict in confirmatory, warning in exploratory).
    if sidecar is not None and not no_sidecar:
        from bathos.validate import validate_parity_regime_block, validate_parity_scope_block

        sidecar_file_path = bundle.path if bundle and bundle.found else None
        regime_errors = validate_parity_regime_block(sidecar, sidecar_file_path)
        if regime_errors:
            if epistemic_class == "confirmatory":
                payload_dict = dataclasses.asdict(
                    _gate_failure_payload(
                        error_code=GateErrorCode.SIDECAR_INVALID,
                        phase="pre_execution",
                        errors=[f"[{e.field}] {e.message}" for e in regime_errors],
                        agent_mode=resolved_mode,
                        taxonomy_label="parity_regime_invalid",
                    )
                )
                event(
                    "prereg.gate_deny",
                    reason="parity_regime_invalid",
                    errors=[e.message for e in regime_errors],
                )
                print(json.dumps(payload_dict), file=sys.stderr)
                return 1
            for err in regime_errors:
                warn_msg = f"warning: [{err.field}] {err.message}"
                print(warn_msg, file=sys.stderr)
                _advise("parity_regime_invalid", warn_msg, field=err.field)

        scope_errors = validate_parity_scope_block(sidecar, sidecar_file_path)
        if scope_errors:
            if epistemic_class == "confirmatory":
                payload_dict = dataclasses.asdict(
                    _gate_failure_payload(
                        error_code=GateErrorCode.SIDECAR_INVALID,
                        phase="pre_execution",
                        errors=[f"[{e.field}] {e.message}" for e in scope_errors],
                        agent_mode=resolved_mode,
                        taxonomy_label="parity_scope_invalid",
                    )
                )
                event(
                    "prereg.gate_deny",
                    reason="parity_scope_invalid",
                    errors=[e.message for e in scope_errors],
                )
                print(json.dumps(payload_dict), file=sys.stderr)
                return 1
            for err in scope_errors:
                warn_msg = f"warning: [{err.field}] {err.message}"
                print(warn_msg, file=sys.stderr)
                _advise("parity_scope_invalid", warn_msg, field=err.field)

        from bathos.validate import validate_port_provenance_block

        port_prov_errors = validate_port_provenance_block(sidecar, sidecar_file_path)
        if port_prov_errors:
            payload_dict = dataclasses.asdict(
                _gate_failure_payload(
                    error_code=GateErrorCode.SIDECAR_INVALID,
                    phase="pre_execution",
                    errors=[f"[{e.field}] {e.message}" for e in port_prov_errors],
                    agent_mode=resolved_mode,
                    taxonomy_label="port_provenance_invalid",
                )
            )
            event(
                "prereg.gate_deny",
                reason="port_provenance_invalid",
                errors=[e.message for e in port_prov_errors],
            )
            print(json.dumps(payload_dict), file=sys.stderr)
            return 1

    # Observation promotion & [holdout] enforcement (spec 261015 §3.4, S4).
    # Runs before dependency probes / run.started so invalid linkages fail closed before compute.
    linked_obs = None
    holdout_record: dict[str, object] | None = None
    effective_holdout_rank: int | None = None
    cli_obs_id = (from_observation or "").strip()
    sidecar_obs_id = (sidecar.derived_from_observation or "").strip() if sidecar else ""

    if cli_obs_id or sidecar_obs_id or (sidecar is not None and sidecar.holdout is not None):
        from bathos.observations import ObservationError, get_observation
        from bathos.validate import ValidationError, validate_holdout_and_observation

        obs_errors: list[str] = []
        if cli_obs_id and (no_sidecar or sidecar is None):
            obs_errors.append("--from-observation requires a sidecar declaring [holdout]")
        elif cli_obs_id or sidecar_obs_id:
            try:
                obs_cli = (
                    get_observation(cli_obs_id, catalog_dir=catalog_dir) if cli_obs_id else None
                )
                obs_sidecar = (
                    get_observation(sidecar_obs_id, catalog_dir=catalog_dir)
                    if sidecar_obs_id
                    else None
                )
            except ObservationError as exc:
                obs_errors.append(str(exc))
                obs_cli = None
                obs_sidecar = None

            if not obs_errors:
                if cli_obs_id and obs_cli is None:
                    obs_errors.append(f"observation {cli_obs_id!r} not found in catalog")
                if sidecar_obs_id and obs_sidecar is None:
                    obs_errors.append(f"observation {sidecar_obs_id!r} not found in catalog")
                if obs_cli is not None and obs_sidecar is not None and obs_cli.id != obs_sidecar.id:
                    obs_errors.append(
                        f"--from-observation ({obs_cli.id}) conflicts with sidecar "
                        f"[provenance].derived_from_observation ({obs_sidecar.id})"
                    )
                linked_obs = obs_cli or obs_sidecar

        if sidecar is not None and not obs_errors:
            check_sidecar = (
                dataclasses.replace(sidecar, derived_from_observation=linked_obs.id)
                if linked_obs is not None and not sidecar.derived_from_observation
                else sidecar
            )
            val_errs: list[ValidationError] = []
            effective_holdout_rank = validate_holdout_and_observation(
                check_sidecar,
                bundle.path if bundle and bundle.found else None,
                epistemic_class,
                catalog_dir=catalog_dir,
                project_root=durable_root,
                errors=val_errs,
            )
            obs_errors.extend(f"[{e.field}] {e.message}" for e in val_errs)

        if obs_errors:
            payload_dict = dataclasses.asdict(
                _gate_failure_payload(
                    error_code=GateErrorCode.SIDECAR_INVALID,
                    phase="pre_execution",
                    errors=obs_errors,
                    agent_mode=resolved_mode,
                    taxonomy_label="holdout_or_observation_invalid",
                )
            )
            event("prereg.gate_deny", reason="holdout_or_observation_invalid", errors=obs_errors)
            print(json.dumps(payload_dict), file=sys.stderr)
            return 1

        if sidecar is not None and sidecar.holdout is not None:
            holdout_record = {
                "kind": sidecar.holdout.kind,
                "unit": sidecar.holdout.unit,
                "split_manifest": sidecar.holdout.split_manifest,
                "rank": effective_holdout_rank,
                "holdout_verified": False,
            }

        if linked_obs is not None and linked_obs.run_id:
            try:
                from bathos.query import get_run

                src_run = get_run(
                    linked_obs.run_id,
                    catalog_dir,
                    allow_cool_fallback=True,
                    include_superseded=True,
                )
                if src_run is not None and list(src_run.argv or []) == list(argv):
                    warn_msg = (
                        f"warning: command argv matches observation {linked_obs.id} source run "
                        f"{src_run.id[:8]} ({argv}) — verify test data is genuinely held out"
                    )
                    print(warn_msg, file=sys.stderr)
                    _advise("holdout_same_argv", warn_msg)
            except Exception as exc:
                logger.debug(
                    "Could not compare argv against observation source run %s: %s",
                    linked_obs.run_id,
                    exc,
                )

    # Option E (spec 261125 §8.1): remote launches refuse to start without declared outputs unless
    # --bth-allow-unbound-outputs is explicitly passed.
    remote_strict_outputs = _is_remote_launch_context(cwd) and not allow_unbound_outputs
    declared_sidecar_roots = list(sidecar.outputs.roots) if sidecar and sidecar.outputs else []
    caller_bth_output_dir = bool(os.environ.get("BTH_OUTPUT_DIR", "").strip())
    if remote_strict_outputs and not (
        declared_sidecar_roots or output_paths or caller_bth_output_dir
    ):
        from bathos.errors import RemoteOutputsUndeclaredError

        raise RemoteOutputsUndeclaredError(
            "Remote launch requires declared outputs ([outputs] roots in sidecar, --output-paths, "
            "or BTH_OUTPUT_DIR); pass --bth-allow-unbound-outputs to override."
        )

    if declared_sidecar_roots:
        from bathos.errors import OutputWriteIsolationError
        from bathos.workspace import resolve_workspace

        try:
            _check_outputs_write_isolation(
                declared_roots=declared_sidecar_roots,
                fs_root=resolve_workspace(durable_root).fs_root,
                cwd=durable_root,
                argv=argv,
                catalog_dir=catalog_dir,
                lock_dir=lock_settings.lock_dir,
            )
        except OutputWriteIsolationError as e:
            event(
                "run.error",
                phase="write_isolation",
                exc_type=type(e).__name__,
                exc_msg=str(e),
            )
            print(f"Error: output_write_isolation: {e}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append({"code": "output_write_isolation", "message": str(e)})
            return 1

    # #6872: fail closed before launch if --synthetic is paired with real input-path CLI flags.
    try:
        _check_synthetic_cli_guard(sidecar, argv)
    except Exception as e:
        from bathos.errors import SyntheticGuardError

        if not isinstance(e, SyntheticGuardError):
            raise
        event(
            "run.error",
            phase="synthetic_guard",
            exc_type=type(e).__name__,
            exc_msg=str(e),
        )
        print(f"Error: synthetic_guard_violated: {e}", file=sys.stderr)
        collected = run_advisories_var.get(None)
        if collected is not None:
            collected.append({"code": "synthetic_guard_violated", "message": str(e)})
        return 1

    # #3097 pre-execution downstream non-building gate: fail closed before launch/probes if
    # the target script, sidecar, campaign, claim, or hypothesis is inside an active blocker scope.
    from bathos.epistemic import check_epistemic_blockers_for_run
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        RESOLUTION_HINTS,
        BathosErrorCode,
        EpistemicError,
    )
    from bathos.workspace import resolve_workspace

    try:
        try:
            ep_ws_root = resolve_workspace(durable_root).fs_root
        except OSError:
            ep_ws_root = durable_root
        check_epistemic_blockers_for_run(
            workspace_root=ep_ws_root,
            catalog_dir=catalog_dir,
            script_path=script_path,
            sidecar=sidecar,
            sidecar_path=bundle.path if bundle and bundle.found else None,
            sidecar_sha256=bundle.sha256 if bundle and bundle.found else "",
            no_sidecar=no_sidecar,
            campaign_id=resolved_campaign_id or "",
            derived_from=derived_from or "",
            deciding_check_for=deciding_check_for or "",
        )
    except EpistemicError as e:
        ep_code = EXCEPTION_TO_CODE.get(type(e).__name__, BathosErrorCode.EPISTEMIC_SCOPE_BLOCKED)
        ep_hint = RESOLUTION_HINTS.get(ep_code, "")
        event("run.epistemic_blocked", error_code=ep_code.value, error=str(e))
        print(
            json.dumps(
                {
                    "error_code": ep_code.value,
                    "error": str(e),
                    "resolution_hint": ep_hint,
                    "run_id": getattr(e, "run_id", None),
                    "packet_id": getattr(e, "packet_id", None),
                }
            ),
            file=sys.stderr,
        )
        collected = run_advisories_var.get(None)
        if collected is not None:
            collected.append(
                {
                    "code": ep_code.value,
                    "message": str(e),
                    "resolution_hint": ep_hint,
                }
            )
        return 1

    # #6928 Check 1 (pre-probe, pre-spawn): validate running bathos identity against parity
    # requirements (or BTH_REQUIRE_* overrides) before spending probe or compute budget.
    from bathos.runtime_info import (
        PARITY_CAPABILITIES,
        PARITY_RING,
        check_identity_requirements,
        get_bathos_identity,
    )

    bathos_identity = get_bathos_identity()
    bathos_id = bathos_identity.to_dict()
    parity_bound_sidecar = not no_sidecar and sidecar is not None and bool(sidecar.parity_record)
    env_req_ring = os.environ.get("BTH_REQUIRE_PARITY_RING", "").strip()
    env_req_caps = os.environ.get("BTH_REQUIRE_PARITY_CAPABILITIES", "").strip()
    env_req_commit = os.environ.get("BTH_REQUIRE_BATHOS_COMMIT", "").strip()

    if parity_bound_sidecar or env_req_ring or env_req_caps or env_req_commit:
        skew_failures: list[str] = []
        req_ring: int | None = None
        if env_req_ring:
            try:
                req_ring = int(env_req_ring)
            except ValueError:
                skew_failures.append(f"invalid BTH_REQUIRE_PARITY_RING={env_req_ring!r}")
        elif parity_bound_sidecar:
            req_ring = (
                sidecar.parity_min_ring
                if sidecar is not None and sidecar.parity_min_ring is not None
                else PARITY_RING
            )

        req_caps: tuple[str, ...] | str = ()
        if env_req_caps:
            req_caps = env_req_caps
        elif parity_bound_sidecar:
            req_caps = (
                tuple(sidecar.parity_required_capabilities)
                if sidecar is not None and sidecar.parity_required_capabilities
                else PARITY_CAPABILITIES
            )

        req_commit = env_req_commit or None
        id_failures, _ = check_identity_requirements(
            bathos_identity,
            min_parity_ring=req_ring,
            required_capabilities=req_caps,
            required_commit=req_commit,
        )
        skew_failures.extend(id_failures)
        if skew_failures:
            skew_msg = "; ".join(skew_failures)
            skew_hint = RESOLUTION_HINTS[BathosErrorCode.CAPABILITY_SKEW]
            event(
                "run.capability_skew",
                phase="pre_probe",
                error_code=BathosErrorCode.CAPABILITY_SKEW.value,
                error=skew_msg,
            )
            print(
                json.dumps(
                    {
                        "error_code": BathosErrorCode.CAPABILITY_SKEW.value,
                        "error": skew_msg,
                        "resolution_hint": skew_hint,
                    }
                ),
                file=sys.stderr,
            )
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append(
                    {
                        "code": BathosErrorCode.CAPABILITY_SKEW.value,
                        "message": skew_msg,
                        "resolution_hint": skew_hint,
                    }
                )
            return 1

    enforced_decl_store, decl_store_err = _resolve_enforced_declaration_parity_store(
        cwd=durable_root,
        argv=argv,
        bundle_path=bundle.path if bundle and bundle.found else None,
        sidecar=sidecar,
        no_sidecar=no_sidecar,
    )
    if decl_store_err is not None:
        ps_hint = RESOLUTION_HINTS[BathosErrorCode.PARITY_STORE_ERROR]
        event(
            "run.parity_store_mismatch",
            phase="pre_probe",
            enforced=True,
            error_code=BathosErrorCode.PARITY_STORE_ERROR.value,
            error=decl_store_err,
        )
        print(
            json.dumps(
                {
                    "error_code": BathosErrorCode.PARITY_STORE_ERROR.value,
                    "error": decl_store_err,
                    "resolution_hint": ps_hint,
                }
            ),
            file=sys.stderr,
        )
        collected = run_advisories_var.get(None)
        if collected is not None:
            collected.append(
                {
                    "code": BathosErrorCode.PARITY_STORE_ERROR.value,
                    "message": decl_store_err,
                    "resolution_hint": ps_hint,
                }
            )
        return 1

    run_env = os.environ.copy()
    if pristine_ctx is not None:
        run_env.update(pristine_ctx.env_overrides)
        run_env.pop("BTH_WORKSPACE_ROOT", None)
    if enforced_decl_store is not None:
        run_env["BTH_PARITY_STORE"] = str(enforced_decl_store)

    # Probe only once the gates have let the run through: a refused run must not first spend
    # up to probe_timeout_s (or a `uv run` sync) describing an environment it will never use.
    # Runtime-environment capture (WP12a, spec 261123 §6) is default-on, never fails the run,
    # and folds #2946 dependency provenance into the single child probe (#3701) under one
    # budget ([provenance] probe_timeout_s, default 60 s). When env_capture = "off" (allowed
    # only for exploratory runs), fall back to standalone capture_dependency_provenance().
    from bathos.env_capture import OFF, capture_env, pool_complete, resolve_env_capture_settings

    env_settings = resolve_env_capture_settings(
        bundle.path if bundle and bundle.found else None, cwd
    )
    env_deadline = time.monotonic() + env_settings.timeout_s

    # `env_capture = "off"` is honoured only for exploratory runs (spec 261123 §6.1); for any
    # other run it is refused and recorded in the blob, and capture stays on.
    env_capture = capture_env(
        argv=argv,
        cwd=cwd,
        git=git,
        lock_sha256=dependency_lock_sha256,
        script_path=script_path,
        settings=env_settings,
        deadline=env_deadline,
        allow_off=epistemic_class == "exploratory",
        tracked_packages=tracked_packages,
        environ=run_env,
    )
    if env_capture is not None:
        dependency_provenance = env_capture.dependency_provenance
    else:
        dependency_provenance = capture_dependency_provenance(tracked_packages, argv, cwd)

    if dependency_provenance is not None:
        if dependency_provenance.get("probe_status") != "ok":
            print(
                "Warning: dependency provenance probe did not run "
                f"({dependency_provenance.get('probe_status')}); tracked packages "
                f"{tracked_packages} are recorded as 'unknown'.",
                file=sys.stderr,
            )
        shadowed = shadowed_packages(dependency_provenance, tracked_packages)
        if shadowed:
            print(
                f"Warning: {', '.join(shadowed)}: the module `import` resolves to is NOT the "
                "installed distribution (a vendored or source copy shadows it), so the "
                "recorded version describes code that will not execute. Recorded as "
                "<pkg>_module_in_dist=false.",
                file=sys.stderr,
            )
        event(
            "run.dependency_provenance",
            packages=tracked_packages,
            probe_status=dependency_provenance.get("probe_status"),
            shadowed=shadowed,
        )

    env_completeness_value = env_capture.completeness if env_capture else OFF
    event(
        "run.env_capture",
        completeness=env_completeness_value,
        pool_complete=pool_complete(env_completeness_value),
        storage=env_capture.storage if env_capture else OFF,
        store_error=env_capture.store_error if env_capture else None,
    )

    # #6928 Check 2 (post-probe, pre-child-script spawn on parity-bound runs): verify child bathos
    # provenance matches launcher so skewed cluster wheels cannot produce silent parity drift.
    if parity_bound_sidecar:
        check2_errors: list[str] = []
        allow_child_skew = bool(sidecar is not None and sidecar.parity_allow_child_version_skew)
        if allow_child_skew:
            if epistemic_class == "confirmatory":
                check2_errors.append(
                    "[parity].allow_child_version_skew = true is forbidden in confirmatory mode"
                )
        else:
            if env_capture is None:
                if epistemic_class == "confirmatory":
                    check2_errors.append(
                        "confirmatory parity-bound runs require environment capture (env_capture='off' refused)"
                    )
            else:
                bathos_grp = env_capture.blob.get("bathos")
                child_info = bathos_grp.get("child") if isinstance(bathos_grp, dict) else None
                child_status = child_info.get("status") if isinstance(child_info, dict) else None
                if not isinstance(child_info, dict):
                    if epistemic_class == "confirmatory":
                        check2_errors.append("missing child bathos probe data in env_capture")
                elif child_status != "captured":
                    if (
                        child_status != "failed:no_python_interpreter"
                        and epistemic_class == "confirmatory"
                    ):
                        check2_errors.append(
                            f"child bathos probe failed ({child_status}); cannot verify child version"
                        )
                elif child_info.get("installed") is True:
                    child_commit: str | None = None
                    child_direct = child_info.get("direct_url")
                    if isinstance(child_direct, dict):
                        vcs_info = child_direct.get("vcs_info")
                        if isinstance(vcs_info, dict) and isinstance(
                            vcs_info.get("commit_id"), str
                        ):
                            raw_c = vcs_info["commit_id"].strip().lower()
                            if raw_c:
                                child_commit = raw_c
                    if child_commit is None and isinstance(
                        child_info.get("editable_git_commit"), str
                    ):
                        raw_e = child_info["editable_git_commit"].strip().lower()
                        if raw_e:
                            child_commit = raw_e

                    launcher_commit_raw = bathos_id.get("commit")
                    launcher_commit = (
                        launcher_commit_raw.strip().lower()
                        if isinstance(launcher_commit_raw, str) and launcher_commit_raw.strip()
                        else None
                    )
                    if child_info.get("module_in_record") is False and (
                        not launcher_commit or not child_commit or child_commit != launcher_commit
                    ):
                        check2_errors.append(
                            "child bathos module is shadowed (module_in_record=false) and "
                            f"commit ({child_commit or 'none'}) != launcher ({launcher_commit or 'none'})"
                        )
                    if launcher_commit is not None:
                        if child_commit is None:
                            check2_errors.append(
                                f"child bathos installation has no commit provenance (expected {launcher_commit})"
                            )
                        elif child_commit != launcher_commit:
                            check2_errors.append(
                                f"child bathos commit {child_commit} != launcher commit {launcher_commit}"
                            )
        if check2_errors:
            c2_msg = "; ".join(check2_errors)
            c2_hint = RESOLUTION_HINTS[BathosErrorCode.CAPABILITY_SKEW]
            event(
                "run.capability_skew",
                phase="post_probe",
                error_code=BathosErrorCode.CAPABILITY_SKEW.value,
                error=c2_msg,
            )
            print(
                json.dumps(
                    {
                        "error_code": BathosErrorCode.CAPABILITY_SKEW.value,
                        "error": c2_msg,
                        "resolution_hint": c2_hint,
                    }
                ),
                file=sys.stderr,
            )
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append(
                    {
                        "code": BathosErrorCode.CAPABILITY_SKEW.value,
                        "message": c2_msg,
                        "resolution_hint": c2_hint,
                    }
                )
            return 1

    # Determine sidecar_mode string
    if no_sidecar:
        sidecar_mode_str = "bypassed"
    elif bundle and bundle.found:
        sidecar_mode_str = "declared"
    else:
        sidecar_mode_str = ""
    agent_session = (
        os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("BTH_AGENT_SESSION") or None
    )
    initial_meta: dict[str, object] = {"bathos": bathos_id}
    if pushed_gate_record is not None:
        initial_meta["pushed_gate"] = pushed_gate_record
    if pristine_ctx is not None:
        initial_meta["pristine_worktree"] = True
        initial_meta["pristine_exec_root"] = str(cwd)
    if requires_waiver_reason:
        initial_meta["requires_waiver"] = {"reason": requires_waiver_reason}
    if linked_obs is not None:
        initial_meta["derived_from_observation"] = linked_obs.id
    if holdout_record is not None:
        initial_meta["holdout"] = holdout_record
        initial_meta["holdout_verified"] = False
    if deciding_check_for and deciding_check_for.strip():
        initial_meta["deciding_check_for"] = deciding_check_for.strip()
    if sidecar is not None and sidecar.parity_regime:
        initial_meta["parity_regime"] = dict(sidecar.parity_regime)
    parity_scope_meta = _sidecar_parity_scope_dict(sidecar)
    if parity_scope_meta:
        initial_meta["parity_scope"] = parity_scope_meta
    if port_prov_meta := _sidecar_port_provenance_dict(sidecar):
        initial_meta["port_provenance"] = port_prov_meta

    validated_run_id: str | None = None
    if os.environ.get("BTH_REMOTE_LAUNCH") == "1":
        raw_run_id = os.environ.get("BTH_RUN_ID", "").strip()
        if raw_run_id:
            from bathos.errors import RemoteLaunchError

            try:
                parsed_uuid = uuid.UUID(raw_run_id)
            except (ValueError, AttributeError) as exc:
                raise RemoteLaunchError(
                    f"Invalid BTH_RUN_ID {raw_run_id!r}: expected canonical UUID"
                ) from exc
            if str(parsed_uuid) != raw_run_id.lower():
                raise RemoteLaunchError(
                    f"Invalid BTH_RUN_ID {raw_run_id!r}: expected canonical hyphenated UUID"
                )
            validated_run_id = str(parsed_uuid)

    # WP59 (D7): capture and verify declared run inputs ([parity] inputs / corpus_file + --inputs).
    run_input_digests: str | None = None
    sidecar_inputs = list(sidecar.parity_inputs) if (not no_sidecar and sidecar is not None) else []
    sidecar_corpus_file = (
        sidecar.parity_corpus_file
        if (not no_sidecar and sidecar is not None and sidecar.parity_corpus_file)
        else None
    )
    sidecar_inputs_err = (
        sidecar.parity_inputs_error if (not no_sidecar and sidecar is not None) else ""
    )
    cli_inputs = [str(x).strip() for x in (inputs or ()) if isinstance(x, str) and str(x).strip()]
    if inputs is not None and any(not isinstance(x, str) or not str(x).strip() for x in inputs):
        sidecar_inputs_err = sidecar_inputs_err or "cli_inputs_invalid"

    if heldout_fast_path:
        if no_sidecar or sidecar is None or sidecar.holdout is None or not sidecar.holdout.pool:
            fp_msg = "--heldout-fast-path requires a sidecar declaring [holdout].pool"
            event(
                "run.error", phase="holdout_fast_path", exc_type="ValidationError", exc_msg=fp_msg
            )
            print(f"Error: heldout_fast_path_rejected: {fp_msg}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append({"code": "heldout_fast_path_rejected", "message": fp_msg})
            return 1
        if not cli_inputs:
            sidecar_inputs = list(sidecar.holdout.pool)
            sidecar_corpus_file = None
        run_env["BTH_HELDOUT_FAST_PATH"] = "1"
        run_env["BTH_HELDOUT_POOL"] = json.dumps(list(sidecar.holdout.pool))

    if sidecar_inputs_err or sidecar_inputs or sidecar_corpus_file or cli_inputs:
        from bathos.errors import ParityStoreError
        from bathos.parity.corpus import (
            CorpusError,
            canonical_input_digests_json,
            capture_run_input_digests,
        )
        from bathos.parity.store import ParityStore, ParityStoreConfigError, resolve_parity_store

        if sidecar_inputs_err:
            err_msg = f"Invalid declared parity inputs in sidecar/CLI ({sidecar_inputs_err})"
            event("run.error", phase="input_digests", exc_type="CorpusError", exc_msg=err_msg)
            print(f"Error: input_digests_invalid: {err_msg}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append({"code": "input_digests_invalid", "message": err_msg})
            return 1
        try:
            store_res = resolve_parity_store(start_dir=durable_root, env=run_env)
            parity_store_obj = (
                ParityStore(
                    store_res.path,
                    max_files=store_res.max_files,
                    max_bytes=store_res.max_bytes,
                )
                if store_res.path is not None
                else None
            )
            combined: list[str] = []
            if sidecar_inputs or sidecar_corpus_file:
                sidecar_base = (
                    bundle.path.parent
                    if (bundle is not None and bundle.found and bundle.path)
                    else cwd
                )
                sc_json = capture_run_input_digests(
                    sidecar_inputs,
                    corpus_file=sidecar_corpus_file,
                    base_dir=sidecar_base,
                    store=parity_store_obj,
                )
                if sc_json is not None:
                    combined.extend(json.loads(sc_json))
            if cli_inputs:
                cli_json = capture_run_input_digests(
                    cli_inputs,
                    base_dir=cwd,
                    store=parity_store_obj,
                )
                if cli_json is not None:
                    combined.extend(json.loads(cli_json))
            run_input_digests = canonical_input_digests_json(combined)
        except (CorpusError, ParityStoreError, ParityStoreConfigError, OSError, ValueError) as exc:
            err_msg = str(exc)
            event("run.error", phase="input_digests", exc_type=type(exc).__name__, exc_msg=err_msg)
            print(f"Error: input_digests_invalid: {err_msg}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append({"code": "input_digests_invalid", "message": err_msg})
            return 1

    # Debt #4025 Part B: auto-populate heldout_inputs from input_digests, verify no exploratory
    # overlap, and enforce held-out fast-path preconditions when --heldout-fast-path is used.
    auto_heldout_inputs: list[str] = []
    if sidecar is not None and sidecar.holdout is not None and not no_sidecar:
        from bathos.protocol_parity import verify_holdout_overlap_and_fast_path

        sidecar_base_dir = (
            bundle.path.parent
            if (bundle is not None and bundle.found and bundle.path)
            else durable_root
        )
        hg = verify_holdout_overlap_and_fast_path(
            sidecar=sidecar,
            sidecar_dir=sidecar_base_dir,
            catalog_dir=catalog_dir,
            project_slug=project_slug,
            run_input_digests=run_input_digests,
            git_hash=git.hash,
            heldout_fast_path=heldout_fast_path,
            derived_from=derived_from,
            linked_obs_run_id=linked_obs.run_id if linked_obs is not None else None,
        )
        if not hg.ok:
            hg_msg = "; ".join(hg.errors)
            err_code = (
                "heldout_fast_path_rejected" if heldout_fast_path else "holdout_overlap_detected"
            )
            event("run.error", phase="holdout_fast_path", exc_type="HoldoutError", exc_msg=hg_msg)
            print(f"Error: {err_code}: {hg_msg}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append({"code": err_code, "message": hg_msg})
            return 1
        auto_heldout_inputs = list(hg.heldout_inputs)
        if holdout_record is None:
            holdout_record = {
                "kind": sidecar.holdout.kind,
                "unit": sidecar.holdout.unit,
                "split_manifest": sidecar.holdout.split_manifest,
                "rank": effective_holdout_rank,
                "holdout_verified": hg.verified,
            }
        else:
            holdout_record["holdout_verified"] = hg.verified
        if auto_heldout_inputs:
            holdout_record["heldout_inputs"] = auto_heldout_inputs
            initial_meta["heldout_inputs"] = auto_heldout_inputs
        if heldout_fast_path:
            holdout_record["fast_path"] = True
            holdout_record["pool_size"] = len(hg.pool_digests)
            if sidecar.holdout.floor is not None:
                holdout_record["floor"] = sidecar.holdout.floor
            if hg.valid_ref_reexec is not None:
                holdout_record["valid_ref_reexec"] = hg.valid_ref_reexec
        initial_meta["holdout"] = holdout_record
        initial_meta["holdout_verified"] = bool(holdout_record.get("holdout_verified", False))

    # Debt #4025 Part A: automatic baseline-protocol parity verification against cited baseline_ref
    # / requires_pass_stem without duplicating hyperparameter tables in every sidecar.
    # Guard import so ordinary runs with no baseline/reproduction ref never import parity modules.
    protocol_parity_dict: dict[str, Any] | None = None
    has_baseline_protocol_ref = bool(
        sidecar is not None
        and not no_sidecar
        and (
            (sidecar.baseline_ref or "").strip()
            or (sidecar.ratchet is not None and sidecar.ratchet.baseline_ref.strip())
            or (
                sidecar.reproduction is not None
                and (
                    sidecar.reproduction.reproduces_run.strip()
                    or sidecar.reproduction.requires_pass_stem.strip()
                )
            )
        )
    )
    if has_baseline_protocol_ref:
        assert sidecar is not None
        from bathos.protocol_parity import check_baseline_protocol_parity

        pp_res = check_baseline_protocol_parity(
            sidecar=sidecar,
            argv=argv,
            catalog_dir=catalog_dir,
            project_slug=project_slug,
            project_root=durable_root,
            candidate_input_digests=run_input_digests,
        )
        if pp_res.status != "not_applicable":
            protocol_parity_dict = pp_res.to_dict()
            initial_meta["protocol_parity"] = protocol_parity_dict
        if pp_res.status == "mismatch":
            pp_msg = "; ".join(pp_res.mismatches)
            if epistemic_class not in ("exploratory", "calibrating") or (
                sidecar.kind == SidecarKind.BENCHMARK
            ):
                event(
                    "run.protocol_parity_mismatch",
                    baseline_run_id=pp_res.baseline_run_id,
                    mismatches=list(pp_res.mismatches),
                )
                print(f"Error: protocol_parity_mismatch: {pp_msg}", file=sys.stderr)
                collected = run_advisories_var.get(None)
                if collected is not None:
                    collected.append({"code": "protocol_parity_mismatch", "message": pp_msg})
                return 1
            _advise(
                "protocol_parity_mismatch",
                f"protocol parity mismatch vs baseline {pp_res.baseline_run_id}: {pp_msg}",
            )

    # WP19 (spec 261123 §7.3): every run records its prereg status. --no-sidecar is `bypassed`;
    # otherwise the sidecar is checked against HEAD, and a parity-bound sidecar is also anchored to
    # its declaration version. The whole evaluation is bounded by [provenance] anchor_timeout_s
    # and never fails the run. Reasons go to the event and, for parity-bound runs, to metadata.
    from bathos.prereg_status import DEFAULT_ANCHOR_TIMEOUT_S, evaluate_prereg

    # debt 4439: watch the wall clock from before the launch stamps until the run is finished.
    clock_watch = ClockWatch()
    prereg = evaluate_prereg(
        no_sidecar=no_sidecar,
        sidecar_path=bundle.path if sidecar is not None and bundle is not None else None,
        # The sha of the bytes the sidecar was parsed from, not a separate earlier read (WP19 review 7).
        sidecar_sha256=sidecar.source_sha256 if sidecar is not None else None,
        parity_record=sidecar.parity_record if sidecar is not None else "",
        parity_declaration=sidecar.parity_declaration if sidecar is not None else "",
        parity_binding_error=sidecar.parity_binding_error if sidecar is not None else "",
        budget_s=sidecar.anchor_timeout_s if sidecar is not None else DEFAULT_ANCHOR_TIMEOUT_S,
        parity_store=enforced_decl_store,
    )
    event("run.prereg_status", status=prereg.status, reason=prereg.reason)
    if sidecar is not None and (sidecar.parity_record or sidecar.parity_binding_error):
        initial_meta["prereg_anchor"] = prereg.as_metadata()

    initial_coverage_run_type: str | None = None
    if coverage_validation:
        initial_coverage_run_type = "coverage_validation"
    elif (
        sidecar is not None
        and sidecar.calibrate is not None
        and sidecar.calibrate.probe_kind in ("coverage_validation", "power_validation")
    ):
        initial_coverage_run_type = sidecar.calibrate.probe_kind

    clock_watch.sample()
    run = Run(
        id=validated_run_id if validated_run_id is not None else (run_id_pre or str(uuid.uuid4())),
        project_slug=project_slug,
        command=" ".join(argv),
        argv=argv,
        git_hash=git.hash,
        git_branch=git.branch,
        git_dirty=git.dirty,
        output_paths=output_paths,
        tags=tags,
        status="running",
        slurm_job_id=os.environ.get("SLURM_JOB_ID", ""),
        slurm_array_task_id=os.environ.get("SLURM_ARRAY_TASK_ID", ""),
        sidecar_sha256=bundle.sha256 if bundle and bundle.found else "",
        sidecar_path=(
            _portable_sidecar_path(bundle.path, cwd)
            if bundle and bundle.found and bundle.path
            else ""
        ),
        parent_run_id=derived_from or "",
        agent_mode=resolved_mode,
        sidecar_mode=sidecar_mode_str,
        campaign_id=resolved_campaign_id or "",
        script_sha256=script_sha256_val,
        stage_name=sidecar.stage_name if sidecar else None,
        epistemic_class=epistemic_class,
        agent_session=agent_session,
        # (#3717) Propagate claim-tier discriminability from the sidecar. The warm columns and
        # the cool->warm compact path already existed (#2276), but nothing ever populated them
        # AT THE ORIGIN, so runs.claim_discriminates was NULL for all 1418 runs in the catalog
        # and the Union Gate -- which maps a run onto a claim clause via this field -- found
        # every clause unmapped and downgraded every confirmation campaign to `confounded`
        # regardless of design. Stored as a JSON array string to match the warm schema.
        claim_discriminates=(
            json.dumps(sidecar.claim_discriminates)
            if sidecar and sidecar.claim_discriminates
            else None
        ),
        claim_isolates=(
            json.dumps(sidecar.claim_isolates) if sidecar and sidecar.claim_isolates else None
        ),
        component_id=component_id,
        component_sidecar_sha256=component_sidecar_sha256,
        seed=seed,
        dependency_lock_sha256=dependency_lock_sha256,
        dependency_provenance=(
            json.dumps(dependency_provenance, sort_keys=True)
            if dependency_provenance is not None
            else None
        ),
        git_dirty_content_id=git.dirty_content_id,
        git_provenance_source=git.provenance_source,
        # Waiver of a [requires] check (spec 261016 B2) and observation/holdout attestation (spec 261015 S4)
        # land in the run's free-form metadata JSON.
        metadata=json.dumps(initial_meta) if initial_meta else "{}",
        toolchain_version_source="recorded" if dependency_provenance is not None else None,
        # v21 (WP12a): env capture. WP59 (D7): Run.input_digests (None when undeclared).
        env_blob_sha256=env_capture.blob_sha256 if env_capture else None,
        env_completeness=env_completeness_value,
        env_blob_inline=env_capture.inline_json if env_capture else None,
        input_digests=run_input_digests,
        # v21 (WP19): prereg status for every run; the declaration blob sha only for a parity-bound
        # sidecar whose declaration is ledgered.
        prereg_status=prereg.status,
        declaration_blob_sha256=prereg.declaration_blob_sha256,
        coverage_run_type=initial_coverage_run_type,
    )
    stamp_offset = run.timestamp.timestamp() - boot_s()
    clock_watch.sample()
    run_uuid_var.set(run.id)
    # Spec 261104 T7 (owner 261110): a sidecar's `[charter] purpose` becomes an at-work shadow label. Inert unless a
    # shadow log is configured; never fails the run (bearings/shadow.py).
    if bundle is not None and bundle.found and bundle.path is not None:
        from bathos.bearings.shadow import emit_at_work_label

        label_status = emit_at_work_label(bundle.path, run_id=run.id, catalog_dir=catalog_dir)
        if label_status not in ("no_label", "off"):
            event("bearings.at_work_label", status=label_status)
    event(
        "run.start",
        run_uuid=run.id,
        script_path=str(script_path) if script_path else "",
        script_sha256=script_sha256_val,
        argv=argv,
        cwd=str(cwd),
        campaign_id=resolved_campaign_id or "",
        agent_mode=resolved_mode,
    )

    # Lineage: resolve derived_from to parent run_uuid if provided
    if derived_from:
        try:
            from bathos.query import get_run

            parent_run = get_run(derived_from, catalog_dir)
            if parent_run:
                event("lineage.resolved", child_run_uuid=run.id, parent_run_uuid=parent_run.id)
            else:
                event(
                    "lineage.resolve_error",
                    child_run_uuid=run.id,
                    derived_from=derived_from,
                    reason="parent run not found",
                )
        except Exception as e:
            event(
                "lineage.resolve_error",
                child_run_uuid=run.id,
                derived_from=derived_from,
                reason=str(e),
            )

    if enforced_decl_store is not None:
        env_store_path: Path | None = enforced_decl_store
        env_store_source = "declaration:parity_store"
    else:
        env_store_path, env_store_source = _resolve_env_parity_store(cwd)
    warned_store_pairs: set[tuple[Path | None, Path | None]] = set()
    _check_pre_run_parity_store_mismatch(
        run_id=run.id,
        cwd=cwd,
        argv=argv,
        script_path=script_path,
        bundle_path=bundle.path if bundle and bundle.found else None,
        sidecar=sidecar,
        no_sidecar=no_sidecar,
        prereg=prereg,
        env_store_path=env_store_path,
        env_store_source=env_store_source,
        warned_pairs=warned_store_pairs,
    )

    catalog_dir.mkdir(parents=True, exist_ok=True)
    if current_mode():
        # D6: run.started is not best-effort -- if this raises, the caller (below)
        # must return before ever spawning the subprocess.
        # The full Run row (same encoding as run.finished), so a run that never
        # finishes (reaped) still folds every general column; claim_* use Run's
        # JSON-or-NULL encoding rather than the raw sidecar list.
        started_data = {
            **run_event_data(run),
            "sidecar": sidecar_declaration_for_event(sidecar),
            "sidecar_sha256": bundle.sha256 if bundle and bundle.found else "",
            "argv": argv,
            "campaign_id": resolved_campaign_id or None,
            "agent_mode": resolved_mode,
        }
        if sidecar is not None and sidecar.outputs is not None and sidecar.outputs.roots:
            # Output-tiering standard (spec 261023 section 3.3): a run that declares [outputs]
            # roots is a standard run, and `adopt` is closed to it.
            started_data["outputs_declared"] = True
        # D4: run.started embeds GitState and PinResult, so it is emitted after
        # pin_run below (still before the subprocess), not here.
        pending_started: dict | None = started_data
    else:
        pending_started = None
        try:
            write_run(run, catalog_dir)
        except Exception as e:
            event("run.error", phase="persist", exc_type=type(e).__name__, exc_msg=str(e))
            raise

    # Make the git provenance DURABLE, not merely recorded. Capturing `git_hash` is already
    # reliable; keeping it resolvable is not. Measured on one project's catalog (2026-08-18):
    # 345/345 runs had a hash, only 40.6% still resolved, and 92.2% ran on a dirty tree -- so the
    # median run recorded a clean-looking hash for a tree that never existed. A per-run ref makes
    # the cited commit un-collectable and survives deletion of the branch it was made on, and on a
    # dirty tree the ref points at a snapshot of what actually ran.
    #
    # Best-effort by construction: provenance capture must never be able to fail a run.
    pin = None
    try:
        # Declared, load-bearing paths. bathos cannot discover UNdeclared inputs, but it can refuse
        # to let a declared one be silently omitted from the snapshot because the repo ignores it.
        declared = [str(p) for p in output_paths]
        if orig_script_path is not None:
            declared.append(str(orig_script_path))
        if orig_bundle and orig_bundle.path:
            declared.append(str(orig_bundle.path))

        # Preflight already called `ensure_bookkeeping_ignored` before `capture_run_git_state`.
        # Emit telemetry for any unignorable paths recorded there, and ensure idempotency on durable_root.
        for ignore_root, ignore_line in preflight_ignore_failures:
            event(
                "run.manifest_gitignore_warning"
                if ignore_line == MANIFEST_RELPATH_LINE
                else "run.bookkeeping_gitignore_warning",
                run_uuid=run.id,
                cwd=str(ignore_root),
                path=ignore_line,
            )

        legacy_roots = _bookkeeping_roots(orig_script_path, durable_root)
        if legacy_roots:
            _warn_legacy_bookkeeping_once(legacy_roots[0])

        pin = pin_run(
            run_id=run.id,
            git_hash=git.hash,
            git_branch=git.branch,
            dirty=git.dirty,
            cwd=durable_root,
            declared_paths=declared,
        )
        event("run.pinned", run_uuid=run.id, **pin_result_as_dict(pin))

        if pin.ignored_provenance_paths:
            # Loud, because the failure is silent otherwise: a claim written to an ignored path is
            # never committed, and a claim's sha256 is the tamper anchor its campaign's Union Gate
            # evaluates against. Observed in the wild leaving 3 of 4 claims untracked.
            print(
                "warning: these provenance paths are gitignored, so anything written there will "
                f"never be committed: {', '.join(pin.ignored_provenance_paths)}. "
                "Run 'bth doctor --fix-ignores' (or narrow the ignore rule in .gitignore) so "
                "committed provenance paths under .bth/ remain trackable.",
                file=sys.stderr,
            )
        if pin.ignored_declared_paths:
            print(
                "warning: these declared paths are gitignored, so they were NOT captured in this "
                f"run's provenance snapshot: {', '.join(pin.ignored_declared_paths)}",
                file=sys.stderr,
            )
        if pin.snapshot_mode == "metadata_only":
            print(
                f"warning: working tree is {pin.skipped_bytes:,} bytes of uncommitted content -- "
                "too large to snapshot, so its CONTENTS were not captured. Largest contributors: "
                f"{', '.join(pin.skipped_paths[:5])}. Consider gitignoring these.",
                file=sys.stderr,
            )
        if pin.unpinned_reason and pin.snapshot_mode != "metadata_only":
            # A ref that failed to be written leaves the object collectable. Saying nothing here is
            # what turns an incomplete record into a false attestation.
            print(f"warning: run provenance is not durable: {pin.unpinned_reason}", file=sys.stderr)
    except Exception as e:  # pragma: no cover - defensive; pinning must not break a run
        event("run.pin_error", run_uuid=run.id, exc_type=type(e).__name__, exc_msg=str(e))

    if pending_started is not None:
        pending_started["git_state"] = git_state_as_dict(git)
        pending_started["pin"] = pin_result_as_dict(pin) if pin is not None else None
        # D6: run.started is not best-effort -- no subprocess unless it is durable.
        try:
            emit_event(
                kind="run.started",
                entity=[run.id],
                data=pending_started,
                cwd=durable_root,
                hard_fail=True,
                worktree_root=durable_root,
            )
        except RunLogNotLaunchedError as e:
            event("run.error", phase="persist", exc_type=type(e).__name__, exc_msg=str(e))
            print(f"Error: {e}", file=sys.stderr)
            return 1

    if bundle and bundle.found and bundle.path and bundle.sha256:
        _cache_sidecar_bytes(bundle.path, bundle.sha256)

    results_temp_dir = Path(tempfile.gettempdir())

    # Instrument-sensitivity pre-flight (debt #1071): before the main run, prove the
    # measurement can actually detect a real effect by running the script once with the
    # [differential] knob set to "off" and once to "on". If the declared invariant doesn't
    # fire, the main subprocess never executes -- the run is recorded with
    # outcome="invalid_measurement" instead, so a broken measurement can never masquerade
    # as a legitimate pass/fail result.
    if sidecar is not None and sidecar.differential is not None:
        preflight = _run_differential_preflight(
            differential=sidecar.differential,
            argv=argv,
            cwd=cwd,
            base_env=run_env.copy(),
            results_temp_dir=results_temp_dir,
            run_id=run.id,
        )
        if not preflight.ok:
            event("run.differential_preflight_failed", run_uuid=run.id, reason=preflight.reason)
            payload = _gate_failure_payload(
                error_code=GateErrorCode.DIFFERENTIAL_INVARIANT_VIOLATED,
                phase="pre_execution",
                errors=[preflight.reason],
                agent_mode=resolved_mode,
            )
            run = dataclasses.replace(
                run,
                status="completed",
                exit_code=0,
                outcome="invalid_measurement",
                outcome_error_reason=json.dumps(dataclasses.asdict(payload)),
                differential_status="invalid_measurement",
                differential_off_value=sidecar.differential.off,
                differential_on_value=sidecar.differential.on,
                differential_effect=preflight.effect,
            )
            finish_exit_code = 1
            if current_mode():
                outcome = emit_event(
                    kind="run.finished",
                    entity=[run.id],
                    data=run_event_data(run),
                    cwd=durable_root,
                    worktree_root=durable_root,
                )
                finish_exit_code = apply_run_finished_exit_semantics(finish_exit_code, outcome)
            else:
                try:
                    write_run(run, catalog_dir)
                except Exception as e:
                    event("run.error", phase="persist", exc_type=type(e).__name__, exc_msg=str(e))
                    raise
            print(json.dumps(dataclasses.asdict(payload)), file=sys.stderr)
            run_outcome_var.set((run.outcome, run.outcome_error_reason))
            _notify_if_slurm_ingest_skipped(run.id)
            return finish_exit_code
        event("run.differential_preflight_passed", run_uuid=run.id)

    # Confirmatory [sanity] synthetic-ground-truth pre-flight (spec 260707 §7; debt #2202):
    # before the main run, invoke the script with argv_suffix and check [sanity.assertions.*].
    # Failure blocks the main subprocess and records outcome="invalid_measurement".
    sanity_check_record: dict[str, str] | None = None
    if sidecar is not None and sidecar.sanity is not None:
        sidecar_sha = bundle.sha256 if bundle and bundle.found else ""
        sanity_preflight = _run_sanity_preflight(
            sanity=sidecar.sanity,
            argv=argv,
            cwd=cwd,
            base_env=run_env.copy(),
            results_temp_dir=results_temp_dir,
            run_id=run.id,
            catalog_dir=catalog_dir,
            script_sha256=script_sha256_val,
            sidecar_sha256=sidecar_sha,
        )
        if not sanity_preflight.ok:
            event(
                "run.sanity_preflight_failed",
                run_uuid=run.id,
                violated=sanity_preflight.violated,
                reason=sanity_preflight.reason,
            )
            payload = _gate_failure_payload(
                error_code=GateErrorCode.DIFFERENTIAL_INVARIANT_VIOLATED,
                phase="pre_execution",
                errors=[sanity_preflight.reason],
                agent_mode=resolved_mode,
                taxonomy_label="sanity_check_failed",
            )
            failed_meta = _with_metadata_key(
                run.metadata,
                "sanity_check",
                {
                    "status": "failed",
                    "violated": sanity_preflight.violated,
                    "sidecar_sha256": sidecar_sha,
                },
            )
            run = dataclasses.replace(
                run,
                status="completed",
                exit_code=0,
                outcome="invalid_measurement",
                outcome_error_reason=json.dumps(dataclasses.asdict(payload)),
                metadata=failed_meta,
            )
            finish_exit_code = 1
            if current_mode():
                outcome = emit_event(
                    kind="run.finished",
                    entity=[run.id],
                    data=run_event_data(run),
                    cwd=durable_root,
                    worktree_root=durable_root,
                )
                finish_exit_code = apply_run_finished_exit_semantics(finish_exit_code, outcome)
            else:
                try:
                    write_run(run, catalog_dir)
                except Exception as e:
                    event("run.error", phase="persist", exc_type=type(e).__name__, exc_msg=str(e))
                    raise
            print(json.dumps(dataclasses.asdict(payload)), file=sys.stderr)
            run_outcome_var.set((run.outcome, run.outcome_error_reason))
            _notify_if_slurm_ingest_skipped(run.id)
            return finish_exit_code
        sanity_check_record = {
            "status": "cached" if sanity_preflight.cached else "passed",
            "sidecar_sha256": sidecar_sha,
        }
        event(
            "run.sanity_preflight_passed",
            run_uuid=run.id,
            cached=sanity_preflight.cached,
        )

    # Write pre-execution manifest (before subprocess)
    if bundle and bundle.found:
        try:
            manifest_sha256, manifest_path = _write_manifest(
                run,
                orig_bundle.path if orig_bundle and orig_bundle.path else bundle.path,
                bundle.sha256,
                catalog_dir,
                cwd=durable_root,
            )
            # Update run object with manifest info
            run.manifest_sha256 = manifest_sha256
            run.manifest_path = manifest_path
        except RuntimeError as e:
            # In autonomous mode, manifest write failure is fatal
            event("run.error", phase="manifest", exc_type=type(e).__name__, exc_msg=str(e))
            raise

    # Create temporary results file path for subprocess to write to
    results_temp_path = results_temp_dir / f"{run.id}.bth-results.json"
    # Advisory progress file (#105): optional for the script, never read as a result,
    # never hashed or evented, removed with the results temp file at run end.
    progress_temp_path = progress_path_for(run.id, results_temp_dir)
    evidence_stores_temp_path = results_temp_dir / f"{run.id}.bth-evidence-stores.txt"

    # Set up environment with results path and per-run output directory
    env = run_env.copy()
    env["BTH_RESULTS_PATH"] = str(results_temp_path)
    env["BTH_PROGRESS_PATH"] = str(progress_temp_path)
    env["BTH_EVIDENCE_STORES_PATH"] = str(evidence_stores_temp_path)
    bth_output_dir = durable_root / "outputs" / run.id[:8]
    bth_output_dir.mkdir(parents=True, exist_ok=True)
    env["BTH_OUTPUT_DIR"] = str(bth_output_dir)
    if git_repo_root(durable_root) is not None and not lock_settings.ignore_outputs:
        try:
            chk_outputs = subprocess.run(
                ["git", "check-ignore", "-q", "--no-index", f"outputs/{run.id[:8]}/probe"],
                cwd=durable_root,
                capture_output=True,
                text=True,
            )
            outputs_ignored = chk_outputs.returncode == 0
        except OSError:
            outputs_ignored = True
        if not outputs_ignored:
            event(
                "run.outputs_unignored_warning",
                run_uuid=run.id,
                cwd=str(durable_root),
                path=f"outputs/{run.id[:8]}",
            )
            warn_msg = (
                f"warning: outputs/ is not gitignored in {cwd}; writing outputs/{run.id[:8]}/ "
                "will leave the working tree dirty for subsequent runs (triggering dirty_runs in "
                "parity grading). Add `/outputs/` to .gitignore (or set `[lock] ignore_outputs = true` "
                "in .bth.toml), and supersede any stale/failed runs with "
                f'`bth supersede add run {run.id} run <clean_run_id> "<reason>"`.'
            )
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append(
                    {
                        "code": "outputs_unignored",
                        "message": warn_msg,
                        "path": f"outputs/{run.id[:8]}",
                    }
                )
            else:
                print(warn_msg, file=sys.stderr)
    # WP12c: the child's own run id under its own name. BTH_RUN_ID is the remote-launch input
    # (runner.py: read when BTH_REMOTE_LAUNCH=1), so a nested `bth run` must not inherit it.
    env["BTH_CHILD_RUN_ID"] = run.id
    if resolved_campaign_id:
        env["BTH_CAMPAIGN_ID"] = resolved_campaign_id
    else:
        env.pop("BTH_CAMPAIGN_ID", None)
    # WP12c exit shim (spec 261123 §6.1). It is installed only when it can be used: environment
    # capture is on, a parity store resolves, and the child is Python. Otherwise PYTHONPATH and
    # BTH_SHIM_DIR are left alone, and the reason is recorded.
    from bathos.parity.exit_shim import prepare_shim, shim_gate

    shim_skip = shim_gate(
        env_capture_on=env_completeness_value != OFF, argv=argv, cwd=cwd, environ=run_env
    )
    if shim_skip is None:
        shim_dir, shim_status = prepare_shim(results_temp_dir, run.id, env)
    else:
        shim_dir, shim_status = None, f"skipped:{shim_skip}"
        if shim_skip == "child_not_python" and sidecar is not None and sidecar.parity_record:
            print(
                "warning: exit shim skipped (child_not_python) for parity-bound run; "
                "no code key will be produced",
                file=sys.stderr,
            )
    event("run.shim_prepare", run_uuid=run.id, status=shim_status)
    if seed is not None:
        # The recorded seed is only a claim about the run if the script can read the same
        # value. bathos does not seed anything itself; the script must honour $BTH_SEED.
        env["BTH_SEED"] = str(seed)

    start = time.monotonic()
    exit_code = 1
    status = "failed"
    heartbeat_stop = None
    # Wall-clock timestamp captured immediately before spawn -- the freshness floor for the
    # non-zero-exit fallback-file check below (debt #1977 CRITICAL). No slack in the
    # permissive direction: a fallback file's mtime must be >= this to be trusted.
    spawn_wall_time = time.time()
    proc: subprocess.Popen[Any] | None = None
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env)
        event("run.subprocess_spawn", pid=proc.pid, cmd=argv)

        # Heartbeat thread: emit every 60s after initial 60s wall-clock
        heartbeat_stop = threading.Event()

        def emit_heartbeat():
            next_beat_s = 60.0
            while not heartbeat_stop.is_set():
                clock_watch.sample()
                elapsed = time.monotonic() - start
                if elapsed >= next_beat_s:
                    event("run.heartbeat", pid=proc.pid, elapsed_ms=int(elapsed * 1000))
                    next_beat_s += 60.0
                heartbeat_stop.wait(SAMPLE_INTERVAL_S)

        heartbeat_thread = threading.Thread(target=emit_heartbeat, daemon=True)
        heartbeat_thread.start()

        exit_code = proc.wait()
        status = "completed" if exit_code == 0 else "failed"
    except KeyboardInterrupt:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (AttributeError, subprocess.TimeoutExpired, KeyboardInterrupt):
                # A second interrupt here falls through like a timeout, so the post-exit WP12c block
                # below still runs and the shim directory is still removed.
                pass
        exit_code = 130
        status = "killed"
    except Exception as e:
        # WP12c: a failed launch leaves no shim directory behind. Never raises.
        from bathos.parity.exit_shim import discard_shim

        discard_shim(shim_dir)
        event("run.error", phase="spawn", exc_type=type(e).__name__, exc_msg=str(e))
        # debt #2726: the run was already recorded as status=running. Finalize it as failed
        # through the same write path a normal completion uses, and say so on stderr --
        # a bare `return 1` left a zombie 'running' record and no message.
        spawn_exit_code = 127 if isinstance(e, FileNotFoundError) else 1
        print(
            f"Error: failed to launch {argv[0]!r}: {type(e).__name__}: {e}"
            + (" (is the executable on PATH?)" if isinstance(e, FileNotFoundError) else ""),
            file=sys.stderr,
        )
        run = dataclasses.replace(
            run,
            duration_s=time.monotonic() - start,
            exit_code=spawn_exit_code,
            status="failed",
            outcome="error",
            outcome_error_reason=f"spawn_failed: {type(e).__name__}: {e}",
        )
        if current_mode():
            finish_outcome = emit_event(
                kind="run.finished",
                entity=[run.id],
                data=run_event_data(run),
                cwd=durable_root,
                worktree_root=durable_root,
            )
            _notify_if_slurm_ingest_skipped(run.id)
            return apply_run_finished_exit_semantics(spawn_exit_code, finish_outcome)
        try:
            write_run(run, catalog_dir)
        except Exception as write_err:
            event(
                "run.error",
                phase="persist",
                exc_type=type(write_err).__name__,
                exc_msg=str(write_err),
            )
            raise
        run_outcome_var.set((run.outcome, run.outcome_error_reason))
        _notify_if_slurm_ingest_skipped(run.id)
        return spawn_exit_code
    finally:
        if heartbeat_stop:
            heartbeat_stop.set()

    # The child's elapsed time, sampled once here: the post-exit shim and pin-copy steps below are
    # not part of the run's duration.
    child_elapsed_s = time.monotonic() - start

    # WP12c, after the child has exited or was interrupted. Neither step can change the run's
    # recorded outcome or delay the child: each is bounded, and a failure or interrupt becomes
    # a status.
    from bathos.parity.exit_shim import finish_shim
    from bathos.parity.pin_copy import fields_from_pin, store_pin_copy

    try:
        shim_merge_status = finish_shim(
            shim_dir,
            run_id=run.id,
            cwd=durable_root,
            environ=run_env,
            hash_budget_s=env_settings.shim_hash_budget_s,
        )
    except (Exception, KeyboardInterrupt) as merge_error:
        shim_merge_status = f"failed:{type(merge_error).__name__}"
    event("run.shim_merge", run_uuid=run.id, status=shim_merge_status)
    if pin is not None:
        try:
            pin_copy_status = store_pin_copy(
                run_id=run.id,
                fields=fields_from_pin(pin, dirty=git.dirty),
                cwd=durable_root,
                environ=run_env,
            )
        except (Exception, KeyboardInterrupt) as copy_error:
            pin_copy_status = f"failed:{type(copy_error).__name__}"
        event("run.pin_copy", run_uuid=run.id, status=pin_copy_status)

    duration_ms = int(child_elapsed_s * 1000)
    event("run.subprocess_exit", exit_code=exit_code, duration_ms=duration_ms)

    # Read result emission from BTH_RESULTS_PATH, script-adjacent fallback, or --out
    result_emission = _read_result_emission(results_temp_path, script_path, output_paths, cwd=cwd)
    metadata = result_emission.content

    post_store_mismatches = _check_post_run_parity_store_mismatch(
        run_id=run.id,
        cwd=cwd,
        evidence_stores_temp_path=evidence_stores_temp_path,
        metadata=metadata,
        output_paths=output_paths,
        env_store_path=env_store_path,
        env_store_source=env_store_source,
        warned_pairs=warned_store_pairs,
    )
    if enforced_decl_store is not None and post_store_mismatches:
        mismatch_desc = "; ".join(f"{src}={p}" for p, src in post_store_mismatches)
        post_err = (
            f"Parity store mismatch (fail-closed): child wrote evidence to {mismatch_desc}, "
            f"which differs from declaration parity_store={enforced_decl_store}."
        )
        print(
            json.dumps(
                {
                    "error_code": BathosErrorCode.PARITY_STORE_ERROR.value,
                    "error": post_err,
                    "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.PARITY_STORE_ERROR],
                }
            ),
            file=sys.stderr,
        )
        if exit_code == 0:
            exit_code = 1
            status = "failed"

    # #3619: record a structured missing_field warning when an emitted payload omits one or more
    # declared [result_schema] columns (bound as NULL during outcome evaluation).
    if sidecar is not None and sidecar.result_schema and result_emission.source != "none":
        parsed_for_missing = _parse_result_dict(metadata)
        if parsed_for_missing:
            missing_fields = missing_result_schema_fields(
                sidecar.result_schema,
                parsed_for_missing,
                exclude=breakdown_summary_columns(sidecar),
            )
            if missing_fields:
                mf_msg = (
                    "Result payload omitted declared [result_schema] field(s) "
                    f"(bound as NULL during outcome evaluation): {', '.join(missing_fields)}"
                )
                event("run.missing_field", run_uuid=run.id, fields=missing_fields)
                _advise("missing_field", mf_msg, fields=missing_fields)
                metadata = _with_metadata_key(
                    metadata,
                    "warnings",
                    {"code": "missing_field", "fields": missing_fields, "message": mf_msg},
                    append=True,
                )

    outcome = ""
    outcome_error_reason = ""
    # Initialised before the exit guard so the non-zero exit path can set it for exploratory and
    # calibrating runs (spec §3.2); the observation precedence block below only runs for exit 0.
    tentative_outcome = None

    # Exit code guard: a non-zero exit defaults to outcome="error" -- an infrastructure
    # failure, not a pre-registered scientific result. But a sidecar whose script signals a
    # pre-registered fail/marginal branch by exiting non-zero *after* emitting a complete
    # result payload deserves that honest label, not "error": debt #1977. This is
    # deliberately conservative in one direction only -- a non-zero exit can never be
    # laundered into "pass" (a crash is never a pass, no matter what the payload says) -- and
    # falls back to the historical exit_code=N error whenever the payload can't be trusted
    # (missing/partial/unparseable, no sidecar at all, or -- debt #1977 CRITICAL -- STALE: a
    # fallback file left over from an earlier invocation of this same script. Neither the
    # script-adjacent `.bth-results.json` nor a registered `--out` JSON is removed before a
    # run, so either can survive untouched across a crash that writes nothing new. Only the
    # per-run BTH_RESULTS_PATH temp file is inherently fresh (unique per run id); a fallback
    # file is trusted here only if its mtime is >= the wall-clock timestamp captured right
    # before this run's subprocess was spawned).
    crash_reminder_label: str | None = None
    pre_epistemic_dict = _parse_result_dict(metadata) if exit_code == 0 else {}
    has_epistemic_emission = exit_code == 0 and "epistemic_outcome" in pre_epistemic_dict

    if exit_code != 0 and epistemic_class in ("exploratory", "calibrating"):
        # Observation runs (spec §3.2): a non-zero exit is an error, never a verdict. A fresh,
        # complete payload's evaluated label is kept as tentative_outcome only, for the record.
        outcome = "error"
        outcome_error_reason = f"exit_code={exit_code}"
        payload_is_fresh = result_emission.source == "env_var" or (
            result_emission.mtime is not None and result_emission.mtime >= spawn_wall_time
        )
        if sidecar is not None and payload_is_fresh:
            try:
                meta_for_completeness = json.loads(metadata)
            except (json.JSONDecodeError, TypeError):
                meta_for_completeness = None
            if _result_schema_complete(meta_for_completeness, sidecar):
                candidate_outcome, candidate_reason = _evaluate_sidecar_outcome(
                    sidecar, metadata, resolved_mode
                )
                # Like the legacy guard ("never a pass on a failed process"), a crash keeps no
                # pass-direction label, not even a tentative one.
                if candidate_outcome not in ("error", "unknown") and (
                    candidate_outcome not in pass_direction_labels(sidecar)
                ):
                    tentative_outcome = candidate_outcome
                elif candidate_outcome == "error" and candidate_reason:
                    outcome_error_reason = f"exit_code={exit_code}; {candidate_reason}"
    elif exit_code != 0:
        outcome = "error"
        outcome_error_reason = f"exit_code={exit_code}"
        payload_is_fresh = result_emission.source == "env_var" or (
            result_emission.mtime is not None and result_emission.mtime >= spawn_wall_time
        )
        if sidecar is not None and payload_is_fresh:
            try:
                meta_for_completeness = json.loads(metadata)
            except (json.JSONDecodeError, TypeError):
                meta_for_completeness = None
            if _result_schema_complete(meta_for_completeness, sidecar):
                candidate_outcome, candidate_reason = _evaluate_sidecar_outcome(
                    sidecar, metadata, resolved_mode
                )
                candidate_spec = sidecar.outcomes.get(candidate_outcome)
                if candidate_outcome == "pass" or (
                    candidate_spec is not None
                    and is_pass_direction_outcome(sidecar, candidate_outcome, candidate_spec)
                ):
                    # Post-mortem reminders stay keyed as before: only a literal "pass"
                    # became "error" for them.
                    crash_reminder_label = (
                        "error" if candidate_outcome == "pass" else candidate_outcome
                    )
                    # Never a pass-direction label on a failed process -- any label the
                    # pass-direction rule (bathos.sidecar.is_pass_direction_outcome) accepts,
                    # not only the literal "pass". The reason records the exit code and the
                    # label that evaluation produced, so the crash and the verdict are both kept.
                    outcome_error_reason = (
                        f"exit_code={exit_code}; outcomes evaluated to {candidate_outcome} "
                        "despite non-zero exit"
                    )
                elif candidate_outcome == "error":
                    # Outcome evaluation itself failed (e.g. a malformed condition) --
                    # combine both facts rather than dropping the more specific reason.
                    if candidate_reason:
                        outcome_error_reason = f"exit_code={exit_code}; {candidate_reason}"
                elif candidate_outcome == "unknown":
                    # No outcome condition matched at all -- this is not a "label" worth
                    # recording on a crashed process, and an empty reason would silently
                    # drop the crash fact. Record it as the infrastructure error it is,
                    # with a reason that names both facts.
                    outcome = "error"
                    outcome_error_reason = f"exit_code={exit_code}; no outcome condition matched"
                else:
                    # A non-success label (fail/marginal/any custom name) is the honest
                    # pre-registered outcome -- record it, but keep the exit code fact
                    # queryable rather than dropping it behind an empty reason.
                    outcome = candidate_outcome
                    outcome_error_reason = f"exit_code={exit_code}"
    elif (
        sidecar is not None
        and epistemic_class not in ("exploratory", "calibrating")
        and not has_epistemic_emission
    ):
        # Exploratory and calibrating runs take the observation precedence below instead (§3.2).
        outcome, outcome_error_reason, metadata = _evaluate_sidecar_outcome_with_metadata(
            sidecar, metadata, resolved_mode
        )

    # A clean exit whose outcome could not be resolved used to be completely silent.
    if (
        sidecar is not None
        and exit_code == 0
        and epistemic_class not in ("exploratory", "calibrating")
        and not has_epistemic_emission
    ):
        unresolved = _unresolved_outcome_warning(
            sidecar,
            outcome,
            outcome_error_reason,
            result_emission.source,
            output_paths,
            epistemic_class=epistemic_class,
        )
        if unresolved:
            _emit_unresolved_outcome_warning(outcome, outcome_error_reason, unresolved)

    # Auto-register any files written to BTH_OUTPUT_DIR that weren't in --out
    registered_paths = set(output_paths)
    discovered = sorted(str(p) for p in bth_output_dir.rglob("*") if p.is_file())
    new_paths = [p for p in discovered if p not in registered_paths]
    if new_paths:
        output_paths = list(output_paths) + new_paths
        event("run.output_dir_discovered", count=len(new_paths), bth_output_dir=str(bth_output_dir))

    # Observation precedence (spec §3.2 rows 3-5): exploratory and calibrating runs that exited 0
    # store `observed`, with any [outcomes] label kept as tentative_outcome. A failed sanity check
    # short-circuits to invalid_measurement. Runs with a non-zero exit were handled by the guard.
    if sidecar is not None and exit_code == 0 and epistemic_class in ("exploratory", "calibrating"):
        outcome, outcome_error_reason, tentative_outcome, metadata = _apply_observation_precedence(
            sidecar, epistemic_class, metadata, bth_output_dir, resolved_mode
        )
        if tentative_outcome == "error" and outcome_error_reason and not has_epistemic_emission:
            unresolved = _unresolved_outcome_warning(
                sidecar,
                "error",
                outcome_error_reason,
                result_emission.source,
                output_paths,
                epistemic_class=epistemic_class,
            )
            if unresolved:
                _emit_unresolved_outcome_warning("error", outcome_error_reason, unresolved)
        elif outcome == "invalid_measurement" and outcome_error_reason:
            _advise(
                "invalid_measurement",
                f"outcome 'invalid_measurement': {outcome_error_reason}",
                outcome=outcome,
                reason=outcome_error_reason,
            )

    # Hard-fail [invariants] post-execution gate (spec 260707 §3.3; debt #2202):
    # if any declared invariant fails on a clean run, override outcome to "invariant_fail"
    # regardless of what [outcomes.*] concluded, preserving the original label in JSON.
    if (
        sidecar is not None
        and exit_code == 0
        and sidecar.invariants
        and outcome not in ("error", "invalid_measurement")
    ):
        violated_invariants = evaluate_invariants(sidecar, _parse_result_dict(metadata))
        if violated_invariants:
            would_have_been = outcome
            outcome = "invariant_fail"
            outcome_error_reason = json.dumps(
                {
                    "violated_invariants": violated_invariants,
                    "would_have_been": would_have_been,
                }
            )
            event(
                "run.invariant_failed",
                run_uuid=run.id,
                violated_invariants=violated_invariants,
                would_have_been=would_have_been,
            )

    # Spec 261026 D1 emission check: a clean run whose verdict names a declared non-residual
    # outcome must have emitted the [breakdown] summary columns. Advisory only: the outcome is
    # unchanged (the claim-bound gates refuse later). Exploratory runs read tentative_outcome.
    if sidecar is not None and sidecar.breakdown is not None and exit_code == 0:
        label = effective_label(outcome, tentative_outcome)
        if label_names_nonresidual_outcome(sidecar, label):
            missing = missing_breakdown_columns(sidecar, _parse_result_dict(metadata))
            if missing:
                event("run.breakdown_incomplete", outcome=label, missing=missing)
                _advise(
                    "breakdown_incomplete",
                    f"outcome {label!r} was reached but the run did not emit its [breakdown] "
                    f"summary columns: {', '.join(missing)}",
                    columns=missing,
                )

    # #6872 post-run synthetic guard: fail closed if synthetic=True was emitted while real
    # input-path CLI flags were passed to the script.
    if sidecar is not None and sidecar.result_schema.get("synthetic") == "bool":
        _, real_flags_post = _detect_synthetic_and_real_input_flags(argv)
        if real_flags_post and _parse_result_dict(metadata).get("synthetic") is True:
            synth_msg = (
                f"Result emitted synthetic=True while real input-path flag(s) "
                f"({', '.join(real_flags_post)}) were passed to the script."
            )
            event(
                "run.error",
                phase="synthetic_guard",
                exc_type="SyntheticGuardError",
                exc_msg=synth_msg,
                flags=real_flags_post,
            )
            print(f"Error: synthetic_guard_violated: {synth_msg}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append(
                    {
                        "code": "synthetic_guard_violated",
                        "message": synth_msg,
                        "flags": real_flags_post,
                    }
                )
            outcome = "error"
            outcome_error_reason = f"synthetic_guard_violated: {synth_msg}"
            status = "failed"
            if exit_code == 0:
                exit_code = 1

    # WP28 / Debt #3995: ingest and validate schema-conformant ProbeRecord JSON files from
    # <BTH_OUTPUT_DIR>/probe_records/*.probe.json (stack-agnostic; fails closed on invalid records).
    # Unconditionally strip runner-owned keys from script-emitted metadata so a script cannot
    # spoof unvalidated `probe_records`, `probe_ingest_error`, or `anti_dilution` via $BTH_RESULTS_PATH.
    metadata = _without_metadata_keys(
        metadata, "probe_records", "probe_ingest_error", "anti_dilution", "pushed_gate"
    )
    from bathos.errors import ProbeIngestError
    from bathos.probe_ingest import ingest_probe_records

    probe_ingest = None
    try:
        probe_ingest = ingest_probe_records(
            bth_output_dir,
            run_id=run.id,
            campaign_id=resolved_campaign_id or "",
        )
    except ProbeIngestError as exc:
        err_code = BathosErrorCode.PROBE_INGEST_ERROR.value
        hint = RESOLUTION_HINTS[BathosErrorCode.PROBE_INGEST_ERROR]
        probe_err_msg = str(exc)
        event(
            "run.probe_ingest_failed",
            run_uuid=run.id,
            error_code=err_code,
            error=probe_err_msg,
        )
        event(
            "run.error",
            phase="probe_ingest",
            exc_type=type(exc).__name__,
            exc_msg=probe_err_msg,
        )
        print(f"Error: {err_code}: {probe_err_msg}", file=sys.stderr)
        collected = run_advisories_var.get(None)
        if collected is not None:
            collected.append(
                {
                    "code": err_code,
                    "message": probe_err_msg,
                    "resolution_hint": hint,
                }
            )
        outcome = "error"
        outcome_error_reason = f"{err_code}: {probe_err_msg}"
        status = "failed"
        if exit_code == 0:
            exit_code = 1
        metadata = _with_metadata_key(
            metadata,
            "probe_ingest_error",
            {"error_code": err_code, "error": probe_err_msg},
            preserve_non_dict=True,
        )
    else:
        if probe_ingest.records:
            metadata = _with_metadata_key(
                metadata,
                "probe_records",
                probe_ingest.to_metadata_list(),
                preserve_non_dict=True,
            )
            event(
                "run.probe_records_ingested",
                run_uuid=run.id,
                count=len(probe_ingest.records),
                probe_ids=[rec.record.probe_id for rec in probe_ingest.records],
                stacks=list(probe_ingest.stacks),
            )

    # #3097 Post-guard epistemic outcome finalization: runs after [sanity], [invariants], and
    # synthetic_guard regardless of whether sidecar is None, never overriding failed/invalid runs.
    validated_epistemic_payload: dict[str, Any] | None = None
    if (
        has_epistemic_emission
        and exit_code == 0
        and outcome
        not in (
            "error",
            "invalid_measurement",
            "invariant_fail",
        )
    ):
        from bathos.epistemic import validate_epistemic_outcome_payload

        raw_ep = pre_epistemic_dict.get("epistemic_outcome")
        if isinstance(raw_ep, dict):
            ep_label = str(
                raw_ep.get("outcome_label") or raw_ep.get("label") or raw_ep.get("outcome") or ""
            ).strip()
            ep_payload: dict[str, Any] = dict(raw_ep)
        elif isinstance(raw_ep, str):
            ep_label = raw_ep.strip()
            ep_payload = dict(pre_epistemic_dict)
        else:
            ep_label = ""
            ep_payload = {}

        try:
            validated_epistemic_payload = validate_epistemic_outcome_payload(
                ep_label,
                ep_payload,
                workspace_root=resolve_workspace(durable_root).fs_root,
            )
            outcome = ep_label
            outcome_error_reason = ""
            tentative_outcome = None
            metadata = _with_metadata_key(
                metadata, "epistemic_outcome", validated_epistemic_payload
            )
        except EpistemicError as exc:
            err_code = BathosErrorCode.EPISTEMIC_OUTCOME_INVALID.value
            hint = RESOLUTION_HINTS[BathosErrorCode.EPISTEMIC_OUTCOME_INVALID]
            outcome = "error"
            outcome_error_reason = json.dumps(
                {
                    "error_code": err_code,
                    "error": str(exc),
                }
            )
            status = "failed"
            exit_code = 1
            event(
                "run.epistemic_invalid",
                run_uuid=run.id,
                error_code=err_code,
                error=str(exc),
            )
            print(f"Error: {err_code}: {exc}", file=sys.stderr)
            collected = run_advisories_var.get(None)
            if collected is not None:
                collected.append(
                    {
                        "code": err_code,
                        "message": str(exc),
                        "resolution_hint": hint,
                    }
                )

    # Emit calibration_probe_summary.json after observation precedence, [invariants], and synthetic
    # guard ONLY when final outcome == "observed" and exit_code == 0 (idea-004).
    if (
        sidecar is not None
        and epistemic_class == "calibrating"
        and exit_code == 0
        and outcome == "observed"
    ):
        try:
            from bathos.calibration_probe import summarize_calibration_probe

            cal_run_snapshot = dataclasses.replace(
                run,
                exit_code=exit_code,
                status=status,
                metadata=metadata,
                outcome=outcome,
                outcome_error_reason=outcome_error_reason,
                tentative_outcome=tentative_outcome,
            )
            cal_summary = summarize_calibration_probe(
                cal_run_snapshot,
                catalog_dir,
                sidecar=sidecar,
                result_dict=_parse_result_dict(metadata),
                workspace_root=durable_root,
            )
            cal_summary_path = bth_output_dir / "calibration_probe_summary.json"
            cal_summary_path.write_text(
                json.dumps(cal_summary.to_dict(), indent=2), encoding="utf-8"
            )
            cal_summary_str = str(cal_summary_path)
            if cal_summary_str not in output_paths:
                output_paths = list(output_paths) + [cal_summary_str]
            event(
                "run.calibration_probe_summary_written",
                run_uuid=run.id,
                established=cal_summary.established,
                path=cal_summary_str,
            )
        except Exception as exc:
            event(
                "run.error",
                phase="calibration_probe_summary",
                exc_type=type(exc).__name__,
                exc_msg=str(exc),
            )

    # Populate outcome_is_residual flag
    from bathos.sidecar import NEUTRAL_OUTCOME_LABELS

    outcome_is_residual = False
    if sidecar and outcome and outcome not in NEUTRAL_OUTCOME_LABELS and outcome != "error":
        spec = sidecar.outcomes.get(outcome)
        if spec:
            outcome_is_residual = getattr(spec, "is_residual", False)

    # Populate adversarial_check_status
    adversarial_check_status = ""
    if sidecar is None:
        adversarial_check_status = "n/a"
    elif any(
        getattr(outcome_spec, "adversarial_check", None) is not None
        for outcome_spec in sidecar.outcomes.values()
    ):
        adversarial_check_status = "present"
    else:
        adversarial_check_status = "missing"

    # Evaluate the selected branch's adversarial_check (v14). Distinct from the status field
    # above: that records whether a check was DECLARED, this records what happened when it ran.
    adversarial_check_result = None
    if sidecar is not None and outcome:
        adversarial_check_error = ""
        try:
            from bathos.sidecar import evaluate_adversarial_check_detailed

            adversarial_check_result, adversarial_check_error = evaluate_adversarial_check_detailed(
                sidecar, crash_reminder_label or outcome, json.loads(metadata) if metadata else {}
            )
        except (json.JSONDecodeError, TypeError):
            adversarial_check_result = None
        # A declared check that could not be evaluated must not vanish: record why, without
        # changing the outcome label (the check is advisory).
        if adversarial_check_error:
            detail = f"adversarial_check: {adversarial_check_error}"
            outcome_error_reason = (
                f"{outcome_error_reason}; {detail}" if outcome_error_reason else detail
            )

    # Step 4: Extract parity_run_type from doubly-nested metadata (AC-19)
    # parity_validate.py emits result["metadata"]["parity_run_type"] = "literature_parity"
    # We extract it to the Run column for gates (F2, F3) to query
    parity_run_type = None
    coverage_run_type = initial_coverage_run_type
    try:
        meta = json.loads(metadata) if metadata else {}
        parity_run_type = (meta or {}).get("metadata", {}).get("parity_run_type")
        if coverage_run_type is None and isinstance(meta, dict):
            nested_cov = (meta.get("metadata") or {}).get("coverage_run_type")
            top_cov = meta.get("coverage_run_type")
            cand_cov = nested_cov if isinstance(nested_cov, str) else top_cov
            if cand_cov in ("coverage_validation", "power_validation"):
                coverage_run_type = cand_cov
    except (json.JSONDecodeError, TypeError, AttributeError):
        # If metadata is invalid/empty JSON, parity_run_type stays None
        pass

    if requires_waiver_reason:
        # The script's own result JSON replaces the Run's metadata here; merge the waiver back in.
        metadata = _with_metadata_key(
            metadata, "requires_waiver", {"reason": requires_waiver_reason}
        )
    if linked_obs is not None:
        metadata = _with_metadata_key(metadata, "derived_from_observation", linked_obs.id)
    if holdout_record is not None:
        metadata = _with_metadata_key(metadata, "holdout", holdout_record)
        metadata = _with_metadata_key(
            metadata, "holdout_verified", bool(holdout_record.get("holdout_verified", False))
        )
    if auto_heldout_inputs:
        metadata = _with_metadata_key(metadata, "heldout_inputs", auto_heldout_inputs)
    if protocol_parity_dict is not None:
        metadata = _with_metadata_key(metadata, "protocol_parity", protocol_parity_dict)
    if deciding_check_for and deciding_check_for.strip():
        metadata = _with_metadata_key(metadata, "deciding_check_for", deciding_check_for.strip())
    if sanity_check_record is not None:
        metadata = _with_metadata_key(metadata, "sanity_check", sanity_check_record)
    if sidecar is not None and (sidecar.parity_record or sidecar.parity_binding_error):
        # WP19: the script's result JSON replaces the Run's metadata; merge the anchor back in.
        metadata = _merge_prereg_anchor(metadata, prereg.as_metadata())
    bound = sidecar is not None and bool(sidecar.parity_record or sidecar.parity_binding_error)
    order_facts = run_order_facts(
        clock_watch, prereg.order_witness() if bound else None, stamp_offset
    )
    if order_facts.get("stamp_jump_s"):
        print(
            f"warning: the wall clock stepped by {order_facts['stamp_jump_s']} s while run {run.id} "
            "was recorded, so its order against other records may be unknown. Run "
            "`bth doctor --clock`.",
            file=sys.stderr,
        )
    metadata = merge_run_order(metadata, order_facts)
    if sidecar is not None and sidecar.parity_regime:
        metadata = _merge_parity_regime(metadata, dict(sidecar.parity_regime))
    if parity_scope_meta := _sidecar_parity_scope_dict(sidecar):
        metadata = _with_metadata_key(metadata, "parity_scope", parity_scope_meta)
    if port_prov_meta := _sidecar_port_provenance_dict(sidecar):
        metadata = _with_metadata_key(metadata, "port_provenance", port_prov_meta)
    # #6928: unconditionally preserve launcher bathos identity across script result writes & env_capture="off".
    metadata = _with_metadata_key(metadata, "bathos", bathos_id)
    if pushed_gate_record is not None:
        metadata = _with_metadata_key(
            metadata, "pushed_gate", pushed_gate_record, preserve_non_dict=True
        )
    if pristine_ctx is not None:
        metadata = _with_metadata_key(metadata, "pristine_worktree", True)
        metadata = _with_metadata_key(metadata, "pristine_exec_root", str(cwd))

    explicit_run_label = _resolve_explicit_run_label(tags)
    parsed_result_dict = _parse_result_dict(metadata)
    if explicit_run_label and "run_label" not in parsed_result_dict:
        metadata = _with_metadata_key(metadata, "run_label", explicit_run_label)

    numeric_outcome_values = extract_numeric_outcome_values(parsed_result_dict, sidecar)
    if numeric_outcome_values and "outcome_values" not in parsed_result_dict:
        metadata = _with_metadata_key(
            metadata,
            "outcome_values",
            {"outcome": outcome, "values": numeric_outcome_values},
        )
    event(
        "run.outcome_evaluated",
        run_uuid=run.id,
        outcome=outcome,
        outcome_values=numeric_outcome_values,
    )

    ratchet_eval = None
    ratchet_ws_root: Path | None = None
    if sidecar is not None and exit_code == 0:
        try:
            from bathos.config import RatchetConfig, load_ratchet_config
            from bathos.ratchet import evaluate_run_ratchet_from_catalog, merge_ratchet_metadata
            from bathos.sidecar import expand_breakdown_aggregates
            from bathos.workspace import resolve_workspace

            try:
                ratchet_ws_root = resolve_workspace(durable_root).fs_root
            except Exception:
                ratchet_ws_root = durable_root
            try:
                ratchet_cfg = load_ratchet_config(ratchet_ws_root)
            except Exception:
                ratchet_cfg = RatchetConfig()
            has_harvested_bounds = any(
                agg.bound is not None for agg in expand_breakdown_aggregates(sidecar)[0].values()
            )
            if sidecar.ratchet is not None or (ratchet_cfg.enabled and has_harvested_bounds):
                ratchet_eval = evaluate_run_ratchet_from_catalog(
                    sidecar,
                    parsed_result_dict,
                    catalog_dir=catalog_dir,
                    project_slug=run.project_slug,
                    workspace_root=ratchet_ws_root,
                    allow_deferred=True,
                )
                if ratchet_eval is not None:
                    metadata = merge_ratchet_metadata(metadata, ratchet_eval.to_dict())
                    event(
                        "run.ratchet_evaluated",
                        run_uuid=run.id,
                        status=ratchet_eval.status,
                        pareto_quadrant=ratchet_eval.pareto_quadrant,
                        max_margin_burn=ratchet_eval.max_margin_burn,
                        max_utilization=ratchet_eval.max_utilization,
                    )
        except Exception as e:
            event("run.error", phase="ratchet", exc_type=type(e).__name__, exc_msg=str(e))

    # Debt #4024: compute runtime anti-dilution & per-component nondegeneracy diagnostics
    # without requiring extra [result_schema] TOML declarations.
    try:
        from bathos.sidecar import near_bound as _near_bound_fn
        from bathos.validate import compute_anti_dilution_diagnostics

        nb_hits = (
            _near_bound_fn(sidecar, _parse_result_dict(metadata))
            if (sidecar is not None and sidecar.breakdown is not None and exit_code == 0)
            else []
        )
        probe_list = (
            probe_ingest.to_metadata_list()
            if (probe_ingest is not None and probe_ingest.records)
            else []
        )
        anti_dilution = compute_anti_dilution_diagnostics(
            _parse_result_dict(metadata),
            sidecar=sidecar,
            probe_records=probe_list,
            near_bound_hits=nb_hits,
        )
        has_signal = (
            anti_dilution["dilution_ratio"] is not None
            or bool(anti_dilution["degenerate_components"])
            or bool(anti_dilution["component_nondegeneracy"])
            or bool(anti_dilution["advisories"])
        )
        if has_signal:
            metadata = _with_metadata_key(
                metadata, "anti_dilution", anti_dilution, preserve_non_dict=True
            )
            if (
                anti_dilution["dilution_status"] in ("diluted", "degenerate")
                or anti_dilution["degenerate_components"]
                or anti_dilution["advisories"]
            ):
                event(
                    "run.anti_dilution_advisory",
                    run_uuid=run.id,
                    dilution_status=anti_dilution["dilution_status"],
                    dilution_ratio=anti_dilution["dilution_ratio"],
                    degenerate_components=anti_dilution["degenerate_components"],
                )
                for adv_msg in anti_dilution["advisories"]:
                    _advise("anti_dilution", adv_msg)
    except Exception as e:
        event("run.error", phase="anti_dilution", exc_type=type(e).__name__, exc_msg=str(e))

    run = dataclasses.replace(
        run,
        duration_s=child_elapsed_s,
        exit_code=exit_code,
        status=status,
        metadata=metadata,
        outcome=outcome,
        outcome_error_reason=outcome_error_reason,
        tentative_outcome=tentative_outcome,
        outcome_is_residual=outcome_is_residual,
        adversarial_check_status=adversarial_check_status,
        adversarial_check_result=adversarial_check_result,
        output_paths=output_paths,
        parity_run_type=parity_run_type,
        coverage_run_type=coverage_run_type,
        # (debt #1071) The differential pre-flight already ran and passed by this point --
        # its short-circuit (outcome="invalid_measurement") returns before this code is ever
        # reached. Recording "passed" (not just leaving it None) is what lets a later Union
        # Gate/lint distinguish "instrument sensitivity was verified for this run" from
        # "no [differential] block was declared at all".
        differential_status=("passed" if sidecar and sidecar.differential else None),
        differential_off_value=(
            sidecar.differential.off if sidecar and sidecar.differential else None
        ),
        differential_on_value=(
            sidecar.differential.on if sidecar and sidecar.differential else None
        ),
    )

    # Obligation trigger 1 (§5.1): a computed outcome outside the pass direction opens an
    # obligation to explain it. Opt-in via BTH_OBLIGATION_OUTCOME_FAILED; a no-op otherwise,
    # which is the default. Opening is deliberately never fatal — a ledger write failure must
    # not lose a run that already completed and is about to be persisted.
    if sidecar is not None:
        try:
            from bathos.obligations import maybe_open
            from bathos.sidecar import is_failure_outcome
            from bathos.workspace import resolve_workspace

            ws_root = resolve_workspace(durable_root).fs_root
            # Exploratory and calibrating runs record an observation, not a verdict, so no
            # outcome_failed obligation opens whatever the tentative label or invalid_measurement
            # (spec §3.2, C5).
            if epistemic_class not in ("exploratory", "calibrating") and is_failure_outcome(
                sidecar, crash_reminder_label or outcome
            ):
                maybe_open(
                    ws_root,
                    "run",
                    run.id,
                    "outcome_failed",
                    detail=f"outcome={(crash_reminder_label or outcome)!r}",
                )
            # Trigger 3 (§5.3): the stricter bar failed on a run that otherwise landed on
            # this branch — the outcome is not to be believed at face value.
            if adversarial_check_result == "fired":
                spec = sidecar.outcomes.get(crash_reminder_label or outcome)
                maybe_open(
                    ws_root,
                    "run",
                    run.id,
                    "adversarial_check_fired",
                    detail=(
                        f"outcome={(crash_reminder_label or outcome)!r} but adversarial_check failed: "
                        f"{getattr(spec, 'adversarial_check', '') or ''}"
                    ),
                )
        except Exception as e:
            event("run.error", phase="obligation", exc_type=type(e).__name__, exc_msg=str(e))

    # Spec 261026 D6: a clean run whose worst-case aggregate sits at its bound opens a `near_bound`
    # obligation (default ON; env / .bth.toml opt out the advisory and the open, never the
    # claim-bound conclude check, which recomputes). Outside the exploratory guard above, so
    # observation runs open one too. Never fatal, like every obligation open.
    if sidecar is not None and sidecar.breakdown is not None and exit_code == 0:
        try:
            from bathos.obligations import maybe_open, trigger_enabled
            from bathos.sidecar import near_bound
            from bathos.workspace import resolve_workspace

            nb_root = resolve_workspace(durable_root).fs_root
            if trigger_enabled("near_bound", nb_root):
                hits = near_bound(sidecar, _parse_result_dict(metadata))
                if hits:
                    detail = "; ".join(f"{h.column}: {h.detail} ({h.kind})" for h in hits)
                    ob = maybe_open(nb_root, "run", run.id, "near_bound", detail=detail)
                    _advise(
                        "near_bound",
                        f"near_bound: result sits at its declared bound: {detail}. Record what was decided: "
                        "bth postmortem scaffold, fill [fork], then bth postmortem validate",
                        obligation_id=ob.obligation_id if ob else f"run_{run.id}_near_bound",
                    )
        except Exception as e:
            event("run.error", phase="near_bound", exc_type=type(e).__name__, exc_msg=str(e))

    if sidecar is not None and ratchet_eval is not None and exit_code == 0:
        try:
            from bathos.config import resolve_flag
            from bathos.obligations import maybe_open, open_obligation
            from bathos.workspace import resolve_workspace

            rb_root = ratchet_ws_root or resolve_workspace(durable_root).fs_root
            if ratchet_eval.status in {
                "warn",
                "gate_exceeded",
                "headroom_breach",
                "metric_missing",
                "baseline_invalid",
            }:
                _advise(
                    "margin_burn",
                    f"margin_burn ({ratchet_eval.status}): max_margin_burn={ratchet_eval.max_margin_burn!r}, "
                    f"max_utilization={ratchet_eval.max_utilization!r} (pareto={ratchet_eval.pareto_quadrant})",
                    run_id=run.id,
                    status=ratchet_eval.status,
                    pareto_quadrant=ratchet_eval.pareto_quadrant,
                )
            if (
                ratchet_eval.status in {"gate_exceeded", "headroom_breach"}
                and not ratchet_eval.justified
                and (
                    epistemic_class not in ("exploratory", "calibrating")
                    or sidecar.ratchet is not None
                )
            ):
                detail = (
                    f"status={ratchet_eval.status}, "
                    f"max_margin_burn={ratchet_eval.max_margin_burn!r}, "
                    f"max_utilization={ratchet_eval.max_utilization!r}"
                )
                if sidecar.ratchet is not None:
                    if resolve_flag(
                        "BTH_OBLIGATION_MARGIN_BURN",
                        "obligations",
                        "margin_burn",
                        rb_root,
                        default=True,
                    ):
                        open_obligation(rb_root, "run", run.id, "margin_burn", detail=detail)
                else:
                    maybe_open(rb_root, "run", run.id, "margin_burn", detail=detail)
        except Exception as e:
            event(
                "run.error",
                phase="margin_burn_obligation",
                exc_type=type(e).__name__,
                exc_msg=str(e),
            )

    if pristine_ctx is not None:
        from bathos.pristine import harvest_pristine_outputs

        declared_roots_for_harvest = (
            list(sidecar.outputs.roots) if sidecar and sidecar.outputs else []
        )
        output_paths = harvest_pristine_outputs(
            durable_root=durable_root,
            exec_root=cwd,
            output_paths=output_paths,
            declared_roots=declared_roots_for_harvest,
        )
        run = dataclasses.replace(run, output_paths=output_paths)

    refused_outputs: dict[str, Any] | None = None
    declared_roots: list[str] = []
    if current_mode():
        # Whether the declared roots are refused is part of the finished run, and costs only a
        # listing. The hashes themselves are taken after it is stored (below), so that a kill
        # while hashing loses only them.
        from bathos.output_tiers.reference import (
            PHASE_RUN_END,
            OutputTierError,
            expand_roots,
        )
        from bathos.workspace import resolve_workspace

        declared_roots = list(sidecar.outputs.roots) if sidecar and sidecar.outputs else []
        if sidecar and sidecar.outputs and declared_roots:
            try:
                expand_roots(
                    declared_roots,
                    resolve_workspace(durable_root).fs_root,
                    include=list(sidecar.outputs.include),
                    exclude=list(sidecar.outputs.exclude),
                )
            except OutputTierError as exc:
                refused_outputs = {
                    "phase": PHASE_RUN_END,
                    "output_metadata": [],
                    "refused": exc.error_code,
                    "refused_detail": exc.detail,
                }
        outputs_payload = refused_outputs or {}
        if outputs_payload.get("refused"):
            event(
                "run.outputs_refused",
                code=outputs_payload["refused"],
                detail=outputs_payload.get("refused_detail"),
            )
            if remote_strict_outputs:
                print(
                    f"Error: remote_outputs_undeclared: output roots refused ({outputs_payload['refused']}: "
                    f"{outputs_payload.get('refused_detail')})",
                    file=sys.stderr,
                )
                if exit_code == 0:
                    exit_code = 1
                run.exit_code = exit_code
                run.status = "failed"
                run.outcome, run.outcome_error_reason = _error_outcome_for_failed_run(
                    run.outcome,
                    run.outcome_error_reason,
                    f"exit_code={exit_code}; remote_outputs_undeclared: output roots refused "
                    f"({outputs_payload['refused']}: {outputs_payload.get('refused_detail')})",
                )
                outcome, outcome_error_reason = run.outcome, run.outcome_error_reason
                run.tentative_outcome = _tentative_for_failed_run(sidecar, run.tentative_outcome)
            else:
                print(
                    f"warning: output roots refused ({outputs_payload['refused']}: "
                    f"{outputs_payload.get('refused_detail')}); this run has no reference hash set",
                    file=sys.stderr,
                )
        finish_outcome = emit_event(
            kind="run.finished",
            entity=[run.id],
            data=run_event_data(run),
            cwd=durable_root,
            worktree_root=durable_root,
        )
        if validated_epistemic_payload is not None:
            emit_event(
                kind="run.epistemic_recorded",
                entity=[run.id],
                data={
                    "outcome": outcome,
                    "epistemic_outcome": validated_epistemic_payload,
                },
                cwd=durable_root,
                worktree_root=durable_root,
            )
        exit_code = apply_run_finished_exit_semantics(exit_code, finish_outcome)
    else:
        # Record parquet write with telemetry
        parquet_start = time.monotonic()
        try:
            write_run(run, catalog_dir)
        except Exception as e:
            event("run.error", phase="persist", exc_type=type(e).__name__, exc_msg=str(e))
            raise
        parquet_duration_ms = int((time.monotonic() - parquet_start) * 1000)
        parquet_path = catalog_dir / "runs" / run.project_slug / f"run_{run.id}.parquet"
        parquet_bytes = parquet_path.stat().st_size if parquet_path.exists() else 0
        event(
            "run.parquet_written",
            path=str(parquet_path),
            bytes=parquet_bytes,
            duration_ms=parquet_duration_ms,
        )

    # Clean up temp results file if it exists
    if results_temp_path.exists():
        with suppress(OSError):
            results_temp_path.unlink()
    # Advisory progress file (#105) goes with it; absent is the normal case.
    with suppress(OSError):
        progress_temp_path.unlink(missing_ok=True)
    with suppress(OSError):
        evidence_stores_temp_path.unlink(missing_ok=True)

    # Spec 261015 §3.4: once a confirmatory run promoting an observation is recorded
    # (rank >= 1, not crashed/invalid_measurement), transition observation status to 'promoted'.
    # Rank-0 holdouts (new_seeds / unit='seed', exploratory class) NEVER promote (§7.6).
    if (
        linked_obs is not None
        and epistemic_class in ("confirmatory", "legacy")
        and effective_holdout_rank is not None
        and effective_holdout_rank >= 1
        and outcome not in ("error", "invalid_measurement")
        and linked_obs.status != "promoted"
    ):
        try:
            from bathos.observations import update_observation_status

            update_observation_status(
                linked_obs.id,
                "promoted",
                reason=f"promoted by confirmatory run {run.id}",
                project_root=durable_root,
                catalog_dir=catalog_dir,
            )
        except Exception as e:  # pragma: no cover - never discard a persisted run
            event(
                "run.error", phase="observation_promote", exc_type=type(e).__name__, exc_msg=str(e)
            )

    # Output hashes come last: everything above is stored already, and hashing a large output can
    # take minutes in which the job may be killed.
    if not current_mode() and output_paths:
        # A legacy catalog has no run-end event: the run record itself keeps what the outputs were.
        from bathos.catalog import set_output_metadata
        from bathos.output_tiers.reference import legacy_run_end_metadata
        from bathos.workspace import resolve_workspace

        try:
            run.output_metadata = json.dumps(
                legacy_run_end_metadata(
                    output_paths,
                    fs_root=resolve_workspace(durable_root).fs_root,
                    cwd=durable_root,
                )
            )
            set_output_metadata(catalog_dir, run.project_slug, run.id, run.output_metadata)
        except Exception as e:  # noqa: BLE001 - recording must never fail a finished run
            event("run.error", phase="run_end_hashes", exc_type=type(e).__name__, exc_msg=str(e))

    if current_mode():
        # run.outputs_hashed (new at run end, flag-on only).
        #
        # Output-tiering standard (spec 261023 sections 3.1-3.3): the entries keep the legacy keys
        # and add `relpath` + `phase: "run_end"`, hashed uncapped; declared [outputs] roots are
        # expanded; a refused expansion is recorded as a tombstone (`refused`, no entries). When
        # roots are declared the emit is hard_fail, because `adopt` is closed to such a run and
        # a lost run-end event would leave it with no reference set at all.
        from bathos.output_tiers.reference import run_end_payload
        from bathos.workspace import resolve_workspace

        if output_paths or declared_roots:
            # The finished run is in the log; fold it now too. The command's own fold runs at
            # its end, which a kill while hashing never reaches.
            from bathos.runlog.ingest import ingest_after_write

            try:
                ingest_after_write(catalog_dir)
            except Exception as e:  # noqa: BLE001 - a failed refresh is caught up by the next
                event("run.error", phase="early_ingest", exc_type=type(e).__name__, exc_msg=str(e))

        outputs_payload = refused_outputs or run_end_payload(
            output_paths,
            declared_roots,
            fs_root=resolve_workspace(durable_root).fs_root,
            cwd=durable_root,
            include=list(sidecar.outputs.include) if sidecar and sidecar.outputs else [],
            exclude=list(sidecar.outputs.exclude) if sidecar and sidecar.outputs else [],
        )
        try:
            emit_event(
                kind="run.outputs_hashed",
                entity=[run.id],
                data=outputs_payload,
                cwd=durable_root,
                hard_fail=bool(declared_roots),
                worktree_root=durable_root,
            )
        except RunLogNotLaunchedError as e:
            # Not swallowed: the command exits non-zero. run.finished is written again so the
            # run does not stay "running" for the reaper; it has `outputs_declared` and no
            # run-end event, which is what keeps `adopt` closed.
            event("run.error", phase="outputs_hashed", exc_type=type(e).__name__, exc_msg=str(e))
            print(f"Error: {e}", file=sys.stderr)
            if exit_code == 0:
                exit_code = 1
            # The record is written from `run`, not from these locals: set its exit code and
            # status too, or the stored run stays "completed" with exit 0.
            run.exit_code = exit_code
            run.status = "failed"
            run.outcome, run.outcome_error_reason = _error_outcome_for_failed_run(
                run.outcome,
                run.outcome_error_reason,
                f"exit_code={exit_code}; run log not launched: {e}",
            )
            outcome, outcome_error_reason = run.outcome, run.outcome_error_reason
            run.tentative_outcome = _tentative_for_failed_run(sidecar, run.tentative_outcome)
            emit_event(
                kind="run.finished",
                entity=[run.id],
                data=run_event_data(run),
                cwd=durable_root,
                worktree_root=durable_root,
            )
            if validated_epistemic_payload is not None:
                emit_event(
                    kind="run.epistemic_recorded",
                    entity=[run.id],
                    data={"outcome": outcome, "epistemic_outcome": validated_epistemic_payload},
                    cwd=durable_root,
                    worktree_root=durable_root,
                )

    run_outcome_var.set((run.outcome, run.outcome_error_reason))
    _notify_if_slurm_ingest_skipped(run.id)

    # Link this run into campaign_runs (the table campaign review/conclude actually
    # read from). The run only exists in the cool tier until compacted, so compact
    # first — add_run_to_campaign looks the run up in the warm `runs` table.
    # Membership is the cool parquet campaign_id column. Compact (or review) ingests
    # campaign_runs later — do not open bathos.db writable from array tasks.
    return exit_code
