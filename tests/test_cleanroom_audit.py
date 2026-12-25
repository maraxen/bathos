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

from bathos import mcp_auth
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.errors import BathosErrorCode, CleanroomAuditError
from bathos.mcp import mcp_cleanroom_audit_tool, mcp_cleanroom_spec_scan_tool
from bathos.parity.cleanroom_audit import (
    audit_cleanroom_record,
    cleanroom_audit_path,
    collect_dispatch_records,
    collect_transcript_events,
    load_cleanroom_audit,
    scan_implementation_similarity,
    scan_spec_leaks,
)
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_mcp import policy_generate_payload, policy_latch_payload
from bathos.parity.cleanroom_policy import (
    deny_log_path,
    evaluate_cleanroom_hook,
    record_canary_result_in_log,
)
from bathos.parity.cleanroom_session import open_session, seal_session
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
from bathos.parity.record_audit import (
    AuditUsageError,
    _record_is_clean_room,
    audit_parity_record,
    record_dispatch_actor,
)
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
    seal: bool = True,
    hook_call: bool = True,
    preexisting: bool = False,
    declared_spec: bool = True,
    declared_policy: str = "",
) -> dict[str, Any]:
    store_dir = tmp_path / "parity_store"
    store = ParityStore(store_dir)
    repo = tmp_path / "impl_repo"
    repo.mkdir(parents=True)
    base_sha = _git_init(repo)
    if preexisting:
        _git_commit_file(repo, "src/clean_impl.py", "def dot_product():\n    ...\n", "stub")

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
implementer_sessions = ["{session_id}"]
"""
    if not declared_spec:
        decl_toml = decl_toml.replace(f'spec_sha256 = "{spec_sha}"\n', "")
    if declared_policy:
        decl_toml += f'deny_policy_sha256 = "{declared_policy}"\n'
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

    person = JudgementActor(kind="person", name="Marielle Rossi")
    opened = open_session(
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

    # A clean session has at least one tool call that went through the hook, and is sealed.
    if hook_call:
        evaluate_cleanroom_hook(
            {
                "session_id": session_id,
                "tool_name": "Read",
                "tool_input": {"file_path": str(spec_file)},
                "cwd": str(repo),
            },
            store=store,
        )
    session_key = json.loads(opened.payload)["session_key"]
    fx = {
        "session_key": session_key,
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
    if seal:
        _seal_fixture_session(fx)
    return fx


def _seal_fixture_session(fx: dict[str, Any]) -> None:
    seal_session(
        fx["store"],
        record_id=fx["record_id"],
        role="implementer",
        key=fx["session_key"],
        segment=0,
        transcript=fx["transcript_file"],
        dispatch_records=fx["dispatch_file"],
    )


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

    assert res["level_achieved"] == "L2-hook"
    assert res["l3"] is True
    assert (
        res["display_level"]
        == "L2-hook; transcript search clean (arguments of 1 of 1 tool calls searched)"
    )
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
            "step": "issue_clean_room",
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
    fx = _setup_wp25_workspace(tmp_path, seal=False)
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
    _seal_fixture_session(fx)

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


def test_wp25_cli_and_mcp_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert (
        audit_data["display_level"]
        == "L2-hook; transcript search clean (arguments of 1 of 1 tool calls searched)"
    )

    mcp_scan = asyncio.run(
        mcp_cleanroom_spec_scan_tool(
            spec_text="Call `attention_kernel.py:12` directly.",
            upstream_root=str(fx["upstream"]),
            upstream_files=["src/attention_kernel.py"],
        )
    )
    assert mcp_scan["ok"] is True
    assert mcp_scan["clean"] is False

    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
    token = mcp_auth.get_or_create_token()

    mcp_no_tok = asyncio.run(
        mcp_cleanroom_audit_tool(
            record_id=fx["record_id"],
            parity_store=str(fx["store_dir"]),
            worktree=str(fx["repo"]),
        )
    )
    assert mcp_no_tok["error_code"] == BathosErrorCode.AUTH_ERROR.value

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
            token=token,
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
    ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    calls = keyed_both_sides(
        store_dir, run_id, package="aminx", ours_arrays=ours_arr, ref_arrays=ref_arr
    )
    for rec in calls:
        rec["runtime_versions"] = {"ours": "none", "reference": "none"}
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id=run_id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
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


def test_wp25_nc_zero_commits_and_dirty_worktree_withhold_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)

    # A later base_commit does not replace the base recorded at open.
    res_later = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["impl_commit"],
    )
    assert res_later["l3"] is False
    assert any(f["code"] == "OVERRIDE_DIFFERS" for f in res_later["findings"])

    # Zero commits in base..HEAD range must fail closed (l3=False).
    subprocess.run(["git", "reset", "-q", "--hard", fx["base_sha"]], cwd=fx["repo"], check=True)
    res_zero = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        transcript_paths=[fx["transcript_file"]],
    )
    assert res_zero["l3"] is False
    assert any(f["code"] == "UNVERIFIED_COMMIT_HISTORY" for f in res_zero["findings"])
    subprocess.run(["git", "reset", "-q", "--hard", fx["impl_commit"]], cwd=fx["repo"], check=True)

    # Missing/nonexistent worktree must fail closed (l3=False).
    res_no_wt = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=tmp_path / "does_not_exist",
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
    )
    assert res_no_wt["l3"] is False
    assert any(f["code"] == "UNVERIFIED_COMMIT_HISTORY" for f in res_no_wt["findings"])

    # Uncommitted dirty edit under declared impl_paths fails closed.
    (fx["repo"] / "src" / "clean_impl.py").write_text("dirty = True\n", encoding="utf-8")
    res_dirty = audit_cleanroom_record(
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
    assert res_dirty["l3"] is False
    assert any(f["code"] == "DIRTY_IMPL_PATH" for f in res_dirty["findings"])


def test_wp25_nc_cross_record_latch_corrupt_transcript_missing_policy_and_subagent_dir(
    tmp_path: Path,
) -> None:
    fx = _setup_wp25_workspace(tmp_path)

    # 1. Cross-record latch must NOT carry L2-hook / L2-os across records.
    other_wt = tmp_path / "other_wt"
    other_wt.mkdir()
    _git_init(other_wt)
    other_pol = tmp_path / "other_pol.toml"
    policy_generate_payload(
        record="other-rec",
        mode="enforce",
        worktree=str(other_wt),
        output=str(other_pol),
        write_marker=True,
        upstream_checkout=[str(fx["upstream"])],
        parity_store=str(fx["store_dir"]),
        surface="claude_code",
    )
    policy_latch_payload(
        session_id="sess-cross-rec",
        worktree=str(other_wt),
        parity_store=str(fx["store_dir"]),
        surface="claude_code",
        run_probe=True,
    )
    bad_wt = tmp_path / "bad_wt"
    bad_wt.mkdir()
    base2 = _git_init(bad_wt)
    _git_commit_file(
        bad_wt,
        "src/clean_impl.py",
        "def ok():\n    return 1\n",
        "Commit\n\nBathos-Session: sess-cross-rec\n",
    )
    # Seed declaration + open on record_id="rec-cross-check" reusing "sess-cross-rec" latched to "other-rec".
    cross_store = fx["store"]
    decl_cross = """\
