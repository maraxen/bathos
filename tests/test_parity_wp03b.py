"""Tests for WP03b (#6949): extended parity declaration schema, [reference_set], D3 verifier-only TOML, and 4-way schema versioning."""

from __future__ import annotations

import copy
import hashlib
import sys
import tomllib
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.catalog import write_run
from bathos.parity.badge import format_reference_qualifier
from bathos.parity.declare import ParityDeclareError, declare_parity_record, load_parsed_declaration
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import ParityGradeError, grade_parity_record
from bathos.parity.ledger import pair_identity_key
from bathos.parity.report import (
    ParityReportVerifyError,
    build_parity_report,
    verify_parity_report,
    verify_report_tier_chain_in_memory,
)
from bathos.parity.schema import (
    SPECIFICATION_KINDS,
    ParityValidationError,
    SchemaVersionError,
    check_schema_version,
    detect_placeholders,
    load_verifier_only_toml,
    register_schema_upgrader,
    resolve_authoritative_reference,
    upgrade_declaration,
    validate_declaration,
    validate_verifier_only_toml,
)
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import install_declare_seed, render_test_declaration
from tests.test_parity_grader_core import _anchored, _cell_id, _workspace

_SHA_A = hashlib.sha256(b"wp03b-seed-a").hexdigest()
_SHA_B = hashlib.sha256(b"wp03b-seed-b").hexdigest()
_SHA_C = hashlib.sha256(b"wp03b-seed-c").hexdigest()
_SHA_D = hashlib.sha256(b"wp03b-seed-d").hexdigest()


def _load_decl_schema() -> dict[str, Any]:
    return load_schema("parity_declaration.v1.json")


def _base_decl() -> dict[str, Any]:
    return tomllib.loads(render_test_declaration("wp03b-demo-v1"))


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


class TestWP03bAllSixBlocksRoundTrip:
    def test_all_six_blocks_valid_and_jsonschema_synced(self) -> None:
        decl = _base_decl()
        decl["reference"] = [
            {
                "id": "orig-paper",
                "role": "specification",
                "kind": "paper",
                "identity": {"sha256": _SHA_A},
                "licence": "CC-BY-4.0",
            },
            dict(decl["reference"][0]),
        ]
        decl["reference_set"] = {
            "authoritative": decl["reference"][1]["id"],
            "authority_judgement": "jdg_7b8c9d0e1f2a3b4c",
        }
        decl["component"] = [
            {
                "id": "model",
                "parent": "",
                "kind": "model",
                "seam": {"adapter": "torch_module", "locator": ""},
                "order": 0,
            },
            {
                "id": "encoder",
                "parent": "model",
                "kind": "module",
                "seam": {"adapter": "torch_module", "locator": "encoder"},
                "order": 1,
            },
        ]
        decl["rng"] = {
            "strategy": "injected_stream",
            "stream_bundle_sha256": _SHA_B,
            "draw_sites": [
                {
                    "id": "dropout_0",
                    "distribution": "bernoulli",
                    "shape": [4, 8],
                    "dtype": "float32",
                }
            ],
            "scheme_mapping": [
                {"reference_site": "ref_drop", "our_site": "dropout_0", "transform": "identity"}
            ],
        }
        decl["check"] = [
            {
                "id": "sup-sym",
                "status": "supplementary",
                "kind": "invariant",
                "impl": "tests/parity/sup_sym.py::check_sym@4f8e2c1a9b7d",
                "targets": ["cell:*", "component:model"],
                "positive_control": {
                    "kind": "reference_self",
                    "impl": "tests/parity/pos.py::pos@4f8e2c1a9b7d",
                },
                "negative_control": {
                    "kind": "mutant",
                    "impl": "tests/parity/mutants.py::break_sym@4f8e2c1a9b7d",
                    "expect": "fail",
                },
                "proposed_by": "jdg_8c9d0e1f2a3b4c5d",
            }
        ]
        decl["provenance"] = {
            "modules": [
                {
                    "module": "my_tool.encoder",
                    "upstream": "https://github.com/example-org/upstream-repo",
                    "relationship": "clean_room",
                    "revision": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f",
                    "licence": "MIT",
                }
            ],
            "spec_sha256": [_SHA_C],
            "spec_author": "spec-author-session",
            "implementer_sessions": ["impl-session-1"],
            "deny_policy_sha256": _SHA_D,
            "level_claimed": "L2-os",
            "verifier_only_toml_sha256": _SHA_A,
            "verifier_only_toml_path": "verifier_only.toml",
        }
        decl["shared_stage"] = [
            {
                "id": "featurize",
                "name": "molecule-to-graph",
                "library": "rdkit",
                "version": "2024.09.1",
                "produces": "atom features, edges, and edge features",
            }
        ]

        assert validate_declaration(decl) == []
        jsonschema.validate(instance=decl, schema=_load_decl_schema())

    def test_specification_kinds_validated(self) -> None:
        assert set(SPECIFICATION_KINDS) == {
            "paper",
            "supplement",
            "documentation",
            "functional_spec",
        }
        for sk in sorted(SPECIFICATION_KINDS):
            decl = _base_decl()
            decl["reference"] = [
                {
                    "id": f"spec-{sk}",
                    "role": "specification",
                    "kind": sk,
                    "identity": {"sha256": _SHA_A},
                    "licence": "CC-BY-4.0",
                },
                dict(decl["reference"][0]),
            ]
            decl["reference_set"] = {
                "authoritative": decl["reference"][1]["id"],
                "authority_judgement": "jdg_7b8c9d0e1f2a3b4c",
            }
            assert validate_declaration(decl) == []

        bad = _base_decl()
        bad["reference"] = [
            {
                "id": "spec-bad",
                "role": "specification",
                "kind": "blog_post",
                "identity": {"sha256": _SHA_A},
                "licence": "CC-BY-4.0",
            },
            dict(bad["reference"][0]),
        ]
        bad["reference_set"] = {
            "authoritative": bad["reference"][1]["id"],
            "authority_judgement": "jdg_7b8c9d0e1f2a3b4c",
        }
        issues = validate_declaration(bad)
        assert any(i.code == "G01_ENUM" and i.path == "reference[0].kind" for i in issues)


