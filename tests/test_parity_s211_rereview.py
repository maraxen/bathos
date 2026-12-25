"""0.24.1 re-review: result order when versions and grading times disagree, extra bundle members."""

from __future__ import annotations

import hashlib
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bathos.parity.grader import grade_parity_record
from bathos.parity.portable import (
    PortableSecurityError,
    _refuse_unexported_members,
    import_portable_record,
)
from bathos.parity.report import build_parity_report, show_parity_report
from bathos.viz import parity_data as pd
from tests.test_parity_portable import (  # noqa: F401  (autouse fixtures)
    _ledger_clock_frozen,
    _make_graded_record,
    _rewrite_tar_with_mutation,
    _scaffold_judgements_recorded,
)
from tests.test_parity_s211_release import (
    _export,
    _history_row,
    _listing,
    _read,
    _register,
    _rows,
)

T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _at(path: Path, when: datetime | str | None, *, fail: bool = False) -> None:
    """Set a result's recorded grading time, and optionally make it a failing one."""
    body = _read(path)
    if when is None:
        body["grade_inputs"].pop("as_of", None)
    else:
        body["grade_inputs"]["as_of"] = when if isinstance(when, str) else when.isoformat()
    if fail:
        body["cells"][0]["verdict"] = "fail"
    path.write_text(json.dumps(body), encoding="utf-8")


def _regrade_files(rec: dict[str, Any], when: datetime) -> Path:
    """The v2 result and report a regrade leaves beside the declaration."""
    decl = Path(rec["decl_path"])
    result = decl.parent / f"{rec['record_id']}.v2.parity.result.json"
    grade_parity_record(
        decl,
        parity_store=rec["store_dir"],
        catalog_dir=rec["cat_dir"],
        as_of=when.isoformat(),
        output_path=result,
    )
    build_parity_report(
        result,
        decl_path=decl,
        parity_store=rec["store_dir"],
        catalog_dir=rec["cat_dir"],
        output_path=decl.parent / f"{rec['record_id']}.v2.parity.report.json",
        write=True,
    )
    return result


def _latest_row(rec: dict[str, Any]) -> dict[str, Any]:
    (row,) = [r for r in _rows(rec) if r["status"] == "ok"]
    return row


@pytest.mark.parametrize(
    "plain",
    [T0 + timedelta(hours=2), T0 - timedelta(seconds=30), T0, None, "2026-12-20T12:00:00"],
    ids=["later", "clock-stepped-back", "tie", "no-time", "naive"],
)
def test_a_newer_plain_grade_is_not_hidden_by_a_higher_version(
    tmp_path: Path, plain: datetime | str | None
) -> None:
    rec = _make_graded_record(tmp_path)
    _regrade_files(rec, T0)
    _at(Path(rec["result_path"]), plain, fail=True)

    assert _history_row(rec)["report_note"].startswith("OUT OF DATE")
    assert pd.row_state(_latest_row(rec)) == "OUT OF DATE"


def test_a_clearly_later_regrade_is_latest(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path)
    _at(Path(rec["result_path"]), T0 - timedelta(hours=1))
    _regrade_files(rec, T0)

    row = _history_row(rec)
    assert not row["report_stale"], row["report_note"]
    assert pd.row_state(_latest_row(rec)) == "LATEST"


def test_a_registered_result_without_a_report_is_checked_too(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path)
    _register(rec)
    v1 = Path(rec["result_path"])
    v2 = v1.with_name(f"{rec['record_id']}.v2.parity.result.json")
    v2.write_bytes(v1.read_bytes())
    _at(v2, T0 + timedelta(days=30), fail=True)
    Path(rec["report_path"]).unlink()

    row = _history_row(rec)
    assert row["report_source"] == "local_result"
    assert row["report_note"].startswith("OUT OF DATE"), row["report_note"]


def test_report_show_says_when_the_report_is_out_of_date(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path)

    def show() -> dict[str, Any]:
        return show_parity_report(
            rec["report_path"],
            decl_path=rec["decl_path"],
            parity_store=rec["store_dir"],
            project_root=Path(rec["decl_path"]).parent,
        )

    assert "OUT OF DATE" not in show()["markdown"]
    _at(Path(rec["result_path"]), T0, fail=True)
    shown = show()
    assert shown["stale_note"].startswith("OUT OF DATE")
    assert shown["markdown"].startswith("> OUT OF DATE")


def _with_member(src: Path, dst: Path, rel: str, data: bytes) -> Path:
    def mutate(entries: list[Any]) -> list[Any]:
        out = []
        for info, payload in entries:
            if info.name == "portable_manifest.json":
                manifest = json.loads(payload)
                manifest["members"].append(
                    {
                        "tar_path": f"store/{rel}",
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "size": len(data),
                        "kind": "chained_base_result",
                        "store_rel_path": rel,
                    }
                )
                manifest["members"].sort(key=lambda m: m["tar_path"])
                payload = json.dumps(manifest).encode("utf-8")
                info.size = len(payload)
            out.append((info, payload))
        extra = tarfile.TarInfo(f"store/{rel}")
        extra.size = len(data)
        out.append((extra, data))
        return out

    _rewrite_tar_with_mutation(src, dst, mutate_fn=mutate)
    return dst