[parity]
record_id = "rec-cross-check"

[implementation]
name = "cross"
repo = "https://github.com/bathos-tests/cross"
paths = ["src/clean_impl.py"]

[provenance]
spec_sha256 = ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
implementer_sessions = ["sess-cross-rec"]
"""
    d_sha = cross_store.put_bytes(decl_cross.encode("utf-8"))
    append_entry(
        cross_store,
        kind=KIND_DECLARATION,
        record_id="rec-cross-check",
        declaration_sha256=d_sha,
        pair_key=pair_key_string(pair_identity_key(tomllib.loads(decl_cross))),
        payload={"record_id": "rec-cross-check"},
    )
    res_cross = audit_cleanroom_record(
        "rec-cross-check",
        store=cross_store,
        worktree=bad_wt,
        impl_paths=["src/clean_impl.py"],
        base_commit=base2,
    )
    assert res_cross["level_achieved"] == "L1"
    assert res_cross["l3"] is False
    assert any(f["code"] == "CROSS_RECORD_LATCH_MISMATCH" for f in res_cross["findings"])

    # 2. Corrupt JSONL line in transcript must emit TRANSCRIPT_CORRUPT and fail closed.
    bad_tf = tmp_path / "corrupt_transcript.jsonl"
    bad_tf.write_text('{"type":"user"}\n{NOT VALID JSON\n', encoding="utf-8")
    res_corrupt = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=fx["policy_path"],
        upstream_checkout=fx["upstream"],
        spec_path=fx["spec_file"],
        dispatch_records=[fx["dispatch_file"]],
        transcript_paths=[bad_tf],
        base_commit=fx["base_sha"],
    )
    assert res_corrupt["l3"] is False
    assert any(f["code"] == "TRANSCRIPT_CORRUPT" for f in res_corrupt["findings"])

    # 3. Missing policy with existing transcript tool calls fails closed (POLICY_UNAVAILABLE).
    res_no_pol = audit_cleanroom_record(
        fx["record_id"],
        store=fx["store"],
        worktree=fx["repo"],
        impl_paths=["src/clean_impl.py"],
        policy_path=tmp_path / "missing_policy.toml",
        transcript_paths=[fx["transcript_file"]],
        base_commit=fx["base_sha"],
    )
    assert res_no_pol["l3"] is False
    assert any(f["code"] == "POLICY_UNAVAILABLE" for f in res_no_pol["findings"])

    # 4. Undeclared transcript editing declared impl_paths + depth-2 subagents archive discovery.
    arch_dir = tmp_path / "proj_arch"
    sub_file = arch_dir / "sess-rogue-editor" / "subagents" / "agent-x1.jsonl"
    sub_file.parent.mkdir(parents=True)
    sub_file.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "sess-rogue-editor",
                "agentId": "agent-x1",
                "cwd": str(fx["repo"]),
                "timestamp": "2026-12-08T10:12:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t-write",
                            "name": "Edit",
                            "input": {"file_path": str(fx["repo"] / "src" / "clean_impl.py")},
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    t_res = collect_transcript_events(
        archive_dir=arch_dir,
        declared_session_ids=[fx["session_id"]],
        impl_paths=["src/clean_impl.py"],
        worktree=fx["repo"],
    )
    assert str(sub_file.resolve()) in [str(Path(p).resolve()) for p in t_res["transcripts"]]
    assert any(f["code"] == "UNDECLARED_TRANSCRIPT_EDITOR" for f in t_res["findings"])


def test_wp25_mint_join_dispatch_and_undeclared_subagent(tmp_path: Path) -> None:
    repo = tmp_path / "wt"
    repo.mkdir()
    dispatch_file = tmp_path / "dispatches.jsonl"
    rows = [
        {
            "kind": "mint",
            "dispatch_id": "dsp_1111222233334444",
            "session_id": "sess-parent",
            "cwd": str(repo),
            "record_id": "rec-mj",
        },
        {
            "kind": "join",
            "dispatch_id": "dsp_1111222233334444",
            "agent_id": "agent-declared-sub",
            "cwd": str(repo),
        },
        {
            "kind": "mint",
            "dispatch_id": "dsp_9999888877776666",
            "session_id": "sess-parent",
            "agent_id": "agent-rogue-sub",
            "cwd": str(repo),
            "record_id": "rec-mj",
        },
    ]
    dispatch_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    res = collect_dispatch_records(
        record_id="rec-mj",
        repo_root=repo,
        declared_session_ids=["sess-parent"],
        declared_dispatch_ids=["dsp_1111222233334444"],
        declared_pairs=[("sess-parent", "agent-declared-sub")],
        explicit_files=[dispatch_file],
    )
    # mint+join pair preserves session_id alongside join agent_id (never ("", agent_id)).
    assert any(
        s["session_id"] == "sess-parent" and s["agent_id"] == "agent-declared-sub" and s["declared"]
        for s in res["sessions"]
    )
    # Undeclared subagent launched under declared parent session_id is flagged.
    assert any(
        f["code"] == "UNDECLARED_DISPATCH_SESSION" and f["agent_id"] == "agent-rogue-sub"
        for f in res["findings"]
    )

    # Nonexistent explicit dispatch file emits DISPATCH_RECORD_INVALID.
    bad = collect_dispatch_records(
        record_id="rec-mj",
        repo_root=repo,
        declared_session_ids=[],
        explicit_files=[tmp_path / "missing_dispatch.jsonl"],
    )
    assert any(f["code"] == "DISPATCH_RECORD_INVALID" for f in bad["findings"])


def test_wp25_similarity_indentation_error_and_outside_impl_path(tmp_path: Path) -> None:
    imp_dir = tmp_path / "impl"
    up_dir = tmp_path / "upstream"
    imp_dir.mkdir()
    up_dir.mkdir()
    (imp_dir / "broken.py").write_text("def foo():\n  x = 1\n   y = 2\n", encoding="utf-8")
    (up_dir / "ref.py").write_text("def bar():\n    return 42\n", encoding="utf-8")

    res = scan_implementation_similarity(
        impl_root=imp_dir,
        impl_paths=["broken.py", "../outside.py"],
        upstream_root=up_dir,
    )
    assert res["ran"] is True
    assert res["supplementary"] is True


def test_wp25_spec_leak_missing_actor_refused_and_english_parenthetical_not_flagged(
    tmp_path: Path,
) -> None:
    upstream = tmp_path / "up"
    upstream.mkdir()
    (upstream / "helper.py").write_text(
        "def exact_kernel(alpha, beta, gamma, delta):\n    return (alpha + beta) * (gamma - delta)\n",
        encoding="utf-8",
    )
    # English parenthetical must NOT trigger code_expression; multi-line split overlap MUST trigger.
    clean_prose = "Compare per-residue scores (see section 2) for thermodynamic ensembles.\n"
    scan_clean = scan_spec_leaks(spec_text=clean_prose, upstream_root=upstream)
    assert scan_clean["clean"] is True

    leaky_doc = {
        "discrepancy": [
            {
                "id": "d-1",
                "locations": [
                    {"at": "helper.py:12", "says": "See `exact_kernel(alpha, beta)` output."}
                ],
            }
        ]
    }
    scan_leaky = scan_spec_leaks(discrepancy_doc=leaky_doc, upstream_root=upstream)
    assert scan_leaky["flag_count"] >= 1
    first_fid = scan_leaky["flags"][0]["flag_id"]

    # Adjudication missing "actor" OR missing "wrong_if" must be refused.
    bad_adjs = [
        {"subject": first_fid, "choice": "ok", "wrong_if": "leaks"},
        {
            "subject": first_fid,
            "choice": "ok",
            "wrong_if": "",
            "actor": {"kind": "person", "name": "Alice"},
        },
    ]
    still_leaky = scan_spec_leaks(
        discrepancy_doc=leaky_doc,
        upstream_root=upstream,
        adjudications=bad_adjs,
    )
    assert still_leaky["unadjudicated_count"] == scan_leaky["flag_count"]


def test_wp29b_tampered_cleanroom_audit_missing_audit_only_and_invalid_target(
    tmp_path: Path,
) -> None:
    # Check non-bool enabled string does not erroneously trigger clean-room mode.
    assert _record_is_clean_room({"clean_room": {"enabled": "false"}}, None) is False
    assert (
        _record_is_clean_room({"provenance": {"modules": [{"relationship": "ported"}]}}, None)
        is False
    )
    assert (
        _record_is_clean_room({"provenance": {"modules": [{"relationship": "clean_room"}]}}, None)
        is True
    )

    cr = _build_wp29b_record(tmp_path / "cr_extra", record_id="wp29b-cr-extra", clean_room=True)
    store = cr["store"]
    up_dir = tmp_path / "cr_extra" / "upstream_ref"
    up_dir.mkdir(parents=True, exist_ok=True)
    (up_dir / "ref.py").write_text("x = 1\n", encoding="utf-8")
    pol_p = tmp_path / "cr_extra" / "pol.toml"
    gen = policy_generate_payload(
        record=cr["record_id"],
        mode="enforce",
        worktree=str(cr["repo"]),
        output=str(pol_p),
        write_marker=True,
        upstream_checkout=[str(up_dir)],
        parity_store=str(cr["store_dir"]),
        surface="claude_code",
    )
    person = JudgementActor(kind="person", name="Marielle Rossi")
    open_session(
        store,
        record_id=cr["record_id"],
        role="implementer",
        surface="claude_code",
        pair=SessionPair("sess-cr-extra", ""),
        opened_by=person,
        prompt_author=person,
        prompt_sha256="d" * 64,
        deny_policy_sha256=gen["deny_policy_sha256"],
        worktree=cr["repo"],
        spec_sha256="c" * 64,
    )
    policy_latch_payload(
        session_id="sess-cr-extra",
        worktree=str(cr["repo"]),
        parity_store=str(cr["store_dir"]),
        surface="claude_code",
        run_probe=True,
    )

    # 1. Deny log exists, L3 audit missing -> CLEANROOM_LOG_MISSING.
    no_audit_verdict = audit_parity_record(
        cr["record_id"],
        decl_path=cr["decl_path"],
        result_path=cr["result_path"],
        report_path=cr["report_path"],
        parity_store=cr["store_dir"],
        catalog_dir=cr["cat_dir"],
        start_dir=cr["repo"],
        track_run=False,
    )
    assert no_audit_verdict["ok"] is False
    assert any(b["code"] == "CLEANROOM_LOG_MISSING" for b in no_audit_verdict["breaks"])

    # 2. Persist L3 audit then tamper it -> SHA_MISMATCH:cleanroom_audit.
    audit_cleanroom_record(
        cr["record_id"],
        store=store,
        worktree=cr["repo"],
        impl_paths=["README.md"],
        base_commit=cr["git_sha"],
    )
    ap = cleanroom_audit_path(store, cr["record_id"])
    raw_ap = json.loads(ap.read_text(encoding="utf-8"))
    raw_ap["l3"] = not raw_ap["l3"]
    ap.write_text(json.dumps(raw_ap), encoding="utf-8")

    with pytest.raises(CleanroomAuditError):
        load_cleanroom_audit(store, cr["record_id"])

    tamper_verdict = audit_parity_record(
        cr["record_id"],
        decl_path=cr["decl_path"],
        result_path=cr["result_path"],
        report_path=cr["report_path"],
        parity_store=cr["store_dir"],
        catalog_dir=cr["cat_dir"],
        start_dir=cr["repo"],
        track_run=False,
    )
    assert tamper_verdict["ok"] is False
    assert any(b["code"] == "SHA_MISMATCH:cleanroom_audit" for b in tamper_verdict["breaks"])

    # 3. Result file carrying path-traversal record_id raises AuditUsageError (exit 2).
    bad_res = tmp_path / "bad.parity.result.json"
    bad_res.write_text(json.dumps({"record_id": "../evil", "cells": []}), encoding="utf-8")
    with pytest.raises(AuditUsageError):
        audit_parity_record(
            bad_res,
            parity_store=cr["store_dir"],
            catalog_dir=cr["cat_dir"],
            start_dir=cr["repo"],
            track_run=False,
        )


def test_wp25_nc_tampered_judgement_chain_fails_closed(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    append_judgement(
        fx["store_dir"],
        {
            "id": "jdg_aaaabbbbcccc9999",
            "step": "issue_clean_room",
            "subject": f"commit:{fx['impl_commit']}",
            "choice": "verified",
            "rationale": "initial entry",
            "wrong_if": "differs",
            "actor": {"kind": "agent", "name": "helper", "dispatch_id": "dsp_9999888877776666"},
            "created_at": "2026-12-08T10:10:00Z",
        },
    )
    # Tamper fragment JSON in place (agent -> person) without updating entry_hash: verify_chain must fail closed.
    import pyarrow.parquet as pq

    ledger_dir = fx["store_dir"] / "judgements" / "ledger"
    frag = sorted(ledger_dir.glob("*.parquet"))[0]
    table = pq.read_table(frag)
    rows = table.to_pylist()
    rows[0]["payload"] = rows[0]["payload"].replace('"agent"', '"person"')
    import pyarrow as pa

    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), frag)

    with pytest.raises(CleanroomAuditError, match="chain verification failed"):
        audit_cleanroom_record(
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


def test_wp25_nc_subagent_only_does_not_authorize_parent_or_dispatch_mismatch(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "store"
    store = ParityStore(store_dir)
    repo = tmp_path / "repo"
    repo.mkdir()
    base_sha = _git_init(repo)

    decl_toml = """\