class TestWP03bNegativeControls:
    def test_nc_two_sources_without_reference_set_rejected(self) -> None:
        decl = _base_decl()
        ref2 = copy.deepcopy(decl["reference"][0])
        ref2["id"] = "upstream-alt"
        decl["reference"].append(ref2)

        issues = validate_declaration(decl)
        assert any(i.code == "G01_MISSING_SECTION" and i.path == "reference_set" for i in issues)
        with pytest.raises(ValueError, match="reference_set"):
            resolve_authoritative_reference(decl)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=decl, schema=_load_decl_schema())

    @pytest.mark.parametrize("bad_auth", [["ref-a", "ref-b"], True, {"id": "ref-a"}, 1])
    def test_nc_non_scalar_authoritative_rejected(self, bad_auth: Any) -> None:
        decl = _base_decl()
        ref2 = copy.deepcopy(decl["reference"][0])
        ref2["id"] = "ref-b"
        decl["reference"].append(ref2)
        decl["reference_set"] = {
            "authoritative": bad_auth,
            "authority_judgement": "jdg_7b8c9d0e1f2a3b4c",
        }
        issues = validate_declaration(decl)
        assert any(i.code == "G01_TYPE" and i.path == "reference_set.authoritative" for i in issues)

    def test_nc_boolean_authoritative_on_reference_and_duplicate_id_rejected(self) -> None:
        decl = _base_decl()
        decl["reference"][0]["authoritative"] = True
        issues = validate_declaration(decl)
        assert any(
            i.code == "G01_FORBIDDEN_FIELD" and i.path == "reference[0].authoritative"
            for i in issues
        )

        dup = _base_decl()
        ref2 = copy.deepcopy(dup["reference"][0])
        dup["reference"].append(ref2)
        dup["reference_set"] = {
            "authoritative": ref2["id"],
            "authority_judgement": "jdg_7b8c9d0e1f2a3b4c",
        }
        dup_issues = validate_declaration(dup)
        assert any(i.code == "G01_DUPLICATE" and i.path == "reference[1].id" for i in dup_issues)
        with pytest.raises(ValueError, match="duplicate"):
            resolve_authoritative_reference(dup)

    def test_nc_authoritative_cannot_point_to_specification_role(self) -> None:
        decl = _base_decl()
        decl["reference"] = [
            {
                "id": "paper-spec",
                "role": "specification",
                "kind": "paper",
                "identity": {"sha256": _SHA_A},
                "licence": "CC-BY-4.0",
            },
            dict(decl["reference"][0]),
        ]
        decl["reference_set"] = {
            "authoritative": "paper-spec",
            "authority_judgement": "jdg_7b8c9d0e1f2a3b4c",
        }
        issues = validate_declaration(decl)
        assert any(i.code == "G01_INVALID_AUTHORITATIVE_ROLE" for i in issues)

    def test_nc_check_without_positive_control_rejected(self) -> None:
        decl = _base_decl()
        decl["check"] = [
            {
                "id": "sup-1",
                "status": "supplementary",
                "kind": "invariant",
                "impl": "tests/parity/sup.py::fn@4f8e2c1a9b7d",
                "targets": ["cell:*"],
                "negative_control": {
                    "kind": "mutant",
                    "impl": "tests/parity/mutants.py::m@4f8e2c1a9b7d",
                    "expect": "fail",
                },
            }
        ]
        issues = validate_declaration(decl)
        assert any(
            i.code == "G01_MISSING_FIELD" and i.path == "check[0].positive_control" for i in issues
        )
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=decl, schema=_load_decl_schema())

    @pytest.mark.parametrize("missing_field", ["id", "name", "library", "version", "produces"])
    def test_nc_shared_stage_missing_required_field_rejected(self, missing_field: str) -> None:
        decl = _base_decl()
        stage = {
            "id": "featurize",
            "name": "molecule-to-graph",
            "library": "rdkit",
            "version": "2024.09.1",
            "produces": "atom features and edges",
        }
        del stage[missing_field]
        decl["shared_stage"] = [stage]
        issues = validate_declaration(decl)
        assert any(f"shared_stage[0].{missing_field}" == i.path for i in issues)

    def test_nc_shared_stage_duplicate_id_rejected(self) -> None:
        decl = _base_decl()
        stage = {
            "id": "featurize",
            "name": "molecule-to-graph",
            "library": "rdkit",
            "version": "2024.09.1",
            "produces": "atom features and edges",
        }
        decl["shared_stage"] = [stage, dict(stage, name="second-stage")]
        issues = validate_declaration(decl)
        assert any(i.code == "G01_DUPLICATE" and i.path == "shared_stage[1].id" for i in issues)

    def test_nc_component_cycle_and_empty_rng_rejected(self) -> None:
        decl = _base_decl()
        decl["component"] = [
            {
                "id": "a",
                "parent": "b",
                "kind": "module",
                "seam": {"adapter": "torch_module", "locator": "a"},
            },
            {
                "id": "b",
                "parent": "a",
                "kind": "module",
                "seam": {"adapter": "torch_module", "locator": "b"},
            },
        ]
        decl["rng"] = {}
        issues = validate_declaration(decl)
        codes = {i.code for i in issues}
        assert "G01_MISSING_ROOT" in codes
        assert "G01_COMPONENT_CYCLE" in codes
        assert any(i.path == "rng.strategy" and i.code == "G01_MISSING_FIELD" for i in issues)


