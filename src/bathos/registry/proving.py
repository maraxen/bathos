"""Proving-test runner for ``inert`` and ``refused`` alias-map knobs (spec §3.10, §4.3, WP10b).

Never calls ``pytest.skip``: skipped, xfailed, failed, errored, or uncollected
proving tests all count as NOT passed and fail closed.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.catalog import record_run
from bathos.config import default_catalog_dir
from bathos.git import GitState, capture_git_state
from bathos.parity.store import require_parity_store, resolve_start_dir
from bathos.registry.alias_map import (
    SEMANTICS_TEST_PREFIX,
    RefusalWaiver,
    alias_map_sha256,
    load_alias_map,
    load_not_plumbed_allowlist,
)
from bathos.registry.models import AliasEntry
from bathos.registry.store import load_registry, save_proving_record
from bathos.schema import Run

_PROVING_PLUGIN_SOURCE = '''"""Ephemeral pytest plugin capturing exact nodeid outcomes for bth registry prove."""
from __future__ import annotations

import json
import os


def pytest_runtest_logreport(report) -> None:
    out_path = os.environ.get("BTH_PROVING_OUTCOMES_FILE")
    if not out_path:
        return
    record = {
        "nodeid": report.nodeid,
        "when": report.when,
        "outcome": report.outcome,
        "wasxfail": bool(getattr(report, "wasxfail", False)),
    }
    with open(out_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\\n")
'''


@dataclass(frozen=True)
class ProvingEntryResult:
    """Per-row proving evaluation outcome."""

    ref: str
    kind: str
    targets: tuple[str, ...]
    parity_test_ids: tuple[str, ...]
    status: str
    passed_tests: tuple[str, ...] = ()
    failed_tests: tuple[str, ...] = ()
    missing_tests: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ref": self.ref,
            "kind": self.kind,
            "targets": list(self.targets),
            "parity_test_ids": list(self.parity_test_ids),
            "status": self.status,
            "passed_tests": list(self.passed_tests),
            "failed_tests": list(self.failed_tests),
            "missing_tests": list(self.missing_tests),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProvingEntryResult:
        """Deserialize from mapping."""
        return cls(
            ref=str(data["ref"]),
            kind=str(data["kind"]),
            targets=tuple(str(t) for t in data.get("targets", ())),
            parity_test_ids=tuple(str(p) for p in data.get("parity_test_ids", ())),
            status=str(data["status"]),
            passed_tests=tuple(str(p) for p in data.get("passed_tests", ())),
            failed_tests=tuple(str(p) for p in data.get("failed_tests", ())),
            missing_tests=tuple(str(p) for p in data.get("missing_tests", ())),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class ProvingRecord:
    """Immutable proving-test record persisted at ``<store>/proving/<proving_run_id>.json``."""

    proving_run_id: str
    registry_id: str
    alias_map_sha256: str
    status: str
    rows: tuple[ProvingEntryResult, ...]
    waivers: tuple[RefusalWaiver, ...]
    not_covered: tuple[str, ...]
    passed_nodeids: tuple[str, ...] = ()
    failed_nodeids: tuple[str, ...] = ()
    missing_nodeids: tuple[str, ...] = ()
    bth_run_id: str = ""
    host: str = ""
    timestamp: str = ""
    schema_version: str = "1.0.0"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "proving_run_id": self.proving_run_id,
            "registry_id": self.registry_id,
            "alias_map_sha256": self.alias_map_sha256,
            "status": self.status,
            "rows": [r.to_dict() for r in self.rows],
            "waivers": [w.to_dict() for w in self.waivers],
            "not_covered": list(self.not_covered),
            "passed_nodeids": list(self.passed_nodeids),
            "failed_nodeids": list(self.failed_nodeids),
            "missing_nodeids": list(self.missing_nodeids),
            "bth_run_id": self.bth_run_id,
            "host": self.host,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProvingRecord:
        """Deserialize from mapping."""
        return cls(
            schema_version=str(data.get("schema_version", "1.0.0")),
            proving_run_id=str(data["proving_run_id"]),
            registry_id=str(data.get("registry_id", "")),
            alias_map_sha256=str(data["alias_map_sha256"]),
            status=str(data["status"]),
            rows=tuple(ProvingEntryResult.from_dict(r) for r in data.get("rows", ())),
            waivers=tuple(
                RefusalWaiver(
                    ref=str(w["ref"]),
                    targets=tuple(str(t) for t in w.get("targets", ())),
                    cell_selector=str(w["cell_selector"]),
                    reason_code=str(w.get("reason_code", "refused_by_design")),
                    label=str(w.get("label", "refused by design")),
                    reason_text=str(w.get("reason_text", "")),
                    parity_test_ids=tuple(str(p) for p in w.get("parity_test_ids", ())),
                )
                for w in data.get("waivers", ())
            ),
            not_covered=tuple(str(r) for r in data.get("not_covered", ())),
            passed_nodeids=tuple(str(n) for n in data.get("passed_nodeids", ())),
            failed_nodeids=tuple(str(n) for n in data.get("failed_nodeids", ())),
            missing_nodeids=tuple(str(n) for n in data.get("missing_nodeids", ())),
            bth_run_id=str(data.get("bth_run_id", "")),
            host=str(data.get("host", "")),
            timestamp=str(data.get("timestamp", "")),
        )


@dataclass(frozen=True)
class ProvingResult:
    """Result returned by :func:`run_proving_tests`."""

    record: ProvingRecord
    record_path: Path | None
    bth_run_id: str
    exit_code: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize result for CLI/MCP JSON output."""
        return {
            **self.record.to_dict(),
            "record_path": str(self.record_path) if self.record_path is not None else None,
            "exit_code": self.exit_code,
        }


