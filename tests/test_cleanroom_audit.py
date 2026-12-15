"""Tests for WP25 (Clean-room trace audit L3, spec leak scan, similarity scan) & WP29b (`CLEANROOM_LOG_MISSING`)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.mcp import mcp_cleanroom_audit_tool, mcp_cleanroom_spec_scan_tool
from bathos.parity.cleanroom_audit import (
    audit_cleanroom_record,
    cleanroom_audit_path,
    load_cleanroom_audit,
    scan_spec_leaks,
)
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_mcp import policy_generate_payload, policy_latch_payload
from bathos.parity.cleanroom_policy import deny_log_path, record_canary_result_in_log
from bathos.parity.cleanroom_session import open_session
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import JudgementActor, append_judgement
from bathos.parity.ledger import (
    KIND_DECLARATION,
    append_entry,
    pair_identity_key,
    pair_key_string,
)
from bathos.parity.record_audit import audit_parity_record, record_dispatch_actor
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0, canonical_json, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_env_seed import keyed_both_sides, without_declared_frameworks
from tests._parity_registry_seed import (
    DEFAULT_TEST_COMMITS,
    DEFAULT_TEST_REGISTRY_ID,
    seed_verified_registry,
)

runner = CyclopticRunner()

_FIXTURES_DIR = Path(__file__).parent / "fixtures" / "cleanroom"


@pytest.fixture(autouse=True)
def _pin_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _git_init(repo: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Dev User"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("# cleanroom repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "initial root"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _git_commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel_path], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", message],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _write_clean_transcript(path: Path, *, session_id: str, cwd: Path, read_target: Path) -> Path:
    entries = [
        {
            "type": "user",
            "sessionId": session_id,
            "cwd": str(cwd),
            "uuid": "u-1",
            "timestamp": "2026-12-08T10:00:00Z",
            "message": {"role": "user", "content": "Implement cleanroom helper."},
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "cwd": str(cwd),
            "uuid": "a-1",
            "timestamp": "2026-12-08T10:00:01Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "Read",
                        "input": {"file_path": str(read_target)},
                    }
                ],
            },
        },
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


def _setup_wp25_workspace(
    tmp_path: Path,
    *,
    record_id: str = "cr-audit-rec-1",
    surface: str = "claude_code",
    with_l2_os: bool = True,
) -> dict[str, Any]:
    store_dir = tmp_path / "parity_store"
    store = ParityStore(store_dir)
    repo = tmp_path / "impl_repo"
    repo.mkdir(parents=True)
    base_sha = _git_init(repo)

    upstream = tmp_path / "upstream_pkg"
    (upstream / "src").mkdir(parents=True)
    up_file = upstream / "src" / "attention_kernel.py"
    up_file.write_text(
        "def compute_scaled_scores(queries, keys, scale_factor=1.0):\n"
        "    total = 0.0\n"
        "    for q_val, k_val in zip(queries, keys):\n"
        "        total += (q_val * k_val) * scale_factor\n"
        "    return total\n",
        encoding="utf-8",
    )

    spec_file = tmp_path / "spec.md"
    spec_file.write_text(
        "# Functional Specification\n\nCompute dot-product scores scaled by a positive factor.\n",
        encoding="utf-8",
    )
    spec_sha = hashlib.sha256(spec_file.read_bytes()).hexdigest()

    policy_path = tmp_path / "cleanroom_policy.toml"
    gen = policy_generate_payload(
        record=record_id,
        mode="enforce",
        worktree=str(repo),
        output=str(policy_path),
        write_marker=False,
        upstream_checkout=[str(upstream)],
        identifying_string=["upstream_secret_symbol"],
        parity_store=str(store_dir),
        surface=surface,
    )
    deny_policy_sha = gen["deny_policy_sha256"]

    session_id = "sess-impl-01"
    dispatch_id = "dsp_aabbccddeeff0011"
    decl_toml = f"""\
[parity]
record_id = "{record_id}"

[implementation]
name = "clean_impl"
repo = "https://github.com/bathos-tests/clean_impl"
paths = ["src/clean_impl.py"]

[[reference]]
id = "upstream-ref"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }}