class TestWP03bD3VerifierOnlyToml:
    def test_nc_d3_inline_verifier_fields_forbidden_and_sha256_validated(
        self, tmp_path: Path
    ) -> None:
        # 1. Inline verifier_sessions / live_reference / clean_room reference_seam refused in declaration
        decl = _base_decl()
        decl["component"] = [
            {
                "id": "model",
                "parent": "",
                "kind": "model",
                "seam": {"adapter": "torch_module", "locator": ""},
                "reference_seam": {"adapter": "torch_module", "locator": "upstream.root"},
            }
        ]
        decl["provenance"] = {
            "modules": [
                {
                    "module": "my_tool.model",
                    "upstream": "https://github.com/example-org/upstream",
                    "relationship": "clean_room",
                    "revision": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f",
                    "licence": "MIT",
                }
            ],
            "spec_sha256": [_SHA_C],
            "spec_author": "spec-author-1",
            "implementer_sessions": ["impl-1"],
            "deny_policy_sha256": _SHA_D,
            "level_claimed": "L2-os",
            "verifier_only_toml_sha256": _SHA_A,
            "verifier_sessions": ["ver-1"],
            "live_reference": {"entrypoint": "upstream:run"},
        }
        issues = validate_declaration(decl)
        paths = {i.path for i in issues}
        assert "provenance.verifier_sessions" in paths
        assert "provenance.live_reference" in paths
        assert "component[0].reference_seam" in paths

        # Non-clean-room declaration MAY carry component.reference_seam
        non_cr = _base_decl()
        non_cr["component"] = [
            {
                "id": "model",
                "parent": "",
                "kind": "model",
                "seam": {"adapter": "torch_module", "locator": ""},
                "reference_seam": {"adapter": "torch_module", "locator": "upstream.root"},
            }
        ]
        assert validate_declaration(non_cr) == []

        # 2. Separate verifier-only TOML validated by SHA-256 and actor disjointness
        verifier_toml = tmp_path / "verifier_only.toml"
        v_text = (
            'verifier_sessions = ["verifier-session-1"]\n'
            "\n"
            "[live_reference]\n"
            'entrypoint = "upstream_pkg.model:score"\n'
            "\n"
            "[reference_seam.model]\n"
            'adapter = "torch_module"\n'
            'locator = "features.root"\n'
        )
        verifier_toml.write_text(v_text, encoding="utf-8")
        v_sha = hashlib.sha256(v_text.encode("utf-8")).hexdigest()

        loaded = load_verifier_only_toml(
            verifier_toml,
            expected_sha256=v_sha,
            implementer_sessions=["impl-1"],
            spec_author="spec-author-1",
            component_ids={"model"},
        )
        assert loaded["verifier_sessions"] == ["verifier-session-1"]

        # Tampered verifier-only TOML rejected by sha256
        verifier_toml.write_text(v_text + "\n# tampered\n", encoding="utf-8")
        with pytest.raises(ParityValidationError) as exc_tamper:
            load_verifier_only_toml(
                verifier_toml,
                expected_sha256=v_sha,
                implementer_sessions=["impl-1"],
                spec_author="spec-author-1",
                component_ids={"model"},
            )
        assert any(i.code == "G01_SHA256_MISMATCH" for i in exc_tamper.value.issues)

        # Overlapping verifier_sessions with implementer_sessions rejected
        overlap_issues = validate_verifier_only_toml(
            {"verifier_sessions": ["impl-1"]},
            implementer_sessions=["impl-1"],
            spec_author="spec-author-1",
        )
        assert any(i.code == "G01_CLEANROOM_ACTOR_CONFLICT" for i in overlap_issues)


