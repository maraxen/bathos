#!/usr/bin/env python3
"""Pre-registered WP35f PF4 gate-family promotion experiment.

Evaluates ``PF4`` (``G07``, ``G22``, ``env_completeness``, ``blast_radius_propagation``)
against the committed non-implementer corpus in ``tests/gates/PF4/corpus`` using
:func:`bathos.parity.gate_evaluators.pf4.run_pf4_promotion` and prints the §7.7 summary
and per-gate attribution/cisternal metrics. Never modifies ``.praxia/mode_state/*.toml``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from bathos.parity.gate_evaluators.pf4 import run_pf4_promotion  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run WP35f PF4 gate-family promotion evaluation.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Allow at_work labels without >=5+5 owner_confirmed labels to verify technical thresholds.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run live owner_confirmed promotion check (default behavior).",
    )
    parser.add_argument(
        "--shadow-log-dir",
        type=Path,
        default=None,
        help="Fresh directory for cisternal shadow telemetry (defaults to an isolated temp dir).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON FamilyPromotionReport + summary fields.",
    )
    args = parser.parse_args(argv)

    def _run(sdir: Path) -> int:
        report = run_pf4_promotion(
            repo_root=_REPO_ROOT,
            shadow_log_dir=sdir,
            dry_run=bool(args.dry_run),
        )
        min_ex_pos = min((g.exercised_positives for g in report.gate_results), default=0)
        min_ex_neg = min((g.exercised_negatives for g in report.gate_results), default=0)
        all_eligible = all(g.eligible_to_promote for g in report.gate_results)
        summary = {
            "n_positives": report.n_positives,
            "n_negatives": report.n_negatives,
            "tp": report.tp,
            "fp": report.fp,
            "tn": report.tn,
            "fn": report.fn,
            "precision_cp_lower": float(report.precision_cp_lower or 0.0),
            "recall_cp_lower": float(report.recall_cp_lower or 0.0),
            "mutation_score": float(report.mutation_score or 0.0),
            "min_exercised_positives": min_ex_pos,
            "min_exercised_negatives": min_ex_neg,
            "pooled_cleared": report.pooled_cleared,
            "all_gates_eligible": all_eligible,
        }
        bth_results_path = os.environ.get("BTH_RESULTS_PATH")
        if bth_results_path:
            Path(bth_results_path).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps({"summary": {**summary, "refusal_codes": report.refusal_codes}, "report": report.to_dict()}, indent=2, sort_keys=True))
        else:
            print(
                f"PF4 ({'dry_run' if args.dry_run else 'live'}): "
                f"n_pos={report.n_positives} n_neg={report.n_negatives} "
                f"TP={report.tp} FP={report.fp} TN={report.tn} FN={report.fn} "
                f"CP_prec={report.precision_cp_lower:.4f} CP_rec={report.recall_cp_lower:.4f} "
                f"mutation={report.mutation_score:.4f} pooled_cleared={report.pooled_cleared}"
            )
            if report.refusal_codes:
                print(f"Refusals: {', '.join(report.refusal_codes)}")
            for g in report.gate_results:
                print(
                    f"  {g.gate_id:25s} ex_pos={g.exercised_positives:2d} ex_neg={g.exercised_negatives:2d} "
                    f"misses={g.misses} cisternal_exit={g.cisternal_exit_code} eligible={g.eligible_to_promote}"
                )
        return 0 if (report.pooled_cleared and all_eligible) else 1

    if args.shadow_log_dir is not None:
        return _run(args.shadow_log_dir)
    with tempfile.TemporaryDirectory(prefix="bth_wp35f_pf4_promo_") as tmp:
        return _run(Path(tmp) / "shadow")


if __name__ == "__main__":
    raise SystemExit(main())