[provenance]
spec_sha256 = "{spec_sha}"
deny_policy_sha256 = "{deny_policy_sha}"
implementer_sessions = ["{session_id}"]
"""
    decl_sha = store.put_bytes(decl_toml.encode("utf-8"))
    decl_dict = tomllib.loads(decl_toml)
    append_entry(
        store,
        kind=KIND_DECLARATION,
        record_id=record_id,
        declaration_sha256=decl_sha,
        pair_key=pair_key_string(pair_identity_key(decl_dict)),
        payload={"record_id": record_id},
    )

    person = JudgementActor(kind="person", name="Marielle Rossi")
    open_session(
        store,
        record_id=record_id,
        role="implementer",
        surface=surface,
        pair=SessionPair(session_id, dispatch_id),
        opened_by=person,
        prompt_author=person,
        prompt_sha256=spec_sha,
        deny_policy_sha256=deny_policy_sha,
        worktree=repo,
        spec_sha256=spec_sha,
    )

    gen2 = policy_generate_payload(
        record=record_id,
        mode="enforce",
        worktree=str(repo),
        output=str(policy_path),
        write_marker=True,
        upstream_checkout=[str(upstream)],
        identifying_string=["upstream_secret_symbol"],
        parity_store=str(store_dir),
        surface=surface,
    )
    latched_sha = gen2["deny_policy_sha256"]
    policy_latch_payload(
        session_id=session_id,
        worktree=str(repo),
        parity_store=str(store_dir),
        surface=surface,
        run_probe=(surface == "claude_code"),
    )
    if surface == "claude_code" and with_l2_os:
        record_canary_result_in_log(
            store,
            session_id=session_id,
            record_id=record_id,
            deny_policy_sha256=latched_sha,
            surface=surface,
            mode="enforce",
            passed=True,
            top_level_passed=True,
            child_process_passed=True,
            os_layer_active=True,
            mechanism="bwrap",
        )

    impl_commit = _git_commit_file(
        repo,
        "src/clean_impl.py",
        "def dot_product(xs, ys, factor=1.0):\n"
        "    return sum(x * y for x, y in zip(xs, ys)) * factor\n",
        f"Implement clean dot_product\n\nBathos-Session: {session_id}\n",
    )

    dispatch_file = repo / ".praxia" / "dispatch_runs.jsonl"
    dispatch_file.parent.mkdir(parents=True, exist_ok=True)
    dispatch_file.write_text(
        json.dumps(
            {
                "event": "dispatch",
                "dispatch_id": dispatch_id,
                "session_id": session_id,
                "agent_id": "",
                "working_dir": str(repo),
                "role": "implementer",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    transcript_file = _write_clean_transcript(
        tmp_path / "archive" / f"{session_id}.jsonl",
        session_id=session_id,
        cwd=repo,
        read_target=spec_file,
    )

    return {
        "store_dir": store_dir,
        "store": store,
        "repo": repo,
        "base_sha": base_sha,
        "impl_commit": impl_commit,
        "upstream": upstream,
        "up_file": up_file,
        "policy_path": policy_path,
        "policy_sha": deny_policy_sha,
        "spec_file": spec_file,
        "spec_sha": spec_sha,
        "session_id": session_id,
        "dispatch_id": dispatch_id,
        "dispatch_file": dispatch_file,
        "transcript_file": transcript_file,
        "record_id": record_id,
    }


def test_wp25_clean_session_achieves_l3_and_persists_record(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    res = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )

    assert res["level_achieved"] == "L2-os"
    assert res["l3"] is True
    assert res["display_level"] == "L2-os + L3"
    assert res["primary_finding_count"] == 0
    assert any(
        s["session_id"] == fx["session_id"]
        and s["agent_id"] == ""
        and s["working_dir"] == str(fx["repo"])
        for s in res["sessions"]
    )
    assert isinstance(res["sha256"], str) and len(res["sha256"]) == 64

    loaded = load_cleanroom_audit(fx["store"], fx["record_id"])
    assert loaded is not None
    assert loaded["sha256"] == res["sha256"]
    assert cleanroom_audit_path(fx["store"], fx["record_id"]).is_file()


def test_wp25_nc_transcript_read_upstream_and_subagent_agent_id(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)

    sub_transcript = _FIXTURES_DIR / "transcript_subagent.jsonl"
    assert sub_transcript.is_file()

    # Copy top-level fixture and also inject an upstream Read for the implementer session.
    tainted_transcript = tmp_path / "tainted.jsonl"
    tainted_entry = {
        "type": "assistant",
        "sessionId": fx["session_id"],
        "cwd": str(fx["repo"]),
        "uuid": "a-taint",
        "timestamp": "2026-12-08T10:05:00Z",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_bad",
                    "name": "Read",
                    "input": {"file_path": str(fx["up_file"])},
                }
            ],
        },
    }
    tainted_transcript.write_text(json.dumps(tainted_entry) + "\n", encoding="utf-8")

    res = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[tainted_transcript, sub_transcript],
        base_commit=fx["base_sha"],
    )

    assert res["l3"] is False
    assert any(f["code"] == "UPSTREAM_ACCESS_IN_TRANSCRIPT" for f in res["findings"])
    assert any(e["upstream_access"] for e in res["derived_read_log"])
    # Subagent transcript from fixture contributes non-empty agent_id session metadata.
    assert any(s["agent_id"] != "" for s in res["sessions"])


def test_wp25_nc_commit_without_trailer_withholds_l3_and_person_judgement_maps(
    tmp_path: Path,
) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    unmapped_sha = _git_commit_file(
        fx["repo"],
        "src/clean_impl.py",
        "def dot_product(xs, ys, factor=1.0):\n    return 0.0\n",
        "Edit implementation without session trailer",
    )

    res_fail = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    assert res_fail["l3"] is False
    assert any(
        f["code"] == "UNMAPPED_COMMIT" and f["commit"] == unmapped_sha for f in res_fail["findings"]
    )

    # An agent judgement must NOT satisfy person-only commit attribution.
    append_judgement(
        fx["store_dir"],
        {
            "id": "jdg_aaaabbbbcccc0001",
            "step": "issue_clean_room",
            "subject": f"commit:{unmapped_sha}",
            "choice": fx["session_id"],
            "rationale": "agent attribution attempt",
            "wrong_if": "session differs",
            "actor": {"kind": "agent", "name": "helper", "dispatch_id": "dsp_9999888877776666"},
            "created_at": "2026-12-08T10:10:00Z",
        },
    )
    res_still_fail = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    assert res_still_fail["l3"] is False

    # A person's judgement record maps the untrailered commit cleanly.
    append_judgement(
        fx["store_dir"],
        {
            "id": "jdg_aaaabbbbcccc0002",
            "step": "issue_clean_room",
            "subject": f"commit:{unmapped_sha}",
            "choice": fx["session_id"],
            "rationale": "Verified authored in declared implementer session.",
            "wrong_if": "git log shows different author",
            "actor": {"kind": "person", "name": "Marielle Rossi"},
            "created_at": "2026-12-08T10:15:00Z",
        },
    )
    res_pass = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    assert res_pass["l3"] is True


def test_wp25_nc_undeclared_committing_and_dispatch_sessions_flagged(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    _git_commit_file(
        fx["repo"],
        "src/clean_impl.py",
        "def dot_product(xs, ys, factor=1.0):\n    return 1.0\n",
        "Rogue commit\n\nBathos-Session: sess-rogue-99\n",
    )
    rogue_dispatch = tmp_path / "rogue_dispatches.jsonl"
    rogue_dispatch.write_text(
        fx["dispatch_file"].read_text(encoding="utf-8")
        + json.dumps(
            {
                "event": "dispatch",
                "dispatch_id": "dsp_deadbeef00001111",
                "session_id": "sess-undeclared-dsp",
                "agent_id": "sub-1",
                "working_dir": str(fx["repo"]),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[rogue_dispatch],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    codes = {f["code"] for f in res["findings"]}
    assert "UNDECLARED_COMMITTING_SESSION" in codes
    assert "UNDECLARED_DISPATCH_SESSION" in codes
    assert res["l3"] is False


def test_wp25_spec_leak_scan_deterministic_and_adjudicated(tmp_path: Path) -> None:
    upstream = tmp_path / "up"
    (upstream / "pkg").mkdir(parents=True)
    up_file = upstream / "pkg" / "attention_kernel.py"
    up_file.write_text(
        "def attention_softmax(logits, axis=-1):\n    return logits\n",
        encoding="utf-8",
    )

    spec_text = "Reproduce behavior described alongside upstream note.\n"
    discrepancy_doc = {
        "implementer_view_sha256": "a" * 64,
        "discrepancy": [
            {
                "id": "disc-1",
                "kind": "numeric_diff",
                "locations": [
                    {
                        "role": "upstream_note",
                        "says": (
                            "See attention_kernel.py:12 and `attention_softmax(logits, axis=-1)` "
                            "for denominator scaling."
                        ),
                    }
                ],
            }
        ],
    }

    scan1 = scan_spec_leaks(
        spec_text=spec_text,
        discrepancy_doc=discrepancy_doc,
        upstream_root=upstream,
        upstream_files=["pkg/attention_kernel.py"],
        upstream_identifiers=["attention_softmax"],
    )
    scan2 = scan_spec_leaks(
        spec_text=spec_text,
        discrepancy_doc=discrepancy_doc,
        upstream_root=upstream,
        upstream_files=["pkg/attention_kernel.py"],
        upstream_identifiers=["attention_softmax"],
    )
    assert scan1["clean"] is False
    assert scan1["flags"] == scan2["flags"]
    assert scan1["scan_output_sha256"] == scan2["scan_output_sha256"]
    assert [f["flag_id"] for f in scan1["flags"]] == [
        f"{scan1['scan_output_sha256']}:{idx}" for idx in range(len(scan1["flags"]))
    ]
    assert all(not f["adjudicated"] for f in scan1["flags"])

    # Adjudicate every flag with a person's judgement record.
    adjudications = [
        {
            "id": f"jdg_adj_{idx:08d}",
            "step": "adjudicate_spec_leak",
            "subject": f"spec_flag:{flag['flag_id']}",
            "choice": "false_positive_safe",
            "rationale": "Reviewed and cleared",
            "wrong_if": "leaks implementation detail",
            "actor": {"kind": "person", "name": "Marielle Rossi"},
        }
        for idx, flag in enumerate(scan1["flags"])
    ]
    scan_cleared = scan_spec_leaks(
        spec_text=spec_text,
        discrepancy_doc=discrepancy_doc,
        upstream_root=upstream,
        upstream_files=["pkg/attention_kernel.py"],
        upstream_identifiers=["attention_softmax"],
        adjudications=adjudications,
    )
    assert scan_cleared["unadjudicated_count"] == 0
    assert scan_cleared["clean"] is True


def test_wp25_similarity_scan_flags_copied_function_as_supplementary(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    copied_impl = (
        "def compute_renamed_scores(q_inputs, k_inputs, factor_scale=1.0):\n"
        "    accum = 0.0\n"
        "    for q_elem, k_elem in zip(q_inputs, k_inputs):\n"
        "        accum += (q_elem * k_elem) * factor_scale\n"
        "    return accum\n"
    )
    _git_commit_file(
        fx["repo"],
        "src/clean_impl.py",
        copied_impl,
        f"Rewrite helper cleanly\n\nBathos-Session: {fx['session_id']}\n",
    )

    res = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    sim_flags = [f for f in res["findings"] if f["code"] == "SIMILARITY_MATCH"]
    assert sim_flags
    assert all(f["supplementary"] is True for f in sim_flags)
    # Supplementary similarity flags alone do not block primary L3 status.
    assert res["primary_finding_count"] == 0
    assert res["l3"] is True


def test_wp25_nc_unwired_surface_caps_at_l1(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, surface="cursor", with_l2_os=False)
    res = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    assert res["level_achieved"] == "L1"
    assert res["l3"] is False
    assert any(f["code"] == "UNWIRED_SURFACE" for f in res["findings"])


def test_wp25_runtime_import_and_spec_scan_free_of_pyarrow(tmp_path: Path) -> None:
    spec_file = tmp_path / "spec.md"
    spec_file.write_text("Clean spec without leaks.\n", encoding="utf-8")
    code = (
        "import sys\n"
        "from bathos.parity.cleanroom_audit import scan_spec_leaks\n"
        "res = scan_spec_leaks(spec_text='Clean spec without leaks.')\n"
        "assert res['clean'] is True\n"
        "assert 'pyarrow' not in sys.modules, f'pyarrow imported: {sys.modules.keys()}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"


def test_wp25_cli_and_mcp_roundtrip(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)

    scan_cli = runner.invoke(
        cli_app,
        [
            "cleanroom",
            "spec-scan",
            "--spec",
            str(fx["spec_file"]),
            "--upstream-root",
            str(fx["upstream"]),
            "--json",
        ],
    )
    assert scan_cli.exit_code == 0, scan_cli.stderr
    scan_data = json.loads(scan_cli.stdout)
    assert scan_data["ok"] is True
    assert scan_data["clean"] is True

    audit_cli = runner.invoke(
        cli_app,
        [
            "cleanroom",
            "audit",
            fx["record_id"],
            "--parity-store",
            str(fx["store_dir"]),
            "--worktree",
            str(fx["repo"]),
            "--impl-path",
            "src/clean_impl.py",
            "--policy",
            str(fx["policy_path"]),
            "--upstream-checkout",
            str(fx["upstream"]),
            "--spec",
            str(fx["spec_file"]),
            "--dispatch-record",
            str(fx["dispatch_file"]),
            "--transcript",
            str(fx["transcript_file"]),
            "--base-commit",
            fx["base_sha"],
            "--json",
        ],
    )
    assert audit_cli.exit_code == 0, audit_cli.stderr
    audit_data = json.loads(audit_cli.stdout)
    assert audit_data["ok"] is True
    assert audit_data["l3"] is True
    assert audit_data["display_level"] == "L2-os + L3"

    mcp_scan = asyncio.run(
        mcp_cleanroom_spec_scan_tool(
            spec_text="Call `attention_kernel.py:12` directly.",
            upstream_root=str(fx["upstream"]),
            upstream_files=["src/attention_kernel.py"],
        )
    )
    assert mcp_scan["ok"] is True
    assert mcp_scan["clean"] is False

    mcp_audit = asyncio.run(
        mcp_cleanroom_audit_tool(
            record_id=fx["record_id"],
            parity_store=str(fx["store_dir"]),
            worktree=str(fx["repo"]),
            impl_paths=["src/clean_impl.py"],
            policy_path=str(fx["policy_path"]),
            upstream_checkout=str(fx["upstream"]),
            spec_path=str(fx["spec_file"]),
            dispatch_records=[str(fx["dispatch_file"])],
            transcript_paths=[str(fx["transcript_file"])],
            base_commit=fx["base_sha"],
        )
    )
    assert mcp_audit["ok"] is True
    assert mcp_audit["l3"] is True


def _build_wp29b_record(
    tmp_path: Path,
    *,
    record_id: str,
    clean_room: bool,
) -> dict[str, Any]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git_sha = _git_init(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    store = ParityStore(store_dir)

    dsp1 = "dsp_1111222233334444"
    dsp2 = "dsp_5555666677778888"
    record_dispatch_actor(store_dir, dsp1, agent_name="metric-author")
    record_dispatch_actor(store_dir, dsp2, agent_name="tol-author")
    append_judgement(
        store_dir,
        {
            "id": "jdg_1111000000000001",
            "step": "choose_metric",
            "subject": "record/use:use-tol",
            "choice": "max_abs_diff <= 1e-4",
            "rationale": "Exact elementwise bound.",
            "alternatives": [{"option": "rtol=1e-2", "why_set_aside": "too loose"}],
            "wrong_if": "any residue exceeds 1e-4",
            "actor": {"kind": "agent", "name": "metric-author", "dispatch_id": dsp1},
            "created_at": "2026-11-23T10:00:00+00:00",
        },
    )
    append_judgement(
        store_dir,
        {
            "id": "jdg_1111000000000002",
            "step": "set_tolerance",
            "subject": "record/tolerance:tol-default",
            "choice": "atol=1e-4, rtol=1e-4",
            "rationale": "Standard precision floor.",
            "wrong_if": "fp64 differs significantly",
            "actor": {"kind": "agent", "name": "tol-author", "dispatch_id": dsp2},
            "created_at": "2026-11-23T10:01:00+00:00",
        },
    )
    seed_verified_registry(
        store,
        drift_status="pass",
        drift_timestamp=datetime.now(UTC).isoformat(),
        drift_run_id="drift-clean-1",
    )

    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    extra_cr = "\n[clean_room]\nenabled = true\n" if clean_room else ""
    decl_toml = f"""\
