"""Tests for Decision D6: `bathos.code_key` entry-point discovery in compared_call and grader_env."""

from __future__ import annotations

import copy
import importlib.metadata
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.parity import compared_call, grader_env
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import complete_reference_env_blob, without_declared_frameworks
from tests._parity_judgements import install_declare_seed
from tests.test_parity_grader_core import _anchored, _cell, _cell_id, _workspace

_G1 = "1" * 64
_G2 = "2" * 64
_C1 = "3" * 64
_C2 = "4" * 64


class _FakeEntryPoint:
    def __init__(self, name: str, fn: Any) -> None:
        self.name = name
        self.value = f"fake.pkg:{name}"
        self.group = "bathos.code_key"
        self._fn = fn

    def load(self) -> Any:
        return self._fn


def _patch_code_key_eps(monkeypatch: pytest.MonkeyPatch, eps: list[_FakeEntryPoint]) -> None:
    real_ep = importlib.metadata.entry_points

    def fake_entry_points(**kwargs: Any) -> Any:
        if kwargs.get("group") == "bathos.code_key":
            return list(eps)
        return real_ep(**kwargs)

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)


def _sample_fn(x: np.ndarray) -> np.ndarray:
    return x + 1.0


class TestComparedCallCodeKeyDiscovery:
    def test_prefers_discovered_graph_key_provider_over_file_hash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen_calls: list[tuple[Any, Any]] = []

        def fake_provider(entrypoint: Any, shapes: Any) -> dict[str, Any]:
            seen_calls.append((entrypoint, shapes))
            return {
                "graph_key": _G1,
                "constants_digest": _C1,
                "render_path": "stablehlo_canonical_v1",
                "scope": {
                    "jax": "0.11.1",
                    "jaxlib": "0.11.1",
                    "backend": "cpu",
                    "device_kind": "cpu",
                },
            }

        monkeypatch.setenv("BTH_SHIM_DIR", "/tmp/fake-shim-dir")
        _patch_code_key_eps(monkeypatch, [_FakeEntryPoint("xtrax", fake_provider)])

        arr = np.ones((2, 3), dtype=np.float32)
        with compared_call.compared_call(side="ours", frameworks=["jax"]) as cc:
            out = cc.call(_sample_fn, arr)
        assert np.array_equal(out, arr + 1.0)
        assert len(seen_calls) == 1
        assert seen_calls[0][0] is _sample_fn
        assert seen_calls[0][1]["args"][0] == {"shape": [2, 3], "dtype": "float32"}

        (rec,) = cc.records
        ck = rec["code_key"]
        assert ck["status"] == "ok"
        assert ck["provider"] == "xtrax"
        assert ck["coverage"] == "graph_key"
        assert ck["graph_key"] == _G1
        assert ck["code_digest"] == _G1
        assert ck["constants_digest"] == _C1
        assert ck["render_path"] == "stablehlo_canonical_v1"
        assert ck["scope"]["jax"] == "0.11.1"
        assert ck["file_hash"] == {
            "status": "deferred",
            "provider": "file_hash",
            "source": "loaded_files",
            "package": "tests",
        }

    def test_falls_back_to_file_hash_when_provider_returns_not_applicable_or_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BTH_SHIM_DIR", "/tmp/fake-shim-dir")

        # 1. Provider returns None / not_applicable -> seamless WP56 file_hash deferred pointer
        _patch_code_key_eps(
            monkeypatch,
            [_FakeEntryPoint("xtrax", lambda _e, _s: {"status": "not_applicable"})],
        )
        with compared_call.compared_call(side="ours", frameworks=["jax"]) as cc:
            cc.call(_sample_fn, np.zeros(2, dtype=np.float32))
        ck = cc.records[0]["code_key"]
        assert ck["status"] == "deferred"
        assert ck["provider"] == "file_hash"
        assert ck["source"] == "loaded_files"

        # 2. Provider raises -> wrapped call still succeeds, falls back cleanly
        def exploding(_entry: Any, _shapes: Any) -> dict[str, Any]:
            raise RuntimeError("lowering failed")

        _patch_code_key_eps(monkeypatch, [_FakeEntryPoint("xtrax", exploding)])
        with compared_call.compared_call(side="ours", frameworks=["jax"]) as cc2:
            res = cc2.call(_sample_fn, np.zeros(2, dtype=np.float32))
        assert np.array_equal(res, np.ones(2, dtype=np.float32))
        assert cc2.records[0]["code_key"]["provider"] == "file_hash"

    def test_accepts_xtrax_wp46_complete_payload_and_skips_live_arg_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BTH_SHIM_DIR", "/tmp/fake-shim-dir")
        calls: list[Any] = []
        side_effects = 0

        def fn_with_side_effect(x: np.ndarray, *, bias: float = 1.0) -> np.ndarray:
            nonlocal side_effects
            side_effects += 1
            return x + bias

        def complete_provider(entrypoint: Any, shapes: Any) -> dict[str, Any]:
            calls.append((entrypoint, shapes))
            return {
                "status": "complete",
                "key": _G2,
                "implementation_sha256": _G2,
                "constants_digest": _C2,
                "external_bodies": [{"primitive": "custom_call", "target": "t1"}],
                "render_path": "jax_export",
                "scope": {"jax_version": "0.11.1", "backend": "cpu"},
            }

        _patch_code_key_eps(monkeypatch, [_FakeEntryPoint("xtrax", complete_provider)])
        arr = np.ones((2,), dtype=np.float32)
        with compared_call.compared_call(side="ours", frameworks=["jax"]) as cc:
            out = cc.call(fn_with_side_effect, arr, bias=2.0)
        assert np.array_equal(out, arr + 2.0)
        assert side_effects == 1
        assert len(calls) == 1
        assert isinstance(calls[0][1], dict)

        ck = cc.records[0]["code_key"]
        assert ck["status"] == "ok"
        assert ck["provider"] == "xtrax"
        assert ck["coverage"] == "graph_key"
        assert ck["graph_key"] == _G2
        assert ck["code_digest"] == _G2
        assert ck["constants_digest"] == _C2
        assert ck["external_bodies"] == [{"primitive": "custom_call", "target": "t1"}]
        assert ck["file_hash"]["provider"] == "file_hash"

        # NC: when provider returns status="failed" on stdlib shapes, NO live-tensor retry happens
        # (entry is not re-wrapped with functools.partial or called with live tensors)
        retry_calls: list[Any] = []

        def failing_provider(entrypoint: Any, shapes: Any) -> dict[str, Any]:
            retry_calls.append((entrypoint, shapes))
            return {"status": "failed", "reason": "needs live array"}

        _patch_code_key_eps(monkeypatch, [_FakeEntryPoint("xtrax", failing_provider)])
        with compared_call.compared_call(side="ours", frameworks=["jax"]) as cc_fail:
            out2 = cc_fail.call(fn_with_side_effect, arr, bias=3.0)
        assert np.array_equal(out2, arr + 3.0)
        assert side_effects == 2
        assert len(retry_calls) == 1
        assert isinstance(retry_calls[0][1], dict)
        assert cc_fail.records[0]["code_key"]["provider"] == "file_hash"

    @pytest.mark.parametrize("frameworks", [["torch"], ["numpy"], ["none"], None])
    def test_nc_provider_not_invoked_on_non_jax_workers(
        self, monkeypatch: pytest.MonkeyPatch, frameworks: list[str] | None
    ) -> None:
        monkeypatch.delitem(sys.modules, "jax", raising=False)
        monkeypatch.setenv("BTH_SHIM_DIR", "/tmp/fake-shim-dir")
        loaded = False

        class _BoomEP:
            name = "xtrax"
            value = "xtrax.telemetry.ir:code_key_provider"
            group = "bathos.code_key"

            def load(self) -> Any:
                nonlocal loaded
                loaded = True
                raise AssertionError("xtrax provider must not be loaded on non-JAX workers")

        _patch_code_key_eps(monkeypatch, [_BoomEP()])  # type: ignore[list-item]
        with compared_call.compared_call(side="ours", frameworks=frameworks) as cc:
            cc.call(_sample_fn, np.ones(2, dtype=np.float32))
        assert loaded is False
        assert cc.records[0]["code_key"]["provider"] == "file_hash"

    def test_falls_back_to_absent_when_no_provider_and_no_shim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BTH_SHIM_DIR", raising=False)
        _patch_code_key_eps(monkeypatch, [])
        with compared_call.compared_call(side="ours", frameworks=["none"]) as cc:
            cc.call(_sample_fn, np.zeros(2, dtype=np.float32))
        assert cc.records[0]["code_key"] == {"status": "absent", "reason": "no_provider"}


