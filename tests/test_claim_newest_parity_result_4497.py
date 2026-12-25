"""A claim bound to a parity record is decided by the newest local result (debt 4497)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bathos.claim import parse_claim, validate_claim
from bathos.parity.grader import grade_parity_record
from tests import test_parity_wp51_claim_binding as wp51
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, wp51)
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _set_result(path: Path, value: str, as_of: str) -> None:
    """Rewrite one graded result as a grading with clause result *value* at *as_of*."""
    obj = json.loads(path.read_text(encoding="utf-8"))
    obj["clauses"][0]["axes"]["result"]["value"] = value
    obj["grade_inputs"]["as_of"] = as_of
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> dict[str, Any]:
    fx = wp51._setup_parity_workspace(tmp_path, **kw)
    monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
    return fx


def _regrade(fx: dict[str, Any], as_of: str) -> Path:
    out = fx["repo"] / f"{fx['record_id']}.v2.parity.result.json"
    grade_parity_record(
        fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        as_of=as_of,
        output_path=out,
        track_run=False,
    )
    return out


def _validate(fx: dict[str, Any]) -> Any:
    line = f'parity_record = "{fx["record_ref"]}"'
    db, cid, claim_path = wp51._create_claim_campaign(
        fx["repo"], fx["cat"], claim_text=wp51._make_claim_text(parity_line=line)
    )
    try:
        return validate_claim(
            parse_claim(claim_path),
            db=db,
            workspace_root=fx["repo"],
            catalog_dir=fx["cat"],
            campaign_id=cid,
            parity_store=fx["store"],
        )
    finally:
        db.close()


def _messages(vres: Any) -> str:
    return "\n".join(e.message for e in vres.errors)


LATER = "2026-12-05T12:00:00Z"


@pytest.mark.parametrize("registered", [True, False])
def test_regraded_v2_that_fails_refuses(tmp_path, monkeypatch, registered) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=registered)
    _set_result(_regrade(fx, LATER), "FAILS", LATER)

    vres = _validate(fx)

    assert not vres.ok
    assert "do not pass" in _messages(vres)


def test_regraded_v2_that_passes_validates_over_failing_v1(tmp_path, monkeypatch) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=False)
    first = Path(fx["graded"].result_path)
    good = json.loads(first.read_text(encoding="utf-8"))["clauses"][0]["axes"]["result"]["value"]
    _regrade(fx, LATER)
    _set_result(first, "FAILS", "2026-11-30T12:00:00Z")

    vres = _validate(fx)

    assert vres.ok, f"{good}: {_messages(vres)}"


def test_v1_rewritten_after_v2_is_not_decidable(tmp_path, monkeypatch) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=False)
    _regrade(fx, LATER)
    first = Path(fx["graded"].result_path)
    obj = json.loads(first.read_text(encoding="utf-8"))
    obj["grade_inputs"]["as_of"] = "2026-12-09T12:00:00Z"
    first.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")

    vres = _validate(fx)

    assert not vres.ok
    assert "newest" in _messages(vres)


def test_unreadable_v2_refuses(tmp_path, monkeypatch) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=False)
    _regrade(fx, LATER).write_text("{not json", encoding="utf-8")

    vres = _validate(fx)

    assert not vres.ok
    assert "cannot be read" in _messages(vres)


def test_imported_pass_does_not_outrank_local_fail(tmp_path, monkeypatch) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=False)
    newer = _regrade(fx, LATER)
    newer.with_name(newer.name + ".imported").write_text(
        __import__("hashlib").sha256(newer.read_bytes()).hexdigest(), encoding="utf-8"
    )
    _set_result(Path(fx["graded"].result_path), "FAILS", "2026-11-30T12:00:00Z")

    vres = _validate(fx)

    assert not vres.ok
    assert "do not pass" in _messages(vres)


def test_older_version_report_is_not_paired_with_newer_result(tmp_path, monkeypatch) -> None:
    from bathos.claim import _resolve_parity_record_bundle
    from bathos.parity.report import build_parity_report

    fx = _workspace(tmp_path, monkeypatch, do_register=False)
    report_path, _ = build_parity_report(
        fx["graded"].result_path,
        decl_path=fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
    )
    newer = _regrade(fx, LATER)

    bundle = _resolve_parity_record_bundle(
        fx["record_ref"], parity_store=fx["store"], workspace_root=fx["repo"]
    )

    assert Path(report_path).is_file()
    assert bundle["result"] == json.loads(newer.read_text(encoding="utf-8"))
    assert bundle["report"] is None


def test_older_declaration_pin_says_when_the_newer_one_fails(tmp_path, monkeypatch) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=False)
    decl = fx["decl_path"]
    decl.write_bytes(decl.read_bytes() + b"\n# second declaration\n")
    wp51.declare_parity_record(decl, parity_store=fx["store"])
    _set_result(_regrade(fx, LATER), "FAILS", LATER)

    vres = _validate(fx)

    assert vres.ok, _messages(vres)
    assert any("pins an older declaration" in info for info in vres.infos), vres.infos