@pytest.mark.parametrize(
    "rel",
    [
        "reports/portable-demo-v1.parity.report.json",
        "results/portable-demo-v1.json",
        "results/victim.json",
        "imported/victim/victim.parity.report.json",
        "import_provenance/z.json",
        "registrations/victim.json",
        "bundles/victim.parity.bundle.json",
        "evidence/victim/c/r.json",
        "ablations/victim/a/c/r.json",
        "negative_controls/victim/n.json",
        "discrepancies/victim/snapshots.jsonl",
        "ledger/extra.json",
        ".import.lock",
    ],
)
def test_a_bundle_with_an_extra_member_is_refused(tmp_path: Path, rel: str) -> None:
    rec = _make_graded_record(tmp_path)
    good = _export(rec, tmp_path / "good.tar")
    body = json.dumps({"record_id": "portable-demo-v1", "cells": []}).encode("utf-8")
    bad = _with_member(good, tmp_path / "bad.tar", rel, body)
    store = tmp_path / "importer"

    with pytest.raises(PortableSecurityError, match="not a path export writes|chained"):
        import_portable_record(bad, parity_store=store)
    assert _listing(store) == {}


def test_a_listed_result_is_not_this_stores_own(tmp_path: Path) -> None:
    """A chained base result that an import installed, listed as import lists it."""
    rec = _make_graded_record(tmp_path)
    store = Path(rec["store_dir"])
    stored = store / "results" / f"{rec['record_id']}.json"
    stored.parent.mkdir(exist_ok=True)
    stored.write_bytes(Path(rec["result_path"]).read_bytes())
    _at(stored, T0 + timedelta(days=30), fail=True)
    assert _history_row(rec)["report_stale"]

    listing = store / "import_provenance" / "one.json"
    listing.parent.mkdir(exist_ok=True)
    sha = hashlib.sha256(stored.read_bytes()).hexdigest()
    listing.write_text(json.dumps({"members": {f"results/{stored.name}": sha}}), encoding="utf-8")

    row = _history_row(rec)
    assert not row["report_stale"], row["report_note"]
    assert pd.row_state(_latest_row(rec)) == "LATEST"


@pytest.mark.parametrize("by_path", [True, False], ids=["declaration-given", "report-only"])
def test_report_show_finds_a_result_named_unlike_the_report(tmp_path: Path, by_path: bool) -> None:
    rec = _make_graded_record(tmp_path)
    result = Path(rec["result_path"])
    other = result.with_name("another-name.v2.parity.result.json")
    other.write_bytes(result.read_bytes())
    _at(other, T0 + timedelta(days=30), fail=True)

    shown = show_parity_report(
        rec["report_path"],
        decl_path=rec["decl_path"] if by_path else "",
        parity_store=rec["store_dir"],
        project_root=result.parent,
    )
    assert shown["stale_note"].startswith("OUT OF DATE"), shown["stale_note"]


def test_another_records_manifest_does_not_hide_the_note(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path)
    _at(Path(rec["result_path"]), T0, fail=True)
    Path(rec["report_path"]).with_name("portable_manifest.json").write_text(
        json.dumps({"record_id": "someone-else", "record_sha256": "0" * 64}), encoding="utf-8"
    )

    shown = show_parity_report(
        rec["report_path"],
        parity_store=rec["store_dir"],
        project_root=Path(rec["report_path"]).parent,
    )
    assert shown["stale_note"].startswith("OUT OF DATE"), shown["stale_note"]


def test_a_chained_bases_result_is_an_allowed_member(tmp_path: Path) -> None:
    """No command writes results/, so the check is called on a hand-built member list."""
    decl = tmp_path / "decl.toml"
    decl.write_text(
        '[[reference]]\nkind = "chained_record"\nidentity = { base_record = "base@0123456789ab" }\n',
        encoding="utf-8",
    )
    body = tmp_path / "base.json"
    body.write_text(json.dumps({"record_id": "base"}), encoding="utf-8")
    staged = {"record/d": (decl, "", 0), "store/results/base.json": (body, "", 0)}
    members = {"store/results/base.json": {"store_rel_path": "results/base.json"}}
    manifest = {"record_files": {"declaration": {"tar_path": "record/d"}}}

    _refuse_unexported_members(manifest, staged, members, "chained")

    body.write_text(json.dumps({"record_id": "other"}), encoding="utf-8")
    with pytest.raises(PortableSecurityError, match="chained base"):
        _refuse_unexported_members(manifest, staged, members, "chained")
