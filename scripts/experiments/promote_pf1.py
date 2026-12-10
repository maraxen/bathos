#!/usr/bin/env python3
"""Pre-registered WP35c PF1 gate-family promotion evaluation experiment.

Pre-registered sidecar: ``scripts/experiments/promote_pf1.bth.toml``.
Evaluates the committed non-implementer ``PF1`` corpus via
:func:`bathos.parity.gate_evaluators.pf1.run_pf1_promotion` without modifying
``.praxia/mode_state/parity.*.toml`` files.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

workspace_root = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(workspace_root / "src"))

from bathos.parity.gate_evaluators.pf1 import run_pf1_promotion  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run WP35c PF1 parity gate-family promotion evaluation.")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate in dry-run mode (default: True if not --live).")
    parser.add_argument("--live", action="store_true", help="Run live owner_confirmed check (expected to fail closed on at_work corpus).")
    parser.add_argument("--json", action="store_true", dest="json_out", help="Emit full FamilyPromotionReport JSON.")
    args = parser.parse_args(argv)

    dry_run = not args.live if (args.live or args.dry_run) else True
    shadow_dir = Path(tempfile.mkdtemp(prefix="bth_exp_pf1_shadow_")).resolve()
    try:
        report = run_pf1_promotion(
            repo_root=workspace_root,
            shadow_log_dir=shadow_dir,
            dry_run=dry_run,
        )
    finally:
        shutil.rmtree(shadow_dir, ignore_errors=True)

    total_misses = report.fp + report.fn + sum(g.misses for g in report.gate_results)
    min_ex_pos = min((g.exercised_positives for g in report.gate_results), default=0)
    min_ex_neg = min((g.exercised_negatives for g in report.gate_results), default=0)
    eligible_count = sum(1 for g in report.gate_results if g.eligible_to_promote)

    results_payload = {
        "family": report.family,
        "n_positives": int(report.n_positives),
        "n_negatives": int(report.n_negatives),
        "tp": int(report.tp),
        "fp": int(report.fp),
        "tn": int(report.tn),
        "fn": int(report.fn),
        "total_misses": int(total_misses),
        "precision_cp_lower": round(float(report.precision_cp_lower or 0.0), 6),
        "recall_cp_lower": round(float(report.recall_cp_lower or 0.0), 6),
        "mutation_score": round(float(report.mutation_score or 0.0), 6),
        "min_exercised_positives": int(min_ex_pos),
        "min_exercised_negatives": int(min_ex_neg),
        "eligible_gates_count": int(eligible_count),
        "dry_run": bool(dry_run),
    }

    if args.json_out:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"PF1 promotion evaluation (dry_run={dry_run})")
        print(
            f"Corpus: n_pos={report.n_positives}, n_neg={report.n_negatives}, "
            f"owner_confirmed=({report.owner_confirmed_positives}, {report.owner_confirmed_negatives})"
        )
        print(
            f"Pooled: TP={report.tp}, FP={report.fp}, TN={report.tn}, FN={report.fn}, "
            f"CP_prec={results_payload['precision_cp_lower']:.4f}, "
            f"CP_rec={results_payload['recall_cp_lower']:.4f}, "
            f"mutation_score={results_payload['mutation_score']:.4f}"
        )
        print(f"Refusal codes: {report.refusal_codes}")
        for g in report.gate_results:
            w_prec = g.cisternal_metrics.get("precision_ci_lower")
            w_rec = g.cisternal_metrics.get("recall_ci_lower")
            print(
                f"  {g.gate_id:<22} ex_pos={g.exercised_positives} ex_neg={g.exercised_negatives} "
                f"misses={g.misses} cisternal_exit={g.cisternal_exit_code} "
                f"wilson_ci=({w_prec}, {w_rec}) eligible={g.eligible_to_promote}"
            )

    bth_results_path = os.environ.get("BTH_RESULTS_PATH")
    if bth_results_path:
        Path(bth_results_path).write_text(json.dumps(results_payload, indent=2), encoding="utf-8")

    metrics_ok = (
        results_payload["precision_cp_lower"] >= 0.90
        and results_payload["recall_cp_lower"] >= 0.90
        and results_payload["mutation_score"] == 1.0
        and total_misses == 0
        and min_ex_pos >= 3
        and min_ex_neg >= 1
    )
    if args.live:
        return 0 if (metrics_ok and report.pooled_cleared and eligible_count == len(report.gate_results)) else 1
    return 0 if metrics_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
