"""A claim on a record that `bth parity import --out-dir` put into a folder of your choice.

Played with the real commands on two stores: export there; import, register, attest, validate
and conclude here.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
from pathlib import Path
from typing import Any

import pytest

from bathos.compact import compact
from bathos.parity.portable import export_portable_record
from bathos.parity.report import build_parity_report
from tests import test_claim_registered_base_control_s211 as control
from tests import test_claim_support_verifies_s211 as claims
from tests import test_parity_headline_chain as chained
from tests import test_parity_wp44 as _wp44
from tests import test_parity_wp51_claim_binding as wp51

_seeds = control._seeds
_flat = control._flat

TOP, BASE = "link-0", "headline-v1"


def _decl(folder: Path, record_id: str) -> Path:
    (decl,) = [
        p
        for p in folder.glob("*.parity.bth.toml")
        if f'record_id = "{record_id}"' in p.read_text(encoding="utf-8")
    ]
    return decl


def _result(decl: Path) -> Path:
    return decl.with_name(decl.name.replace(".bth.toml", ".result.json"))


def _export(fx: dict[str, Any], record_id: str, tar: Path) -> Path:
    decl = _decl(fx["repo"], record_id)
    report, _ = build_parity_report(
        _result(decl), decl_path=decl, parity_store=fx["store"], catalog_dir=fx["cat"]
    )
    export_portable_record(report, tar, parity_store=fx["store"], catalog_dir=fx["cat"])
    return tar


def _importer(fx: dict[str, Any], root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    store, repo, cat = (root / n for n in ("store", "repo", "catalog"))
    for folder in (store, repo):
        folder.mkdir(parents=True)
    wp51._init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    wp51.init_catalog(cat)
    compact(cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    db, cid, claim = wp51._create_claim_campaign(
        repo, cat, claim_text=wp51._make_claim_text(), with_member_run=False
    )
    db.close()
    return {**fx, "store": store, "repo": repo, "cat": cat, "campaign": cid, "claim": claim}


def _import(here: dict[str, Any], tar: Path, out_dir: Path | None) -> None:
    more = ("--out-dir", out_dir) if out_dir else ()
    code, out = claims._cli("parity", "import", tar, "--parity-store", here["store"], *more)
    assert code == 0, out


def _register(here: dict[str, Any], decl: Path) -> tuple[int, str]:
    return claims._cli(
        "parity", "register", decl, "--result-path", _result(decl), *control._where(here)
    )


def _linked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, register_base: bool = False
) -> dict[str, Any]:
    """TOP chained to BASE, which declares a weights file beside its declaration."""
    render = _wp44._base_upstream_decl

    def with_weights(*args: Any, **kw: Any) -> str:
        path = tmp_path / "repo" / "weights" / "w.bin"
        path.parent.mkdir()
        path.write_bytes(claims.WEIGHTS)
        toml = claims.WEIGHTS_TOML.replace('"weights.bin"', '"weights/w.bin"')
        return f"{render(*args, **kw)}\n{toml}"

    monkeypatch.setattr(_wp44, "_base_upstream_decl", with_weights)
    there = chained._two_cell_record(tmp_path, run_cells=(0, 1))
    monkeypatch.setenv("BTH_PARITY_STORE", str(there["store"]))
    if register_base:  # before the top is graded, so the bundles bring this ledger entry
        code, out = _register(there, there["decl_path"])
        assert code == 0, out
    chained._chain_link(there, TOP, BASE, there["graded"], 1)
    return there


@pytest.fixture(params=[False, True], ids=["base-unregistered-there", "base-registered-there"])
def chain(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """The importer's store with the top of a chain imported with --out-dir and registered."""
    there = _linked(tmp_path, monkeypatch, register_base=request.param)
    code, out = _register(there, _decl(there["repo"], TOP))
    assert code == 0, out
    compact(there["cat"])
    tars = {name: _export(there, name, tmp_path / f"{name}.tar") for name in (TOP, BASE)}
    here = _importer(there, tmp_path / "importer", monkeypatch)
    here.update(tars=tars, work=tmp_path / "work")
    there["repo"].rename(tmp_path / "gone")
    _import(here, tars[TOP], here["work"] / TOP)
    top = _decl(here["work"] / TOP, TOP)
    code, out = _register(here, top)
    assert code == 0, out
    here["registered"] = _flat(out)
    here["record_ref"] = f"{TOP}@{hashlib.sha256(top.read_bytes()).hexdigest()[:12]}"
    return here


