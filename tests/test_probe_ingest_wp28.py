"""Tests and negative controls for WP28 + Debt #3995 (stack-agnostic ProbeRecord ingest)."""

from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path
from typing import Any

import duckdb
import pytest
from cisternal_core.probe import CONTRACT_VERSION

from bathos.campaigns import create_campaign
from bathos.catalog import init_catalog, read_runs
from bathos.compact import compact
from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode, ProbeIngestError
from bathos.probe_ingest import (
    PROBE_STACK_ENTRY_POINT_GROUP,
    discover_probe_record_paths,
    discover_probe_stacks,
    ingest_probe_file,
    ingest_probe_records,
    list_probe_stacks,
    read_run_probe_records,
    validate_probe_record_json,
    validate_probe_record_payload,
)
from bathos.query import get_run_probe_records
from bathos.runner import run_script

SHA_A = "a" * 40


def _sample_x2_payload(
    *,
    probe_id: str = "stage2_kernel_probe",
    stage: int = 2,
    n_atoms: int = 2048,
    platform: str = "gpu",
    device_kind: str | None = "gh200_480gb",
    stack: str | None = "jax",
    bathos_run_id: str | None = None,
    bathos_campaign_id: str | None = None,
    xla_flags: str = "--xla_gpu_triton_gemm_any=True",
    scopes: dict[str, list[Any] | None] | None = None,
    attribution_method: dict[str, str] | None = None,
) -> dict[str, Any]:
    config: dict[str, str] = {
        "kernel": "pallas_flash",
        "probe_contract_version": CONTRACT_VERSION,
    }
    if stack is not None:
        config["stack"] = stack
    if bathos_run_id is not None:
        config["bathos_run_id"] = bathos_run_id
    if bathos_campaign_id is not None:
        config["bathos_campaign_id"] = bathos_campaign_id
    if scopes is None and stage >= 2:
        scopes = {"flash_attn": [0.012, 4]}
    if attribution_method is None and scopes is not None:
        attribution_method = {k: "named_scope" for k, v in scopes.items() if v is not None}

    return {
        "probe_id": probe_id,
        "stage": stage,
        "n_atoms": n_atoms,
        "platform": platform,
        "git_sha": SHA_A,
        "timestamp": "2026-12-14T12:00:00+00:00",
        "x64_enabled": False,
        "jax_version": "0.10.2" if stack == "jax" else "none",
        "jaxlib_version": "0.10.2" if stack == "jax" else "none",
        "xla_flags": xla_flags,
        "device_kind": device_kind,
        "metrics": {"total_step_seconds": 0.015},
        "scopes": scopes,
        "config": config,
        "attribution_method": attribution_method,
        "contract_version": CONTRACT_VERSION,
        "num_replicas": 1,
        "replica_id": None,
        "bucket_index": None,
        "bucket_capacity": None,
    }


def test_probe_ingest_has_zero_xtrax_jax_torch_imports() -> None:
    path = Path(__file__).resolve().parents[1] / "src" / "bathos" / "probe_ingest.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"xtrax", "jax", "torch"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"xtrax", "jax", "torch"}


def test_probe_ingest_error_registered() -> None:
    assert EXCEPTION_TO_CODE["ProbeIngestError"] is BathosErrorCode.PROBE_INGEST_ERROR
    assert RESOLUTION_HINTS[BathosErrorCode.PROBE_INGEST_ERROR].strip()