class TestWP03bSchemaVersioning:
    def test_four_way_check_schema_version_and_upgrader(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity import schema as schema_mod

        monkeypatch.setattr(schema_mod, "_SCHEMA_UPGRADERS", {})
        r_compat = check_schema_version("1.0.0", own_version="1.0.0")
        assert r_compat.status == "compatible"
        assert r_compat.can_read and r_compat.can_grade and r_compat.warning is None

        r_minor = check_schema_version("1.2.0", own_version="1.0.0")
        assert r_minor.status == "newer_minor_warning"
        assert r_minor.can_read is True and r_minor.can_grade is False
        assert r_minor.warning is not None

        r_older = check_schema_version("0.5.0", own_version="1.0.0")
        assert r_older.status == "older_major_upgrade_needed"
        assert r_older.can_read is True
        assert r_older.label == "upgrade-needed"

        r_newer = check_schema_version("2.0.0", own_version="1.0.0")
        assert r_newer.status == "unknown_newer_major"
        assert r_newer.can_read is False and r_newer.can_grade is False

        with pytest.raises(SchemaVersionError):
            check_schema_version("1.0", own_version="1.0.0")

        # Registered upgrader transforms older major (using unused major 99 -> 100 boundary test)
        register_schema_upgrader(
            0, lambda d: {**d, "parity": {**d["parity"], "schema_version": "1.0.0"}}
        )
        old_decl = _base_decl()
        old_decl["parity"]["schema_version"] = "0.1.0"
        upgraded, res = upgrade_declaration(old_decl, own_version="1.0.0")
        assert res.label == "upgrade-needed"
        assert upgraded["parity"]["schema_version"] == "1.0.0"

    def test_nc_unknown_newer_major_refused_everywhere_and_newer_minor_refused_at_grade(
        self, tmp_path: Path
    ) -> None:
        # 1. Unknown newer major refused in validate_declaration, load_parsed_declaration, verify_report_tier_chain_in_memory
        decl_maj2 = _base_decl()
        decl_maj2["parity"]["schema_version"] = "2.0.0"
        issues = validate_declaration(decl_maj2)
        assert any(i.code == "G01_UNSUPPORTED_SCHEMA_MAJOR" for i in issues)

        (tmp_path / "maj2").mkdir()
        repo, store, cat, decl_path, _ = _workspace(tmp_path / "maj2")
        maj2_text = render_test_declaration("maj2-rec-v1").replace(
            'schema_version = "1.0.0"', 'schema_version = "2.0.0"'
        )
        decl_path.write_text(maj2_text, encoding="utf-8")
        with pytest.raises(ParityDeclareError, match="newer major"):
            load_parsed_declaration(decl_path)
        with pytest.raises(ParityDeclareError, match="newer major"):
            declare_parity_record(decl_path, parity_store=store)
        with pytest.raises(ParityReportVerifyError, match="newer major"):
            verify_report_tier_chain_in_memory({"standard_version": "2.0.0", "badge": {}})

        # 2. Same major newer minor: readable with warning, refused at grade & grade --verify
        (tmp_path / "min2").mkdir()
        repo_m, store_m, cat_m, decl_path_m, decl_m = _workspace(tmp_path / "min2")
        valid_text = without_declared_frameworks(decl_path_m.read_text(encoding="utf-8"))
        decl_path_m.write_text(valid_text, encoding="utf-8")
        declare_parity_record(decl_path_m, parity_store=store_m)
        run = _anchored(decl_path_m, "run-min-1")
        write_run(run, cat_m)
        ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=store_m,
            record_id="demo-record-v1",
            cell_id=_cell_id(decl_m, 0),
            run_id="run-min-1",
            ours_arrays=ours_arr,
            reference_arrays=ref_arr,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=keyed_both_sides(
                store_m, "run-min-1", ours_arrays=ours_arr, ref_arrays=ref_arr
            ),
            witnesses={
                "reference_checkout": {
                    "commit": decl_m["reference"][0]["identity"]["commit"],
                    "dirty": False,
                    "status": "ok",
                }
            },
        )
        graded = grade_parity_record(
            decl_path_m, parity_store=store_m, catalog_dir=cat_m, track_run=False
        )

        # Now bump declaration to 1.1.0: validate_declaration / load_parsed_declaration read WITH warning,
        # while grade_parity_record (both normal and verify=True) refuses re-grade!
        decl_path_m.write_text(
            valid_text.replace('schema_version = "1.0.0"', 'schema_version = "1.1.0"'),
            encoding="utf-8",
        )
        with pytest.warns(UserWarning, match="newer minor"):
            _raw, parsed_minor = load_parsed_declaration(decl_path_m)
        with pytest.warns(UserWarning, match="newer minor"):
            assert validate_declaration(parsed_minor) == []
        with pytest.raises(ParityGradeError, match="newer minor"):
            grade_parity_record(
                decl_path_m, parity_store=store_m, catalog_dir=cat_m, track_run=False
            )
        with pytest.raises(ParityGradeError, match="newer minor"):
            grade_parity_record(
                decl_path_m,
                parity_store=store_m,
                catalog_dir=cat_m,
                output_path=graded.result_path,
                verify=True,
                track_run=False,
            )