[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "model"
instrumentation = "instrumented"
mode = "confirmatory"
strictness = "inconclusive_blocks"
badge_min_tier = "toy"
prior_runs = []
control = false

[implementation]
name = "aminx"
repo = "https://github.com/bathos-tests/aminx"
licence = "MIT"
third_party = false
paths = ["README.md"]

[[reference]]
id = "upstream-ref"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }}
licence = "MIT"

[registry]
registry_id = "{DEFAULT_TEST_REGISTRY_ID}"
drift_status_max_age_days = 30

[[use]]
id = "use-tol"
purpose = "Verify residue score equivalence"
output_type = "scores"
quantity = "scores"
parity_kind = "within_tolerance"
metric = {{ id = "max_abs_diff", impl = "bathos.parity.metrics:compare_within_tolerance" }}
negative_control = {{ kind = "perturbed_weights", impl = "nc.py", expect = "fail" }}
judgement_id = "jdg_1111000000000001"
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[[tolerance]]
id = "tol-default"
dtype = "float32"
applies_to = ["model"]
atol = 1e-4
rtol = 1e-4
basis = "owner_stated"
judgement_id = "jdg_1111000000000002"

[[cell_plan]]
use_id = "use-tol"
component_id = "model"
knob_setting = {{}}
axis_value = {{ target = "1ubq" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
tolerance_id = "tol-default"

[environment]
pool_critical = [{pool_str}]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
{extra_cr}
"""
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(without_declared_frameworks(decl_toml), encoding="utf-8")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    pc = decl["cell_plan"][0]
    cid = compute_cell_id(
        pc["component_id"],
        pc["use_id"],
        pc["knob_setting"],
        pc["axis_value"],
        pc["data_tier"],
        pc["pairing"],
    )
    declare_parity_record(decl_path, parity_store=store_dir)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()

    env_sha = store.put_bytes(
        canonical_json(
            {
                "schema": "env_blob/1",
                "env_completeness": "complete",
                "git": {
                    "status": "captured",
                    "commit": {"status": "captured", "value": git_sha},
                    "dirty": {"status": "captured", "value": False},
                },
            }
        ).encode("utf-8")
    )
    run_id = f"run-{record_id}"
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash=git_sha,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            env_blob_sha256=env_sha,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=run_id,
            timestamp=LEDGER_CLOCK + timedelta(minutes=10),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    ours_in_sha = put_input_bytes(store, b"ours-1ubq").sha256
    ref_in_sha = put_input_bytes(store, b"ref-1ubq").sha256
    calls = keyed_both_sides(store_dir, run_id, package="aminx")
    for rec in calls:
        rec["runtime_versions"] = {"ours": "none", "reference": "none"}
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id=run_id,
        ours_arrays={"scores": np.array([1.0, 2.0], dtype=np.float32)},
        reference_arrays={"scores": np.array([1.0, 2.0], dtype=np.float32)},
        input_sha256={"ours": [ours_in_sha], "reference": [ref_in_sha]},
        ref_env_blob_sha256=env_sha,
        witnesses={
            "reference_checkout": {
                "commit": DEFAULT_TEST_COMMITS["test"],
                "dirty": False,
                "status": "ok",
            }
        },
        compared_calls=calls,
    )
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
    )
    register_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir)
    report_path, _rep = build_parity_report(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
    )
    return {
        "repo": repo,
        "git_sha": git_sha,
        "store_dir": store_dir,
        "store": store,
        "cat_dir": cat_dir,
        "decl_path": decl_path,
        "result_path": graded.result_path,
        "report_path": report_path,
        "record_id": record_id,
    }


def test_wp29b_record_audit_cleanroom_links_and_non_cleanroom_unaffected(tmp_path: Path) -> None:
    # 1. Non-clean-room record passes with no clean-room logs and no cleanroom_links field.
    non_cr = _build_wp29b_record(tmp_path / "non_cr", record_id="wp29b-std-1", clean_room=False)
    std_verdict = audit_parity_record(
        non_cr["record_id"],
        decl_path=non_cr["decl_path"],
        result_path=non_cr["result_path"],
        report_path=non_cr["report_path"],
        parity_store=non_cr["store_dir"],
        catalog_dir=non_cr["cat_dir"],
        start_dir=non_cr["repo"],
        track_run=False,
    )
    assert std_verdict["ok"] is True
    assert std_verdict["exit_code"] == 0
    assert "cleanroom_links" not in std_verdict

    # 2. clean_room record WITHOUT deny log or L3 audit fails with CLEANROOM_LOG_MISSING (exit 1).
    cr = _build_wp29b_record(tmp_path / "with_cr", record_id="wp29b-cr-1", clean_room=True)
    missing_verdict = audit_parity_record(
        cr["record_id"],
        decl_path=cr["decl_path"],
        result_path=cr["result_path"],
        report_path=cr["report_path"],
        parity_store=cr["store_dir"],
        catalog_dir=cr["cat_dir"],
        start_dir=cr["repo"],
        track_run=False,
    )
    assert missing_verdict["ok"] is False
    assert missing_verdict["exit_code"] == 1
    assert any(b["code"] == "CLEANROOM_LOG_MISSING" for b in missing_verdict["breaks"])

    # 3. Populate WP24 deny log + WP25 L3 audit -> passes (exit 0) and records cleanroom_links.
    store = cr["store"]
    upstream_dir = tmp_path / "with_cr" / "upstream_dummy"
    upstream_dir.mkdir(parents=True, exist_ok=True)
    probe_file = upstream_dir / "ref.py"
    probe_file.write_text("x = 1\n", encoding="utf-8")
    pol_path = tmp_path / "with_cr" / "cr_policy.toml"
    gen = policy_generate_payload(
        record=cr["record_id"],
        mode="enforce",
        worktree=str(cr["repo"]),
        output=str(pol_path),
        write_marker=True,
        upstream_checkout=[str(upstream_dir)],
        parity_store=str(cr["store_dir"]),
        surface="claude_code",
    )
    person = JudgementActor(kind="person", name="Marielle Rossi")
    open_session(
        store,
        record_id=cr["record_id"],
        role="implementer",
        surface="claude_code",
        pair=SessionPair("sess-cr-29b", ""),
        opened_by=person,
        prompt_author=person,
        prompt_sha256="d" * 64,
        deny_policy_sha256=gen["deny_policy_sha256"],
        worktree=cr["repo"],
        spec_sha256="c" * 64,
    )
    policy_latch_payload(
        session_id="sess-cr-29b",
        worktree=str(cr["repo"]),
        parity_store=str(cr["store_dir"]),
        surface="claude_code",
        run_probe=True,
    )
    audit_cleanroom_record(
        cr["record_id"],
        store=store,
        worktree=cr["repo"],
        impl_paths=["README.md"],
        base_commit=cr["git_sha"],
    )

    ok_cli = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            cr["record_id"],
            "--decl-path",
            str(cr["decl_path"]),
            "--report-path",
            str(cr["report_path"]),
            "--parity-store",
            str(cr["store_dir"]),
            "--catalog-dir",
            str(cr["cat_dir"]),
            "--project-root",
            str(cr["repo"]),
            "--json",
        ],
    )
    assert ok_cli.exit_code == 0, ok_cli.stderr
    ok_payload = json.loads(ok_cli.stdout)
    assert ok_payload["ok"] is True
    assert ok_payload["cleanroom_links"]["deny_log_entry_count"] >= 1
    assert ok_payload["cleanroom_links"]["cleanroom_audit_sha256"]

    # 4. Delete deny log -> breaks with CLEANROOM_LOG_MISSING and exits 1 via CLI.
    deny_log_path(store).unlink()
    deleted_cli = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            cr["record_id"],
            "--decl-path",
            str(cr["decl_path"]),
            "--report-path",
            str(cr["report_path"]),
            "--parity-store",
            str(cr["store_dir"]),
            "--catalog-dir",
            str(cr["cat_dir"]),
            "--project-root",
            str(cr["repo"]),
            "--json",
        ],
    )
    assert deleted_cli.exit_code == 1
    deleted_payload = json.loads(deleted_cli.stdout)
    assert any(b["code"] == "CLEANROOM_LOG_MISSING" for b in deleted_payload["breaks"])
