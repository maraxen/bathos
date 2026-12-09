#!/usr/bin/env python3
"""Pre-registered WP35d promotion evaluation experiment for PF2.

Evaluates the non-implementer PF2 corpus (``G03``, ``G05``, ``G26``, ``run_start_anchoring``,
``union_gate``) through ``bathos.parity.gate_evaluators.pf2.run_pf2_promotion``:
1. Dry-run promotion pass (``min_owner_confirmed_* = 0``) to verify pooled 95% Clopper-Pearson
   bounds (>= 0.90), mutation score (1.0), per-gate exercised pos/neg counts (>= 3 / >= 1),
   zero misses, and ``cisternal shadow check`` readiness.
2. Live fail-closed check (``dry_run=False``) confirming ``insufficient_owner_confirmed`` while
   committed fixtures carry ``label_source = "at_work"``.

Pre-registered sidecar: ``scripts/experiments/promote_pf2.bth.toml``
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = WORKSPACE_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from bathos.parity.gate_evaluators.pf2 import run_pf2_promotion  # noqa: E402


def run_experiment(
    *,
    repo_root: Path = WORKSPACE_ROOT,
    mode_state_dir: Path | None = None,
    shadow_root: Path | None = None,
) -> dict[str, Any]:
    """Run dry-run and live fail-closed PF2 evaluations and return schema-matching metrics."""
    ms_dir = mode_state_dir or (repo_root / ".praxia" / "mode_state")
    with tempfile.TemporaryDirectory(prefix="bth_promote_pf2_") as tmp_str:
        base_tmp = Path(shadow_root) if shadow_root is not None else Path(tmp_str)
        dry_report = run_pf2_promotion(
            repo_root=repo_root,
            mode_state_dir=ms_dir,
            shadow_log_dir=base_tmp / "dry_run_shadow",
            dry_run=True,
            min_owner_confirmed_pos=0,
            min_owner_confirmed_neg=0,
        )
        live_report = run_pf2_promotion(
            repo_root=repo_root,
            mode_state_dir=ms_dir,
            shadow_log_dir=base_tmp / "live_shadow",
            dry_run=False,
        )

    min_ex_pos = min((g.exercised_positives for g in dry_report.gate_results), default=0)
    min_ex_neg = min((g.exercised_negatives for g in dry_report.gate_results), default=0)
    total_misses = sum(g.misses for g in dry_report.gate_results)
    all_eligible = all(g.eligible_to_promote for g in dry_report.gate_results)
    live_reason = ",".join(live_report.refusal_codes) if live_report.refusal_codes else "cleared"

    return {
        "family": dry_report.family,
        "n_positives": dry_report.n_positives,
        "n_negatives": dry_report.n_negatives,
        "tp": dry_report.tp,
        "fp": dry_report.fp,
        "tn": dry_report.tn,
        "fn": dry_report.fn,
        "mutation_score": float(dry_report.mutation_score or 0.0),
        "precision_cp_lower": float(dry_report.precision_cp_lower or 0.0),
        "recall_cp_lower": float(dry_report.recall_cp_lower or 0.0),
        "min_exercised_positives": min_ex_pos,
        "min_exercised_negatives": min_ex_neg,
        "total_gate_misses": total_misses,
        "pooled_cleared": dry_report.pooled_cleared,
        "all_gates_eligible_dry_run": all_eligible,
        "live_fail_closed_reason": live_reason,
        "gate_breakdown": [
            {
                "gate_id": g.gate_id,
                "exercised_positives": g.exercised_positives,
                "exercised_negatives": g.exercised_negatives,
                "misses": g.misses,
                "eligible_to_promote": g.eligible_to_promote,
                "cisternal_exit_code": g.cisternal_exit_code,
                "cisternal_metrics": g.cisternal_metrics,
            }
            for g in dry_report.gate_results
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run WP35d PF2 parity gate-family promotion check.")
    parser.add_argument("--repo-root", type=Path, default=WORKSPACE_ROOT)
    parser.add_argument("--mode-state-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--live", action="store_true", help="Run live owner_confirmed check only.")
    args = parser.parse_args(argv)

    ms_dir = args.mode_state_dir.resolve() if args.mode_state_dir else None
    if args.live:
        resolved_root = args.repo_root.resolve()
        resolved_ms = ms_dir or (resolved_root / ".praxia" / "mode_state")
        with tempfile.TemporaryDirectory(prefix="bth_promote_pf2_live_") as tmp_str:
            live_report = run_pf2_promotion(
                repo_root=resolved_root,
                mode_state_dir=resolved_ms,
                shadow_log_dir=Path(tmp_str) / "live_shadow",
                dry_run=False,
            )
        summary = {
            "family": live_report.family,
            "n_positives": live_report.n_positives,
            "n_negatives": live_report.n_negatives,
            "tp": live_report.tp,
            "fp": live_report.fp,
            "tn": live_report.tn,
            "fn": live_report.fn,
            "mutation_score": float(live_report.mutation_score or 0.0),
            "precision_cp_lower": float(live_report.precision_cp_lower or 0.0),
            "recall_cp_lower": float(live_report.recall_cp_lower or 0.0),
            "min_exercised_positives": min((g.exercised_positives for g in live_report.gate_results), default=0),
            "min_exercised_negatives": min((g.exercised_negatives for g in live_report.gate_results), default=0),
            "total_gate_misses": sum(g.misses for g in live_report.gate_results),
            "pooled_cleared": live_report.pooled_cleared,
            "all_gates_eligible_dry_run": all(g.eligible_to_promote for g in live_report.gate_results),
            "live_fail_closed_reason": ",".join(live_report.refusal_codes) if live_report.refusal_codes else "cleared",
        }
    else:
        summary = run_experiment(
            repo_root=args.repo_root.resolve(),
            mode_state_dir=ms_dir,
        )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    bth_results_path = os.environ.get("BTH_RESULTS_PATH")
    if bth_results_path:
        schema_keys = (
            "family",
            "n_positives",
            "n_negatives",
            "tp",
            "fp",
            "tn",
            "fn",
            "mutation_score",
            "precision_cp_lower",
            "recall_cp_lower",
            "min_exercised_positives",
            "min_exercised_negatives",
            "total_gate_misses",
            "pooled_cleared",
            "all_gates_eligible_dry_run",
            "live_fail_closed_reason",
        )
        Path(bth_results_path).write_text(
            json.dumps({k: summary[k] for k in schema_keys}, indent=2) + "\n",
            encoding="utf-8",
        )

    print(json.dumps(summary, indent=2))
    return 0 if summary["pooled_cleared"] and summary["all_gates_eligible_dry_run"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