def _import_base(here: dict[str, Any]) -> Path:
    _import(here, here["tars"][BASE], here["work"] / BASE)
    return _decl(here["work"] / BASE, BASE)


def test_a_chain_imported_into_chosen_folders_supports_a_claim(chain: dict[str, Any]) -> None:
    code, out = claims._attest(chain)
    said = _flat(out)
    assert code != 0, out
    assert f"it is chained to '{BASE}@" in said and "does not know where" in said, out
    assert "bth parity import" in said and "bth parity register" in said, out
    for untrue in ("artifact_path does not exist", "no longer holds", ".. "):
        assert untrue not in said, out

    code, out = _register(chain, _import_base(chain))
    assert code == 0, out
    code, out = claims._attest(chain)
    assert code == 0, out


def test_register_says_that_the_base_is_still_to_be_imported(chain: dict[str, Any]) -> None:
    said = chain["registered"]
    assert "PASSES" in said and said.count("No claim takes this record yet") == 1, said
    assert f"it is chained to '{BASE}@" in said and "bth parity import <bundle>" in said, said

    code, out = _register(chain, _import_base(chain))
    assert code == 0 and "No claim takes" not in out, out
    code, out = _register(chain, _decl(chain["work"] / TOP, TOP))
    assert code == 0 and "No claim takes" not in out, out


def test_a_base_imported_again_without_a_folder_supports_a_claim(chain: dict[str, Any]) -> None:
    """The other step that the refusal names."""
    _import_base(chain)
    _import(chain, chain["tars"][BASE], None)
    code, out = claims._attest(chain)
    assert code == 0, out


def test_a_base_in_a_chosen_folder_must_still_verify(chain: dict[str, Any]) -> None:
    code, out = _register(chain, _import_base(chain))
    assert code == 0, out
    shutil.rmtree(chain["store"] / "evidence" / BASE)
    code, out = claims._attest(chain)
    said = _flat(out)
    assert code != 0 and f"it is chained to '{BASE}@" in said, out
    assert "does not verify" in said and ".. " not in said, out


def test_a_base_whose_declaration_file_moved_on(tmp_path, monkeypatch) -> None:
    """Nothing imported: the refusal must not send anybody to undo the newer declaration."""
    fx = _linked(tmp_path, monkeypatch)
    top = _decl(fx["repo"], TOP)
    assert _register(fx, top)[0] == 0
    compact(fx["cat"])
    ref = f"{TOP}@{hashlib.sha256(top.read_bytes()).hexdigest()[:12]}"
    fx = claims._campaign({**fx, "decl_path": top, "record_ref": ref})
    base = _decl(fx["repo"], BASE)
    base.write_text(base.read_text(encoding="utf-8") + "# newer\n", encoding="utf-8")
    (fx["repo"] / "weights" / "w.bin").unlink()
    code, out = claims._attest(fx)
    said = _flat(out)
    assert code != 0 and f"it is chained to '{BASE}@" in said, out
    assert "leave it as it is" in said and "Bind the claim to the record's" not in said, out


