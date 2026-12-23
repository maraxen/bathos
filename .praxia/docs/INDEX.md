# bathos Internal Docs

Superseded and archived docs: [HISTORY.md](HISTORY.md).

## Daily
- [260805_overnight-decisions](daily/260805_overnight-decisions.md) — Every decision made without a human gate during the overnight autonomous loop run, with enough context to backtrack

## Handoffs
- [261109_cisternal-shadow-development-spec-draft](handoffs/261109_cisternal-shadow-development-spec-draft.md) — Draft spec for a cisternal.shadow module and developing-in-shadow skill, for a cisternal session to file under its specs and review.
- [261106_agy-argon-spec-dispatch-prompt](handoffs/261106_agy-argon-spec-dispatch-prompt.md) — Paste-ready /goal /teamwork /boost prompt for Antigravity (Gemini Argon) to run recon, prior-art research, specification and adversarial spec-review cycles for task 261106_archive-supersession, starting from the approved design doc.
- [261026_provenance-praxia-g31-handoff](handoffs/261026_provenance-praxia-g31-handoff.md) — What bathos changed (sidecar locks as commit refs, untrackable manifest) and the praxia-side work it needs; blocks praxia's relief from per-run tree dirtying. Tracking item praxia debt
- [261023_myxcel-cold-primitives-brief](handoffs/261023_myxcel-cold-primitives-brief.md) — Completed brief for myxcel cold put, commit, verify-file, get, lock, unlock, ls and rm-partial, all merged in myxcel; spec section 6.2 is the authoritative contract, not this brief
- [260616_worktree-prune-backlog-assess](handoffs/260616_worktree-prune-backlog-assess.md) — repo consolidated to single main worktree; bathos backlog drained (only #1774 P3 remains)
- [260601_v061-audit-close](handoffs/260601_v061-audit-close.md)
- [260601_v061-sprint-close](handoffs/260601_v061-sprint-close.md)

## Plans
- [261210_clean-room-evidence-first-slice](plans/261210_clean-room-evidence-first-slice.md) — Implementation plan for the first slice of spec 261209_clean-room-evidence-completion (r16): AC-8.7 stage loader, CR-1 session records, and the CR-8 claim refusal that needs no assessment.
- [261123_v016-sprint-charter](plans/261123_v016-sprint-charter.md) — Locked sprint scope, sequencing, deferrals, and mechanized process controls derived from 2026-11-23 praxia backlog/debt/lessons audit and ground-truth repo verification.
- [261111_bearings-slice3-shadow](plans/261111_bearings-slice3-shadow.md) — Plan for wiring Bearings into cisternal shadow mode: at-work labels from bth run, expanded binary subjects, mode-state TOMLs, isolation test, shadow log location.
- [261104_bearings-slice1-charter](plans/261104_bearings-slice1-charter.md) — Build plan for Bearings slice 1 (AC-1, AC-2, AC-3 ext half): charter file, human-only hash-bound confirmation, purpose-ledger pivot, folds; dispatch brief for agy.
- [260828_cyclopts-migration-milestone-2-scope](plans/260828_cyclopts-migration-milestone-2-scope.md) — Cyclopts CLI migration — Milestone 2 scope (backlog
- [260805_deferred-item-triage-reconcile-the-handoff-backlog](plans/260805_deferred-item-triage-reconcile-the-handoff-backlog.md) — Scope for a one-time sweep of 42 deferred handoff entries plus a session-close reconciliation step, after Postgres evidence showed the defect is stale handoffs rather than untracked work
- [260710_asr-rigor-ports-sprint-composition](plans/260710_asr-rigor-ports-sprint-composition.md) — port asr's C1–C5 rigor mechanisms into bathos core: BP-1 C3 concentration lint (`linter.py`), BP-2 C1 `[confounds.synthetic_recovery]` gate (`claim.py` AC-13 + `parity.py` submit-gate templates), BP-3 C5 negative-claim check (`validate_claim`); C2 needs a schema field (Appendix A), C4 stays in asr (Appendix B)
- [260623_claim-labels-lint-sprint-composition](plans/260623_claim-labels-lint-sprint-composition.md)
- [260611_worktree-workspace-resolution-dag](plans/260611_worktree-workspace-resolution-dag.md) — backlog DAG (T1→T3/T3b→T4) for worktree-aware workspace resolution; praxia backlog #1676–#1684
- [260601_v061-sprint-composition](plans/260601_v061-sprint-composition.md) — Sprint composition: 4-item v0.6.1 dispatch DAG (validate.py guard commit, GateErrorCode taxonomy cleanup, sprint-audit threshold ADR + boundary tests, NLM hook wiring); defers POPPER e-value and 11b-11d gate wiring
- [260526_v06-sprint-composition](plans/260526_v06-sprint-composition.md) — Sprint composition: 12-item v0.6 dispatch DAG with workflow assignments, parallelization batches, exit criteria; flags Items 4+6 prereg.py conflict and sidecar canonical_toml() determinism risk
- [260515_v01-pypi-rtd-plan](plans/260515_v01-pypi-rtd-plan.md)
- [260515_v02-sprint-plan](plans/260515_v02-sprint-plan.md)

## Specs
- [261223_per-machine-log-sync-receipts](specs/261223_per-machine-log-sync-receipts.md) — Pull one machine's whole run-log mirror in one step, and record what arrived so gaps are visible.
- [261209_clean-room-evidence-completion](specs/261209_clean-room-evidence-completion.md) — Delta spec on the parity-evidence epic: binds bathos to WP23-25 for isolation and adds the evidence axes the epic leaves open, so a clean_room label cannot attest independence without evidence.
- [261209_design-the-architecture-that-makes-batho](specs/261209_design-the-architecture-that-makes-batho.md)
- [261203_parity-operational-gaps-6924-6929](specs/261203_parity-operational-gaps-6924-6929.md)
- [261203_regime-parity-blast-radius-3831-3833](specs/261203_regime-parity-blast-radius-3831-3833.md)
- [261201_epistemic-outcomes-and-escalation-packet](specs/261201_epistemic-outcomes-and-escalation-packet.md) — Specification for bathos #3097: reserved epistemic outcome labels (undecidable_with_this_data, escalated, stopped_no_decision_change) with fail-closed structural metadata, git-tracked .bth/escalations/*.toml decision packets with human/chair resolution reusing bathos.stepback.escalation, downstream non-building enforcement across bth run/submit/claim/campaign/lint with blocked_scope isolation, missing S3/S8 step-back triggers in src/bathos/stepback/triggers.py, CLI/MCP parity, error taxonomy, and corpus rule cards.
- [261130_closure-register-and-branch-aware-records](specs/261130_closure-register-and-branch-aware-records.md) — Specification for bathos #3350 (P1 Closure Register: bth avenue + .bth/closures.toml with fixed 7-state vocabulary, structured scope, limiting mechanism, reopen guard, and read-time validity integration) and #3351 (P1 Branch-Aware Records: git-object and catalog ancestry checks in bth session-start and bth check, offline/cluster-safe), with clean composition seams for bth finding and future #3352, #3353, #3284.
- [261130_direction-checks-headroom-and-unrun-arms](specs/261130_direction-checks-headroom-and-unrun-arms.md) — Specification for bathos direction checks (asr #3353): intermediate-vs-end-metric headroom gating at sidecar validation, campaign creation, and step-back review; deterministic built-but-unrun-arm and stale-open-campaign detection before negative conclusion; per-avenue circling rollup integrating with .bth/closures.toml and avenue_id; DSGN-009 and DSGN-010 rule cards; and CLI/MCP surfaces.
- [261130_human-campaign-approval-cli](specs/261130_human-campaign-approval-cli.md)
- [261130_measure-provenance-calibration-probes-and-estimands](specs/261130_measure-provenance-calibration-probes-and-estimands.md) — Specification for bathos idea-004 (dynamic-range and calibration exploratory probes with intuition-building summaries and confirmatory gating), #3096 (per-metric measure provenance on result_schema_meta and borrowed-threshold convention alignment), and #2677 (machine-checkable [estimand], [[nulls]], [[assumptions]], and catalog-backed coverage-vs-power validation per Principles P1-P6).
- [261130_sidecar-scope-premises](specs/261130_sidecar-scope-premises.md)
- [261130_verdict-scope-strength-and-failure-taxonomy](specs/261130_verdict-scope-strength-and-failure-taxonomy.md) — Specification for asr #3352 (structured verdict scope, mechanism, closure_strength, reopen_condition, variables_never_varied; addendum supersedes_claim banners across all read/cite/review/export surfaces; negative-claim lint gate) and asr #3354 (negative-outcome failure_class taxonomy + establishing_control on postmortems and verdicts, undetermined weak-closure reporting in src/bathos/closures.py, and HYG-011 / HYG-012 corpus cards + small-instance enumeration diagnostic reference).
- [261125_cross-host-run-sync-and-import](specs/261125_cross-host-run-sync-and-import.md) — Closes the cross-host runlog gap exposed by remote run e88aa486 on titanix: defines canonical verifiable run bundles (bathos.bundle.v1), durable import receipts, selective pull (bth sync --pull --run), offline export/import (bth bundle export/import, bth import), local worktree/sidecar resolution, equivocation detection, remote reap protection, launch-time remote execution (bth run --on), and runtime output binding.
- [261113_stoichiometry-stage-graph-and-strict-citation-coords](specs/261113_stoichiometry-stage-graph-and-strict-citation-coords.md)
- [261106_result-validity-supersession-archive](specs/261106_result-validity-supersession-archive.md) — Comprehensive production specification for task 261106_archive-supersession: instrument defect ranges with version backfill from uv.lock and metadata, read-time validity filtering & refusal gates across 13 surfaces, evidence tiers including spike, distance-from-present annotations, a lightweight findings register with supersession edges, session-start current beliefs view, batch archive sweeps, praxia-compatible document store, and backfill migration for asr and tev_design.
- [261104_bearings-multiscale-goal-awareness](specs/261104_bearings-multiscale-goal-awareness.md) — Owner-confirmed project charter, purpose ledger and blind cold reader over runs and docs, observe-only, with pre-registered shadow exit
- [261027_step-back-reviews-advisor-committee-escalation](specs/261027_step-back-reviews-advisor-committee-escalation.md) — Exhaustive architectural specification for Task 261027_step-back-reviews: automated event triggers with mathematical guard clauses, 5-dimension scored rubric with hierarchical gap-free evaluation and hard-floor veto, 5 qualitative cognitive modes with campaign domain evidence citations, authenticated reviewer independence constraints, 4-tier escalation ladder terminating at the human chair with unconditional FastMCP refusal and TTY/chair-token enforcement, meta-signals 15-18 with dispatch-telemetry guards, Cyclopts CLI/FastMCP tooling parity, DuckDB schema v19 migration, and advisor brief matrix integration.
- [261026_distributional-breakdown-discipline](specs/261026_distributional-breakdown-discipline.md) — Spec for debt #3045: [breakdown] sidecar block + aggregate-verdict lint, postmortem [[amendments]], postmortem [fork] for marginal results; warn everywhere, refuse when claim-bound.
- [261026_provenance-out-of-working-tree](specs/261026_provenance-out-of-working-tree.md) — Spec for debt #3049: move the per-run sidecar lock into the git object store, untrack legacy manifest/lock files, and warn when bookkeeping would dirty the tree.
- [261023_output-tiering](specs/261023_output-tiering.md) — Standard for where a run's output files live (warm local path, checksummed cold archive, mirror), how bathos records and verifies each copy, and how `bth warm` restores them; reuses myxcel profiles and transport, folds in naurmalade's coldify wrapper, and notes the already-fixed reap log-mode bug
- [261015_exploratory-mode-contract](specs/261015_exploratory-mode-contract.md) — Operationalize exploration vs calibration vs validation in bathos so exploratory runs stop inventing pass/marginal/fail thresholds, with a gated promotion path to confirmatory
- [261012_retire-compact-runlog-cutover](specs/261012_retire-compact-runlog-cutover.md) — Do not build an incremental legacy compact; finish delivery step 5 of the project-local run log (260925) behind its blockers, and add a cool-fragment fallback to get_run meanwhile (debts 2344, 2110, 1685, 1647, 1993)
- [260925_project-local-run-log](specs/260925_project-local-run-log.md) — Project-local append-only run log with a disposable index
- [260826_blast-radius-assessment-skill](specs/260826_blast-radius-assessment-skill.md) — Blast-radius assessment for bathos-tracked experiments
- [260826_blast-radius-shadow-trigger](specs/260826_blast-radius-shadow-trigger.md) — Blast-radius shadow-mode git-hook trigger
- [260729_post-mortem-obligations-targeted-review-schema-and-a-shipped-rule-card-corpus](specs/260729_post-mortem-obligations-targeted-review-schema-and-a-shipped-rule-card-corpus.md) — Unifies post-mortem workflow hooks, a [review] sidecar block for targeted literature/implementation review, and a machine-addressable reference corpus shipped in agent_assets/
- [260707_scientific-validity-gates](specs/260707_scientific-validity-gates.md) — debt #200: `[invariants]` sidecar block (hard-fail on violated result assertions, reuses `[outcomes.*]` DuckDB-condition machinery), optional cross-run differential extension, `[sanity]` pre-flight block; not yet planned/implemented
- [260618_abstraction-boundary-open-design-questio](specs/260618_abstraction-boundary-open-design-questio.md)
- [260618_literature-parity-v1-design](specs/260618_literature-parity-v1-design.md) — Literature-Parity v1 — Technical Design + Child-Task DAG (post-adversarial-review)
- [260616_bathos-claim-tier-rigor-open-design-call](specs/260616_bathos-claim-tier-rigor-open-design-call.md) — Claim-tier pre-registration and enforcement: discriminability matrix, union gate, claim placement, sidecar fields, baseline parity
- [260613_structured-gate-error-taxonomy-in-mcp-to](specs/260613_structured-gate-error-taxonomy-in-mcp-to.md)
- [260612_experimental-controls-discipline-for-in](specs/260612_experimental-controls-discipline-for-in.md)
- [260611_worktree-workspace-resolution](specs/260611_worktree-workspace-resolution.md) — `resolve_workspace()` seam so `bth` resolves live-worktree fs_root while keeping catalog identity stable; post adversarial review (challenger/defender); implemented
- [260608_spec-for-bathos-repair-tooling-what-shou](specs/260608_spec-for-bathos-repair-tooling-what-shou.md)
- [260602_item-136-bth-migrate-workflow](specs/260602_item-136-bth-migrate-workflow.md)
- [260602_item-137-global-instruction-portability](specs/260602_item-137-global-instruction-portability.md) — Design doc: backlog item #137 global instruction portability — explores multi-surface snippet export, rules vs. skill distinction, scope semantics, manifest awareness, and composition model; identifies 10 open questions before implementation
- [260602_item-760-threshold-lint](specs/260602_item-760-threshold-lint.md) — Implementation spec: backlog item #760 threshold epistemic hygiene — OutcomeSpec.source field, Sidecar.regression_threshold_basis field, check_threshold_basis Tier-2 linter, 9 test cases
- [260602_item-791-results-management](specs/260602_item-791-results-management.md)
- [260602_item-792-popper-evalue](specs/260602_item-792-popper-evalue.md) — Implementable spec: POPPER e-value multi-run campaign primitive — mode="sequential", [popper] sidecar block, likelihood-ratio e-values, per-script E_n products, threshold lock, premature_stopping_rate sprint-audit signal; 10 fixer tasks
- [260601_bathos-backup-recovery-spec](specs/260601_bathos-backup-recovery-spec.md) — Implementation spec: v0.7 backup/recovery hardening (6 fixes) — compact.py transaction safety, DuckDB integrity check on connect, pre-migration .bak backup, archive SHA256 checksums, bth verify command, sync truncation detection
- [260527_telemetry-design](specs/260527_telemetry-design.md) — Telemetry/audit layer: stdlib logging + QueueHandler → per-process JSONL under <catalog_dir>/logs/ (rides bth sync); covers runner/sidecar/prereg/postmortem/campaign/lineage/mcp/sync/catalog; rejects aiologger
- [260526_agentic-science-v06-evolution-spec](specs/260526_agentic-science-v06-evolution-spec.md) — Implementation spec: v0.6 evolution (12 items, 5 phases) — exception-swallow remediation, pre-execution manifest, outcome=error, adversarial_check, sprint-audit signals, bth cite/lineage --format prov, praxia NLM hook + Rust gate work
- [260520_agentic-science-design](specs/260520_agentic-science-design.md)
- [260518_bathos-migration-v1-revised](specs/260518_bathos-migration-v1-revised.md)
- [260515_bathos-design](specs/260515_bathos-design.md)
- [260515_bathos-v01-plan](specs/260515_bathos-v01-plan.md)

## Manifests

## Actuation Surfaces

## Audits
- [261111_bearings-slice3-two-surface-review](audits/261111_bearings-slice3-two-surface-review.md) — Cursor (correctness, merge) and Antigravity (measurement) review of slice 3 shadow gates and the main merge; verified findings and verdicts
- [261110_bearings-ac9-two-surface-review](audits/261110_bearings-ac9-two-surface-review.md) — Two-surface review of the AC-9 commits on wt/261104_bearings-ac7; slug leaks and two scoring defects confirmed
- [261106_p1-dryrun-counts](audits/261106_p1-dryrun-counts.md)
- [261106_validity-spec-review](audits/261106_validity-spec-review.md)
- [261104_bearings-coherence-rounds](audits/261104_bearings-coherence-rounds.md)
- [261023_output-tiering-argon-review](audits/261023_output-tiering-argon-review.md) — Verbatim spec-challenger review of specs/261023_output-tiering.md at 2b4c68c4 by gemini-4-argon-high through praxia surface_dispatch c0daf6d7; dispositions (confirmed, version-dependent, fabricated) are in the spec section 13
- [261015_exploratory-mode-contract-adversarial-review](audits/261015_exploratory-mode-contract-adversarial-review.md) — Spec-challenger findings C1-C25 and spec-defender rulings for specs/261015_exploratory-mode-contract.md, run sequentially

## Research
- [261106_bearings-ac7d-literature-notes](research/261106_bearings-ac7d-literature-notes.md) — Pre-score notes on planted-partition detectability limits, framing how an AC-7d pass or fail will be read
- [261106_validity-prior-art](research/261106_validity-prior-art.md) — Phase 2 Prior Art Research for bathos task 261106_archive-supersession: external invalidation and supersession patterns across 9 domains (MLOps, DataLad, W3C PROV, Bazel/Nix, Retraction Watch, GRADE, 21 CFR Part 11, OSV, ADR), in-depth evaluation of in-house prototypes in tev_design, asr, and praxia, empirical count verifications, and architectural recommendations for the Phase 3 specification.
- [261106_validity-surfaces-recon](research/261106_validity-surfaces-recon.md) — Comprehensive code reconnaissance verifying Section 3 evidence rows, mapping all D3 read/write surfaces to exact path:line insertion points, root-causing null dependency_provenance, and inventorying reusable machinery in bathos.
- [261104_multiscale-goal-awareness-background](research/261104_multiscale-goal-awareness-background.md) — From-memory literature grounding, measured bathos surface and documented drift episodes behind the multi-scale goal awareness brainstorm
- [261015_claim-appraisal-nlm-research](research/261015_claim-appraisal-nlm-research.md) — NotebookLM (Scientific Rigor notebook 1d786e78) answers on appraisal frameworks, doubt/trust taxonomies, grading and appraiser independence, feeding the spec's appraisal payload
- [261015_exploratory-mode-nlm-research](research/261015_exploratory-mode-nlm-research.md) — NotebookLM (agentic-science notebook 3f0490aa) answers to 7 questions feeding the exploratory-mode contract spec; quotes spot-checked against raw responses
- [260617_literature-parity-workflow-seed](research/260617_literature-parity-workflow-seed.md) — **SEED for the `literature-parity` workflow** (reference-parity-by-text for reimplemented methods; operationalizes the §10.1 track of the rigor doc). Validated build-by-doing on asr/Zeinaty (caught a mechanism-nullifying defect 3 sprints of unit tests missed). Pattern: blind reconstruction ×N → reconcile → adversarial refutation ×M → adjudicate → graded verdict + runnable invariant-test lock. Input for a brainstorm → adversarial-spec → impl sprint (named bathos workflow + skill section + claim-tier wiring).
- [260616_bathos-long-horizon-rigor](research/260616_bathos-long-horizon-rigor.md) — **SEED for claim-level rigor systematization** (from asr worked example): claim-tier pre-registration above the sidecar (Objective-Drift fix); Claim Ledger / Discriminability Map / Confound Register / Union Gate; enforcement ladder L0→L5 + rigor-item→mechanism map; §10 baseline/literature-reimpl fidelity + signal-discrimination probes. Input for research → brainstorm → spec → coherence → backlog DAG.
- [260526_agentic-science-nlm-research-plan](research/260526_agentic-science-nlm-research-plan.md) — NLM research prompts (3 Deep Research + 6 Queries) for agentic science sources beyond May-2026 synthesis
- [260526_agentic-science-nlm-synthesis](research/260526_agentic-science-nlm-synthesis.md) — Oracle-approved synthesis: agentic science rigor findings + bathos v0.6+ / maraxiom / praxia implications

## Decisions
- [260824_campaign-conclude-hooks](decisions/260824_campaign-conclude-hooks.md) — Entry-point-based hook group (bathos.campaign_conclude_hooks) letting external packages react to a concluded campaign without bathos depending on them
- [260721_bp-2-bp-3-synthetic_recovery-confound-negative_check-field-claim-tier-gate-ports](decisions/260721_bp-2-bp-3-synthetic_recovery-confound-negative_check-field-claim-tier-gate-ports.md) — Design decisions for porting asr's C1 invariant gate and C5 negative-claim check into bathos's native claim tier
- [260721_bp2-bp3-claim-tier-gate-ports](decisions/260721_bp2-bp3-claim-tier-gate-ports.md) — Design decisions for porting asr's C1 invariant gate and C5 negative-claim check into bathos's native claim tier
- [260601_sprint-audit-threshold-rationale](decisions/260601_sprint-audit-threshold-rationale.md) — Documents domain rationale for all 7 sprint-audit signal thresholds; resolves schema_overflow_rate semantics (any-key check was a bug; fix: cross-reference against result_schema declared keys) — D5: v0.6 ships self-signed manifest only (content-hash + git-commit-bound); external TSA / OSF deferred to v0.7+
- [260526_adversarial-check-policy](decisions/260526_adversarial-check-policy.md) — D3: `adversarial_check` required for --agent-mode, warn-only for human runs; rationale for asymmetric enforcement
- [260526_bypass-rate-split](decisions/260526_bypass-rate-split.md) — D4: bypass_rate reported as two metrics (bypass_explicit, bypass_in_agent_mode); rationale for not conflating populations
- [260526_manifest-hash-granularity](decisions/260526_manifest-hash-granularity.md) — D2: pre-execution manifest hashes full sidecar (hypothesis + outcomes + adversarial_check + schema); outcome refinement becomes tracked REVISION
- [260526_nonrepudiation-v06](decisions/260526_nonrepudiation-v06.md)

## Preregistration
- [260520_prereg-nonrepudiation-design](preregistration/260520_prereg-nonrepudiation-design.md)

## Reference

## Roadmaps

## Archive
- [handoffs_migrated_260828_001](archive/handoffs_migrated_260828_001.md)

## Misc
- [260515_mission](misc/260515_mission.md)

## Superpowers
> Skill outputs live in `.praxia/docs/superpowers/plans/` and `.praxia/docs/superpowers/specs/.
- [plans](superpowers/plans/) — brainstorming + writing-plans outputs
- [specs](superpowers/specs/) — specification outputs

