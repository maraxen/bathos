"""Tests for WP09b: sealed RNG stream bundle, NumPy/Torch recorders, cursors, and transforms."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.errors import (
    EXCEPTION_TO_CODE,
    BathosErrorCode,
    StreamBundleError,
    StreamExhaustedError,
    StreamUnusedError,
    TorchAdapterError,
)
from bathos.parity.metrics import compare_bitwise
from bathos.parity.rng import DrawSite, SchemeMapping
from bathos.parity.rng_streams import (
    RNG_TRANSFORM_REGISTRY,
    NumpyDrawRecorder,
    StreamInjector,
    StreamInjectorProtocol,
    TorchDrawRecorder,
    apply_transform,
    load_stream_bundle,
    run_transform_toy_tests,
    verify_stream_cursors,
    verify_transform_toy_test,
    write_stream_bundle,
)
from bathos.parity.schema import RNG_TRANSFORMS


def _torch_installed() -> bool:
    try:
        import torch  # noqa: F401

        return True
    except ImportError:
        return False


class TestImportIsolation:
    def test_importing_bathos_and_rng_streams_does_not_import_torch_or_jax(self) -> None:
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ, PYTHONPATH=src_dir)
        code = (
            "import sys, bathos, bathos.parity.rng_streams\n"
            "print(sorted(k for k in ('torch', 'jax', 'xtrax') if k in sys.modules))\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert out.stdout.strip() == "[]", out.stdout


class TestErrorRegistrations:
    def test_wp09b_exceptions_registered(self) -> None:
        assert EXCEPTION_TO_CODE["StreamBundleError"] is BathosErrorCode.STREAM_BUNDLE_ERROR
        assert EXCEPTION_TO_CODE["StreamUnusedError"] is BathosErrorCode.STREAM_UNUSED
        assert EXCEPTION_TO_CODE["StreamExhaustedError"] is BathosErrorCode.STREAM_EXHAUSTED


class TestTransformRegistryAndToySuite:
    def test_registry_covers_all_schema_transforms(self) -> None:
        assert set(RNG_TRANSFORM_REGISTRY) == set(RNG_TRANSFORMS)
        assert set(RNG_TRANSFORM_REGISTRY) == {
            "identity",
            "abs_argsort_order",
            "inverse_cdf_categorical",
        }

    def test_all_toy_tests_pass(self) -> None:
        results = run_transform_toy_tests()
        assert results == {
            "identity": True,
            "abs_argsort_order": True,
            "inverse_cdf_categorical": True,
        }

    def test_transforms_exact_behavior(self) -> None:
        arr = np.array([-3.0, 0.5, -1.2, 2.0], dtype=np.float32)
        assert np.array_equal(apply_transform("identity", arr), arr)
        order = apply_transform("abs_argsort_order", arr)
        assert np.array_equal(order, np.array([1, 2, 3, 0], dtype=np.int64))

        probs = np.array([0.2, 0.0, 0.5, 0.3], dtype=np.float64)
        u = np.array([0.0, 0.19, 0.20, 0.69, 0.70, 0.99], dtype=np.float64)
        cats = apply_transform("inverse_cdf_categorical", u, probs=probs)
        assert np.array_equal(cats, np.array([0, 0, 2, 2, 3, 3], dtype=np.int64))

    def test_nc_mutated_transform_fails_toy_test(self) -> None:
        # Mutate each transform and verify its toy test fails loudly
        with pytest.raises(AssertionError):
            verify_transform_toy_test("identity", transform_fn=lambda x: np.asarray(x) + 1.0)

        with pytest.raises(AssertionError):
            verify_transform_toy_test(
                "abs_argsort_order",
                transform_fn=lambda x: np.argsort(np.asarray(x), kind="stable"),
            )

        with pytest.raises(AssertionError):
            verify_transform_toy_test(
                "inverse_cdf_categorical",
                transform_fn=lambda u, **_kw: np.zeros_like(np.asarray(u), dtype=np.int64),
            )


class TestSealedStreamBundle:
    def test_write_and_load_bundle_verifies_pins_and_metadata(self, tmp_path: Path) -> None:
        sites = [
            DrawSite(id="u_cat", distribution="uniform", shape=(3,), dtype="float64"),
            DrawSite(id="z_noise", distribution="normal", shape=(2, 2), dtype="float32"),
        ]
        rec = NumpyDrawRecorder(seed=42, draw_sites=sites)
        u0 = rec.uniform("u_cat", size=(3,))
        u1 = rec.uniform("u_cat", size=(3,))
        z0 = rec.normal("z_noise", size=(2, 2), dtype=np.float32)

        c_rng0_before = rec.verify_c_rng0()
        assert c_rng0_before.passed is False
        assert any(v.code == "STREAM_UNUSED" for v in c_rng0_before.violations)

        bundle_dir = tmp_path / "stream_bundle"
        written = rec.write_bundle(bundle_dir)
        loaded = load_stream_bundle(bundle_dir, expected_bundle_sha256=written.bundle_sha256)
        assert loaded.bundle_sha256 == written.bundle_sha256
        assert np.array_equal(loaded.streams["u_cat"][0], u0)
        assert np.array_equal(loaded.streams["u_cat"][1], u1)
        assert np.array_equal(loaded.streams["z_noise"][0], z0)

        with StreamInjector.from_bundle(loaded, tracker=rec.tracker) as inj:
            _ = inj.next_draw("u_cat")
            _ = inj.next_draw("u_cat")
            _ = inj.next_draw("z_noise")
        c_rng0_after = rec.verify_c_rng0()
        assert c_rng0_after.passed is True

    def test_nc_pin_file_stem_removed_raises_stream_bundle_error(self, tmp_path: Path) -> None:
        rec = NumpyDrawRecorder(seed=7)
        rec.uniform("site_a", size=(4,))
        rec.normal("site_b", size=(2,))
        bundle_dir = tmp_path / "bundle_stem_removed"
        rec.write_bundle(bundle_dir)

        pins_path = bundle_dir / "pins.json"
        pins = json.loads(pins_path.read_text(encoding="utf-8"))
        del pins["stems"]["site_b"]
        pins_path.write_text(json.dumps(pins), encoding="utf-8")

        with pytest.raises(StreamBundleError, match="site_b"):
            load_stream_bundle(bundle_dir)

    def test_nc_corrupted_stream_bytes_fails_pin_verification(self, tmp_path: Path) -> None:
        rec = NumpyDrawRecorder(seed=9)
        rec.uniform("site_a", size=(4,))
        bundle_dir = tmp_path / "bundle_corrupt"
        rec.write_bundle(bundle_dir)

        # Rewrite streams.npz with tampered data
        tampered = {"site_a": np.zeros((1, 4), dtype=np.float64)}
        write_stream_bundle(tmp_path / "tampered_src", tampered)
        (bundle_dir / "streams.npz").write_bytes(
            (tmp_path / "tampered_src" / "streams.npz").read_bytes()
        )

        with pytest.raises(StreamBundleError):
            load_stream_bundle(bundle_dir)

    def test_nc_wrong_expected_bundle_sha_raises_stream_bundle_error(self, tmp_path: Path) -> None:
        rec = NumpyDrawRecorder(seed=11)
        rec.uniform("site_a", size=(2,))
        bundle_dir = tmp_path / "bundle_sha"
        rec.write_bundle(bundle_dir)

        with pytest.raises(StreamBundleError):
            load_stream_bundle(bundle_dir, expected_bundle_sha256="0" * 64)


class TestStreamInjectorProtocolAndCursors:
    def test_protocol_compliance_and_exact_consumption(self, tmp_path: Path) -> None:
        rec = NumpyDrawRecorder(seed=123)
        d0 = rec.uniform("step_u", size=(2,))
        d1 = rec.uniform("step_u", size=(2,))
        bundle = rec.write_bundle(tmp_path / "inj_bundle")

        inj = StreamInjector.from_bundle(bundle)
        assert isinstance(inj, StreamInjectorProtocol)
        assert inj.length("step_u") == 2
        assert inj.cursor("step_u") == 0

        assert np.array_equal(inj.next_draw("step_u"), d0)
        assert inj.cursor("step_u") == 1
        assert np.array_equal(inj.next_draw("step_u"), d1)
        assert inj.cursor("step_u") == 2

        report = inj.finalize()
        assert report["step_u"] == {"cursor": 2, "length": 2, "consumed": True}

    def test_nc_read_past_end_raises_stream_exhausted_never_clamps(self) -> None:
        inj = StreamInjector({"draw_0": np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32)})
        _ = inj.next_draw("draw_0")
        _ = inj.next_draw("draw_0")
        with pytest.raises(StreamExhaustedError, match="STREAM_EXHAUSTED") as exc_info:
            inj.next_draw("draw_0")
        assert exc_info.value.code is BathosErrorCode.STREAM_EXHAUSTED
        assert exc_info.value.site_id == "draw_0"

    def test_nc_unconsumed_or_partial_site_raises_stream_unused_on_finalize(self) -> None:
        # Completely unconsumed site
        inj_zero = StreamInjector(
            {
                "used": np.array([[0.5]], dtype=np.float32),
                "never_read": np.array([[0.1], [0.2]], dtype=np.float32),
            }
        )
        _ = inj_zero.next_draw("used")
        with pytest.raises(StreamUnusedError, match="STREAM_UNUSED") as exc_info:
            inj_zero.finalize()
        assert exc_info.value.code is BathosErrorCode.STREAM_UNUSED
        assert "never_read" in exc_info.value.unused_sites

        # Partially consumed site
        inj_partial = StreamInjector({"half": np.array([[1.0], [2.0]], dtype=np.float32)})
        _ = inj_partial.next_draw("half")
        with pytest.raises(StreamUnusedError, match="STREAM_UNUSED"):
            inj_partial.finalize()

    def test_verify_stream_cursors_helper(self) -> None:
        ok = verify_stream_cursors({"a": 3, "b": 1}, {"a": 3, "b": 1})
        assert ok["a"]["consumed"] is True
        with pytest.raises(StreamUnusedError):
            verify_stream_cursors({"a": 2}, {"a": 3})
        with pytest.raises(StreamExhaustedError):
            verify_stream_cursors({"a": 4}, {"a": 3})


class TestToySamplerBitwiseTorchToNumpyReproduction:
    def test_stub_torch_recorder_to_numpy_bitwise_reproduction(self, tmp_path: Path) -> None:
        class StubTensor:
            def __init__(self, arr: np.ndarray) -> None:
                self._arr = np.asarray(arr)

            def detach(self) -> StubTensor:
                return self

            def cpu(self) -> StubTensor:
                return self

            def numpy(self) -> np.ndarray:
                return self._arr

        rng_ref = np.random.default_rng(2026)
        stub_torch = types.SimpleNamespace(
            rand=lambda *size: StubTensor(rng_ref.random(size, dtype=np.float64)),
            randn=lambda *size: StubTensor(rng_ref.standard_normal(size, dtype=np.float32)),
        )

        sites = [
            DrawSite(id="cat_u", distribution="uniform", shape=(4,), dtype="float64"),
            DrawSite(id="noise_z", distribution="normal", shape=(4, 3), dtype="float32"),
        ]
        recorder = TorchDrawRecorder(torch_mod=stub_torch, draw_sites=sites)
        probs = np.array([0.1, 0.3, 0.4, 0.2], dtype=np.float64)
        weights = np.array(
            [[1.0, -0.5, 0.25], [0.5, 0.5, -1.0], [-0.2, 0.8, 0.3], [0.1, 0.2, 0.3]],
            dtype=np.float32,
        )

        # Reference toy sampler (records draws at declared sites)
        u_ref = recorder.rand("cat_u", 4).numpy()
        z_ref = recorder.randn("noise_z", 4, 3).numpy()
        cat_ref = apply_transform("inverse_cdf_categorical", u_ref, probs=probs)
        ref_out = weights[cat_ref] + np.float32(0.1) * z_ref[np.arange(4), cat_ref % 3][:, None]

        bundle = recorder.write_bundle(tmp_path / "toy_sampler_bundle")
        loaded = load_stream_bundle(
            tmp_path / "toy_sampler_bundle", expected_bundle_sha256=bundle.bundle_sha256
        )

        mapping = [
            SchemeMapping(
                reference_site="cat_u", our_site="our_cat", transform="inverse_cdf_categorical"
            ),
            SchemeMapping(reference_site="noise_z", our_site="our_noise", transform="identity"),
        ]
        with StreamInjector.from_bundle(
            loaded,
            scheme_mapping=mapping,
            transform_params={"our_cat": {"probs": probs}},
        ) as inj:
            cat_ours = inj.next_draw("our_cat")
            z_ours = inj.next_draw("our_noise")
            ours_out = (
                weights[cat_ours] + np.float32(0.1) * z_ours[np.arange(4), cat_ours % 3][:, None]
            )

        cmp_res = compare_bitwise(ours_out, ref_out)
        assert cmp_res.equal is True

    @pytest.mark.skipif(not _torch_installed(), reason="torch not installed in venv")
    def test_real_torch_recorder_to_numpy_bitwise_reproduction(self, tmp_path: Path) -> None:
        import torch

        gen = torch.Generator(device="cpu")
        gen.manual_seed(98765)
        sites = [
            DrawSite(id="cat_u", distribution="uniform", shape=(5,), dtype="float64"),
            DrawSite(id="noise_z", distribution="normal", shape=(5, 4), dtype="float32"),
        ]
        recorder = TorchDrawRecorder(generator=gen, draw_sites=sites)
        probs = np.array([0.15, 0.25, 0.35, 0.25], dtype=np.float64)
        table = torch.tensor(
            [
                [1.0, 2.0, 3.0, 4.0],
                [-1.0, 0.5, 1.5, -0.5],
                [0.25, -0.75, 2.5, 0.0],
                [3.0, 1.0, -2.0, 0.5],
            ],
            dtype=torch.float32,
        )

        # Torch reference execution
        u_t = recorder.draw("cat_u", lambda **kw: torch.rand((5,), dtype=torch.float64, **kw))
        z_t = recorder.draw("noise_z", lambda **kw: torch.randn((5, 4), dtype=torch.float32, **kw))
        cdf_t = torch.cumsum(torch.tensor(probs, dtype=torch.float64), dim=-1)
        cdf_t[-1] = 1.0
        cat_t = torch.argmax((u_t.unsqueeze(-1) < cdf_t).to(torch.int64), dim=-1)
        ref_out = (table[cat_t] + 0.125 * z_t).cpu().numpy()

        bundle = recorder.write_bundle(tmp_path / "real_torch_bundle")
        loaded = load_stream_bundle(
            tmp_path / "real_torch_bundle", expected_bundle_sha256=bundle.bundle_sha256
        )

        mapping = [
            SchemeMapping(
                reference_site="cat_u", our_site="our_cat", transform="inverse_cdf_categorical"
            ),
            SchemeMapping(reference_site="noise_z", our_site="our_noise", transform="identity"),
        ]
        table_np = table.numpy()
        with StreamInjector.from_bundle(
            loaded,
            scheme_mapping=mapping,
            transform_params={"our_cat": {"probs": probs}},
        ) as inj:
            cat_np = inj.next_draw("our_cat")
            z_np = inj.next_draw("our_noise")
            ours_out = table_np[cat_np] + np.float32(0.125) * z_np

        assert compare_bitwise(ours_out, ref_out).equal is True


# ── P1-2 + P2-2 Adversarial Audit Regression & Negative-Control Tests ─────────


class TestWP09bAdversarialFixesP12P22:
    def test_nc_scheme_mapping_unmapped_raw_stream_raises_stream_unused(self) -> None:
        streams = {
            "site_a": np.array([[0.2], [0.4]], dtype=np.float64),
            "site_b": np.array([[0.1], [0.9]], dtype=np.float64),
        }
        inj = StreamInjector(
            streams,
            scheme_mapping=[
                SchemeMapping(reference_site="site_a", our_site="our_a", transform="identity")
            ],
        )
        _ = inj.next_draw("our_a")
        _ = inj.next_draw("our_a")
        with pytest.raises(StreamUnusedError, match="site_b") as exc_info:
            inj.finalize()
        assert exc_info.value.code is BathosErrorCode.STREAM_UNUSED
        assert "site_b" in exc_info.value.unused_sites

    def test_nc_scheme_mapping_duplicate_ref_site_refused_unless_explicitly_shared(self) -> None:
        streams = {"site_a": np.array([[0.25], [0.75]], dtype=np.float64)}
        dup_mapping = [
            SchemeMapping(reference_site="site_a", our_site="our_1", transform="identity"),
            SchemeMapping(reference_site="site_a", our_site="our_2", transform="identity"),
        ]
        with pytest.raises(StreamBundleError, match="Duplicate reference_site"):
            StreamInjector(streams, scheme_mapping=dup_mapping)

        # Explicitly declared shared succeeds when both our_sites consume all draws
        shared_mapping = [
            {
                "reference_site": "site_a",
                "our_site": "our_1",
                "transform": "identity",
                "shared": True,
            },
            {
                "reference_site": "site_a",
                "our_site": "our_2",
                "transform": "identity",
                "shared": True,
            },
        ]
        with StreamInjector(streams, scheme_mapping=shared_mapping) as inj:
            assert np.array_equal(inj.next_draw("our_1"), np.array([0.25]))
            assert np.array_equal(inj.next_draw("our_1"), np.array([0.75]))
            assert np.array_equal(inj.next_draw("our_2"), np.array([0.25]))
            assert np.array_equal(inj.next_draw("our_2"), np.array([0.75]))

    def test_torch_draw_recorder_builtin_generator_kw_and_fail_closed_refusal(self) -> None:
        class _FakeBuiltinCallable:
            """Callable mimicking a C builtin whose inspect.signature raises ValueError."""

            def __init__(self, name: str, accept_generator: bool) -> None:
                self.__name__ = name
                self._accept_gen = accept_generator
                self.seen_generators: list[Any] = []

            def __call__(self, *_args: Any, **kwargs: Any) -> np.ndarray:
                if "generator" in kwargs:
                    if not self._accept_gen:
                        raise TypeError("unexpected keyword argument 'generator'")
                    self.seen_generators.append(kwargs["generator"])
                elif self._accept_gen:
                    raise AssertionError("generator= was NOT passed!")
                return np.array([0.5, 0.25], dtype=np.float32)

            @property
            def __signature__(self) -> Any:
                raise ValueError("no signature found for builtin")

        sentinel_gen = object()
        builtin_randn = _FakeBuiltinCallable("randn", accept_generator=True)
        stub_torch = types.SimpleNamespace(randn=builtin_randn)
        rec = TorchDrawRecorder(generator=sentinel_gen, torch_mod=stub_torch)
        _ = rec.randn("z", 2)
        assert builtin_randn.seen_generators == [sentinel_gen]

        # Builtin that refuses generator= MUST fail closed (never silently drop generator=)
        bad_builtin = _FakeBuiltinCallable("custom_op", accept_generator=False)
        with pytest.raises(TorchAdapterError):
            rec.draw("bad_b", bad_builtin)

        # Python callable lacking generator= param MUST also fail closed when generator is set
        with pytest.raises(TorchAdapterError):
            rec.draw("bad_py", lambda size: np.zeros(size, dtype=np.float32), 2)

    def test_inverse_cdf_categorical_multidim_u_and_trailing_zeros(self) -> None:
        # 1-D probs with 2-D u across axis=-1, axis=0, axis=1
        probs_1d = np.array([0.2, 0.5, 0.3], dtype=np.float64)
        u_2d = np.array([[0.05, 0.25], [0.75, 0.99]], dtype=np.float64)
        expected_2d = np.array([[0, 1], [2, 2]], dtype=np.int64)
        for ax in (-1, 0, 1, 2):
            out = apply_transform("inverse_cdf_categorical", u_2d, probs=probs_1d, axis=ax)
            assert np.array_equal(out, expected_2d)

        # Trailing zero-probability bins with u very close to 1.0 MUST NEVER select a zero bin!
        probs_trail = np.array([0.1, 0.2, 0.7 - 1e-15, 0.0, 0.0], dtype=np.float64)
        u_edge = np.array([0.0, 0.999, 1.0 - 1.1102230246251565e-16], dtype=np.float64)
        out_trail = apply_transform("inverse_cdf_categorical", u_edge, probs=probs_trail)
        assert np.all(out_trail <= 2)
        assert out_trail[-1] == 2

        # 2-D probs with trailing zero bins
        probs_2d = np.array([[1.0, 0.0, 0.0], [0.25, 0.75 - 1e-15, 0.0]], dtype=np.float64)
        u_vec = np.array(
            [1.0 - 1.1102230246251565e-16, 1.0 - 1.1102230246251565e-16], dtype=np.float64
        )
        out_2d = apply_transform("inverse_cdf_categorical", u_vec, probs=probs_2d, axis=-1)
        assert np.array_equal(out_2d, np.array([0, 1], dtype=np.int64))

    def test_c_rng0_tight_consume_vs_record_and_outside_advance(self, tmp_path: Path) -> None:
        sites = [
            DrawSite(id="u_site", distribution="uniform", shape=(2,), dtype="float64"),
            DrawSite(id="unused_declared", distribution="normal", shape=(2,), dtype="float64"),
        ]
        # 1. Declared site with 0 recorded draws fails C-RNG0
        rec_missing = NumpyDrawRecorder(seed=1, draw_sites=sites)
        rec_missing.uniform("u_site", size=(2,))
        bundle = rec_missing.write_bundle(tmp_path / "b_missing")
        with StreamInjector.from_bundle(bundle, tracker=rec_missing.tracker) as inj:
            _ = inj.next_draw("u_site")
        res_missing = rec_missing.verify_c_rng0()
        assert res_missing.passed is False
        assert any(
            v.code == "STREAM_UNUSED" and v.site_id == "unused_declared"
            for v in res_missing.violations
        )

        # 2. Unrecorded RNG advance outside recorder.draw() fails C-RNG0
        sites_one = [DrawSite(id="u_site", distribution="uniform", shape=(2,), dtype="float64")]
        rec_outside = NumpyDrawRecorder(seed=2, draw_sites=sites_one)
        rec_outside.uniform("u_site", size=(2,))
        _ = rec_outside.rng.uniform(size=(2,))  # unrecorded draw!
        b_out = rec_outside.write_bundle(tmp_path / "b_outside")
        with StreamInjector.from_bundle(b_out, tracker=rec_outside.tracker) as inj:
            _ = inj.next_draw("u_site")
        res_out = rec_outside.verify_c_rng0()
        assert res_out.passed is False
        assert any(v.code == "outside_draw_site_advance" for v in res_out.violations)

        # 3. Partial consumption via StreamInjector fails C-RNG0
        rec_partial = NumpyDrawRecorder(seed=3, draw_sites=sites_one)
        rec_partial.uniform("u_site", size=(2,))
        rec_partial.uniform("u_site", size=(2,))
        b_part = rec_partial.write_bundle(tmp_path / "b_part")
        inj_part = StreamInjector.from_bundle(b_part, tracker=rec_partial.tracker)
        _ = inj_part.next_draw("u_site")
        res_part = rec_partial.verify_c_rng0()
        assert res_part.passed is False
        assert any(v.code == "STREAM_UNUSED" and v.site_id == "u_site" for v in res_part.violations)
