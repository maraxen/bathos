#!/usr/bin/env python3
"""Pre-registered WP35e PF3 gate-family promotion evaluator script.

Pre-registered sidecar: scripts/experiments/promote_pf3.bth.toml
Evaluates all 13 PF3 gates (G04, G06, G10, G11, G12, G13, G14, G15, G19, G21, G23, G24, G25)
over tests/gates/PF3/corpus/{positive,negative} using live bathos gate entry points.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

workspace_root = Path(__file__).resolve().parents[2]
if str(workspace_root / "src") not in sys.path:
    sys.path.insert(0, str(workspace_root / "src"))

from bathos.parity.gate_evaluators.pf3 import PF3_GATES, run_pf3_promotion  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate WP35e PF3 parity gate-family promotion.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run dry-run evaluation without requiring owner_confirmed >= 5+5.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run live owner_confirmed check (default behavior).",
    )
    parser.add_argument(
        "--shadow-log-dir",
        type=Path,
        default=None,
        help="Fresh directory for cisternal shadow telemetry.",
    )
    parser.add_argument("--json", action="store_true", help="Print full JSON report to stdout.")
    args = parser.parse_args(argv)

    tmp_ctx = (
        tempfile.TemporaryDirectory(prefix="promote_pf3_shadow_")
        if args.shadow_log_dir is None
        else None
    )
    try:
        shadow_dir = Path(tmp_ctx.name) if tmp_ctx is not None else args.shadow_log_dir
        assert shadow_dir is not None
        report = run_pf3_promotion(
            repo_root=workspace_root,
            shadow_log_dir=shadow_dir,
            dry_run=args.dry_run,
        )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    eligible_gates = sum(1 for g in report.gate_results if g.eligible_to_promote)
    cisternal_permitted_gates = sum(
        1 for g in report.gate_results if g.cisternal_promotion_permitted
    )
    payload = {
        "n_positives": int(report.n_positives),
        "n_negatives": int(report.n_negatives),
        "tp": int(report.tp),
        "fp": int(report.fp),
        "tn": int(report.tn),
        "fn": int(report.fn),
        "precision_cp_lower": round(float(report.precision_cp_lower or 0.0), 6),
        "recall_cp_lower": round(float(report.recall_cp_lower or 0.0), 6),
        "mutation_score": round(float(report.mutation_score or 0.0), 6),
        "gates_cisternal_permitted": int(cisternal_permitted_gates),
        "gates_eligible": int(eligible_gates),
        "dry_run": bool(report.dry_run),
    }

    bth_results_path = os.environ.get("BTH_RESULTS_PATH")
    if bth_results_path:
        Path(bth_results_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"PF3 Promotion Report (dry_run={report.dry_run})")
        print(
            f"  Corpus: {report.n_positives} pos, {report.n_negatives} neg "
            f"(owner_confirmed={report.owner_confirmed_positives}+{report.owner_confirmed_negatives})"
        )
        print(
            f"  Pooled: TP={report.tp} FP={report.fp} TN={report.tn} FN={report.fn} "
            f"mutation_score={report.mutation_score}"
        )
        print(
            f"  95% CP Lower Bounds: precision={payload['precision_cp_lower']:.4f}, "
            f"recall={payload['recall_cp_lower']:.4f}"
        )
        print(f"  Refusal codes: {report.refusal_codes}")
        print(
            f"  Cisternal permitted: {cisternal_permitted_gates}/{len(PF3_GATES)} | "
            f"Eligible gates: {eligible_gates}/{len(PF3_GATES)}"
        )
        for g in report.gate_results:
            print(
                f"    {g.gate_id:4s}: ex_pos={g.exercised_positives} ex_neg={g.exercised_negatives} "
                f"misses={g.misses} cisternal_exit={g.cisternal_exit_code} eligible={g.eligible_to_promote}"
            )

    if args.dry_run:
        ok = (
            payload["precision_cp_lower"] >= 0.90
            and payload["recall_cp_lower"] >= 0.90
            and payload["mutation_score"] == 1.0
            and cisternal_permitted_gates == len(PF3_GATES)
            and all(
                g.misses == 0 and g.exercised_positives >= 3 and g.exercised_negatives >= 1
                for g in report.gate_results
            )
        )
        return 0 if ok else 1
    return 0 if (report.pooled_cleared and eligible_gates == len(PF3_GATES)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