class TestGraderEnvCodeKeyDiscovery:
    @pytest.fixture(autouse=True)
    def _scaffold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install_declare_seed(monkeypatch, sys.modules[__name__])
        freeze_ledger_clock(monkeypatch)

    def _ws(self, tmp_path: Path) -> tuple[Path, Path, Path, dict[str, Any]]:
        import tomllib

        tmp_path.mkdir(parents=True, exist_ok=True)
        _repo, store, cat, decl_path, _decl = _workspace(tmp_path)
        text = without_declared_frameworks(decl_path.read_text(encoding="utf-8")).replace(
            'pairing = "fixture"', 'pairing = "live"'
        )
        decl_path.write_text(text, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        return store, cat, decl_path, tomllib.loads(text)

    def _add_graph_run(
        self,
        store: Path,
        cat: Path,
        decl: dict[str, Any],
        decl_path: Path,
        run_id: str,
        *,
        code_key_obj: dict[str, Any],
    ) -> None:
        run = _anchored(decl_path, run_id)
        write_run(run, cat)
        _oa = np.array([1.0, 2.0], dtype=np.float32)
        _ra = np.array([1.0, 2.0], dtype=np.float32)
        calls = copy.deepcopy(matching_both_sides({"scores": _oa}, {"scores": _ra}))
        for rec in calls:
            if rec["side"] == "ours":
                rec["code_key"] = dict(code_key_obj)
        refs = decl.get("reference", [])
        ident = refs[0].get("identity", {}) if refs else {}
        witnesses = {
            "reference_checkout": {"commit": str(ident["commit"]), "dirty": False, "status": "ok"}
        }
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=_cell_id(decl, 0),
            run_id=run_id,
            ours_arrays={"scores": _oa},
            reference_arrays={"scores": _ra},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=calls,
            witnesses=witnesses,
            ref_env_blob_sha256=complete_reference_env_blob(store),
        )

    def test_g06_passes_for_matching_graph_keys_and_flags_mismatches(self, tmp_path: Path) -> None:
        ws1 = self._ws(tmp_path / "ok")
        store, cat, decl_path, decl = ws1
        ck_base = {
            "status": "ok",
            "provider": "xtrax",
            "coverage": "graph_key",
            "graph_key": _G1,
            "code_digest": _G1,
            "constants_digest": _C1,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
        }
        self._add_graph_run(store, cat, decl, decl_path, "run-g1", code_key_obj=ck_base)
        self._add_graph_run(store, cat, decl, decl_path, "run-g2", code_key_obj=ck_base)
        res = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        ).result
        cell = _cell(res, decl)
        assert cell["verdict"] == "pass"
        assert "revision_mismatch" not in cell["flags"]

        # Constants digest change with identical graph_key -> code_key_mismatch
        ws2 = self._ws(tmp_path / "const_diff")
        store2, cat2, decl_path2, decl2 = ws2
        self._add_graph_run(store2, cat2, decl2, decl_path2, "run-c1", code_key_obj=ck_base)
        self._add_graph_run(
            store2,
            cat2,
            decl2,
            decl_path2,
            "run-c2",
            code_key_obj={**ck_base, "constants_digest": _C2},
        )
        res2 = grade_parity_record(
            decl_path2, parity_store=store2, catalog_dir=cat2, track_run=False
        ).result
        cell2 = _cell(res2, decl2)
        assert cell2["verdict"] == "inconclusive"
        assert "code_key_mismatch" in cell2["flags"]

        # Scope (JAX release) change with identical graph_key -> code_key_mismatch
        ws3 = self._ws(tmp_path / "scope_diff")
        store3, cat3, decl_path3, decl3 = ws3
        self._add_graph_run(store3, cat3, decl3, decl_path3, "run-s1", code_key_obj=ck_base)
        self._add_graph_run(
            store3,
            cat3,
            decl3,
            decl_path3,
            "run-s2",
            code_key_obj={**ck_base, "scope": {**ck_base["scope"], "jax": "0.10.0"}},
        )
        res3 = grade_parity_record(
            decl_path3, parity_store=store3, catalog_dir=cat3, track_run=False
        ).result
        cell3 = _cell(res3, decl3)
        assert cell3["verdict"] == "inconclusive"
        assert "code_key_mismatch" in cell3["flags"]

    def test_grader_env_discovers_deferred_custom_provider_and_falls_back_to_file_hash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws = self._ws(tmp_path / "fb")
        store, cat, decl_path, decl = ws
        # Fallback to WP56 file_hash with zero code_key providers installed
        _patch_code_key_eps(monkeypatch, [])
        ptr = {
            "status": "deferred",
            "provider": "file_hash",
            "source": "loaded_files",
            "package": "aminx",
        }
        self._add_graph_run(store, cat, decl, decl_path, "run-fh", code_key_obj=ptr)
        rows = [{"module": "aminx", "sha256": "a" * 64}]
        status = store_loaded_files(
            run_id="run-fh",
            merged={
                "schema": MERGED_SCHEMA,
                "modules": rows,
                "code_keys": file_hash_code_keys(rows, ["aminx"]),
            },
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        assert status == "stored"
        res = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        ).result
        cell = _cell(res, decl)
        assert cell["verdict"] == "pass"

        # Deferred custom provider via entry_points(group="bathos.code_key")
        _patch_code_key_eps(
            monkeypatch,
            [
                _FakeEntryPoint(
                    "custom_ck",
                    lambda **_kw: {
                        "status": "ok",
                        "provider": "custom_ck",
                        "coverage": "graph_key",
                        "graph_key": _G2,
                        "code_digest": _G2,
                        "scope": {"jax": "0.11.1"},
                    },
                )
            ],
        )
        discovered = grader_env.discover_code_key_providers()
        assert "custom_ck" in discovered
        resolved = grader_env.our_code_keys(
            [
                {
                    "compared_calls": [
                        {
                            "side": "ours",
                            "code_key": {
                                "status": "deferred",
                                "provider": "custom_ck",
                                "package": "aminx",
                            },
                        }
                    ]
                }
            ],
            store,
            "run-custom",
        )
        assert resolved[0]["status"] == "ok"
        assert resolved[0]["code_digest"] == _G2

    def test_graph_key_paired_with_file_hash_catches_host_closure_drift_and_multiple_keys_per_pkg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Host-closure change (file_hash differs) with identical graph_key -> G06 flags code_key_mismatch
        store, cat, decl_path, decl = self._ws(tmp_path / "host_closure")
        ck_paired = {
            "status": "ok",
            "provider": "xtrax",
            "coverage": "graph_key",
            "package": "aminx",
            "graph_key": _G1,
            "code_digest": _G1,
            "constants_digest": _C1,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
            "file_hash": {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"},
        }
        self._add_graph_run(store, cat, decl, decl_path, "run-hc1", code_key_obj=ck_paired)
        self._add_graph_run(store, cat, decl, decl_path, "run-hc2", code_key_obj=ck_paired)
        rows1 = [{"module": "aminx", "sha256": "a" * 64}]
        rows2 = [{"module": "aminx", "sha256": "b" * 64}]
        assert store_loaded_files(
            run_id="run-hc1",
            merged={"schema": MERGED_SCHEMA, "modules": rows1, "code_keys": file_hash_code_keys(rows1, ["aminx"])},
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        ) == "stored"
        assert store_loaded_files(
            run_id="run-hc2",
            merged={"schema": MERGED_SCHEMA, "modules": rows2, "code_keys": file_hash_code_keys(rows2, ["aminx"])},
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        ) == "stored"
        res = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
        cell = _cell(res, decl)
        assert cell["verdict"] == "inconclusive"
        assert "code_key_mismatch" in cell["flags"]

        # 2. Multiple graph_keys in the SAME package are not dropped (2nd key kept and compared)
        manifests = [
            {
                "compared_calls": [
                    {
                        "side": "ours",
                        "entry": {"qualname": "aminx.fn_a"},
                        "code_key": {
                            "status": "ok",
                            "provider": "xtrax",
                            "coverage": "graph_key",
                            "package": "aminx",
                            "graph_key": _G1,
                            "code_digest": _G1,
                            "scope": {"jax": "0.11.1"},
                        },
                    },
                    {
                        "side": "ours",
                        "entry": {"qualname": "aminx.fn_b"},
                        "code_key": {
                            "status": "ok",
                            "provider": "xtrax",
                            "coverage": "graph_key",
                            "package": "aminx",
                            "graph_key": _G2,
                            "code_digest": _G2,
                            "scope": {"jax": "0.11.1"},
                        },
                    },
                ]
            }
        ]
        multi_rows = grader_env.our_code_keys(manifests, store, "run-multi")
        digests = {r.get("graph_key") for r in multi_rows}
        assert {_G1, _G2} <= digests

        # 3. Signature-incompatible live provider code_key_provider(entrypoint, shapes) is NOT called with store_root=
        def live_only_provider(
            entrypoint: Any, shapes: Any = (), *, include_vjp: bool = False  # noqa: ARG001
        ) -> dict[str, Any]:
            raise AssertionError("live-only provider must not be called with store_root=")

        _patch_code_key_eps(monkeypatch, [_FakeEntryPoint("xtrax", live_only_provider)])
        fb_rows = grader_env.our_code_keys(
            [
                {
                    "compared_calls": [
                        {
                            "side": "ours",
                            "code_key": {
                                "status": "deferred",
                                "provider": "xtrax",
                                "package": "aminx",
                                "fallback": {
                                    "status": "deferred",
                                    "provider": "file_hash",
                                    "source": "loaded_files",
                                    "package": "aminx",
                                },
                            },
                        }
                    ]
                }
            ],
            store,
            "run-hc1",
        )
        assert fb_rows[0]["status"] == "ok"
        assert fb_rows[0]["provider"] == "file_hash"