class TestWP03bMultiRefEndToEndAndPlaceholders:
    def test_nc_multi_ref_with_specification_at_index_0(self, tmp_path: Path) -> None:
        (tmp_path / "multiref").mkdir()
        repo, store, cat, decl_path, _ = _workspace(tmp_path / "multiref")
        base_text = without_declared_frameworks(decl_path.read_text(encoding="utf-8"))
        spec_toml = (
            "[[reference]]\n"
            'id = "ligandmpnn-paper"\n'
            'role = "specification"\n'
            'kind = "paper"\n'
            f'identity = {{ sha256 = "{_SHA_A}" }}\n'
            'licence = "CC-BY-4.0"\n\n'
        )
        auth_set_toml = (
            "\n[reference_set]\n"
            'authoritative = "upstream-ref"\n'
            'authority_judgement = "jdg_7b8c9d0e1f2a3b4c"\n'
        )
        # Put specification BEFORE the comparator [[reference]]!
        full_text = (
            base_text.replace("[[reference]]\n", spec_toml + "[[reference]]\n", 1) + auth_set_toml
        )
        decl_path.write_text(full_text, encoding="utf-8")
        decl = tomllib.loads(full_text)

        # resolve_authoritative_reference picks index 1 (comparator), NEVER index 0 (specification)
        auth_ref = resolve_authoritative_reference(decl)
        assert auth_ref["id"] == "upstream-ref"
        assert auth_ref["role"] == "comparator"
        assert pair_identity_key(decl)[1] == "upstream_live"
        assert "upstream upstream-ref@" in format_reference_qualifier(
            decl["reference"], reference_set=decl["reference_set"]
        )
        assert "(authoritative: upstream-ref)" in format_reference_qualifier(
            decl["reference"], reference_set=decl["reference_set"]
        )

        from bathos.parity.judgement import append_judgement

        declare_parity_record(decl_path, parity_store=store)
        append_judgement(
            store,
            {
                "id": "jdg_7b8c9d0e1f2a3b4c",
                "step": "select_authoritative_source",
                "subject": "record:demo-record-v1/reference_set",
                "choice": "upstream-ref",
                "rationale": "Upstream code comparator is executable ground truth for scores; paper specifies background equations.",
                "alternatives": [
                    {
                        "option": "ligandmpnn-paper",
                        "why_set_aside": "No per-array scores table in paper",
                    }
                ],
                "wrong_if": "upstream-ref diverges from published benchmark table",
                "actor": {"kind": "person", "name": "verifier-1"},
                "created_at": "2026-11-30T10:00:00+00:00",
            },
        )
        run = _anchored(decl_path, "run-multi-1")
        write_run(run, cat)
        _oa = np.array([1.0, 2.0], dtype=np.float32)
        _ra = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=_cell_id(decl, 0),
            run_id="run-multi-1",
            ours_arrays={"scores": _oa},
            reference_arrays={"scores": _ra},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=keyed_both_sides(
                store,
                "run-multi-1",
                ours_arrays={"scores": _oa},
                ref_arrays={"scores": _ra},
            ),
            witnesses={
                "reference_checkout": {
                    "commit": auth_ref["identity"]["commit"],
                    "dirty": False,
                    "status": "ok",
                }
            },
        )
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        graded = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        )
        assert (
            graded.result["grade_inputs"]["target_revisions"]["reference"]["id"] == "upstream-ref"
        )
        assert graded.result["cells"][0]["verdict"] == "pass"

        rep_path, report = build_parity_report(
            graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
        )
        assert report["reference_set"]["authoritative"] == "upstream-ref"
        assert "(authoritative: upstream-ref)" in report["badge"]["t0"]
        assert "(authoritative: upstream-ref)" in report["badge"]["t1"]
        assert "upstream upstream-ref@" in report["badge"]["t0"]
        verified = verify_parity_report(rep_path, parity_store=store, catalog_dir=cat)
        assert verified["verified"] is True

    def test_detect_placeholders_covers_wp03b_fields(self) -> None:
        decl = _base_decl()
        decl["reference_set"] = {
            "authoritative": decl["reference"][0]["id"],
            "authority_judgement": "jdg_0000000000000001",
        }
        decl["check"] = [
            {
                "id": "sup-1",
                "status": "supplementary",
                "kind": "invariant",
                "impl": "tests/parity/sup.py::fn@deadbeef",
                "targets": ["cell:*"],
                "positive_control": {
                    "kind": "reference_self",
                    "impl": "tests/parity/pos.py::todo_fn",
                },
                "negative_control": {"kind": "mutant", "impl": "<mutant_impl>", "expect": "fail"},
                "proposed_by": "jdg_0000000000000002",
            }
        ]
        decl["rng"] = {"strategy": "injected_stream", "stream_bundle_sha256": "deadbeef" * 8}
        decl["provenance"] = {
            "modules": [
                {
                    "module": "pkg.mod",
                    "upstream": "https://example.org/repo",
                    "relationship": "clean_room",
                    "revision": "1234" * 10,
                    "licence": "MIT",
                }
            ],
            "spec_sha256": ["00000000" + "a1b2c3d4" * 7],
            "spec_author": "author-1",
            "implementer_sessions": ["impl-1"],
            "deny_policy_sha256": "ab" * 32,
            "level_claimed": "L2-os",
            "verifier_only_toml_sha256": "f" * 64,
        }
        decl["shared_stage"] = [
            {
                "id": "s1",
                "name": "graph",
                "library": "rdkit",
                "version": "<version>",
                "produces": "graph",
            }
        ]
        paths = {i.path for i in detect_placeholders(decl)}
        assert {
            "reference_set.authority_judgement",
            "check[0].impl",
            "check[0].proposed_by",
            "check[0].positive_control.impl",
            "check[0].negative_control.impl",
            "rng.stream_bundle_sha256",
            "provenance.modules[0].upstream",
            "provenance.modules[0].revision",
            "provenance.spec_sha256[0]",
            "provenance.deny_policy_sha256",
            "provenance.verifier_only_toml_sha256",
            "shared_stage[0].version",
        } <= paths
