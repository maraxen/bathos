#!/usr/bin/env python3
"""Standalone real-PyTorch verification script for WP07 and WP09b (CPU + CUDA).

Run on a PyTorch host (e.g. ``titanix``) with ``bathos[torch]`` installed to exercise:
1. C-NP non-perturbation pass on a small ``nn.Module`` + hook-mutation NC fail.
2. Non-reproducible reduction stub with tolerance (``c_np_within_repro_floor``) vs without
   tolerance (``no_repro_floor``).
3. G24 dispatch counter >= 1 for own implementation and 0 when silently calling the reference.
4. ``write_cell_evidence()`` emitting validated ``cell_evidence.v1`` with C-NP, G24, and
   ``compared_call`` torch runtime fields.
5. WP09b real torch-reference -> NumPy-implementation bitwise stream-injection reproduction,
   plus ``STREAM_EXHAUSTED``, ``STREAM_UNUSED``, pin-stem-removed ``StreamBundleError``, and
   transform toy tests.

Exits 0 on full pass, 2 if ``torch`` is not installed, 1 if any check fails.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from bathos.errors import (
    StreamBundleError,
    StreamExhaustedError,
    StreamUnusedError,
    TorchAdapterError,
)
from bathos.parity.compared_call import _array_digest, digest_value
from bathos.parity.evidence import validate_cell_evidence
from bathos.parity.metrics import compare_bitwise
from bathos.parity.npy_stdlib import RawArray, decode_npz
from bathos.parity.rng import DrawSite, SchemeMapping
from bathos.parity.rng_streams import (
    StreamInjector,
    TorchDrawRecorder,
    apply_transform,
    load_stream_bundle,
    run_transform_toy_tests,
)
from bathos.parity.store import ParityStore
from bathos.parity.torch_adapter import (
    run_c_np,
    run_with_dispatch_counter,
    write_cell_evidence,
)


def _load_npz_arrays(store: ParityStore, bundle_sha: str) -> dict[str, np.ndarray]:
    decoded = decode_npz(store.get_bytes(bundle_sha))
    out: dict[str, np.ndarray] = {}
    for k, v in decoded.items():
        if isinstance(v, RawArray):
            out[k] = np.frombuffer(v.data, dtype=np.dtype(v.dtype)).reshape(v.shape).copy()
        else:
            out[k] = np.asarray(v)
    return out


def _expected_digests(arrays: dict[str, np.ndarray]) -> set[str]:
    if not arrays:
        return set()
    if len(arrays) == 1:
        only = next(iter(arrays.values()))
        return {_array_digest(only), digest_value(only), digest_value(dict(arrays))}
    return {digest_value(dict(arrays))}


def _run_device_suite(torch: Any, device_str: str, base_tmp: Path) -> dict[str, Any]:
    import torch.nn as nn

    device = torch.device(device_str)
    if device_str == "cuda":
        _ = torch.zeros(1, device=device)
        torch.cuda.synchronize()

    class TwoLayerNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.lin1 = nn.Linear(4, 3, bias=True)
            self.lin2 = nn.Linear(3, 2, bias=True)

        def forward(self, x: Any) -> Any:
            return self.lin2(torch.relu(self.lin1(x)))

    torch.manual_seed(0)
    ours_net = TwoLayerNet().to(device).eval()
    ref_net = TwoLayerNet().to(device).eval()
    ref_net.load_state_dict(ours_net.state_dict())
    x = torch.randn(3, 4, device=device)

    checks: dict[str, dict[str, Any]] = {}

    # 1. C-NP pass + hook-mutation fail
    c_np_ok, captured_ok, _ = run_c_np(
        ours_net,
        (x,),
        component_modules={"lin1": "lin1", "lin2": "lin2"},
    )
    checks["c_np_pass"] = {
        "ok": c_np_ok.passed
        and c_np_ok.status == "passed"
        and c_np_ok.capture_off_1_sha256
        == c_np_ok.capture_off_2_sha256
        == c_np_ok.capture_on_sha256
        and set(captured_ok) == {"lin1", "lin2"}
        and len(ours_net.lin1._forward_hooks) == 0,
        "status": c_np_ok.status,
    }

    c_np_mut, _, _ = run_c_np(
        ours_net,
        (x,),
        component_modules={"lin1": "lin1"},
        hook_overrides={"lin1": lambda _m, _a, out: out + 0.25},
    )
    checks["c_np_hook_mutation_fail"] = {
        "ok": (not c_np_mut.passed)
        and c_np_mut.status == "failed"
        and c_np_mut.reason == "c_np_failed"
        and c_np_mut.capture_on_sha256 != c_np_mut.capture_off_1_sha256,
        "status": c_np_mut.status,
        "reason": c_np_mut.reason,
    }

    # 2. Repro-floor with tolerance vs no-repro-floor without tolerance
    class NoisyReductionStub(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self._step = 0

        def forward(self, inp: Any) -> Any:
            self._step += 1
            jitter = ((self._step % 3) + 1) * 1e-6
            return inp.sum(dim=-1, keepdim=True) + jitter

    noisy_mod = NoisyReductionStub().to(device).eval()
    c_np_floor, _, _ = run_c_np(
        noisy_mod,
        (x,),
        component_modules={"root": ""},
        tolerance={"atol": 1e-4, "rtol": 1e-5, "id": "repro_f32"},
    )
    checks["c_np_repro_floor_with_tolerance"] = {
        "ok": c_np_floor.passed
        and c_np_floor.status == "c_np_within_repro_floor"
        and c_np_floor.c_np_within_repro_floor
        and c_np_floor.has_repro_floor,
        "status": c_np_floor.status,
        "repro_floor_status": c_np_floor.repro_floor_status,
    }

    c_np_no_floor, _, _ = run_c_np(
        noisy_mod,
        (x,),
        component_modules={"root": ""},
        tolerance=None,
    )
    checks["c_np_no_repro_floor_without_tolerance"] = {
        "ok": (not c_np_no_floor.passed)
        and c_np_no_floor.status == "inconclusive"
        and (not c_np_no_floor.has_repro_floor)
        and c_np_no_floor.repro_floor_status == "no_repro_floor",
        "status": c_np_no_floor.status,
        "repro_floor_status": c_np_no_floor.repro_floor_status,
    }

    # 3. G24 dispatch counter: own path vs silent delegation, decoy bypass, plain callable, & code_keys_differ
    def our_branch(inp: Any) -> Any:
        return ours_net(inp)

    def ours_honest(inp: Any) -> Any:
        return our_branch(inp)

    def ours_silent_ref(inp: Any) -> Any:
        return ref_net(inp)

    def ours_decoy_and_ref(inp: Any) -> Any:
        _ = ours_net.lin1(inp)
        return ref_net(inp)

    _, g24_ok = run_with_dispatch_counter(
        ours_honest,
        x,
        impl_entry=our_branch,
        reference_entry=ref_net,
        ours_code_key="a" * 64,
        reference_code_key="b" * 64,
    )
    _, g24_cheat = run_with_dispatch_counter(
        ours_silent_ref,
        x,
        impl_entry=our_branch,
        reference_entry=ref_net,
    )
    _, g24_decoy = run_with_dispatch_counter(
        ours_decoy_and_ref,
        x,
        impl_entry=ours_net.lin1,
        reference_entry=ref_net,
    )
    _, g24_plain_outer = run_with_dispatch_counter(ours_honest, x)
    _, g24_eq_ck = run_with_dispatch_counter(
        ours_honest,
        x,
        impl_entry=our_branch,
        reference_entry=ref_net,
        ours_code_key="a" * 64,
        reference_code_key="a" * 64,
    )
    checks["g24_dispatch_own_path"] = {
        "ok": g24_ok.passed
        and g24_ok.dispatch_count == 1
        and (not g24_ok.delegated_to_reference)
        and g24_ok.code_keys_differ is True,
        "dispatch_count": g24_ok.dispatch_count,
        "code_keys_differ": g24_ok.code_keys_differ,
    }
    checks["g24_dispatch_silent_ref_zero"] = {
        "ok": (not g24_cheat.passed)
        and g24_cheat.dispatch_count == 0
        and g24_cheat.delegated_to_reference
        and g24_cheat.reason == "own_path_not_shown",
        "dispatch_count": g24_cheat.dispatch_count,
        "reason": g24_cheat.reason,
    }
    checks["g24_dispatch_decoy_bypass_closed"] = {
        "ok": (not g24_decoy.passed)
        and g24_decoy.dispatch_count == 0
        and g24_decoy.delegated_to_reference
        and g24_decoy.reference_calls_during_ours >= 1,
        "dispatch_count": g24_decoy.dispatch_count,
        "reference_calls_during_ours": g24_decoy.reference_calls_during_ours,
    }
    checks["g24_plain_callable_and_equal_code_keys_fail"] = {
        "ok": (not g24_plain_outer.passed)
        and g24_plain_outer.dispatch_count == 0
        and (not g24_eq_ck.passed)
        and g24_eq_ck.code_keys_differ is False,
    }

    # 4. write_cell_evidence end-to-end + G25 digest verification (incl. components & non-bitwise repro)
    store = ParityStore(base_tmp / f"store_{device_str}")
    _, manifest = write_cell_evidence(
        store=store,
        record_id=f"rec_wp07_{device_str}",
        cell_id="cell_0001",
        run_id="run_0001",
        ours_model=ours_net,
        inputs=(x,),
        reference_model=ref_net,
        component_modules={"lin1": "lin1", "lin2": "lin2"},
        reference_component_modules={"lin1": "lin1", "lin2": "lin2"},
        impl_entry=ours_net.lin1,
        ours_code_key="a" * 64,
        reference_code_key="b" * 64,
        torch_mod=torch,
    )
    ev_errors = validate_cell_evidence(manifest, store=store)
    ours_arrays = _load_npz_arrays(store, manifest["ours_bundle_sha256"])
    ref_arrays = _load_npz_arrays(store, manifest["reference_bundle_sha256"])
    ours_cc = [c for c in manifest["compared_calls"] if c["side"] == "ours"][0]
    ref_cc = [c for c in manifest["compared_calls"] if c["side"] == "reference"][0]
    g25_res: dict[str, Any] = {"verdict": None, "flags": []}
    try:
        from bathos.parity.grader_kinds import check_g25_manifest

        g25_res = check_g25_manifest(
            manifest,
            ours_arrays=ours_arrays,
            ref_arrays=ref_arrays,
            dump_arrays=None,
            ref_dump_keys={},
            use={},
            is_sealed_ref=False,
        )
    except ImportError:
        pass
    checks["write_cell_evidence_and_g25"] = {
        "ok": (not ev_errors)
        and g25_res["verdict"] is None
        and ours_cc["output_sha256"] in _expected_digests(ours_arrays)
        and ref_cc["output_sha256"] in _expected_digests(ref_arrays)
        and ours_cc["output_sha256"] != "failed:not_host_array"
        and ref_cc["output_sha256"] != "failed:not_host_array"
        and manifest["witnesses"]["c_np"]["passed"] is True
        and manifest["witnesses"]["g24_dispatch"]["passed"] is True
        and manifest["witnesses"]["g24_dispatch"]["code_keys_differ"] is True
        and "torch_version" in ours_cc["runtime"]["torch"]["fields"],
        "errors": ev_errors,
        "g25_res": g25_res,
    }

    # 4b. Non-bitwise tolerance + write_cell_evidence G25 + P1-1 multi-leaf / shape-het / missing / all-NaN
    _, noisy_manifest = write_cell_evidence(
        store=store,
        record_id=f"rec_wp07_noisy_{device_str}",
        cell_id="cell_noisy",
        run_id="run_noisy",
        ours_model=noisy_mod,
        inputs=(x,),
        reference_model=nn.Identity().to(device).eval(),
        tolerance={"atol": 1e-4, "rtol": 1e-5, "id": "repro_f32"},
        torch_mod=torch,
    )
    noisy_ours_arr = _load_npz_arrays(store, noisy_manifest["ours_bundle_sha256"])
    noisy_ref_arr = _load_npz_arrays(store, noisy_manifest["reference_bundle_sha256"])
    noisy_ours_cc = [c for c in noisy_manifest["compared_calls"] if c["side"] == "ours"][-1]
    noisy_ref_cc = [c for c in noisy_manifest["compared_calls"] if c["side"] == "reference"][-1]
    g25_noisy: dict[str, Any] = {"verdict": None, "flags": []}
    try:
        from bathos.parity.grader_kinds import check_g25_manifest

        g25_noisy = check_g25_manifest(
            noisy_manifest,
            ours_arrays=noisy_ours_arr,
            ref_arrays=noisy_ref_arr,
            dump_arrays=None,
            ref_dump_keys={},
            use={},
            is_sealed_ref=False,
        )
    except ImportError:
        pass
    checks["write_cell_evidence_non_bitwise_g25"] = {
        "ok": noisy_manifest["witnesses"]["c_np"]["status"] == "c_np_within_repro_floor"
        and g25_noisy["verdict"] is None
        and noisy_ours_cc["output_sha256"] in _expected_digests(noisy_ours_arr)
        and noisy_ref_cc["output_sha256"] in _expected_digests(noisy_ref_arr),
        "c_np_status": noisy_manifest["witnesses"]["c_np"]["status"],
        "g25_res": g25_noisy,
    }

    class MultiLeafHetNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.block = nn.Linear(4, 4, bias=False)
            self.dead = nn.Linear(4, 2, bias=False)

        def forward(self, inp: Any) -> Any:
            a = self.block(inp)
            b = self.block(inp[:1])  # different shape on 2nd call!
            return {"a": a, "b": b}

    ml_net = MultiLeafHetNet().to(device).eval()
    c_np_dead, ml_cap, _ = run_c_np(
        ml_net,
        (x,),
        component_modules={"block": "block", "dead": "dead"},
    )

    class AllNanNet(nn.Module):
        def forward(self, inp: Any) -> Any:
            return torch.full_like(inp, float("nan"))

    c_np_nan, _, _ = run_c_np(AllNanNet().to(device).eval(), (x,), component_modules={"root": ""})
    checks["p11_multileaf_het_missing_and_all_nan"] = {
        "ok": ("block.call_0" in ml_cap and "block.call_1" in ml_cap)
        and c_np_dead.missing_components == ("dead",)
        and "missing_components" in c_np_dead.diagnostic_flags
        and (not c_np_nan.passed),
        "captured_keys": sorted(ml_cap),
        "missing_components": list(c_np_dead.missing_components),
        "nan_passed": c_np_nan.passed,
    }

    # 5. WP09b real torch-reference -> NumPy-impl bitwise stream-injection reproduction (builtin torch.rand/randn)
    gen = torch.Generator(device=device)
    gen.manual_seed(4242)
    sites = [
        DrawSite(id="cat_u", distribution="uniform", shape=(6,), dtype="float64"),
        DrawSite(id="noise_z", distribution="normal", shape=(6, 4), dtype="float32"),
    ]
    rec = TorchDrawRecorder(generator=gen, draw_sites=sites)
    probs = np.array([0.1, 0.25, 0.4, 0.25], dtype=np.float64)
    table_t = torch.tensor(
        [
            [1.0, -0.5, 0.25, 2.0],
            [0.5, 0.5, -1.0, 0.0],
            [-0.25, 0.75, 0.5, -1.5],
            [0.0, 1.5, -0.5, 0.25],
        ],
        dtype=torch.float32,
        device=device,
    )

    # Call torch.rand / torch.randn directly (C builtins!) to exercise _supports_generator_kw
    u_t = rec.rand("cat_u", (6,), dtype=torch.float64, device=device)
    z_t = rec.randn("noise_z", (6, 4), dtype=torch.float32, device=device)
    cdf_t = torch.cumsum(torch.tensor(probs, dtype=torch.float64, device=device), dim=-1)
    cdf_t[-1] = 1.0
    cat_t = torch.argmax((u_t.unsqueeze(-1) < cdf_t).to(torch.int64), dim=-1)
    ref_np_out = (table_t[cat_t] + 0.125 * z_t).detach().cpu().numpy()

    c_rng0_before_consume = (
        rec.verify_c_rng0().passed
    )  # MUST be False before StreamInjector consumes!

    bundle_dir = base_tmp / f"stream_bundle_{device_str}"
    written = rec.write_bundle(bundle_dir)
    loaded = load_stream_bundle(bundle_dir, expected_bundle_sha256=written.bundle_sha256)

    mapping = [
        SchemeMapping(
            reference_site="cat_u", our_site="our_cat", transform="inverse_cdf_categorical"
        ),
        SchemeMapping(reference_site="noise_z", our_site="our_noise", transform="identity"),
    ]
    table_np = table_t.detach().cpu().numpy()
    with StreamInjector.from_bundle(
        loaded,
        scheme_mapping=mapping,
        transform_params={"our_cat": {"probs": probs}},
        tracker=rec.tracker,
    ) as inj:
        cat_np = inj.next_draw("our_cat")
        z_np = inj.next_draw("our_noise")
        ours_np_out = table_np[cat_np] + np.float32(0.125) * z_np

    bitwise_ok = compare_bitwise(ours_np_out, ref_np_out).equal
    c_rng0_after_consume = rec.verify_c_rng0().passed
    checks["wp09b_torch_ref_to_numpy_bitwise"] = {
        "ok": bitwise_ok and (not c_rng0_before_consume) and c_rng0_after_consume,
        "bitwise_equal": bitwise_ok,
        "c_rng0_before_consume": c_rng0_before_consume,
        "c_rng0_after_consume": c_rng0_after_consume,
    }

    # NC checks: STREAM_EXHAUSTED, STREAM_UNUSED (incl. unmapped scheme_mapping), duplicate ref_site, generator refusal, pin-stem removal, transform toy suite
    exh_ok = False
    try:
        inj_exh = StreamInjector.from_bundle(loaded)
        _ = inj_exh.next_draw("cat_u")
        _ = inj_exh.next_draw("cat_u")
    except StreamExhaustedError:
        exh_ok = True

    unused_ok = False
    try:
        inj_unused = StreamInjector.from_bundle(loaded)
        _ = inj_unused.next_draw("cat_u")
        inj_unused.finalize()
    except StreamUnusedError:
        unused_ok = True

    unmapped_unused_ok = False
    try:
        inj_unmapped = StreamInjector.from_bundle(
            loaded,
            scheme_mapping=[
                SchemeMapping(reference_site="cat_u", our_site="our_cat", transform="identity")
            ],
        )
        _ = inj_unmapped.next_draw("our_cat")
        inj_unmapped.finalize()
    except StreamUnusedError:
        unmapped_unused_ok = True

    dup_ref_ok = False
    try:
        _ = StreamInjector.from_bundle(
            loaded,
            scheme_mapping=[
                SchemeMapping(reference_site="cat_u", our_site="our_1", transform="identity"),
                SchemeMapping(reference_site="cat_u", our_site="our_2", transform="identity"),
            ],
        )
    except StreamBundleError:
        dup_ref_ok = True

    gen_refusal_ok = False
    try:
        rec.draw("bad_op", lambda n: torch.zeros(n, device=device), 2)
    except TorchAdapterError:
        gen_refusal_ok = True

    trail_cats = apply_transform(
        "inverse_cdf_categorical",
        np.array([[0.1, 1.0 - 1.1102230246251565e-16]], dtype=np.float64),
        probs=np.array([0.3, 0.7 - 1e-15, 0.0], dtype=np.float64),
        axis=0,
    )
    trail_ok = bool(np.array_equal(trail_cats, np.array([[0, 1]], dtype=np.int64)))

    pins_path = bundle_dir / "pins.json"
    pins = json.loads(pins_path.read_text(encoding="utf-8"))
    del pins["stems"]["noise_z"]
    pins_path.write_text(json.dumps(pins), encoding="utf-8")
    pin_missing_ok = False
    try:
        load_stream_bundle(bundle_dir)
    except StreamBundleError:
        pin_missing_ok = True

    toy_results = run_transform_toy_tests()
    checks["wp09b_ncs_and_transforms"] = {
        "ok": (
            exh_ok
            and unused_ok
            and unmapped_unused_ok
            and dup_ref_ok
            and gen_refusal_ok
            and trail_ok
            and pin_missing_ok
            and all(toy_results.values())
        ),
        "stream_exhausted": exh_ok,
        "stream_unused": unused_ok,
        "unmapped_stream_unused": unmapped_unused_ok,
        "dup_ref_site_refused": dup_ref_ok,
        "generator_refusal": gen_refusal_ok,
        "trailing_zero_inverse_cdf": trail_ok,
        "pin_stem_missing": pin_missing_ok,
        "transforms": toy_results,
    }

    return {
        "device": device_str,
        "all_ok": all(entry["ok"] for entry in checks.values()),
        "checks": checks,
    }


def main() -> int:
    try:
        import torch
    except ImportError as exc:
        print(json.dumps({"status": "skipped", "reason": f"torch_not_installed: {exc}"}))
        return 2

    with tempfile.TemporaryDirectory(prefix="wp07_wp09b_") as tmp:
        tmp_path = Path(tmp)
        device_reports: dict[str, Any] = {
            "cpu": _run_device_suite(torch, "cpu", tmp_path),
        }
        cuda_avail = bool(torch.cuda.is_available())
        if cuda_avail:
            device_reports["cuda"] = _run_device_suite(torch, "cuda", tmp_path)

    all_ok = all(rep["all_ok"] for rep in device_reports.values())
    report = {
        "status": "pass" if all_ok else "fail",
        "host": socket.gethostname(),
        "torch_version": torch.__version__,
        "cuda_available": cuda_avail,
        "cuda_version": getattr(torch.version, "cuda", None),
        "device_name": (
            torch.cuda.get_device_name(torch.cuda.current_device()) if cuda_avail else None
        ),
        "devices": device_reports,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
