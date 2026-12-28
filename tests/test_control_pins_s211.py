"""A grade pins the evidence files it read by hash, and every replay checks them.

A negative control is stored twice. The same edit made to both copies went unnoticed when it did
not change the verdict: the name of the actor, of the code that ran, or of its package.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bathos.parity import grader
from bathos.parity.record_audit import audit_parity_record, record_dispatch_actor
from bathos.parity.store import ParityStore
from tests import test_claim_history_agree_4497 as agree
from tests import test_claim_support_verifies_s211 as claims
from tests import test_parity_bundle_elsewhere as elsewhere
from tests._parity_compared_calls import seed_passing_nc
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)

_cli = claims._cli
KEY = "evidence_files_sha256"


def _args(fx: dict[str, Any]) -> list[Any]:
    return ["--parity-store", fx["store"], "--catalog-dir", fx["cat"]]


def _result_path(fx: dict[str, Any]) -> Path:
    return Path(fx["graded"].result_path)


def _report(fx: dict[str, Any]) -> Path:
    return fx["repo"] / f"{fx['record_id']}.parity.report.json"


def _build(fx: dict[str, Any]) -> None:
    code, out = _cli(
        "parity", "report", "build", _result_path(fx), "--decl-path", fx["decl_path"],
        "--out", _report(fx), *_args(fx),
    )  # fmt: skip
    assert code == 0, out


def _commands(fx: dict[str, Any], tar: Path) -> dict[str, tuple[int, str]]:
    """Every command that replays a result, by name."""
    result, decl = _result_path(fx), fx["decl_path"]
    return {
        "verify": _cli("parity", "grade", decl, "--verify", *_args(fx)),
        "report verify": _cli(
            "parity", "report", "verify", _report(fx), "--result-path", result,
            "--decl-path", decl, *_args(fx),
        ),
        "register": _cli("parity", "register", decl, "--result-path", result, *_args(fx)),
        "export": _cli(
            "parity", "export", _report(fx), "--result-path", result, "--decl-path", decl,
            "--out", tar, *_args(fx),
        ),
    }  # fmt: skip


def _controls(fx: dict[str, Any]) -> tuple[Path, Path]:
    """The active copy and the snapshot of the one control."""
    found = sorted((fx["store"] / "negative_controls" / fx["record_id"]).glob("*.json"))
    assert len(found) == 2
    return min(found, key=lambda p: len(p.name)), max(found, key=lambda p: len(p.name))


def _swap(old: str, new: str) -> Callable[[Path], None]:
    def edit(path: Path) -> None:
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.chmod(0o644)
        path.write_text(text.replace(old, new), encoding="utf-8")

    return edit


ACTOR = _swap("nc-runner-independent", "somebody-else")


def _audit(fx: dict[str, Any]) -> dict[str, Any]:
    return audit_parity_record(
        fx["record_id"], decl_path=fx["decl_path"], result_path=_result_path(fx),
        parity_store=fx["store"], catalog_dir=fx["cat"], track_run=False,
    )  # fmt: skip


def _nc_breaks(fx: dict[str, Any]) -> list[str]:
    return [b["message"] for b in _audit(fx)["breaks"] if b["code"] == "NC_EVIDENCE_UNVERIFIED"]


def test_untouched_controls_pass_every_command(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _build(fx)
    for name, (code, out) in _commands(fx, tmp_path / "good.tar").items():
        assert code == 0, (name, out)
        assert "unrepeatable" not in out, (name, out)
    assert _nc_breaks(fx) == []


def test_the_same_edit_of_both_control_copies(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _build(fx)
    for path in _controls(fx):
        ACTOR(path)

    for name, (code, out) in _commands(fx, tmp_path / "bad.tar").items():
        flat = " ".join(out.split())
        assert code != 0, (name, out)
        assert "score-main.nc-demo-wp51-v1-score-main.json" in flat, (name, out)
        assert "Restore" in flat and "record the control again" in flat, (name, out)
    assert not (tmp_path / "bad.tar").exists()
    assert any("was graded with" in m for m in _nc_breaks(fx))


def test_an_edited_control_ends_the_support_of_a_claim(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    assert claims._attest(fx)[0] == 0
    for path in _controls(fx):
        ACTOR(path)
    code, out = claims._validate(fx)
    assert code != 0 and "Restore" in out, out
    assert "or grade it here" not in out, "a new grade would pin the edited file"


def _run_id_of_active(active: Path, _snap: Path) -> None:
    _swap('"nc_run_id": "nc-demo', '"nc_run_id": "nx-demo')(active)


@pytest.mark.parametrize(
    "edit",
    [
        lambda active, _snap: ACTOR(active),
        lambda _active, snap: ACTOR(snap),
        _run_id_of_active,
        lambda active, _snap: active.unlink(),
        lambda active, snap: snap.with_suffix(".arrays.npz").write_bytes(
            active.with_suffix(".arrays.npz").read_bytes() + b"\0"
        ),
        lambda active, snap: active.with_suffix(".arrays.npz").write_bytes(
            snap.with_suffix(".arrays.npz").read_bytes() + b"\0"
        ),
    ],
    ids=["active", "snapshot", "active run id", "active gone", "snapshot arrays", "active arrays"],
)
def test_one_control_copy_changed(tmp_path, monkeypatch, edit) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    edit(*_controls(fx))
    code, out = claims._verify(fx)
    assert code != 0 and "Restore" in out, out
    assert _nc_breaks(fx)


def test_a_control_recorded_again_leaves_the_old_result_valid(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    seed_passing_nc(
        fx["store"], fx["cat"], fx["record_id"], nc_run_id="nc-second", decl_sha=fx["decl_sha"]
    )
    code, out = claims._verify(fx)
    assert code == 0, out
    assert _nc_breaks(fx) == []


def test_a_control_recorded_again_without_arrays(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    active, _snap = _controls(fx)
    seed_passing_nc(
        fx["store"], fx["cat"], fx["record_id"], nc_run_id="nc-second", decl_sha=fx["decl_sha"],
        per_input={"in-1": {"agreed": False}},
    )  # fmt: skip
    assert json.loads(active.read_text(encoding="utf-8"))["has_npz"] is False
    assert not active.with_suffix(".arrays.npz").exists(), "only the snapshot keeps the arrays"
    code, out = claims._verify(fx)
    assert code == 0, out
    assert _nc_breaks(fx) == []
    code, out = _cli("parity", "grade", fx["decl_path"], *_args(fx))
    assert code == 0, out
    code, out = claims._verify(fx)
    assert code == 0, out
    assert _nc_breaks(fx) == []


def test_recording_the_control_again_is_a_way_out(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    for path in _controls(fx):
        ACTOR(path)
    assert claims._verify(fx)[0] != 0
    seed_passing_nc(
        fx["store"], fx["cat"], fx["record_id"], nc_run_id="nc-second", decl_sha=fx["decl_sha"]
    )
    code, out = _cli("parity", "grade", fx["decl_path"], *_args(fx))
    assert code == 0, out
    result = json.loads(_result_path(fx).read_text(encoding="utf-8"))
    assert result["grade_inputs"]["nc_run_ids_by_use"] == {"score-main": ["nc-second"]}
    code, out = claims._verify(fx)
    assert code == 0, out
    assert _nc_breaks(fx) == []


def _without_pins(fx: dict[str, Any]) -> None:
    """The result as 0.24.1rc1 wrote it."""
    path = _result_path(fx)
    obj = json.loads(path.read_text(encoding="utf-8"))
    del obj["grade_inputs"][KEY]
    path.write_bytes(grader.serialize_result(obj))


def test_a_result_without_pins_says_what_was_not_checked(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("bathos.__version__", "0.24.1rc1")
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _without_pins(fx)
    _build(fx)
    for name, (code, out) in _commands(fx, tmp_path / "old.tar").items():
        assert code == 0, (name, out)
        assert "unrepeatable: negative control" in out, (name, out)
    code, out = _cli(
        "parity", "import", tmp_path / "old.tar", "--parity-store", tmp_path / "s2",
        "--out-dir", tmp_path / "o2",
    )  # fmt: skip
    assert code == 0 and "unrepeatable: negative control" in out, out


def test_a_later_grader_always_writes_the_pins(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(grader, "_package_version", lambda: "0.24.1")
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _without_pins(fx)
    code, out = claims._verify(fx)
    assert code != 0 and KEY in out, out


def test_a_removed_pin_is_refused(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    path = _result_path(fx)
    obj = json.loads(path.read_text(encoding="utf-8"))
    pins = obj["grade_inputs"][KEY]["negative_controls"]
    assert len(pins) == 2
    pins.pop(sorted(pins)[-1])
    path.write_bytes(grader.serialize_result(obj))
    assert claims._verify(fx)[0] != 0


def test_import_refuses_an_edited_control(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    _build(fx)
    good, bad = tmp_path / "good.tar", tmp_path / "bad.tar"
    assert _commands(fx, good)["export"][0] == 0

    with tarfile.open(good) as tf:
        files = {m.name: tf.extractfile(m).read() for m in tf.getmembers()}  # type: ignore[union-attr]
    name = next(n for n in files if n.endswith("portable_manifest.json"))
    manifest = files[name].decode("utf-8")
    for member in [n for n in files if "negative_controls" in n and n.endswith(".json")]:
        old = files[member]
        files[member] = old.replace(b"nc-runner-independent", b"nc-runner-dependentxx")
        assert files[member] != old and len(files[member]) == len(old)
        manifest = manifest.replace(
            hashlib.sha256(old).hexdigest(), hashlib.sha256(files[member]).hexdigest()
        )
    files[name] = manifest.encode("utf-8")
    with tarfile.open(bad, "w", format=tarfile.PAX_FORMAT) as tf:
        for member, data in sorted(files.items()):
            info = tarfile.TarInfo(member)
            info.size, info.mode = len(data), 0o644
            tf.addfile(info, io.BytesIO(data))

    for tar, ok in ((good, True), (bad, False)):
        code, out = _cli(
            "parity", "import", tar, "--parity-store", tmp_path / f"s_{tar.stem}",
            "--out-dir", tmp_path / f"o_{tar.stem}",
        )  # fmt: skip
        assert (code == 0) is ok, out
    flat = " ".join(out.split())
    assert "was graded with" in flat and "ask its exporter" in flat, out


def test_an_edited_ingest_receipt(tmp_path, monkeypatch, capsys) -> None:
    env = elsewhere._make(tmp_path, monkeypatch)
    store = env["store"].root
    bundles = [elsewhere._parity_run(env, n, f"o_{n}") for n in ("precision", "seed")]
    for bundle in bundles:
        assert _cli("parity", "ingest", bundle, "--parity-store", store)[0] == 0
    assert elsewhere._grade(capsys, env, store, env["cat"])[0] == 0
    assert elsewhere._grade(capsys, env, store, env["cat"], "--verify")[0] == 0

    path = sorted((store / "standalone_runs" / elsewhere.REC).glob("*.json"))[0]
    obj = json.loads(path.read_text(encoding="utf-8"))
    obj["runs"][0]["command"] = "something else"
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    code, out = elsewhere._grade(capsys, env, store, env["cat"], "--verify")
    flat = " ".join(out.split())
    assert code != 0 and path.name in flat and "bth parity ingest" in flat, out

    path.unlink()  # what the refusal says to do
    for bundle in bundles:
        assert _cli("parity", "ingest", bundle, "--parity-store", store)[0] == 0
    assert elsewhere._grade(capsys, env, store, env["cat"])[0] == 0
    code, out = elsewhere._grade(capsys, env, store, env["cat"], "--verify")
    assert code == 0, out


# --- readiness --------------------------------------------------------------------------


def _c2(fx: dict[str, Any], *more: Any) -> str:
    _code, out = _cli(
        "parity", "readiness", _result_path(fx), "--bar", "preprint", "--json",
        "--decl-path", fx["decl_path"], *_args(fx), *more,
    )  # fmt: skip
    return str(json.loads(out)["criteria"]["C2"]["summary"])


def test_readiness_replays_the_result(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    before = _c2(fx)
    assert "does not verify" not in before, before
    claims._edit_weights(fx)
    after = _c2(fx)
    assert "does not verify" in after and "weights" in after, after


# --- regrade ----------------------------------------------------------------------------


def _registered_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A registered pass whose report was moved to another folder, then a run that fails."""
    fx, other = agree._two_stores(tmp_path, monkeypatch)
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    agree._play(fx, other, ["pass1", "reg"])
    away = tmp_path / "reports"
    away.mkdir()
    shutil.move(_report(fx), away / _report(fx).name)
    agree._failing_run(fx, present=True)
    return fx


