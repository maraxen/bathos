"""Debt #4295 (history survives unreadable files) and #4296 (import keeps the withheld manifest)."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from bathos.cli_cyclopts import app
from bathos.parity.history import ParityHistoryError, diff_parity_history, query_parity_history
from bathos.parity.portable import (
    PORTABLE_MANIFEST_FILENAME,
    PortableRecordError,
    PortableSecurityError,
    export_portable_record,
    import_portable_record,
)
from tests._cyclopts_runner import CyclopticRunner

# Reuse the graded-record fixture and its autouse seeding from the WP58 portable tests.
from tests.test_parity_portable import (  # noqa: F401  (autouse fixtures)
    _ledger_clock_frozen,
    _make_graded_record,
    _scaffold_judgements_recorded,
)

runner = CyclopticRunner()


def read_imported_manifest(record_dir: Path) -> dict[str, Any] | None:
    from bathos.parity.portable import read_imported_manifest as _reader

    return _reader(record_dir)


def _publish_report(rec: dict[str, Any]) -> Path:
    """Copy the graded report into the store's ``reports/`` as a registered store would hold it."""
    dst = Path(rec["store_dir"]) / "reports" / f"{rec['record_id']}.parity.report.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(Path(rec["report_path"]).read_bytes())
    return dst


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _unsupported_report(record_id: str) -> dict[str, Any]:
    return {
        "schema_version": "parity_report.v1",
        "standard_version": "2.0.0",
        "record_id": record_id,
        "record_sha256": "a" * 64,
    }


def _list_metadata_report(record_id: str) -> dict[str, Any]:
    return {
        "schema_version": "parity_report.v1",
        "standard_version": "1.0.0",
        "record_id": record_id,
        "record_sha256": "b" * 64,
        "parity_metadata": ["not", "an", "object"],
    }