[parity]
record_id = "rec-sub-only"

[implementation]
name = "sub_only"
repo = "https://github.com/bathos-tests/sub_only"
paths = ["src/clean_pkg"]

[provenance]
implementer_sessions = ["S_orch"]
"""
    decl_sha = store.put_bytes(decl_toml.encode("utf-8"))
    append_entry(
        store,
        kind=KIND_DECLARATION,
        record_id="rec-sub-only",
        declaration_sha256=decl_sha,
        pair_key=pair_key_string(pair_identity_key(tomllib.loads(decl_toml))),
        payload={"record_id": "rec-sub-only"},
    )
    pol_path = tmp_path / "pol.toml"
    gen = policy_generate_payload(
        record="rec-sub-only",
        mode="enforce",
        worktree=str(repo),
        output=str(pol_path),
        write_marker=True,
        parity_store=str(store_dir),
        surface="claude_code",
    )
    person = JudgementActor(kind="person", name="Marielle Rossi")
    open_session(
        store,
        record_id="rec-sub-only",
        role="implementer",
        surface="claude_code",
        pair=SessionPair("S_orch", "dsp_sub0000000000001"),
        agent_id="agent-sub1",
        opened_by=person,
        prompt_author=person,
        prompt_sha256="a" * 64,
        deny_policy_sha256=gen["deny_policy_sha256"],
        worktree=repo,
        spec_sha256="b" * 64,
    )

    # 1. Parent ("S_orch", "") commits without agent_id & rogue dispatch trailer tries to hijack dsp_sub0000000000001.
    _git_commit_file(
        repo,
        "src/clean_pkg/mod.py",
        "x = 1\n",
        "Parent commit without agent_id\n\nBathos-Session: S_orch\n",
    )
    _git_commit_file(
        repo,
        "src/clean_pkg/mod2.py",
        "y = 2\n",
        "Session spoof with good Dispatch-Id\n\nBathos-Session: sess-rogue\nDispatch-Id: dsp_sub0000000000001\n",
    )

    # 2. Undeclared parent ("S_orch", "") writes relative path inside directory impl_paths=["src/clean_pkg"].
    parent_tf = tmp_path / "parent.jsonl"
    parent_tf.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "S_orch",
                "cwd": str(repo),
                "timestamp": "2026-12-08T10:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "w1",
                            "name": "Write",
                            "input": {"file_path": "src/clean_pkg/mod.py"},
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rogue_dispatch = tmp_path / "rogue_dsp.jsonl"
    rogue_dispatch.write_text(
        json.dumps(
            {
                "kind": "mint",
                "dispatch_id": "dsp_bad0000000000002",
                "session_id": "S_orch",
                "cwd": str(repo),
                "record_id": "rec-sub-only",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res = audit_cleanroom_record(
        "rec-sub-only",
        store=store,
        worktree=repo,
        impl_paths=["src/clean_pkg"],
        policy_path=pol_path,
        dispatch_records=[rogue_dispatch],
        transcript_paths=[parent_tf],
        base_commit=base_sha,
    )
    codes = {f["code"] for f in res["findings"]}
    assert "UNDECLARED_COMMITTING_SESSION" in codes
    assert "UNDECLARED_TRANSCRIPT_EDITOR" in codes
    assert "UNDECLARED_DISPATCH_SESSION" in codes
    assert res["l3"] is False


def test_wp25_seal_join_isolation_negative_judgement_and_broken_symlink_audit(
    tmp_path: Path,
) -> None:
    # 1. Negative / withdrawing judgement choices must NOT clear spec leaks.
    leaky = scan_spec_leaks(
        spec_text="Call `compute_scaled_scores(a, b)`.",
        upstream_identifiers=["compute_scaled_scores"],
        adjudications=[
            {
                "id": "jdg_neg",
                "step": "issue_clean_room",
                "subject": "anything",
                "flag_ids": [],
                "choice": "withdrawn",
                "wrong_if": "never",
                "actor": {"kind": "person", "name": "Marielle Rossi"},
            }
        ],
    )
    fid = leaky["flags"][0]["flag_id"]
    for bad_choice in ("withdrawn", "leak_confirmed", "blocked", "denied", "fail", "reject"):
        res_neg = scan_spec_leaks(
            spec_text="Call `compute_scaled_scores(a, b)`.",
            upstream_identifiers=["compute_scaled_scores"],
            adjudications=[
                {
                    "id": "jdg_neg2",
                    "step": "issue_clean_room",
                    "subject": f"spec_flag:{fid}",
                    "choice": bad_choice,
                    "wrong_if": "leaks",
                    "actor": {"kind": "person", "name": "Marielle Rossi"},
                }
            ],
        )
        assert res_neg["clean"] is False

    # 2. Seal join_agent_id must NOT transfer onto a sibling top-level open sharing session_id.
    store = ParityStore(tmp_path / "iso_store")
    repo = tmp_path / "iso_repo"
    repo.mkdir()
    base_sha = _git_init(repo)
    decl_toml = """\
