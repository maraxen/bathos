"""Debt #4342: e-values and the contradicted-citation check use the pass-direction rule.

`derive_pass_labels` counts every non-residual declared label as pass-direction, so a
non-residual `[outcomes.fail]` got the pass e-value. The evidence paths now use
`is_pass_direction_outcome` (via `pass_direction_labels`).

Deliberately NOT changed here (owner decision, until after the campaign): `is_failure_outcome`
and the post-mortem reminders it opens. `test_is_failure_outcome_pinned_debt_4342` pins that
behaviour so a later change is visible.
"""

from __future__ import annotations

import uuid

import duckdb
import pytest

from bathos.campaigns import add_run_to_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.schema import Run
from bathos.sidecar import ControlsBlock, OutcomeSpec, Sidecar, SidecarKind, compute_evalue

NULL, ALT = 0.1, 0.8
NON_PASS = (1.0 - ALT) / (1.0 - NULL)
PASS = ALT / NULL

# label -> (is_residual, expected e-value at null 0.1 / alt 0.8)
CASES = {
    "pass": (False, PASS),
    "fail": (False, NON_PASS),
    "x_failed": (False, NON_PASS),
    "null_hit": (False, NON_PASS),  # listed in [controls] negative_outcome
    "marginal": (False, 1.0),
    "other": (True, NON_PASS),  # residual catch-all
}
NEGATIVE = ["null_hit"]


def _sidecar_obj() -> Sidecar:
    outcomes = {
        label: OutcomeSpec(condition="x > 0", decision="d", reasoning="r", is_residual=residual)
        for label, (residual, _) in CASES.items()
    }
    return Sidecar(
        kind=SidecarKind.EXPERIMENT,
        result_schema={"x": "float"},
        outcomes=outcomes,
        hypothesis="h",
        popper_null_pass_rate=NULL,
        popper_alt_pass_rate=ALT,
        popper_stopping_threshold=20.0,
        popper_weights={},
        controls=ControlsBlock(negative_outcome=list(NEGATIVE)),
    )


def _sidecar_decl() -> dict:
    """The `run.started.data["sidecar"]` shape: dataclasses.asdict of the same sidecar."""
    return {
        "kind": "experiment",
        "result_schema": {"x": "float"},
        "outcomes": {
            label: {
                "condition": "x > 0",
                "decision": "d",
                "reasoning": "r",
                "is_residual": residual,
            }
            for label, (residual, _) in CASES.items()
        },
        "hypothesis": "h",
        "popper_null_pass_rate": NULL,
        "popper_alt_pass_rate": ALT,
        "popper_stopping_threshold": 20.0,
        "popper_weights": {},
        "controls": {"positive_outcome": [], "negative_outcome": list(NEGATIVE)},
    }


def _sidecar_text() -> str:
    blocks = []
    for label, (residual, _) in CASES.items():
        blocks.append(
            f'[outcomes.{label}]\ncondition = "x > 0"\ndecision = "d"\nreasoning = "r"\n'
            + ("is_residual = true\n" if residual else "")
        )
    return (
        '[experiment]\nhypothesis = "h"\n'
        + "".join(blocks)
        + '[controls]\nnegative_outcome = ["null_hit"]\n'
        + "[popper]\nnull_pass_rate = 0.1\nalt_pass_rate = 0.8\nstopping_threshold = 20.0\n"
        + '[result_schema]\nx = "float"\n'
    )


# --- pure e-value table --------------------------------------------------------


@pytest.mark.parametrize("label", sorted(CASES))
def test_compute_evalue_uses_pass_direction_rule(label):
    """pass gets alt/null; fail, x_failed, a negative-control label and a residual get the
    non-pass value; marginal stays 1.0."""
    want = CASES[label][1]
    assert compute_evalue(_sidecar_obj(), label) == pytest.approx(want)


# --- legacy storage: campaign_runs.evalue written at add time ----------------------


@pytest.fixture
def warm_db(tmp_catalog):
    init_catalog(tmp_catalog)
    write_run(
        Run(
            project_slug="test",
            command="python x.py",
            argv=["python", "x.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
        ),
        tmp_catalog,
    )
    compact(tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    yield db
    db.close()


@pytest.mark.parametrize("label", sorted(CASES))
def test_legacy_campaign_stores_evalue_by_pass_direction(tmp_path, warm_db, label):
    """Storage mode legacy: add_run_to_campaign writes the e-value that the rule gives."""
    sidecar_path = tmp_path / "exp.bth.toml"
    sidecar_path.write_text(_sidecar_text(), encoding="utf-8")
    campaign = create_campaign(warm_db, name=f"ev-{label}", project_slug="test", mode="sequential")
    run_id = str(uuid.uuid4())
    warm_db.execute(
        """
        INSERT INTO runs (id, project_slug, command, argv, git_hash, git_branch, git_dirty,
                          timestamp, duration_s, exit_code, status, output_paths, tags,
                          schema_version, outcome, sidecar_path, script_sha256)
        VALUES (?, 'test', 'python x.py', ['python', 'x.py'], 'abc', 'main', false,
                current_timestamp, 1.0, 0, 'completed', [], [], '6', ?, ?, '')
        """,
        [run_id, label, str(sidecar_path)],
    )
    add_run_to_campaign(warm_db, campaign.id, run_id)
    (evalue,) = warm_db.execute(
        "SELECT evalue FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
        [campaign.id, run_id],
    ).fetchone()
    assert evalue == pytest.approx(CASES[label][1])


# --- log-mode storage: evalue recomputed by the fold ------------------------------


@pytest.mark.parametrize("label", sorted(CASES))
def test_log_mode_fold_evalue_by_pass_direction(label):
    """Storage mode log: fold_campaign recomputes the e-value from the frozen declaration."""
    from tests.runlog.test_fold_campaigns import T1, T2, _fold, created, run_finished, run_started

    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=_sidecar_decl()),
            run_finished("r1", T2, "e1f", outcome=label),
        ]
    }
    _row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        linked_run_ids={"r1"},
        member_run_events=member_events,
    )
    assert campaign_runs[0]["evalue"] == pytest.approx(CASES[label][1])


