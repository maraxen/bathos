"""No command gives claim support from a parity result that ``grade --verify`` refuses.

Every case is played with the real commands: attest, validate, conclude and sprint-audit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import pytest

from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.parity import grader
from bathos.parity.grader import grade_parity_record
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from tests import test_claim_history_agree_4497 as agree
from tests import test_claim_newest_parity_result_4497 as newest
from tests import test_parity_wp51_claim_binding as wp51
from tests._cyclopts_runner import CyclopticRunner
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)

WEIGHTS = b"trained-weights-payload"
WEIGHTS_TOML = (
    "[implementation.weights]\n"
    'artifact_path = "weights.bin"\n'
    f'artifact_sha256 = "{hashlib.sha256(WEIGHTS).hexdigest()}"\n'
    'source_checkpoint_status = "attested_only"\n'
)


def _cli(*args: Any) -> tuple[int, str]:
    res = CyclopticRunner().invoke(app, [str(a) for a in args])
    return res.exit_code, res.output


def _verify(fx: dict[str, Any]) -> tuple[int, str]:
    return _cli(
        "parity", "grade", fx["decl_path"], "--verify",
        "--parity-store", fx["store"], "--catalog-dir", fx["cat"],
    )  # fmt: skip


def _campaign(fx: dict[str, Any], **kw: Any) -> dict[str, Any]:
    db, cid, claim = wp51._create_claim_campaign(
        fx["repo"], fx["cat"], claim_text=wp51._make_claim_text(), **kw
    )
    db.close()
    return {**fx, "campaign": cid, "claim": claim}


def _attest(fx: dict[str, Any]) -> tuple[int, str]:
    return _cli(
        "campaign", "attest-parity", fx["campaign"], "--parity-record", fx["record_ref"],
        "--parity-store", fx["store"], "--catalog-dir", fx["cat"], "--workspace-root", fx["repo"],
    )  # fmt: skip


def _validate(fx: dict[str, Any], *more: Any) -> tuple[int, str]:
    more = more or ("--catalog-dir", fx["cat"], "--campaign-id", fx["campaign"])
    return _cli("claim", "validate", fx["claim"], "--workspace-root", fx["repo"], *more)


def _conclude(fx: dict[str, Any]) -> tuple[str, str]:
    code, out = _cli(
        "campaign", "conclude", fx["campaign"], "pass", "the port matches",
        "--catalog-dir", fx["cat"], "--workspace-root", fx["repo"],
    )  # fmt: skip
    assert code == 0, out
    from bathos.campaigns import connect_catalog_db, get_campaign

    db = connect_catalog_db(fx["cat"], read_only=True)
    try:
        return str(get_campaign(db, fx["campaign"], catalog_dir=fx["cat"]).outcome_label), out
    finally:
        db.close()


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> dict[str, Any]:
    (tmp_path / "repo").mkdir(exist_ok=True)
    (tmp_path / "repo" / "weights.bin").write_bytes(WEIGHTS)
    return newest._workspace(tmp_path, monkeypatch, extra_toml=WEIGHTS_TOML, **kw)


# --- what can go wrong after a correct attestation ------------------------------------


def _lose_run(fx: dict[str, Any]) -> None:
    for path in (fx["cat"] / "runs").rglob("*.parquet"):
        if b"r-ev-1" in path.read_bytes():
            path.unlink()
    db = duckdb.connect(str(fx["cat"] / "bathos.db"))
    db.execute("DELETE FROM runs WHERE id = 'r-ev-1'")
    db.close()


def _manifest(fx: dict[str, Any]) -> Path:
    return fx["store"] / "evidence" / fx["record_id"] / "r-ev-1" / f"{fx['cell_id']}.json"


def _edit_manifest_index(fx: dict[str, Any]) -> None:
    path = _manifest(fx)
    raw = path.read_text(encoding="utf-8")
    assert "a" * 64 in raw
    path.write_text(raw.replace("a" * 64, "b" * 64), encoding="utf-8")


def _edit_manifest_blob(fx: dict[str, Any]) -> None:
    blobs = [
        p for p in fx["store"].glob("??/*") if b"a" * 64 in p.read_bytes() and b'"cell_id"' in p.read_bytes()
    ]
    assert blobs
    for path in blobs:
        path.chmod(0o644)
        path.write_bytes(path.read_bytes().replace(b"a" * 64, b"b" * 64))


def _edit_weights(fx: dict[str, Any]) -> None:
    (fx["repo"] / "weights.bin").write_bytes(WEIGHTS + b"!")


def _edit_arrays(fx: dict[str, Any]) -> None:
    named = _manifest(fx).read_text(encoding="utf-8")
    hit = [p for p in fx["store"].glob("??/*") if p.name in named and p.read_bytes()[:2] == b"PK"]
    assert hit
    for path in hit:
        path.chmod(0o644)
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 1
        path.write_bytes(bytes(raw))


def _edit_result(fx: dict[str, Any]) -> None:
    path = Path(fx["graded"].result_path)
    path.write_text(path.read_text(encoding="utf-8").replace("toy", "yot", 1), encoding="utf-8")


FAULTS: dict[str, Callable[[dict[str, Any]], None]] = {
    "lost run": _lose_run,
    "manifest index": _edit_manifest_index,
    "manifest blob": _edit_manifest_blob,
    "weights": _edit_weights,
    "arrays": _edit_arrays,
    "result": _edit_result,
}


def _names_the_missing_run(out: str) -> None:
    """A regrade without the run would replace the good result by an inconclusive one."""
    assert "r-ev-1, which is neither in the catalog used here" in out, out
    assert "--catalog-dir" in out and "bth bundle export" in out, out
    assert "bth parity grade /" not in out and "bth parity register" not in out, out


def test_a_catalog_without_the_cited_runs(tmp_path, monkeypatch) -> None:
    fx = _campaign(_workspace(tmp_path, monkeypatch))
    assert _attest(fx)[0] == 0
    other = tmp_path / "other_catalog"
    wp51.init_catalog(other)
    compact(other)
    code, out = _validate(fx, "--catalog-dir", other)
    assert code != 0, out
    _names_the_missing_run(out)
    assert _validate(fx)[0] == 0


@pytest.mark.parametrize("fault", list(FAULTS))
def test_a_change_after_the_attestation_ends_the_support(tmp_path, monkeypatch, fault) -> None:
    fx = _campaign(_workspace(tmp_path, monkeypatch))
    code, out = _attest(fx)
    assert code == 0, out
    code, out = _validate(fx)
    assert code == 0, out

    FAULTS[fault](fx)

    code, said = _verify(fx)
    assert code != 0, said
    for command in (_validate, _attest):
        code, out = command(fx)
        assert code != 0, out
        assert "does not verify" in out and "bth parity" in out, out
        if fault == "lost run":
            _names_the_missing_run(out)
    outcome, out = _conclude(fx)
    assert outcome == "confounded", out
    assert "does not verify" in out, out


def test_an_edited_sealed_dump(tmp_path, monkeypatch) -> None:
    from tests import test_parity_nc_controls as controls
    from tests._parity_env_seed import keyed_both_sides
    from tests._parity_judgements import install_declare_seed

    install_declare_seed(monkeypatch, controls)
    # A claim needs calls with a code key: without one the cell's pins are incomplete (stale).
    monkeypatch.setattr(
        controls,
        "matching_both_sides",
        lambda ours, ref: keyed_both_sides(
            tmp_path / "store", "run-good", ours_arrays=ours, ref_arrays=ref
        ),
    )
    rec = controls.Rec(tmp_path, sealed=True)
    rec.control(calls="both")
    result, res = rec.grade("--as-of", "2026-11-24T12:00:00Z")  # while the seeds are fresh
    assert res.exit_code == 0 and result["cells"][0]["verdict"] == "pass", res.output
    code, out = _cli(
        "parity", "register", rec.decl_path, "--parity-store", rec.store, "--catalog-dir", rec.cat
    )
    assert code == 0, out
    monkeypatch.setenv("BTH_PARITY_STORE", str(rec.store))
    compact(rec.cat)
    sha = hashlib.sha256(rec.decl_path.read_bytes()).hexdigest()
    fx = _campaign(
        {
            "repo": rec.repo, "store": rec.store, "cat": rec.cat,
            "record_ref": f"{rec.record_id}@{sha[:12]}",
        }
    )  # fmt: skip
    for command in (_attest, _validate):
        code, out = command(fx)
        assert code == 0, out

    dump = hashlib.sha256((tmp_path / "dump.npz").read_bytes()).hexdigest()
    held = [p for p in rec.store.rglob("*") if p.is_file() and dump in p.name]
    assert held
    for path in held:
        path.chmod(0o644)
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 1
        path.write_bytes(bytes(raw))

    for command in (_attest, _validate):
        code, out = command(fx)
        assert code != 0 and "supports nothing" in out, out
    outcome, out = _conclude(fx)
    assert outcome == "confounded" and "supports nothing" in out, out


def test_registered_fail_edited_to_pass(tmp_path, monkeypatch) -> None:
    fx = _campaign(_workspace(tmp_path, monkeypatch, ours_scores=[9.0, 9.0]))
    path = Path(fx["graded"].result_path)
    obj = json.loads(path.read_text(encoding="utf-8"))
    assert obj["clauses"][0]["axes"]["result"]["value"] == "FAILS"
    assert _attest(fx)[0] != 0
    clause, cell = obj["clauses"][0], obj["cells"][0]
    clause["axes"]["result"]["value"] = "PASSES"
    clause["passing"] = clause["required"]
    cell["verdict"] = "pass"
    path.write_bytes(grader.serialize_result(obj))

    code, out = _attest(fx)

    assert code != 0, out
    assert "does not verify" in out, out


def test_newer_evidence_not_graded_yet(tmp_path, monkeypatch) -> None:
    fx, other = agree._two_stores(tmp_path, monkeypatch)
    agree._play(fx, other, ["pass1", "reg"])
    compact(fx["cat"])
    fx = _campaign(fx)
    assert _attest(fx)[0] == 0
    agree._failing_run(fx, present=True)

    for command in (_verify, _validate, _attest):
        code, out = command(fx)
        assert code != 0, out
        assert f"graded before run {agree.BAD} was added: grade again" in " ".join(out.split()), out
    outcome, out = _conclude(fx)
    assert outcome == "confounded", out
    assert f"graded before run {agree.BAD} was added" in out, out


def test_a_result_of_another_bathos_version(tmp_path, monkeypatch) -> None:
    fx = _campaign(_workspace(tmp_path, monkeypatch))
    assert _attest(fx)[0] == 0
    monkeypatch.setattr(grader, "_package_version", lambda: "99.0.0")

    code, out = _validate(fx)

    assert code != 0
    assert "this is grader '99.0.0'" in out and "bth parity register" in out, out


def test_unreadable_record_settings_are_no_support(tmp_path, monkeypatch) -> None:
    fx = _campaign(_workspace(tmp_path, monkeypatch))
    assert _attest(fx)[0] == 0
    (fx["repo"] / ".bth.toml").write_text(
        f'[project]\nslug = "demo"\n[parity.records."{fx["record_id"]}"]\ncatalog = 5\n',
        encoding="utf-8",
    )
    code, out = _validate(fx)
    assert code != 0 and "supports nothing" in out, out


def test_mcp_tools(tmp_path, monkeypatch) -> None:
    from bathos.mcp import claim_attest_parity, claim_validate_tool
    from bathos.mcp_auth import get_or_create_token

    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
    fx = _campaign(_workspace(tmp_path, monkeypatch))

    def attest() -> dict[str, Any]:
        return asyncio.run(
            claim_attest_parity(
                campaign_id=fx["campaign"],
                parity_record=fx["record_ref"],
                parity_store=str(fx["store"]),
                catalog_dir=str(fx["cat"]),
                workspace_root=str(fx["repo"]),
                token=get_or_create_token(),
            )
        )

    def validate() -> str:
        return str(
            claim_validate_tool(
                path=str(fx["claim"]), catalog_dir=str(fx["cat"]), workspace_root=str(fx["repo"])
            )
        )

    assert attest().get("parity_record") == fx["record_ref"]
    assert "does not verify" not in validate() and "controlled for" in validate()
    _edit_weights(fx)
    assert "does not verify" in str(attest())
    assert "does not verify" in validate()


def test_sprint_audit_says_why(tmp_path, monkeypatch) -> None:
    from bathos import config

    fx = _campaign(_workspace(tmp_path, monkeypatch))
    assert _attest(fx)[0] == 0
    assert _conclude(fx)[0] == "pass"
    projects = [{"slug": "demo", "root": str(fx["repo"]), "catalog_dir": str(fx["cat"])}]
    monkeypatch.setattr(config, "list_registered_projects", lambda: projects)
    code, out = _cli("sprint-audit")
    assert "uncontrolled reference_parity" not in out, out

    _edit_weights(fx)

    code, out = _cli("sprint-audit")
    assert "uncontrolled reference_parity" in out and "does not verify" in out, out


# --- a correct claim still passes -----------------------------------------------------


def _passes(fx: dict[str, Any]) -> None:
    for command in (_attest, _validate):
        code, out = command(fx)
        assert code == 0, out
    outcome, out = _conclude(fx)
    assert outcome == "pass", out


def _log_campaign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # The migration refuses a run without arguments, so the fixture's runs get one.
    real = wp51.Run
    monkeypatch.setattr(wp51, "Run", lambda **kw: real(**{**kw, "argv": kw["argv"] or ["ev.py"]}))
    fx = _campaign(_workspace(tmp_path, monkeypatch))
    _to_log(fx, monkeypatch)
    return fx


def _to_log(fx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTH_CATALOG_DIR", str(fx["cat"]))
    _code, out = _cli("migrate", "--to-log", "--no-scheduler")
    if "--accept-residual" in out:
        sha = out.split("--accept-residual ")[1].split()[0]
        _code, out = _cli("migrate", "--to-log", "--no-scheduler", "--accept-residual", sha)
    from bathos.runlog.mode import is_log_mode

    assert is_log_mode(fx["cat"]), out


@pytest.mark.parametrize("log_mode", [False, True])
def test_local_record(tmp_path, monkeypatch, log_mode) -> None:
    _passes(
        _log_campaign(tmp_path, monkeypatch)
        if log_mode
        else _campaign(_workspace(tmp_path, monkeypatch))
    )


def test_log_mode_fault(tmp_path, monkeypatch) -> None:
    fx = _log_campaign(tmp_path, monkeypatch)
    assert _attest(fx)[0] == 0
    _edit_weights(fx)
    assert _validate(fx)[0] != 0
    outcome, out = _conclude(fx)
    assert outcome == "confounded" and "does not verify" in out, out


def test_validate_without_a_campaign_uses_the_projects_catalog(tmp_path, monkeypatch) -> None:
    fx = _campaign(_workspace(tmp_path, monkeypatch))
    assert _attest(fx)[0] == 0
    (fx["repo"] / ".bth.toml").write_text(
        f'[project]\nslug = "demo"\nroot = "{fx["repo"]}"\ncatalog_dir = "{fx["cat"]}"\n',
        encoding="utf-8",
    )
    code, out = _cli("claim", "validate", fx["claim"], "--workspace-root", fx["repo"])
    assert code == 0, out


@pytest.mark.parametrize("state", ["other folder", "file gone", "packed", "declaration gone"])
def test_where_the_result_is_kept(tmp_path, monkeypatch, state) -> None:
    fx = _workspace(tmp_path, monkeypatch, do_register=state != "other folder")
    path = Path(fx["graded"].result_path)
    if state == "other folder":
        out = tmp_path / "elsewhere" / "kept.parity.result.json"
        out.parent.mkdir()
        path.rename(out)
        register_parity_record(
            fx["decl_path"], result_path=out, parity_store=fx["store"], catalog_dir=fx["cat"]
        )
    elif state == "declaration gone":
        fx["decl_path"].unlink()
    else:
        packed = path.read_bytes()
        path.unlink()
        if state == "packed":
            from bathos.parity.store import ParityStore

            sha = hashlib.sha256(packed).hexdigest()
            ParityStore(fx["store"]).pack_cas_blobs([sha])
            assert not list(fx["store"].glob(f"??/{sha}"))
    _passes(_campaign(fx))


def test_after_a_regrade(tmp_path, monkeypatch) -> None:
    fx = newest._workspace(tmp_path, monkeypatch)
    # The seeded judgements name this dispatch; regrade's audit must be able to resolve it.
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    before = set(fx["repo"].rglob("*.result.json"))
    code, out = _cli(
        "parity", "regrade", "--decl-path", fx["decl_path"], "--parity-store", fx["store"],
        "--catalog-dir", fx["cat"], "--project-root", fx["repo"], "--no-track",
    )  # fmt: skip
    assert code == 0, out
    (new,) = set(fx["repo"].rglob("*.result.json")) - before
    assert "bth parity register" in out, out
    _attested, refused = _attest(_campaign(fx))
    assert "is not the registered result" in " ".join(refused.split()), refused
    register_parity_record(
        fx["decl_path"], result_path=new, parity_store=fx["store"], catalog_dir=fx["cat"]
    )
    _passes(_campaign(fx))


def test_runner_record_and_a_second_ingest(tmp_path, monkeypatch, capsys) -> None:
    from tests import test_parity_bundle_elsewhere as elsewhere

    make = elsewhere._make_control_declaration
    monkeypatch.setattr(
        elsewhere, "_make_control_declaration", lambda **kw: make(**{**kw, "control": False})
    )
    env = elsewhere._make(tmp_path, monkeypatch)
    store = env["store"].root
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    bundles = {name: elsewhere._parity_run(env, name, f"out_{name}") for name in ("precision", "seed")}
    again = elsewhere._parity_run(env, "seed", "out_again")

    def ingest(bundle: Path) -> None:
        code, out = _cli("parity", "ingest", bundle, "--parity-store", store)
        assert code == 0, out

    for bundle in bundles.values():
        ingest(bundle)
    code, out = elsewhere._grade(capsys, env, store, env["cat"])
    assert code == 0, out
    code, out = _cli(
        "parity", "register", env["decl"], "--result-path", tmp_path / "result.json",
        "--parity-store", store, "--catalog-dir", env["cat"],
    )  # fmt: skip
    assert code == 0, out
    sha = hashlib.sha256(env["decl"].read_bytes()).hexdigest()
    fx = {
        "repo": tmp_path, "store": store, "cat": env["cat"],
        "record_ref": f"{elsewhere.REC}@{sha[:12]}",
    }  # fmt: skip
    compact(fx["cat"])
    _passes(_campaign(fx))

    fx = _campaign(fx)
    assert _attest(fx)[0] == 0
    ingest(again)
    for command in (_attest, _validate):
        code, out = command(fx)
        assert code != 0 and "was added: grade again" in " ".join(out.split()), out
    outcome, out = _conclude(fx)
    assert outcome == "confounded" and "was added: grade again" in out, out


def test_chained_and_several_records_replay_once_each(tmp_path, monkeypatch) -> None:
    fx = newest._workspace(tmp_path, monkeypatch)
    chained = wp51._declare_chained_on(
        fx,
        record_id="demo-chained-v1",
        base_decl_sha=fx["decl_sha"],
        base_result_path=Path(fx["graded"].result_path),
    )
    _passes(_campaign({**fx, "record_ref": chained["record_ref"]}))

    text = wp51._make_claim_text(parity_line=f'parity_record = "{fx["record_ref"]}"')
    block = text[text.index("[[confounds]]") : text.index("[[claim.discriminability]]")]
    more = "".join(
        block.replace("C_parity", f"C_{i}").replace(fx["record_ref"], ref)
        for i, ref in enumerate([fx["record_ref"], chained["record_ref"], chained["record_ref"]])
    )
    claim = fx["repo"] / "several.claim.toml"
    claim.write_text(text.replace(block, block + more), encoding="utf-8")
    replayed: list[str] = []
    real = grade_parity_record

    def counted(decl_path: Any, **kw: Any) -> Any:
        replayed.append(Path(decl_path).name)
        return real(decl_path, **kw)

    monkeypatch.setattr(grader, "grade_parity_record", counted)
    code, out = _cli(
        "claim", "validate", claim, "--workspace-root", fx["repo"], "--catalog-dir", fx["cat"]
    )
    assert code == 0, out
    assert sorted(replayed) == ["demo-chained-v1.parity.bth.toml", "demo-wp51-v1.parity.bth.toml"]


@pytest.mark.parametrize("registered_first", [False, True])
@pytest.mark.parametrize("chosen_folder", [False, True])
def test_imported_record(tmp_path, monkeypatch, registered_first, chosen_folder) -> None:
    fx = newest._workspace(tmp_path / "exporter", monkeypatch, do_register=registered_first)
    report, _ = build_parity_report(
        fx["graded"].result_path,
        decl_path=fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
    )
    tar = tmp_path / "record.tar"
    export_portable_record(report, tar, parity_store=fx["store"], catalog_dir=fx["cat"])
    (tmp_path / "exporter").rename(tmp_path / "gone")

    here = tmp_path / "importer"
    store, repo, cat = here / "store", here / "repo", here / "catalog"
    for folder in (store, repo):
        folder.mkdir(parents=True)
    wp51._init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    wp51.init_catalog(cat)
    compact(cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    imp = import_portable_record(
        tar, parity_store=store, out_dir=repo / "imported_here" if chosen_folder else None
    )
    there = {**fx, "store": store, "repo": repo, "cat": cat}
    unregistered = _campaign(there, with_member_run=False)
    code, out = _attest(unregistered)
    assert code != 0, out
    assert ("ungraded" if chosen_folder else "only imported, not registered") in out, out

    register = ("parity", "register", imp["decl_path"], "--result-path", imp["result_path"],
                "--parity-store", store, "--catalog-dir", cat)  # fmt: skip
    code, out = _cli(*register)
    assert code == 0, out
    mine = _campaign(there)
    _passes(mine)

    path = Path(imp["result_path"])
    path.write_bytes(path.read_bytes().replace(b"PASSES", b"PASSES ", 1))
    code, out = _validate(mine)
    assert code != 0, out
    assert "does not verify" in out and "importing the bundle again" in out, out
    # The advice works.
    if chosen_folder:
        path.rename(tmp_path / "edited.json")
    import_portable_record(tar, parity_store=store, out_dir=path.parent if chosen_folder else None)
    code, out = _validate(mine)
    assert code == 0, out