[parity]
record_id = "rec-join-iso"

[implementation]
name = "iso"
repo = "https://github.com/bathos-tests/iso"
paths = ["src/a.py"]
"""
    dsha = store.put_bytes(decl_toml.encode("utf-8"))
    append_entry(
        store,
        kind=KIND_DECLARATION,
        record_id="rec-join-iso",
        declaration_sha256=dsha,
        pair_key=pair_key_string(pair_identity_key(tomllib.loads(decl_toml))),
        payload={"record_id": "rec-join-iso"},
    )
    from bathos.parity.cleanroom_session import seal_session, session_key

    person = JudgementActor(kind="person", name="Marielle Rossi")
    open_session(
        store,
        record_id="rec-join-iso",
        role="implementer",
        surface="claude_code",
        pair=SessionPair("S_multi", ""),
        opened_by=person,
        prompt_author=person,
        prompt_sha256="a" * 64,
        worktree=repo,
        spec_sha256="b" * 64,
    )
    sub_pair = SessionPair("S_multi", "dsp_sub1111111111111")
    open_session(
        store,
        record_id="rec-join-iso",
        role="implementer",
        surface="claude_code",
        pair=sub_pair,
        opened_by=person,
        prompt_author=person,
        prompt_sha256="a" * 64,
        worktree=repo,
        spec_sha256="b" * 64,
    )
    t_file = tmp_path / "iso_t.jsonl"
    t_file.write_text('{"type":"user","sessionId":"S_multi","cwd":"/tmp"}\n', encoding="utf-8")
    d_file = tmp_path / "iso_dsp.jsonl"
    d_file.write_text(
        json.dumps(
            {
                "kind": "mint",
                "dispatch_id": "dsp_sub1111111111111",
                "session_id": "S_multi",
                "cwd": str(repo),
            }
        )
        + "\n"
        + json.dumps(
            {
                "kind": "join",
                "dispatch_id": "dsp_sub1111111111111",
                "agent_id": "sub-joined-only",
                "cwd": str(repo),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _git_commit_file(
        repo,
        "src/a.py",
        "x = 1\n",
        "Add src/a.py\n\nBathos-Session: S_multi\n",
    )
    seal_session(
        store,
        record_id="rec-join-iso",
        role="implementer",
        key=session_key("claude_code", sub_pair),
        segment=0,
        transcript=t_file,
        dispatch_records=d_file,
    )
    res_iso = audit_cleanroom_record(
        "rec-join-iso",
        store=store,
        worktree=repo,
        impl_paths=["src/a.py"],
        base_commit=base_sha,
    )
    assert any(s["session_id"] == "S_multi" and s["agent_id"] == "" for s in res_iso["sessions"])
    assert any(
        s["session_id"] == "S_multi" and s["agent_id"] == "sub-joined-only"
        for s in res_iso["sessions"]
    )

    # 3. Broken symlink at cleanroom/audits/<id>.json triggers SHA_MISMATCH:cleanroom_audit in WP29b.
    cr = _build_wp29b_record(tmp_path / "sym_cr", record_id="wp29b-sym-1", clean_room=True)
    cr_store = cr["store"]
    ap = cleanroom_audit_path(cr_store, cr["record_id"])
    ap.parent.mkdir(parents=True, exist_ok=True)
    ap.symlink_to(tmp_path / "nonexistent_target.json")
    sym_verdict = audit_parity_record(
        cr["record_id"],
        decl_path=cr["decl_path"],
        result_path=cr["result_path"],
        report_path=cr["report_path"],
        parity_store=cr["store_dir"],
        catalog_dir=cr["cat_dir"],
        start_dir=cr["repo"],
        track_run=False,
    )
    assert sym_verdict["ok"] is False
    assert any(b["code"] == "SHA_MISMATCH:cleanroom_audit" for b in sym_verdict["breaks"])