def _regrade(fx: dict[str, Any], *more: Any) -> tuple[int, str]:
    return _cli("parity", "regrade", "--decl-path", fx["decl_path"], *_args(fx), *more)


def test_regrade_compares_with_the_registered_result(tmp_path, monkeypatch) -> None:
    fx = _registered_elsewhere(tmp_path, monkeypatch)
    code, out = _regrade(fx)
    flat = " ".join(out.split())
    assert code != 0 and "verdict_changes=1" in flat, out
    assert "registered result" in flat and "None" not in flat, out
    assert not list(fx["repo"].glob("*.v2.parity.*"))


def test_regrade_accepts_a_change_with_a_reason(tmp_path, monkeypatch) -> None:
    fx = _registered_elsewhere(tmp_path, monkeypatch)
    code, out = _regrade(fx, "--accept-changes", "--reason", "a new run")
    assert code == 0 and "diff=accepted" in out and "registered result" in out, out


def test_regrade_does_not_stop_at_an_unregistered_report(tmp_path, monkeypatch) -> None:
    """A newer fail beside the declaration that nobody registered or gave a reason for."""
    fx, other = agree._two_stores(tmp_path, monkeypatch)
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    agree._play(fx, other, ["pass1", "reg", "fail2"])
    code, out = _regrade(fx)
    flat = " ".join(out.split())
    assert code != 0 and "verdict_changes=1" in flat and "registered result" in flat, out