@pytest.mark.parametrize("registered_there", [False, True])
def test_the_first_refusal_of_a_plain_record_names_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_there: bool
) -> None:
    (tmp_path / "there").mkdir()
    fx = claims._workspace(tmp_path / "there", monkeypatch, do_register=registered_there)
    tar = _export(fx, fx["record_id"], tmp_path / "one.tar")
    (tmp_path / "there").rename(tmp_path / "gone")
    here = _importer(fx, tmp_path / "importer", monkeypatch)
    folder = tmp_path / "work"
    _import(here, tar, folder)

    code, out = claims._attest(here)
    said = _flat(out)
    assert code != 0, out
    assert "bth parity register" in said and "--out-dir" in said, out
    assert "parity grade" not in said, out

    # The command it names works, with the two files of that folder.
    decl = _decl(folder, fx["record_id"])
    command = re.search(r"`bth (parity register [^`]*)`", said)
    assert command, out
    text = command[1].replace("<declaration>", str(decl)).replace("<result>", str(_result(decl)))
    code, out = claims._cli(*shlex.split(text), "--catalog-dir", here["cat"])
    assert code == 0, out
    code, out = claims._attest(here)
    assert code == 0, out


def test_a_result_graded_elsewhere_with_out(tmp_path, monkeypatch) -> None:
    """No import: the store cannot know of the file, so both steps are named."""
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch, do_register=False))
    path = Path(fx["graded"].result_path)
    other = tmp_path / "other" / path.name
    other.parent.mkdir()
    path.rename(other)
    code, out = claims._attest(fx)
    said = _flat(out)
    assert code != 0 and "bth parity grade" in said and "bth parity register" in said, out
    code, out = claims._cli(
        "parity", "register", fx["decl_path"], "--result-path", other, *control._where(fx)
    )
    assert code == 0, out
    assert claims._attest(fx)[0] == 0


def test_an_edited_import_is_refused_and_its_registered_bytes_count(tmp_path, monkeypatch) -> None:
    (tmp_path / "there").mkdir()
    fx = claims._workspace(tmp_path / "there", monkeypatch)
    tar = _export(fx, fx["record_id"], tmp_path / "one.tar")
    (tmp_path / "there").rename(tmp_path / "gone")
    here = _importer(fx, tmp_path / "importer", monkeypatch)
    _import(here, tar, tmp_path / "work")
    decl = _decl(tmp_path / "work", fx["record_id"])
    assert _register(here, decl)[0] == 0
    assert claims._attest(here)[0] == 0
    path = _result(decl)
    result = json.loads(path.read_bytes())
    result["what_this_run_can_and_cannot_establish"]["cannot_establish"] = []
    path.write_text(json.dumps(result), encoding="utf-8")
    code, out = claims._validate(here)
    assert code != 0, out


def test_a_chosen_folder_that_is_gone(tmp_path, monkeypatch) -> None:
    (tmp_path / "there").mkdir()
    fx = claims._workspace(tmp_path / "there", monkeypatch)
    tar = _export(fx, fx["record_id"], tmp_path / "one.tar")
    (tmp_path / "there").rename(tmp_path / "gone")
    here = _importer(fx, tmp_path / "importer", monkeypatch)
    folder = tmp_path / "work"
    _import(here, tar, folder)
    assert _register(here, _decl(folder, fx["record_id"]))[0] == 0
    folder.rename(tmp_path / "moved")
    code, out = claims._attest(here)
    said = _flat(out)
    assert code != 0, out
    assert "no longer holds" not in said and f"--out-dir {folder}" in said, out
    _import(here, tar, folder)
    code, out = claims._attest(here)
    assert code == 0, out


def test_a_result_of_this_store_wins_over_an_imported_one(tmp_path, monkeypatch) -> None:
    """A copy of the older, registered result comes back into a chosen folder."""
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    assert claims._attest(fx)[0] == 0
    tar = _export(fx, fx["record_id"], tmp_path / "one.tar")
    from bathos.parity.grader import grade_parity_record

    grade_parity_record(
        fx["decl_path"], parity_store=fx["store"], catalog_dir=fx["cat"], as_of=control.LATER,
        output_path=fx["graded"].result_path, track_run=False,
    )  # fmt: skip
    _import(fx, tar, tmp_path / "work")
    code, out = claims._validate(fx)
    assert code != 0 and "is not the registered result" in _flat(out), out