class TestHistorySurvivesUnreadableFiles:
    """Bug 1 (#4295): one unreadable file must not break history for healthy records."""

    def test_unrelated_bad_reports_are_counted_and_healthy_history_is_returned(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        rid = rec["record_id"]
        baseline = query_parity_history(record_id=rid, parity_store=store)
        assert baseline["count"] == 1

        _write_json(
            store / "reports" / "other-v2.parity.report.json", _unsupported_report("other-v2")
        )
        _write_json(store / "reports" / "listy.parity.report.json", _list_metadata_report("listy"))

        hist = query_parity_history(record_id=rid, parity_store=store)
        assert hist["count"] == 1
        assert hist["records"][0]["record_id"] == rid
        assert hist["partial"] is False
        assert hist["unreadable_files"] == []
        assert hist["unreadable_other_records"] == 2

        everything = query_parity_history(parity_store=store)
        by_rid = {u["record_id"]: u for u in everything["unreadable_files"]}
        assert set(by_rid) == {"other-v2", "listy"}
        for rid_other, u in by_rid.items():
            assert u["path"].endswith(f"{rid_other}.parity.report.json")
            assert u["reason"]

    def test_malformed_report_that_cannot_be_tied_to_a_record_is_flagged_beside_history(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        broken = store / "reports" / "broken.parity.report.json"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("{not json", encoding="utf-8")

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["count"] == 1
        assert hist["partial"] is True
        (u,) = hist["unreadable_files"]
        assert u["path"] == str(broken)
        assert u["affects_requested"] is True
        assert u["record_id"] is None
        assert "Malformed JSON" in u["reason"]

    def test_cli_prints_unreadable_files_and_partial_banner(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        broken = store / "reports" / "broken.parity.report.json"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("{not json", encoding="utf-8")

        res = runner.invoke(
            app,
            ["parity", "history", "--record", rec["record_id"], "--parity-store", str(store)],
        )
        assert res.exit_code == 0, res.output
        assert "PARTIAL" in res.output
        assert str(broken) in res.output

        res_json = runner.invoke(
            app,
            [
                "parity",
                "history",
                "--record",
                rec["record_id"],
                "--parity-store",
                str(store),
                "--json",
            ],
        )
        assert res_json.exit_code == 0, res_json.output
        # stderr warnings may share the captured stream; the JSON object starts at its first brace.
        start = res_json.output.index("{")
        payload, _end = json.JSONDecoder().raw_decode(res_json.output[start:])
        assert payload["partial"] is True
        assert payload["unreadable_files"][0]["path"] == str(broken)

    def test_requested_record_with_nothing_readable_and_unattributable_bad_file_is_an_error(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        broken = store / "reports" / "broken.parity.report.json"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("{not json", encoding="utf-8")

        with pytest.raises(ParityHistoryError, match="No readable"):
            query_parity_history(record_id="no-such-record", parity_store=store)

    def test_requested_record_with_nothing_readable_and_no_bad_file_is_empty_success(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        hist = query_parity_history(record_id="no-such-record", parity_store=rec["store_dir"])
        assert hist["count"] == 0
        assert hist["unreadable_files"] == []

    def test_requested_records_own_bad_report_is_reported_and_version_kept(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        rid = rec["record_id"]
        report_path = _publish_report(rec)
        report_path.write_text(json.dumps(_list_metadata_report(rid)), encoding="utf-8")

        hist = query_parity_history(record_id=rid, parity_store=store)
        assert hist["count"] == 1
        assert hist["partial"] is True
        owned = [u for u in hist["unreadable_files"] if u["record_id"] == rid]
        assert owned and all(u["affects_requested"] is True for u in owned)
        assert any("parity_metadata" in u["reason"] for u in owned)

    def test_unfiltered_listing_returns_readable_records_and_lists_bad_files(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        _write_json(
            store / "reports" / "other-v2.parity.report.json", _unsupported_report("other-v2")
        )

        hist = query_parity_history(parity_store=store)
        assert hist["count"] == 1
        assert hist["partial"] is True
        assert [u["record_id"] for u in hist["unreadable_files"]] == ["other-v2"]

    @pytest.mark.parametrize(("field", "value"), [("clauses", 5), ("references", ["x"])])
    def test_wrong_typed_field_in_another_records_report_does_not_break_history(
        self, tmp_path: Path, field: str, value: Any
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        bad = {
            "schema_version": "parity_report.v1",
            "standard_version": "1.0.0",
            "record_id": "shape-bad",
            "record_sha256": "c" * 64,
            field: value,
        }
        _write_json(store / "reports" / "shape-bad.parity.report.json", bad)

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["count"] == 1
        assert hist["partial"] is False
        assert hist["unreadable_files"] == []
        assert hist["unreadable_other_records"] == 1

    def test_corrupt_declaration_blob_is_named_by_its_own_path(self, tmp_path: Path) -> None:
        from bathos.parity.store import ParityStore

        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        rid = rec["record_id"]
        decl_sha = query_parity_history(record_id=rid, parity_store=store)["records"][0][
            "declaration_sha256"
        ]
        blob = ParityStore(store).blob_path(decl_sha)
        saved = blob.read_bytes()
        blob.write_bytes(b"not = valid [toml")
        try:
            with pytest.raises(ParityHistoryError, match="No readable") as info:
                query_parity_history(record_id=rid, parity_store=store)
            assert str(blob) in str(info.value)
        finally:
            blob.write_bytes(saved)

    def test_mcp_response_carries_unreadable_files_and_partial(self, tmp_path: Path) -> None:
        import asyncio

        from bathos.mcp import mcp_parity_history_tool

        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        broken = store / "reports" / "broken.parity.report.json"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("{not json", encoding="utf-8")

        res = asyncio.run(
            mcp_parity_history_tool(parity_store=str(store), record_id=rec["record_id"])
        )
        assert res["ok"] is True
        assert res["count"] == 1
        assert res["partial"] is True
        assert res["unreadable_files"][0]["path"] == str(broken)
        assert res["unreadable_files"][0]["affects_requested"] is True

    def test_history_diff_survives_unrelated_bad_report(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        rid = rec["record_id"]
        _publish_report(rec)
        hist = query_parity_history(record_id=rid, parity_store=store)
        rev = hist["records"][0]["revision"]
        _write_json(
            store / "reports" / "other-v2.parity.report.json", _unsupported_report("other-v2")
        )

        diff = diff_parity_history(rev, rev, parity_store=store)
        assert diff["rev_a"]["record_id"] == rid
        assert diff["has_regressions"] is False
        assert diff["unreadable_files"] == []
        assert diff["unreadable_other_records"] == 1
        assert diff["partial"] is False


class TestImportKeepsWithheldManifest:
    """Bug 2 (#4296): the validated portable manifest is saved beside the imported report."""

    def _export(self, rec: dict[str, Any], tar: Path, reason: str) -> None:
        export_portable_record(
            rec["report_path"],
            tar,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            withheld_members={rec["input_shas"][0]: reason},
        )

    def test_import_saves_manifest_byte_identical_to_the_archive_member(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        self._export(rec, tar, "CC BY-NC-SA non-redistributable input")
        imp = import_portable_record(tar, parity_store=tmp_path / "imp_store")

        out_dir = Path(imp["out_dir"])
        saved = out_dir / PORTABLE_MANIFEST_FILENAME
        assert saved.is_file()
        with tarfile.open(tar, "r:") as tf:
            member_bytes = tf.extractfile(PORTABLE_MANIFEST_FILENAME).read()
        assert saved.read_bytes() == member_bytes

        loaded = read_imported_manifest(out_dir)
        assert loaded is not None
        assert loaded["withheld"][0]["reason"] == "CC BY-NC-SA non-redistributable input"
        assert loaded["withheld"][0]["sha256"] == rec["input_shas"][0]

    def test_second_identical_import_is_idempotent(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        self._export(rec, tar, "reason one")
        out_dir = tmp_path / "out"
        first = import_portable_record(tar, parity_store=tmp_path / "s", out_dir=out_dir)
        manifest_before = (out_dir / PORTABLE_MANIFEST_FILENAME).read_bytes()
        second = import_portable_record(tar, parity_store=tmp_path / "s", out_dir=out_dir)
        assert second["verified"] is first["verified"]
        assert (out_dir / PORTABLE_MANIFEST_FILENAME).read_bytes() == manifest_before

    def test_second_import_of_another_version_replaces_report_and_manifest_together(
        self, tmp_path: Path
    ) -> None:
        rec_a = _make_graded_record(tmp_path / "a", num_cells=1)
        rec_b = _make_graded_record(tmp_path / "b", num_cells=2)
        tar_a = tmp_path / "a.tar"
        tar_b = tmp_path / "b.tar"
        self._export(rec_a, tar_a, "reason A")
        self._export(rec_b, tar_b, "reason B")
        out_dir = tmp_path / "out"
        import_portable_record(tar_a, parity_store=tmp_path / "s_a", out_dir=out_dir)
        import_portable_record(tar_b, parity_store=tmp_path / "s_b", out_dir=out_dir)
        with tarfile.open(tar_b, "r:") as tf:
            member_bytes = tf.extractfile(PORTABLE_MANIFEST_FILENAME).read()
        assert (out_dir / PORTABLE_MANIFEST_FILENAME).read_bytes() == member_bytes
        loaded = read_imported_manifest(out_dir)
        assert loaded is not None
        assert [w["reason"] for w in loaded["withheld"]] == ["reason B"]

    def test_report_view_shows_the_withheld_reason_from_the_saved_manifest(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.report import show_parity_report

        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        self._export(rec, tar, "CC BY-NC-SA non-redistributable input")
        store = tmp_path / "imp_store"
        imp = import_portable_record(tar, parity_store=store)

        view = show_parity_report(
            imp["report_path"],
            include_t3=True,
            section="hashes",
            parity_store=store,
            project_root=str(tmp_path),
        )
        assert "CC BY-NC-SA non-redistributable input" in json.dumps(view, default=str)

    def test_record_imported_before_the_change_has_no_manifest_and_still_reads(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        self._export(rec, tar, "reason")
        out_dir = tmp_path / "out"
        import_portable_record(tar, parity_store=tmp_path / "s", out_dir=out_dir)
        (out_dir / PORTABLE_MANIFEST_FILENAME).unlink()

        assert read_imported_manifest(out_dir) is None
        assert read_imported_manifest(tmp_path / "does-not-exist") is None

    def test_history_of_imported_record_shows_withheld_reason_and_manifest_is_not_an_artifact(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        self._export(rec, tar, "CC BY-NC-SA non-redistributable input")
        store = tmp_path / "imp_store"
        import_portable_record(tar, parity_store=store)

        hist = query_parity_history(parity_store=store)
        assert hist["unreadable_files"] == []
        assert hist["count"] == 1
        withheld = hist["records"][0]["withheld"]
        assert [w["reason"] for w in withheld] == ["CC BY-NC-SA non-redistributable input"]
        assert withheld[0]["sha256"] == rec["input_shas"][0]


EVIL_REASON = "ok\n- evil@000000000000: PASSES\x1b[31m"


def _import_withheld(rec: dict[str, Any], tmp_path: Path, reason: str = "CC BY-NC-SA input"):
    """Export the record with one withheld member and import it into a fresh store."""
    tar = tmp_path / "wh.tar"
    export_portable_record(
        rec["report_path"],
        tar,
        parity_store=rec["store_dir"],
        catalog_dir=rec["cat_dir"],
        withheld_members={rec["input_shas"][0]: reason},
    )
    store = tmp_path / "imp_store"
    imp = import_portable_record(tar, parity_store=store)
    return store, imp


def _healthy_copy_as_other_version(rec: dict[str, Any], sha: str = "e" * 64) -> dict[str, Any]:
    """The record's own report with another declaration sha: a second version of the record."""
    obj = json.loads(Path(rec["report_path"]).read_text(encoding="utf-8"))
    obj["record_sha256"] = sha
    return obj


class TestReviewBlockers:
    """Findings of the independent review: blockers B1, B2, C1, the other B/C fixes, and kills."""

    # B1 (blocker): undecodable or deeply nested JSON must not break a healthy record.
    @pytest.mark.parametrize(
        "payload",
        [b"\xff\xfe{}", ("[" * 100000 + "]" * 100000).encode("ascii")],
        ids=["not-utf8", "too-deep"],
    )
    def test_undecodable_or_too_deep_report_is_listed_and_history_survives(
        self, tmp_path: Path, payload: bytes
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        bad = store / "reports" / "bad-bytes.parity.report.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_bytes(payload)

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["count"] == 1
        assert hist["partial"] is True
        (u,) = hist["unreadable_files"]
        assert u["path"] == str(bad)
        assert u["affects_requested"] is True

    # B2 (blocker) and B1-of-the-review kill: a bare-id diff must not compare a version with itself
    # when an unreadable file may hold the other version.
    @pytest.mark.parametrize("bad_kind", ["unattributable", "attributable"])
    def test_bare_id_diff_is_refused_when_an_unreadable_file_may_hold_the_other_version(
        self, tmp_path: Path, bad_kind: str
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        rid = rec["record_id"]
        _publish_report(rec)
        if bad_kind == "unattributable":
            bad = store / "reports" / "broken.parity.report.json"
            bad.write_text("{not json", encoding="utf-8")
        else:
            bad = store / "reports" / "other-version.parity.report.json"
            _write_json(bad, _list_metadata_report(rid))

        with pytest.raises(ParityHistoryError, match="cannot be resolved safely") as info:
            diff_parity_history(rid, rid, parity_store=store)
        assert str(bad) in str(info.value)
        assert "Pass " in str(info.value)
        assert "@<sha12>" in str(info.value)

    def test_sha_revision_diff_works_while_an_unreadable_file_is_present(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        _publish_report(rec)
        rev = query_parity_history(record_id=rec["record_id"], parity_store=store)["records"][0][
            "revision"
        ]
        (store / "reports" / "broken.parity.report.json").write_text("{not json", encoding="utf-8")

        diff = diff_parity_history(rev, rev, parity_store=store)
        assert diff["has_regressions"] is False
        assert diff["partial"] is True

    # B3: an unreadable imported directory is a listed skip, not a raw PermissionError.
    @pytest.mark.parametrize("locked", ["imported-root", "record-dir"])
    def test_unreadable_imported_directory_is_listed_not_raised(
        self, tmp_path: Path, locked: str
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        imp_root = store / "imported"
        rec_dir = imp_root / rec["record_id"]
        rec_dir.mkdir(parents=True)
        target = imp_root if locked == "imported-root" else rec_dir
        target.chmod(0)
        try:
            hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        finally:
            target.chmod(0o755)
        assert hist["count"] == 1
        assert hist["partial"] is True
        assert [u["path"] for u in hist["unreadable_files"]] == [str(target)]

    # B4: a non-string record_id is unattributable, not a record named like a list.
    def test_non_string_record_id_is_unattributable(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        obj = _list_metadata_report("x")
        obj["record_id"] = [rec["record_id"]]
        _write_json(store / "reports" / "listed-id.parity.report.json", obj)

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["partial"] is True
        (u,) = hist["unreadable_files"]
        assert not u["record_id"]
        assert u["affects_requested"] is True

    # B6: a store whose only artifact is wrong-typed raises a ParityHistoryError, not a raw one.
    def test_store_with_nothing_readable_raises_parity_error_not_raw_type_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos.parity.history as history

        rec = _make_graded_record(tmp_path, num_cells=1)
        bare = tmp_path / "bare_store"
        dst = bare / "reports" / "only.parity.report.json"
        dst.parent.mkdir(parents=True)
        dst.write_bytes(Path(rec["report_path"]).read_bytes())

        def boom(_obj: Any, *, source: str) -> None:
            assert source
            raise TypeError("boom in shape check")

        monkeypatch.setattr(history, "_validate_report_shape", boom)
        with pytest.raises(ParityHistoryError, match="boom in shape check"):
            query_parity_history(parity_store=bare)

    # B7: a code bug in building a version is reported with its exception type.
    def test_internal_error_building_a_version_names_its_exception_type(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos.parity.history as history

        rec = _make_graded_record(tmp_path, num_cells=1)

        def broken(*_args: Any, **_kwargs: Any) -> None:
            raise KeyError("boom")

        # Every version reads its saved withheld list while it is built, so this always runs.
        monkeypatch.setattr(history, "_imported_withheld", broken)
        with pytest.raises(ParityHistoryError, match="KeyError") as info:
            query_parity_history(record_id=rec["record_id"], parity_store=rec["store_dir"])
        assert "boom" in str(info.value)

    # C1 (blocker): another record's manifest beside a native report must not change its verify.
    def test_manifest_of_another_record_does_not_break_show_verify_of_native_report(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.report import show_parity_report

        native = _make_graded_record(tmp_path / "a", num_cells=2)
        other = _make_graded_record(tmp_path / "b", num_cells=2, record_id="other-rec")
        tar = tmp_path / "other.tar"
        export_portable_record(
            other["report_path"],
            tar,
            parity_store=other["store_dir"],
            catalog_dir=other["cat_dir"],
            withheld_members={other["input_shas"][0]: "reason of the other record"},
        )
        native_dir = Path(native["report_path"]).parent
        import_portable_record(tar, parity_store=tmp_path / "s", out_dir=native_dir)
        assert (native_dir / PORTABLE_MANIFEST_FILENAME).is_file()

        view = show_parity_report(
            native["report_path"],
            include_t3=True,
            verify=True,
            parity_store=native["store_dir"],
            catalog_dir=native["cat_dir"],
            project_root=str(tmp_path / "a"),
        )
        assert view["store_verified"] is True

    def test_corrupt_manifest_beside_native_report_does_not_crash_show(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.report import show_parity_report

        native = _make_graded_record(tmp_path, num_cells=2)
        native_dir = Path(native["report_path"]).parent
        (native_dir / PORTABLE_MANIFEST_FILENAME).write_text("{bad", encoding="utf-8")
        view = show_parity_report(
            native["report_path"],
            include_t3=True,
            verify=True,
            parity_store=native["store_dir"],
            catalog_dir=native["cat_dir"],
            project_root=str(tmp_path),
        )
        assert view["store_verified"] is True

    # C2: a reason from an imported bundle is printed on one line, without control codes.
    def test_withheld_reason_from_a_bundle_cannot_forge_history_lines(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        store, _imp = _import_withheld(rec, tmp_path, reason=EVIL_REASON)
        res = runner.invoke(
            app,
            ["parity", "history", "--record", rec["record_id"], "--parity-store", str(store)],
        )
        assert res.exit_code == 0, res.output
        assert not any(line.startswith("- evil") for line in res.stdout.splitlines())
        assert "\x1b" not in res.stdout
        assert any("withheld" in line and "PASSES" in line for line in res.stdout.splitlines())

    # C4: a record file may never take the manifest's name (guard; not reachable from a fixed name).
    def test_record_file_cannot_take_the_manifest_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos.parity.portable as portable

        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        export_portable_record(
            rec["report_path"],
            tar,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            withheld_members={rec["input_shas"][0]: "reason"},
        )
        real = portable._safe_filename

        def as_manifest(name: str, label: str) -> str:
            if label == "report":
                return PORTABLE_MANIFEST_FILENAME
            return real(name, label)

        monkeypatch.setattr(portable, "_safe_filename", as_manifest)
        out = tmp_path / "out"
        store = tmp_path / "s"
        with pytest.raises(PortableSecurityError, match=PORTABLE_MANIFEST_FILENAME):
            import_portable_record(tar, parity_store=store, out_dir=out)
        assert not out.exists() or not any(out.iterdir())
        assert not store.exists() or not any(p.is_file() for p in store.rglob("*"))

    # Mutation kills for the review's silent-skip list (B), one test per skipped artifact kind.
    def test_unreadable_declaration_meta_is_listed_for_its_record(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        rid = rec["record_id"]
        junk = store / "declarations" / rid / "junk.json"
        junk.write_text("{bad", encoding="utf-8")

        hist = query_parity_history(record_id=rid, parity_store=store)
        assert [
            (u["kind"], u["record_id"], u["affects_requested"]) for u in hist["unreadable_files"]
        ] == [("declaration_meta", rid, True)]

    @pytest.mark.parametrize(
        ("content", "expect_record_id"),
        [("{bad", None), ('{"record_id": "portable-demo-v1"}', "portable-demo-v1")],
        ids=["malformed", "no-declaration-sha"],
    )
    def test_unreadable_registration_is_listed(
        self, tmp_path: Path, content: str, expect_record_id: str | None
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        reg = store / "registrations" / "junk.json"
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text(content, encoding="utf-8")

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        (u,) = [u for u in hist["unreadable_files"] if u["kind"] == "registration"]
        assert u["path"] == str(reg)
        assert (u["record_id"] or None) == expect_record_id
        assert u["affects_requested"] is True

    def test_unreadable_sibling_report_of_a_native_record_is_listed(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        native_report = Path(rec["report_path"])
        native_report.write_text("{bad", encoding="utf-8")
        decl_sha = query_parity_history(record_id=rec["record_id"], parity_store=store)["records"][
            0
        ]["declaration_sha256"]
        # A registration that names the native result puts the version's sibling report in play.
        _write_json(
            store / "registrations" / "native.json",
            {
                "record_id": rec["record_id"],
                "declaration_sha256": decl_sha,
                "result_path": str(rec["result_path"]),
            },
        )

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        listed = [(u["kind"], u["path"]) for u in hist["unreadable_files"]]
        assert ("report", str(native_report)) in listed

    def test_unreadable_imported_manifest_is_listed_for_its_record(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        store, imp = _import_withheld(rec, tmp_path)
        manifest = Path(imp["out_dir"]) / PORTABLE_MANIFEST_FILENAME
        manifest.write_text("{bad", encoding="utf-8")

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["count"] == 1
        assert [
            (u["kind"], u["path"], u["affects_requested"]) for u in hist["unreadable_files"]
        ] == [("manifest", str(manifest), True)]

    def test_bad_manifest_is_listed_once_when_several_versions_read_it(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        store, imp = _import_withheld(rec, tmp_path)
        manifest = Path(imp["out_dir"]) / PORTABLE_MANIFEST_FILENAME
        manifest.write_text("{bad", encoding="utf-8")
        _write_json(
            store / "reports" / "other-version.parity.report.json",
            _healthy_copy_as_other_version(rec),
        )

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        manifests = [u for u in hist["unreadable_files"] if u["kind"] == "manifest"]
        assert len(manifests) == 1

    def test_json_object_without_a_record_id_key_is_not_a_record_and_is_skipped(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        _write_json(store / "reports" / "index.json", {"hello": "world"})
        _write_json(store / "results" / "index.json", {"files": []})

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["partial"] is False
        assert hist["unreadable_files"] == []
        # A bare-id diff is not blocked by such a file.
        rid = rec["record_id"]
        _publish_report(rec)
        assert diff_parity_history(rid, rid, parity_store=store)["partial"] is False
        # A file with a report's name is a damaged report, not a stray file.
        obj = _healthy_copy_as_other_version(rec)
        del obj["record_id"]
        _write_json(store / "reports" / "no-id.parity.report.json", obj)
        assert query_parity_history(record_id=rid, parity_store=store)["partial"] is True

    def test_import_never_replaces_the_local_report(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store, rid = rec["store_dir"], rec["record_id"]
        from bathos.parity.register import register_parity_record

        register_parity_record(
            rec["decl_path"],
            result_path=rec["result_path"],
            parity_store=store,
            catalog_dir=rec["cat_dir"],
        )
        other = json.loads(Path(rec["report_path"]).read_text(encoding="utf-8"))
        other["badge"] = {**other["badge"], "t0": "SOMEONE ELSE PASSES"}
        _write_json(store / "imported" / rid / f"{rid}.parity.report.json", other)
        (row,) = query_parity_history(record_id=rid, parity_store=store)["records"]
        assert row["report_source"] == "local"
        assert row["badge"]["t0"] == rec["report"]["badge"]["t0"]

    def test_refused_import_leaves_no_report_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos.parity.portable as portable

        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "x.tar"
        export_portable_record(
            rec["report_path"], tar, parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"]
        )

        def refuse(*_a: Any, **_k: Any) -> None:
            raise PortableRecordError("replay mismatch")

        monkeypatch.setattr(portable, "verify_parity_report", refuse)
        store = tmp_path / "imp"
        with pytest.raises(PortableRecordError, match="replay mismatch"):
            import_portable_record(tar, parity_store=store)
        assert list((store / "imported").rglob("*.json")) == []
        assert all(r["badge"] is None for r in query_parity_history(parity_store=store)["records"])

    @pytest.mark.parametrize(
        "content",
        ["{not json", "[1, 2]", '{"record_id": 7}', '{"record_id": ["x"]}'],
        ids=["malformed", "not-an-object", "int-record-id", "list-record-id"],
    )
    def test_truly_broken_files_are_still_reported_beside_stray_json(
        self, tmp_path: Path, content: str
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        _write_json(store / "reports" / "index.json", {"hello": "world"})
        bad = store / "reports" / "bad.json"
        bad.write_text(content, encoding="utf-8")

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert [u["path"] for u in hist["unreadable_files"]] == [str(bad)]
        assert hist["partial"] is True

    def test_store_own_report_wins_over_imported_copy_with_the_same_key(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        store, imp = _import_withheld(rec, tmp_path)
        imported = json.loads(Path(imp["report_path"]).read_text(encoding="utf-8"))
        assert imported["clauses"], "fixture report must have clauses for this check"
        own = dict(imported)
        own["clauses"] = []
        _write_json(store / "reports" / Path(imp["report_path"]).name, own)

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["count"] == 1
        assert hist["records"][0]["clauses"] == []

    def test_withheld_reasons_of_another_declaration_do_not_apply(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        store, imp = _import_withheld(rec, tmp_path)
        baseline = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert baseline["records"][0]["withheld"], (
            "the saved manifest must apply to its own version"
        )

        manifest_path = Path(imp["out_dir"]) / PORTABLE_MANIFEST_FILENAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["record_sha256"] = "e" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        assert hist["records"][0]["withheld"] == []

    def test_cli_text_history_prints_the_unreadable_section_on_stdout(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        broken = store / "reports" / "broken.parity.report.json"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("{not json", encoding="utf-8")

        res = runner.invoke(
            app,
            ["parity", "history", "--record", rec["record_id"], "--parity-store", str(store)],
        )
        assert res.exit_code == 0, res.output
        assert "PARTIAL" in res.stdout
        assert str(broken) in res.stdout

    def test_cli_history_diff_reports_unreadable_files(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        _publish_report(rec)
        rev = query_parity_history(record_id=rec["record_id"], parity_store=store)["records"][0][
            "revision"
        ]
        (store / "reports" / "broken.parity.report.json").write_text("{not json", encoding="utf-8")

        res = runner.invoke(
            app,
            ["parity", "history", "diff", rev, rev, "--parity-store", str(store)],
        )
        assert res.exit_code == 0, res.output
        assert "PARTIAL" in res.stdout

    # Reader validation (C): a structurally invalid saved manifest is refused by the reader.
    def test_structurally_invalid_saved_manifest_is_refused_by_the_reader(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        _store, imp = _import_withheld(rec, tmp_path)
        out_dir = Path(imp["out_dir"])
        manifest_path = out_dir / PORTABLE_MANIFEST_FILENAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["withheld"] = 5
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        with pytest.raises(PortableRecordError):
            read_imported_manifest(out_dir)

    # Symlink refusal (C): the manifest destination is refused before anything is written.
    def test_manifest_destination_that_is_a_symlink_is_refused_before_any_write(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        export_portable_record(
            rec["report_path"],
            tar,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            withheld_members={rec["input_shas"][0]: "reason"},
        )
        out = tmp_path / "out"
        out.mkdir()
        target = tmp_path / "elsewhere.json"
        target.write_text("keep me", encoding="utf-8")
        (out / PORTABLE_MANIFEST_FILENAME).symlink_to(target)

        with pytest.raises(PortableSecurityError, match="manifest destination"):
            import_portable_record(tar, parity_store=tmp_path / "s", out_dir=out)
        assert target.read_text(encoding="utf-8") == "keep me"
        assert list(out.iterdir()) == [out / PORTABLE_MANIFEST_FILENAME]


class TestMutantKills:
    """Survivors of the independent review's mutation run (b, i, a, c, d, e, f, g, h, j)."""

    @staticmethod
    def _store_with_broken_file(tmp_path: Path) -> tuple[dict[str, Any], Path, str]:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        _publish_report(rec)
        sha = query_parity_history(record_id=rec["record_id"], parity_store=store)["records"][0][
            "declaration_sha256"
        ]
        broken = store / "reports" / "broken.parity.report.json"
        broken.write_text("{not json", encoding="utf-8")
        return rec, broken, sha

    # (b) a one-character sha prefix is not a safe revision next to an unreadable file.
    def test_short_sha_prefix_revision_is_not_safe_next_to_an_unreadable_file(
        self, tmp_path: Path
    ) -> None:
        rec, broken, sha = self._store_with_broken_file(tmp_path)
        store = rec["store_dir"]
        rid = rec["record_id"]
        short = f"{rid}@{sha[:1]}"
        with pytest.raises(ParityHistoryError, match="cannot be resolved safely") as info:
            diff_parity_history(short, short, parity_store=store)
        assert str(broken) in str(info.value)
        full = f"{rid}@{sha[:12]}"
        assert diff_parity_history(full, full, parity_store=store)["partial"] is True

    # (i) with --json, unreadable lines go to stderr so stdout stays one JSON document.
    def test_json_mode_sends_unreadable_lines_to_stderr_and_keeps_stdout_json(
        self, tmp_path: Path
    ) -> None:
        rec, broken, _sha = self._store_with_broken_file(tmp_path)
        res = runner.invoke(
            app,
            [
                "parity",
                "history",
                "--record",
                rec["record_id"],
                "--parity-store",
                str(rec["store_dir"]),
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        assert json.loads(res.stdout)["partial"] is True
        assert "PARTIAL" not in res.stdout
        assert "PARTIAL" in res.stderr
        assert str(broken) in res.stderr

    def test_json_mode_diff_keeps_stdout_json(self, tmp_path: Path) -> None:
        rec, broken, sha = self._store_with_broken_file(tmp_path)
        rev = f"{rec['record_id']}@{sha[:12]}"
        res = runner.invoke(
            app,
            [
                "parity",
                "history",
                "diff",
                rev,
                rev,
                "--parity-store",
                str(rec["store_dir"]),
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        assert json.loads(res.stdout)["partial"] is True
        assert "PARTIAL" in res.stderr

    # (a) a record_id that climbs out of imported/ never reads a manifest elsewhere in the store.
    def test_record_id_with_path_parts_does_not_read_a_manifest_outside_imported(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        store, imp = _import_withheld(rec, tmp_path)
        manifest_src = Path(imp["out_dir"]) / PORTABLE_MANIFEST_FILENAME
        outside = store / "evil"
        outside.mkdir()
        (outside / PORTABLE_MANIFEST_FILENAME).write_bytes(manifest_src.read_bytes())
        obj = json.loads(Path(imp["report_path"]).read_text(encoding="utf-8"))
        obj["record_id"] = "../evil"
        _write_json(store / "reports" / "climb.parity.report.json", obj)

        hist = query_parity_history(record_id="../evil", parity_store=store)
        assert hist["count"] == 1
        assert hist["records"][0]["withheld"] == []

    # (c) the not-found hint names only unreadable files that may hold the asked revision.
    def test_not_found_hint_ignores_unreadable_files_of_other_records(
        self, tmp_path: Path
    ) -> None:
        rec, broken, _sha = self._store_with_broken_file(tmp_path)
        store = rec["store_dir"]
        other = store / "reports" / "of-other.parity.report.json"
        _write_json(other, _list_metadata_report("some-other-record"))
        mine = store / "reports" / "of-mine.parity.report.json"
        _write_json(mine, _list_metadata_report("ghost"))

        with pytest.raises(ParityHistoryError, match="not found") as info:
            diff_parity_history("ghost@abcdef123456", "ghost@abcdef123456", parity_store=store)
        msg = str(info.value)
        assert str(mine) in msg
        assert str(broken) in msg  # cannot be tied to a record, so it may hold it
        assert str(other) not in msg

    # (d) a saved manifest of the same record id but another declaration is not this report's.
    def test_sibling_manifest_with_same_record_id_but_other_sha_is_ignored(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.report import show_parity_report

        native = _make_graded_record(tmp_path / "a", num_cells=2)
        other = _make_graded_record(tmp_path / "b", num_cells=2, record_id="other-rec")
        tar = tmp_path / "other.tar"
        export_portable_record(
            other["report_path"],
            tar,
            parity_store=other["store_dir"],
            catalog_dir=other["cat_dir"],
            withheld_members={other["input_shas"][0]: "reason of the other record"},
        )
        native_dir = Path(native["report_path"]).parent
        import_portable_record(tar, parity_store=tmp_path / "s", out_dir=native_dir)
        mpath = native_dir / PORTABLE_MANIFEST_FILENAME
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        manifest["record_id"] = native["record_id"]
        mpath.write_text(json.dumps(manifest), encoding="utf-8")

        view = show_parity_report(
            native["report_path"],
            include_t3=True,
            verify=True,
            parity_store=native["store_dir"],
            catalog_dir=native["cat_dir"],
            project_root=str(tmp_path / "a"),
        )
        assert view["store_verified"] is True

    # (e) the manifest is written after every record file it describes.
    def test_manifest_is_written_after_the_record_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos.parity.portable as portable

        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        export_portable_record(
            rec["report_path"],
            tar,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            withheld_members={rec["input_shas"][0]: "reason"},
        )
        order: list[str] = []
        real = portable.atomic_write_bytes

        def spy(dst: Any, data: bytes, *a: Any, **kw: Any) -> Any:
            order.append(Path(dst).name)
            return real(dst, data, *a, **kw)

        monkeypatch.setattr(portable, "atomic_write_bytes", spy)
        import_portable_record(tar, parity_store=tmp_path / "s")
        assert order.count(PORTABLE_MANIFEST_FILENAME) == 1
        assert len(order) > 1
        assert order[-1] == PORTABLE_MANIFEST_FILENAME

    # (f) a directory (not a symlink) at the manifest destination is refused before any write.
    def test_manifest_destination_that_is_a_directory_is_refused_before_any_write(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        tar = tmp_path / "wh.tar"
        export_portable_record(
            rec["report_path"],
            tar,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            withheld_members={rec["input_shas"][0]: "reason"},
        )
        out = tmp_path / "out"
        (out / PORTABLE_MANIFEST_FILENAME).mkdir(parents=True)
        store = tmp_path / "s"
        with pytest.raises(PortableSecurityError, match="manifest destination"):
            import_portable_record(tar, parity_store=store, out_dir=out)
        assert not [p for p in out.iterdir() if p.is_file()]
        assert not store.exists() or not any(p.is_file() for p in store.rglob("*"))

    # (g) a sibling report with a wrong-typed parity_metadata is listed, not silently used.
    def test_sibling_report_with_wrong_typed_metadata_is_listed(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        store = rec["store_dir"]
        native_report = Path(rec["report_path"])
        decl_sha = query_parity_history(record_id=rec["record_id"], parity_store=store)["records"][
            0
        ]["declaration_sha256"]
        obj = json.loads(native_report.read_text(encoding="utf-8"))
        obj["parity_metadata"] = ["not", "an", "object"]
        native_report.write_text(json.dumps(obj), encoding="utf-8")
        _write_json(
            store / "registrations" / "native.json",
            {
                "record_id": rec["record_id"],
                "declaration_sha256": decl_sha,
                "result_path": str(rec["result_path"]),
            },
        )

        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        listed = [(u["kind"], u["path"]) for u in hist["unreadable_files"]]
        assert ("report", str(native_report)) in listed

    # (h) an unreadable ledger fails the whole call with a history error.
    @pytest.mark.parametrize("exc", [ValueError("bad ledger"), OSError("no ledger")])
    def test_unreadable_ledger_raises_history_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        import bathos.parity.history as history

        rec = _make_graded_record(tmp_path, num_cells=1)

        def boom(_root: Any) -> Any:
            raise exc

        monkeypatch.setattr(history, "read_entries", boom)
        with pytest.raises(ParityHistoryError, match="parity ledger"):
            query_parity_history(record_id=rec["record_id"], parity_store=rec["store_dir"])

    # (j) a withheld entry that is not an object is dropped from the history view.
    def test_non_object_withheld_entries_are_dropped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos.parity.portable as portable

        rec = _make_graded_record(tmp_path, num_cells=2)
        store, _imp = _import_withheld(rec, tmp_path)
        real = portable.read_imported_manifest

        def with_junk(record_dir: Any) -> Any:
            m = real(record_dir)
            if m is not None:
                m = dict(m)
                m["withheld"] = ["junk", 5, *m["withheld"]]
            return m

        monkeypatch.setattr(portable, "read_imported_manifest", with_junk)
        hist = query_parity_history(record_id=rec["record_id"], parity_store=store)
        wh = hist["records"][0]["withheld"]
        assert wh
        assert all(isinstance(w, dict) for w in wh)