def test_regrade_says_when_the_registered_result_is_not_held(tmp_path, monkeypatch) -> None:
    from bathos.parity.regrade import registered_baseline

    fx = _registered_elsewhere(tmp_path, monkeypatch)
    store = ParityStore(fx["store"])
    found, _why = registered_baseline(store, fx["record_id"])
    assert found is not None
    store.blob_path(found.result_sha256).unlink()
    code, out = _regrade(fx)
    assert code == 0, out
    assert "not compared" in out and "no previous report" not in out, out


def test_regrade_of_an_unregistered_record(tmp_path, monkeypatch) -> None:
    fx, other = agree._two_stores(tmp_path, monkeypatch)
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    agree._play(fx, other, ["pass1"])
    _report(fx).unlink()
    agree._failing_run(fx, present=False)
    code, out = _regrade(fx)
    assert code == 0 and "no previous report or registered result" in out, out


def test_audit_and_readiness_say_what_was_not_checked(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _without_pins(fx)
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    record_dispatch_actor(fx["store"], "dsp_0000000000000099", agent_name="nc-runner-independent")
    code, out = _cli(
        "parity", "audit", _result_path(fx), "--decl-path", fx["decl_path"], *_args(fx)
    )
    assert code == 0 and "unrepeatable: negative control" in out, out
    assert "not checked: negative control" in _c2(fx)
