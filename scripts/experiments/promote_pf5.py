#!/usr/bin/env python3
"""Pre-registered WP35g PF5 gate-family promotion evaluation experiment.

Sidecar: ``scripts/experiments/promote_pf5.bth.toml``

Runs ``bathos.parity.gate_evaluators.pf5.run_pf5_promotion`` over the
committed ``tests/gates/PF5/corpus`` fixtures without mutating
``.praxia/mode_state/parity.*.toml`` or fabricating ``owner_confirmed`` labels.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

workspace_root = Path(__file__).resolve().parent.parent.parent
if str(workspace_root / "src") not in sys.path:
    sys.path.insert(0, str(workspace_root / "src"))

from bathos.parity.gate_evaluators.pf5 import run_pf5_promotion  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    """Execute PF5 promotion evaluation and emit pre-registered result JSON."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run evaluation in dry-run diagnostic mode (refusal codes still reported).",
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
        help="Optional fresh directory to retain shadow telemetry JSONL files.",
    )
    args = parser.parse_args(argv)

    report = run_pf5_promotion(
        repo_root=workspace_root,
        shadow_log_dir=args.shadow_log_dir,
        dry_run=args.dry_run,
    )
    eligible_count = sum(1 for g in report.gate_results if g.eligible_to_promote)
    summary = {
        "n_positives": report.n_positives,
        "n_negatives": report.n_negatives,
        "owner_confirmed_positives": report.owner_confirmed_positives,
        "owner_confirmed_negatives": report.owner_confirmed_negatives,
        "tp": report.tp,
        "fp": report.fp,
        "tn": report.tn,
        "fn": report.fn,
        "precision": report.precision if report.precision is not None else 0.0,
        "recall": report.recall if report.recall is not None else 0.0,
        "precision_cp_lower": (
            report.precision_cp_lower if report.precision_cp_lower is not None else 0.0
        ),
        "recall_cp_lower": (
            report.recall_cp_lower if report.recall_cp_lower is not None else 0.0
        ),
        "mutation_score": report.mutation_score if report.mutation_score is not None else 0.0,
        "pooled_cleared": report.pooled_cleared,
        "n_eligible_gates": eligible_count,
        "refusal_codes": list(report.refusal_codes),
        "gates": [
            {
                "gate_id": g.gate_id,
                "exercised_positives": g.exercised_positives,
                "exercised_negatives": g.exercised_negatives,
                "misses": g.misses,
                "eligible_to_promote": g.eligible_to_promote,
                "cisternal_exit_code": g.cisternal_exit_code,
                "cisternal_promotion_permitted": g.cisternal_promotion_permitted,
                "blocking_reasons": list(g.blocking_reasons),
            }
            for g in report.gate_results
        ],
    }
    bth_results_path = os.environ.get("BTH_RESULTS_PATH")
    if bth_results_path:
        schema_keys = (
            "n_positives",
            "n_negatives",
            "owner_confirmed_positives",
            "owner_confirmed_negatives",
            "tp",
            "fp",
            "tn",
            "fn",
            "precision",
            "recall",
            "precision_cp_lower",
            "recall_cp_lower",
            "mutation_score",
            "pooled_cleared",
            "n_eligible_gates",
        )
        Path(bth_results_path).write_text(
            json.dumps({k: summary[k] for k in schema_keys}, indent=2) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if (report.pooled_cleared and eligible_count == len(report.gate_results)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