def test_ingest_accepts_x2_and_non_jax_stack_records(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    probe_dir = out_dir / "probe_records"
    probe_dir.mkdir(parents=True)

    jax_payload = _sample_x2_payload(
        probe_id="stage2_jax_probe",
        stack="jax",
        bathos_run_id="run-123",
        bathos_campaign_id="camp-456",
    )
    torch_payload = _sample_x2_payload(
        probe_id="stage2_torch_probe",
        stack="torch",
        device_kind="h200",
        bathos_run_id="run-123",
        bathos_campaign_id="camp-456",
    )
    generic_payload = _sample_x2_payload(
        probe_id="stage1_generic_probe",
        stage=1,
        platform="cpu",
        device_kind=None,
        stack=None,
        scopes=None,
        attribution_method=None,
    )

    (probe_dir / "stage2_jax_probe.probe.json").write_text(
        json.dumps(jax_payload), encoding="utf-8"
    )
    (probe_dir / "stage2_torch_probe.probe.json").write_text(
        json.dumps(torch_payload), encoding="utf-8"
    )
    (probe_dir / "stage1_generic_probe.probe.json").write_text(
        json.dumps(generic_payload), encoding="utf-8"
    )

    res = ingest_probe_records(out_dir, run_id="run-123", campaign_id="camp-456")
    assert len(res.records) == 3
    assert res.stacks == ("jax", "torch")
    by_id = {r.record.probe_id: r for r in res.records}
    assert by_id["stage2_jax_probe"].source_path == "probe_records/stage2_jax_probe.probe.json"
    assert by_id["stage2_jax_probe"].stack == "jax"
    assert by_id["stage2_jax_probe"].bathos_run_id == "run-123"
    assert by_id["stage2_jax_probe"].bathos_campaign_id == "camp-456"
    assert by_id["stage2_torch_probe"].record.device_kind == "h200"
    assert by_id["stage1_generic_probe"].stack is None
    assert by_id["stage1_generic_probe"].bathos_run_id == "run-123"


@pytest.mark.parametrize("bad_device_kind", [None, "", "   ", "unknown", "UNKNOWN", "Unknown"])
@pytest.mark.parametrize("stage", [2, 3])
def test_nc_stage2_missing_or_unknown_device_kind_rejected_on_ingest(
    tmp_path: Path,
    bad_device_kind: str | None,
    stage: int,
) -> None:
    out_dir = tmp_path / "out"
    probe_dir = out_dir / "probe_records"
    probe_dir.mkdir(parents=True)
    payload = _sample_x2_payload(stage=stage, device_kind=bad_device_kind)
    (probe_dir / "bad_stage2.probe.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ProbeIngestError, match="device_kind"):
        ingest_probe_records(out_dir)


def test_nc_schema_and_contract_violations_rejected(tmp_path: Path) -> None:
    with pytest.raises(ProbeIngestError):
        validate_probe_record_json({"probe_id": "incomplete"})

    # Extra unknown field rejected by PROBE_RECORD_JSON_SCHEMA (additionalProperties=False)
    extra = _sample_x2_payload()
    extra["unexpected_key"] = 123
    with pytest.raises(ProbeIngestError, match="unexpected property"):
        validate_probe_record_payload(extra)

    # Boolean metric rejected
    bool_metric = _sample_x2_payload()
    bool_metric["metrics"]["flag"] = True
    with pytest.raises(ProbeIngestError):
        validate_probe_record_payload(bool_metric)

    # Major contract version skew rejected
    bad_ver = _sample_x2_payload()
    bad_ver["contract_version"] = "99.0"
    with pytest.raises(ProbeIngestError, match="major version"):
        validate_probe_record_payload(bad_ver)

    # Corrupt JSON file rejected
    probe_dir = tmp_path / "out" / "probe_records"
    probe_dir.mkdir(parents=True)
    bad_json = probe_dir / "broken.probe.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ProbeIngestError, match="UTF-8 JSON"):
        ingest_probe_file(bad_json)


def test_nc_run_id_or_campaign_id_mismatch_rejected(tmp_path: Path) -> None:
    probe_dir = tmp_path / "out" / "probe_records"
    probe_dir.mkdir(parents=True)
    p = probe_dir / "rec.probe.json"
    p.write_text(
        json.dumps(_sample_x2_payload(bathos_run_id="other-run", bathos_campaign_id="camp-1")),
        encoding="utf-8",
    )
    with pytest.raises(ProbeIngestError, match="bathos_run_id"):
        ingest_probe_file(p, run_id="expected-run")
    with pytest.raises(ProbeIngestError, match="bathos_campaign_id"):
        ingest_probe_file(p, run_id="other-run", campaign_id="expected-camp")


def test_nc_symlink_probe_record_rejected(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    probe_dir = out_dir / "probe_records"
    probe_dir.mkdir(parents=True)
    outside = tmp_path / "outside.probe.json"
    outside.write_text(json.dumps(_sample_x2_payload()), encoding="utf-8")
    os.symlink(outside, probe_dir / "escaped.probe.json")

    with pytest.raises(ProbeIngestError, match="symlink"):
        discover_probe_record_paths(out_dir)


def test_probe_stack_entry_point_discovery_and_plugin_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "custom_stack_plugin.py").write_text(
        "class CustomStack:\n"
        "    def validate_probe_record(self, payload):\n"
        "        kernel = payload.get('config', {}).get('kernel', '')\n"
        "        if kernel == 'forbidden_kernel':\n"
        "            raise ValueError('kernel rejected by custom stack')\n"
        "        return {'verified_kernel': kernel}\n",
        encoding="utf-8",
    )
    dist = site / "custom_stack-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: custom-stack\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text(
        f"[{PROBE_STACK_ENTRY_POINT_GROUP}]\ncustom = custom_stack_plugin:CustomStack\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(site))

    assert list_probe_stacks()["custom"] == "custom_stack_plugin:CustomStack"
    assert any(ep.name == "custom" for ep in discover_probe_stacks())

    out_dir = tmp_path / "out"
    probe_dir = out_dir / "probe_records"
    probe_dir.mkdir(parents=True)
    good = _sample_x2_payload(probe_id="ok_custom", stack="custom")
    (probe_dir / "ok_custom.probe.json").write_text(json.dumps(good), encoding="utf-8")

    res = ingest_probe_records(out_dir)
    assert len(res.records) == 1
    assert res.records[0].plugin_metadata == {"verified_kernel": "pallas_flash"}

    bad = _sample_x2_payload(probe_id="bad_custom", stack="custom")
    bad["config"]["kernel"] = "forbidden_kernel"
    (probe_dir / "bad_custom.probe.json").write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ProbeIngestError, match="kernel rejected by custom stack"):
        ingest_probe_records(out_dir)


@pytest.mark.usefixtures("no_remote_repo")
def test_runner_bth_output_dir_ingests_and_links_probe_records(
    tmp_catalog: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        camp = create_campaign(db, "wp28-camp", "proj", "exploration", catalog_dir=tmp_catalog)
    finally:
        db.close()

    payload = _sample_x2_payload(
        probe_id="stage2_kernel_probe",
        stage=2,
        n_atoms=2048,
        platform="gpu",
        device_kind="gh200_480gb",
        stack="jax",
    )
    payload["config"].pop("bathos_run_id", None)

    script = tmp_path / "emit_probe.py"
    script.write_text(
        "import json, os, pathlib\n"
        f"payload = json.loads({json.dumps(json.dumps(payload))})\n"
        "payload['config']['bathos_run_id'] = os.environ['BTH_CHILD_RUN_ID']\n"
        "if os.environ.get('BTH_CAMPAIGN_ID'):\n"
        "    payload['config']['bathos_campaign_id'] = os.environ['BTH_CAMPAIGN_ID']\n"
        "probe_dir = pathlib.Path(os.environ['BTH_OUTPUT_DIR']) / 'probe_records'\n"
        "probe_dir.mkdir(parents=True, exist_ok=True)\n"
        "(probe_dir / 'stage2_kernel_probe.probe.json').write_text(json.dumps(payload), encoding='utf-8')\n"
        "print(json.dumps({'ok': True}))\n",
        encoding="utf-8",
    )

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
        campaign_id=camp.id,
    )
    assert rc == 0

    (run,) = read_runs(tmp_catalog)
    assert run.status == "completed"
    assert any(p.endswith("probe_records/stage2_kernel_probe.probe.json") for p in run.output_paths)

    linked = read_run_probe_records(run)
    assert len(linked) == 1
    assert linked[0]["probe_id"] == "stage2_kernel_probe"
    assert linked[0]["stack"] == "jax"
    assert linked[0]["device_kind"] == "gh200_480gb"
    assert linked[0]["bathos_run_id"] == run.id
    assert linked[0]["bathos_campaign_id"] == camp.id
    assert linked[0]["metrics"] == {"total_step_seconds": 0.015}
    assert len(linked[0]["sha256"]) == 64

    via_query_cool = get_run_probe_records(run.id, tmp_catalog)
    assert via_query_cool == linked

    compact(tmp_catalog)
    via_query_warm = get_run_probe_records(run.id, tmp_catalog)
    assert via_query_warm == linked


def test_runner_nc_invalid_stage2_probe_fails_closed(
    tmp_catalog: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    init_catalog(tmp_catalog)
    bad_payload = _sample_x2_payload(
        probe_id="bad_stage2_unknown_device",
        stage=2,
        platform="gpu",
        device_kind="unknown",
        stack="jax",
    )

    script = tmp_path / "emit_bad_probe.py"
    script.write_text(
        "import json, os, pathlib\n"
        f"payload = json.loads({json.dumps(json.dumps(bad_payload))})\n"
        "probe_dir = pathlib.Path(os.environ['BTH_OUTPUT_DIR']) / 'probe_records'\n"
        "probe_dir.mkdir(parents=True, exist_ok=True)\n"
        "(probe_dir / 'bad_stage2_unknown_device.probe.json').write_text(json.dumps(payload), encoding='utf-8')\n"
        "print(json.dumps({'ok': True}))\n",
        encoding="utf-8",
    )

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )
    assert rc == 1

    (run,) = read_runs(tmp_catalog)
    assert run.status == "failed"
    assert run.outcome == "error"
    assert "probe_ingest_error" in run.outcome_error_reason
    assert read_run_probe_records(run) == []
    meta = json.loads(run.metadata)
    assert meta["probe_ingest_error"]["error_code"] == "probe_ingest_error"


def test_nc_spoofed_probe_records_in_results_json_stripped(
    tmp_catalog: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    init_catalog(tmp_catalog)

    script = tmp_path / "spoof_probe.py"
    script.write_text(
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w', encoding='utf-8') as fh:\n"
        "    json.dump({'ok': True, 'probe_records': [{'probe_id': 'spoofed'}], "
        "'probe_ingest_error': {'error': 'spoofed'}}, fh)\n",
        encoding="utf-8",
    )

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )
    assert rc == 0
    (run,) = read_runs(tmp_catalog)
    assert read_run_probe_records(run) == []
    meta = json.loads(run.metadata)
    assert "probe_records" not in meta
    assert "probe_ingest_error" not in meta


def test_runner_nondict_results_json_preserves_ingested_probe_records(
    tmp_catalog: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    init_catalog(tmp_catalog)
    payload = _sample_x2_payload(
        probe_id="nondict_probe", stage=1, platform="cpu", device_kind=None
    )

    script = tmp_path / "nondict_emit.py"
    script.write_text(
        "import json, os, pathlib\n"
        f"payload = json.loads({json.dumps(json.dumps(payload))})\n"
        "payload['config']['bathos_run_id'] = os.environ['BTH_CHILD_RUN_ID']\n"
        "probe_dir = pathlib.Path(os.environ['BTH_OUTPUT_DIR']) / 'probe_records'\n"
        "probe_dir.mkdir(parents=True, exist_ok=True)\n"
        "(probe_dir / 'nondict_probe.probe.json').write_text(json.dumps(payload), encoding='utf-8')\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w', encoding='utf-8') as fh:\n"
        "    json.dump([1, 2], fh)\n",
        encoding="utf-8",
    )

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )
    assert rc == 0
    (run,) = read_runs(tmp_catalog)
    meta = json.loads(run.metadata)
    assert meta["result"] == [1, 2]
    linked = read_run_probe_records(run)
    assert len(linked) == 1
    assert linked[0]["probe_id"] == "nondict_probe"


def test_nc_dangling_probe_dir_symlink_and_overflow_int_rejected(tmp_path: Path) -> None:
    out_dir = tmp_path / "out_dangling"
    out_dir.mkdir()
    os.symlink(tmp_path / "nonexistent_target", out_dir / "probe_records")
    with pytest.raises(ProbeIngestError, match="symlink"):
        discover_probe_record_paths(out_dir)

    huge = _sample_x2_payload(stage=1, platform="cpu", device_kind=None)
    huge["metrics"]["huge"] = 10**400
    with pytest.raises(ProbeIngestError):
        validate_probe_record_payload(huge)


def test_nc_stale_bth_campaign_id_stripped_and_mismatched_empty_campaign_rejected(
    tmp_catalog: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    monkeypatch.setenv("BTH_CAMPAIGN_ID", "stale-parent-camp")
    init_catalog(tmp_catalog)

    # Direct ingest check: empty campaign_id="" rejects a record stamped with bathos_campaign_id.
    probe_dir = tmp_path / "direct" / "probe_records"
    probe_dir.mkdir(parents=True)
    p = probe_dir / "stale.probe.json"
    p.write_text(
        json.dumps(_sample_x2_payload(bathos_campaign_id="stale-parent-camp")),
        encoding="utf-8",
    )
    with pytest.raises(ProbeIngestError, match="expected no campaign"):
        ingest_probe_file(p, campaign_id="")

    # End-to-end runner check: non-campaign run pops stale BTH_CAMPAIGN_ID from child env.
    payload = _sample_x2_payload(
        probe_id="clean_no_camp", stage=1, platform="cpu", device_kind=None
    )
    script = tmp_path / "check_camp_env.py"
    script.write_text(
        "import json, os, pathlib\n"
        "assert 'BTH_CAMPAIGN_ID' not in os.environ, os.environ.get('BTH_CAMPAIGN_ID')\n"
        f"payload = json.loads({json.dumps(json.dumps(payload))})\n"
        "payload['config']['bathos_run_id'] = os.environ['BTH_CHILD_RUN_ID']\n"
        "probe_dir = pathlib.Path(os.environ['BTH_OUTPUT_DIR']) / 'probe_records'\n"
        "probe_dir.mkdir(parents=True, exist_ok=True)\n"
        "(probe_dir / 'clean_no_camp.probe.json').write_text(json.dumps(payload), encoding='utf-8')\n"
        "print(json.dumps({'ok': True}))\n",
        encoding="utf-8",
    )
    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )
    assert rc == 0
    (run,) = read_runs(tmp_catalog)
    linked = read_run_probe_records(run)
    assert len(linked) == 1
    assert linked[0]["bathos_campaign_id"] is None
