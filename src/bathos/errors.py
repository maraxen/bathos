"""Error codes and resolution hints for bathos MCP tools.

Provides a unified BathosErrorCode enum (61 members) that includes:
- 11 aliased codes from GateErrorCode (pre-registration gate failures)
- 5 codes for domain exceptions (catalog, campaign, sidecar, export, invalid params)
- later families: trust ledger, MCP auth, artifact archival, document authoring, the run log, output tiering,
  and the sidecar-lock family (lock_ref_write_failed, lock_not_found, index_dirty; spec 261026)

All MCP tools return envelopes with error_code values from this enum.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any


class BathosErrorCode(str, Enum):  # noqa: UP042 - inheriting str preserves str(Enum) returning Enum member value for serialization
    """Unified error code enumeration for all bathos MCP tools.

    Aliases 11 codes from GateErrorCode, plus the domain-exception codes and the later families listed in the
    module docstring (61 members in all). All codes are lowercase snake_case strings.
    """

    # Aliased from GateErrorCode (11 members)
    SIDECAR_MISSING = "sidecar_missing"
    SIDECAR_INVALID = "sidecar_invalid"
    SIDECAR_HASH_MISMATCH = "sidecar_hash_mismatch"
    NOT_FIRST_OF_KIND = "not_first_of_kind"
    MANIFEST_WRITE_FAILED = "manifest_write_failed"
    ADVERSARIAL_CHECK_MISSING = "adversarial_check_missing"
    HYPOTHESIS_LOCK_MISSING = "hypothesis_lock_missing"
    OUTCOME_EVALUATION_ERROR = "outcome_evaluation_error"
    RESULT_SCHEMA_MISMATCH = "result_schema_mismatch"
    OUTCOME_AMBIGUOUS = "outcome_ambiguous"
    INTERNAL = "internal"

    # New codes for domain exceptions (5 members)
    CATALOG_ERROR = "catalog_error"
    CAMPAIGN_ERROR = "campaign_error"
    SIDECAR_ERROR = "sidecar_error"
    EXPORT_ERROR = "export_error"
    INVALID_PARAM = "invalid_param"

    # Trust ledger (S3, item 3491): a candidate->promoted graduation was refused
    # because the ratchet invariant was not satisfied (no PASS attestation).
    GRADUATION_REFUSED = "graduation_refused"

    # MCP write-seam auth (debt #619): a write-verb MCP tool call was missing
    # or carried an invalid shared-secret token (bathos.mcp_auth).
    AUTH_ERROR = "auth_error"

    # Artifact archival (bathos.artifact_archive): archive-artifact/restore refusals.
    ARCHIVE_ERROR = "archive_error"
    ARCHIVE_DIRTY_TREE = "archive_dirty_tree_refused"
    ARCHIVE_ITEM_NOT_FOUND = "archive_item_not_found"
    ARCHIVE_BUNDLE_NOT_FOUND = "archive_bundle_not_found"

    # Structured document authoring (bathos.authoring): a payload was refused before
    # anything was written, so the target file is untouched.
    DOCUMENT_INVALID = "document_invalid"
    DOCUMENT_CONFLICT = "document_conflict"

    # Project-local run log (bathos.runlog, spec 260925): structured refusals
    # for the D3 gitignore gate, D7 project-id requirement, and the Mode
    # section's BTH_LOG_MODE guard. Inert while the flag is off.
    RUNLOG_NOT_IGNORED = "runlog_not_ignored"
    RUNLOG_PROJECT_ID_MISSING = "runlog_project_id_missing"
    RUNLOG_UNAFFILIATED_PROJECT = "runlog_unaffiliated_project"
    RUNLOG_MODE_REFUSED = "runlog_mode_refused"

    # Output tiering (bathos.output_tiers, spec 261023_output-tiering): refusals of
    # `bth outputs hash` / `adopt`, and of the commands built on the same reference set.
    NO_REFERENCE_HASHES = "no_reference_hashes"
    RUN_NOT_TERMINAL = "run_not_terminal"
    ROOT_OUTSIDE_WORKTREE = "root_outside_worktree"
    ROOT_MISSING = "root_missing"
    RUN_END_CONFLICT = "run_end_conflict"
    ADOPT_CLOSED = "adopt_closed"
    ADOPT_EVENT_NOT_FOUND = "adopt_event_not_found"
    WORKTREE_UNKNOWN = "worktree_unknown"
    WORKTREE_MISSING = "worktree_missing"
    LEGACY_PATH_UNRESOLVED = "legacy_path_unresolved"
    SYMLINK_IN_OUTPUTS = "symlink_in_outputs"
    SPECIAL_FILE_IN_OUTPUTS = "special_file_in_outputs"
    RUN_NOT_FOUND = "run_not_found"
    RUN_PREFIX_AMBIGUOUS = "run_prefix_ambiguous"
    # Distributional breakdown discipline (spec 261026 D3): a run cited by a claim-bound
    # campaign is refused. `BreakdownRefused.code` carries one of these.
    BREAKDOWN_MISSING = "breakdown_missing"
    SIDECAR_UNVERIFIABLE = "sidecar_unverifiable"
    FORK_RECORD_MISSING = "fork_record_missing"
    REQUIRES_LOG_MODE = "requires_log_mode"
    # `bth cold` (step 6).
    OUTPUTS_DRIFTED = "outputs_drifted"
    NO_COLD_ROOT = "no_cold_root"
    ARCHIVE_CONFLICT = "archive_conflict"
    MYXCEL_CAPABILITY_GAP = "myxcel_capability_gap"
    MYXCEL_ERROR = "myxcel_error"
    LOCK_HELD = "lock_held"
    COPY_VERIFY_FAILED = "copy_verify_failed"
    COPY_UNVERIFIABLE = "copy_unverifiable"
    COLD_RUNS_FAILED = "cold_runs_failed"
    # `bth verify --tier outputs` (step 8).
    OUTPUT_COPIES_FAILED = "output_copies_failed"
    OUTPUT_COPIES_UNVERIFIABLE = "output_copies_unverifiable"
    # `bth warm` (step 7).
    WARM_TARGET_EXISTS = "warm_target_exists"
    WARM_MISMATCH = "warm_mismatch"
    NO_VERIFIED_COPY = "no_verified_copy"
    WARM_NOREPLACE_UNSUPPORTED = "warm_noreplace_unsupported"
    WARM_PUBLISH_FAILED = "warm_publish_failed"

    # Sidecar lock as a commit ref (spec 261026): the lock ref could not be written or did not read back.
    LOCK_REF_WRITE_FAILED = "lock_ref_write_failed"
    # `bth lock *` (spec 261026 P3): no refs/bathos/locks/<run_id>, or a command that would stage found a dirty index.
    LOCK_NOT_FOUND = "lock_not_found"
    INDEX_DIRTY = "index_dirty"

    # Step-back reviews & escalation engine (spec 261027).
    STEPBACK_NOT_FOUND = "stepback_not_found"
    STEPBACK_INVALID_SCHEMA = "stepback_invalid_schema"
    STEPBACK_INVALID_RUBRIC = "stepback_invalid_rubric"
    STEPBACK_INDEPENDENCE_VIOLATION = "stepback_independence_violation"
    STEPBACK_INSUFFICIENT_EVIDENCE = "stepback_insufficient_evidence"
    STEPBACK_AGENT_OVERRIDE_REFUSED = "stepback_agent_override_refused"
    STEPBACK_ESCALATION_ACTIVE = "stepback_escalation_active"
    STEPBACK_UNAUTHORIZED_CHAIR = "stepback_unauthorized_chair"
    # Additional stepback codes from spec Section 7.2
    STEPBACK_ACTIVE_HOLD = "stepback_active_hold"
    STEPBACK_CITATION_INVALID = "stepback_citation_invalid"
    RUBRIC_NOT_FOUND = "rubric_not_found"
    RUBRIC_INVALID = "rubric_invalid"
    RUBRIC_VERSION_MISMATCH = "rubric_version_mismatch"
    REVIEWER_CONFLICT_OF_INTEREST = "reviewer_conflict_of_interest"
    ESCALATION_LEVEL_INVALID = "escalation_level_invalid"
    CHAIR_TOKEN_INVALID = "chair_token_invalid"

    # Result validity, supersession & archive (spec 261106).
    RESULT_VOID = "result_void"
    RESULT_AFFECTED = "result_affected"
    RESULT_SUPERSEDED = "result_superseded"
    RESULT_ARCHIVED = "result_archived"
    RESULT_HIDDEN = "result_hidden"
    RESULT_SUSPECT_UNACKNOWLEDGED = "result_suspect_unacknowledged"
    RESULT_UNVERIFIABLE_UNACKNOWLEDGED = "result_unverifiable_unacknowledged"
    ESTIMAND_BOUNDARY_MIXED = "estimand_boundary_mixed"

    # Findings & evidence tiers (spec 261106 Phase 2)
    FINDING_REOPEN_REASON_REQUIRED = "finding_reopen_reason_required"
    FINDING_SETTLED_EVIDENCE_INSUFFICIENT = "finding_settled_evidence_insufficient"
    FINDING_NOT_FOUND = "finding_not_found"
    SUPERSEDED_TARGET_NOT_FOUND = "superseded_target_not_found"
    SPIKE_TIER_CANNOT_SETTLE = "spike_tier_cannot_settle"

    # Archive sweep, doc store & restore (spec 261106 Phase 3)
    ARCHIVE_SWEEP_UNAPPROVED = "archive_sweep_unapproved"
    ARCHIVE_PROPOSAL_STALE = "archive_proposal_stale"
    DOC_STORE_UNAVAILABLE = "doc_store_unavailable"
    RESTORE_CONFLICT = "restore_conflict"
    # Project Charter & Confirmation (spec 261104, slice 1).
    CHARTER_NOT_FOUND = "charter_not_found"
    CHARTER_INVALID = "charter_invalid"
    CHARTER_PIVOT_INCOMPLETE = "charter_pivot_incomplete"
    CHARTER_MANDATE_CHANGED = "charter_mandate_changed"
    CHARTER_AGENT_CONFIRM_REFUSED = "charter_agent_confirm_refused"
    CHARTER_UNAUTHORIZED = "charter_unauthorized"
    CHARTER_LEDGER_UNAVAILABLE = "charter_ledger_unavailable"
    # Bearings blind packet and reading record (spec 261104, slice 2).
    BEARINGS_PACKET_INVALID = "bearings_packet_invalid"
    BEARINGS_PACKET_MISMATCH = "bearings_packet_mismatch"
    BEARINGS_READING_INVALID = "bearings_reading_invalid"
    BEARINGS_READING_NOT_FOUND = "bearings_reading_not_found"
    BEARINGS_NO_CONFIRMED_CHARTER = "bearings_no_confirmed_charter"
    BEARINGS_MAPPING_INVALID = "bearings_mapping_invalid"
    BEARINGS_MAPPER_IS_READER = "bearings_mapper_is_reader"
    # Bearings purpose labels, AC-9 and shadow mode (spec 261104 T7).
    BEARINGS_PACKET_LEAK = "bearings_packet_leak"
    BEARINGS_PURPOSE_LABEL_INVALID = "bearings_purpose_label_invalid"
    BEARINGS_AC9_LABEL_INVALID = "bearings_ac9_label_invalid"
    BEARINGS_SHADOW_CONFIG_INVALID = "bearings_shadow_config_invalid"
    CITATION_INVALID = "citation_invalid"
    GATE_LADDER_CONFIG_INVALID = "gate_ladder_config_invalid"
    PARITY_BACKEND_VERSION_MISMATCH = "parity_backend_version_mismatch"
    PARITY_REGISTER_ERROR = "parity_register_error"
    PARITY_AMEND_ERROR = "parity_amend_error"
    PARITY_ANCHOR_SHA_MISMATCH = "parity_anchor_sha_mismatch"

    # Cross-host run bundles & remote import (spec 261125).
    RUN_BUNDLE_INVALID = "run_bundle_invalid"
    RUN_BUNDLE_TAMPERED = "run_bundle_tampered"
    RUN_BUNDLE_UNSAFE_PATH = "run_bundle_unsafe_path"
    RUN_IMPORT_CONFLICT = "run_import_conflict"
    LEGACY_CATALOG_CANNOT_INGEST = "legacy_catalog_cannot_ingest_log"
    REMOTE_OUTPUTS_UNDECLARED = "remote_outputs_undeclared"
    REMOTE_LAUNCH_FAILED = "remote_launch_failed"

    # Closing verification & 1-unit closing dry-run (#6871).
    CLOSING_SPEC_INVALID = "closing_spec_invalid"
    CLOSING_VERIFICATION_FAILED = "closing_verification_failed"
    CLOSING_MIN_RUNS_NOT_MET = "closing_min_runs_not_met"
    CLOSING_TTL_EXPIRED = "closing_ttl_expired"
    CLOSING_OUTPUTS_INVALID = "closing_outputs_invalid"
    CLOSING_APPROVAL_FAILED = "closing_approval_failed"
    CLOSING_DRY_RUN_FAILED = "closing_dry_run_failed"

    # Runlog index.db rebuild safety (#3372).
    INDEX_REBUILD_DATA_LOSS = "index_rebuild_data_loss"
    INDEX_REBUILD_SCOPE_REFUSED = "index_rebuild_scope_refused"

    # Sidecar / runner hardening (#6870, #6872).
    OUTPUT_WRITE_ISOLATION = "output_write_isolation"
    SYNTHETIC_GUARD_VIOLATED = "synthetic_guard_violated"

    # Human-only campaign approval CLI & T2-32 attestation (#3633).
    CAMPAIGN_APPROVAL_ERROR = "campaign_approval_error"
    CAMPAIGN_APPROVAL_AGENT_REFUSED = "campaign_approval_agent_refused"
    CAMPAIGN_APPROVAL_MISSING = "campaign_approval_missing"
    CAMPAIGN_APPROVAL_DUPLICATE = "campaign_approval_duplicate"
    CAMPAIGN_APPROVAL_DRIFTED = "campaign_approval_drifted"
    CAMPAIGN_APPROVAL_OWNER_MISMATCH = "campaign_approval_owner_mismatch"
    CAMPAIGN_APPROVAL_EXPIRED = "campaign_approval_expired"

    # Scope premises & sensitivity gating (#3711).
    PREMISE_SENSITIVITY_UNRUN = "premise_sensitivity_unrun"

    # Closure Register (#3350).
    AVENUE_NOT_FOUND = "avenue_not_found"
    AVENUE_ALREADY_EXISTS = "avenue_already_exists"
    AVENUE_VALIDATION_ERROR = "avenue_validation_error"
    AVENUE_REOPEN_REASON_REQUIRED = "avenue_reopen_reason_required"

    # Verdict scope, closure strength, addendum supersession & failure taxonomy (#3352, #3354).
    VERDICT_INVALID = "verdict_invalid"
    VERDICT_NOT_FOUND = "verdict_not_found"
    VERDICT_NEGATIVE_UNBACKED = "verdict_negative_unbacked"
    VERDICT_FAILURE_CLASS_INVALID = "verdict_failure_class_invalid"
    VERDICT_CONTROL_REQUIRED = "verdict_control_required"
    VERDICT_ADDENDUM_INVALID = "verdict_addendum_invalid"

    # Measure provenance, calibration probes, & estimand/coverage gates (idea-004, #3096, #2677).
    CALIBRATION_GATE_UNMET = "calibration_gate_unmet"
    ESTIMAND_CONTRACT_INVALID = "estimand_contract_invalid"
    COVERAGE_VALIDATION_UNMET = "coverage_validation_unmet"
    MEASURE_PROVENANCE_MISMATCH = "measure_provenance_mismatch"

    # Direction Checks (#3353).
    DIRECTION_HEADROOM_MISSING = "direction_headroom_missing"
    DIRECTION_HEADROOM_INVALID = "direction_headroom_invalid"
    DIRECTION_HEADROOM_GATE = "direction_headroom_gate"
    DIRECTION_UNRESOLVED_WORK = "direction_unresolved_work"
    DIRECTION_CIRCLING = "direction_circling"

    # Fractional Margin-Burn Ratchets (#4023).
    RATCHET_BASELINE_INVALID = "ratchet_baseline_invalid"
    MARGIN_BURN_UNATTESTED = "margin_burn_unattested"

    # Epistemic Outcomes & Escalation Packets (#3097).
    EPISTEMIC_OUTCOME_INVALID = "epistemic_outcome_invalid"
    ESCALATION_PACKET_NOT_FOUND = "escalation_packet_not_found"
    ESCALATION_PACKET_INVALID = "escalation_packet_invalid"
    ESCALATION_PACKET_CONFLICT = "escalation_packet_conflict"
    EPISTEMIC_UNDECIDABLE_BLOCKED = "epistemic_undecidable_blocked"
    EPISTEMIC_SCOPE_BLOCKED = "epistemic_scope_blocked"

    # Cluster / child bathos version & capability skew (#6928).
    CAPABILITY_SKEW = "capability_skew"

    # Outcome- & class-aware union gate laundering tripwire (WP18).
    LAUNDERING_TRIPWIRE = "laundering_tripwire"

    # Parity WP06 component tree & WP09a RNG checks (spec 261123 §3.5, §3.8).
    PARITY_COMPONENT_ERROR = "parity_component_error"
    PARITY_RNG_ERROR = "parity_rng_error"
    # Parity WP16 supplementary checks (spec 261123 §3.9).
    PARITY_SUPPLEMENTARY_ERROR = "parity_supplementary_error"
    # Parity WP45 pin set & staleness engine (spec 261123 §3.15).
    PARITY_STALE_ERROR = "parity_stale_error"

    # Parity WP09b stream bundles/cursors & WP07 torch capture adapter (spec 261123 §3.5.3, §3.8).
    STREAM_BUNDLE_ERROR = "stream_bundle_error"
    STREAM_UNUSED = "stream_unused"
    STREAM_EXHAUSTED = "stream_exhausted"
    TORCH_ADAPTER_ERROR = "torch_adapter_error"

    # Parity WP05b --verify --reexecute subprocess re-execution error (spec 261123 §3.11.1).
    PARITY_REEXECUTE_ERROR = "parity_reexecute_error"

    # Parity WP30b report diff error (spec 261123 §9.1, §12.2 WP30b).
    PARITY_REPORT_DIFF_ERROR = "parity_report_diff_error"

    # Parity WP50 case-study readiness error (spec 261123 §11.1, §12.2 WP50).
    PARITY_READINESS_ERROR = "parity_readiness_error"

    # MCP workspace / project_root fail-closed resolution (#7234, Track M2).
    MISSING_CONFIG = "missing_config"
    AMBIGUOUS_WORKSPACE_ROOT = "ambiguous_workspace_root"

    # Parity WP47 history and schema evolution error (spec 261123 §3.15.4-5, §12.2 WP47).
    PARITY_HISTORY_ERROR = "parity_history_error"

    # Parity WP28 / Debt #3995 probe record ingest validation error.
    PROBE_INGEST_ERROR = "probe_ingest_error"

    # Invariants WP26 (redsox fold-in).
    INVARIANT_SIBLING_PARITY_REFUSAL = "invariant_sibling_parity_refusal"
    INVARIANT_SEAM_EXPLOSION = "invariant_seam_explosion"

    # Parity store fail-closed location / sync error (Debt #3951).
    PARITY_STORE_ERROR = "parity_store_error"
    PARITY_LEDGER_FORK = "parity_ledger_fork"

    # Per-machine log sync (spec 261223).
    MACHINE_SYNC_ERROR = "machine_sync_error"

    # Parity WP32 standalone bundle ingest errors.
    PARITY_INGEST_ERROR = "parity_ingest_error"
    PARITY_SCHEMA_DISAGREEMENT_ERROR = "parity_schema_disagreement_error"

    # Parity WP24 clean-room policy, marker, canary, sandbox & deny-log errors (spec 261123 §5.3).
    CLEANROOM_POLICY_ERROR = "cleanroom_policy_error"
    CLEANROOM_MARKER_ERROR = "cleanroom_marker_error"
    CLEANROOM_CANARY_ERROR = "cleanroom_canary_error"
    CLEANROOM_SANDBOX_ERROR = "cleanroom_sandbox_error"
    CLEANROOM_DENY_LOG_ERROR = "cleanroom_deny_log_error"
    # Parity WP25 clean-room trace audit & leak scan error (spec 261123 §5.4).
    CLEANROOM_AUDIT_ERROR = "cleanroom_audit_error"
    # Parity record audit pointer regression refusal (#4119).
    PARITY_AUDIT_REGRESSION = "parity_audit_regression"
    # Parity ergonomics (#4120, #4121, #4124).
    PARITY_RECORD_CONFIG_ERROR = "parity_record_config_error"
    PARITY_REGRADE_ERROR = "parity_regrade_error"
    PARITY_SUPERSEDE_ERROR = "parity_supersede_error"
    # Parity attribution & traceability (#4126, #4127, #4128, #7096).
    SELECTOR_INVALID = "selector_invalid"
    NC_EXPECT_CELLS_FAILED = "nc_expect_cells_failed"
    NC_EVIDENCE_UNVERIFIED = "nc_evidence_unverified"
    DISCREPANCY_BASIS_MISMATCH = "discrepancy_basis_mismatch"
    FLAG_PREDICTION_REFUTED = "flag_prediction_refuted"
    DISCREPANCY_JUDGEMENT_INVALID = "discrepancy_judgement_invalid"
    FLAG_ATTRIBUTION_UNVERIFIED = "flag_attribution_unverified"
    CODE_DEFECT_NO_LOCATIONS = "code_defect_no_locations"
    PARITY_UMBRELLA_DISCREPANCY = "parity_umbrella_discrepancy"
    SETTING_DEVIATION_UNDECLARED = "setting_deviation_undeclared"
    NODE_GRAPH_CHANGED = "node_graph_changed"
    GRAPH_KEY_UNAVAILABLE = "graph_key_unavailable"
    SINGLE_SEED_CONTRAST_UNSCATTERED = "single_seed_contrast_unscattered"

    # Unified .bth/ provenance taxonomy (#4146) & pristine-worktree cited runs (#4134).
    PROVENANCE_PATH_IGNORED = "provenance_path_ignored"
    DIRTY_WORKING_TREE = "dirty_working_tree"
    BTH_DOCTOR_ERROR = "bth_doctor_error"
    # Pushed-branch provenance gate (#4272, Phase 1): a finding run whose code is not on a pushed branch.
    UNPUSHED_RUN_CODE = "unpushed_run_code"

    # Declare-time HiTL dialogue (#4147 Phase 1).
    OWNER_ATTESTATION_REQUIRED = "owner_attestation_required"
    AGENT_IMPERSONATION_REFUSED = "agent_impersonation_refused"
    JUDGEMENT_LOW_ENTROPY = "judgement_low_entropy"
    JUDGEMENT_CLONED_RATIONALE = "judgement_cloned_rationale"
    WRONG_IF_TAUTOLOGICAL = "wrong_if_tautological"
    TOLERANCE_HEADROOM_UNJUSTIFIED = "tolerance_headroom_unjustified"
    BATCH_RUBBER_STAMP_FORBIDDEN = "batch_rubber_stamp_forbidden"


# Resolution hints registry: every BathosErrorCode member must have a non-empty entry
RESOLUTION_HINTS: dict[BathosErrorCode, str] = {
    # Aliased from GateErrorCode (copied from prereg._RESOLUTION_HINTS)
    BathosErrorCode.SIDECAR_MISSING: "Create a .bth.toml sidecar adjacent to the script",
    BathosErrorCode.SIDECAR_INVALID: "Fix the sidecar TOML syntax or missing required sections",
    BathosErrorCode.SIDECAR_HASH_MISMATCH: "Re-run 'bth hypothesis lock' to regenerate the manifest",
    BathosErrorCode.NOT_FIRST_OF_KIND: "Use --derived-from to link to the parent run",
    BathosErrorCode.MANIFEST_WRITE_FAILED: "Check write permissions where the lock is written (the repo's .git for lock_location=git, the lock_dir fallback, or the script directory for lock_location=tree)",
    BathosErrorCode.ADVERSARIAL_CHECK_MISSING: "Add adversarial_check to all outcomes.pass blocks in the sidecar",
    BathosErrorCode.HYPOTHESIS_LOCK_MISSING: "Run 'bth hypothesis lock <script>' before executing",
    BathosErrorCode.OUTCOME_EVALUATION_ERROR: "Fix the DuckDB SQL condition in the sidecar outcomes block",
    BathosErrorCode.RESULT_SCHEMA_MISMATCH: "Ensure script output JSON matches the result_schema in the sidecar",
    BathosErrorCode.OUTCOME_AMBIGUOUS: "Ensure exactly one outcome condition evaluates to true",
    BathosErrorCode.INTERNAL: "File a bug report with the full error message",
    # New codes for domain exceptions
    BathosErrorCode.CATALOG_ERROR: "Check catalog integrity with 'bth verify'",
    BathosErrorCode.CAMPAIGN_ERROR: "Verify campaign state and re-run the campaign operation",
    BathosErrorCode.SIDECAR_ERROR: "Verify sidecar file exists and is valid TOML",
    BathosErrorCode.EXPORT_ERROR: "Check write permissions and available disk space",
    BathosErrorCode.INVALID_PARAM: "Verify all required parameters are provided with correct types",
    BathosErrorCode.GRADUATION_REFUSED: "Register a PASS attestation for the product (bth attestation register) before graduating it to promoted",
    BathosErrorCode.AUTH_ERROR: "Supply a valid token= matching ~/.bth/mcp_token (run any `bth` command locally to create it if missing)",
    BathosErrorCode.ARCHIVE_ERROR: "Check the script path and item id; see the error message for the specific refusal",
    BathosErrorCode.ARCHIVE_DIRTY_TREE: "Commit or stash the uncommitted bundle-path changes, then retry",
    BathosErrorCode.ARCHIVE_ITEM_NOT_FOUND: "Verify the item id, or pass stub_path pointing at one of the stub files bth archive-artifact wrote (its embedded pre_archive_sha recovers it without the ledger)",
    BathosErrorCode.ARCHIVE_BUNDLE_NOT_FOUND: "The archive_bundles/<slug>/<item_id>.bundle file referenced by the ledger is missing on this machine -- restore what's recoverable from git history and recover the bundle from a backup or another clone",
    BathosErrorCode.DOCUMENT_INVALID: "The document was NOT written. Fix the reported field errors and unknown keys, then retry -- call doc_schema for the field list and legal values",
    BathosErrorCode.DOCUMENT_CONFLICT: "A document already exists at that path. Pass force=true to overwrite it, or author to a different path",
    BathosErrorCode.RUNLOG_NOT_IGNORED: "Add '/.bth/log/' to .gitignore in the main checkout (or run `bth init` there) before recording runs",
    BathosErrorCode.RUNLOG_PROJECT_ID_MISSING: "Run `bth init --assign-id` in the main checkout, then commit the updated .bth.toml",
    BathosErrorCode.RUNLOG_UNAFFILIATED_PROJECT: "Run from a directory under the project's .bth.toml, or set BTH_WORKSPACE_ROOT to the checkout root; the run would otherwise be filed as unaffiliated with project_id null",
    BathosErrorCode.RUNLOG_MODE_REFUSED: "Unset BTH_LOG_MODE, or run `bth migrate --to-log` to write the real cut-over marker",
    BathosErrorCode.NO_REFERENCE_HASHES: "The run has no reference hash set: declare [outputs] roots in its sidecar and re-run, or (a pre-standard run only) `bth outputs adopt` its output roots",
    BathosErrorCode.RUN_NOT_TERMINAL: "Wait for the run to finish (or reap it) before adopting outputs; a running run's files are still changing",
    BathosErrorCode.ROOT_OUTSIDE_WORKTREE: "Pass --root paths under the run's recorded worktree root (relative paths resolve against it)",
    BathosErrorCode.ROOT_MISSING: "The --root path does not exist under the run's worktree root; check the path or restore the files first",
    BathosErrorCode.RUN_END_CONFLICT: "A live file differs from the hash the run recorded at its end; adopt never re-references a drifted run_end path. Re-run instead",
    BathosErrorCode.ADOPT_CLOSED: "This run declared [outputs] roots, so its reference set is closed to adopt. The fix is a new run",
    BathosErrorCode.ADOPT_EVENT_NOT_FOUND: "No live adopt event with that eid on this run; list the run's adopt events (bth sql over events) and pass the exact eid",
    BathosErrorCode.WORKTREE_UNKNOWN: "This run was imported and its worktree root is not trustworthy: pass --worktree-root <path> to the directory its outputs live under",
    BathosErrorCode.WORKTREE_MISSING: "The run's recorded worktree root does not exist on this machine; restore it, or (imported runs) pass --worktree-root",
    BathosErrorCode.LEGACY_PATH_UNRESOLVED: "A pre-standard output path cannot be placed under the worktree root; pass --worktree-root for an imported run, or accept that path is unrecoverable",
    BathosErrorCode.SYMLINK_IN_OUTPUTS: "A symlink sits under the output roots; replace it with the real file or narrow the roots (links are never followed)",
    BathosErrorCode.SPECIAL_FILE_IN_OUTPUTS: "A FIFO, socket or device sits under the output roots; remove it or narrow the roots",
    BathosErrorCode.RUN_NOT_FOUND: "No run matches that id or prefix; check it with `bth list`",
    BathosErrorCode.RUN_PREFIX_AMBIGUOUS: "The run-id prefix matches several runs; pass more characters of the id",
    BathosErrorCode.BREAKDOWN_MISSING: "Re-run with [breakdown] declared for each worst-case aggregate the verdict reads (or a [breakdown] waive reason written BEFORE the run), or narrow the claim; a waiver added afterwards does not count",
    BathosErrorCode.SIDECAR_UNVERIFIABLE: "The run-time sidecar cannot be recovered (the live file changed since the run and no pinned git ref holds it); re-run the experiment so its sidecar is recorded",
    BathosErrorCode.FORK_RECORD_MISSING: "Validate a format-2 postmortem with a [fork] record that discharges the near_bound obligation (bth postmortem validate <path>)",
    BathosErrorCode.REQUIRES_LOG_MODE: "Output tiering reads the run log; run `bth migrate --to-log` first (legacy catalogs are not supported)",
    BathosErrorCode.OUTPUTS_DRIFTED: "A live output file differs from (or is missing against) the hash the run recorded; nothing was uploaded. A drifted run_end path is never re-referenced: re-run instead (see `bth outputs hash`)",
    BathosErrorCode.NO_COLD_ROOT: "No cold profile resolves, or its myxcel profile has no absolute cold_root: pass --profile, set $BTH_COLD_PROFILE, [tool.bathos.outputs] cold_profile, or ~/.config/bathos/config.toml [outputs]",
    BathosErrorCode.ARCHIVE_CONFLICT: "A final cold name already exists with different content (or only one of the pair exists: half_committed). Nothing was overwritten; to replace it, rerun with --supersede --reason <text>, which renames the old pair aside",
    BathosErrorCode.MYXCEL_CAPABILITY_GAP: "The installed myxcel lacks the `cold` subcommands, or --clean-partials needs `myxcel cold ls` and `myxcel cold rm-partial` and one is missing; upgrade myxcel",
    BathosErrorCode.MYXCEL_ERROR: "A myxcel cold call failed; read the message, check `myxcel socket-status`, then rerun (a rerun resumes, nothing is overwritten)",
    BathosErrorCode.LOCK_HELD: "Another writer (or a killed one) holds <dest>/.bth-lock; if you are sure no writer is alive, rerun with --break-lock (removes the lock only, then resumes)",
    BathosErrorCode.COPY_VERIFY_FAILED: "The remote bytes did not match what was sent; nothing was committed and this attempt's partials were removed (an older myxcel without `cold rm-partial` leaves them under their .partial-<attempt> names, named in the message). Check the host's disk and quota, then rerun with a fresh attempt",
    BathosErrorCode.COPY_UNVERIFIABLE: "The remote bytes could not be re-read (host unreachable, Duo, sandbox); nothing was certified. Fix the connection and rerun, which resumes",
    BathosErrorCode.COLD_RUNS_FAILED: "At least one run failed under --all-uncopied; the message names each run's error_code. Fix those runs and rerun, which skips the copied ones",
    BathosErrorCode.OUTPUT_COPIES_FAILED: "A cold or mirror copy was re-read and its bytes differ from the recorded sha256 (or the cold and mirror records disagree). The measured state is recorded; see `bth outputs where <run>`. Nothing was changed on the host: rewrite the copy with `bth cold <run> --supersede --reason <text>`",
    BathosErrorCode.OUTPUT_COPIES_UNVERIFIABLE: "--strict: at least one copy could not be re-read (host unreachable, Duo, sandbox), so nothing was certified; its state is recorded as unverifiable, not failed. Check `myxcel socket-status` and rerun `bth verify --tier outputs`",
    BathosErrorCode.WARM_TARGET_EXISTS: "`bth warm --to <dir>` writes a new directory only and never replaces one, even an empty one: pick a path that does not exist (nothing at the existing path was touched)",
    BathosErrorCode.WARM_MISMATCH: "The fetched archive, manifest or extracted files do not match the copy record, the manifest or the run's reference hashes (or the archive holds an unsafe or extra member); bathos deleted only its own staging directory and wrote nothing at --to. Run `bth verify --tier outputs`, and supersede the cold copy if it is bad",
    BathosErrorCode.NO_VERIFIED_COPY: "The run has no verified, non-superseded cold or mirror copy to restore from; run `bth cold <run>` or `bth verify --tier outputs` (see `bth outputs where`)",
    BathosErrorCode.WARM_NOREPLACE_UNSUPPORTED: "This kernel or filesystem lacks renameat2 RENAME_NOREPLACE, so bathos will not publish by a replacing rename; the verified copy is kept in the <dir>.bth-warm-<attempt>.partial directory named in the message: move it into place by hand, or use a filesystem that supports the flag",
    BathosErrorCode.LOCK_REF_WRITE_FAILED: "The lock commit-ref under refs/bathos/locks/ could not be written or did not read back identically; check write access to the repo's .git (and that git is installed). `bth run` falls back to the lock_dir and records ref_error in run.lock_written",
    BathosErrorCode.LOCK_NOT_FOUND: "No lock ref refs/bathos/locks/<run_id> in this repo: check the run id, or run `bth lock fetch --apply` to bring locks from a remote clone",
    BathosErrorCode.INDEX_DIRTY: "The git index has staged changes and this `bth lock` command would stage: commit or `git restore --staged` them, then rerun",
    BathosErrorCode.WARM_PUBLISH_FAILED: "The final rename of the verified staging directory failed (permissions, space, a vanished parent); the verified copy is kept in the .partial directory named in the message: fix the cause and move it into place by hand",
    # Step-back reviews & escalation engine (spec 261027).
    BathosErrorCode.STEPBACK_NOT_FOUND: "Verify the review or escalation ID with `bth stepback status <campaign_id>`",
    BathosErrorCode.STEPBACK_INVALID_SCHEMA: "Correct fields in review payload; ensure recommendation is provided for Path B and narrative sections are non-empty",
    BathosErrorCode.STEPBACK_INVALID_RUBRIC: "Fix syntax errors in the rubric TOML definition; ensure all 5 dimensions and weights sum to 1.0",
    BathosErrorCode.STEPBACK_INDEPENDENCE_VIOLATION: "Assign review to an independent agent or researcher who did not author runs in this campaign",
    BathosErrorCode.STEPBACK_INSUFFICIENT_EVIDENCE: "Include at least 2 verified primary catalog citations (e.g. run:<id>, sidecar:<path>#clause) in the review",
    BathosErrorCode.STEPBACK_AGENT_OVERRIDE_REFUSED: "Ask the human committee chair to run `bth stepback resolve --as-human-chair` from an interactive TTY; AI agents cannot resolve Level 3 escalations",
    BathosErrorCode.STEPBACK_ESCALATION_ACTIVE: "Address the active escalation or hold by conducting an independent step-back review before concluding",
    BathosErrorCode.STEPBACK_UNAUTHORIZED_CHAIR: "Verify the chair token in `~/.bth/chair_token` or invoke from an interactive TTY",
    BathosErrorCode.STEPBACK_ACTIVE_HOLD: "Address the active Level 2 hold by conducting an independent step-back review before concluding",
    BathosErrorCode.STEPBACK_CITATION_INVALID: "Verify that all cited runs and sidecars belong to the active campaign under review",
    BathosErrorCode.RUBRIC_NOT_FOUND: "Specify a valid rubric ID from `agent_assets/rubrics/` or install the required rubric file",
    BathosErrorCode.RUBRIC_INVALID: "Fix syntax errors in the rubric TOML definition; ensure all 5 dimensions and weights sum to 1.0",
    BathosErrorCode.RUBRIC_VERSION_MISMATCH: "Use the canonical rubric version matching the content hash; do not modify existing rubric files without bumping version",
    BathosErrorCode.REVIEWER_CONFLICT_OF_INTEREST: "Assign review to an independent agent or researcher who did not author runs in this campaign",
    BathosErrorCode.ESCALATION_LEVEL_INVALID: "Specify a valid escalation level between 0 and 3",
    BathosErrorCode.CHAIR_TOKEN_INVALID: "Verify the chair token in `~/.bth/chair_token` or invoke from an interactive TTY",
    BathosErrorCode.RESULT_VOID: "The requested run was produced by a defective instrument version and is void. Query runs_current or use a replacement run. Pass --include-superseded to inspect history.",
    BathosErrorCode.RESULT_AFFECTED: "The requested run is implicated by an active blast-radius ledger entry. Re-run or clear the flag with audit justification via 'bth blast-radius clear'.",
    BathosErrorCode.RESULT_SUPERSEDED: "The requested run was superseded by a newer run. Use --include-superseded to inspect, or query the successor run.",
    BathosErrorCode.RESULT_ARCHIVED: "The requested script or outputs were archived. Use 'bth restore --item-id <id>' to restore files to workspace.",
    BathosErrorCode.RESULT_HIDDEN: "The requested run is hidden by default due to void, affected, superseded, or archived status. Pass --include-superseded to inspect.",
    BathosErrorCode.RESULT_SUSPECT_UNACKNOWLEDGED: "Run was produced by an unverified toolchain matching a defect range or lacks a required predicate field. To proceed, pass --ack-suspect '<rationale>' (ack_suspect='<rationale>').",
    BathosErrorCode.RESULT_UNVERIFIABLE_UNACKNOWLEDGED: "Run provenance cannot be verified against repository lockfiles. To proceed, pass --ack-unverifiable '<rationale>' (ack_unverifiable='<rationale>').",
    BathosErrorCode.ESTIMAND_BOUNDARY_MIXED: "Attempted to combine runs across an estimand change boundary at a confirmatory gate. Results compute different quantities; separate by epoch or pass --allow-mixed-estimand '<rationale>'.",
    BathosErrorCode.FINDING_REOPEN_REASON_REQUIRED: "The question is already settled. Provide --reopen-reason explaining why prior confirmatory evidence is being challenged.",
    BathosErrorCode.FINDING_SETTLED_EVIDENCE_INSUFFICIENT: "Settling a finding requires at least one active confirmatory run. Elevate supporting evidence before setting status to settled.",
    BathosErrorCode.FINDING_NOT_FOUND: "The specified finding slug or ID was not found in .bth/findings/. Query finding_list to inspect available findings.",
    BathosErrorCode.SUPERSEDED_TARGET_NOT_FOUND: "The target entity specified in supersedes does not exist. Verify the predecessor ID or slug.",
    BathosErrorCode.SPIKE_TIER_CANNOT_SETTLE: "Spike runs are preliminary probes and cannot support a settled finding. Elevate evidence via a confirmatory run.",
    BathosErrorCode.ARCHIVE_SWEEP_UNAPPROVED: "Archive sweep requires an approved proposal file when --apply is set. Run with --dry-run first to generate a proposal.",
    BathosErrorCode.ARCHIVE_PROPOSAL_STALE: "The archive proposal references files or git states that have changed since proposal generation. Re-run --dry-run to regenerate.",
    BathosErrorCode.DOC_STORE_UNAVAILABLE: "The configured documentation store path is not accessible or writable. Check permissions or configuration.",
    BathosErrorCode.RESTORE_CONFLICT: "Restoring this item would overwrite an existing modified or untracked file. Move or rename the destination file first.",
    # Project Charter & Confirmation (spec 261104, slice 1).
    BathosErrorCode.CHARTER_NOT_FOUND: "Create a charter at .bth/charter.toml or scaffold one with 'bth charter draft'",
    BathosErrorCode.CHARTER_INVALID: "Fix syntax, schema, or missing fields in .bth/charter.toml",
    BathosErrorCode.CHARTER_PIVOT_INCOMPLETE: "Provide a disposition ('reaffirm' or 'retire') for every live purpose",
    BathosErrorCode.CHARTER_MANDATE_CHANGED: "Pass --amend-mandate to confirm a charter whose mandate text differs from the last confirmed mandate",
    BathosErrorCode.CHARTER_AGENT_CONFIRM_REFUSED: "Confirmation must be performed directly by the human chair in an interactive terminal or with a chair token",
    BathosErrorCode.CHARTER_UNAUTHORIZED: "Run in an interactive terminal or supply a valid chair token via --chair-token or BTH_CHAIR_TOKEN_PATH",
    BathosErrorCode.CHARTER_LEDGER_UNAVAILABLE: "Charter events need a log-mode catalog whose project log is writable; run 'bth migrate --to-log' or fix the log path, then retry",
    # Bearings blind packet and reading record (spec 261104, slice 2).
    BathosErrorCode.BEARINGS_PACKET_INVALID: "The packet directory is missing, malformed or not empty; build it with 'bth bearings packet' into an empty --out",
    BathosErrorCode.BEARINGS_PACKET_MISMATCH: "The packet bytes or packet_sha256 do not match the reading; rebuild the packet or fix the reading's packet_sha256",
    BathosErrorCode.BEARINGS_READING_INVALID: "Fix the reading file: it needs packet_sha256, reader_id, purposes with ids and text, and citations that are strings or objects",
    BathosErrorCode.BEARINGS_READING_NOT_FOUND: "No recorded reading has that reading_id; record it with 'bth bearings record' first",
    BathosErrorCode.BEARINGS_NO_CONFIRMED_CHARTER: "The charter must be confirmed (and unedited since) before a reading can be compared; ask the owner to run 'bth charter confirm'",
    BathosErrorCode.BEARINGS_MAPPING_INVALID: "The mapping must cover every reading purpose exactly once and name only confirmed charter purpose ids (or null)",
    BathosErrorCode.BEARINGS_MAPPER_IS_READER: "The mapper must be a different agent from the reader; give the mapper its own mapper_id",
    BathosErrorCode.BEARINGS_PACKET_LEAK: "A reader-visible packet byte names a charter purpose id; the packet was not written. Rename the offending file, field or project slug",
    BathosErrorCode.BEARINGS_PURPOSE_LABEL_INVALID: "Write the label as [charter] purpose = \"<slug>\" or a list of slugs (lowercase words joined by single hyphens); 'off-charter' stands alone",
    BathosErrorCode.BEARINGS_AC9_LABEL_INVALID: "A sidecar label names no charter purpose or cannot be read; fix the label or the charter before scoring AC-9",
    BathosErrorCode.BEARINGS_SHADOW_CONFIG_INVALID: "Fix shadow_log_dir (BTH_SHADOW_LOG_DIR, [bearings] in .bth.toml, [tool.bathos.bearings] in pyproject.toml, or [bearings] in ~/.config/bathos/config.toml); the file must parse, the key must be a string, and the path must be outside the project work tree",
    BathosErrorCode.CITATION_INVALID: "Verify that <sources_dir>/manifest.json digests, .numbered.txt coordinates, and blockquote text match the source extracts.",
    BathosErrorCode.GATE_LADDER_CONFIG_INVALID: "Fix the WP17 gate mode-state TOML or family corpus config: ensure min_labels, min_precision_lower_bound, min_recall_lower_bound, threshold_basis, writes_isolated=true, and writes_isolated_enforced_by are present.",
    BathosErrorCode.PARITY_BACKEND_VERSION_MISMATCH: "The comparison backend (e.g. numpy_version) differs from the recorded grade_inputs.comparison_backend. Re-verify in a matching backend environment, or re-grade locally if semantic_match=True confirms all cells, metrics, and verdicts match.",
    BathosErrorCode.PARITY_REGISTER_ERROR: "Ensure the parity declaration is valid, declared in the parity store, and its graded result passes `bth parity grade --verify` before registering.",
    BathosErrorCode.PARITY_AMEND_ERROR: "Provide a valid `amend` judgement with a non-empty rationale (required after results in confirmatory mode), ensure `results_seen` is not declared, and run `bth parity declare` first.",
    BathosErrorCode.PARITY_ANCHOR_SHA_MISMATCH: "The registered declaration file on disk differs from its anchored SHA256. Restore the registered declaration or amend it via `bth parity amend`.",
    BathosErrorCode.RUN_BUNDLE_INVALID: "Inspect the bundle archive and run metadata; re-export with `bth bundle export` (or pass `--allow-missing-sidecar` if the sidecar bytes are unavailable).",
    BathosErrorCode.RUN_BUNDLE_TAMPERED: "Bundle digest or content check failed; do not trust or import this archive -- re-export a fresh bundle from the source host.",
    BathosErrorCode.RUN_BUNDLE_UNSAFE_PATH: "Bundle contains an unsafe member path, link, special file, or exceeds archive limits; reject the archive and re-export from a trusted source.",
    BathosErrorCode.RUN_IMPORT_CONFLICT: "Incoming run events conflict with existing records in the local catalog (equivocation on eid, genesis, terminal status, or run_end hashes); inspect `bth show` and resolve before retrying.",
    BathosErrorCode.LEGACY_CATALOG_CANNOT_INGEST: "Target catalog is in legacy (cool/warm) mode and cannot ingest `.bth/log/imported/` events. Run `bth migrate --to-log` on that catalog directory or target a log-mode catalog with `--catalog-dir`.",
    BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED: "Declare [outputs] roots in the sidecar, pass --output-paths, or set BTH_OUTPUT_DIR before launching remotely (or pass --bth-allow-unbound-outputs).",
    BathosErrorCode.REMOTE_LAUNCH_FAILED: "Verify SSH connectivity (`bth remote test <name>`), remote `bth` availability, and [remotes.<name>] config in .bth.toml; if the job already started remotely, recover via `bth sync --pull --remote-name <remote> --run <run_id>`.",
    # Closing verification & 1-unit closing dry-run (#6871).
    BathosErrorCode.CLOSING_SPEC_INVALID: "Fix the closing TOML manifest: ensure at least one [[run]] group is defined with valid min_runs (>= 0), outcomes/expect_outcome, and non-negative TTL values.",
    BathosErrorCode.CLOSING_VERIFICATION_FAILED: "Inspect the per-group closing report errors (`bth closing verify --json`) and re-run or fix the failing group's runs, sidecar binding, outputs, or TTL.",
    BathosErrorCode.CLOSING_MIN_RUNS_NOT_MET: "Run additional matching experiments until each required [[run]] group meets its declared min_runs threshold.",
    BathosErrorCode.CLOSING_TTL_EXPIRED: "A matched run's timestamp exceeds the configured TTL (ttl_hours/max_age_seconds/ttl_days); re-run the experiment within the validity window.",
    BathosErrorCode.CLOSING_OUTPUTS_INVALID: "One or more matched runs failed outputs-hash integrity (missing reference hashes, drifted files, or missing files); inspect `bth outputs hash <run_id>` and re-run.",
    BathosErrorCode.CLOSING_APPROVAL_FAILED: "Campaign approval check failed for a closing group; verify campaign approval bindings, hashes, and TTL before closing.",
    BathosErrorCode.CLOSING_DRY_RUN_FAILED: "The 1-unit closing dry-run failed execution or post-run closing verification; fix the smoke script, sidecar, or outputs before launching a full sweep.",
    BathosErrorCode.INDEX_REBUILD_DATA_LOSS: "Rebuilding index.db would drop existing runs, events, or projects. Verify all project roots in ~/.bth/projects.toml and import-staging/imported segments are discoverable, or pass --allow-data-loss after backing up index.db.",
    BathosErrorCode.INDEX_REBUILD_SCOPE_REFUSED: "Run index.db rebuild on the local catalog host outside SLURM (with BTH_NO_INGEST unset) where all registered project roots are discoverable.",
    BathosErrorCode.OUTPUT_WRITE_ISOLATION: "Redirect stdout/stderr logs and runner-managed log/state paths outside declared [outputs] roots (e.g. under logs/ or /tmp) so output hashing and write isolation are not violated.",
    BathosErrorCode.SYNTHETIC_GUARD_VIOLATED: "Do not mix --synthetic (or synthetic=True payloads) with real input-path CLI flags (--real-dir, --input-dir, --data-dir, --inputs); run synthetic sanity checks separately from real-data runs.",
    # Human-only campaign approval CLI & T2-32 attestation (#3633).
    BathosErrorCode.CAMPAIGN_APPROVAL_ERROR: "Inspect `bth campaign approval-status` and re-run `bth campaign approve <target>` interactively as the human OWNER.",
    BathosErrorCode.CAMPAIGN_APPROVAL_AGENT_REFUSED: "Campaign approvals are human-only: exit any agent session, unset agent/XTRAX_FRESHNESS_SKIP_* environment variables, and run `bth campaign approve` in an interactive TTY.",
    BathosErrorCode.CAMPAIGN_APPROVAL_MISSING: "No T2-32 approval entry exists for this campaign; generate a request TOML and run `bth campaign approve <batch>` interactively.",
    BathosErrorCode.CAMPAIGN_APPROVAL_DUPLICATE: "Remove duplicate T2-32 [[gates]] entries for this campaign_id in <approvals_dir>/gates/<batch>.gates.toml (or pass --renew when a single entry already exists).",
    BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED: "Committed/working-tree campaign, sidecar, script, target, input, or C..R diff paths drifted from the approved commit; regenerate the request at HEAD and re-approve with `--renew`.",
    BathosErrorCode.CAMPAIGN_APPROVAL_OWNER_MISMATCH: "Verify <approvals_dir>/gates/OWNER is a single committed line `Name <email>`, git config user.name/user.email match OWNER, and OWNER/gates commits were authored and committed by OWNER (or pass --bootstrap-owner).",
    BathosErrorCode.CAMPAIGN_APPROVAL_EXPIRED: "The T2-32 approval TTL has expired or attested_at is invalid/future-dated; re-approve the batch interactively with `bth campaign approve <batch> --renew`.",
    # Scope premises & sensitivity gating (#3711).
    BathosErrorCode.PREMISE_SENSITIVITY_UNRUN: "Run the missing sensitivity check(s) and link a passing same-project completed run ID in sensitivity_check, or obtain an unconditional owner_ruling (with quote and YYYY-MM-DD date) before confirmatory claim registration.",
    # Closure Register (#3350).
    BathosErrorCode.AVENUE_NOT_FOUND: "The specified avenue ID does not exist in .bth/closures.toml. Run 'bth avenue list' to inspect registered avenues.",
    BathosErrorCode.AVENUE_ALREADY_EXISTS: "An avenue with that ID already exists in .bth/closures.toml. Use 'bth avenue update' or 'bth avenue reopen' instead.",
    BathosErrorCode.AVENUE_VALIDATION_ERROR: "Fix the invalid field, status/strength combination, scope, supersedes target, or link reference in .bth/closures.toml and run 'bth avenue validate'.",
    BathosErrorCode.AVENUE_REOPEN_REASON_REQUIRED: "This avenue is closed or void. Provide a non-empty --reason / --reopen-reason addressing its stored limiting_mechanism and reopen_condition.",
    # Verdict scope, closure strength, addendum supersession & failure taxonomy (#3352, #3354).
    BathosErrorCode.VERDICT_INVALID: "Fix the verdict schema, scope types (scope.n/L cannot be bool), or missing required outcome/fields and re-run 'bth verdict validate'.",
    BathosErrorCode.VERDICT_NOT_FOUND: "No verdict or document matched that ID or path. Run 'bth verdict ls' to list discovered verdicts.",
    BathosErrorCode.VERDICT_NEGATIVE_UNBACKED: "Negative verdicts require closure_strength ('mechanism'|'testbed'|'instrument-caveated'), non-empty non-placeholder reopen_condition, variables_never_varied when scoped, and mechanistic+control backing for 'mechanism' closures.",
    BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID: "Set failure_class to one of: objective_limited, support_or_constraint_limited, gradient_absent, landscape_limited, instrument_or_fitter, undetermined.",
    BathosErrorCode.VERDICT_CONTROL_REQUIRED: "Provide a non-empty, non-placeholder establishing_control reference for determined failure_class values, or set failure_class = 'undetermined' if not yet isolated.",
    BathosErrorCode.VERDICT_ADDENDUM_INVALID: "Fix the [addendum] fields: amends (non-empty target), reason (non-empty when retracting), and supersedes_claim (string or list of non-empty strings).",
    # Measure provenance, calibration probes, & estimand/coverage gates (idea-004, #3096, #2677).
    BathosErrorCode.CALIBRATION_GATE_UNMET: "Run an explicit calibration probe (stage_name='calibration' with [calibrate] floor/ceiling or >=2-rung sweep) and link its valid, non-expired run ID in [calibration_gate].probe_run (or clear calibration_uncertain after establishing dynamic range).",
    BathosErrorCode.ESTIMAND_CONTRACT_INVALID: "Fix [estimand], [[nulls]], or [[assumptions]] in the sidecar: ensure [estimand].quantity/form/reported_with are valid, significance nulls have prior_on_h0 >= 0.05 and distinct decision_table outcomes/actions, and confirmatory assumptions are verified or explicitly waived.",
    BathosErrorCode.COVERAGE_VALIDATION_UNMET: "Run a catalog-backed coverage or power validation script (coverage_run_type='coverage_validation' or 'power_validation', n_replicates >= 20, empirical within tolerance of nominal) and reference its run ID in [estimand].coverage_run / [[nulls]].power_run.",
    BathosErrorCode.MEASURE_PROVENANCE_MISMATCH: "Align [outcomes.<label>].threshold_convention (or [benchmark].regression_threshold_convention) with [result_schema_meta.<col>].convention and declare defining_source, convention, measures, question_needs, and blind_spots.",
    # Direction Checks (#3353).
    BathosErrorCode.DIRECTION_HEADROOM_MISSING: "Intermediate-metric campaigns/sidecars must declare a distinct end_metric and either a headroom_run_id or both non-placeholder headroom_waiver and headroom_waiver_owner.",
    BathosErrorCode.DIRECTION_HEADROOM_INVALID: "Link a completed (exit_code=0, non-error/non-hidden) headroom run that records end_metric in results/metadata and carries oracle-vs-baseline headroom provenance.",
    BathosErrorCode.DIRECTION_HEADROOM_GATE: "Intermediate-metric headroom limit N reached without a valid headroom run. Run and link an end-metric oracle-vs-baseline headroom check, target the end metric directly, or complete an independent step-back review.",
    BathosErrorCode.DIRECTION_UNRESOLVED_WORK: "Avenue-scoped unrun built arms or stale open sibling campaigns remain. Run or archive the unresolved arms/siblings before closing negative, or supply a non-placeholder --ack-unresolved-arms rationale.",
    BathosErrorCode.DIRECTION_CIRCLING: "This avenue has been reopened K times without a structured scope change or independent step-back clearance. Change structured scope (scope_n, scope_model, scope_regime, or target_metric) or complete an independent step-back review.",
    # Fractional Margin-Burn Ratchets (#4023).
    BathosErrorCode.RATCHET_BASELINE_INVALID: "Link [ratchet].baseline_ref (or [benchmark].baseline_ref) to a completed (exit_code=0, same project_slug, non-hidden) run with >=8 characters that records the ratchet gate metrics.",
    BathosErrorCode.MARGIN_BURN_UNATTESTED: "Address the margin-burn ratchet breach/excess, add a non-placeholder [ratchet] justification + justification_owner before running, discharge via postmortem, or pass --ack-margin-burn '<rationale>'.",
    # Epistemic Outcomes & Escalation Packets (#3097).
    BathosErrorCode.EPISTEMIC_OUTCOME_INVALID: "Provide complete non-placeholder epistemic metadata: deciding_check + quantified deciding_check_cost for undecidable_with_this_data; an open valid escalation_packet_id for escalated; or stop_basis (decision, non-empty remaining_options, why_unchanged) for stopped_no_decision_change.",
    BathosErrorCode.ESCALATION_PACKET_NOT_FOUND: "Create the escalation packet under .bth/escalations/<id>.toml via `bth escalate create` or verify the packet ID with `bth escalate list`.",
    BathosErrorCode.ESCALATION_PACKET_INVALID: "Fix the escalation packet TOML: ensure schema_version='1.0', valid id matching filename, >=2 options with matching cost_per_option entries, non-empty what_was_tried and evidence_paths, valid recommendation, and non-placeholder [blocked_scope].",
    BathosErrorCode.ESCALATION_PACKET_CONFLICT: "The escalation packet already exists or is already resolved. Inspect it with `bth escalate show <id>` or create a new packet with a distinct ID.",
    BathosErrorCode.EPISTEMIC_UNDECIDABLE_BLOCKED: "Downstream building on an unresolved undecidable_with_this_data run is blocked. Run the deciding check with `bth run --deciding-check-for <run_id> ...` (with a valid scope-linked non-neutral result) before proceeding.",
    BathosErrorCode.EPISTEMIC_SCOPE_BLOCKED: "This target falls inside an open escalation packet's blocked_scope or an active stopped_no_decision_change line. Resolve the escalation packet via interactive CLI `bth escalate resolve`, or revise the hypothesis/sidecar before continuing.",
    # Cluster / child bathos version & capability skew (#6928).
    BathosErrorCode.CAPABILITY_SKEW: "Upgrade bathos so local, cluster, and child environments match the required parity ring, capabilities, and commit (e.g. `uv tool install --force git+https://github.com/maraxen/bathos@<commit>` or `uv tool install --force .`).",
    # Outcome- & class-aware union gate laundering tripwire (WP18).
    BathosErrorCode.LAUNDERING_TRIPWIRE: "Confirmatory run matches a prior exploratory run without [holdout] or derived_from_observation. Add a fresh [holdout] or promote via an observation before concluding.",
    # Parity WP06 component tree & WP09a RNG checks (spec 261123 §3.5, §3.8).
    BathosErrorCode.PARITY_COMPONENT_ERROR: "Fix the [[component]] tree declaration or execution order (acyclic parents, root with parent='', distinct sibling order, children before composite parent).",
    BathosErrorCode.PARITY_RNG_ERROR: "Declare every RNG draw site under [rng] or remove undeclared random draws/generator constructions from deterministic parity code.",
    # Parity WP09b stream bundles/cursors & WP07 torch capture adapter (spec 261123 §3.5.3, §3.8).
    BathosErrorCode.STREAM_BUNDLE_ERROR: "Ensure the sealed stream bundle directory, manifest, .npz archive, and SHA-256 pin file exist, are untampered, and contain every declared draw site stem.",
    BathosErrorCode.STREAM_UNUSED: "Ensure every injected RNG draw site is fully consumed (cursor == length) before finalizing the stream injector.",
    BathosErrorCode.STREAM_EXHAUSTED: "Ensure the implementation does not read past the end of an injected RNG stream (re-record the reference stream or align draw counts per site).",
    BathosErrorCode.TORCH_ADAPTER_ERROR: "Install the bathos[torch] extra (`torch>=2.0`) and ensure forward hooks return None without perturbing model outputs.",
    # Parity WP16 supplementary checks (spec 261123 §3.9).
    BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR: "Fix the [[check]] supplementary-check registration, positive/negative controls, or G15 no-relax invariant violation.",
    # Parity WP45 pin set & staleness engine (spec 261123 §3.15).
    BathosErrorCode.PARITY_STALE_ERROR: "Re-run affected evidence runs, regenerate stale fixtures, or re-grade the parity record against the target revisions (`bth parity stale`).",
    # Parity WP05b re-execution (spec 261123 §3.11.1).
    BathosErrorCode.PARITY_REEXECUTE_ERROR: "Pass --verify alongside --reexecute and ensure stored evidence runs record valid executable argv/command entries that exit cleanly.",
    # Parity WP30b report diff (spec 261123 §9.1, §12.2 WP30b).
    BathosErrorCode.PARITY_REPORT_DIFF_ERROR: "Pass two valid parity_report.v1 JSON files to `bth parity report diff <report_a> <report_b>`.",
    # Parity WP50 case-study readiness (spec 261123 §11.1, §12.2 WP50).
    BathosErrorCode.PARITY_READINESS_ERROR: "Fix every unmet C1-C11 criterion named in the readiness report at the evaluated --bar (preprint|submission) and re-run `bth parity readiness`.",
    # MCP workspace / project_root fail-closed resolution (#7234, Track M2).
    BathosErrorCode.MISSING_CONFIG: "Pass project_root explicitly, set BTH_WORKSPACE_ROOT, configure a single MCP workspace root, or run from a project directory with .bth.toml (run `bth init` to create one).",
    BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT: "Multiple or mixed MCP workspace roots are active; pass an explicit project_root argument or set BTH_WORKSPACE_ROOT.",
    # Parity WP47 history and schema evolution (spec 261123 §3.15.4-5, §12.2 WP47).
    BathosErrorCode.PARITY_HISTORY_ERROR: "Check the parity store path, revision identifiers (`<record_id>@<sha12>` or `<record_id>`), and registered schema upgrade functions (`bth parity history`).",
    # Parity WP28 / Debt #3995 probe record ingest validation error.
    BathosErrorCode.PROBE_INGEST_ERROR: "Ensure every probe record under <BTH_OUTPUT_DIR>/probe_records/*.probe.json conforms to PROBE_RECORD_JSON_SCHEMA and includes a non-empty, known device_kind when stage >= 2.",
    # Invariants WP26 (redsox fold-in).
    BathosErrorCode.INVARIANT_SIBLING_PARITY_REFUSAL: "Disable sibling_parity_governed in the invariants config; sibling-parity tests belong in the target codebase.",
    BathosErrorCode.INVARIANT_SEAM_EXPLOSION: "Narrow target_source_root or increase max_seams_threshold in the invariants config.",
    # Parity store fail-closed location / sync error (Debt #3951).
    BathosErrorCode.PARITY_STORE_ERROR: "Configure the parity store outside any .git or .myxcel_provenance.json checkout (or opt in explicitly with allow_in_repo=True, --allow-in-repo-store, or BTH_ALLOW_IN_REPO_PARITY_STORE=1).",
    BathosErrorCode.PARITY_LEDGER_FORK: "Two hosts appended to the same parity ledger. Keep both copies unchanged, compare them from the entry named in the message, choose which one continues, and append from one host only.",
    BathosErrorCode.MACHINE_SYNC_ERROR: "Check `myxcel socket-status <machine>`, then rerun `bth sync --machine <machine>`; an interrupted pull continues where it stopped.",
    # Parity WP32 standalone bundle ingest errors.
    BathosErrorCode.PARITY_INGEST_ERROR: "Verify the standalone parity bundle integrity, container array digests, and packed adapter manifests before re-running `bth parity ingest`.",
    BathosErrorCode.PARITY_SCHEMA_DISAGREEMENT_ERROR: "Resolve the disagreement between the standalone runner schema validator and bathos.parity.schema before re-running `bth parity ingest`.",
    # Parity WP24 clean-room policy, marker, canary, sandbox & deny-log errors.
    BathosErrorCode.CLEANROOM_POLICY_ERROR: "Verify the clean-room deny policy TOML, SHA-256 hash, and policy root coverage before starting the session.",
    BathosErrorCode.CLEANROOM_MARKER_ERROR: "Verify `.bathos-cleanroom.toml` at the worktree root has valid `record_id`, 64-hex `deny_policy_sha256`, and `mode` (off|shadow|advisory|enforce).",
    BathosErrorCode.CLEANROOM_CANARY_ERROR: "Plant canaries under all denied directory roots before session start and ensure the canary verifier asserts ENOENT absence (never EACCES).",
    BathosErrorCode.CLEANROOM_SANDBOX_ERROR: "Ensure bubblewrap (`bwrap`) and user namespaces are available on Linux when requiring OS-level isolation.",
    BathosErrorCode.CLEANROOM_DENY_LOG_ERROR: "Verify the parity store deny log and session latch files are writable and untampered.",
    # Parity WP25 clean-room trace audit & leak scan error.
    BathosErrorCode.CLEANROOM_AUDIT_ERROR: "Check the parity record declaration, worktree path, deny policy, transcript archive, and parity store before re-running `bth cleanroom audit`.",
    # Parity record audit pointer regression refusal (#4119).
    BathosErrorCode.PARITY_AUDIT_REGRESSION: "Re-run `bth parity audit` with full tier/check coverage (including --report-path and without --cell), or pass --force-regression-reason with a non-empty justification to override the pointer.",
    # Parity ergonomics (#4120, #4121, #4124).
    BathosErrorCode.PARITY_RECORD_CONFIG_ERROR: "Check `[parity.records.<id>]` in `.bth.toml` (allowed keys: store, catalog, declaration, project_root) or pass flags explicitly.",
    BathosErrorCode.PARITY_REGRADE_ERROR: "Inspect the `report diff` changes shown and re-run `bth parity regrade` with `--accept-changes --reason '<why>'` if intentional.",
    BathosErrorCode.PARITY_SUPERSEDE_ERROR: "Specify `--record <id>` (or `--decl-path`), provide a non-empty `--reason` when recording edges, and ensure replacement runs are strictly later.",
    # Unified .bth/ provenance taxonomy (#4146) & pristine-worktree cited runs (#4134).
    BathosErrorCode.PROVENANCE_PATH_IGNORED: "Narrow `.git/info/exclude` or `.gitignore` (run `bth doctor --fix-ignores`) so committed `.bth/` provenance paths can be tracked.",
    BathosErrorCode.DIRTY_WORKING_TREE: "Clean tracked/untracked files shown, update `.git/info/exclude` (`bth doctor --fix-ignores`), or run with `--bth-pristine`.",
    BathosErrorCode.BTH_DOCTOR_ERROR: "Inspect reported rules from `git check-ignore -v` (edit `.gitignore` or global excludes manually if outside `.git/info/exclude`).",
    BathosErrorCode.UNPUSHED_RUN_CODE: "Commit and push the code the run uses (see the commands in the refusal), or pass `--bth-allow-unpushed-reason '<why>'` for a one-off exemption. `[run.pushed] policy = \"warn\"` in `.bth.toml` lowers the gate to a warning.",
    # Parity attribution & traceability (#4126, #4127, #4128, #7096).
    BathosErrorCode.SELECTOR_INVALID: "Fix the cell selector keys/types (`cell_ids`, `use_id`, `component_id`, `knob_setting`, `axis_value`/`axis_values`, `data_tier`, `pairing`) and ensure every selector matches at least one planned cell.",
    BathosErrorCode.NC_EXPECT_CELLS_FAILED: "Ensure negative control evidence tests the complete required domain, recomputes failures matching expect_cells, and does not include baseline-failing cells under domain_scope='agreeing_only'.",
    BathosErrorCode.NC_EVIDENCE_UNVERIFIED: "Ensure active negative_controls/<record>/<use_id>.json and all pinned nc_run_ids_by_use / first_nc_run_ids_by_use snapshots exist, are untampered, and link to completed runs.",
    BathosErrorCode.DISCREPANCY_BASIS_MISMATCH: "Match the discrepancy's frozen ledger entry for its declared prediction_basis (full discrepancy_entry_sha256 for pre_results/post_hoc; hypothesis_sha256 before arm runs and Stage-B KIND_ATTRIBUTION for pre_ablation).",
    BathosErrorCode.FLAG_PREDICTION_REFUTED: "A pre-registered pre_ablation or pre_results discrepancy prediction achieved zero recall (all predicted cells agreed); investigate the discrepancy or re-register as post_hoc.",
    BathosErrorCode.DISCREPANCY_JUDGEMENT_INVALID: "Ensure discrepancy/waiver judgements exist in the record's judgements ledger, have valid non-empty hashes, and satisfy clean-room redaction parity.",
    BathosErrorCode.FLAG_ATTRIBUTION_UNVERIFIED: "Provide a valid [[attribution]] suite with pinned run_id per non-baseline arm passing G24/G25/G06/G07 and matching baseline inputs/reference.",
    BathosErrorCode.CODE_DEFECT_NO_LOCATIONS: "Add at least one [[discrepancy.locations]] entry (source, at, says) for every code_defect discrepancy.",
    BathosErrorCode.PARITY_UMBRELLA_DISCREPANCY: "Split multi-location code_defect entries into separate defect-level discrepancies or attach a resolve_discrepancy judgement.",
    BathosErrorCode.SETTING_DEVIATION_UNDECLARED: "Declare a linked [[discrepancy]] (kind='policy_difference' or 'code_defect') with setting_id='<id>' before mutating [reference_settings.<id>].",
    BathosErrorCode.NODE_GRAPH_CHANGED: "Inspect the changed compared_call node graph pins and either link a [[discrepancy]] or record a clean-refactor amend judgement.",
    BathosErrorCode.GRAPH_KEY_UNAVAILABLE: "Ensure every compared_call under [[component]] with track_node_graph=true emits coverage='graph_key' rather than file_hash/WASM fallback.",
    BathosErrorCode.SINGLE_SEED_CONTRAST_UNSCATTERED: "Provide [provenance].n_seeds >= 2, cite dispersion (scatter_ref/sigma_est/se_est), or mark [experiment].deterministic = true for comparative/stochastic sidecars.",
    BathosErrorCode.OWNER_ATTESTATION_REQUIRED: "Newly synthesized F1/F2 dialogue commitments require an interactive TTY owner confirmation with actor.kind='person'. Replay of already-stored judgements via non-TTY `bth parity declare` remains allowed.",
    BathosErrorCode.AGENT_IMPERSONATION_REFUSED: "Do not supply actor.kind='person' through --answers, MCP, or a non-TTY session. Owner attestation must come from an interactive TTY confirmation.",
    BathosErrorCode.JUDGEMENT_LOW_ENTROPY: "Write a rationale or wrong_if with at least three non-stopword tokens, or a concise falsifiable clause that names a comparator, quantity, or failure token (for example 'rank order flips' or 'ULP > 4').",
    BathosErrorCode.JUDGEMENT_CLONED_RATIONALE: "Give each judgement a distinct rationale and wrong_if; do not copy the same text across subjects or clone rationale into wrong_if (Jaccard/trigram similarity must stay at or below 0.75).",
    BathosErrorCode.WRONG_IF_TAUTOLOGICAL: "Replace tautological wrong_if text ('if it fails', 'if the test fails') with an observable quantity, comparator, direction, or numeric/structural condition.",
    BathosErrorCode.TOLERANCE_HEADROOM_UNJUSTIFIED: "Tighten the owner_stated atol/rtol below max(1e-2, 1e4 * eps_dtype), switch basis to decomposition_floor or published_precision, declare precision_amplification, or record an explicit owner ruling acknowledging the loose bound.",
    BathosErrorCode.BATCH_RUBBER_STAMP_FORBIDDEN: "F2 EXCEPTION_REQUIRED items must be ruled individually; do not answer 'a' or 'accept all'.",
}


# Exception class name to BathosErrorCode registry (AC-7 maintenance trap).
# Maps domain exception class names to their error codes for CI assertion.
EXCEPTION_TO_CODE: dict[str, BathosErrorCode] = {
    # Gate errors
    "GateError": BathosErrorCode.INTERNAL,
    # Env-capture probe's per-plugin bound (envcap_probe.py, WP12a). A private control-flow
    # signal, a BaseException by design so a plugin cannot swallow it. It is caught inside the
    # probe and becomes failed:timeout, so it never reaches the MCP envelope; registered only
    # so the registration test sees every raised class as accounted for.
    "_PluginTimeout": BathosErrorCode.INTERNAL,
    # Run-start anchoring budget (prereg_status.py, WP19 review). A private control-flow signal
    # raised inside the bounded evaluation and turned into the status reason `anchor_timeout`;
    # it never reaches the MCP envelope. Registered so the registration test sees it accounted for.
    "AnchorDeadlineExceeded": BathosErrorCode.INTERNAL,
    # Project config: an invalid `.bth.toml [enforcement]` block (protamer #1960 / bathos #2210).
    # Raised, never swallowed, so a typo cannot silently leave the sidecar gate off.
    "EnforcementConfigError": BathosErrorCode.INVALID_PARAM,
    # Project config: a malformed `track_packages` list (#2946). Refuses the run, never guesses.
    "DependencyProvenanceConfigError": BathosErrorCode.INVALID_PARAM,
    # Catalog errors
    "CatalogError": BathosErrorCode.CATALOG_ERROR,
    "CorruptDatabaseError": BathosErrorCode.CATALOG_ERROR,
    "CompactionLockedError": BathosErrorCode.CATALOG_ERROR,
    # The ingest lock stayed held past a caller's bounded wait (run-end ingest, PR #111).
    "IngestLockTimeout": BathosErrorCode.CATALOG_ERROR,
    # Campaign errors
    "CampaignError": BathosErrorCode.CAMPAIGN_ERROR,
    # Claim-bound breakdown refusal (spec 261026 D3). Carries its own, more specific `.code`
    # (breakdown_missing / sidecar_unverifiable / fork_record_missing); this is the class fallback.
    "BreakdownRefused": BathosErrorCode.CAMPAIGN_ERROR,
    # A run-id prefix matching several runs (bathos.query.lookup_run).
    "AmbiguousRunId": BathosErrorCode.RUN_PREFIX_AMBIGUOUS,
    # Sidecar errors
    "SidecarError": BathosErrorCode.SIDECAR_ERROR,
    # Export errors
    "ExportError": BathosErrorCode.EXPORT_ERROR,
    # Figure registry errors (S7, item 3490): a figure_entry payload carried a
    # forbidden inline field (verdict/strength/content_hash/outcome/gate).
    "FigureEntrySchemaError": BathosErrorCode.INVALID_PARAM,
    # Trust ledger errors (S3, item 3491): a graduation was refused because the
    # ratchet invariant (a PASS attestation must exist) was not satisfied.
    "GraduationRefused": BathosErrorCode.GRADUATION_REFUSED,
    # Attestation errors (S4, item 3492; debt #638 fix): register_attestation
    # rejected an attestation that failed validate_attestation (e.g. missing
    # required evidence fields) rather than silently anchoring it.
    "AttestationValidationFailed": BathosErrorCode.SIDECAR_INVALID,
    # MCP write-seam auth (debt #619): missing/invalid shared-secret token on a
    # write-verb MCP tool call.
    "McpAuthError": BathosErrorCode.AUTH_ERROR,
    # ── backlog #4077 ────────────────────────────────────────────────────────
    # Five exceptions that were raised in src/bathos/ with no entry here, so
    # test_every_domain_exception_has_registered_code had been failing on main.
    #
    # All five map onto EXISTING codes rather than new enum members. Adding a
    # code changes the public error taxonomy every MCP caller sees, which is a
    # design decision, not a test fix — and the two are deliberately not made in
    # the same change. Where the fit below is imperfect it is called out rather
    # than papered over.
    #
    # Rule-card corpus (step 1): raised for a malformed card *and* for an
    # unknown card id. The user-facing case is `bth ref show BADID`, hence
    # INVALID_PARAM; a genuinely corrupt corpus is the rarer path and would read
    # better as its own code.
    "CorpusError": BathosErrorCode.INVALID_PARAM,
    # cisternal plugin-bundle export failure — same family as ExportError.
    "PluginExportError": BathosErrorCode.EXPORT_ERROR,
    # Bad caller input to a stats gate (wrong shape, insufficient n).
    "StatsGateInputError": BathosErrorCode.INVALID_PARAM,
    # Campaign DAG edge would introduce a cycle (campaign_edges.py).
    "CycleRejectedError": BathosErrorCode.CAMPAIGN_ERROR,
    # IMPERFECT FIT, deliberately: the `stats` extra (scipy) is not installed.
    # That is an environment/packaging condition, not an internal fault, and
    # INTERNAL is being used as the catch-all because no DEPENDENCY_MISSING code
    # exists. Worth revisiting alongside any future taxonomy change.
    "ScipyUnavailableError": BathosErrorCode.INTERNAL,
    # Reaper errors (bathos.reap): --older-than-h floor validation or other orphan-reaping issues.
    "ReapError": BathosErrorCode.INVALID_PARAM,
    # bth backfill-declarations outside log mode.
    "BackfillError": BathosErrorCode.INVALID_PARAM,
    # Artifact archival (bathos.artifact_archive): archive-artifact/restore refusals.
    "ArchiveError": BathosErrorCode.ARCHIVE_ERROR,
    "DirtyTreeError": BathosErrorCode.ARCHIVE_DIRTY_TREE,
    "ArtifactNotFoundError": BathosErrorCode.ARCHIVE_ITEM_NOT_FOUND,
    "BundleNotFoundError": BathosErrorCode.ARCHIVE_BUNDLE_NOT_FOUND,
    # Cluster catalog identity mismatch (cluster_catalog.py): the local
    # .bth/catalog disagrees with the remote root's catalog -- same
    # integrity family as CatalogError.
    "CatalogIdentityError": BathosErrorCode.CATALOG_ERROR,
    # Structured document authoring (bathos.authoring.ledger): the append-only
    # mutation ledger could not be written inside a repository where it should
    # have been. The document write is rolled back, so this surfaces as an
    # invalid-document refusal rather than a partially-recorded success.
    "LedgerAppendError": BathosErrorCode.DOCUMENT_INVALID,
    # Project-local run log (bathos.runlog, spec 260925).
    "LogNotIgnoredError": BathosErrorCode.RUNLOG_NOT_IGNORED,
    "ProjectIdMissingError": BathosErrorCode.RUNLOG_PROJECT_ID_MISSING,
    "LogModeRefusedError": BathosErrorCode.RUNLOG_MODE_REFUSED,
    # Debt #3201 / #3210: a slug-bearing run resolved to the unaffiliated log, so it would carry
    # no project_id. The cause is an unbound checkout (no .bth.toml / repo at the resolved root),
    # not a missing id, so it gets its own code and hint (`bth init --assign-id` would not help).
    "UnaffiliatedProjectError": BathosErrorCode.RUNLOG_UNAFFILIATED_PROJECT,
    # ── debt 1996 ────────────────────────────────────────────────────────────
    # Five more exceptions raised in src/bathos/ with no entry here, which kept
    # test_every_domain_exception_has_registered_code red on main. Same rule as
    # backlog #4077 above: map onto EXISTING codes (a new code changes the public
    # error taxonomy every MCP caller sees, which is a design decision, not a test
    # fix) and call out the imperfect fits instead of papering over them.
    #
    # AC-19: a `.wal` remained after closing the staged index copy, so the swap of
    # the real index.db was refused. Catalog integrity family.
    "IngestWalRemainsError": BathosErrorCode.CATALOG_ERROR,
    # `~/.bth/projects.toml` exists but does not parse, and is deliberately never
    # overwritten. IMPERFECT FIT: a corrupt project registry is not the catalog
    # proper, but it is the same never-clobber integrity family and no REGISTRY code
    # exists.
    "RegistryUnreadableError": BathosErrorCode.CATALOG_ERROR,
    # D6: `run.started` could not be appended to the project log or its fallback, so
    # the script is deliberately not launched. The run log is the catalog's write
    # path. IMPERFECT FIT: nothing is wrong with the caller's input.
    "RunNotLaunchedError": BathosErrorCode.CATALOG_ERROR,
    # `squeue` could not be queried at all (unreachable host, timeout, non-zero
    # exit) and migration fails closed. IMPERFECT FIT, deliberately: an
    # environment/cluster condition, not an internal fault; INTERNAL is the
    # catch-all, as for ScipyUnavailableError, because no DEPENDENCY_UNAVAILABLE
    # code exists.
    "SqueueUnavailableError": BathosErrorCode.INTERNAL,
    # The installed myxcel lacks a capability bathos needs (debt 1993): not
    # transient, and only fixable in myxcel. IMPERFECT FIT, for the same reason as
    # above; the INTERNAL hint ("file a bug report") at least points the right way.
    "MyxcelCapabilityGapError": BathosErrorCode.INTERNAL,
    # The bth-preflight-hook could not run or parse `bth preflight` (spec 261016 P1).
    # Caught inside the hook and reported on stderr; never crosses the MCP boundary.
    "HookInternalError": BathosErrorCode.INTERNAL,
    # Output tiering (spec 261023). Both carry their own, more specific `error_code` attribute
    # (one of the output-tiering members above, or `invalid_param`); this is the fallback for a
    # caller that only has the class.
    "OutputTierError": BathosErrorCode.INVALID_PARAM,
    "OutputTiersConfigError": BathosErrorCode.INVALID_PARAM,
    # Lock location (spec 261026): bad lock_location / lock_dir / ignore_outputs configuration.
    "LockConfigError": BathosErrorCode.INVALID_PARAM,
    "LockRefError": BathosErrorCode.LOCK_REF_WRITE_FAILED,
    # `bth lock *`: carries its own, more specific `code`; this is the fallback for a caller with only the class.
    "LockAdminError": BathosErrorCode.INVALID_PARAM,
    # Step-back reviews & escalation engine (spec 261027).
    "BathosError": BathosErrorCode.INTERNAL,
    "StepBackError": BathosErrorCode.INTERNAL,
    "StepBackNotFoundError": BathosErrorCode.STEPBACK_NOT_FOUND,
    "StepBackInvalidSchemaError": BathosErrorCode.STEPBACK_INVALID_SCHEMA,
    "StepBackInvalidRubricError": BathosErrorCode.STEPBACK_INVALID_RUBRIC,
    "RubricInvalidError": BathosErrorCode.RUBRIC_INVALID,
    "RubricNotFoundError": BathosErrorCode.RUBRIC_NOT_FOUND,
    "RubricVersionMismatchError": BathosErrorCode.RUBRIC_VERSION_MISMATCH,
    "StepBackIndependenceViolationError": BathosErrorCode.STEPBACK_INDEPENDENCE_VIOLATION,
    "ReviewerConflictError": BathosErrorCode.REVIEWER_CONFLICT_OF_INTEREST,
    "StepBackInsufficientEvidenceError": BathosErrorCode.STEPBACK_INSUFFICIENT_EVIDENCE,
    "StepBackCitationInvalidError": BathosErrorCode.STEPBACK_CITATION_INVALID,
    "StepBackAgentOverrideRefusedError": BathosErrorCode.STEPBACK_AGENT_OVERRIDE_REFUSED,
    "StepBackEscalationActiveError": BathosErrorCode.STEPBACK_ESCALATION_ACTIVE,
    "StepBackActiveHoldError": BathosErrorCode.STEPBACK_ACTIVE_HOLD,
    "StepBackUnauthorizedChairError": BathosErrorCode.STEPBACK_UNAUTHORIZED_CHAIR,
    "ChairTokenInvalidError": BathosErrorCode.CHAIR_TOKEN_INVALID,
    "EscalationLevelInvalidError": BathosErrorCode.ESCALATION_LEVEL_INVALID,
    # Result validity (spec 261106)
    "ResultHiddenError": BathosErrorCode.RESULT_HIDDEN,
    "ResultVoidError": BathosErrorCode.RESULT_VOID,
    "ResultAffectedError": BathosErrorCode.RESULT_AFFECTED,
    "ResultSupersededError": BathosErrorCode.RESULT_SUPERSEDED,
    "ResultArchivedError": BathosErrorCode.RESULT_ARCHIVED,
    "ResultSuspectUnacknowledgedError": BathosErrorCode.RESULT_SUSPECT_UNACKNOWLEDGED,
    "ResultUnverifiableUnacknowledgedError": BathosErrorCode.RESULT_UNVERIFIABLE_UNACKNOWLEDGED,
    "EstimandBoundaryMixedError": BathosErrorCode.ESTIMAND_BOUNDARY_MIXED,
    # Findings & evidence tiers (spec 261106 Phase 2)
    "FindingError": BathosErrorCode.INVALID_PARAM,
    "FindingReopenReasonRequiredError": BathosErrorCode.FINDING_REOPEN_REASON_REQUIRED,
    "FindingSettledEvidenceInsufficientError": BathosErrorCode.FINDING_SETTLED_EVIDENCE_INSUFFICIENT,
    "FindingNotFoundError": BathosErrorCode.FINDING_NOT_FOUND,
    "SupersededTargetNotFoundError": BathosErrorCode.SUPERSEDED_TARGET_NOT_FOUND,
    "SpikeTierCannotSettleError": BathosErrorCode.SPIKE_TIER_CANNOT_SETTLE,
    # Archive sweep, doc store & restore (spec 261106 Phase 3)
    "ArchiveSweepError": BathosErrorCode.INVALID_PARAM,
    "ArchiveSweepUnapprovedError": BathosErrorCode.ARCHIVE_SWEEP_UNAPPROVED,
    "ArchiveProposalStaleError": BathosErrorCode.ARCHIVE_PROPOSAL_STALE,
    "DocStoreUnavailableError": BathosErrorCode.DOC_STORE_UNAVAILABLE,
    "RestoreConflictError": BathosErrorCode.RESTORE_CONFLICT,
    # Project charter & confirmation (spec 261104, slice 1).
    "CharterError": BathosErrorCode.INTERNAL,
    "CharterNotFoundError": BathosErrorCode.CHARTER_NOT_FOUND,
    "CharterInvalidError": BathosErrorCode.CHARTER_INVALID,
    "CharterPivotIncompleteError": BathosErrorCode.CHARTER_PIVOT_INCOMPLETE,
    "CharterMandateChangedError": BathosErrorCode.CHARTER_MANDATE_CHANGED,
    "CharterAgentConfirmRefusedError": BathosErrorCode.CHARTER_AGENT_CONFIRM_REFUSED,
    "CharterUnauthorizedError": BathosErrorCode.CHARTER_UNAUTHORIZED,
    "CharterLedgerUnavailableError": BathosErrorCode.CHARTER_LEDGER_UNAVAILABLE,
    # Bearings (spec 261104, slice 2).
    "BearingsError": BathosErrorCode.INTERNAL,
    "BearingsPacketInvalidError": BathosErrorCode.BEARINGS_PACKET_INVALID,
    "BearingsPacketMismatchError": BathosErrorCode.BEARINGS_PACKET_MISMATCH,
    "BearingsReadingInvalidError": BathosErrorCode.BEARINGS_READING_INVALID,
    "BearingsReadingNotFoundError": BathosErrorCode.BEARINGS_READING_NOT_FOUND,
    "BearingsNoConfirmedCharterError": BathosErrorCode.BEARINGS_NO_CONFIRMED_CHARTER,
    "BearingsMappingInvalidError": BathosErrorCode.BEARINGS_MAPPING_INVALID,
    "BearingsMapperIsReaderError": BathosErrorCode.BEARINGS_MAPPER_IS_READER,
    "PacketLeakError": BathosErrorCode.BEARINGS_PACKET_LEAK,
    "PurposeLabelError": BathosErrorCode.BEARINGS_PURPOSE_LABEL_INVALID,
    "Ac9LabelError": BathosErrorCode.BEARINGS_AC9_LABEL_INVALID,
    "ShadowConfigError": BathosErrorCode.BEARINGS_SHADOW_CONFIG_INVALID,
    "CitationVerificationError": BathosErrorCode.CITATION_INVALID,
    # Observations & appraisals (spec 261015 S3)
    "ObservationError": BathosErrorCode.INVALID_PARAM,
    "ObservationValidationError": BathosErrorCode.INVALID_PARAM,
    "ObservationNotFoundError": BathosErrorCode.INVALID_PARAM,
    "ObservationRunNotFoundError": BathosErrorCode.RUN_NOT_FOUND,
    "AppraisalError": BathosErrorCode.INVALID_PARAM,
    "AppraisalValidationError": BathosErrorCode.DOCUMENT_INVALID,
    "AppraisalNotFoundError": BathosErrorCode.INVALID_PARAM,
    # Parity Ring 0 (spec 261123)
    "ParityValidationError": BathosErrorCode.DOCUMENT_INVALID,
    "ParityDeclareError": BathosErrorCode.CATALOG_ERROR,
    "ParityGradeError": BathosErrorCode.DOCUMENT_INVALID,
    "DecisionFunctionResolutionError": BathosErrorCode.DOCUMENT_INVALID,
    "ParityVerifyError": BathosErrorCode.CATALOG_ERROR,
    "ParityRunsMissingError": BathosErrorCode.CATALOG_ERROR,
    "ParityEvidenceChangedError": BathosErrorCode.CATALOG_ERROR,
    "ParityInputLostError": BathosErrorCode.CATALOG_ERROR,
    "ParityBackendVersionMismatchError": BathosErrorCode.PARITY_BACKEND_VERSION_MISMATCH,
    "ParityReportVerifyError": BathosErrorCode.DOCUMENT_INVALID,
    "ParityReportDiffError": BathosErrorCode.PARITY_REPORT_DIFF_ERROR,
    "CellEvidenceError": BathosErrorCode.DOCUMENT_INVALID,
    "PinCopyError": BathosErrorCode.DOCUMENT_INVALID,
    "ExitShimError": BathosErrorCode.DOCUMENT_INVALID,
    "BadgeValidationError": BathosErrorCode.DOCUMENT_INVALID,
    "ReportLintError": BathosErrorCode.DOCUMENT_INVALID,
    "InputStoreError": BathosErrorCode.CATALOG_ERROR,
    "SealedDumpError": BathosErrorCode.CATALOG_ERROR,
    "ParityMetricError": BathosErrorCode.INVALID_PARAM,
    "ComparisonProtocolError": BathosErrorCode.INTERNAL,
    "MissingStatsExtraError": BathosErrorCode.INTERNAL,
    "ParityStoreConfigError": BathosErrorCode.INVALID_PARAM,
    "ParityStoreUnavailableError": BathosErrorCode.CATALOG_ERROR,
    "ParityBundleIntegrityError": BathosErrorCode.CATALOG_ERROR,
    "ReferenceEnvCaptureError": BathosErrorCode.CATALOG_ERROR,
    # Parity Ring 1 WP17 gate ladder kit
    "GateLadderConfigError": BathosErrorCode.GATE_LADDER_CONFIG_INVALID,
    # Parity WP02 ledger (spec 261123), same codes as the parity store and declare errors
    "ParityLedgerError": BathosErrorCode.CATALOG_ERROR,
    "ParityLedgerAppendError": BathosErrorCode.CATALOG_ERROR,
    "ParityLedgerTamperedError": BathosErrorCode.CATALOG_ERROR,
    "PriorDeclarationBlobError": BathosErrorCode.CATALOG_ERROR,
    # Parity WP04 registration and amendment (spec 261123)
    "ParityRegisterError": BathosErrorCode.PARITY_REGISTER_ERROR,
    "ParityAmendError": BathosErrorCode.PARITY_AMEND_ERROR,
    "ParityAnchorShaMismatchError": BathosErrorCode.PARITY_ANCHOR_SHA_MISMATCH,
    # Clean-room evidence (spec 261209 CR-1): git state a session command cannot read
    "CleanroomGitError": BathosErrorCode.INVALID_PARAM,
    "CleanroomSessionError": BathosErrorCode.INVALID_PARAM,
    # Parity WP14 judgement records (spec 261123 §10.2)
    "JudgementError": BathosErrorCode.CATALOG_ERROR,
    "JudgementInvalidError": BathosErrorCode.DOCUMENT_INVALID,
    "JudgementSecretError": BathosErrorCode.DOCUMENT_INVALID,
    "JudgementNotFoundError": BathosErrorCode.CATALOG_ERROR,
    "JudgementConflictError": BathosErrorCode.INVALID_PARAM,
    "JudgementAppendError": BathosErrorCode.CATALOG_ERROR,
    "JudgementTranscriptError": BathosErrorCode.INVALID_PARAM,
    # Parity WP15 metric-choice ledger (spec 261123 §3.12)
    "MetricLedgerError": BathosErrorCode.CATALOG_ERROR,
    "MetricLedgerUnregisteredError": BathosErrorCode.PARITY_REGISTER_ERROR,
    # Parity WP29a record-level audit (spec 261123 §10.4)
    "ParityRecordAuditError": BathosErrorCode.CATALOG_ERROR,
    "AuditUsageError": BathosErrorCode.INVALID_PARAM,
    "AuditRegressionError": BathosErrorCode.PARITY_AUDIT_REGRESSION,
    # Parity Ring 2 (WP03b, WP10a, WP10b, WP11, WP44, WP58; spec 261123)
    "SchemaVersionError": BathosErrorCode.DOCUMENT_INVALID,
    "PortableRecordError": BathosErrorCode.CATALOG_ERROR,
    "PortableSecurityError": BathosErrorCode.DOCUMENT_INVALID,
    "DiscrepancyError": BathosErrorCode.DOCUMENT_INVALID,
    "DiscrepancyLeakError": BathosErrorCode.DOCUMENT_INVALID,
    "RegistryIntegrityError": BathosErrorCode.CATALOG_ERROR,
    "AliasMapReviewError": BathosErrorCode.DOCUMENT_INVALID,
    "CheckoutError": BathosErrorCode.INVALID_PARAM,
    "DirtyCheckoutError": BathosErrorCode.INVALID_PARAM,
    "PinnedCommitMismatchError": BathosErrorCode.INVALID_PARAM,
    # Cross-host run bundles & remote import (spec 261125)
    "RunBundleInvalidError": BathosErrorCode.RUN_BUNDLE_INVALID,
    "RunBundleTamperedError": BathosErrorCode.RUN_BUNDLE_TAMPERED,
    "RunBundleUnsafePathError": BathosErrorCode.RUN_BUNDLE_UNSAFE_PATH,
    "RunImportConflictError": BathosErrorCode.RUN_IMPORT_CONFLICT,
    "RunBundleLegacyCatalogError": BathosErrorCode.LEGACY_CATALOG_CANNOT_INGEST,
    "RemoteOutputsUndeclaredError": BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED,
    "RemoteLaunchError": BathosErrorCode.REMOTE_LAUNCH_FAILED,
    # Closing verification & 1-unit closing dry-run (#6871)
    "ClosingError": BathosErrorCode.CLOSING_VERIFICATION_FAILED,
    "ClosingSpecError": BathosErrorCode.CLOSING_SPEC_INVALID,
    "ClosingVerificationError": BathosErrorCode.CLOSING_VERIFICATION_FAILED,
    "ClosingMinRunsError": BathosErrorCode.CLOSING_MIN_RUNS_NOT_MET,
    "ClosingTtlExpiredError": BathosErrorCode.CLOSING_TTL_EXPIRED,
    "ClosingOutputsError": BathosErrorCode.CLOSING_OUTPUTS_INVALID,
    "ClosingApprovalError": BathosErrorCode.CLOSING_APPROVAL_FAILED,
    "ClosingDryRunError": BathosErrorCode.CLOSING_DRY_RUN_FAILED,
    # Runlog index.db rebuild safety (#3372).
    "IndexRebuildDataLossError": BathosErrorCode.INDEX_REBUILD_DATA_LOSS,
    "IndexRebuildScopeError": BathosErrorCode.INDEX_REBUILD_SCOPE_REFUSED,
    # Sidecar / runner hardening (#6870, #6872)
    "OutputWriteIsolationError": BathosErrorCode.OUTPUT_WRITE_ISOLATION,
    "SyntheticGuardError": BathosErrorCode.SYNTHETIC_GUARD_VIOLATED,
    # Human-only campaign approval CLI & T2-32 attestation (#3633)
    "CampaignApprovalError": BathosErrorCode.CAMPAIGN_APPROVAL_ERROR,
    "ApprovalAgentRefusedError": BathosErrorCode.CAMPAIGN_APPROVAL_AGENT_REFUSED,
    "ApprovalMissingError": BathosErrorCode.CAMPAIGN_APPROVAL_MISSING,
    "ApprovalDuplicateError": BathosErrorCode.CAMPAIGN_APPROVAL_DUPLICATE,
    "ApprovalBindingMismatchError": BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED,
    "ApprovalOwnerMismatchError": BathosErrorCode.CAMPAIGN_APPROVAL_OWNER_MISMATCH,
    "ApprovalExpiredError": BathosErrorCode.CAMPAIGN_APPROVAL_EXPIRED,
    # Scope premises & sensitivity gating (#3711)
    "PremiseSensitivityUnrunError": BathosErrorCode.PREMISE_SENSITIVITY_UNRUN,
    # Closure Register (#3350)
    "AvenueError": BathosErrorCode.AVENUE_VALIDATION_ERROR,
    "AvenueNotFoundError": BathosErrorCode.AVENUE_NOT_FOUND,
    "AvenueAlreadyExistsError": BathosErrorCode.AVENUE_ALREADY_EXISTS,
    "AvenueValidationError": BathosErrorCode.AVENUE_VALIDATION_ERROR,
    "AvenueReopenReasonRequiredError": BathosErrorCode.AVENUE_REOPEN_REASON_REQUIRED,
    # Verdict scope, closure strength, addendum supersession & failure taxonomy (#3352, #3354)
    "VerdictError": BathosErrorCode.VERDICT_INVALID,
    "VerdictInvalidError": BathosErrorCode.VERDICT_INVALID,
    "VerdictNotFoundError": BathosErrorCode.VERDICT_NOT_FOUND,
    "VerdictNegativeUnbackedError": BathosErrorCode.VERDICT_NEGATIVE_UNBACKED,
    "VerdictFailureClassInvalidError": BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID,
    "VerdictControlRequiredError": BathosErrorCode.VERDICT_CONTROL_REQUIRED,
    "VerdictAddendumInvalidError": BathosErrorCode.VERDICT_ADDENDUM_INVALID,
    # Measure provenance, calibration probes, & estimand/coverage gates (idea-004, #3096, #2677)
    "CalibrationGateUnmetError": BathosErrorCode.CALIBRATION_GATE_UNMET,
    "EstimandContractInvalidError": BathosErrorCode.ESTIMAND_CONTRACT_INVALID,
    "CoverageValidationUnmetError": BathosErrorCode.COVERAGE_VALIDATION_UNMET,
    "MeasureProvenanceMismatchError": BathosErrorCode.MEASURE_PROVENANCE_MISMATCH,
    # Direction Checks (#3353)
    "DirectionError": BathosErrorCode.DIRECTION_HEADROOM_GATE,
    "DirectionConfigError": BathosErrorCode.INVALID_PARAM,
    "DirectionHeadroomMissingError": BathosErrorCode.DIRECTION_HEADROOM_MISSING,
    "DirectionHeadroomInvalidError": BathosErrorCode.DIRECTION_HEADROOM_INVALID,
    "DirectionHeadroomGateError": BathosErrorCode.DIRECTION_HEADROOM_GATE,
    "DirectionUnresolvedWorkError": BathosErrorCode.DIRECTION_UNRESOLVED_WORK,
    "DirectionCirclingError": BathosErrorCode.DIRECTION_CIRCLING,
    # Fractional Margin-Burn Ratchets (#4023)
    "RatchetError": BathosErrorCode.RATCHET_BASELINE_INVALID,
    "RatchetConfigError": BathosErrorCode.INVALID_PARAM,
    "RatchetBaselineError": BathosErrorCode.RATCHET_BASELINE_INVALID,
    "MarginBurnUnattestedError": BathosErrorCode.MARGIN_BURN_UNATTESTED,
    # Epistemic Outcomes & Escalation Packets (#3097)
    "EpistemicError": BathosErrorCode.EPISTEMIC_OUTCOME_INVALID,
    "EpistemicOutcomeInvalidError": BathosErrorCode.EPISTEMIC_OUTCOME_INVALID,
    "EscalationPacketNotFoundError": BathosErrorCode.ESCALATION_PACKET_NOT_FOUND,
    "EscalationPacketInvalidError": BathosErrorCode.ESCALATION_PACKET_INVALID,
    "EscalationPacketConflictError": BathosErrorCode.ESCALATION_PACKET_CONFLICT,
    "EpistemicUndecidableBlockedError": BathosErrorCode.EPISTEMIC_UNDECIDABLE_BLOCKED,
    "EpistemicScopeBlockedError": BathosErrorCode.EPISTEMIC_SCOPE_BLOCKED,
    # Cluster / child bathos version & capability skew (#6928)
    "CapabilitySkewError": BathosErrorCode.CAPABILITY_SKEW,
    # Outcome- & class-aware union gate laundering tripwire (WP18)
    "LaunderingTripwireError": BathosErrorCode.LAUNDERING_TRIPWIRE,
    # Parity WP06 component tree & WP09a RNG checks (spec 261123 §3.5, §3.8)
    "ComponentTreeError": BathosErrorCode.PARITY_COMPONENT_ERROR,
    "RngCheckError": BathosErrorCode.PARITY_RNG_ERROR,
    # Parity WP09b stream bundles/cursors & WP07 torch capture adapter (spec 261123 §3.5.3, §3.8)
    "StreamBundleError": BathosErrorCode.STREAM_BUNDLE_ERROR,
    "StreamUnusedError": BathosErrorCode.STREAM_UNUSED,
    "StreamExhaustedError": BathosErrorCode.STREAM_EXHAUSTED,
    "TorchAdapterError": BathosErrorCode.TORCH_ADAPTER_ERROR,
    # Parity WP16 supplementary checks (spec 261123 §3.9)
    "SupplementaryCheckError": BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR,
    "SupplementaryNoRelaxError": BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR,
    # Parity WP45 pin set & staleness engine (spec 261123 §3.15)
    "ParityStaleError": BathosErrorCode.PARITY_STALE_ERROR,
    # Parity WP05b re-execution
    "ParityReexecuteError": BathosErrorCode.PARITY_REEXECUTE_ERROR,
    # Parity WP50 case-study readiness (spec 261123 §11.1)
    "ParityReadinessError": BathosErrorCode.PARITY_READINESS_ERROR,
    # MCP workspace / project_root fail-closed resolution (#7234, Track M2)
    "MissingConfigError": BathosErrorCode.MISSING_CONFIG,
    "AmbiguousWorkspaceRootError": BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT,
    # Parity WP47 history & schema evolution (spec 261123 §3.15.4-5)
    "ParityHistoryError": BathosErrorCode.PARITY_HISTORY_ERROR,
    # Parity WP28 / Debt #3995 probe record ingest
    "ProbeIngestError": BathosErrorCode.PROBE_INGEST_ERROR,
    # Invariants WP26 (redsox fold-in)
    "SiblingParityLeakRefusal": BathosErrorCode.INVARIANT_SIBLING_PARITY_REFUSAL,
    "SeamExplosionError": BathosErrorCode.INVARIANT_SEAM_EXPLOSION,
    # Parity store fail-closed location / sync (Debt #3951)
    "ParityStoreError": BathosErrorCode.PARITY_STORE_ERROR,
    "ParityLedgerForkError": BathosErrorCode.PARITY_LEDGER_FORK,
    "MachineSyncError": BathosErrorCode.MACHINE_SYNC_ERROR,
    # Parity WP32 standalone bundle ingest
    "ParityIngestError": BathosErrorCode.PARITY_INGEST_ERROR,
    "ParitySchemaDisagreementError": BathosErrorCode.PARITY_SCHEMA_DISAGREEMENT_ERROR,
    # Parity WP24 clean-room policy, marker, canary, sandbox & deny-log
    "CleanroomPolicyError": BathosErrorCode.CLEANROOM_POLICY_ERROR,
    "CleanroomMarkerError": BathosErrorCode.CLEANROOM_MARKER_ERROR,
    "CleanroomCanaryError": BathosErrorCode.CLEANROOM_CANARY_ERROR,
    "CleanroomSandboxError": BathosErrorCode.CLEANROOM_SANDBOX_ERROR,
    "CleanroomDenyLogError": BathosErrorCode.CLEANROOM_DENY_LOG_ERROR,
    # Parity WP25 clean-room trace audit & leak scan
    "CleanroomAuditError": BathosErrorCode.CLEANROOM_AUDIT_ERROR,
    # Parity ergonomics (#4120, #4121, #4124)
    "ParityRecordConfigError": BathosErrorCode.PARITY_RECORD_CONFIG_ERROR,
    "ParityRegradeError": BathosErrorCode.PARITY_REGRADE_ERROR,
    "ParitySupersedeError": BathosErrorCode.PARITY_SUPERSEDE_ERROR,
    # Unified .bth/ provenance taxonomy (#4146) & pristine-worktree cited runs (#4134).
    "ClaimPathIgnoredError": BathosErrorCode.PROVENANCE_PATH_IGNORED,
    "DirtyWorkingTreeError": BathosErrorCode.DIRTY_WORKING_TREE,
    "PristineRequiresCommittedCodeError": BathosErrorCode.DIRTY_WORKING_TREE,
    "PristineUnsupportedError": BathosErrorCode.INVALID_PARAM,
    "BthDoctorError": BathosErrorCode.BTH_DOCTOR_ERROR,
    # Pushed-branch provenance gate (#4272). A bad [run.pushed] table is an invalid parameter.
    # `_GitError` is private to pushed_gate: a failed or timed-out git call is caught inside the
    # check and becomes a `git_error` problem (never "pushed"), so it never reaches the envelope.
    "_GitError": BathosErrorCode.INTERNAL,
    "UnpushedRunCodeError": BathosErrorCode.UNPUSHED_RUN_CODE,
    "PushedGateConfigError": BathosErrorCode.INVALID_PARAM,
    # Parity attribution & traceability (#4126, #4127, #4128, #7096).
    "SelectorSchemaError": BathosErrorCode.SELECTOR_INVALID,
    "SelectorEmptyMatchError": BathosErrorCode.SELECTOR_INVALID,
    "DiscrepancyCellLinkMismatchError": BathosErrorCode.SELECTOR_INVALID,
    "CodeDefectMissingLocationsError": BathosErrorCode.CODE_DEFECT_NO_LOCATIONS,
    "AttributionError": BathosErrorCode.FLAG_ATTRIBUTION_UNVERIFIED,
    # Declare-time HiTL dialogue (#4147 Phase 1).
    "ParityDialogueError": BathosErrorCode.DOCUMENT_INVALID,
}


# ── Step-Back Review & Escalation Domain Exceptions (spec 261027) ─────────────


class BathosError(Exception):
    """Base class for bathos domain exceptions."""


class MissingConfigError(BathosError):
    """Raised fail-closed when no project root / .bth.toml can be resolved."""


class AmbiguousWorkspaceRootError(BathosError):
    """Raised fail-closed when MCP workspace roots are ambiguous."""


class StepBackError(BathosError):
    """Base class for step-back review and escalation errors."""


class StepBackNotFoundError(StepBackError):
    """Requested review or escalation record does not exist."""


class StepBackInvalidSchemaError(StepBackError):
    """Review payload or configuration violates required schema."""


class StepBackInvalidRubricError(StepBackError):
    """Rubric TOML is malformed or invalid."""


class RubricInvalidError(StepBackInvalidRubricError):
    """Rubric TOML syntax error or invalid dimension weights."""


class RubricNotFoundError(StepBackError):
    """Specified rubric asset could not be found."""


class RubricVersionMismatchError(StepBackError):
    """Rubric content hash does not match recorded version hash."""


class StepBackIndependenceViolationError(StepBackError):
    """Reviewer is not independent from campaign authoring."""


class ReviewerConflictError(StepBackIndependenceViolationError):
    """Reviewer has a conflict of interest with the campaign."""


class StepBackInsufficientEvidenceError(StepBackError):
    """Review lacks required minimum valid primary evidence citations."""


class StepBackCitationInvalidError(StepBackError):
    """A cited run or sidecar does not belong to the campaign under review."""


class StepBackAgentOverrideRefusedError(StepBackError):
    """Agent attempted to resolve or override a Level 3 Human Chair escalation."""


class StepBackEscalationActiveError(StepBackError):
    """Operation blocked because campaign has an active escalation or hold."""


class StepBackActiveHoldError(StepBackEscalationActiveError):
    """Campaign has an active Level 2 committee hold."""


class StepBackUnauthorizedChairError(StepBackError):
    """Caller is not authorized to act as human committee chair."""


class ChairTokenInvalidError(StepBackUnauthorizedChairError):
    """Invalid or missing chair token."""


class EscalationLevelInvalidError(StepBackError):
    """Specified escalation level is outside 0-3 range."""


# ── Result Validity Domain Exceptions (spec 261106) ──────────────────────────


class ResultHiddenError(BathosError):
    """Raised when an operation encounters or requests a hidden run without permission."""

    def __init__(
        self,
        message: str = "Result is hidden",
        *,
        run_id: str | None = None,
        state: str = "void",
        defect_id: str | None = None,
        reason: str | None = None,
        replacement_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.state = state
        self.defect_id = defect_id
        self.reason = reason
        self.replacement_id = replacement_id


class ResultVoidError(ResultHiddenError):
    """Run was produced by a defective toolchain version and is void."""


class ResultAffectedError(ResultHiddenError):
    """Run is implicated by an active blast-radius ledger entry."""


class ResultSupersededError(ResultHiddenError):
    """Run was superseded by a newer run."""


class ResultArchivedError(ResultHiddenError):
    """Run scripts or outputs were archived."""


class ResultSuspectUnacknowledgedError(BathosError):
    """Run is suspect (inferred version or missing predicate field) and lacked required acknowledgment."""

    def __init__(
        self,
        message: str = "Suspect result requires acknowledgment",
        *,
        run_id: str | None = None,
        defect_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.defect_id = defect_id
        self.reason = reason


class ResultUnverifiableUnacknowledgedError(BathosError):
    """Run toolchain version is unverifiable against repository lockfiles and lacked required acknowledgment."""

    def __init__(
        self,
        message: str = "Unverifiable result requires acknowledgment",
        *,
        run_id: str | None = None,
        defect_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.defect_id = defect_id
        self.reason = reason


class EstimandBoundaryMixedError(BathosError):
    """Runs across an estimand change boundary were pooled at a confirmatory gate without override."""

    def __init__(
        self,
        message: str = "Cannot pool runs across estimand change boundary without override",
        *,
        estimand_markers: list[str] | None = None,
        conflicting_runs: dict[str, list[str]] | None = None,
        epochs: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(message)
        _ = kwargs
        self.estimand_markers = estimand_markers or epochs or []
        self.epochs = self.estimand_markers
        self.conflicting_runs = conflicting_runs or {}


# ── Findings & Supersession Domain Exceptions (spec 261106 P2) ────────────────


class FindingError(BathosError):
    """Base class for findings register errors."""


class FindingReopenReasonRequiredError(FindingError):
    """Attempted to create finding or experiment for settled question without reopen_reason."""

    def __init__(
        self,
        message: str = "Settled question requires reopen_reason",
        *,
        question_slug: str | None = None,
        settled_finding_id: str | None = None,
        settled_answer: str | None = None,
    ) -> None:
        super().__init__(message)
        self.question_slug = question_slug
        self.settled_finding_id = settled_finding_id
        self.settled_answer = settled_answer


class FindingSettledEvidenceInsufficientError(FindingError):
    """Settling a finding requires at least one active confirmatory run."""

    def __init__(
        self,
        message: str = "Settling a finding requires at least one active confirmatory run",
        *,
        finding_id: str | None = None,
        supporting_runs: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.finding_id = finding_id
        self.supporting_runs = supporting_runs or []


class FindingNotFoundError(FindingError):
    """Requested finding slug or ID does not exist."""

    def __init__(
        self,
        message: str = "Finding not found",
        *,
        slug_or_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.slug_or_id = slug_or_id


class SupersededTargetNotFoundError(BathosError):
    """The target entity specified in supersedes does not exist."""

    def __init__(
        self,
        message: str = "Superseded target entity does not exist",
        entity_id_pos: str | None = None,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
    ) -> None:
        if entity_id_pos is not None:
            # Called as SupersededTargetNotFoundError("finding", "target_id")
            resolved_type = entity_type or message
            resolved_id = entity_id or entity_id_pos
            msg = f"Target entity '{resolved_id}' of type '{resolved_type}' not found"
        else:
            resolved_type = entity_type
            resolved_id = entity_id
            msg = message
        super().__init__(msg)
        self.entity_type = resolved_type
        self.entity_id = resolved_id


class SpikeTierCannotSettleError(FindingError):
    """Spike runs are preliminary probes and cannot support a settled finding."""

    def __init__(
        self,
        message: str = "Spike runs cannot support a settled finding",
        *,
        finding_id: str | None = None,
        spike_runs: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.finding_id = finding_id
        self.spike_runs = spike_runs or []


HIDDEN_STATE_TO_ERROR_CODE: dict[str, BathosErrorCode] = {
    "void": BathosErrorCode.RESULT_VOID,
    "affected": BathosErrorCode.RESULT_AFFECTED,
    "superseded": BathosErrorCode.RESULT_SUPERSEDED,
    "archived": BathosErrorCode.RESULT_ARCHIVED,
}

HIDDEN_STATE_TO_EXCEPTION: dict[str, type[ResultHiddenError]] = {
    "void": ResultVoidError,
    "affected": ResultAffectedError,
    "superseded": ResultSupersededError,
    "archived": ResultArchivedError,
}


# ── Archive Sweep & Doc Store Domain Exceptions (spec 261106 Phase 3) ────────


class ArchiveSweepError(BathosError):
    """Base error for archive sweep operations."""


class ArchiveSweepUnapprovedError(ArchiveSweepError):
    """Raised when --apply is passed without an approved proposal."""


class ArchiveProposalStaleError(ArchiveSweepError):
    """Raised when proposal file SHA256 or git state diverges."""


class DocStoreUnavailableError(BathosError):
    """Raised when configured documentation store is not accessible."""


class RestoreConflictError(BathosError):
    """Raised when restore would overwrite an existing modified/untracked file."""


# ── Charter Domain Exceptions (spec 261104) ───────────────────────────────────


class CharterError(BathosError):
    """Base class for project charter errors."""


class CharterNotFoundError(CharterError):
    """Charter file does not exist."""


class CharterInvalidError(CharterError):
    """Charter syntax, schema, or field is invalid."""


class CharterPivotIncompleteError(CharterError):
    """Pivot did not dispose of every live purpose."""


class CharterMandateChangedError(CharterError):
    """Mandate text changed without --amend-mandate."""


class CharterAgentConfirmRefusedError(CharterError):
    """Autonomous agent attempted to confirm charter via MCP."""


class CharterUnauthorizedError(CharterError):
    """Caller is not authorized to confirm charter (missing TTY / chair token)."""


class CharterLedgerUnavailableError(CharterError):
    """A charter event could not be recorded: the catalog is not in log mode, or the append failed."""


# ── Bearings Domain Exceptions (spec 261104, slice 2) ────────────────────────


class BearingsError(BathosError):
    """Base class for bearings packet, reading and comparison errors."""


class BearingsPacketInvalidError(BearingsError):
    """The packet is missing, malformed, or the output directory is not empty."""


class BearingsPacketMismatchError(BearingsError):
    """Packet bytes or hash do not match the reading."""


class BearingsReadingInvalidError(BearingsError):
    """The reading file is malformed."""


class BearingsReadingNotFoundError(BearingsError):
    """No recorded reading has that id."""


class BearingsNoConfirmedCharterError(BearingsError):
    """No confirmed charter to compare against."""


class BearingsMappingInvalidError(BearingsError):
    """The mapping is incomplete or names unknown charter purposes."""


class BearingsMapperIsReaderError(BearingsError):
    """The mapper is the same agent as the reader."""


# ── Citation Coordinate Verification Exceptions ────────────────────────────────


class CitationVerificationError(BathosError):
    """Strict citation coordinate, manifest, or source extract verification failure."""


# ── Parity Verification Exceptions ───────────────────────────────────────────


class ParityVerifyError(RuntimeError):
    """Raised when ``bth parity grade --verify`` sees byte divergence on replay."""


class ParityRunsMissingError(ParityVerifyError):
    """``--verify`` found no record of a run that the result cites."""


class ParityEvidenceChangedError(ParityVerifyError):
    """``--verify`` found an evidence file that is not the one the result was graded with."""


class ParityInputLostError(ParityVerifyError):
    """``--verify`` found an input gone from the store, or stored with other bytes."""


class ParityBackendVersionMismatchError(ParityVerifyError):
    """Raised when ``--verify`` byte divergence coincides with a comparison_backend mismatch."""

    def __init__(
        self,
        message: str,
        *,
        recorded_backend: Mapping[str, Any] | None = None,
        local_backend: Mapping[str, Any] | None = None,
        semantic_match: bool = False,
    ) -> None:
        super().__init__(message)
        self.recorded_backend: dict[str, Any] = (
            dict(recorded_backend) if recorded_backend is not None else {}
        )
        self.local_backend: dict[str, Any] = (
            dict(local_backend) if local_backend is not None else {}
        )
        self.semantic_match: bool = bool(semantic_match)


class ParityRegisterError(BathosError):
    """Raised when ``bth parity register`` refuses or fails to anchor a parity record."""


class ParityAnchorShaMismatchError(ParityRegisterError):
    """Raised when a registered declaration file's SHA256 differs from its anchored digest."""

    def __init__(
        self,
        message: str = "Registered parity declaration SHA256 mismatch",
        *,
        record_id: str | None = None,
        expected_sha256: str | None = None,
        actual_sha256: str | None = None,
        decl_path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.record_id = record_id
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        self.decl_path = decl_path


class ParityAmendError(BathosError):
    """Raised when ``bth parity amend`` refuses an amendment or cannot record a new version."""


# ── Cross-Host Run Bundle & Remote Import Exceptions (spec 261125) ──────────


class RunBundleInvalidError(BathosError):
    """Bundle is malformed, unsupported version, non-finite JSON, or missing required data."""


class RunBundleLegacyCatalogError(RunBundleInvalidError):
    """Target catalog is in legacy (non-log) mode and cannot ingest imported bundle events."""


class RunBundleTamperedError(BathosError):
    """Bundle manifest, events, sidecar, or output blob failed cryptographic digest verification."""


class RunBundleUnsafePathError(BathosError):
    """Bundle archive contains unsafe member path, link, special file, or exceeds bomb bounds."""


class RunImportConflictError(BathosError):
    """Incoming run events equivocate against existing catalog events."""


class RemoteOutputsUndeclaredError(BathosError):
    """Remote launch lacked declared outputs or run_end output capture was refused."""


class RemoteLaunchError(BathosError):
    """Remote SSH launch, BTH_RUN_ID propagation, preflight, or push-back failed."""


# ── Closing Verification & 1-Unit Dry-Run Exceptions (#6871) ──────────────────


class ClosingError(BathosError):
    """Base error for closing manifest parsing, verification, and dry-run."""


class ClosingSpecError(ClosingError):
    """Closing TOML manifest is missing, malformed, or violates schema rules."""


class ClosingVerificationError(ClosingError):
    """Closing verification failed for one or more [[run]] groups."""


class ClosingMinRunsError(ClosingVerificationError):
    """A required [[run]] group did not meet its min_runs threshold."""


class ClosingTtlExpiredError(ClosingVerificationError):
    """A matched run exceeded the configured TTL window."""


class ClosingOutputsError(ClosingVerificationError):
    """Outputs-hash integrity check failed for a matched run."""


class ClosingApprovalError(ClosingVerificationError):
    """Campaign approval check failed for a closing [[run]] group."""


class ClosingDryRunError(ClosingError):
    """The 1-unit closing dry-run failed execution or verification."""


class OutputWriteIsolationError(BathosError):
    """Redirected stdout/stderr or runner-managed log path resolves inside a declared [outputs] root."""


class SyntheticGuardError(BathosError):
    """--synthetic flag or synthetic=True emission conflicted with real input-path CLI flags."""


# ── Human-Only Campaign Approval Domain Exceptions (#3633) ───────────────────


class CampaignApprovalError(BathosError):
    """Base error for T2-32 campaign approval verification and human-only CLI guards."""


class ApprovalAgentRefusedError(CampaignApprovalError):
    """Autonomous agent environment or non-TTY caller attempted a human-only approval."""


class ApprovalMissingError(CampaignApprovalError):
    """No matching T2-32 approval entry or gates file was found for the campaign."""


class ApprovalDuplicateError(CampaignApprovalError):
    """More than one T2-32 entry matched the campaign_id (R10-05 violation)."""


class ApprovalBindingMismatchError(CampaignApprovalError):
    """Approved commit, C..R diff allowlist, or bound SHA-256 digests do not match."""


class ApprovalOwnerMismatchError(CampaignApprovalError):
    """OWNER file, git config identity, attested_by, or commit %ae/%ce failed verification."""


class ApprovalExpiredError(CampaignApprovalError):
    """T2-32 approval attestation is expired or invalidly future-dated."""


class PremiseSensitivityUnrunError(BathosError):
    """Raised at confirmatory gates when an active scope premise lacks a valid sensitivity check."""

    code = BathosErrorCode.PREMISE_SENSITIVITY_UNRUN


class CalibrationGateUnmetError(BathosError):
    """Raised when a confirmatory or annotated run lacks a valid dynamic-range calibration probe."""

    code = BathosErrorCode.CALIBRATION_GATE_UNMET


class EstimandContractInvalidError(BathosError):
    """Raised when [estimand], [[nulls]], or [[assumptions]] violates confirmatory rigor rules."""

    code = BathosErrorCode.ESTIMAND_CONTRACT_INVALID


class CoverageValidationUnmetError(BathosError):
    """Raised when interval coverage or significance-null power validation is missing or failing."""

    code = BathosErrorCode.COVERAGE_VALIDATION_UNMET


class MeasureProvenanceMismatchError(BathosError):
    """Raised when a borrowed threshold convention conflicts with or lacks measure provenance."""

    code = BathosErrorCode.MEASURE_PROVENANCE_MISMATCH


# ── Closure Register Domain Exceptions (#3350) ───────────────────────────────


class AvenueError(BathosError):
    """Base error for closure register (.bth/closures.toml) operations."""


class AvenueNotFoundError(AvenueError):
    """Requested avenue ID was not found in .bth/closures.toml."""

    def __init__(self, message: str = "Avenue not found", *, avenue_id: str | None = None) -> None:
        super().__init__(message)
        self.avenue_id = avenue_id


class AvenueAlreadyExistsError(AvenueError):
    """Attempted to record an avenue ID that already exists in .bth/closures.toml."""

    def __init__(
        self, message: str = "Avenue already exists", *, avenue_id: str | None = None
    ) -> None:
        super().__init__(message)
        self.avenue_id = avenue_id


class AvenueValidationError(AvenueError):
    """Avenue schema, status/strength invariant, supersedes, or link check failed."""

    def __init__(
        self,
        message: str = "Avenue validation failed",
        *,
        avenue_id: str | None = None,
        errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.avenue_id = avenue_id
        self.errors = errors or []


class AvenueReopenReasonRequiredError(AvenueError):
    """Attempted to reopen, loosen, or supersede a closed/void avenue without a reason."""

    def __init__(
        self,
        message: str = "Closed or void avenue requires reopen_reason",
        *,
        avenue_id: str | None = None,
        status: str | None = None,
        limiting_mechanism: str | None = None,
        reopen_condition: str | None = None,
    ) -> None:
        super().__init__(message)
        self.avenue_id = avenue_id
        self.status = status
        self.limiting_mechanism = limiting_mechanism
        self.reopen_condition = reopen_condition


# ── Verdict Scope, Closure Strength & Failure Taxonomy Exceptions (#3352, #3354)


class VerdictError(BathosError):
    """Base error for structured verdict, addendum, and failure-taxonomy operations."""

    error_code: BathosErrorCode = BathosErrorCode.VERDICT_INVALID

    def __init__(
        self,
        message: str = "Verdict operation failed",
        *,
        verdict_id: str | None = None,
        path: str | None = None,
        errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.verdict_id = verdict_id
        self.path = path
        self.errors = errors or []


class VerdictInvalidError(VerdictError):
    """Verdict schema, scope field types, or required outcome/fields are invalid."""

    error_code = BathosErrorCode.VERDICT_INVALID


class VerdictNotFoundError(VerdictError):
    """Requested verdict or document ID/path could not be found."""

    error_code = BathosErrorCode.VERDICT_NOT_FOUND


class VerdictNegativeUnbackedError(VerdictError):
    """Negative verdict lacks required closure_strength, scope, reopen_condition, variables_never_varied, or mechanism backing."""

    error_code = BathosErrorCode.VERDICT_NEGATIVE_UNBACKED


class VerdictFailureClassInvalidError(VerdictError):
    """failure_class is outside the closed 6-value taxonomy enum."""

    error_code = BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID


class VerdictControlRequiredError(VerdictError):
    """A determined failure_class requires a non-empty, non-placeholder establishing_control."""

    error_code = BathosErrorCode.VERDICT_CONTROL_REQUIRED


class VerdictAddendumInvalidError(VerdictError):
    """Addendum record has invalid amends, reason, or supersedes_claim fields."""

    error_code = BathosErrorCode.VERDICT_ADDENDUM_INVALID


# ── Direction Checks Domain Exceptions (#3353) ───────────────────────────────


class DirectionError(BathosError):
    """Base error for direction checks (headroom gate, unrun arms, circling)."""

    code: BathosErrorCode = BathosErrorCode.DIRECTION_HEADROOM_GATE


class DirectionConfigError(DirectionError):
    """Invalid [direction] project configuration in .bth.toml."""

    code: BathosErrorCode = BathosErrorCode.INVALID_PARAM


class DirectionHeadroomMissingError(DirectionError):
    """Intermediate-metric campaign or sidecar lacks required end_metric or headroom anchor/waiver."""

    code: BathosErrorCode = BathosErrorCode.DIRECTION_HEADROOM_MISSING

    def __init__(
        self,
        message: str = "Intermediate-metric screen requires end_metric and headroom run or waiver",
        *,
        target_metric: str = "",
        end_metric: str = "",
    ) -> None:
        super().__init__(message)
        self.target_metric = target_metric
        self.end_metric = end_metric


class DirectionHeadroomInvalidError(DirectionError):
    """Linked headroom_run_id does not resolve to a valid completed oracle-vs-baseline run."""

    code: BathosErrorCode = BathosErrorCode.DIRECTION_HEADROOM_INVALID

    def __init__(
        self,
        message: str = "Linked headroom_run_id is invalid or lacks end_metric headroom provenance",
        *,
        headroom_run_id: str = "",
        end_metric: str = "",
    ) -> None:
        super().__init__(message)
        self.headroom_run_id = headroom_run_id
        self.end_metric = end_metric


class DirectionHeadroomGateError(DirectionError):
    """Intermediate-metric screen blocked after N unanchored campaigns without a headroom run."""

    code: BathosErrorCode = BathosErrorCode.DIRECTION_HEADROOM_GATE

    def __init__(
        self,
        message: str = "Intermediate-metric headroom gate triggered",
        *,
        target_metric: str = "",
        end_metric: str = "",
        unanchored_count: int = 0,
        limit_n: int = 2,
        prior_campaign_ids: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.target_metric = target_metric
        self.end_metric = end_metric
        self.unanchored_count = unanchored_count
        self.limit_n = limit_n
        self.prior_campaign_ids = prior_campaign_ids or []


class DirectionUnresolvedWorkError(DirectionError):
    """Negative conclusion or avenue closure blocked while unrun arms or stale open siblings remain."""

    code: BathosErrorCode = BathosErrorCode.DIRECTION_UNRESOLVED_WORK

    def __init__(
        self,
        message: str = "Unresolved built arms or stale open sibling campaigns remain",
        *,
        unrun_arms: list[dict[str, Any]] | None = None,
        stale_open_campaigns: list[dict[str, Any]] | None = None,
        avenue_id: str = "",
    ) -> None:
        super().__init__(message)
        self.unrun_arms = unrun_arms or []
        self.stale_open_campaigns = stale_open_campaigns or []
        self.avenue_id = avenue_id


class DirectionCirclingError(DirectionError):
    """Avenue reopened >= K times without a structured scope change or independent step-back clearance."""

    code: BathosErrorCode = BathosErrorCode.DIRECTION_CIRCLING

    def __init__(
        self,
        message: str = "Avenue circling gate triggered",
        *,
        avenue_id: str = "",
        reopen_count: int = 0,
        limit_k: int = 2,
    ) -> None:
        super().__init__(message)
        self.avenue_id = avenue_id
        self.reopen_count = reopen_count
        self.limit_k = limit_k


# ── Epistemic Outcomes & Escalation Packet Domain Exceptions (#3097) ─────────


class EpistemicError(BathosError):
    """Base error for epistemic outcome and escalation packet operations."""

    code: BathosErrorCode = BathosErrorCode.EPISTEMIC_OUTCOME_INVALID

    def __init__(
        self,
        message: str = "Epistemic outcome or escalation gate failed",
        *,
        packet_id: str | None = None,
        run_id: str | None = None,
        outcome_label: str | None = None,
        blocked_scope: dict[str, Any] | None = None,
        errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.packet_id = packet_id
        self.run_id = run_id
        self.outcome_label = outcome_label
        self.blocked_scope = blocked_scope or {}
        self.errors = errors or []


class EpistemicOutcomeInvalidError(EpistemicError):
    """Epistemic outcome payload failed structural or anti-placeholder validation."""

    code = BathosErrorCode.EPISTEMIC_OUTCOME_INVALID


class EscalationPacketNotFoundError(EpistemicError):
    """Requested escalation packet does not exist under .bth/escalations/."""

    code = BathosErrorCode.ESCALATION_PACKET_NOT_FOUND


class EscalationPacketInvalidError(EpistemicError):
    """Escalation packet failed schema, cost, option, or blocked_scope validation."""

    code = BathosErrorCode.ESCALATION_PACKET_INVALID


class EscalationPacketConflictError(EpistemicError):
    """Escalation packet already exists or was already resolved."""

    code = BathosErrorCode.ESCALATION_PACKET_CONFLICT


class EpistemicUndecidableBlockedError(EpistemicError):
    """Downstream build blocked by an unresolved undecidable_with_this_data run."""

    code = BathosErrorCode.EPISTEMIC_UNDECIDABLE_BLOCKED


class EpistemicScopeBlockedError(EpistemicError):
    """Downstream operation blocked by an open escalation packet or active stop line."""

    code = BathosErrorCode.EPISTEMIC_SCOPE_BLOCKED


class CapabilitySkewError(BathosError):
    """Raised when local, cluster, or child bathos fails parity ring, capability, or commit checks (#6928)."""

    code: BathosErrorCode = BathosErrorCode.CAPABILITY_SKEW


class LaunderingTripwireError(BathosError):
    """Raised when a confirmatory run matches a prior exploratory run without holdout/observation (WP18)."""

    code: BathosErrorCode = BathosErrorCode.LAUNDERING_TRIPWIRE

    def __init__(
        self,
        message: str = "Laundering tripwire triggered at union gate",
        *,
        tripwires: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.tripwires = tripwires or []


class ComponentTreeError(BathosError):
    """Raised when a parity [[component]] tree or its execution order is invalid (WP06)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_COMPONENT_ERROR


class RngCheckError(BathosError):
    """Raised when parity RNG draw-site tracking or verification encounters an invalid site/state (WP09a)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_RNG_ERROR


class StreamBundleError(RngCheckError):
    """Raised when a sealed RNG stream bundle is missing a stem or fails SHA-256 pin verification (WP09b)."""

    code: BathosErrorCode = BathosErrorCode.STREAM_BUNDLE_ERROR

    def __init__(
        self,
        message: str = "Sealed RNG stream bundle invalid or failed pin verification",
        *,
        missing_stems: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.missing_stems = tuple(missing_stems)


class StreamUnusedError(RngCheckError):
    """Raised when an injected RNG stream site is unconsumed or has leftover draws at finalize (WP09b)."""

    code: BathosErrorCode = BathosErrorCode.STREAM_UNUSED
    error_code: str = "STREAM_UNUSED"

    def __init__(
        self,
        message: str = "STREAM_UNUSED: injected draw site has unconsumed draws",
        *,
        site_id: str | None = None,
        cursor: int | None = None,
        length: int | None = None,
        unused_sites: dict[str, dict[str, int]] | None = None,
    ) -> None:
        super().__init__(message)
        self.site_id = site_id
        self.cursor = cursor
        self.length = length
        self.unused_sites = dict(unused_sites) if unused_sites is not None else {}


class StreamExhaustedError(RngCheckError):
    """Raised when a call reads past the end of an injected RNG stream (never silent clamping) (WP09b)."""

    code: BathosErrorCode = BathosErrorCode.STREAM_EXHAUSTED
    error_code: str = "STREAM_EXHAUSTED"

    def __init__(
        self,
        message: str = "STREAM_EXHAUSTED: read past end of injected draw stream",
        *,
        site_id: str | None = None,
        cursor: int | None = None,
        length: int | None = None,
    ) -> None:
        super().__init__(message)
        self.site_id = site_id
        self.cursor = cursor
        self.length = length


class TorchAdapterError(BathosError):
    """Raised when bathos[torch] capture adapter fails due to missing torch or invalid hook/model setup (WP07)."""

    code: BathosErrorCode = BathosErrorCode.TORCH_ADAPTER_ERROR


class SupplementaryCheckError(BathosError):
    """Raised when [[check]] supplementary-check registration or validation fails (WP16)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR


class SupplementaryNoRelaxError(SupplementaryCheckError):
    """Raised when a supplementary check attempts to relax required verdicts, metrics, or tolerances (G15)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR


class ParityStaleError(BathosError):
    """Raised when parity staleness assessment or pin-set resolution encounters a fatal error (WP45)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_STALE_ERROR


class ParityReexecuteError(BathosError):
    """Raised when ``bth parity grade --verify --reexecute`` cannot execute stored evidence runs (WP05b)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_REEXECUTE_ERROR


class ParityReadinessError(BathosError):
    """Raised when ``bth parity readiness`` encounters invalid input or unmet readiness constraints (WP50)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_READINESS_ERROR


class ProbeIngestError(BathosError, ValueError):
    """Raised when ``bathos.probe_ingest`` rejects a malformed or non-conformant probe record (WP28)."""

    code: BathosErrorCode = BathosErrorCode.PROBE_INGEST_ERROR


class SiblingParityLeakRefusal(BathosError):
    """Raised when sibling-parity governance or a project-token leak is detected (WP26)."""

    code: BathosErrorCode = BathosErrorCode.INVARIANT_SIBLING_PARITY_REFUSAL


class SeamExplosionError(BathosError):
    """Raised when candidate seams exceed max_seams_threshold (WP26)."""

    code: BathosErrorCode = BathosErrorCode.INVARIANT_SEAM_EXPLOSION


class ParityStoreError(BathosError):
    """Raised when parity-store resolution or sync refuses an unsafe or in-repo store path."""

    code: BathosErrorCode = BathosErrorCode.PARITY_STORE_ERROR


class ParityLedgerForkError(ParityStoreError):
    """Raised when the local and remote copies of a parity ledger hold different entries for one id."""

    code: BathosErrorCode = BathosErrorCode.PARITY_LEDGER_FORK


class MachineSyncError(BathosError):
    """Raised when a machine's run log could not be listed, pulled or read back."""

    code: BathosErrorCode = BathosErrorCode.MACHINE_SYNC_ERROR


class CleanroomPolicyError(BathosError):
    """Raised when clean-room deny policy generation, loading, or latch verification fails (WP24)."""

    code: BathosErrorCode = BathosErrorCode.CLEANROOM_POLICY_ERROR


class CleanroomMarkerError(CleanroomPolicyError):
    """Raised when a `.bathos-cleanroom.toml` worktree marker is missing, malformed, or mismatched (WP24)."""

    code: BathosErrorCode = BathosErrorCode.CLEANROOM_MARKER_ERROR


class CleanroomCanaryError(CleanroomPolicyError):
    """Raised when canary planting, verification, or verifier configuration (e.g. expecting EACCES) fails (WP24)."""

    code: BathosErrorCode = BathosErrorCode.CLEANROOM_CANARY_ERROR


class CleanroomSandboxError(CleanroomPolicyError):
    """Raised when the OS-level read-deny wrapper (`bwrap` / egress restriction) cannot run or fails (WP24)."""

    code: BathosErrorCode = BathosErrorCode.CLEANROOM_SANDBOX_ERROR


class CleanroomDenyLogError(CleanroomPolicyError):
    """Raised when the parity-store clean-room deny log or session latch cannot be written or verified (WP24)."""

    code: BathosErrorCode = BathosErrorCode.CLEANROOM_DENY_LOG_ERROR


class CleanroomAuditError(BathosError):
    """Raised when clean-room trace audit, spec leak scan, or audit persistence fails (WP25)."""

    code: BathosErrorCode = BathosErrorCode.CLEANROOM_AUDIT_ERROR


class AuditUsageError(ValueError):
    """Raised when parity audit / inspection commands receive invalid usage or missing explicit paths (-> exit 2)."""

    code: BathosErrorCode = BathosErrorCode.INVALID_PARAM


# ── Fractional Margin-Burn Ratchet Exceptions (#4023) ────────────────────────


class RatchetError(BathosError):
    """Base error for fractional margin-burn ratchet operations."""

    code: BathosErrorCode = BathosErrorCode.RATCHET_BASELINE_INVALID


class RatchetConfigError(RatchetError):
    """Invalid `[ratchet]` project configuration in `.bth.toml`."""

    code: BathosErrorCode = BathosErrorCode.INVALID_PARAM


class RatchetBaselineError(RatchetError):
    """Invalid or unresolvable `[ratchet].baseline_ref`."""

    code: BathosErrorCode = BathosErrorCode.RATCHET_BASELINE_INVALID


class MarginBurnUnattestedError(RatchetError):
    """Margin-burn ratchet gate failed without valid justification or acknowledgment."""

    code: BathosErrorCode = BathosErrorCode.MARGIN_BURN_UNATTESTED


class ParityRecordConfigError(BathosError, ValueError):
    """Raised when `[parity.records.<id>]` in `.bth.toml` is missing or malformed (#4121)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_RECORD_CONFIG_ERROR


class ParityRegradeError(BathosError):
    """Raised when `bth parity regrade` fails validation or refuses unaccepted diff changes (#4120)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_REGRADE_ERROR


class ParitySupersedeError(BathosError):
    """Raised when `bth parity supersede` cannot resolve runs/edges or is missing a reason (#4124)."""

    code: BathosErrorCode = BathosErrorCode.PARITY_SUPERSEDE_ERROR


class ClaimPathIgnoredError(BathosError):
    """Raised when `bth claim register` targets a gitignored claim path without an explicit waiver (#4146)."""

    code: BathosErrorCode = BathosErrorCode.PROVENANCE_PATH_IGNORED


class DirtyWorkingTreeError(BathosError):
    """Raised when preflight cleanliness or pristine-worktree constraints fail (#4134)."""

    code: BathosErrorCode = BathosErrorCode.DIRTY_WORKING_TREE


class PristineRequiresCommittedCodeError(DirtyWorkingTreeError):
    """Raised when `--bth-pristine` is invoked with uncommitted code/sidecar or no valid HEAD (#4134)."""

    code: BathosErrorCode = BathosErrorCode.DIRTY_WORKING_TREE


class PristineUnsupportedError(BathosError):
    """Raised when `--bth-pristine` is combined with unsupported modes like `--bth-on-remote` (#4134)."""

    code: BathosErrorCode = BathosErrorCode.INVALID_PARAM


class BthDoctorError(BathosError):
    """Raised when `bth doctor --fix-ignores` cannot repair unfixable ignore rules outside info/exclude (#4146)."""

    code: BathosErrorCode = BathosErrorCode.BTH_DOCTOR_ERROR


class UnpushedRunCodeError(BathosError):
    """Raised when a finding run's code is not on a pushed branch (#4272).

    ``payload`` is the JSON-ready refusal (``error_code``, ``error``, ``resolution_hint`` and
    ``pushed_gate``) that the CLI prints and the MCP envelope returns.
    """

    code: BathosErrorCode = BathosErrorCode.UNPUSHED_RUN_CODE

    def __init__(self, message: str, *, payload: dict | None = None) -> None:
        super().__init__(message)
        self.payload: dict = dict(payload or {})


class PushedGateConfigError(BathosError):
    """Raised when a `[run.pushed]` table or `BTH_PUSHED_POLICY` is malformed (#4272)."""

    code: BathosErrorCode = BathosErrorCode.INVALID_PARAM

    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint or "fix the [run.pushed] table named above"


class ParityDialogueError(BathosError):
    """Raised when declare-time HiTL dialogue refuses a newly synthesized commitment (#4147)."""

    def __init__(
        self,
        message: str,
        *,
        code: BathosErrorCode = BathosErrorCode.DOCUMENT_INVALID,
        facet: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.error_code = code.value
        self.facet = facet
