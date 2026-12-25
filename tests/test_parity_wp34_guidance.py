"""WP34 tests: modular parity reference docs, standalone parity-report skill (#2323),
and deterministic example-block lint.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import tomlkit
import yaml

from bathos.cli_cyclopts import app
from bathos.linter import IssueSeverity, check_parity_guidance_example_blocks
from bathos.parity.guidance_lint import (
    discover_parity_guidance_files,
    lint_guidance_files,
    lint_guidance_text,
)
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_compared_calls import matching_both_sides
from tests.test_parity_wp32 import (
    _default_judgements,
    _install_reference_targets,
    _make_control_declaration,
    _setup_store,
    _write_judgements_jsonl,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
USING_DIR = REPO_ROOT / "agent_assets" / "skills" / "using-bathos"
USING_LEGACY = REPO_ROOT / "agent_assets" / "using_bathos" / "SKILL.md"
USING_PLUGIN_DIR = REPO_ROOT / "plugin" / "skills" / "using-bathos"
PARITY_REPORT_DIR = REPO_ROOT / "agent_assets" / "skills" / "parity-report"
PARITY_REPORT_PLUGIN_DIR = REPO_ROOT / "plugin" / "skills" / "parity-report"
MANIFEST_PATH = REPO_ROOT / ".praxia" / "manifest.toml"
SNAPSHOT_PATH = REPO_ROOT / "src" / "bathos" / "agent_plugin.json"

SHARED_PARITY_REFS = (
    "parity-kinds-and-metrics.md",
    "parity-tolerances-and-rng.md",
    "parity-components-waivers-incompat.md",
    "parity-modes-and-amendments.md",
    "parity-cleanroom-and-ledger.md",
)

runner = CyclopticRunner()


def _split_frontmatter(text: str) -> tuple[dict, str]:
    assert text.startswith("---\n")
    parts = text.split("---", 2)
    assert len(parts) == 3, "SKILL.md frontmatter must be closed with '---'"
    fm = yaml.safe_load(parts[1])
    assert isinstance(fm, dict)
    return fm, parts[2]


# ---------------------------------------------------------------------------
# 1. Modular reference docs & one-line triggers
# ---------------------------------------------------------------------------


class TestWP34ReferenceDocsAndTriggers:
    """Verify all 11 WP34 topics are covered in modular reference docs with crisp triggers."""

    def test_shared_reference_docs_exist_and_match_across_skills_and_plugin(self) -> None:
        for ref_name in SHARED_PARITY_REFS:
            using_ref = USING_DIR / "references" / ref_name
            pr_ref = PARITY_REPORT_DIR / "references" / ref_name
            using_plugin_ref = USING_PLUGIN_DIR / "references" / ref_name
            pr_plugin_ref = PARITY_REPORT_PLUGIN_DIR / "references" / ref_name
            assert using_ref.is_file(), f"Missing using-bathos reference: {using_ref}"
            assert pr_ref.is_file(), f"Missing parity-report reference: {pr_ref}"
            assert using_plugin_ref.is_file(), (
                f"Missing plugin using-bathos reference: {using_plugin_ref}"
            )
            assert pr_plugin_ref.is_file(), (
                f"Missing plugin parity-report reference: {pr_plugin_ref}"
            )
            canonical_bytes = using_ref.read_bytes()
            assert pr_ref.read_bytes() == canonical_bytes
            assert using_plugin_ref.read_bytes() == canonical_bytes
            assert pr_plugin_ref.read_bytes() == canonical_bytes

        runner_ref = PARITY_REPORT_DIR / "references" / "parity-runner-workflow.md"
        runner_plugin_ref = PARITY_REPORT_PLUGIN_DIR / "references" / "parity-runner-workflow.md"
        assert runner_ref.is_file()
        assert runner_plugin_ref.read_bytes() == runner_ref.read_bytes()

    def test_using_bathos_links_all_reference_docs_with_one_line_triggers(self) -> None:
        canonical = (USING_DIR / "SKILL.md").read_text(encoding="utf-8")
        assert USING_LEGACY.read_text(encoding="utf-8") == canonical
        for ref_name in SHARED_PARITY_REFS:
            trigger = f"references/{ref_name}"
            matching_lines = [line for line in canonical.splitlines() if trigger in line]
            assert len(matching_lines) == 1, f"Expected single one-line trigger for {trigger}"
            assert "→" in matching_lines[0]
        assert "**parity-report**" in canonical

    def test_reference_docs_cover_all_11_wp34_topics(self) -> None:
        corpus = "\n".join(
            (USING_DIR / "references" / name).read_text(encoding="utf-8")
            for name in SHARED_PARITY_REFS
        )
        required_tokens = (
            # 1. Six parity kinds
            "bitwise",
            "within_tolerance",
            "distributional",
            "behavioural",
            "association",
            "approximate",
            # 2. Labelled Example blocks for metric choice
            "### Example:",
            "<!-- example:start -->",
            # 3. Negative controls for uses
            "G23",
            "discriminated",
            # 4. Record modes & amendments after results (V/P/R, independent evidence, held-out)
            "confirmatory",
            "exploratory",
            "[holdout]",
            "reference-only run",
            # 5. Tolerance basis
            "decomposition_floor",
            "published_precision",
            "owner_stated",
            "G11",
            # 6. RNG strategy
            "C-RNG0",
            "injected_stream",
            "STREAM_UNUSED",
            "STREAM_EXHAUSTED",
            "random_bits",
            # 7. Component splitting & first divergence
            "[[component]]",
            "first_divergence",
            "masked_divergence",
            "unlocated_divergence",
            "C-NP",
            # 8. Waivers
            "[[waiver]]",
            "out_of_scope",
            "refused_by_design",
            "G01",
            # 9. Incompatibility classes
            "rng_scheme",
            "float_precision",
            "precision_amplification",
            "device_backend",
            "operation_ordering",
            "algorithm_substitution",
            "convention",
            "reference_defect",
            # 10. Clean-room levels
            "L1",
            "L2-hook",
            "L2-os",
            "transcript search",  # was "L3": the search is no longer written as a level
            "What it does NOT prove",
            # 11. Metric-choice ledger (WP15)
            "WP15",
            "bth parity metrics",
            "OD16",
        )
        for token in required_tokens:
            assert token in corpus, f"Missing WP34 required token across reference docs: {token!r}"


# ---------------------------------------------------------------------------
# 2. Standalone parity-report skill (#2323) & WP32 CLI workflow
# ---------------------------------------------------------------------------


class TestWP34StandaloneParityReportSkill:
    """Validate parity-report skill packaging, triggers, CLI alignment, and WP32 workflow."""

    def test_parity_report_skill_frontmatter_budget_and_bundle_sync(self) -> None:
        from cisternal.assets.bundle import SkillAsset
        from cisternal.assets.skill_schema import LISTING_CAP_CHARS, check_skill, listing_advisory

        agent_skill = PARITY_REPORT_DIR / "SKILL.md"
        plugin_skill = PARITY_REPORT_PLUGIN_DIR / "SKILL.md"
        assert agent_skill.is_file()
        assert plugin_skill.is_file()

        raw = agent_skill.read_text(encoding="utf-8")
        assert "description: >" not in raw and 'description: ">"' not in raw
        fm, body = _split_frontmatter(raw)
        assert fm.get("name") == "parity-report"
        assert isinstance(fm.get("description"), str) and fm["description"].strip()
        assert isinstance(fm.get("when_to_use"), str) and fm["when_to_use"].strip()

        plugin_fm, plugin_body = _split_frontmatter(plugin_skill.read_text(encoding="utf-8"))
        assert plugin_fm == fm
        assert plugin_body == body

        asset = SkillAsset(
            name=fm["name"],
            description=fm["description"],
            body=body.lstrip("\n"),
            when_to_use=fm["when_to_use"],
        )
        assert asset.listing_chars <= LISTING_CAP_CHARS
        assert check_skill(asset) == []
        assert listing_advisory(asset) is None

        manifest = tomllib.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        entries = [s for s in manifest["plugin"]["skills"] if s["name"] == "parity-report"]
        assert len(entries) == 1
        assert entries[0]["path"] == "agent_assets/skills/parity-report/SKILL.md"

        snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        snap_skills = {s["name"]: s for s in snapshot["bundle"]["skills"]}
        assert "parity-report" in snap_skills
        assert snap_skills["parity-report"]["body"] == body.lstrip("\n")

    def test_parity_report_cli_commands_exist_in_live_apps(self) -> None:
        from bathos_parity_runner.cli import build_parser

        planned_unimplemented: set[tuple[str, str]] = set()
        md_files = [
            PARITY_REPORT_DIR / "SKILL.md",
            *sorted((PARITY_REPORT_DIR / "references").glob("*.md")),
        ]
        for md_path in md_files:
            text = md_path.read_text(encoding="utf-8")
            for match in re.finditer(r"`?bth ([a-z][a-z0-9-]*(?:\s+[a-z][a-z0-9-]*){0,2})", text):
                tokens = match.group(1).split()
                if tuple(tokens[:2]) in planned_unimplemented:
                    line_start = text.rfind("\n", 0, match.start()) + 1
                    line_end = text.find("\n", match.end())
                    line = text[line_start : (len(text) if line_end == -1 else line_end)]
                    assert "planned" in line.lower() or "unimplemented" in line.lower(), (
                        f"Unimplemented command in {md_path} not marked planned: {line!r}"
                    )
                    continue
                node = app
                for tok in tokens:
                    if tok.startswith("-"):
                        break
                    subcommands = {
                        k for k in getattr(node, "_commands", {}) if not k.startswith("-")
                    }
                    if not subcommands:
                        # Leaf command reached; remaining tokens are positional arguments.
                        break
                    if tok in subcommands:
                        node = node[tok]
                    else:
                        pytest.fail(
                            f"Unknown CLI command in {md_path.name}: bth {' '.join(tokens)}"
                        )

        skill_text = (PARITY_REPORT_DIR / "SKILL.md").read_text(encoding="utf-8")
        parser = build_parser()
        for subcmd in ("run", "extract-cli-help"):
            assert f"parity-run {subcmd}" in skill_text
        ns = parser.parse_args(["extract-cli-help", "--", "python", "--help"])
        assert ns.subcommand == "extract-cli-help"

    def test_parity_report_skill_wp32_cli_workflow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Execute the standalone parity-report CLI workflow on a known-good WP32 pair."""
        from bathos_parity_runner.cli import main as parity_run_main

        repo_dir = tmp_path / "repo"
        repo_dir.mkdir(parents=True)
        monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
        monkeypatch.chdir(repo_dir)

        store = _setup_store(tmp_path)
        ours_manifest, ref_manifest, _cli_sha, py_sha = _install_reference_targets(repo_dir)
        decl = _make_control_declaration(
            record_id="wp34-skill-wp32-pair",
            instrumentation="black_box",
            parity_kind="within_tolerance",
            control=True,
            ref_exe_sha=py_sha,
        )
        # Seed the tolerance basis_evidence blob so portable export bundles all T3 members.
        import numpy as np

        from bathos.catalog import write_run
        from bathos.parity.grader_kinds import write_negative_control_evidence
        from bathos.parity.store import atomic_write_bytes
        from bathos.schema import Run

        dump_sha = decl["tolerance"][0]["basis_evidence"]["dump_sha256"]
        atomic_write_bytes(store.root / dump_sha[:2] / dump_sha, b"wp32-tol-dump-seed")
        cat_dir = tmp_path / "cat_dir"
        cat_dir.mkdir(parents=True, exist_ok=True)
        jdg_path = _write_judgements_jsonl(repo_dir / "judgements.jsonl", _default_judgements())

        # Create a clean reference git checkout and exercise documented `bth registry extract|build|drift`.
        ref_checkout = tmp_path / "ref_checkout"
        ref_checkout.mkdir()
        (ref_checkout / "ref_impl.py").write_text(
            "def compute(vec):\n    return [float(x) * 2.0 for x in vec]\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q"], cwd=ref_checkout, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=ref_checkout, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=ref_checkout, check=True)
        subprocess.run(["git", "add", "ref_impl.py"], cwd=ref_checkout, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "ref init"], cwd=ref_checkout, check=True)
        ref_commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ref_checkout, text=True
        ).strip()
        decl["reference"][0]["identity"]["commit"] = ref_commit
        # Keep the reference adapter manifest's pinned commit aligned with the real checkout HEAD.
        ref_manifest.write_text(
            re.sub(
                r'commit = "[0-9a-f]{40}"',
                f'commit = "{ref_commit}"',
                ref_manifest.read_text(encoding="utf-8"),
            ),
            encoding="utf-8",
        )

        extract_cfg = tmp_path / "extract.toml"
        extract_cfg.write_text('repo = "model"\nextract_argparse = false\n', encoding="utf-8")
        surface_json = tmp_path / "surface.json"

        ext_res = runner.invoke(
            app,
            [
                "registry",
                "extract",
                str(ref_checkout),
                "--commit",
                ref_commit,
                "--config",
                str(extract_cfg),
                "--out",
                str(surface_json),
                "--catalog-dir",
                str(cat_dir),
                "--project-slug",
                "wp32-ref-cli",
                "--json",
            ],
        )
        assert ext_res.exit_code == 0, ext_res.output
        assert json.loads(ext_res.output)["ok"] is True

        bld_res = runner.invoke(
            app,
            [
                "registry",
                "build",
                "--surface",
                str(surface_json),
                "--config",
                str(extract_cfg),
                "--parity-store",
                str(store.root),
                "--json",
            ],
        )
        assert bld_res.exit_code == 0, bld_res.output
        reg_id = json.loads(bld_res.output)["registry_id"]
        decl["registry"]["registry_id"] = reg_id

        drift_res = runner.invoke(
            app,
            [
                "registry",
                "drift",
                reg_id,
                "--checkout",
                str(ref_checkout),
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--project-slug",
                "wp32-ref-cli",
                "--json",
            ],
        )
        assert drift_res.exit_code == 0, drift_res.output
        assert json.loads(drift_res.output)["ok"] is True

        # Record G23 negative control via Python API (no dedicated CLI verb yet).
        nc_run = Run(
            id="run_nc_wp34_1",
            project_slug="wp32-ref-cli",
            command="parity-nc-mutant",
            argv=["mutant"],
            git_hash=ref_commit,
            git_branch="main",
            git_dirty=False,
            exit_code=0,
            status="completed",
        )
        write_run(nc_run, catalog_dir=cat_dir)
        write_negative_control_evidence(
            store=store,
            record_id=str(decl["parity"]["record_id"]),
            use_id="use_main",
            run_id=nc_run.id,
            actor={"kind": "person", "name": "Independent Reviewer"},
            ours_arrays={"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)},
            reference_arrays={"scores": np.array([2.0, 4.0, 6.0], dtype=np.float64)},
            compared_calls=matching_both_sides({"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)}, {"scores": np.array([2.0, 4.0, 6.0], dtype=np.float64)}),
        )

        # Initialize a clean git repo for `bth parity declare` HEAD binding (store stays outside repo).
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
        (repo_dir / ".bth.toml").write_text(
            '[project]\nslug = "wp32-ref-cli"\nroot = "."\n', encoding="utf-8"
        )
        decl_toml = repo_dir / "decl.parity.bth.toml"
        decl_toml.write_text(tomlkit.dumps(decl), encoding="utf-8")
        subprocess.run(
            ["git", "add", ".bth.toml", "decl.parity.bth.toml"], cwd=repo_dir, check=True
        )
        subprocess.run(
            ["git", "commit", "-q", "-m", "anchor declaration"], cwd=repo_dir, check=True
        )

        # 1. Validate declaration
        val_res = runner.invoke(app, ["parity", "validate", str(decl_toml), "--json"])
        assert val_res.exit_code == 0, val_res.output
        assert json.loads(val_res.output)["ok"] is True

        # 2. Pre-anchor declaration
        dec_res = runner.invoke(
            app,
            [
                "parity",
                "declare",
                str(decl_toml),
                "--parity-store",
                str(store.root),
                "--json",
            ],
        )
        assert dec_res.exit_code == 0, dec_res.output
        dec_payload = json.loads(dec_res.output)
        assert dec_payload["record_id"] == "wp34-skill-wp32-pair"
        assert dec_payload["is_first_declaration"] is True

        # 3. Execute standalone parity-run
        runner_out = tmp_path / "runner_out"
        rc = parity_run_main(
            [
                "run",
                str(ours_manifest),
                "--declaration",
                str(decl_toml),
                "--reference-adapter",
                str(ref_manifest),
                "--out",
                str(runner_out),
                "--judgements",
                str(jdg_path),
            ]
        )
        assert rc == 0
        bundle_dir = runner_out / "bundle"

        # 4. Ingest bundle & audit store
        ing_res = runner.invoke(
            app,
            [
                "parity",
                "ingest",
                str(bundle_dir),
                "--parity-store",
                str(store.root),
                "--json",
            ],
        )
        assert ing_res.exit_code == 0, ing_res.output
        ing_payload = json.loads(ing_res.output)
        assert ing_payload["ok"] is True
        assert ing_payload["pre_anchored"] is True
        assert ing_payload["self_attested_ordering"] is False

        store_audit_res = runner.invoke(
            app,
            [
                "parity",
                "audit",
                "--parity-store",
                str(store.root),
                "--json",
            ],
        )
        assert store_audit_res.exit_code == 0, store_audit_res.output
        assert json.loads(store_audit_res.output)["ok"] is True

        # 5. Grade & verify replay
        result_path = tmp_path / "result.parity.result.json"
        grade_res = runner.invoke(
            app,
            [
                "parity",
                "grade",
                str(decl_toml),
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(result_path),
                "--json",
            ],
        )
        assert grade_res.exit_code == 0, grade_res.output
        graded = json.loads(grade_res.output)
        assert graded["cells"][0]["verdict"] == "pass"

        verify_grade_res = runner.invoke(
            app,
            [
                "parity",
                "grade",
                str(decl_toml),
                "--verify",
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(result_path),
                "--json",
            ],
        )
        assert verify_grade_res.exit_code == 0, verify_grade_res.output
        assert json.loads(verify_grade_res.output)["result_verified"] is True

        # 6. Build, verify, and render report
        report_path = tmp_path / "report.parity.report.json"
        build_res = runner.invoke(
            app,
            [
                "parity",
                "report",
                "build",
                str(result_path),
                "--decl-path",
                str(decl_toml),
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(report_path),
                "--json",
            ],
        )
        assert build_res.exit_code == 0, build_res.output
        report_payload = json.loads(build_res.output)
        assert "PASSES" in report_payload["badge"]["t0"]
        assert "control" in report_payload["badge"]["t1"]
        assert "PROVISIONAL" not in report_payload["badge"]["t0"]

        verify_rep_res = runner.invoke(
            app,
            [
                "parity",
                "report",
                "verify",
                str(report_path),
                "--result-path",
                str(result_path),
                "--decl-path",
                str(decl_toml),
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--json",
            ],
        )
        assert verify_rep_res.exit_code == 0, verify_rep_res.output
        assert json.loads(verify_rep_res.output)["result_verified"] is True

        md_path = tmp_path / "report.md"
        render_res = runner.invoke(
            app,
            [
                "parity",
                "report",
                "render",
                str(report_path),
                "--format",
                "md",
                "--out",
                str(md_path),
            ],
        )
        assert render_res.exit_code == 0, render_res.output
        assert "What this run can and cannot establish" in md_path.read_text(encoding="utf-8")

        # 7. Audit the record end-to-end
        audit_res = runner.invoke(
            app,
            [
                "parity",
                "audit",
                str(result_path),
                "--decl-path",
                str(decl_toml),
                "--report-path",
                str(report_path),
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--json",
            ],
        )
        assert audit_res.exit_code == 0, audit_res.output
        audit_payload = json.loads(audit_res.output)
        assert audit_payload["ok"] is True
        assert audit_payload["breaks"] == []

        # 8. Portable export (`bth parity export <report_path>`) & staleness check
        tar_path = tmp_path / "portable.tar"
        exp_res = runner.invoke(
            app,
            [
                "parity",
                "export",
                str(report_path),
                "--out",
                str(tar_path),
                "--result-path",
                str(result_path),
                "--decl-path",
                str(decl_toml),
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--json",
            ],
        )
        assert exp_res.exit_code == 0, exp_res.output
        assert tar_path.is_file()
        import tarfile

        with tarfile.open(tar_path, "r:") as tf:
            names = tf.getnames()
            assert any(n.endswith("report.parity.report.json") for n in names), names

        stale_res = runner.invoke(
            app,
            [
                "parity",
                "stale",
                "wp34-skill-wp32-pair",
                "--parity-store",
                str(store.root),
                "--catalog-dir",
                str(cat_dir),
                "--decl-path",
                str(decl_toml),
                "--result-path",
                str(result_path),
                "--json",
            ],
        )
        assert stale_res.exit_code == 0, stale_res.output
        assert json.loads(stale_res.output)["record_id"] == "wp34-skill-wp32-pair"


# ---------------------------------------------------------------------------
# 3. Deterministic Example-Block Lint
# ---------------------------------------------------------------------------


class TestWP34ExampleBlockLint:
    """Positive and negative controls for the deterministic example-block lint."""

    def test_repo_parity_guidance_docs_pass_lint(self) -> None:
        files = discover_parity_guidance_files(REPO_ROOT)
        assert any(p.name == "SKILL.md" and p.parent.name == "parity-report" for p in files)
        assert any(p.name == "parity-kinds-and-metrics.md" for p in files)

        res = lint_guidance_files(files, repo_root=REPO_ROOT)
        assert res.ok is True, res.violations

        cli_res = runner.invoke(
            app,
            ["parity", "lint-guidance", "--repo-root", str(REPO_ROOT), "--json"],
        )
        assert cli_res.exit_code == 0, cli_res.output
        assert json.loads(cli_res.output)["ok"] is True

        issues = check_parity_guidance_example_blocks(REPO_ROOT)
        assert issues == []

    def test_properly_labelled_example_blocks_and_independent_defs_pass(self) -> None:
        doc = """---
name: sample-guidance
---
# Metric Definitions

- `spearman_rho` — monotonic rank correlation between paired items.
- `max_abs_diff` — maximum absolute elementwise difference.

| Kind | What it asserts | Mechanical grader evidence |
|---|---|---|
| `distributional` | Stochastic equivalence within margin | `ci_within_margin` or `tost` |
| `association` | Paired rank or linear association | `pearson`, `spearman`, `kendall` |

## Example: Heading-labelled pairings

| Output Type | Metric |
|---|---|
| logits | max_abs_diff |
| rankings | spearman_rho |

- logits -> max_abs_diff
- For probabilities, use kl_divergence.

## Independent Rules

Metrics must be justified in a judgement record.

> **Example**
> - rankings -> spearman_rho
> | scores | pearson_r |

<!-- example:start -->
For stochastic samplers, choose tost over difference tests.
```toml
[[use]]
id = "u1"
output_type = "scores"
metric = { id = "spearman_rho" }
```
<!-- example:end -->

```toml example
[[use]]
id = "u2"
output_type = "logits"
metric = { id = "max_abs_diff" }
```

Example
-------
- logits -> max_abs_diff
"""
        violations = lint_guidance_text(doc, path="sample.md")
        assert violations == []

    @pytest.mark.parametrize(
        ("snippet", "expected_kind"),
        [
            (
                "| Output Type | Recommended Metric |\n|---|---|\n| logits | max_abs_diff |\n",
                "unlabelled_table_pairing",
            ),
            (
                "| Case | Criterion |\n|---|---|\n| rankings | spearman_rho |\n",
                "unlabelled_table_pairing",
            ),
            (
                "- logits -> max_abs_diff\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "- spearman_rho -> rankings\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "- For candidate\n  rankings, use spearman_rho.\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "- logits -> max_abs_diff (see references/parity-kinds-and-metrics.md)\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "- **Rankings:** use spearman_rho\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "For logits, use max_abs_diff to verify kernel parity.\n",
                "unlabelled_prose_pairing",
            ),
            (
                "For logits, use within_tolerance when verifying forward passes.\n",
                "unlabelled_prose_pairing",
            ),
            (
                "Scores are compared with pearson_r across batches.\n",
                "unlabelled_prose_pairing",
            ),
            (
                "Pair continuous scores with pearson_r when comparing outputs.\n",
                "unlabelled_prose_pairing",
            ),
            (
                "> For logits, use max_abs_diff.\n",
                "unlabelled_prose_pairing",
            ),
            (
                '```toml\n[[use]]\nid = "u1"\noutput_type = "scores"\nmetric = { id = "spearman_rho" }\n```\n',
                "unlabelled_toml_use_pairing",
            ),
            (
                '```toml\n[[ use ]]\nid = "u1"\noutput_type = "scores"\nmetric.id = "spearman_rho"\n```\n',
                "unlabelled_toml_use_pairing",
            ),
            (
                '```toml\n[[use]]\nid = "u1"\noutput_type = "scores"\n[use.metric]\nid = "spearman_rho"\n```\n',
                "unlabelled_toml_use_pairing",
            ),
            (
                '```toml\nuse = [{ id = "u1", output_type = "scores", metric = { id = "spearman_rho" } }]\n```\n',
                "unlabelled_toml_use_pairing",
            ),
            (
                '```toml\n[[use]]\nid = "u1"\n"output_type" = "scores"\n"metric" = { id = "spearman_rho" }\n```\n',
                "unlabelled_toml_use_pairing",
            ),
            (
                "```yaml\noutput_type: scores\nmetric: spearman_rho\n```\n",
                "unlabelled_structured_pairing",
            ),
            (
                '```json\n{"output_type": "scores", "metric": "spearman_rho"}\n```\n',
                "unlabelled_structured_pairing",
            ),
            (
                "```csv\noutput_type,metric\nlogits,max_abs_diff\n```\n",
                "unlabelled_table_pairing",
            ),
            (
                "<table>\n<tr><th>Output Type</th><th>Metric</th></tr>\n<tr><td>logits</td><td>max_abs_diff</td></tr>\n</table>\n",
                "unlabelled_table_pairing",
            ),
            (
                "```markdown\n| Output Type | Metric |\n|---|---|\n| logits | max_abs_diff |\n```\n",
                "unlabelled_table_pairing",
            ),
            (
                "## Example-free Metric Defaults\n- logits -> max_abs_diff\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "### Non-example: Default metrics\n- logits -> max_abs_diff\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "### Bad examples: avoid\n- logits -> max_abs_diff\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "> **Example**\n> - logits -> max_abs_diff\n>\n> - rankings -> spearman_rho\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "> **Example**\n> - logits -> max_abs_diff\n> ## Actual Rule\n> - rankings -> spearman_rho\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "> **Example**\n> - logits -> max_abs_diff\n> Not an example: - rankings -> spearman_rho\n",
                "unlabelled_prose_pairing",
            ),
            (
                "### Example: Good\n- logits -> max_abs_diff\n### Actual Rule\n- rankings -> spearman_rho\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "Example\n---\n- logits -> max_abs_diff\n\nActual Rule\n---\n- rankings -> spearman_rho\n",
                "unlabelled_bullet_pairing",
            ),
            (
                "<!-- example:start -->\n- logits -> max_abs_diff\n",
                "unclosed_example_block",
            ),
            (
                "<!-- example:end -->\n",
                "unmatched_example_end",
            ),
        ],
    )
    def test_negative_controls_catch_unlabelled_pairings(
        self, snippet: str, expected_kind: str
    ) -> None:
        violations = lint_guidance_text(snippet, path="bad.md")
        assert len(violations) >= 1
        assert any(v.kind == expected_kind for v in violations), violations

    def test_cli_and_project_lint_fail_on_unlabelled_pairing(self, tmp_path: Path) -> None:
        bad = tmp_path / "agent_assets" / "skills" / "using-bathos" / "references" / "bad.md"
        bad.parent.mkdir(parents=True)
        bad.write_text("For rankings, always use spearman_rho.\n", encoding="utf-8")

        cli_res = runner.invoke(
            app,
            ["parity", "lint-guidance", "--path", str(bad), "--json"],
        )
        assert cli_res.exit_code == 1
        payload = json.loads(cli_res.output)
        assert payload["ok"] is False
        assert payload["violation_count"] == 1

        issues = check_parity_guidance_example_blocks(tmp_path)
        assert len(issues) == 1
        assert issues[0].severity == IssueSeverity.ERROR
        assert issues[0].issue == "parity_guidance_unlabelled_pairing"