def load_outcomes_jsonl(
    outcomes_path: Path | str,
    *,
    declared_waves: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Parse an outcomes JSONL file into ``nodeid -> status`` (``passed|failed|skipped|xfail``).

    Follows aminx ``_outcomes.py`` semantics: only ``mutant in (None, '')`` records
    count; any ``wasxfail``, ``failed``, ``error``, or ``skipped`` fails closed;
    ``skipped`` is never treated as a pass.
    """
    path = Path(outcomes_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Proving outcomes file not found: {path}")

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no} is not valid JSON: {exc}") from exc
        if not isinstance(row, dict):
            continue
        if row.get("mutant") not in (None, ""):
            continue
        nodeid = row.get("nodeid")
        if not isinstance(nodeid, str) or not nodeid:
            continue
        grouped[nodeid].append(row)

    states: dict[str, str] = {}
    for nodeid, rows in grouped.items():
        if any(bool(r.get("wasxfail")) for r in rows):
            states[nodeid] = "xfail"
            continue
        if any(r.get("outcome") in {"failed", "error"} for r in rows):
            states[nodeid] = "failed"
            continue
        if any(r.get("outcome") == "skipped" for r in rows):
            states[nodeid] = "skipped"
            continue
        expected_wave = declared_waves.get(nodeid) if declared_waves else None
        call_passed = any(
            r.get("when") == "call"
            and r.get("outcome") == "passed"
            and (expected_wave is None or r.get("wave") == expected_wave)
            for r in rows
        )
        states[nodeid] = "passed" if call_passed else "failed"
    return states


def _run_pytest_nodeids(
    nodeids: Sequence[str],
    *,
    repo_root: Path,
    python_executable: str | None = None,
    extra_args: Sequence[str] = (),
) -> tuple[dict[str, str], int]:
    """Execute *nodeids* in a pytest subprocess and capture exact per-nodeid outcomes."""
    if not nodeids:
        return {}, 0
    resolved_root = repo_root.expanduser().resolve()
    if not resolved_root.is_dir():
        raise FileNotFoundError(f"Proving repo_root does not exist: {resolved_root}")

    with tempfile.TemporaryDirectory(prefix="bth_proving_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        plugin_path = tmp_dir / "_bth_proving_capture.py"
        plugin_path.write_text(_PROVING_PLUGIN_SOURCE, encoding="utf-8")
        outcomes_file = tmp_dir / "outcomes.jsonl"

        env = os.environ.copy()
        py_parts = [str(tmp_dir), str(resolved_root)]
        if (resolved_root / "src").is_dir():
            py_parts.append(str(resolved_root / "src"))
        if env.get("PYTHONPATH"):
            py_parts.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(py_parts)
        env["BTH_PROVING_OUTCOMES_FILE"] = str(outcomes_file)

        cmd = [
            python_executable or sys.executable,
            "-m",
            "pytest",
            "-q",
            "--rootdir",
            str(resolved_root),
            "-p",
            "_bth_proving_capture",
            *extra_args,
            *nodeids,
        ]
        proc = subprocess.run(
            cmd,
            cwd=resolved_root,
            env=env,
            capture_output=True,
            text=True,
        )
        states = load_outcomes_jsonl(outcomes_file) if outcomes_file.is_file() else {}
        return states, proc.returncode


def _test_func_name(nodeid: str) -> str:
    return nodeid.rsplit("::", 1)[-1].split("[", 1)[0]


def _resolve_entries_and_store(
    *,
    alias_map: Sequence[AliasEntry] | Path | str | None,
    registry_id: str | None,
    parity_store: Path | str | None,
    repo_root: Path | str | None,
) -> tuple[tuple[AliasEntry, ...], str, Any | None]:
    resolved_reg_id = ""
    store = None
    start_dir: Path | None = None
    if isinstance(alias_map, (str, Path)):
        start_dir = resolve_start_dir(alias_map)
    elif repo_root is not None:
        start_dir = resolve_start_dir(repo_root)

    if parity_store is not None or registry_id:
        store, _res = require_parity_store(explicit=parity_store, start_dir=start_dir)

    if alias_map is None:
        if not registry_id or store is None:
            raise ValueError("run_proving_tests requires either 'alias_map' or 'registry_id'")
        snap = load_registry(store, registry_id)
        return snap.alias_map, snap.registry_id, store

    if registry_id and store is not None:
        snap = load_registry(store, registry_id)
        resolved_reg_id = snap.registry_id

    entries = (
        load_alias_map(alias_map)
        if isinstance(alias_map, (str, Path))
        else tuple(alias_map)
    )
    return entries, resolved_reg_id, store


def _record_tracked_proving_run(
    *,
    run_id: str,
    record: ProvingRecord,
    record_path: Path | None,
    exit_code: int,
    catalog_dir: Path,
    project_slug: str,
    repo_root: Path | None,
    git_state: GitState | None,
) -> None:
    if git_state is not None:
        git_hash = str(git_state.hash or "unknown")
        git_branch = str(git_state.branch or "unknown")
        git_dirty = bool(git_state.dirty)
    else:
        git_hash = "unknown"
        git_branch = "unknown"
        git_dirty = False

    cmd_target = record.registry_id or record.alias_map_sha256[:12]
    run = Run(
        id=run_id,
        project_slug=project_slug,
        command=f"bth registry prove {cmd_target}",
        argv=["bth", "registry", "prove", cmd_target],
        git_hash=git_hash,
        git_branch=git_branch,
        git_dirty=git_dirty,
        exit_code=exit_code,
        status="completed",
        outcome="pass" if exit_code == 0 else "fail",
        output_paths=[str(record_path)] if record_path is not None else [],
        hostname=record.host,
        metadata=json.dumps(
            {
                "proving_run_id": record.proving_run_id,
                "registry_id": record.registry_id,
                "alias_map_sha256": record.alias_map_sha256,
                "proving_status": record.status,
                "waiver_count": len(record.waivers),
                "not_covered": list(record.not_covered),
                "passed_count": len(record.passed_nodeids),
                "failed_count": len(record.failed_nodeids),
                "missing_count": len(record.missing_nodeids),
            },
            sort_keys=True,
        ),
        tags=[
            "registry_proving",
            f"proving_status:{record.status}",
            *(
                [f"registry:{record.registry_id}"]
                if record.registry_id
                else []
            ),
        ],
    )
    record_run(run, catalog_dir, cwd=repo_root if repo_root and repo_root.is_dir() else None)


def run_proving_tests(
    alias_map: Sequence[AliasEntry] | Path | str | None = None,
    *,
    registry_id: str | None = None,
    repo_root: Path | str | None = None,
    outcomes_path: Path | str | None = None,
    proving_outcomes: Mapping[str, bool] | AbstractSet[str] | None = None,
    not_plumbed: AbstractSet[str] | None = None,
    allowlist_path: Path | str | None = None,
    allowlist_scoped_targets: AbstractSet[str] | None = None,
    extra_pytest_args: Sequence[str] = (),
    python_executable: str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    project_slug: str = "",
    fail_on_not_covered: bool = False,
) -> ProvingResult:
    """Execute or evaluate proving tests for ``inert`` and ``refused`` alias rows."""
    if not_plumbed is not None and allowlist_path is not None:
        raise ValueError("Pass either 'not_plumbed' or 'allowlist_path', not both")
    if allowlist_path is not None:
        not_plumbed = load_not_plumbed_allowlist(allowlist_path)

    entries, resolved_reg_id, store = _resolve_entries_and_store(
        alias_map=alias_map,
        registry_id=registry_id,
        parity_store=parity_store,
        repo_root=repo_root,
    )
    target_rows = tuple(
        e for e in entries if e.kind in {"inert", "refused"}
    )

    git_state = (  # before the tests run and the record is written
        capture_git_state(Path(repo_root).expanduser().resolve())
        if repo_root is not None and Path(repo_root).expanduser().is_dir()
        else None
    )
    declared_nodeids = sorted(
        {nid for entry in target_rows for nid in entry.parity_test_ids}
    )

    states: dict[str, str] = {}
    if proving_outcomes is not None:
        if isinstance(proving_outcomes, Mapping):
            states = {
                nid: ("passed" if bool(proving_outcomes.get(nid, False)) else "failed")
                for nid in declared_nodeids
                if nid in proving_outcomes
            }
        else:
            states = {nid: "passed" for nid in declared_nodeids if nid in proving_outcomes}
    elif outcomes_path is not None:
        states = load_outcomes_jsonl(outcomes_path)
    elif declared_nodeids:
        if repo_root is None:
            raise ValueError(
                "run_proving_tests requires 'repo_root' (or 'outcomes_path') when proving tests are declared"
            )
        states, _pytest_rc = _run_pytest_nodeids(
            declared_nodeids,
            repo_root=Path(repo_root),
            python_executable=python_executable,
            extra_args=extra_pytest_args,
        )

    row_results: list[ProvingEntryResult] = []
    waivers: list[RefusalWaiver] = []
    not_covered: list[str] = []
    passed_set: set[str] = set()
    failed_set: set[str] = set()
    missing_set: set[str] = set()
    has_rejection = False

    for entry in target_rows:
        if entry.equivalence == "exclusion":
            has_rejection = True
            row_results.append(
                ProvingEntryResult(
                    ref=entry.ref,
                    kind=entry.kind,
                    targets=entry.targets,
                    parity_test_ids=entry.parity_test_ids,
                    status="inert_rejected" if entry.kind == "inert" else "not_covered",
                    reason="exclusion_cannot_be_inert_or_refused",
                )
            )
            if entry.kind == "refused":
                not_covered.append(entry.ref)
            continue

        if entry.kind == "inert":
            if not entry.parity_test_ids:
                has_rejection = True
                row_results.append(
                    ProvingEntryResult(
                        ref=entry.ref,
                        kind=entry.kind,
                        targets=entry.targets,
                        parity_test_ids=entry.parity_test_ids,
                        status="inert_rejected",
                        reason="missing_proving_test",
                    )
                )
                continue

            if any(
                _test_func_name(nid).startswith(SEMANTICS_TEST_PREFIX)
                for nid in entry.parity_test_ids
            ):
                has_rejection = True
                row_results.append(
                    ProvingEntryResult(
                        ref=entry.ref,
                        kind=entry.kind,
                        targets=entry.targets,
                        parity_test_ids=entry.parity_test_ids,
                        status="inert_rejected",
                        reason="semantics_test_forbidden",
                    )
                )
                continue

            scoped_targets = [
                t
                for t in entry.targets
                if allowlist_scoped_targets is None or t in allowlist_scoped_targets
            ]
            if scoped_targets and (
                not_plumbed is None or any(t not in not_plumbed for t in scoped_targets)
            ):
                has_rejection = True
                row_results.append(
                    ProvingEntryResult(
                        ref=entry.ref,
                        kind=entry.kind,
                        targets=entry.targets,
                        parity_test_ids=entry.parity_test_ids,
                        status="inert_rejected",
                        reason="not_in_not_plumbed_allowlist",
                    )
                )
                continue

            passed = [nid for nid in entry.parity_test_ids if states.get(nid) == "passed"]
            missing = [nid for nid in entry.parity_test_ids if nid not in states]
            failed = [
                nid
                for nid in entry.parity_test_ids
                if nid in states and states[nid] != "passed"
            ]
            passed_set.update(passed)
            missing_set.update(missing)
            failed_set.update(failed)

            if missing or failed:
                has_rejection = True
                row_results.append(
                    ProvingEntryResult(
                        ref=entry.ref,
                        kind=entry.kind,
                        targets=entry.targets,
                        parity_test_ids=entry.parity_test_ids,
                        status="inert_rejected",
                        passed_tests=tuple(passed),
                        failed_tests=tuple(failed),
                        missing_tests=tuple(missing),
                        reason="proving_test_not_passed",
                    )
                )
            else:
                row_results.append(
                    ProvingEntryResult(
                        ref=entry.ref,
                        kind=entry.kind,
                        targets=entry.targets,
                        parity_test_ids=entry.parity_test_ids,
                        status="proved_inert",
                        passed_tests=tuple(passed),
                    )
                )
            continue

        # entry.kind == "refused"
        if any(
            _test_func_name(nid).startswith(SEMANTICS_TEST_PREFIX)
            for nid in entry.parity_test_ids
        ):
            has_rejection = True
            not_covered.append(entry.ref)
            row_results.append(
                ProvingEntryResult(
                    ref=entry.ref,
                    kind=entry.kind,
                    targets=entry.targets,
                    parity_test_ids=entry.parity_test_ids,
                    status="not_covered",
                    reason="semantics_test_forbidden",
                )
            )
            continue

        if not entry.parity_test_ids:
            not_covered.append(entry.ref)
            if fail_on_not_covered:
                has_rejection = True
            row_results.append(
                ProvingEntryResult(
                    ref=entry.ref,
                    kind=entry.kind,
                    targets=entry.targets,
                    parity_test_ids=entry.parity_test_ids,
                    status="not_covered",
                    reason="missing_proving_test",
                )
            )
            continue

        passed = [nid for nid in entry.parity_test_ids if states.get(nid) == "passed"]
        missing = [nid for nid in entry.parity_test_ids if nid not in states]
        failed = [
            nid
            for nid in entry.parity_test_ids
            if nid in states and states[nid] != "passed"
        ]
        passed_set.update(passed)
        missing_set.update(missing)
        failed_set.update(failed)

        if missing or failed:
            has_rejection = True
            not_covered.append(entry.ref)
            row_results.append(
                ProvingEntryResult(
                    ref=entry.ref,
                    kind=entry.kind,
                    targets=entry.targets,
                    parity_test_ids=entry.parity_test_ids,
                    status="not_covered",
                    passed_tests=tuple(passed),
                    failed_tests=tuple(failed),
                    missing_tests=tuple(missing),
                    reason="proving_test_not_passed",
                )
            )
            continue

        selector = entry.targets[0] if entry.targets else entry.ref
        waiver = RefusalWaiver(
            ref=entry.ref,
            targets=entry.targets,
            cell_selector=selector,
            reason_code="refused_by_design",
            label="refused by design",
            reason_text=entry.note,
            parity_test_ids=entry.parity_test_ids,
        )
        waivers.append(waiver)
        row_results.append(
            ProvingEntryResult(
                ref=entry.ref,
                kind=entry.kind,
                targets=entry.targets,
                parity_test_ids=entry.parity_test_ids,
                status="refused_by_design",
                passed_tests=tuple(passed),
            )
        )

    exit_code = 1 if has_rejection else 0
    run_id = str(uuid.uuid4())
    host = socket.gethostname()
    now_iso = datetime.now(UTC).isoformat()
    record = ProvingRecord(
        proving_run_id=run_id,
        registry_id=resolved_reg_id,
        alias_map_sha256=alias_map_sha256(entries),
        status="pass" if exit_code == 0 else "fail",
        rows=tuple(sorted(row_results, key=lambda r: r.ref)),
        waivers=tuple(sorted(waivers, key=lambda w: w.ref)),
        not_covered=tuple(sorted(not_covered)),
        passed_nodeids=tuple(sorted(passed_set)),
        failed_nodeids=tuple(sorted(failed_set)),
        missing_nodeids=tuple(sorted(missing_set)),
        bth_run_id=run_id,
        host=host,
        timestamp=now_iso,
    )

    record_path: Path | None = None
    if store is not None:
        record_path = save_proving_record(store, record)

    cat_dir = (
        Path(catalog_dir).resolve()
        if catalog_dir is not None
        else (
            Path(os.environ["BTH_CATALOG_DIR"]).resolve()
            if os.environ.get("BTH_CATALOG_DIR")
            else default_catalog_dir()
        )
    )
    resolved_repo_root = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    slug = project_slug or (resolved_repo_root.name if resolved_repo_root is not None else "registry")
    _record_tracked_proving_run(
        run_id=run_id,
        record=record,
        record_path=record_path,
        exit_code=exit_code,
        catalog_dir=cat_dir,
        project_slug=slug,
        repo_root=resolved_repo_root,
        git_state=git_state,
    )
    return ProvingResult(
        record=record,
        record_path=record_path,
        bth_run_id=run_id,
        exit_code=exit_code,
    )
