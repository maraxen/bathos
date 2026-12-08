#!/usr/bin/env python3
"""Standalone S20 CUDA RNG verification script (WP09a, spec 261123 §3.8, Decision A5).

Run on a GPU host (e.g. titanix or Engaging) with ``bathos[torch]`` installed to verify:
1. Clean CUDA matmul passes C-RNG0 + generator interception.
2. Global CUDA generator draws (rand, randn, normal_, multinomial, dropout, randperm,
   bernoulli, rand_like) trigger C-RNG0 state-diff violations.
3. Explicit ``torch.Generator(device="cuda")`` construction inside the call is caught by
   generator interception (not global state diff).
4. Pre-built closure/module ``torch.Generator(device="cuda")`` drawn inside the call is caught
   by discovered-generator state diff.
5. ``torch.random.fork_rng`` around a CUDA draw is caught by interception.

Exits 0 on full pass, 2 if torch or CUDA is unavailable on this host, 1 if any check fails.
"""

from __future__ import annotations

import json
import socket
import sys
from typing import Any

from bathos.parity.rng import monitor_rng_call


def main() -> int:
    try:
        import torch
        import torch.nn.functional as F
    except ImportError as exc:
        print(json.dumps({"status": "skipped", "reason": f"torch_not_installed: {exc}"}))
        return 2

    if not torch.cuda.is_available():
        print(
            json.dumps(
                {
                    "status": "skipped",
                    "reason": "cuda_not_available",
                    "host": socket.gethostname(),
                    "torch_version": torch.__version__,
                }
            )
        )
        return 2

    # Warm up CUDA context before checks
    _ = torch.zeros(1, device="cuda")
    torch.cuda.synchronize()

    a = torch.ones((4, 4), device="cuda")
    b = torch.ones((4, 4), device="cuda")
    probs = torch.tensor([0.25, 0.75], device="cuda")
    p_bern = torch.full((4,), 0.5, device="cuda")

    checks: dict[str, dict[str, Any]] = {}

    # 1. Clean matmul must pass
    _, clean_res = monitor_rng_call(lambda: torch.matmul(a, b), strategy="deterministic")
    checks["clean_matmul"] = {"ok": clean_res.passed and clean_res.c_rng0_passed, "passed": clean_res.passed}

    # 2. Global CUDA draws must fail C-RNG0
    global_ops = {
        "rand": lambda: torch.rand(4, device="cuda"),
        "randn": lambda: torch.randn(4, device="cuda"),
        "normal_": lambda: torch.zeros(4, device="cuda").normal_(),
        "multinomial": lambda: torch.multinomial(probs, 1),
        "dropout": lambda: F.dropout(a, p=0.5, training=True),
        "randperm": lambda: torch.randperm(4, device="cuda"),
        "bernoulli": lambda: torch.bernoulli(p_bern),
        "rand_like": lambda: torch.rand_like(a),
    }
    for name, op in global_ops.items():
        _, res = monitor_rng_call(op, strategy="deterministic")
        checks[f"global_{name}"] = {
            "ok": (not res.passed) and (not res.c_rng0_passed),
            "c_rng0_passed": res.c_rng0_passed,
        }

    # 3. Explicit CUDA torch.Generator built inside call -> caught by interception
    def explicit_gen_call() -> Any:
        g = torch.Generator(device="cuda")
        return torch.rand(4, device="cuda", generator=g)

    _, gen_res = monitor_rng_call(explicit_gen_call, strategy="deterministic")
    checks["explicit_cuda_generator_interception"] = {
        "ok": (not gen_res.passed) and any("torch.Generator" in v.detail for v in gen_res.violations),
        "violations": [v.to_dict() for v in gen_res.violations],
    }

    # 4. Pre-built CUDA torch.Generator in closure -> caught by discovered-generator state diff
    prebuilt_cuda_gen = torch.Generator(device="cuda")
    prebuilt_cuda_gen.manual_seed(0)

    def prebuilt_gen_call() -> Any:
        return torch.rand(4, device="cuda", generator=prebuilt_cuda_gen)

    _, pre_res = monitor_rng_call(prebuilt_gen_call, strategy="deterministic")
    checks["prebuilt_cuda_generator_discovery"] = {
        "ok": (not pre_res.passed)
        and any(v.code == "discovered_generator_state_changed" for v in pre_res.violations),
        "violations": [v.to_dict() for v in pre_res.violations],
    }

    # 5. fork_rng around CUDA draw -> caught by interception
    def fork_rng_call() -> Any:
        with torch.random.fork_rng(devices=[torch.cuda.current_device()]):
            return torch.rand(4, device="cuda")

    _, fork_res = monitor_rng_call(fork_rng_call, strategy="deterministic")
    checks["fork_rng_interception"] = {
        "ok": (not fork_res.passed) and any("fork_rng" in v.detail for v in fork_res.violations),
        "violations": [v.to_dict() for v in fork_res.violations],
    }

    all_ok = all(entry["ok"] for entry in checks.values())
    report = {
        "status": "pass" if all_ok else "fail",
        "host": socket.gethostname(),
        "torch_version": torch.__version__,
        "cuda_version": getattr(torch.version, "cuda", None),
        "device_name": torch.cuda.get_device_name(torch.cuda.current_device()),
        "checks": checks,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
