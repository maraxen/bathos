"""CLI tests for ``bth parity nc record`` (G23 standalone negative-control evidence)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.cli_cyclopts import app
from bathos.parity.npy_stdlib import encode_npz
from tests._parity_compared_calls import matching_both_sides

_ACTOR: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-runner-independent",
    "model": "claude-model-x",
    "session_id": "sess-nc-cli",
    "dispatch_id": "dsp_000000000000000c",
    "agent_id": "agt-nc-cli",
}


def _write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _nc_record_args(
    *,
    record_id: str,
    store: Path,
    use_id: str,
    run_id: str,
    actor: Path | str,
    extra: list[str] | None = None,
    json_out: bool = False,
) -> list[str]:
    args = [
        "parity",
        "nc",
        "record",
        record_id,
        "--use-id",
        use_id,
        "--run-id",
        run_id,
        "--actor",
        str(actor),
        "--parity-store",
        str(store),
    ]
    if extra:
        args.extend(extra)
    if json_out:
        args.append("--json")
    return args


def test_parity_nc_record_writes_evidence_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    actor_p = _write_json(tmp_path / "actor.json", _ACTOR)
    ours = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    ref = np.array([10.0, 20.0, 30.0], dtype=np.float32)
    ours_p = tmp_path / "ours.npz"
    ref_p = tmp_path / "ref.npz"
    ours_p.write_bytes(encode_npz({"scores": ours}))
    ref_p.write_bytes(encode_npz({"scores": ref}))
    calls_p = _write_json(
        tmp_path / "compared_calls.json",
        matching_both_sides({"scores": ours}, {"scores": ref}),
    )

    app(
        _nc_record_args(
            record_id="nc-cli-rec-v1",
            store=store,
            use_id="score-main",
            run_id="run-nc-cli-1",
            actor=actor_p,
            extra=[
                "--ours-npz",
                str(ours_p),
                "--reference-npz",
                str(ref_p),
                "--compared-calls",
                str(calls_p),
                "--n-crashed",
                "0",
                "--defect-location",
                "implementation",
            ],
            json_out=True,
        )
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["record_id"] == "nc-cli-rec-v1"
    assert payload["use_id"] == "score-main"
    assert payload["run_id"] == "run-nc-cli-1"
    out_path = Path(payload["path"])
    assert out_path.is_file()
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["schema"] == "bathos.parity.negative_control.v1"
    assert written["record_id"] == "nc-cli-rec-v1"
    assert written["use_id"] == "score-main"
    assert written["run_id"] == "run-nc-cli-1"
    assert written["actor"]["name"] == "nc-runner-independent"
    assert written["n_crashed"] == 0
    assert written["has_npz"] is True
    assert (out_path.parent / "score-main.arrays.npz").is_file()


def test_parity_nc_record_per_input_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    per_input_p = _write_json(
        tmp_path / "per_input.json",
        {"in-a": {"ours": 1.0, "reference": 0.0}},
    )
    app(
        _nc_record_args(
            record_id="nc-cli-pi-v1",
            store=store,
            use_id="score-main",
            run_id="run-nc-cli-pi",
            actor=json.dumps(_ACTOR),
            extra=["--per-input", str(per_input_p)],
        )
    )
    out = capsys.readouterr().out
    assert "recorded negative control nc-cli-pi-v1/score-main" in out
    written_files = list((store / "negative_controls" / "nc-cli-pi-v1").glob("score-main*.json"))
    assert written_files
    payload = json.loads(written_files[0].read_text(encoding="utf-8"))
    assert payload["per_input"]["in-a"]["ours"] == 1.0


def test_parity_nc_record_invalid_actor_emits_json_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    with pytest.raises(SystemExit) as excinfo:
        app(
            _nc_record_args(
                record_id="nc-cli-bad-v1",
                store=store,
                use_id="score-main",
                run_id="run-nc-cli-bad",
                actor="not-json",
                json_out=True,
            )
        )
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "actor" in payload["error"].lower() or "json" in payload["error"].lower()


def test_parity_nc_record_missing_npz_emits_cli_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    actor_p = _write_json(tmp_path / "actor.json", _ACTOR)
    with pytest.raises(SystemExit) as excinfo:
        app(
            _nc_record_args(
                record_id="nc-cli-nonpz-v1",
                store=store,
                use_id="score-main",
                run_id="run-nc-cli-nonpz",
                actor=actor_p,
                extra=["--ours-npz", str(tmp_path / "missing-ours.npz")],
                json_out=True,
            )
        )
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "ours-npz" in payload["error"] or "not found" in payload["error"].lower()


def test_parity_nc_help_lists_record_command(capsys: pytest.CaptureFixture[str]) -> None:
    app(["parity", "nc", "--help"])
    out = capsys.readouterr().out
    assert "record" in out


def test_parity_nc_record_corrupt_npz_emits_json_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    actor_p = _write_json(tmp_path / "actor.json", _ACTOR)
    corrupt = tmp_path / "ours.npz"
    corrupt.write_bytes(b"this is not a zip archive")
    with pytest.raises(SystemExit) as excinfo:
        app(
            _nc_record_args(
                record_id="nc-cli-corrupt-v1",
                store=store,
                use_id="score-main",
                run_id="run-nc-cli-corrupt",
                actor=actor_p,
                extra=["--ours-npz", str(corrupt)],
                json_out=True,
            )
        )
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload.get("error")
    assert list(store.rglob("*")) == []


def test_parity_nc_record_malformed_actor_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    per_input_p = _write_json(
        tmp_path / "per_input.json",
        {"in-a": {"ours": 1.0, "reference": 0.0}},
    )
    with pytest.raises(SystemExit) as excinfo:
        app(
            _nc_record_args(
                record_id="nc-cli-actor-v1",
                store=store,
                use_id="score-main",
                run_id="run-nc-cli-actor",
                actor=json.dumps({"kind": "agent"}),
                extra=["--per-input", str(per_input_p)],
                json_out=True,
            )
        )
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "actor" in payload["error"].lower()
    assert list(store.rglob("*")) == []


def test_parity_nc_record_missing_evidence_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    actor_p = _write_json(tmp_path / "actor.json", _ACTOR)
    with pytest.raises(SystemExit) as excinfo:
        app(
            _nc_record_args(
                record_id="nc-cli-empty-v1",
                store=store,
                use_id="score-main",
                run_id="run-nc-cli-empty",
                actor=actor_p,
                json_out=True,
            )
        )
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert list(store.rglob("*")) == []