# --- contradicted-citation check ------------------------------------------------------


_CLAIM = """[claim]
headline = "Sparse attention holds at 2k"
kill_condition = "Sparse fails at 2k"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Sparse parity"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "ctx_2k"
predicted_outcome = "pass"
"""


@pytest.mark.parametrize("label", ["fail", "x_failed", "null_hit"])
def test_contradicted_citation_counts_non_pass_label_as_non_pass(tmp_path, label):
    """A discriminability row predicts `pass`; a run that landed on a non-pass label (not a
    residual) contradicts a `supports` citation. Before debt #4342 the label counted as pass."""
    import hashlib

    from bathos.claim import contradicted_citations, parse_claim

    claim_path = tmp_path / "claim.bth.toml"
    claim_path.write_text(_CLAIM, encoding="utf-8")
    claim = parse_claim(claim_path)

    sidecar_path = tmp_path / "ctx_2k.bth.toml"
    sidecar_path.write_text(
        '[experiment]\nhypothesis = "h"\n'
        '[[review.literature]]\nref = "10.1/sparse"\nclaim = "c"\n'
        'bears_on = "H_primary"\ndisposition = "supports"\n'
        f'[outcomes.pass]\ncondition = "x < 5"\ndecision = "go"\nreasoning = "r"\n'
        f'[outcomes.{label}]\ncondition = "x >= 5"\ndecision = "stop"\nreasoning = "r"\n'
        '[controls]\nnegative_outcome = ["null_hit"]\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    sc_sha = hashlib.sha256(sidecar_path.read_bytes()).hexdigest()

    db = duckdb.connect(":memory:")
    db.execute(
        "CREATE TABLE runs (id VARCHAR, sidecar_path VARCHAR, sidecar_sha256 VARCHAR, "
        "outcome VARCHAR, command VARCHAR, argv VARCHAR, tags VARCHAR, metadata VARCHAR)"
    )
    db.execute("CREATE TABLE campaign_runs (campaign_id VARCHAR, run_id VARCHAR)")
    db.execute(
        "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "r1",
            str(sidecar_path),
            sc_sha,
            label,
            "python ctx_2k.py",
            '["python", "ctx_2k.py"]',
            "[]",
            "{}",
        ],
    )
    db.execute("INSERT INTO campaign_runs VALUES (?, ?)", ["camp", "r1"])

    res = contradicted_citations(db, "camp", claim, workspace_root=tmp_path)
    assert len(res["contradicted"]) == 1


# --- pinned: post-mortem trigger is NOT part of #4342 ----------------------------------


def test_is_failure_outcome_pinned_debt_4342():
    """Debt #4342, pinned. `is_failure_outcome` still uses `derive_pass_labels`, so a
    non-residual fail / x_failed / negative-control label is not a failure outcome and opens
    no post-mortem reminder. Only a residual label is. Owner: leave until after the campaign."""
    from bathos.sidecar import is_failure_outcome

    sc = _sidecar_obj()
    assert is_failure_outcome(sc, "fail") is False
    assert is_failure_outcome(sc, "x_failed") is False
    assert is_failure_outcome(sc, "null_hit") is False
    assert is_failure_outcome(sc, "other") is True


def _verdict_sidecar(tmp_path, label, controls=""):
    from bathos.sidecar import parse_sidecar

    path = tmp_path / "v.bth.toml"
    path.write_text(
        '[experiment]\nhypothesis = "h"\n'
        f'[outcomes.{label}]\ncondition = "x >= 5"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.partial]\ncondition = "x < 5"\ndecision = "stop"\nreasoning = "r"\n'
        "is_residual = true\n"
        f"{controls}"
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    return parse_sidecar(path)


@pytest.mark.parametrize(
    ("label", "positive", "negative", "is_pass"),
    [
        ("null_rejected", False, False, True),
        ("h0_rejected", False, False, True),
        ("strong_null_rejected", False, False, True),
        ("Null_Rejected", False, False, True),
        ("hypothesis_rejected", False, False, False),
        ("rejected", False, False, False),
        ("annull_rejected", False, False, False),
        ("non_null_rejected", False, False, False),
        ("not_null_rejected", False, False, False),
        ("strong_Non_h0_rejected", False, False, False),
        ("null_rejected", False, True, False),
        ("null_rejected", True, True, False),
        ("hypothesis_rejected", True, False, True),
        ("rejected", True, False, True),
        ("fail", True, False, False),
        ("FAIL", True, False, False),
    ],
)
def test_declared_and_null_rejecting_labels(tmp_path, label, positive, negative, is_pass) -> None:
    from bathos.claim import _is_run_failure_verdict
    from bathos.sidecar import compute_evalue, pass_direction_labels

    controls = "[controls]\n" if positive or negative else ""
    if positive:
        controls += f'positive_outcome = ["{label}"]\n'
    if negative:
        controls += f'negative_outcome = ["{label}"]\n'
    sidecar = _verdict_sidecar(tmp_path, label, controls)
    assert (label in pass_direction_labels(sidecar)) is is_pass
    assert _is_run_failure_verdict(label, sidecar) is not is_pass
    sidecar.popper_null_pass_rate, sidecar.popper_alt_pass_rate = 0.1, 0.9
    assert (compute_evalue(sidecar, label) > 1) is is_pass

