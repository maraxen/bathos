"""The `bth` cyclopts CLI, driven by cisternal's `wire()` — backlog #4702.

This IS the app behind the shipped `bth` binary (`bathos.entry:main`, cut over from the old Typer app in `bathos.cli` once
every one of the 78 original Typer commands had a cyclopts equivalent here —
see the Milestone 2 scope doc in `.praxia/docs/plans/` for the full
migration history). It started life as a preview entry point (`bth-preview`,
Milestone 1's campaign-group pilot) proving the registry-driven CLI pattern
in isolation before any cutover; that preview entry point is now retired.

`expected=` below must list every `registry="bathos-cli"` tool name currently
registered in `bathos.mcp` — cisternal's `wire()` raises `CisternalWireError`
at import time if any listed name is missing, so a forgotten name here is
caught immediately rather than silently absent from the app.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

import cyclopts
from cisternal.registration.wired import wire

from bathos.cli_render import cyclopts_result_action
from bathos.mcp_auth import get_or_create_token
from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.judgement_cli import judgement_app
from bathos.registry.cli import registry_app
from bathos.telemetry import init_telemetry

if TYPE_CHECKING:
    from bathos.runlog.migrate import MigrateToLogResult

app = cyclopts.App(name="bth", result_action=cyclopts_result_action)

# Ported from bathos.cli's Typer `@app.callback(invoke_without_command=True)`
# (the old `main` callback), which ran this unconditionally before every `bth`
# invocation regardless of subcommand or --version. A fresh `bth` invocation is
# a fresh process, so module-level placement here runs it exactly once per
# real invocation -- the same semantics as before. Both calls are internally
# idempotent (init_telemetry checks its own _INITIALIZED guard; get_or_create_
# token only writes ~/.bth/mcp_token if it doesn't already exist), so running
# them once per test process (rather than once per in-process app(...) call)
# is equivalent for test purposes too.
init_telemetry()
# Ensure the local MCP write-seam token (~/.bth/mcp_token, mode 0600) exists on
# first `bth` CLI use, so it's ready before any MCP client spawns bth-mcp
# (debt #619). CLI commands call core functions directly and never check this
# token themselves -- see bathos.mcp_auth. A read-only ~/.bth must never fail CLI startup (#2841).
with contextlib.suppress(OSError):
    get_or_create_token()

parity_app = cyclopts.App(
    name="parity", help="Parity-record and comparison-evidence standard commands."
)
app.command(parity_app)

# Importing bathos.mcp executes its module-level @cisternal.tool decorations,
# populating the "bathos-cli" registry partition this wire() call snapshots.
import bathos.mcp as _bathos_mcp  # noqa: E402 — must follow app construction, F401 — decoration side effect

wire(
    None,
    app,
    registry="bathos-cli",
    cli_group_help={
        ("parity", "ledger"): "Parity ledger inspection and backfill commands.",
    },
    expected=[
        # campaign group (Milestone 1 pilot)
        "campaign_create",
        "campaign_add",
        "campaign_conclude",
        "claim_attest_parity",
        "campaign_list",
        "campaign_show",
        "campaign_review",
        "campaign_approval_status",
        # top-level singletons, direct decoration (Milestone 2)
        "list_runs",
        "find_runs",
        "get_run",
        "run_premises",
        "calibration_summary",
        "run_sql",
        "compact",
        "archive",
        "archive_artifact",
        "restore",
        "reap",
        "backfill_declarations",
        "check",
        "sync",
        "bundle_export",
        "bundle_import",
        "init",
        "log_restore",
        "run",
        "verify",
        "lint",
        "doctor",
        # top-level singletons, extracted (Milestone 2)
        "cite_run",
        "verify_citations",
        "lineage_prov",
        "repair",
        "new_experiment",
        "validate_sidecar",
        # anchor group (Milestone 2)
        "anchor_insert",
        "anchor_get",
        "anchor_find",
        "figure_entry_register",
        # attestation group (Milestone 2)
        "attestation_scaffold",
        "attestation_validate",
        "attestation_register",
        # blast-radius group, partial (Milestone 2 -- assess/clear only; the 3
        # hook-management commands have no MCP equivalent, stay CLI-only)
        "blast_radius_assess",
        "blast_radius_clear",
        # outputs group (Milestone 2)
        "list_outputs",
        "outputs_summary",
        "outputs_hash",
        "outputs_adopt",
        "outputs_where",
        "cold_outputs",
        "warm_outputs",
        # query group (Milestone 2)
        "resolve_pin",
        "get_trust_state",
        "query_attestation",
        "figure_lookup",
        "list_candidates",
        "get_blast_radius_status",
        # claim group (Milestone 2 -- extraction-heavy batch; claim_register
        # corrected from the codegen audit's "direct" classification, see
        # claim_register_tool's docstring)
        "claim_scaffold",
        "claim_validate",
        "claim_register",
        "claim_author",
        # gate group (Milestone 2)
        "gate_stamp",
        "gate_status",
        # postmortem group (Milestone 2)
        "postmortem_scaffold",
        "postmortem_validate",
        "postmortem_get",
        # lock group (spec 261026 P3)
        "lock_materialize",
        "lock_relocate",
        "lock_untrack",
        "lock_push",
        "lock_fetch",
        # ref group (Milestone 2)
        "reference_list",
        "reference_get",
        "reference_search",
        "reference_applicable",
        # instrument group (P1 defect tools)
        "defect_declare",
        "defect_list",
        # findings & supersession (spec 261106 Phase 2)
        "finding_create",
        "finding_get",
        "finding_list",
        "supersede_edge_add",
        "session_start",
        # archive sweep & telemetry rotation (spec 261106 Phase 3)
        "archive_sweep",
        "telemetry_rotate",
        # exploratory observations & appraisals (spec 261015 S3)
        "observe",
        "appraise",
        # closing verification & 1-unit dry-run (#6871)
        "closing_verify",
        "closing_dry_run",
        # closure register (#3350)
        "avenue_record",
        "avenue_update",
        "avenue_reopen",
        "avenue_show",
        "avenue_list",
        "avenue_validate",
        # structured verdicts, addenda, & doc inspect (#3352, #3354)
        "verdict_get",
        "verdict_list",
        "verdict_validate",
        "doc_inspect",
        # direction checks (#3353)
        "direction_check",
        "direction_unrun_arms",
        "direction_rollup",
        "direction_bind",
        # epistemic outcomes & escalation packets (#3097)
        "escalation_create",
        "escalation_show",
        "escalation_list",
        "escalation_validate",
        "outcome_record",
        "outcome_blockers",
        # parity ledger audit & backfill (#6832, #3693, #3695)
        "parity_audit",
        "parity_ledger_backfill",
        "parity_report_show",
        "parity_dialogue_plan",
        "parity_author_declaration",
    ],
)

if "findings" in app._commands:
    # app[...] resolves to the App (typed); _commands values are `App | CommandSpec`, which no overload accepts.
    app.command(app["findings"], name="finding")

if "bundle" in app._commands:
    # CLI-only top-level `bth import` alias (spec 261125 §6; no duplicate MCP tool).
    app.command(app["bundle"]["import"], name="import")


@app["campaign"].command(name="approve")
def campaign_approve_cmd(
    target: str,
    *,
    project_root: str = "",
    ttl_days: float | None = None,
    renew: bool = False,
    bootstrap_owner: bool = False,
    tag_prefix: str = "",
    force_tag: bool = False,
    dry_run: bool = False,
    push: bool = False,
    remote: str = "origin",
) -> None:
    """Human-only interactive T2-32 campaign batch approval (#3633).

    Parameters
    ----------
    target: Batch name or path to `<batch>.request.toml`.
    project_root: Repository root (empty = auto-resolve workspace).
    ttl_days: Optional TTL override in days.
    renew: Replace an existing single T2-32 entry in-place and create a versioned `-r<N>` tag.
    bootstrap_owner: Initialize `<approvals_dir>/gates/OWNER` from `git config` when missing.
    tag_prefix: Optional annotated tag prefix override (default from `.bth.toml` or `ae-approved`).
    force_tag: Force-update `<tag_prefix>/<batch>` instead of creating `-r<N>` on `--renew`.
    dry_run: Verify bindings and prompt confirmation without writing files, committing, or tagging.
    push: Push branch and created approval tag to `--remote`.
    remote: Git remote name used when `--push` is set.
    """
    from bathos.approval import approve_batch_request
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        RESOLUTION_HINTS,
        BathosErrorCode,
        CampaignApprovalError,
    )

    try:
        res = approve_batch_request(
            target,
            repo_root=Path(project_root) if project_root else None,
            ttl_days=ttl_days,
            renew=renew,
            bootstrap_owner=bootstrap_owner,
            tag_prefix=tag_prefix or None,
            force_tag=force_tag,
            dry_run=dry_run,
            push=push,
            remote=remote,
        )
    except CampaignApprovalError as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CAMPAIGN_APPROVAL_ERROR)
        print(f"Error [{code.value}]: {exc}", file=sys.stderr)
        hint = RESOLUTION_HINTS.get(code)
        if hint:
            print(f"  hint: {hint}", file=sys.stderr)
        raise SystemExit(1) from None

    if res.dry_run:
        print(
            f"Dry-run OK for batch '{res.batch}' (campaigns={list(res.campaign_ids)}, "
            f"owner={res.owner.raw}, expires_at={res.expires_at})"
        )
    else:
        print(
            f"Approved batch '{res.batch}' at {res.head_commit} | tag={res.tag_name} | "
            f"owner={res.owner.raw} | expires_at={res.expires_at}"
        )


@app["escalate"].command(name="resolve")
def escalate_resolve_cmd(
    packet_id: str,
    *,
    chosen_option: str,
    resolution_note: str,
    workspace_root: str = "",
    resolved_by: str = "",
    resolved_kind: str = "chair",
    chair_token: str = "",
) -> None:
    """Human/chair-only resolution of an open escalation packet (#3097).

    Parameters
    ----------
    packet_id: Escalation packet ID under .bth/escalations/.
    chosen_option: Selected option ID from [[options]].
    resolution_note: Concrete human/chair rationale for the decision.
    workspace_root: Repository root (empty = auto-resolve workspace).
    resolved_by: Reviewer/chair name or identifier.
    resolved_kind: Authority kind ('chair' or 'human').
    chair_token: Optional chair token matching ~/.bth/chair_token (0600).
    """
    from bathos.epistemic import resolve_escalation_packet
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        RESOLUTION_HINTS,
        BathosError,
        BathosErrorCode,
    )

    try:
        updated = resolve_escalation_packet(
            packet_id=packet_id,
            chosen_option=chosen_option,
            resolution_note=resolution_note,
            workspace_root=workspace_root or None,
            resolved_by=resolved_by,
            resolved_kind=resolved_kind,
            interactive_tty=sys.stdin.isatty(),
            chair_token=chair_token or None,
            strict_agent_refusal=False,
        )
    except BathosError as exc:
        code = getattr(exc, "code", None)
        if not isinstance(code, BathosErrorCode):
            code = EXCEPTION_TO_CODE.get(
                type(exc).__name__, BathosErrorCode.STEPBACK_UNAUTHORIZED_CHAIR
            )
        print(f"Error [{code.value}]: {exc}", file=sys.stderr)
        hint = RESOLUTION_HINTS.get(code)
        if hint:
            print(f"  hint: {hint}", file=sys.stderr)
        raise SystemExit(1) from None

    print(json.dumps({"ok": True, "packet": updated}, indent=2, default=str))


app.command(app["campaign"]["approve"], name="approve")

del _bathos_mcp

# ---------------------------------------------------------------------------
# CLI-only batch (backlog #4702 Milestone 2, sequencing step 5): 22 commands
# with no MCP-tool equivalent, so no cisternal registry involvement -- these
# are hand-written cyclopts commands, ported directly from the equivalent
# bathos.cli Typer command bodies (typer.echo -> print, typer.Exit -> raise
# SystemExit; see the Milestone 2 close-out plan for the full substitution
# table). `cyclopts_result_action` (this app's `result_action`) only acts on
# `dict` returns, so it no-ops for all of these -- they print directly and
# signal failure via SystemExit, same as they always have.
# ---------------------------------------------------------------------------

remote_app = cyclopts.App(name="remote", help="Manage remote hosts for sync.")
app.command(remote_app)


@remote_app.command(name="add")
def remote_add_cmd(name: str, url: str) -> None:
    """Add a remote host for sync.

    Parameters
    ----------
    name: Remote name (e.g. 'engaging').
    url: host:path (e.g. 'engaging:~/projects/myproject').
    """
    from bathos.cli_common import require_project_config_path
    from bathos.remote import add_remote

    cfg_path = require_project_config_path()

    if ":" not in url:
        print(f"Invalid URL '{url}': expected 'host:path' format")
        raise SystemExit(1)

    host, path = url.split(":", 1)

    try:
        add_remote(cfg_path, name, host, path)
        print(f"Remote '{name}' added ({host}:{path})")
    except ValueError as e:
        print(str(e))
        raise SystemExit(1) from None


@remote_app.command(name="list")
def remote_list_cmd() -> None:
    """List configured remotes."""
    from bathos.cli_common import require_project_config_path
    from bathos.config import load_project_config
    from bathos.remote import list_remotes

    cfg_path = require_project_config_path()

    config = load_project_config(cfg_path)
    remotes = list_remotes(config)

    if not remotes:
        print("No remotes configured. Use 'bth remote add' to add one.")
        return

    name_width = max(len("NAME"), max((len(r[0]) for r in remotes), default=0), 10)
    host_path_width = max(
        len("HOST:PATH"), max((len(f"{r[1]}:{r[2]}") for r in remotes), default=0), 9
    )

    print(f"{'NAME':<{name_width}}  {'HOST:PATH':<{host_path_width}}")
    print("-" * name_width + "  " + "-" * host_path_width)

    for name, host, remote_root in remotes:
        host_path = f"{host}:{remote_root}"
        print(f"{name:<{name_width}}  {host_path:<{host_path_width}}")


@remote_app.command(name="remove")
def remote_remove_cmd(name: str) -> None:
    """Remove a configured remote.

    Parameters
    ----------
    name: Remote name to remove.
    """
    from bathos.cli_common import require_project_config_path
    from bathos.remote import remove_remote

    cfg_path = require_project_config_path()

    try:
        remove_remote(cfg_path, name)
        print(f"Remote '{name}' removed.")
    except ValueError as e:
        print(str(e))
        raise SystemExit(1) from None


@remote_app.command(name="test")
def remote_test_cmd(name: str) -> None:
    """Test SSH connectivity to a remote.

    Parameters
    ----------
    name: Remote name to test.
    """
    from bathos.cli_common import require_project_config_path
    from bathos.config import load_project_config
    from bathos.remote import test_remote

    cfg_path = require_project_config_path()

    config = load_project_config(cfg_path)

    try:
        result = test_remote(config, name)
    except ValueError as e:
        print(str(e))
        raise SystemExit(1) from None

    if result.success:
        print(f"{name}: ok ({result.latency_ms:.0f}ms)")
    else:
        print(f"{name}: unreachable — {result.error}")
        raise SystemExit(1)


report_app = cyclopts.App(name="report", help="Generate and emit campaign reports and manifests")
app.command(report_app)


@report_app.command(name="emit")
def report_emit_cmd(campaign_id: str) -> None:
    """Generate and emit campaign report and figure manifest sidecars.

    Creates both campaign_report.json and figure_manifest.json at
    <catalog>/sidecars/<campaign_id>/ for a concluded campaign.

    Parameters
    ----------
    campaign_id: Campaign ID.
    """
    from bathos.campaigns import (
        CampaignError,
        connect_catalog_db,
        emit_campaign_report,
        emit_figure_manifest,
        get_campaign,
        prepare_catalog_for_conclude,
    )
    from bathos.cli_common import catalog_dir

    cat_dir = catalog_dir()
    prepare_catalog_for_conclude(cat_dir)
    # Report emission only reads the catalog; after cut-over that is the index.
    db = connect_catalog_db(cat_dir, read_only=True)
    try:
        if db is None:
            print("Catalog database not found; run `bth compact` first", file=sys.stderr)
            raise SystemExit(1)
        try:
            campaign = get_campaign(db, campaign_id, catalog_dir=cat_dir)
        except CampaignError as e:
            print(f"Error: {e}", file=sys.stderr)
            raise SystemExit(1) from None
        if campaign is None:
            print(f"Campaign not found: {campaign_id}", file=sys.stderr)
            raise SystemExit(1)
        if campaign.status != "concluded":
            print(
                f"Campaign {campaign_id[:8]} is not concluded (status: {campaign.status})",
                file=sys.stderr,
            )
            raise SystemExit(1)

        manifest_ref = f"sidecars/{campaign_id}/figure_manifest.json"
        emit_figure_manifest(db, str(cat_dir), campaign_id)
        emit_campaign_report(db, str(cat_dir), campaign_id, figure_manifest_ref=manifest_ref)

        report_path = cat_dir / "sidecars" / campaign_id / "campaign_report.json"
        manifest_path = cat_dir / "sidecars" / campaign_id / "figure_manifest.json"
        print(f"✓ Emitted campaign report and manifest for {campaign_id[:8]}")
        print(f"  Report:   {report_path}")
        print(f"  Manifest: {manifest_path}")
    except CampaignError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        if db is not None:
            db.close()


@report_app.command(name="show")
def report_show_cmd(campaign_id: str) -> None:
    """Read the campaign_report.json sidecar for a campaign (S1 read-back API; real).

    Thin CLI wrapper over bathos.readback.read_campaign_report. Emit the sidecar first
    with `bth report emit <campaign_id>`.

    Parameters
    ----------
    campaign_id: Campaign ID (full, exact match).
    """
    import json as json_mod

    from bathos.cli_common import catalog_dir
    from bathos.readback import read_campaign_report

    try:
        report = read_campaign_report(catalog_dir(), campaign_id)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json_mod.dumps(report.model_dump(), indent=2))


@report_app.command(name="show-manifest")
def report_show_manifest_cmd(campaign_id: str) -> None:
    """Read the figure_manifest.json sidecar for a campaign (S1 read-back API; real).

    Thin CLI wrapper over bathos.readback.read_figure_manifest. Emit the sidecar first
    with `bth report emit <campaign_id>`.

    Parameters
    ----------
    campaign_id: Campaign ID (full, exact match).
    """
    import json as json_mod

    from bathos.cli_common import catalog_dir
    from bathos.readback import read_figure_manifest

    try:
        manifest = read_figure_manifest(catalog_dir(), campaign_id)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json_mod.dumps(manifest.model_dump(), indent=2))


provenance_app = cyclopts.App(
    name="provenance",
    help="Inspect a run's durable git provenance (pinned commit, dirty-tree snapshot, diff)",
)
app.command(provenance_app)

# `bth plugin install|update|export|info`: install bathos's agent plugin via
# cisternal's shared sub-app. Wheel installs read src/bathos/agent_plugin.json.
from cisternal.plugin import PluginSpec, plugin_app  # noqa: E402

app.command(plugin_app(PluginSpec(name="bathos", package="bathos", cli="bth")))


@provenance_app.command(name="show")
def provenance_show_cmd(run_id: str) -> None:
    """Show what was durably pinned for a run: HEAD, the pinned commit, and whether it was dirty.

    Parameters
    ----------
    run_id: Run id.
    """
    from pathlib import Path

    from bathos.git_pin import (
        RUN_REF_PREFIX,
        SNAPSHOT_METADATA_ONLY,
        WIP_REF_PREFIX,
        manifest_entry,
        ref_resolves,
    )

    cwd = Path.cwd()
    entry = manifest_entry(run_id, cwd)
    run_ref = f"{RUN_REF_PREFIX}/{run_id}"
    wip_ref = f"{WIP_REF_PREFIX}/{run_id}"
    run_ref_live = ref_resolves(run_ref, cwd)
    wip_ref_live = ref_resolves(wip_ref, cwd)

    if entry is None and not run_ref_live:
        print(
            f"no provenance record for run {run_id}. Either it predates ref pinning, or it ran "
            "in a different repository (cluster runs pin in the clone they executed on).",
            file=sys.stderr,
        )
        raise SystemExit(1)

    if entry is None:
        print(f"run          {run_id}")
        print(f"run ref      {run_ref}  (resolves)")
        print(
            "\nThe ref is present but no manifest entry was found in this checkout. The run was "
            "most likely pinned in another worktree of this repository."
        )
        return

    print(f"run          {run_id}")
    print(f"branch       {entry.get('branch', '')}")
    print(f"head         {entry.get('head_sha', '')}")
    print(f"pinned       {entry.get('pinned_sha', '')}")
    print(f"dirty        {entry.get('dirty')}")
    print(f"complete     {entry.get('complete')}")
    print(f"recorded_at  {entry.get('recorded_at', '')}")
    print(f"run ref      {run_ref}  ({'resolves' if run_ref_live else 'MISSING'})")
    if entry.get("wip_commit"):
        print(f"wip ref      {wip_ref}  ({'resolves' if wip_ref_live else 'MISSING'})")

    if entry.get("unpinned_reason"):
        print(f"\nPROVENANCE INCOMPLETE: {entry['unpinned_reason']}", file=sys.stderr)
    if entry.get("snapshot_mode") == SNAPSHOT_METADATA_ONLY:
        skipped = entry.get("skipped_paths") or []
        print(
            f"\nThe working tree was too large to snapshot ({entry.get('skipped_bytes', 0):,} "
            "bytes), so its CONTENTS were not captured. Largest contributors:",
            file=sys.stderr,
        )
        for path in skipped[:10]:
            print(f"  {path}", file=sys.stderr)
        print("Consider gitignoring these, then re-running.", file=sys.stderr)
    if entry.get("ignored_declared_paths"):
        print(
            "\nThese declared paths are gitignored and were NOT captured in the snapshot: "
            f"{', '.join(entry['ignored_declared_paths'])}",
            file=sys.stderr,
        )
    if entry.get("wip_commit") and not entry.get("unpinned_reason"):
        print("")
        print(
            "This run executed on a DIRTY tree, so `pinned` is a snapshot of what actually ran, "
            "not `head`. See `bth provenance diff` for the uncommitted delta."
        )


@provenance_app.command(name="diff")
def provenance_diff_cmd(run_id: str, name_only: bool = False) -> None:
    """Show the uncommitted changes that were live when a run executed.

    Answers "what was actually different when this ran?" for the 92% of runs that execute on a
    dirty tree, where the recorded commit alone does not identify the code.

    Parameters
    ----------
    run_id: Run id.
    name_only: List changed paths only.
    """
    from pathlib import Path

    from bathos.git_pin import uncommitted_diff_for_run

    diff = uncommitted_diff_for_run(run_id, Path.cwd(), name_only=name_only)
    if diff is None:
        print(
            f"cannot reconstruct the working state for run {run_id}. It predates ref pinning, ran "
            "in another repository, or its snapshot object is gone.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if diff == "":
        print(f"run {run_id} executed on a clean tree; the recorded commit is exact.")
        return
    print(diff, end="")


@provenance_app.command(name="import")
def provenance_import_cmd(
    directory: Annotated[
        str, cyclopts.Parameter(name=["--dir"], help="Directory of .bundle files")
    ] = "",
) -> None:
    """Import provenance bundles produced by runs on another machine.

    Cluster runs pin into the cluster's object store, which is not the one results are read from,
    and compute hosts usually have no network path to the shared remote. So a dirty remote run
    exports its snapshot as a bundle under the results directory, which travels back with the
    results; this imports it.
    """
    from pathlib import Path

    from bathos.git_pin import EXPORT_DIRNAME, import_bundles

    cwd = Path.cwd()
    target = Path(directory) if directory else None
    report = import_bundles(cwd, import_dir=target)

    for run_id in report.imported:
        print(f"imported  {run_id}")
    for run_id in report.already_present:
        print(f"present   {run_id}")
    for run_id, reason in report.unusable:
        print(f"UNUSABLE  {run_id}: {reason}", file=sys.stderr)

    if not (report.imported or report.already_present or report.unusable):
        where = target or (cwd / EXPORT_DIRNAME)
        print(f"no provenance bundles found in {where}")
        return

    print(
        f"\n{len(report.imported)} imported, {len(report.already_present)} already present, "
        f"{len(report.unusable)} unusable"
    )
    if report.unusable:
        raise SystemExit(1)


def _build_shadow_hook_script() -> str:
    """Generate the installed post-commit hook's script content.

    The `case` branch below is a CHEAP, coarse pre-filter only, generated from
    the exact same `SHADOW_KEYWORDS` tuple that
    `bathos.blast_radius.identify_fix_like_keyword` uses (confirmed, PR #54
    second jury round). Its only job is avoiding a `bth` process spawn for
    commits obviously irrelevant; `record_shadow_trigger` independently
    re-derives the commit message and makes the real, authoritative keyword
    decision (SAC-5: no assessment ever runs for a genuinely non-matching
    commit, regardless of what this coarser filter let through) and captures
    which keyword matched (SAC-8).
    """
    from bathos.blast_radius import SHADOW_KEYWORDS

    case_pattern = "|".join(f"*{kw}*" for kw in SHADOW_KEYWORDS)
    return f"""#!/bin/sh
# Installed by bathos (backlog #4555) -- do not edit directly, re-run
# `bth blast-radius install-hook` to regenerate.
sha="$(git rev-parse HEAD)"
msg_lower="$(git log -1 --pretty=%B HEAD | tr '[:upper:]' '[:lower:]')"
case "$msg_lower" in
    {case_pattern})
        setsid nohup bth blast-radius shadow-check "$sha" >/dev/null 2>&1 &
        ;;
esac
"""


@app["blast-radius"].command(name="install-hook")
def blast_radius_install_hook_cmd() -> None:
    """Install the post-commit shadow-trigger hook (SAC-1/2, backlog #4555).

    Preserves any pre-existing hooks (chains to post-commit if one existed,
    symlinks every other hook name through unchanged) -- see
    bathos.git_hooks.install_managed_hooks.
    """
    from bathos.git_hooks import install_managed_hooks
    from bathos.workspace import resolve_workspace

    # Built here, not at module scope -- see _build_shadow_hook_script's
    # original placement note in bathos.cli: avoids the duckdb/pyarrow import
    # cost on every `bth` invocation, not just this command.
    shadow_hook_script = _build_shadow_hook_script()

    ws_root = resolve_workspace().fs_root
    managed = ws_root / ".bth" / "hooks"
    install_managed_hooks(ws_root, managed, {"post-commit": shadow_hook_script})
    print(f"Installed shadow-trigger hook at {managed}")


@app["blast-radius"].command(name="uninstall-hook")
def blast_radius_uninstall_hook_cmd() -> None:
    """Uninstall the shadow-trigger hook, restoring the prior core.hooksPath (SAC-3)."""
    from bathos.git_hooks import uninstall_managed_hooks
    from bathos.workspace import resolve_workspace

    ws_root = resolve_workspace().fs_root
    managed = ws_root / ".bth" / "hooks"
    try:
        uninstall_managed_hooks(ws_root, managed)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print("Uninstalled shadow-trigger hook")


@app["blast-radius"].command(name="shadow-check")
def blast_radius_shadow_check_cmd(commit: str) -> None:
    """Run a shadow-only assessment for one commit (SAC-4/5/6/7, backlog #4555).

    Called by the installed post-commit hook (detached, in the background);
    safe to invoke directly for testing/debugging. Never durably affects a
    real run/campaign/claim's state.

    Parameters
    ----------
    commit: Commit SHA to shadow-assess.
    """
    from bathos.blast_radius import record_shadow_trigger
    from bathos.cli_common import catalog_dir
    from bathos.workspace import resolve_workspace

    ws_root = resolve_workspace().fs_root
    record = record_shadow_trigger(catalog_dir(), ws_root, commit)
    if record is None:
        print(f"No shadow trigger recorded for {commit} (e.g. no parent commit)")
        return
    print(f"Shadow-recorded {commit}: {record.match_reason}")


@app["query"].command(name="shadow-log")
def query_shadow_log_cmd(limit: int = 20) -> None:
    """List recent shadow-trigger firings for calibration review (SAC-8, backlog #4555).

    Parameters
    ----------
    limit: Max records to show.
    """
    from bathos.cli_common import catalog_dir
    from bathos.index import catalog_readable, connect_read

    cat_dir = catalog_dir()
    if not catalog_readable(cat_dir):
        return
    con = connect_read(cat_dir, read_only=True)
    try:
        rows = con.execute(
            "SELECT entity_id, match_reason, amended_at FROM blast_radius_ledger "
            "WHERE entity_type = 'shadow_trigger' ORDER BY amended_at DESC LIMIT ?",
            [limit],
        ).fetchall()
    finally:
        con.close()
    for commit, reason, amended_at in rows:
        print(f"{amended_at}  {commit[:9]}  {reason}")


def _print_requires_outcome(outcome, stream) -> None:
    """Render a [requires]/[budget] verdict: one line per unmet item, then the hint (block/warn only)."""
    if outcome.waiver_reason and outcome.status == "pass":
        print(f"[requires] waived: {outcome.waiver_reason}", file=stream)
    if outcome.status == "pass":
        return
    tag = outcome.error_code.value.upper() if outcome.error_code else "JAX_WITHOUT_REQUIRES"
    label = "BLOCKED" if outcome.status == "block" else "WARNING"
    for err in outcome.errors:
        print(f"{label} {tag}: {err}", file=stream)
    if outcome.hint:
        print(f"  hint: {outcome.hint}", file=stream)


def _tokenize_submit_command(command: list[str]) -> list[str]:
    """Tokenize single-string shell commands via ``shlex`` before scanning for ``.py`` tokens."""
    if len(command) == 1 and any(ch in command[0] for ch in (" ", "\t", "\n", ";", "&", "|")):
        import shlex

        lexer = shlex.shlex(command[0], posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        try:
            return list(lexer)
        except ValueError:
            return command[0].split()
    return list(command)


def discover_submit_sidecars(command: list[str]) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Find (script, adjacent sidecar) for every ``.py`` token of a job command, and why not.

    The one discovery used by ``bth submit`` and by ``bth preflight --command``, so the hook and the
    gate can never disagree about which sidecar a command runs under (spec 261016 B2 review,
    finding #1: every ``.py`` token is scanned, not only the first). Returns the pairs found and a
    message for each miss.
    """
    tokens = _tokenize_submit_command(command)
    pairs: list[tuple[Path, Path]] = []
    misses: list[str] = []
    for cmd_token in tokens:
        if not cmd_token.endswith(".py"):
            continue
        candidate_py = Path(cmd_token)
        if not candidate_py.exists():
            misses.append(f"script {cmd_token} does not exist relative to {Path.cwd()}")
            continue
        candidate_sidecar = candidate_py.with_suffix(".bth.toml")
        if candidate_sidecar.exists():
            pairs.append((candidate_py, candidate_sidecar))
        else:
            misses.append(
                f"no sidecar found at {candidate_sidecar} "
                f"(looked next to {cmd_token}, relative to {Path.cwd()})"
            )
    if not any(t.endswith(".py") for t in tokens):
        misses.append("no .py script found in the command, so no sidecar could be located")
    return pairs, misses


def _preflight_command(command_text: str, json_output: bool) -> None:
    """``bth preflight --command``: the gate verdict for a job command string (the hook's input).

    Uses :func:`discover_submit_sidecars` and the same requires preflight as ``bth submit``. With
    no sidecar for an enforced script, or no script at all, the verdict is the submit one: block
    NO_SIDECAR when ``[gate] requires_enforce_after`` is active, otherwise pass as not gated.
    """
    import json
    import shlex
    from datetime import date

    from bathos.config import EnforcementConfigError, load_requires_enforce_after
    from bathos.requires_gate import is_maintenance_command_exempt
    from bathos.requires_gate import preflight as run_preflight
    from bathos.sidecar import is_in_enforced_dir

    try:
        tokens = shlex.split(command_text)
    except ValueError:
        tokens = command_text.split()
    pairs, misses = discover_submit_sidecars(tokens)
    outcomes: list = []
    for script, sidecar in pairs:
        try:
            outcomes.append((run_preflight(script, sidecar), script))
        except Exception as e:  # fail closed, as `bth submit` does for the requires preflight
            outcomes.append((None, f"{script}: {type(e).__name__}: {e}"))
    existing_py = [Path(t) for t in tokens if t.endswith(".py") and Path(t).is_file()]
    unresolved = not existing_py or any(
        is_in_enforced_dir(p) and not p.with_suffix(".bth.toml").exists() for p in existing_py
    )
    if not pairs and unresolved and not is_maintenance_command_exempt(command_text):
        try:
            cutoff = load_requires_enforce_after(Path.cwd())
        except EnforcementConfigError as e:
            cutoff = None
            outcomes.append((None, f"invalid project gate config: {e}"))
        if cutoff is not None and date.today() >= cutoff:
            payload = {
                "status": "block",
                "error_code": "no_sidecar",
                "errors": [f"NO_SIDECAR: {m}" for m in misses] or ["NO_SIDECAR: no sidecar found"],
                "hint": "pass --sidecar PATH (no sidecar could be found from the command)",
                "waiver_reason": None,
            }
            if json_output:
                print(json.dumps(payload))
            else:
                for err in payload["errors"]:
                    print(f"BLOCKED {err}", file=sys.stderr)
                print(f"  hint: {payload['hint']}", file=sys.stderr)
            raise SystemExit(1)

    blocked = [o for o, _ in outcomes if o is not None and o.status == "block"]
    warned = [o for o, _ in outcomes if o is not None and o.status == "warn"]
    errors_text = [msg for o, msg in outcomes if o is None]
    if blocked:
        worst = blocked[0]
        payload = {
            "status": "block",
            "error_code": worst.error_code.value if worst.error_code else None,
            "errors": [e for o in blocked for e in o.errors] + errors_text,
            "hint": " ; ".join(o.hint for o in blocked if o.hint),
            "waiver_reason": None,
        }
    elif errors_text:
        payload = {
            "status": "block",
            "error_code": "internal",
            "errors": errors_text,
            "hint": "Fix the project [gate] config",
            "waiver_reason": None,
        }
    elif warned:
        payload = {
            "status": "warn",
            "error_code": warned[0].error_code.value if warned[0].error_code else None,
            "errors": [e for o in warned for e in o.errors],
            "hint": " ; ".join(o.hint for o in warned if o.hint),
            "waiver_reason": None,
        }
    else:
        payload = {
            "status": "pass",
            "error_code": None,
            "errors": [],
            "hint": "",
            "waiver_reason": None,
        }
    if json_output:
        print(json.dumps(payload))
    elif payload["status"] == "pass":
        print(f"{command_text}: no gated script in the command; not gated")
    else:
        for err in payload["errors"]:
            print(f"{payload['status'].upper()} {err}", file=sys.stderr)
    if payload["status"] == "block":
        raise SystemExit(1)


@app.command
def preflight(
    script: str | None = None,
    json_output: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
    sidecar: str | None = None,
    command: str | None = None,
) -> None:
    """Check a script's sidecar [requires]/[budget] tables before running or submitting it.

    Exit 0 for pass or warn, 1 for block (or a sidecar that cannot be parsed), 2 when the script or
    its sidecar cannot be found and the script is in an enforced directory. An unenforced script with
    no sidecar exits 0 as not gated.

    Parameters
    ----------
    script: Path to the experiment script; its sidecar is the adjacent <stem>.bth.toml.
    json_output: Print {"status", "error_code", "errors", "hint", "waiver_reason"} as JSON.
    sidecar: Explicit sidecar path, used instead of the adjacent <stem>.bth.toml.
    command: A whole job command string (as passed to `bth submit`); every .py token is checked with
        the same discovery `bth submit` uses. Use instead of SCRIPT.
    """
    import json

    from bathos.config import EnforcementConfigError
    from bathos.requires_gate import discover_sidecar
    from bathos.requires_gate import preflight as run_preflight
    from bathos.sidecar import is_in_enforced_dir

    if command is not None:
        if script is not None or sidecar is not None:
            print("preflight: pass either SCRIPT or --command, not both", file=sys.stderr)
            raise SystemExit(2)
        _preflight_command(command, json_output)
        return
    if script is None:
        print("preflight: SCRIPT or --command is required", file=sys.stderr)
        raise SystemExit(2)
    script_path = Path(script)
    sidecar_path = Path(sidecar) if sidecar else discover_sidecar(script_path)
    if sidecar_path is None or not script_path.is_file():
        try:
            enforced = is_in_enforced_dir(script_path)
        except EnforcementConfigError as e:
            print(f"invalid project enforcement config: {e}", file=sys.stderr)
            raise SystemExit(2) from None
        if enforced:
            missing = "script" if not script_path.is_file() else "sidecar"
            print(
                f"preflight: {missing} not found for {script} (enforced directory; "
                f"expected {script_path.stem}.bth.toml beside the script)",
                file=sys.stderr,
            )
            raise SystemExit(2)
        if sidecar_path is None:
            if json_output:
                print(
                    json.dumps(
                        {
                            "status": "pass",
                            "error_code": None,
                            "errors": [],
                            "hint": "",
                            "waiver_reason": None,
                        }
                    )
                )
            else:
                print(f"{script}: no sidecar, not gated")
            return

    try:
        enforced = is_in_enforced_dir(script_path)
        outcome = run_preflight(script_path, sidecar_path)
    except Exception as e:  # fail closed: an unreadable sidecar or gate config blocks
        if json_output:
            payload = {
                "status": "block",
                "error_code": "internal",
                "errors": [f"{type(e).__name__}: {e}"],
                "hint": "Fix the sidecar or the [gate] config in .bth.toml",
                "waiver_reason": None,
            }
            print(json.dumps(payload))
        else:
            print(f"BLOCKED preflight failed: {type(e).__name__}: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if not enforced:
        # Same verdict gate_check gives an ungated script (pass); the note says why.
        if json_output:
            print(
                json.dumps(
                    {
                        "status": "pass",
                        "error_code": None,
                        "errors": [],
                        "hint": "",
                        "waiver_reason": None,
                    }
                )
            )
        else:
            print(f"{script}: not in an enforced directory; gate not applied")
        return

    if json_output:
        print(
            json.dumps(
                {
                    "status": outcome.status,
                    "error_code": outcome.error_code.value if outcome.error_code else None,
                    "errors": outcome.errors,
                    "hint": outcome.hint,
                    "waiver_reason": outcome.waiver_reason,
                }
            )
        )
    else:
        _print_requires_outcome(outcome, sys.stdout if outcome.status != "block" else sys.stderr)
        if outcome.status == "pass" and not outcome.waiver_reason:
            print(f"{script}: requires preflight pass")
    if outcome.status == "block":
        raise SystemExit(1)


@app.command
def submit(
    command: list[str],
    preset: str | None = None,
    remote: str | None = None,
    array: str = "",
    dependency: str = "",
    name: str = "",
    sbatch_arg: list[str] | None = None,
    sidecar: str | None = None,
    push_first: bool = True,
    wait: bool = False,
    then_pull: bool = False,
    then_sync: bool = False,
    bth_pristine: Annotated[
        bool, cyclopts.Parameter(name=("--bth-pristine", "--pristine"))
    ] = False,
    bth_attest: Annotated[list[str] | None, cyclopts.Parameter(name="--bth-attest")] = None,
    bth_allow_unpushed_reason: Annotated[
        str, cyclopts.Parameter(name="--bth-allow-unpushed-reason")
    ] = "",
) -> None:
    """Submit a command to the cluster using a configured preset.

    Parameters
    ----------
    command: Command to submit (after --).
    preset: Override preset.
    remote: Override remote.
    array: SLURM array spec e.g. 0-9%4.
    dependency: SLURM dependency e.g. afterok:12345.
    name: Job name (default: first token of command).
    sbatch_arg: Passthrough raw sbatch arg; repeatable.
    sidecar: Explicit path to experiment sidecar (.bth.toml).
    push_first: Push project before submitting.
    wait: Block until job reaches terminal state.
    then_pull: Pull results after job completes (implies --wait).
    then_sync: Run bth sync after pull (implies --then-pull --wait).
    bth_attest: Repeatable. A script the gate should check and attest when it sits behind a wrapper.
    bth_allow_unpushed_reason: Run the unpushed code once with this recorded reason (covers every entry).
    """
    import tomllib
    from pathlib import Path

    from bathos.cli_common import catalog_dir, require_project_config_path
    from bathos.cluster import (
        build_submit_command,
        capture_submit_env_snapshot,
        compare_submitted_job_env,
        default_job_name,
        job_wait,
        pull_project,
        push_project,
        resolve_cluster_config,
        submit_job,
    )
    from bathos.config import load_project_config
    from bathos.sync import sync_catalog

    sbatch_arg = sbatch_arg or []

    # 1. Validate flag implications
    if then_sync:
        then_pull = True
    if then_pull:
        wait = True

    # 2. Load project config
    cfg_path = require_project_config_path()
    config = load_project_config(cfg_path)
    # Bind once, reuse below: catalog_dir() checks BTH_CATALOG_DIR before
    # falling back to config.catalog_dir, so it isn't just config.catalog_dir
    # -- but its own value doesn't change mid-invocation, so 5 separate calls
    # were pure redundant I/O (a directory walk + TOML re-parse each time).
    cat_dir = catalog_dir()

    # 3. Load sidecar [cluster] override (optional)
    sidecar_data = None
    sidecar_path = None
    pairs: list[tuple[Path, Path]] = []  # (script, adjacent sidecar) for every .py that has one
    if sidecar:
        try:
            sidecar_path = Path(sidecar)
            with open(sidecar, "rb") as f:
                sidecar_data = tomllib.load(f)
        except tomllib.TOMLDecodeError:
            sidecar_data = None  # the pushed-branch gate reports sidecar_invalid before any push
        except (FileNotFoundError, OSError) as e:
            print(f"Failed to parse sidecar: {e}", file=sys.stderr)
            raise SystemExit(1) from None
    else:
        # Auto-discovery (spec 261016 B2 review, finding #1): EVERY `.py` token is scanned for an
        # adjacent sidecar, not only the first, so `python helper.py scripts/experiments/x.py` finds
        # x's sidecar. Every miss below used to be silent (debt #2205) -- say what was looked for.
        pairs, discovery_misses = discover_submit_sidecars(command)
        if pairs:
            sidecar_path = pairs[0][1]
            try:
                with open(sidecar_path, "rb") as f:
                    sidecar_data = tomllib.load(f)
            except tomllib.TOMLDecodeError:
                sidecar_data = (
                    None  # the pushed-branch gate reports sidecar_invalid before any push
                )
            except (FileNotFoundError, OSError) as e:
                print(f"Failed to read sidecar {sidecar_path}: {e}", file=sys.stderr)
                raise SystemExit(1) from None
        elif discovery_misses:
            print(
                f"Warning: {discovery_misses[0]}; reproduction/parity submit gates were skipped "
                "(pass --sidecar PATH to enforce them).",
                file=sys.stderr,
            )

    # 3-pre. [requires]/[budget] preflight (spec 261016 B2), before any push or queueing. It FAILS
    # CLOSED: an exception here blocks the submit, unlike the reproduction gate below.
    from datetime import date

    from bathos.config import EnforcementConfigError, load_requires_enforce_after
    from bathos.requires_gate import is_maintenance_command_exempt
    from bathos.requires_gate import preflight as requires_preflight
    from bathos.sidecar import is_in_enforced_dir

    tokenized_cmd = _tokenize_submit_command(command)
    # #4299: a `--campaign` passed through to the script is not the campaign the node's run records.
    from bathos.passthrough_hints import submit_passthrough_warnings

    for mistake in submit_passthrough_warnings(tokenized_cmd):
        print(f"WARNING: submitted command: {mistake.message()}", file=sys.stderr)
    existing_py = [Path(t) for t in tokenized_cmd if t.endswith(".py") and Path(t).is_file()]
    if sidecar:
        # Explicit sidecar: evaluate it against the enforced script, or against no script when the
        # command names none enforced (so a `bash run.sh` submit is still checked).
        enforced_py = [p for p in existing_py if is_in_enforced_dir(p)]
        checks = [(enforced_py[0] if enforced_py else None, sidecar_path)]
    else:
        checks = list(pairs)
        # No sidecar could be found for something the gate must cover: no script at all (a wrapper
        # like `bash run.sh` or `python -m x`), or an enforced-directory script without one.
        unresolved = not existing_py or any(
            is_in_enforced_dir(p) and not p.with_suffix(".bth.toml").exists() for p in existing_py
        )
        if unresolved:
            try:
                cutoff = load_requires_enforce_after(cfg_path.parent)
            except EnforcementConfigError as e:
                print(f"BLOCKED invalid project gate config: {e}", file=sys.stderr)
                raise SystemExit(1) from None
            if cutoff is not None and date.today() >= cutoff:
                print(
                    "BLOCKED NO_SIDECAR: no sidecar could be found from the command "
                    "(requires_enforce_after is active)",
                    file=sys.stderr,
                )
                hint = "pass --sidecar PATH (no sidecar could be found from the command)"
                if is_maintenance_command_exempt(" ".join(command)):
                    hint += "; for cluster package/tool deployment without a sidecar, use myxcel submit-job directly"
                print(
                    f"  hint: {hint}",
                    file=sys.stderr,
                )
                raise SystemExit(1)
        if not checks:
            checks = [(existing_py[0] if existing_py else None, None)]
    for script_for_gate, sidecar_for_gate in checks:
        try:
            requires_outcome = requires_preflight(script_for_gate, sidecar_for_gate)
        except Exception as e:
            print(f"BLOCKED requires preflight failed: {type(e).__name__}: {e}", file=sys.stderr)
            raise SystemExit(1) from None
        _print_requires_outcome(requires_outcome, sys.stderr)
        if requires_outcome.status == "block":
            raise SystemExit(1)

    # 3a. Check reproduction prerequisite gate (before cluster submission)
    parsed_sidecar = None
    if sidecar_data:
        from bathos.prereg import check_reproduction_prerequisite
        from bathos.sidecar import parse_sidecar

        try:
            parsed_sidecar = parse_sidecar(sidecar_path) if sidecar_path else None

            if parsed_sidecar and parsed_sidecar.reproduction:
                requires_pass_stem = parsed_sidecar.reproduction.requires_pass_stem
                stage_name = parsed_sidecar.gate_stage

                if requires_pass_stem and stage_name in ("validation", "production"):
                    found = check_reproduction_prerequisite(
                        requires_pass_stem,
                        cat_dir,
                        expected_sidecar_sha256=parsed_sidecar.reproduction.requires_pass_sidecar_sha256,
                        expected_script_sha256=parsed_sidecar.reproduction.requires_pass_script_sha256,
                    )
                    if not found:
                        print(
                            f"REPRODUCTION_PREREQUISITE_UNMET: no passing run of "
                            f"'{requires_pass_stem}' found",
                            file=sys.stderr,
                        )
                        raise SystemExit(1)
                elif requires_pass_stem and stage_name in ("exploration", "calibration"):
                    found = check_reproduction_prerequisite(
                        requires_pass_stem,
                        cat_dir,
                        expected_sidecar_sha256=parsed_sidecar.reproduction.requires_pass_sidecar_sha256,
                        expected_script_sha256=parsed_sidecar.reproduction.requires_pass_script_sha256,
                    )
                    if not found:
                        print(
                            f"WARNING: no passing run of '{requires_pass_stem}' found "
                            f"(advisory for {stage_name} stage)",
                            file=sys.stderr,
                        )
        except SystemExit:
            raise
        except Exception as e:
            print(f"Warning: reproduction prerequisite check failed: {e}", file=sys.stderr)

    # 3b. Check parity confound gate (F3 submit-gate, mirrors reproduction gate)
    if parsed_sidecar:
        from bathos.parity import check_parity_confounds_for_submit

        try:
            result = check_parity_confounds_for_submit(parsed_sidecar, cat_dir)
            stage_name = parsed_sidecar.gate_stage
            parity_stem = (
                parsed_sidecar.reproduction.requires_parity_stem
                if parsed_sidecar.reproduction
                else None
            )

            if result["satisfied"] is False and result["tier_enforced"]:
                print(
                    f"PARITY_PREREQUISITE_UNMET: no passing parity run for '{parity_stem}' found",
                    file=sys.stderr,
                )
                raise SystemExit(1)
            elif result["satisfied"] is False and not result["tier_enforced"]:
                print(
                    f"WARNING: no passing parity run for "
                    f"'{parity_stem}' found "
                    f"(advisory for {stage_name} stage)",
                    file=sys.stderr,
                )
            elif result["satisfied"] is None:
                print(
                    f"WARNING: could not determine parity prerequisite status for "
                    f"'{parity_stem}' (warm DB absent); "
                    "proceeding with caution",
                    file=sys.stderr,
                )
        except SystemExit:
            raise
        except Exception as e:
            print(f"Warning: parity prerequisite check failed: {e}", file=sys.stderr)

    # 3c. Open-obligation warning (D1: warns only, never blocks, at EVERY stage).
    try:
        from bathos.obligations import list_obligations
        from bathos.workspace import resolve_workspace

        open_obs = list_obligations(resolve_workspace().fs_root, open_only=True)
        if open_obs:
            print(
                f"WARNING: {len(open_obs)} open obligation(s) awaiting a post-mortem "
                f"(oldest {max(o.age_days() for o in open_obs):.1f}d). Submitting anyway.",
                file=sys.stderr,
            )
            for ob in open_obs[-3:]:
                print(f"  - {ob.obligation_id} ({ob.trigger})", file=sys.stderr)
    except Exception as e:
        print(f"Warning: obligation check failed: {e}", file=sys.stderr)

    # 3d. #3097 Epistemic downstream non-building gate & S3/S8 scale_up check on array submit
    def _extract_cmd_flag(tokens: list[str], *names: str) -> str:
        for i, tok in enumerate(tokens):
            for name in names:
                if tok == name and i + 1 < len(tokens):
                    return tokens[i + 1].strip()
                if tok.startswith(name + "="):
                    return tok.split("=", 1)[1].strip()
        return ""

    submit_campaign_arg = _extract_cmd_flag(command, "--campaign", "--campaign-id")
    submit_deciding_for = _extract_cmd_flag(command, "--deciding-check-for")
    resolved_submit_cid = ""
    if submit_campaign_arg:
        with contextlib.suppress(Exception):
            from bathos.campaigns import _resolve_campaign_id, connect_catalog_db

            c_db = connect_catalog_db(cat_dir, read_only=True)
            try:
                resolved_submit_cid = _resolve_campaign_id(
                    c_db, submit_campaign_arg, catalog_dir=cat_dir
                )
            finally:
                c_db.close()
        if not resolved_submit_cid:
            resolved_submit_cid = submit_campaign_arg

    submit_script_path = existing_py[0] if existing_py else None
    if bth_pristine:
        from bathos.errors import DirtyWorkingTreeError
        from bathos.pristine import validate_submit_pristine

        try:
            validate_submit_pristine(
                project_root=cfg_path.parent,
                command=tokenized_cmd,
                script_path=submit_script_path,
                sidecar_path=sidecar_path,
                push_first=push_first,
            )
        except DirtyWorkingTreeError as exc:
            print(f"BLOCKED [dirty_working_tree]: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
    submit_sidecar_sha = ""
    if sidecar_path and sidecar_path.is_file():
        import hashlib as _hashlib

        with contextlib.suppress(OSError):
            submit_sidecar_sha = _hashlib.sha256(sidecar_path.read_bytes()).hexdigest()

    from bathos.epistemic import _iter_catalog_runs, check_epistemic_blockers_for_run
    from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode, EpistemicError

    try:
        check_epistemic_blockers_for_run(
            workspace_root=cfg_path.parent,
            catalog_dir=cat_dir,
            script_path=submit_script_path,
            sidecar=parsed_sidecar,
            sidecar_path=sidecar_path,
            sidecar_sha256=submit_sidecar_sha,
            no_sidecar=sidecar_path is None,
            campaign_id=resolved_submit_cid,
            deciding_check_for=submit_deciding_for,
        )
    except EpistemicError as exc:
        ep_code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.EPISTEMIC_SCOPE_BLOCKED)
        print(f"BLOCKED [{ep_code.value}]: {exc}", file=sys.stderr)
        hint = RESOLUTION_HINTS.get(ep_code)
        if hint:
            print(f"  hint: {hint}", file=sys.stderr)
        raise SystemExit(1) from None

    if array:
        from bathos.config import env_override
        from bathos.stepback.triggers import evaluate_scale_up

        all_cat_runs = _iter_catalog_runs(cat_dir, workspace_root=cfg_path.parent)
        if resolved_submit_cid:
            pilot_runs = [r for r in all_cat_runs if r.get("campaign_id") == resolved_submit_cid]
        else:
            target_stems: set[str] = set()
            for sc_script, sc_file in pairs:
                target_stems.add(sc_script.stem)
                if sc_file.name.endswith(".bth.toml"):
                    target_stems.add(sc_file.name[: -len(".bth.toml")])
            if submit_script_path is not None:
                target_stems.add(submit_script_path.stem)
            pilot_runs = [r for r in all_cat_runs if target_stems and r.get("stem") in target_stems]
        scale_res = evaluate_scale_up(
            {"runs": pilot_runs},
            proposed_tasks=array,
            pilot_run_count=3,
        )
        if scale_res.get("fired"):
            env_sb = env_override("BTH_STEP_BACK_ENFORCE")
            if env_sb is not None:
                enforce_sb = env_sb
            else:
                enforce_sb = False
                with contextlib.suppress(Exception):
                    cfg_raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                    enforce_sb = bool((cfg_raw.get("stepback") or {}).get("enforce", False))
            msg = (
                f"stepback scale_up triggered ({scale_res.get('reason')}): "
                f"array={array!r} ({scale_res.get('task_count')} tasks, "
                f"{scale_res.get('clean_pilot_runs', 0)}/{scale_res.get('pilot_run_count', 3)} clean pilots)"
            )
            if enforce_sb:
                print(f"BLOCKED STEPBACK_SCALE_UP: {msg}", file=sys.stderr)
                raise SystemExit(1)
            print(f"WARNING: {msg}", file=sys.stderr)

    # 3-gate. Pushed-branch gate (#4272, FR-6): every submit, with or without --bth-pristine, before
    # resolve_cluster_config, so before any push or cluster contact.
    from bathos.errors import BathosErrorCode as _GateCode
    from bathos.errors import PushedGateConfigError
    from bathos.pushed_gate import submit_gate

    try:
        gate = submit_gate(
            command,
            cwd=Path.cwd(),
            config_start=cfg_path.parent,
            submit_sidecar=Path(sidecar) if sidecar else None,
            submit_override=bth_allow_unpushed_reason.strip(),
            submit_campaign=_extract_cmd_flag(tokenized_cmd, "--campaign-id"),
            submit_deciding=_extract_cmd_flag(tokenized_cmd, "--deciding-check-for"),
            attest_paths=list(bth_attest or []),
        )
    except PushedGateConfigError as exc:
        print(
            json.dumps(
                {
                    "error_code": _GateCode.INVALID_PARAM.value,
                    "error": str(exc),
                    "resolution_hint": exc.hint,
                }
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    for gate_line in gate.lines:
        print(gate_line, file=sys.stderr)
    if gate.refusal is not None:
        print(f"BLOCKED [{gate.refusal['error_code']}]: {gate.refusal['error']}", file=sys.stderr)
        if gate.refusal.get("summary"):
            print(f"  {gate.refusal['summary']}", file=sys.stderr)
        # Bare lines: each is a git command or a `#` comment, so it can be pasted.
        for hint_line in str(gate.refusal.get("resolution_hint", "")).splitlines():
            if hint_line:
                print(hint_line, file=sys.stderr)
        raise SystemExit(1)

    # 4. Resolve cluster config
    try:
        cluster = resolve_cluster_config(
            config,
            sidecar_data=sidecar_data,
            cli_remote=remote,
            cli_preset=preset,
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(1) from None

    remote_cfg = config.remotes.get(cluster.remote)
    if remote_cfg and remote_cfg.get("remote_root"):
        from bathos.cluster_catalog import (
            CatalogIdentityError,
            check_env_catalog_matches_remote,
            ensure_remote_catalog_dir,
        )

        try:
            check_env_catalog_matches_remote(cfg_path.parent, remote_cfg["remote_root"])
            ensure_remote_catalog_dir(
                remote_cfg.get("host", cluster.remote), remote_cfg["remote_root"]
            )
        except CatalogIdentityError as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1) from None
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1) from None

    # 5. Derive job_name
    job_name = name or default_job_name(command)

    # 6. Push if requested
    if push_first:
        try:
            push_project(cluster.remote, cluster.project)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1) from None

    # 6a. After cut-over, export BTH_LOG_MODE and BTH_PROJECT_ID into the job
    # environment (spec "Mode" / "Cluster jobs"): a compute node has no
    # cut-over marker of its own (its catalog is the remote one,
    # `cluster_catalog.py:21-26`), so it relies on `BTH_LOG_MODE=1` from here
    # to know it should append events rather than write legacy fragments.
    # `bth submit` exports `BTH_PROJECT_ID` so the writer mirrors to
    # `~/.bth/log-mirror/<project_id>/` (D7); the writer also falls back to
    # the resolved `.bth.toml` id when that env var is absent. Pre-cut-over
    # (flag off locally), neither is exported and the job's own behaviour is
    # unchanged.
    # `myxcel submit-job` has no generic `--env` passthrough (see
    # `myxcel-slurm-submit`), so these are exported by prefixing the shell
    # command itself, which `--command` already passes through verbatim.
    env_pairs: list[str] = []
    from bathos.runlog.mode import is_log_mode

    if is_log_mode(cat_dir):
        from bathos.runlog.project_id import read_project_id

        env_pairs = ["BTH_LOG_MODE=1"]
        project_id = read_project_id(cfg_path)
        if project_id:
            env_pairs.append(f"BTH_PROJECT_ID={project_id}")

    # 7. Submit
    req_ring: int | None = None
    req_caps: list[str] | None = None
    req_commit: str | None = None
    if parsed_sidecar is not None and parsed_sidecar.parity_record:
        from bathos.runtime_info import PARITY_CAPABILITIES, PARITY_RING, get_bathos_identity

        req_ring = (
            parsed_sidecar.parity_min_ring
            if parsed_sidecar.parity_min_ring is not None
            else PARITY_RING
        )
        req_caps = (
            list(parsed_sidecar.parity_required_capabilities)
            if parsed_sidecar.parity_required_capabilities
            else list(PARITY_CAPABILITIES)
        )
        req_commit = get_bathos_identity().commit

    cmd_str = build_submit_command(
        command,
        env_pairs=env_pairs or None,
        sidecar=sidecar,
        project_root=cfg_path.parent,
        require_parity_ring=req_ring,
        require_capabilities=req_caps,
        require_commit=req_commit,
        pristine=bth_pristine,
        attestation=gate.attestation,
    )
    try:
        result = submit_job(
            cluster.remote,
            cluster.project,
            cluster.preset,
            cmd_str,
            job_name=job_name,
            array=array,
            dependency=dependency,
            sbatch_args=sbatch_arg or None,
        )
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(1) from None

    slurm_job_id = result["slurm_job_id"]
    print(f"Submitted {slurm_job_id} on {cluster.remote} using preset {cluster.preset}")

    # 7a. Capture submit-time env snapshot & write submit-provenance record (AC-9 Part 1, WP12b)
    try:
        import hashlib

        from bathos.catalog import write_submit_provenance

        submit_env_sha: str | None = None
        submit_env_inline: str | None = None
        try:
            submit_snap = capture_submit_env_snapshot(
                command,
                cwd=cfg_path.parent,
                sidecar_path=sidecar_path,
            )
            submit_env_sha = submit_snap.blob_sha256
            submit_env_inline = submit_snap.inline_json
        except Exception as snap_exc:
            print(f"Warning: submit-time env snapshot failed: {snap_exc}", file=sys.stderr)

        sidecar_sha256 = ""
        stage_name = "exploration"

        if sidecar_path and sidecar_path.exists():
            sha256_hash = hashlib.sha256()
            with open(sidecar_path, "rb") as f:
                sha256_hash.update(f.read())
            sidecar_sha256 = sha256_hash.hexdigest()

        if sidecar_data:
            experiment_section = sidecar_data.get("experiment", {})
            if isinstance(experiment_section, dict):
                stage_name = experiment_section.get("stage_name", "exploration")

        write_submit_provenance(
            project_slug=cluster.project,
            command=cmd_str,
            sidecar_sha256=sidecar_sha256,
            myxcel_job_id=slurm_job_id,
            stage_name=stage_name,
            catalog_dir=cat_dir,
            submit_env_blob_sha256=submit_env_sha,
            submit_env_blob_inline=submit_env_inline,
        )
    except Exception as e:
        print(f"Warning: submit-provenance write failed: {e}", file=sys.stderr)

    # 8. Exit if not waiting
    if not wait:
        raise SystemExit(0)

    # 9. Wait for completion
    try:
        wait_result_dict = job_wait(cluster.remote, slurm_job_id)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(1) from None

    # 10. Pull if requested
    if then_pull:
        try:
            pull_project(cluster.remote, cluster.project)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1) from None

    # 11. Sync if requested
    if then_sync:
        try:
            sync_catalog(cluster.remote, config, cat_dir, pull=True)
            from bathos.runlog.ingest import run_ingest
            from bathos.runlog.mode import is_log_mode
            from bathos.runlog.project_id import read_project_id
            from bathos.runlog.resolve import resolve_log_root
            from bathos.sync import pull_cluster_log

            if is_log_mode(cat_dir):
                resolution = resolve_log_root(Path.cwd())
                if not resolution.unaffiliated:
                    pid = read_project_id(resolution.main_root / ".bth.toml")
                    pull_res = pull_cluster_log(cluster.remote, config, resolution.main_root, pid)
                    for failure in pull_res.failures:
                        print(
                            f"Warning: cluster log {failure['label']} pull failed: {failure['error']}",
                            file=sys.stderr,
                        )
                ingest_report = run_ingest(cat_dir)
                if ingest_report.quarantined:
                    print(
                        f"Warning: {ingest_report.quarantined} event(s) quarantined during ingest",
                        file=sys.stderr,
                    )
            from bathos.telemetry import event

            for comp in compare_submitted_job_env(cat_dir, slurm_job_id):
                if not comp.matched:
                    print(
                        f"Warning: submit/run env mismatch for job {slurm_job_id} "
                        f"(run {comp.run_id}): {comp.summary}",
                        file=sys.stderr,
                    )
                    event(
                        "cluster.submit_env_mismatch",
                        slurm_job_id=slurm_job_id,
                        run_id=comp.run_id,
                        mismatches=comp.mismatches,
                    )
        except (ValueError, RuntimeError) as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1) from None

    # 12. Handle exit codes
    wait_result = wait_result_dict.get("wait_result", "")
    failure_class = wait_result_dict.get("failure_class", "")

    if wait_result == "timeout":
        print(
            f"Job {slurm_job_id} still running on {cluster.remote}. "
            f"Re-run with --wait --no-push-first to resume polling, or cancel with: "
            f"myxcel cancel-job --remote {cluster.remote} {slurm_job_id}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if failure_class and failure_class != "SUCCESS":
        raise SystemExit(1)

    raise SystemExit(0)


#: How many unclassified lines `bth migrate --to-log` prints before eliding the rest.
_MAX_UNCLASSIFIED_SHOWN = 50


def _print_residual_summary(result: MigrateToLogResult) -> None:
    """Residual count by class, then each unclassified line (debt #2828).

    Unclassified lines are what block the cut-over, so they go to stderr in full
    (up to `_MAX_UNCLASSIFIED_SHOWN`) rather than as a bare count.
    """
    from collections import Counter

    lines = result.residual_lines
    print(f"  residual lines: {len(lines)}")
    for cls, n in sorted(Counter(rl.get("class", "?") for rl in lines).items()):
        print(f"    {cls}: {n}")
    if not result.unclassified:
        return
    print(
        f"  unclassified: {len(result.unclassified)} (these block the cut-over; "
        "--accept-residual cannot clear them)",
        file=sys.stderr,
    )
    for u in result.unclassified[:_MAX_UNCLASSIFIED_SHOWN]:
        legacy = u.get("legacy_value")
        staged = u.get("staged_value")
        text = (
            f"    {u.get('table')} {u.get('key')} {u.get('column')}: "
            f"legacy={'<absent>' if legacy is None else repr(legacy[0])} "
            f"staged={'<absent>' if staged is None else repr(staged[0])}"
        )
        print(text[:300], file=sys.stderr)
    hidden = len(result.unclassified) - _MAX_UNCLASSIFIED_SHOWN
    if hidden > 0:
        print(f"    ... and {hidden} more", file=sys.stderr)


@app.command
def migrate(
    dry_run: bool = False,
    classify: bool = False,
    project: str | None = None,
    to_log: bool = False,
    import_legacy: bool = False,
    force: bool = False,
    accept_residual: str = "",
    consolidate_catalog: str = "",
    source_catalog: str = "",
    no_scheduler: bool = False,
) -> None:
    """Migrate cool-tier Parquet fragments to current schema, optionally classifying scripts.

    Parameters
    ----------
    dry_run: Show what would be migrated without writing. With --to-log, preview
        Migration steps 1-3's residual report with no data files written anywhere
        (remote pull/mirror is skipped -- see `would pull` in the output -- and reap
        runs with apply=False; the empty writers.lock mutex may still be created);
        status `dry_run`. Rejected together with --accept-residual. With
        --consolidate-catalog, computes the same copy plan without writing anything.
    classify: Classify flat scripts into subdirs (Phase 2).
    project: Scope migration to a single project slug's runs/<project>/ fragments
        (default: all projects in the catalog).
    to_log: Run the project-local-run-log cut-over (Migration steps 0-4) instead of
        the schema migration above. See `.praxia/docs/specs/260925_project-local-run-log.md`.
        Refuses with status `foreign_catalogs` while any registered root still configures
        a per-project `[project] catalog_dir` -- consolidate each first.
    import_legacy: Post-cut-over re-import of a stale legacy write (AC-23); refused
        before cut-over. Writes into EVERY registered project's `.bth/log/` unless
        --project names one slug. With --dry-run, writes nothing and prints the
        per-project counts a real run would append (status `dry_run`).
    force: With --to-log, proceed past a squeue/submit-record conflict instead of refusing.
    no_scheduler: With --to-log, for a host with no SLURM (titanix): do not query squeue,
        so the cut-over runs where it does not exist. Asserts no job of yours is running
        here; still refuses while a running run carries a slurm job id.
    accept_residual: With --to-log, the sha256 of a previously-reviewed residual report;
        proceeds to the switch only if a fresh run reproduces that exact hash. It only
        confirms an already-classified residual (status `residual_pending`): any
        unclassified line aborts first, whatever hash is passed. Take the hash from a
        real (non-dry) run -- a real step 1 reaps stale runs, so its residual and hash
        can differ from the dry-run's.
    consolidate_catalog: Path to a registered root whose `.bth.toml` still sets an
        explicit `[project] catalog_dir`; additively copies that catalog's runs/
        campaigns/ submits/ reaped/ sidecars/ anchors/ ledger/ blast_radius/
        archived_items/ into the catalog being migrated (never modifies the source).
        Mutually exclusive with --to-log/--import-legacy. Exits non-zero unless the
        result's status is "ok" -- "needs_review" (conflicts or unplaceable fragments)
        still applies the additive copy but is NOT clean; review before retrying.
        Procedure: consolidate -> remove catalog_dir from that root's .bth.toml and
        commit -> run --consolidate-catalog AGAIN (pass --source-catalog, since the
        key is now gone and there is nothing left for `.bth.toml` to point at) and
        confirm it copies 0 files with status "ok" -> only then retry `bth migrate
        --to-log`.
    source_catalog: With --consolidate-catalog, an explicit source catalog path to use
        when the root's `.bth.toml` no longer has an explicit `[project] catalog_dir`
        (the second pass of the procedure above, after the key was removed).
    """
    from bathos.cli_common import catalog_dir

    if consolidate_catalog and (to_log or import_legacy):
        print(
            "--consolidate-catalog is mutually exclusive with --to-log/--import-legacy",
            file=sys.stderr,
        )
        raise SystemExit(1)

    if consolidate_catalog:
        import dataclasses
        import json

        from bathos.runlog.migrate import consolidate_project_catalog, explicit_catalog_dir

        root = Path(consolidate_catalog).expanduser()
        source = explicit_catalog_dir(root)
        if source is None:
            if source_catalog:
                source = Path(source_catalog).expanduser()
            else:
                print(
                    f"{root}'s .bth.toml has no explicit [project] catalog_dir; nothing to "
                    "consolidate (pass --source-catalog to re-run consolidation a second "
                    "time after the key has already been removed)",
                    file=sys.stderr,
                )
                raise SystemExit(1)
        result = consolidate_project_catalog(source, catalog_dir(), apply=not dry_run)
        print(json.dumps(dataclasses.asdict(result), indent=2))
        if result.status != "ok":
            raise SystemExit(1)
        return

    if import_legacy:
        from bathos.runlog.migrate import import_legacy_post_cutover

        result = import_legacy_post_cutover(catalog_dir(), dry_run=dry_run, project=project)
        print(f"{result.status}: {result.detail}")
        if result.status not in ("imported", "dry_run"):
            raise SystemExit(1)
        return

    if to_log:
        from bathos.runlog.migrate import migrate_to_log

        try:
            result = migrate_to_log(
                catalog_dir(),
                force=force,
                accept_residual=accept_residual or None,
                dry_run=dry_run,
                no_scheduler=no_scheduler,
            )
        except ValueError as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1) from None
        print(f"status: {result.status}")
        if result.attempt:
            print(f"  attempt: {result.attempt}")
        if result.detail:
            print(f"  {result.detail}")
        if result.missing_project_ids:
            print("  roots missing a committed [project] id:", file=sys.stderr)
            for p in result.missing_project_ids:
                print(f"    {p}", file=sys.stderr)
        if result.foreign_catalogs:
            print("  roots with a foreign catalog_dir:", file=sys.stderr)
            for pair in result.foreign_catalogs:
                print(f"    {pair['root']} -> {pair['catalog_dir']}", file=sys.stderr)
        if result.conflicting_jobs:
            print(f"  conflicting job(s): {', '.join(result.conflicting_jobs)}", file=sys.stderr)
        if result.would_pull:
            print(f"  would pull ({len(result.would_pull)}):")
            for pair in result.would_pull:
                print(f"    {pair['root']} <- {pair['remote']}")
        if result.report_sha256:
            print(f"  report sha256: {result.report_sha256}")
        if result.status in ("dry_run", "residual_pending", "unclassified_residual"):
            _print_residual_summary(result)
        if result.status == "dry_run":
            raise SystemExit(0)
        if result.status != "switched" and result.status != "already_migrated":
            raise SystemExit(1)
        return

    if classify:
        from bathos.classifier import apply_classify_plan, build_move_plan, classify_flat_scripts

        project_root = Path.cwd()
        if not (project_root / "scripts").exists():
            print(f"Error: no scripts/ directory found at {project_root}", file=sys.stderr)
            raise SystemExit(1)

        results = classify_flat_scripts(project_root)
        if results:
            plan = build_move_plan(project_root, results)
            try:
                apply_classify_plan(plan, scaffold_sidecars=True)
                print(f"Classified and moved {len(plan.actions)} script(s).")
            except RuntimeError as e:
                print(f"Error: {e}", file=sys.stderr)
                raise SystemExit(1) from None
        else:
            print("No flat scripts found to classify.")
        return

    from bathos.migrate import migrate_catalog

    try:
        result = migrate_catalog(catalog_dir(), dry_run=dry_run, project=project)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(1) from None
    scope = f"project {project!r}" if project else "ALL projects"
    print(f"Scanned {result.scanned} fragments ({scope}).")
    print(f"  {result.already_current} already at current schema")
    if result.migrated:
        action = "Would migrate" if dry_run else "Migrated"
        print(f"  {action} {result.migrated} fragment(s).")
    else:
        print("  Nothing to migrate.")
    if result.corrupt:
        print(
            f"  WARNING: skipped {len(result.corrupt)} corrupt/unreadable fragment(s):",
            file=sys.stderr,
        )
        for p in result.corrupt:
            print(f"    {p}", file=sys.stderr)
        print("  Run 'bth repair --tier cool' to quarantine them.", file=sys.stderr)


@app.command(name="migrate-to-project-subdirs")
def migrate_to_subdirs_cmd(dry_run: bool = False) -> None:
    """Move flat cool-tier run parquets into per-project subdirectories.

    Reads each run's project_slug and moves it to runs/<slug>/run_<uuid>.parquet.
    Run this on both local and remote before using per-project sync filtering.

    Parameters
    ----------
    dry_run: Show what would be moved without writing.
    """
    from bathos.cli_common import catalog_dir
    from bathos.migrate import migrate_to_project_subdirs

    result = migrate_to_project_subdirs(catalog_dir(), dry_run=dry_run)
    action = "Would move" if dry_run else "Moved"
    print(f"{action} {result.moved} run(s) into per-project subdirectories.")
    if result.skipped:
        print(f"  {result.skipped} already in place (skipped).")
    if result.by_slug:
        for slug, count in sorted(result.by_slug.items()):
            print(f"  {slug}: {count}")


@app.command
def classify(
    min_confidence: str = "low",
    no_scaffold: bool = False,
    apply: bool = False,
    project: str = "",
    json_output: bool = False,
) -> None:
    """Classify flat scripts into the correct scripts/ subdirectory.

    Scans scripts/ root for .py files not already in a subdirectory,
    infers the correct target directory, and prints a git mv plan.
    Apply the plan with --apply.

    Parameters
    ----------
    min_confidence: Only include classifications at or above this level (high|medium|low).
    no_scaffold: Do not scaffold sidecar stubs when applying.
    apply: Execute git mv commands and write sidecars.
    project: Project root (defaults to cwd).
    json_output: Output as JSON (machine-readable).
    """
    import json

    from rich import print as rprint
    from rich.table import Table

    from bathos.classifier import (
        ClassificationConfidence,
        apply_classify_plan,
        build_move_plan,
        classify_flat_scripts,
    )

    if min_confidence.lower() not in ("high", "medium", "low"):
        print(
            f"Error: min-confidence must be high, medium, or low (got {min_confidence!r})",
            file=sys.stderr,
        )
        raise SystemExit(1)

    project_root = (Path(project) if project else Path.cwd()).resolve()
    if not (project_root / "scripts").exists():
        print(f"Error: no scripts/ directory found at {project_root}", file=sys.stderr)
        raise SystemExit(1)

    print(f"Scanning {project_root / 'scripts'} for unclassified files...")

    results = classify_flat_scripts(project_root)

    if not results:
        print("No flat scripts found.")
        raise SystemExit(0)

    plan = build_move_plan(project_root, results)

    min_conf_enum = ClassificationConfidence(min_confidence.lower())
    confidence_order = [
        ClassificationConfidence.HIGH,
        ClassificationConfidence.MEDIUM,
        ClassificationConfidence.LOW,
    ]
    min_conf_idx = confidence_order.index(min_conf_enum)

    filtered_actions = [
        a
        for a in plan.actions
        if confidence_order.index(a.classification.confidence) <= min_conf_idx
    ]

    if not filtered_actions:
        print(f"No classifications found at or above {min_confidence} confidence.")
        raise SystemExit(0)

    if json_output:
        output = {
            "project_root": str(project_root),
            "total_files": len(results),
            "high_confidence": plan.high_confidence,
            "medium_confidence": plan.medium_confidence,
            "low_confidence": plan.low_confidence,
            "conflicts": plan.conflicts,
            "sidecars_to_scaffold": plan.sidecars_to_scaffold,
            "actions": [
                {
                    "source": str(a.source),
                    "destination": str(a.destination),
                    "confidence": a.classification.confidence.value,
                    "rationale": a.classification.rationale,
                    "rename_required": a.classification.rename_required,
                    "suggested_stem": a.classification.suggested_stem,
                    "sidecar_required": a.classification.sidecar_required,
                    "conflict": a.conflict,
                }
                for a in filtered_actions
            ],
        }
        print(json.dumps(output, indent=2))
        raise SystemExit(0)

    table = Table(title="Script Classification Plan")
    table.add_column("Source", style="cyan")
    table.add_column("Target", style="green")
    table.add_column("Confidence", style="yellow")
    table.add_column("Rename", style="magenta")
    table.add_column("Sidecar", style="blue")

    for action in filtered_actions:
        rename_str = "yes" if action.classification.rename_required else "no"
        sidecar_str = "scaffold" if action.classification.sidecar_required else "no"
        table.add_row(
            str(action.source),
            f"scripts/{action.classification.target_dir}/",
            action.classification.confidence.value,
            rename_str,
            sidecar_str,
        )

    rprint(table)
    print()

    summary_parts = [
        f"{len(filtered_actions)} script(s)",
        f"{plan.high_confidence} HIGH",
        f"{plan.medium_confidence} MEDIUM",
        f"{plan.low_confidence} LOW",
    ]
    if plan.conflicts:
        summary_parts.append(f"{plan.conflicts} conflict(s)")
    if plan.sidecars_to_scaffold:
        summary_parts.append(f"{plan.sidecars_to_scaffold} sidecar(s) to scaffold")

    print(" | ".join(summary_parts))

    if apply:
        if plan.conflicts:
            print(
                f"Error: {plan.conflicts} conflict(s) detected. Resolve them manually before "
                "retrying.",
                file=sys.stderr,
            )
            raise SystemExit(1)

        scaffold = not no_scaffold
        try:
            apply_classify_plan(plan, scaffold_sidecars=scaffold)
            print(f"Applied: moved {len(filtered_actions)} script(s).")
            if scaffold:
                print(f"Scaffolded: {plan.sidecars_to_scaffold} sidecar(s).")
        except RuntimeError as e:
            print(f"Error: {e}", file=sys.stderr)
            raise SystemExit(1) from None
    else:
        print("Run with --apply to execute.")


@app.command(name="sprint-audit")
def sprint_audit_cmd(hours: int = 24) -> None:
    """Audit recent runs and campaigns across all registered projects.

    Parameters
    ----------
    hours: Lookback window in hours.
    """
    from bathos.sprint_audit import sprint_audit

    result = sprint_audit(hours)
    if result["warnings"]:
        print("Warnings:")
        for w in result["warnings"]:
            print(f"  WARNING: {w}")
        print()
    if not result["audit_results"]:
        print("No projects found. Run 'bth init' in each project first.")
        return
    for slug, data in result["audit_results"].items():
        print(f"{slug}: {data['runs']} runs, {data['campaigns']} campaigns")
        for anomaly in data["anomalies"]:
            print(f"  WARNING: {anomaly}")


@app.command(name="export")
def export_cmd(
    tool: str = "claude",
    level: str = "user",
    dry_run: bool = False,
    html: bool = False,
    out: str = "report.html",
    project: str | None = None,
    campaign: str | None = None,
    surface: str | None = None,
    plugin_out: str = ".claude-plugin-dist",
) -> None:
    """Export the using-bathos skill and register MCP server, or export catalog as HTML.

    Parameters
    ----------
    tool: Target tool: claude or gemini.
    level: Install level: user, workspace, or system.
    dry_run: Print what would happen without writing.
    html: Export catalog as a self-contained HTML report.
    out: Output file for --html export.
    project: Filter by project (--html only).
    campaign: Filter by campaign (--html only).
    surface: Plugin surface: claude, cursor, copilot, or antigravity.
    plugin_out: Output directory for the plugin bundle (--surface only).
    """
    from bathos.cli_common import catalog_dir

    if surface:
        from bathos.plugin_export import PluginExportError, export_plugin_bundle

        resolved_surface = "claude" if surface == "claude_code" else surface

        try:
            result = export_plugin_bundle(
                surface=resolved_surface, out=Path(plugin_out), dry_run=dry_run
            )
        except PluginExportError as e:
            print(f"Error: {e}", file=sys.stderr)
            raise SystemExit(1) from None

        if dry_run:
            print(
                f"Would export {result.surface} plugin bundle to {result.out} "
                f"({len(result.files)} files):"
            )
            for f in result.files:
                print(f"  {f}")
        else:
            print(f"Exported {result.surface} plugin bundle to {result.out}")
        raise SystemExit(0)

    if html:
        try:
            from bathos.viz.html import export_html as do_export
        except ImportError:
            print(
                "Error: bathos[viz] is not installed.\nInstall with: uv tool install 'bathos[viz]'",
                file=sys.stderr,
            )
            raise SystemExit(1)

        from bathos.campaigns import connect_catalog_db, list_campaigns
        from bathos.query import list_runs

        catalog = catalog_dir()
        runs = list_runs(catalog, project=project)
        if campaign:
            runs = [r for r in runs if r.campaign_id == campaign]

        campaigns_list = []
        db = connect_catalog_db(catalog, read_only=True)
        try:
            campaigns_list = list_campaigns(db, project_slug=project, catalog_dir=catalog)
            if campaign:
                campaigns_list = [c for c in campaigns_list if c.id == campaign]
        finally:
            if db is not None:
                db.close()

        ws_root = None
        with contextlib.suppress(Exception):
            from bathos.workspace import resolve_workspace

            ws_root = resolve_workspace().fs_root

        if not runs:
            print(f"No matching runs. Writing empty report to {out}.", file=sys.stderr)

        path, size_warned = do_export(
            runs,
            campaigns=campaigns_list,
            output_path=out,
            catalog_dir=catalog,
            workspace_root=ws_root,
        )
        print(f"Exported to {path}")
        if size_warned:
            print("(Use --project or --campaign to reduce file size)", file=sys.stderr)
        return

    from bathos.export import ExportError, export_skill, register_mcp, resolve_target

    try:
        target = resolve_target(tool=tool, level=level)
    except ExportError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    result = export_skill(target=target, dry_run=dry_run)
    mcp_target = register_mcp(tool=tool, level=level, dry_run=dry_run)

    if dry_run:
        print(f"Dry run — would write skill to:  {result.target}")
        print(f"Dry run — would register MCP at: {mcp_target}")
    else:
        print(f"Exported skill to:    {result.target}")
        print(f"Registered MCP at:   {mcp_target}")


@app.command
def view(
    port: int = 8080,
    host: str = "127.0.0.1",
    no_open: bool = False,
    project: str | None = None,
    parity_store: str | None = None,
) -> None:
    """Launch a local FastAPI dashboard to visualize runs and campaigns.

    Parameters
    ----------
    port: Port to bind to.
    host: Host to bind to.
    no_open: Do not open browser automatically.
    project: Scope to single project.
    parity_store: Parity store directory for the read-only /parity pages. When omitted,
        the store is resolved from BTH_PARITY_STORE or the config files.
    """
    try:
        from bathos.viz.server import run_server
    except ImportError:
        print(
            "Error: bathos[viz] is not installed.\nInstall with: uv tool install 'bathos[viz]'",
            file=sys.stderr,
        )
        raise SystemExit(1)

    from bathos.campaigns import connect_catalog_db, list_campaigns
    from bathos.cli_common import catalog_dir
    from bathos.query import list_runs
    from bathos.viz.parity_data import resolve_store_argument

    catalog = catalog_dir()
    runs = list_runs(catalog, project=project, limit=1001)
    total_run_count = len(runs)
    runs = runs[:1000]

    campaigns_list = []
    db = connect_catalog_db(catalog, read_only=True)
    try:
        campaigns_list = list_campaigns(db, project_slug=project, catalog_dir=catalog)
    finally:
        if db is not None:
            db.close()

    ws_root = None
    with contextlib.suppress(Exception):
        from bathos.workspace import resolve_workspace

        ws_root = resolve_workspace().fs_root

    try:
        run_server(
            runs,
            campaigns=campaigns_list,
            total_run_count=total_run_count,
            host=host,
            port=port,
            open_browser=not no_open,
            workspace_root=ws_root,
            parity_store=resolve_store_argument(parity_store),
            parity_link=True,
        )
    except OSError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None


@app.command(name="catalog-version")
def catalog_version_cmd() -> None:
    """Show schema version status of the catalog."""
    from bathos.cli_common import catalog_dir as _catalog_dir_fn
    from bathos.index import catalog_readable
    from bathos.migrate import migrate_catalog
    from bathos.schema import CURRENT_SCHEMA_VERSION

    cat_dir = _catalog_dir_fn()
    print(f"Current schema version: {CURRENT_SCHEMA_VERSION}")

    result = migrate_catalog(cat_dir, dry_run=True)
    print(f"Cool-tier fragments: {result.scanned} scanned, {result.migrated} need migration.")
    if result.corrupt:
        print(
            f"  WARNING: {len(result.corrupt)} corrupt/unreadable fragment(s) skipped "
            f"(run 'bth repair --tier cool' to quarantine them).",
            file=sys.stderr,
        )

    if catalog_readable(cat_dir):
        from bathos.index import connect_read

        con = connect_read(cat_dir, read_only=True)
        try:
            rows = con.execute(
                "SELECT warm_version, migrated_at FROM _schema_migrations "
                "ORDER BY migrated_at DESC LIMIT 1"
            ).fetchall()
            if rows:
                print(f"Warm DB version: {rows[0][0]} (last migration: {rows[0][1]})")
            else:
                print("Warm DB: no migration history found.")
        except Exception:
            print("Warm DB: no migration history found.")
        finally:
            con.close()
    else:
        print("Warm DB: not yet created (run bth compact).")


@app.command(name="capability-probe")
def capability_probe_cmd(
    catalog_dir: str = "",
    require_parity_ring: Annotated[
        int | None, cyclopts.Parameter(name="--require-parity-ring")
    ] = None,
    require_capabilities: Annotated[str, cyclopts.Parameter(name="--require-capabilities")] = "",
    require_commit: Annotated[str, cyclopts.Parameter(name="--require-commit")] = "",
    json_output: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Probe bathos runtime identity, parity capabilities, and optional catalog readiness (#6928).

    When any ``--require-*`` flag is passed, checks ``bathos.runtime_info.get_bathos_identity()``
    directly without importing ``bathos.index`` or opening ``bathos.db``.
    """
    from bathos.capability import check_capability_requirements

    has_requirements = (
        require_parity_ring is not None
        or bool(require_capabilities.strip())
        or bool(require_commit.strip())
    )
    if has_requirements:
        payload = check_capability_requirements(
            require_parity_ring=require_parity_ring,
            require_capabilities=require_capabilities,
            require_commit=require_commit,
        )
        if json_output:
            print(json.dumps(payload, indent=2))
        elif payload["ok"]:
            print(
                f"capability-probe ok: version={payload['bathos_version']} "
                f"commit={payload['bathos_commit'] or 'none'} "
                f"parity_ring={payload['parity_ring']}"
            )
        else:
            print(f"Error [{payload['error_code']}]: {payload['error']}", file=sys.stderr)
            if payload.get("resolution_hint"):
                print(f"  hint: {payload['resolution_hint']}", file=sys.stderr)
        if not payload["ok"]:
            raise SystemExit(1)
        return

    from bathos.mcp import capability_probe_tool

    payload = capability_probe_tool(catalog_dir=catalog_dir)
    warnings = list(payload.get("warnings") or [])
    payload["warnings"] = warnings
    if json_output:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"bathos_version={payload['bathos_version']} "
            f"bathos_commit={payload['bathos_commit'] or 'none'} "
            f"parity_ring={payload['parity_ring']} "
            f"seed_live={payload['seed_live']} "
            f"stats_battery_live={payload['stats_battery_live']}"
        )
        if warnings:
            for warning in warnings:
                print(f"WARNING: {warning}")


# ---------------------------------------------------------------------------
# Step-Back Reviews CLI (spec 261027 Section 7.1)
# ---------------------------------------------------------------------------

stepback_app = cyclopts.App(name="stepback", help="Step-back review and escalation subsystem.")
app.command(stepback_app)


def _stepback_cli_paths(catalog_dir: str, workspace_root: str) -> tuple[Path | None, Path | None]:
    """Normalise the optional ``--catalog-dir`` / ``--workspace-root`` strings to Paths."""
    cat_p = Path(catalog_dir) if catalog_dir else None
    ws_p = Path(workspace_root) if workspace_root else None
    return cat_p, ws_p


def _parse_stepback_str_map(raw: str, what: str) -> dict[str, str] | None:
    """Parse ``--rationales``: a JSON object, a path to a JSON file, or ``dim=text;dim=text``."""
    if not raw:
        return None
    text = raw
    try:
        if len(raw) < 260 and Path(raw).is_file():
            text = Path(raw).read_text(encoding="utf-8")
    except OSError:
        pass
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
        out: dict[str, str] = {}
        for pair in text.split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k.strip():
                    out[k.strip()] = v.strip()
        if out:
            return out
        print(
            f"Error: --{what} must be a JSON object, a JSON file path, or 'dim=text;dim=text'",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    if not isinstance(parsed, dict):
        print(f"Error: --{what} must be a JSON object mapping dimension -> text", file=sys.stderr)
        raise SystemExit(1)
    return {str(k): str(v) for k, v in parsed.items()}


@stepback_app.command(name="status")
def stepback_status_cmd(
    campaign_id: str,
    *,
    catalog_dir: str = "",
    workspace_root: str = "",
    verbose: bool = False,
    json_output: bool = False,
) -> None:
    """Query current step-back review and escalation status for a campaign."""
    from bathos.stepback.engine import get_stepback_status

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        res = get_stepback_status(
            campaign_id, catalog_dir=cat_p, verbose=verbose, workspace_root=ws_p
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    level_names = {0: "Nominal", 1: "Warning", 2: "Hold", 3: "Human Chair Escalation"}
    lvl = res["escalation_level"]
    lvl_name = level_names.get(lvl, f"Level {lvl}")
    print(f"Step-Back Status: Campaign '{res['campaign_id']}'")
    print(f"  Escalation Level: {lvl} ({lvl_name})")
    print(f"  Hold Active:      {res['hold_active']}")
    print(
        f"  Active Triggers:  {', '.join(res['active_triggers']) if res['active_triggers'] else 'none'}"
    )
    print(f"  Review Count:     {res['review_count']}")
    if res["latest_recommendation"]:
        print(f"  Latest Verdict:   {res['latest_recommendation']}")


def _print_stepback_trigger_result(campaign_id: str, res: dict[str, object], *, title: str) -> None:
    print(f"{title}: Campaign '{campaign_id}'")
    print(f"  Fired:           {res['fired']}")
    raw_triggers = res.get("active_triggers")
    triggers = [str(t) for t in raw_triggers] if isinstance(raw_triggers, (list, tuple)) else []
    print(f"  Active Triggers: {', '.join(triggers) if triggers else 'none'}")


@stepback_app.command(name="run")
def stepback_run_cmd(
    campaign_id: str,
    *,
    catalog_dir: str = "",
    workspace_root: str = "",
    window: int = 5,
    dry_run: bool = False,
    mode: str = "auto",
    reviewer_id: str = "",
    json_output: bool = False,
) -> None:
    """Evaluate triggers and dispatch a reviewer (mints a server-side dispatch ticket)."""
    from bathos.stepback.engine import dispatch_stepback_run

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        res = dispatch_stepback_run(
            campaign_id,
            mode=mode,
            reviewer_id=reviewer_id or None,
            window=window,
            dry_run=dry_run,
            workspace_root=ws_p,
            catalog_dir=cat_p,
            json_format=json_output,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    _print_stepback_trigger_result(campaign_id, res, title="Event Trigger Evaluation")
    if res.get("dispatch_ticket_id"):
        print(
            f"  Dispatch Ticket: {res['dispatch_ticket_id']} (dispatched_at={res.get('dispatched_at')})"
        )


@stepback_app.command(name="trigger")
def stepback_trigger_cmd(
    campaign_id: str,
    *,
    catalog_dir: str = "",
    workspace_root: str = "",
    window: int = 5,
    dry_run: bool = False,
    json_output: bool = False,
) -> None:
    """Evaluate event triggers for a campaign without dispatching a reviewer."""
    from bathos.stepback.engine import run_stepback_triggers

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        res = run_stepback_triggers(
            campaign_id,
            catalog_dir=cat_p,
            window=window,
            dry_run=dry_run,
            workspace_root=ws_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    _print_stepback_trigger_result(campaign_id, res, title="Event Trigger Evaluation")


@stepback_app.command(name="record")
def stepback_record_cmd(
    campaign_id: str,
    *,
    path_kind: str = "rubric",
    rubric_id: str = "",
    scores: str = "",
    mode: str = "",
    narrative: str = "",
    evidence: str = "",
    recommendation: str = "",
    reviewer_id: str = "",
    reviewer_kind: str = "human",
    rationales: str = "",
    dispatch_ticket_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: bool = False,
) -> None:
    """Record a completed step-back review."""
    from bathos.stepback.engine import record_stepback_review

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)

    # Parse scores
    scores_dict: dict[str, int] | None = None
    if scores:
        scores_text = scores
        try:
            if len(scores) < 260 and Path(scores).is_file():
                scores_text = Path(scores).read_text(encoding="utf-8")
        except OSError:
            pass
        try:
            scores_dict = json.loads(scores_text)
        except Exception:
            scores_dict = {}
            for pair in scores_text.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    scores_dict[k.strip()] = int(v.strip())

    # Parse narrative
    narrative_dict: dict[str, str] | None = None
    if narrative:
        narrative_text = narrative
        try:
            if len(narrative) < 260 and Path(narrative).is_file():
                narrative_text = Path(narrative).read_text(encoding="utf-8")
        except OSError:
            pass
        try:
            narrative_dict = json.loads(narrative_text)
        except Exception:
            narrative_dict = {"narrative": narrative_text}

    # Parse evidence
    evidence_list: list[str] = []
    if evidence:
        evidence_list = [e.strip() for e in evidence.split(",") if e.strip()]

    rationales_dict = _parse_stepback_str_map(rationales, "rationales")

    try:
        res = record_stepback_review(
            campaign_id,
            path_kind=path_kind,
            rubric_id=rubric_id or None,
            scores=scores_dict,
            mode=mode or None,
            narrative=narrative_dict,
            evidence=evidence_list,
            reviewer_id=reviewer_id or None,
            reviewer_kind=reviewer_kind,
            recommendation=recommendation or None,
            rationales=rationales_dict,
            dispatch_ticket_id=dispatch_ticket_id or None,
            catalog_dir=cat_p,
            workspace_root=ws_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    print(
        f"Recorded step-back review {res['review_id']}: recommendation={res['recommendation']}, "
        f"escalation_level={res['escalation_level']}"
    )


@stepback_app.command(name="review")
def stepback_review_cmd(
    campaign_id: str,
    *,
    path_kind: str = "rubric",
    rubric_id: str = "",
    scores: str = "",
    mode: str = "",
    narrative: str = "",
    evidence: str = "",
    recommendation: str = "",
    reviewer_id: str = "",
    reviewer_kind: str = "human",
    rationales: str = "",
    dispatch_ticket_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: bool = False,
) -> None:
    """Record a completed step-back review (alias for 'record')."""
    stepback_record_cmd(
        campaign_id,
        path_kind=path_kind,
        rubric_id=rubric_id,
        scores=scores,
        mode=mode,
        narrative=narrative,
        evidence=evidence,
        recommendation=recommendation,
        reviewer_id=reviewer_id,
        reviewer_kind=reviewer_kind,
        rationales=rationales,
        dispatch_ticket_id=dispatch_ticket_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        json_output=json_output,
    )


@stepback_app.command(name="escalate")
def stepback_escalate_cmd(
    campaign_id: str,
    target_level: int,
    *,
    reason: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: bool = False,
) -> None:
    """Escalate a campaign to a specified level (1, 2, or 3)."""
    from bathos.stepback.engine import escalate_stepback

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        res = escalate_stepback(
            campaign_id,
            target_level=target_level,
            reason=reason or f"Escalated via CLI to Level {target_level}",
            catalog_dir=cat_p,
            workspace_root=ws_p,
            opened_by_kind="human",
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    print(
        f"Escalated campaign '{campaign_id}' to Level {res['current_level']} "
        f"(escalation_id: {res['escalation_id']})"
    )


@stepback_app.command(name="show")
def stepback_show_cmd(
    review_id: str = "",
    *,
    campaign: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    format: str = "json",
    json_output: bool = False,
) -> None:
    """Show details of a step-back review or reviews in a campaign."""
    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    rev_id = review_id or None
    camp_id = campaign or None

    if format == "brief":
        target_camp = camp_id or rev_id
        if not target_camp:
            print("Error: Campaign ID required for --format brief", file=sys.stderr)
            raise SystemExit(1)
        from bathos.stepback.brief import render_advisor_brief

        try:
            brief_md = render_advisor_brief(target_camp, catalog_dir=cat_p, workspace_root=ws_p)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            raise SystemExit(1) from None
        if json_output:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "campaign_id": target_camp,
                        "brief_markdown": brief_md,
                        "format": "brief",
                    },
                    indent=2,
                    default=str,
                )
            )
        else:
            print(brief_md)
        return

    from bathos.stepback.engine import show_stepback

    try:
        res = show_stepback(
            campaign_id=camp_id,
            review_id=rev_id,
            catalog_dir=cat_p,
            workspace_root=ws_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    print(json.dumps(res, indent=2, default=str))


@stepback_app.command(name="list")
def stepback_list_cmd(
    *,
    status: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: Annotated[bool, cyclopts.Parameter(name=("--json", "--json-output"))] = False,
) -> None:
    """List step-back reviews and escalations across all campaigns in the catalog."""
    from bathos.stepback.engine import list_stepback

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        res = list_stepback(
            campaign_id=campaign_id or None,
            status=status or None,
            catalog_dir=cat_p,
            workspace_root=ws_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    escalations = res["escalations"]
    reviews = res["reviews"]
    if not escalations and not reviews:
        print("No step-back reviews or escalations found.")
        return

    if escalations:
        print(f"Step-Back Escalations ({len(escalations)}):")
        for esc in escalations:
            cid = str(esc.get("campaign_id", ""))[:8]
            print(
                f"  {esc['escalation_id']}  campaign={cid}  level={esc['level']}  "
                f"status={esc['status']}  opened_at={esc.get('opened_at', '')}  "
                f"reason={esc.get('trigger_reason', '')}"
            )
    if reviews:
        print(f"Step-Back Reviews ({len(reviews)}):")
        for rev in reviews:
            cid = str(rev.get("campaign_id", ""))[:8]
            print(
                f"  {rev['review_id']}  campaign={cid}  level={rev['escalation_level']}  "
                f"rec={rev['recommendation']}  reviewer={rev.get('reviewer_id', '')}  "
                f"created_at={rev.get('created_at', '')}"
            )


@stepback_app.command(name="brief")
def stepback_brief_cmd(
    campaign_id: str,
    *,
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: bool = False,
) -> None:
    """Render an 8-section Markdown brief for advisor/committee review."""
    from bathos.stepback.brief import format_project_status_entry, render_advisor_brief

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        brief_md = render_advisor_brief(campaign_id, catalog_dir=cat_p, workspace_root=ws_p)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        status_entry = format_project_status_entry(
            campaign_id, catalog_dir=cat_p, include_nominal=True, workspace_root=ws_p
        )
        advisor_entry = format_project_status_entry(
            campaign_id, catalog_dir=cat_p, include_nominal=False, workspace_root=ws_p
        )
        payload = {
            "ok": True,
            "campaign_id": campaign_id,
            "brief": brief_md,
            "brief_markdown": brief_md,
            "project_status_entry": status_entry,
            "advisor_status_entry": advisor_entry,
        }
        print(json.dumps(payload, indent=2))
        return

    print(brief_md)


@stepback_app.command(name="snooze")
def stepback_snooze_cmd(
    campaign_id: str,
    *,
    trigger: str = "",
    runs: int = 5,
    epoch_hours: float = 24.0,
    rationale: str = "",
    reviewer_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: bool = False,
) -> None:
    """Snooze/acknowledge a step-back event trigger for a bounded run and epoch window."""
    if not trigger:
        print("Error: --trigger <name> is required", file=sys.stderr)
        raise SystemExit(1)
    if not rationale:
        print("Error: --rationale <reason> is required", file=sys.stderr)
        raise SystemExit(1)

    from bathos.stepback.engine import snooze_stepback_trigger

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    try:
        res = snooze_stepback_trigger(
            campaign_id,
            trigger_name=trigger,
            runs_window=runs,
            epoch_hours=epoch_hours,
            rationale=rationale,
            reviewer_id=reviewer_id or None,
            catalog_dir=cat_p,
            workspace_root=ws_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    print(
        f"Snoozed trigger '{trigger}' for campaign '{campaign_id}' until "
        f"run count {res['snooze_until_runs']} or {res['snooze_until_epoch']}."
    )


@stepback_app.command(name="resolve")
def stepback_resolve_cmd(
    campaign_id: str = "",
    *,
    escalation_id: str = "",
    deescalate_to: int = 0,
    note: str = "",
    pivot: bool = False,
    as_human_chair: bool = False,
    chair_token: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    json_output: bool = False,
) -> None:
    """Resolve or de-escalate an active campaign escalation.

    Level 3 resolution requires interactive TTY or valid chair token (~/.bth/chair_token).
    Autonomous agent environments are strictly forbidden from overriding Level 3.
    ``--pivot`` anchors the pivot at the campaign's latest member run.
    """
    from bathos.stepback.engine import resolve_stepback

    cat_p, ws_p = _stepback_cli_paths(catalog_dir, workspace_root)
    camp_id = campaign_id or None
    esc_id = escalation_id or None

    try:
        res = resolve_stepback(
            campaign_id=camp_id,
            escalation_id=esc_id,
            deescalate_to=deescalate_to,
            note=note,
            pivot=pivot,
            as_human_chair=as_human_chair,
            chair_token=chair_token or None,
            interactive_tty=sys.stdin.isatty(),
            catalog_dir=cat_p,
            workspace_root=ws_p,
            strict_agent_refusal=False,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2, default=str))
        return

    print(
        f"Resolved escalation {res['escalation_id']}: status={res['status']}, "
        f"deescalated_to={res['deescalated_to']}"
    )


# ---------------------------------------------------------------------------
# Charter CLI (spec 261104, slice 1)
# ---------------------------------------------------------------------------

charter_app = cyclopts.App(name="charter", help="Project charter and confirmation subsystem.")
app.command(charter_app)


@charter_app.command(name="draft")
def charter_draft_cmd(
    *,
    project_root: str = "",
) -> None:
    """Generate a proposal draft at .bth/charter.draft.toml."""
    from bathos.charter import draft
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    try:
        draft_path = draft(root)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    print(f"Draft written to {draft_path}")
    print("Note: A draft has no standing until it is copied to .bth/charter.toml and confirmed.")


@charter_app.command(name="confirm")
def charter_confirm_cmd(
    *,
    project_root: str = "",
    amend_mandate: bool = False,
    chair_token: str | None = None,
    catalog_dir: str = "",
) -> None:
    """Confirm the project charter in .bth/charter.toml (human-chair only)."""
    from bathos.charter import confirm
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    cat_p = Path(catalog_dir) if catalog_dir else None
    try:
        res = confirm(
            root,
            amend_mandate=amend_mandate,
            chair_token=chair_token or None,
            interactive_tty=sys.stdin.isatty(),
            catalog_dir=cat_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    print(f"Charter confirmed: sha256={res['charter_sha256'][:16]} (auth_mode={res['auth_mode']})")


@charter_app.command(name="status")
def charter_status_cmd(
    *,
    project_root: str = "",
    catalog_dir: str = "",
    json_output: bool = False,
) -> None:
    """Query current confirmation status for the project charter."""
    from bathos.charter import status
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    cat_p = Path(catalog_dir) if catalog_dir else None
    try:
        res = status(root, catalog_dir=cat_p)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    if json_output:
        print(json.dumps(res, indent=2))
        return

    print("Charter Status:")
    print(f"  State:                 {res['state']}")
    print(f"  Current SHA256:        {res['current_sha256']}")
    print(f"  Last Confirmed SHA256: {res['last_confirmed_sha256'] or 'none'}")
    if res.get("confirmed_at"):
        print(f"  Confirmed At:          {res['confirmed_at']}")


@charter_app.command(name="pivot")
def charter_pivot_cmd(
    *,
    reason: str,
    reaffirm: tuple[str, ...] = (),
    retire: tuple[str, ...] = (),
    cheapest_next_test: str,
    project_root: str = "",
    catalog_dir: str = "",
) -> None:
    """Execute purpose ledger pivot, reaffirming or retiring all live purposes."""
    from bathos.charter import pivot
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    cat_p = Path(catalog_dir) if catalog_dir else None

    dispositions: dict[str, Literal["reaffirm", "retire"]] = {}
    retired_reasons: dict[str, str] = {}

    for r_item in reaffirm:
        for p in r_item.split(","):
            if p.strip():
                dispositions[p.strip()] = "reaffirm"

    for item in retire:
        if "=" in item:
            pid, ret_reason = item.split("=", 1)
        elif ":" in item:
            pid, ret_reason = item.split(":", 1)
        else:
            pid = item
            ret_reason = ""
        pid = pid.strip()
        dispositions[pid] = "retire"
        retired_reasons[pid] = ret_reason.strip()

    try:
        res = pivot(
            root,
            reason=reason,
            dispositions=dispositions,
            retired_reasons=retired_reasons,
            cheapest_next_test=cheapest_next_test,
            catalog_dir=cat_p,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None

    print(
        f"Pivot recorded: charter updated and unconfirmed (sha256={res['charter_sha256_after'][:16]})"
    )


# ---------------------------------------------------------------------------
# Bearings CLI (spec 261104, slice 2)
# ---------------------------------------------------------------------------

bearings_app = cyclopts.App(
    name="bearings", help="Blind packet, reading record and charter comparison."
)
app.command(bearings_app)


@bearings_app.command(name="packet")
def bearings_packet_cmd(
    *,
    out: str,
    since: str,
    until: str,
    ref: str = "HEAD",
    project: str = "",
    charter_file: tuple[str, ...] = (),
    backlog_titles: str = "",
    reachable_only: bool = False,
    max_bytes: int = 600000,
    project_root: str = "",
    catalog_dir: str = "",
) -> None:
    """Build the deterministic blind packet for a reader into an empty --out directory.

    A packet over --max-bytes is cut by moving --since later until it fits (0 turns the budget off).
    """
    from bathos.bearings.packet import build_packet_within_budget
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    try:
        res = build_packet_within_budget(
            root,
            out=Path(out),
            since=since,
            until=until,
            max_bytes=max_bytes,
            ref=ref,
            project=project or None,
            charter_file=list(charter_file) or None,
            backlog_titles=backlog_titles or None,
            reachable_only=reachable_only,
            catalog_dir=Path(catalog_dir) if catalog_dir else None,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(res, indent=2))


@bearings_app.command(name="record")
def bearings_record_cmd(
    *,
    reading: str,
    packet: str,
    project_root: str = "",
    catalog_dir: str = "",
) -> None:
    """Record a blind reader's cited reading against the packet it was written from."""
    from bathos.bearings.reading import record_reading
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    try:
        res = record_reading(
            root,
            reading_file=Path(reading),
            packet_dir=Path(packet),
            catalog_dir=Path(catalog_dir) if catalog_dir else None,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(res, indent=2))


@bearings_app.command(name="compare")
def bearings_compare_cmd(
    *,
    reading_id: str,
    mapping: str,
    project_root: str = "",
    catalog_dir: str = "",
    shadow_packet_dir: str = "",
    shadow_arm: str = "readers",
    mapper_version: str = "",
) -> None:
    """Compare a recorded reading with the confirmed charter using a different agent's mapping.

    With --shadow-packet-dir (owner side only: it reads the purpose labels), also record the comparison as a raw
    Bearings shadow verdict (spec 261104 T7). Inert unless a shadow log is configured (BTH_SHADOW_LOG_DIR); never
    changes the comparison."""
    from bathos.bearings.reading import compare_reading
    from bathos.workspace import resolve_workspace

    root = Path(project_root) if project_root else resolve_workspace().fs_root
    cat = Path(catalog_dir) if catalog_dir else None
    try:
        res = compare_reading(
            root,
            reading_id=reading_id,
            mapping_file=Path(mapping),
            catalog_dir=cat,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(res, indent=2))
    if shadow_packet_dir:
        _emit_shadow_comparison(
            root, cat, reading_id, res, Path(shadow_packet_dir), shadow_arm, mapper_version
        )


def _emit_shadow_comparison(
    root: Path,
    cat: Path | None,
    reading_id: str,
    comparison: dict,
    packet_dir: Path,
    arm: str,
    mapper_version: str,
) -> None:
    from bathos.bearings import shadow as bs
    from bathos.bearings.reading import _existing_reading
    from bathos.charter import _resolve_catalog_dir, _resolve_project_slug

    if not mapper_version:
        print(
            "shadow: --mapper-version is required to record a shadow verdict; none recorded",
            file=sys.stderr,
        )
        return
    try:
        pipe = bs.ensure_shadow_pipeline(start=root, catalog_dir=cat)
        if not pipe["active"]:
            print(
                f"shadow: no shadow log configured ({pipe['source']}); none recorded",
                file=sys.stderr,
            )
            return
        charter = bs._confirmed_charter(root, cat)
        if charter is None:
            print("shadow: charter not confirmed; none recorded", file=sys.stderr)
            return
        slug = _resolve_project_slug(root)
        reading = _existing_reading(_resolve_catalog_dir(cat), slug, reading_id)
        if reading is None:
            print(f"shadow: reading {reading_id} not found; none recorded", file=sys.stderr)
            return
        payload = bs.comparison_payload(
            root,
            packet_dir,
            reading,
            comparison,
            charter[1],
            charter_sha256=charter[0],
            project=slug,
        )
        ok = bs.emit_comparison(payload, arm=arm, mapper_version=mapper_version)
        print(f"shadow: raw verdict {'recorded' if ok else 'not recorded'}", file=sys.stderr)
    except Exception as e:  # shadow must never change the live result
        print(f"shadow: not recorded ({type(e).__name__}: {e})", file=sys.stderr)


@bearings_app.command(name="shadow-check")
def bearings_shadow_check_cmd(
    *,
    records_dir: str = "",
    mode_state_dir: str = "",
    out_dir: str = "",
    project: str = "",
    catalog_dir: str = "",
) -> None:
    """Score the Bearings shadow log against its pre-registered promotion gates (read-only; never promotes).

    Expands raw verdicts and at-work labels into the six gate features, then runs cisternal's gate check on each.
    The mode-state directory defaults to bathos's own .praxia/mode_state (where the Bearings gates are registered)."""
    import tempfile

    from bathos.bearings import shadow as bs

    msd = (
        Path(mode_state_dir)
        if mode_state_dir
        else Path(__file__).resolve().parents[2] / ".praxia" / "mode_state"
    )
    if not (msd / f"{bs.GATE_FEATURES[0]}.toml").is_file():
        print(
            f"Error: no Bearings mode-state files in {msd}; pass --mode-state-dir", file=sys.stderr
        )
        raise SystemExit(3)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            res = bs.shadow_check(
                records_dir=Path(records_dir) if records_dir else None,
                mode_state_dir=msd,
                out_dir=Path(out_dir) if out_dir else Path(tmp),
                project=project or None,
                catalog_dir=Path(catalog_dir) if catalog_dir else None,
            )
    except bs.ShadowConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(3) from None
    print(json.dumps(res, indent=2, default=str))


app.command(judgement_app)
app.command(cleanroom_app)
app.command(registry_app)


def _emit_parity_cli_error(exc: Exception, *, json_out: bool) -> None:
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        AuditUsageError,
        BathosErrorCode,
        ParityBackendVersionMismatchError,
    )

    exit_code = 2 if isinstance(exc, AuditUsageError) else 1
    if json_out:
        payload: dict[str, object] = {"ok": False, "error": str(exc)}
        instance_code = getattr(exc, "error_code", None)
        if isinstance(instance_code, str) and instance_code:
            payload["error_code"] = instance_code
        else:
            code = EXCEPTION_TO_CODE.get(type(exc).__name__)
            if code is not None:
                payload["error_code"] = code.value
        if isinstance(exc, ParityBackendVersionMismatchError):
            payload["error_code"] = BathosErrorCode.PARITY_BACKEND_VERSION_MISMATCH.value
            payload["recorded_backend"] = exc.recorded_backend
            payload["local_backend"] = exc.local_backend
            payload["semantic_match"] = exc.semantic_match
        print(json.dumps(payload))
    else:
        print(f"Error: {exc}", file=sys.stderr)
    raise SystemExit(exit_code) from None


def _resolve_parity_record_for_cli(
    record: str,
    *,
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    project_root: str = "",
    json_out: bool = False,
    stdout_is_json: bool = False,
):
    from bathos.parity.record_config import resolve_record_options

    resolved = resolve_record_options(
        record or None,
        parity_store=parity_store or None,
        catalog_dir=catalog_dir or None,
        decl_path=decl_path or None,
        project_root=project_root or None,
    )
    if resolved.from_config and not json_out:
        stream = sys.stderr if stdout_is_json else sys.stdout
        print(resolved.format_summary(), file=stream)
    return resolved


@parity_app.command(name="where")
def parity_where_cmd(
    path: str = "",
    *,
    record: str = "",
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Print the resolved parity-store path and which configuration layer decided."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.store import ParityStoreConfigError, resolve_parity_store, resolve_start_dir

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            project_root=path,
            json_out=json_out,
        )
        eff_path = path or (resolved.project_root or "")
        res = resolve_parity_store(
            explicit=resolved.store,
            start_dir=resolve_start_dir(eff_path) if eff_path else None,
            allow_in_repo=allow_in_repo_store,
        )
    except (ParityRecordConfigError, ParityStoreConfigError, ParityStoreError) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
        return

    print(f"store: {res.path if res.path is not None else 'off'}")
    print(f"layer: {res.source}")
    print("trace:")
    print(res.format_trace())


@parity_app.command(name="sync")
def parity_sync_cmd(
    remote: str = "",
    *,
    record: str = "",
    parity_store: str = "",
    remote_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    dry_run: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Sync out-of-repo parity store with a remote (push declarations/ledger/judgements, pull evidence+blobs)."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.store import (
        ParityBundleIntegrityError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
    )
    from bathos.parity.sync import sync_parity_store

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            json_out=json_out,
        )
        res = sync_parity_store(
            remote,
            parity_store=resolved.store,
            remote_store=remote_store or None,
            allow_in_repo=allow_in_repo_store,
            dry_run=dry_run,
        )
    except (
        ParityRecordConfigError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ParityBundleIntegrityError,
        ValueError,
        RuntimeError,
        OSError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    else:
        mode_tag = " (dry-run)" if res.dry_run else ""
        pushed = ", ".join(res.pushed_dirs) if res.pushed_dirs else "none"
        print(
            f"parity sync{mode_tag}: {res.remote} ({res.host}:{res.remote_store}) <-> {res.local_store}\n"
            f"  pushed: {pushed}\n"
            f"  pulled evidence: {res.pulled_evidence}, blobs pulled: {len(res.pulled_blobs)}, "
            f"missing blobs: {len(res.missing_blobs)}, files transferred: {res.transferred_files}"
        )
        for chain, ahead in res.remote_ahead.items():
            noun, verb = ("entry", "is") if ahead == 1 else ("entries", "are")
            print(
                f"Warning: {ahead} {chain} {noun} on {res.remote} {verb} not in the local store. "
                "bth does not pull ledger entries, and appending here would make the copies diverge: "
                f"append on {res.remote} only.",
                file=sys.stderr,
            )
    if not res.ok:
        if not json_out:
            print(
                f"Error: missing required CAS blob(s) after sync: {', '.join(res.missing_required_blobs)}",
                file=sys.stderr,
            )
        raise SystemExit(1)


@parity_app.command(name="capture-ref-env")
def parity_capture_ref_env_cmd(
    *,
    python: str,
    record: str = "",
    parity_store: str = "",
    cwd: str = "",
    require_complete: bool = False,
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Probe a reference Python interpreter and store its ``env_blob/1`` in the parity store."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.env_capture_ref import (
        ReferenceEnvCaptureError,
        capture_reference_env_blob,
    )
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        resolve_parity_store,
        resolve_start_dir,
    )

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            project_root=cwd,
            json_out=json_out,
        )
        eff_cwd = (
            Path(cwd or resolved.project_root) if (cwd or resolved.project_root) else Path.cwd()
        )
        res = resolve_parity_store(
            explicit=resolved.store,
            start_dir=resolve_start_dir(str(eff_cwd)),
            allow_in_repo=allow_in_repo_store,
        )
        if res.path is None:
            raise ParityStoreUnavailableError(res)
        sha = capture_reference_env_blob(
            python_executable=python,
            store=res.path,
            cwd=eff_cwd,
            require_complete=require_complete,
        )
    except (
        ReferenceEnvCaptureError,
        ParityRecordConfigError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if json_out:
        print(json.dumps({"ok": True, "ref_env_blob_sha256": sha, "store": str(res.path)}))
        return
    print(sha)


@parity_app.command(name="lint-store")
def parity_lint_store_cmd(source_root: str = "") -> None:
    """Check that parity-record library code contains no hard-coded default store path."""
    from bathos.parity.store import lint_no_default_store_path

    root = Path(source_root) if source_root else Path(__file__).resolve().parent / "parity"
    violations = lint_no_default_store_path(root)
    if violations:
        for v in violations:
            print(f"ERROR: {v}", file=sys.stderr)
        raise SystemExit(1)
    print(f"OK: no hard-coded parity-store default path in {root}")


@parity_app.command(name="lint-guidance")
def parity_lint_guidance_cmd(
    paths: Annotated[tuple[str, ...], cyclopts.Parameter(name="--path")] = (),
    *,
    repo_root: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Check parity guidance docs for use-to-metric pairings outside labelled Example blocks (WP34)."""
    from bathos.parity.guidance_lint import lint_guidance_files

    root = Path(repo_root) if repo_root else Path.cwd()
    try:
        result = lint_guidance_files(paths or None, repo_root=root)
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    elif result.ok:
        print(f"OK: {len(result.files_checked)} parity guidance file(s) clean")
    else:
        for v in result.violations:
            print(
                f"ERROR: {v.path}:{v.line} [{v.kind}] {v.message}: {v.snippet}",
                file=sys.stderr,
            )

    if not result.ok:
        raise SystemExit(1)


@parity_app.command(name="validate")
def parity_validate_cmd(
    declaration_path: str = "",
    *,
    record: str = "",
    draft: bool = False,
    check_clamping: Annotated[bool, cyclopts.Parameter(name="--check-clamping")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Validate a ``*.parity.bth.toml`` declaration against WP03a schema/G01/G02 rules."""
    from bathos.errors import ParityRecordConfigError
    from bathos.parity.declare import ParityDeclareError, load_parsed_declaration
    from bathos.parity.refusal_probe import check_declaration_parameter_clamping
    from bathos.parity.schema import detect_placeholders, validate_declaration
    from bathos.workspace import resolve_workspace

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            decl_path=declaration_path,
            json_out=json_out,
        )
        if not resolved.declaration:
            raise ParityRecordConfigError(
                "declaration_path or --record <id> (with [parity.records.<id>].declaration) is required"
            )
        eff_decl = resolved.declaration
        _raw, data = load_parsed_declaration(Path(eff_decl))
    except (ParityRecordConfigError, ParityDeclareError) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    issues = validate_declaration(data, allow_draft=draft)
    if check_clamping:
        decl_resolved = Path(eff_decl).resolve()
        ws = resolve_workspace(decl_resolved.parent)
        repo_root = ws.fs_root if ws.fs_root.is_dir() else decl_resolved.parent
        issues.extend(check_declaration_parameter_clamping(data, repo_root=repo_root))
    placeholders = detect_placeholders(data) if draft else []

    if json_out:
        payload: dict[str, object] = {
            "ok": len(issues) == 0,
            "issues": [{"path": i.path, "code": i.code, "message": i.message} for i in issues],
        }
        if draft:
            payload["draft"] = True
            payload["placeholders"] = [
                {"path": p.path, "code": p.code, "message": p.message} for p in placeholders
            ]
        print(json.dumps(payload, indent=2))
    if draft and placeholders:
        for placeholder in placeholders:
            print(f"WARNING (draft): {placeholder}", file=sys.stderr)
    if issues:
        if not json_out:
            for issue in issues:
                print(f"ERROR: {issue}", file=sys.stderr)
            if not draft and any(i.code == "G01_PLACEHOLDER" for i in issues):
                print(
                    "Hint: pass --draft to validate a draft declaration containing placeholders "
                    "(bth parity declare and bth parity amend still refuse placeholders).",
                    file=sys.stderr,
                )
        raise SystemExit(1)
    if not json_out:
        if draft:
            print(f"OK (draft): {eff_decl} structurally valid ({len(placeholders)} placeholder(s))")
        else:
            print(f"OK: {eff_decl} valid")


@parity_app.command(name="declare")
def parity_declare_cmd(
    declaration_path: str = "",
    *,
    record: str = "",
    parity_store: str = "",
    verifier_toml: str = "",
    require_verifier_toml: bool = False,
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
    dialogue: Annotated[bool, cyclopts.Parameter(name="--dialogue")] = False,
    skip_dialogue: Annotated[bool, cyclopts.Parameter(name="--skip-dialogue")] = False,
) -> None:
    """Validate a declaration and store its content-addressed blob + HEAD commit."""
    from bathos.errors import (
        BathosErrorCode,
        ParityDialogueError,
        ParityRecordConfigError,
        ParityStoreError,
    )
    from bathos.parity.declare import (
        ParityDeclareError,
        declare_parity_record,
        load_parsed_declaration,
    )
    from bathos.parity.dialogue import run_parity_dialogue, skip_dialogue_allowed
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            decl_path=declaration_path,
            json_out=json_out,
        )
        if not resolved.declaration:
            raise ParityRecordConfigError(
                "declaration_path or --record <id> (with [parity.records.<id>].declaration) is required"
            )
        if dialogue and skip_dialogue:
            raise ParityRecordConfigError("pass only one of --dialogue or --skip-dialogue")
        if skip_dialogue:
            _raw, data = load_parsed_declaration(Path(resolved.declaration))
            store_path = Path(resolved.store) if resolved.store else None
            allowed, reason, code = skip_dialogue_allowed(data, parity_store=store_path)
            if not allowed:
                try:
                    err_code = BathosErrorCode(code) if code else BathosErrorCode.DOCUMENT_INVALID
                except ValueError:
                    err_code = BathosErrorCode.DOCUMENT_INVALID
                raise ParityDialogueError(reason, code=err_code)
        if dialogue:
            with allow_in_repo_parity_store(allow_in_repo_store):
                dlg = run_parity_dialogue(
                    resolved.declaration,
                    record_id=record,
                    declare=True,
                    parity_store=resolved.store or None,
                    non_interactive=not sys.stdin.isatty(),
                    owner_confirmed=False,
                    owner_name=os.environ.get("BTH_OWNER_NAME", ""),
                )
            if not dlg.ok:
                if json_out:
                    print(json.dumps(dlg.as_envelope(), indent=2, sort_keys=True))
                else:
                    print(f"Error: {dlg.error}", file=sys.stderr)
                raise SystemExit(1)
            res_payload = dlg.declare_result or {}
            if json_out:
                print(json.dumps({**dlg.as_envelope(), **res_payload}, indent=2, sort_keys=True))
            else:
                print(
                    f"declared {res_payload.get('record_id', dlg.record_id)}: "
                    f"sha256={str(res_payload.get('declaration_sha256', ''))[:12]} "
                    f"head={str(res_payload.get('head_commit', ''))[:12]}"
                )
                if res_payload.get("head_commit_note"):
                    print(res_payload["head_commit_note"])
            return
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = declare_parity_record(
                resolved.declaration,
                parity_store=resolved.store,
                verifier_toml=verifier_toml or None,
                require_verifier_toml=require_verifier_toml,
            )
    except (
        ParityRecordConfigError,
        ParityDeclareError,
        ParityLedgerError,
        ParityValidationError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ParityDialogueError,
        ValueError,
        OSError,  # flock or os.link failing on the store's filesystem
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    payload = {
        "record_id": res.record_id,
        "declaration_sha256": res.declaration_sha256,
        "head_commit": res.head_commit,
        "current_head_commit": res.current_head_commit,
        "head_commit_recorded": res.head_commit_recorded,
        "blob_path": str(res.blob_path),
        "is_first_declaration": res.is_first_declaration,
        "first_declaration_sha256": res.first_declaration_sha256,
        "verifier_toml_verified": res.verifier_toml_verified,
        "sessions_registered": res.sessions_registered,
        "sessions_bound": res.sessions_bound,
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"declared {res.record_id}: sha256={res.declaration_sha256[:12]} "
            f"head={res.head_commit[:12]} blob={res.blob_path}"
        )
        if res.head_commit_note:
            print(res.head_commit_note)
        print(
            f"implementer sessions: registered={str(res.sessions_registered).lower()} "
            f"bound={str(res.sessions_bound).lower()}"
        )


@parity_app.command(name="dialogue")
def parity_dialogue_cmd(
    declaration_path: str = "",
    *,
    record: str = "",
    tier: str = "auto",
    answers: str = "",
    draft: bool = False,
    non_interactive: Annotated[bool, cyclopts.Parameter(name="--non-interactive")] = False,
    declare: bool = False,
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Run the declare-time HiTL dialogue (F0/F1/F2) for a parity declaration."""
    from bathos.errors import ParityDialogueError, ParityRecordConfigError
    from bathos.parity.dialogue import run_parity_dialogue

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            decl_path=declaration_path,
            json_out=json_out,
        )
        decl = resolved.declaration or declaration_path
        if not decl:
            raise ParityRecordConfigError(
                "declaration_path or --record <id> (with [parity.records.<id>].declaration) is required"
            )
        result = run_parity_dialogue(
            decl,
            record_id=record,
            tier=tier,
            answers_path=answers or None,
            draft=draft,
            non_interactive=non_interactive or not sys.stdin.isatty(),
            declare=declare,
            parity_store=resolved.store or parity_store or None,
            owner_confirmed=False,
            owner_name=os.environ.get("BTH_OWNER_NAME", ""),
        )
    except (ParityRecordConfigError, ParityDialogueError) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(result.as_envelope(), indent=2, sort_keys=True))
    elif result.ok:
        print(
            f"dialogue {result.tier} {result.record_id}: "
            f"{'draft ' if result.draft else ''}"
            f"{'declared' if result.declared else 'authored'} {result.declaration_path}"
        )
        for warning in result.warnings:
            print(f"WARNING: {warning}", file=sys.stderr)
    else:
        print(f"Error [{result.error_code}]: {result.error}", file=sys.stderr)
        raise SystemExit(1)
    if not result.ok:
        raise SystemExit(1)


@parity_app.command(name="scaffold")
def parity_scaffold_cmd(
    record_id: str,
    *,
    out: str = "",
    impl_name: str = "my-tool",
) -> None:
    """Generate a starter ``*.parity.bth.toml`` declaration template."""
    from bathos.parity.schema import _RECORD_ID_RE, render_declaration_scaffold

    if not _RECORD_ID_RE.match(record_id):
        print(
            f"Error: invalid record_id {record_id!r} (must match ^[a-z0-9][a-z0-9._-]{{2,80}}$)",
            file=sys.stderr,
        )
        raise SystemExit(1)

    text = render_declaration_scaffold(record_id, impl_name=impl_name)
    if out:
        try:
            Path(out).write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"Error: failed to write {out}: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
        print(f"wrote {out}")
    else:
        print(text, end="")


def _with_headline(result: dict | None, control: str = "") -> dict | None:
    """*result* as printed: it gains ``headline`` when something is missing beside a pass.

    *control* is the text for a control record, which the result itself does not record.
    """
    from bathos.parity.base_gaps import shown_with_base_gaps
    from bathos.parity.headline import headline_qualifier, record_headline

    if result is None:
        return result
    view = shown_with_base_gaps(result)
    if not headline_qualifier(view) and not control:
        return result
    return {**result, "headline": record_headline(view) + control}


def _cells_not_passed_lines(result: dict) -> list[str]:
    """One line for each cell that did not pass and has no line of its own (RUN NOT FOUND)."""
    from bathos.parity.headline import cell_problem_text

    lines: list[str] = []
    for cell in result.get("cells") or ():
        verdict = str(cell.get("verdict") or "")
        if verdict == "pass" or cell.get("reason"):
            continue
        why = cell_problem_text(cell)
        tail = f" — {why}" if why else ""
        lines.append(f"NOT PASSED [{str(cell.get('cell_id'))[:12]}]: {verdict}{tail}")
    return lines


@parity_app.command(name="grade")
def parity_grade_cmd(
    declaration_path: str = "",
    *,
    record: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    mode_state_dir: str = "",
    out: str = "",
    as_of: str = "",
    verify: bool = False,
    reexecute: bool = False,
    no_track: bool = False,
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Grade a parity record declaration against stored ``cell_evidence.v1`` (WP05d)."""
    from bathos.errors import ParityRecordConfigError, ParityReexecuteError, ParityStoreError
    from bathos.parity.badge import format_kind_set
    from bathos.parity.base_gaps import shown_with_base_gaps
    from bathos.parity.declare import ParityDeclareError, load_parsed_declaration
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.graded_by import graded_line
    from bathos.parity.grader import (
        ParityGradeError,
        ParityVerifyError,
        find_stale_declaration_pooled_runs,
        grade_parity_record,
    )
    from bathos.parity.headline import (
        control_suffix,
        headline_qualifier,
        qualify,
        record_headline,
    )
    from bathos.parity.judgement import LOOSER_SAME_AGENT_RULES
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.portable import not_checked_lines
    from bathos.parity.record_config import same_agent_rule_warnings
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.sealed_dump import SealedDumpError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )
    from bathos.parity.supersede import uncounted_supersessions
    from bathos.parity.superseded_note import superseded_line

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=declaration_path,
            json_out=json_out,
        )
        if not resolved.declaration:
            raise ParityRecordConfigError(
                "declaration_path or --record <id> (with [parity.records.<id>].declaration) is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = grade_parity_record(
                resolved.declaration,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                mode_state_dir=mode_state_dir or None,
                as_of=as_of or None,
                output_path=out or None,
                verify=verify,
                reexecute=reexecute,
                track_run=not no_track,
            )
            control = control_suffix(
                load_parsed_declaration(Path(resolved.declaration))[1].get("parity")
            )
            unchecked = (
                not_checked_lines(
                    res.result_path, parity_store=resolved.store, start_dir=resolved.declaration
                )
                if verify
                else []
            )
    except (
        ParityRecordConfigError,
        ParityDeclareError,
        ParityLedgerError,
        ParityGradeError,
        ParityReexecuteError,
        ParityValidationError,
        ParityVerifyError,
        CellEvidenceError,
        GateLadderConfigError,
        SealedDumpError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ValueError,
        OSError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    # On stderr, so that --json stays clean.
    for reason in res.result.get("order_unknown") or ():
        print(f"WARNING: {reason}", file=sys.stderr)
    from bathos.parity.grader import implementation_commit_notes

    for note in implementation_commit_notes(res.result or {}):
        print(note, file=sys.stderr)

    if verify and json_out:
        # The stored result, not the replayed one: the replay carries the verifier's numpy and store.
        # Under --reexecute, emit the re-executed result payload with updated evidence levels/verdicts.
        result_obj = res.result if reexecute else res.stored_result
        verify_payload = {
            "verified": bool(res.verified),
            "result_verified": bool(res.verified),
            "environment_note": res.environment_note,
            "environment_differs": res.environment_differs,
            "result_path": str(res.result_path),
            "result": _with_headline(result_obj, control),
        }
        if reexecute:
            verify_payload["reexecuted"] = True
        if unchecked:
            verify_payload["not_checked"] = unchecked
        if res.registration_note:
            verify_payload["registration_note"] = res.registration_note
        print(json.dumps(verify_payload, indent=2, sort_keys=True))
    elif json_out:
        print(json.dumps(_with_headline(res.result, control), indent=2, sort_keys=True))
    elif verify:
        if res.environment_note:
            print(res.environment_note)
        view = shown_with_base_gaps(res.result, parity_store)
        if headline_qualifier(view) or control:
            print(record_headline(view) + control)
        if reexecute and not res.verified:
            print(f"REEXECUTION MISMATCH: {res.result_path}")
            print("result_verified: false")
        else:
            print(f"VERIFIED: {res.result_path}")
            print("result_verified: true")
        from bathos.parity.not_established import not_established_note

        if note := not_established_note(
            res.stored_result or res.result, result_path=res.result_path
        ):
            print(note)
        print(graded_line(res.stored_result or res.result))
        if line := superseded_line(
            res.stored_result or res.result,
            parity_store=resolved.store,
            catalog_dir=resolved.catalog or None,
            decl_path=resolved.declaration,
        ):
            print(line)
        _print_not_checked(unchecked)
        for note in res.input_notes:
            print(f"INPUTS: {note}")
        if res.registration_note:
            print(f"NOT THE REGISTERED RESULT: {res.registration_note}")
    else:
        clauses = res.result.get("clauses", [])
        clause_parts: list[str] = []
        missing = headline_qualifier(res.result)
        for cl in clauses:
            ktxt = format_kind_set(
                cl["kinds"],
                fallback_from=cl.get("fallback_from"),
                incompat_class=cl.get("incompatibility_class"),
            )
            clause_parts.append(
                f"{qualify(cl['axes']['result']['value'], missing)} {ktxt} "
                f"{cl['passing']}/{cl['required']}"
            )
        is_prov = (not clauses) or any(
            cl.get("axes", {}).get("assurance", {}).get("value") == "PROVISIONAL" for cl in clauses
        )
        prov_prefix = "PROVISIONAL · " if is_prov else ""
        summary = "; ".join(clause_parts) if clause_parts else "NO RESULT 0/0"
        from bathos.parity.not_run import coverage_not_run_total

        not_run_total = coverage_not_run_total(res.result)
        if not_run_total > 0:
            summary += f" · partial ({not_run_total} not run)"
        summary += control
        print(f"graded {res.record_id}: {prov_prefix}{summary} -> {res.result_path}")
        print(graded_line(res.result))
        if res.gate_stage_folder:
            print(f"GATE STAGES: read from {res.gate_stage_folder}, not the shipped defaults")
        for note in res.input_notes:
            print(f"INPUTS: {note}")
        rule = str(res.result.get("grade_inputs", {}).get("same_agent_rule") or "")
        if rule in LOOSER_SAME_AGENT_RULES:
            print(f"WARNING: same_agent_rule={rule!r} is looser than the default 'session'.")
        for note in same_agent_rule_warnings(Path(resolved.declaration).parent):
            print(f"WARNING: {note}", file=sys.stderr)
        for p in res.result.get("negative_control_problems") or ():
            label = f"{p['use_id']} / {p['nc_id']}" if p.get("nc_id") else p["use_id"]
            print(f"NEGATIVE CONTROL NOT COUNTED [{label}]: {p['detail']}")
        from bathos.parity.raised_calls import shown_detail

        for p in res.result.get("raised_calls") or ():
            print(f"CALLS THAT RAISED [{p['cell_id'][:12]}]: {shown_detail(p['detail'])}")
        for cell in res.result.get("cells") or ():
            if cell.get("reason"):
                print(f"RUN NOT FOUND [{cell['cell_id'][:12]}]: {cell['reason']}")
            if gone := cell.get("superseded_runs_not_found"):
                print(
                    f"SUPERSEDED, run not found [{cell['cell_id'][:12]}]: {', '.join(gone)}. "
                    "Nobody can show when it took place, so this record does not read "
                    "prospective; a new record version (new record_id) clears it."
                )
        import tomllib

        from bathos.parity.headline import undetermined_commit_note

        revision = (res.result.get("grade_inputs") or {}).get("implementation_revision") or {}
        if revision.get("status") == "undetermined":
            try:
                parity_sec = tomllib.loads(Path(resolved.declaration).read_text("utf-8"))["parity"]
                declared = str(parity_sec.get("instrumentation") or "instrumented")
            except (OSError, ValueError, KeyError, AttributeError):
                declared = ""
            if declared:
                print(undetermined_commit_note(declared))
        for line in _cells_not_passed_lines(res.result):
            print(line)
        if not verify and (
            line := superseded_line(
                res.result,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog or None,
                decl_path=resolved.declaration,
            )
        ):
            print(line)
        for line in uncounted_supersessions(
            res.result, resolved.catalog or None, resolved.store or None
        ):
            print(line)
        establish = res.result.get("what_this_run_can_and_cannot_establish") or {}
        for line in establish.get("cannot_establish") or ():
            print(f"Cannot establish: {line}")
        from bathos.parity.pathdisplay import display_path
        from bathos.parity.rerun_advice import rerun_note

        for line in rerun_note(res.result, display_path(str(resolved.declaration))):
            print(line)
        for c in res.result.get("cells") or ():
            if "stored_mask_not_applied" in (c.get("flags") or ()):
                print(f"STORED MASK [{c['cell_id'][:12]}]: {c['metric_values']['reason']}")
        for sp in find_stale_declaration_pooled_runs(res.result):
            print(
                f"WARNING: pooled run {sp['run_id']} cites declaration "
                f"{sp['declaration_blob_sha256'][:12]} != current "
                f"{sp['current_declaration_sha256'][:12]} "
                f"(cells: {', '.join(sp['cell_ids'])}); "
                f"run `bth parity supersede --record {res.record_id}` to review."
            )


@parity_app.command(name="regrade")
def parity_regrade_cmd(
    record: str = "",
    *,
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    mode_state_dir: str = "",
    project_root: str = "",
    previous_report: str = "",
    accept_changes: bool = False,
    reason: str = "",
    as_of: str = "",
    no_track: bool = False,
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Grade to a new versioned result, build report, diff against previous report, and audit (#4120)."""
    from bathos.errors import (
        ParityRecordConfigError,
        ParityRegradeError,
        ParityStoreError,
    )
    from bathos.parity.badge import BadgeValidationError, ReportLintError
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.grader import ParityGradeError, ParityVerifyError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.record_audit import AuditUsageError, ParityRecordAuditError
    from bathos.parity.regrade import regrade_parity_record
    from bathos.parity.report import ParityReportVerifyError
    from bathos.parity.report_diff import ParityReportDiffError
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = regrade_parity_record(
                record=record,
                decl_path=decl_path or None,
                parity_store=parity_store or None,
                catalog_dir=catalog_dir or None,
                mode_state_dir=mode_state_dir or None,
                previous_report=previous_report or None,
                accept_changes=accept_changes,
                reason=reason,
                as_of=as_of or None,
                track_run=not no_track,
                project_root=project_root or None,
            )
    except (
        ParityRegradeError,
        ParityRecordConfigError,
        ParityDeclareError,
        ParityLedgerError,
        ParityGradeError,
        ParityVerifyError,
        ParityValidationError,
        ParityReportVerifyError,
        ParityReportDiffError,
        ParityRecordAuditError,
        AuditUsageError,
        CellEvidenceError,
        GateLadderConfigError,
        BadgeValidationError,
        ReportLintError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        FileNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    else:
        if res.resolved_options.from_config or record.strip():
            print(res.resolved_options.format_summary())
        print(res.format_summary())
        for note in res.notes:
            print(note)
        for sp in res.stale_declaration_pooled_runs:
            print(
                f"WARNING: pooled run {sp['run_id']} cites declaration "
                f"{sp['declaration_blob_sha256'][:12]} != current "
                f"{sp['current_declaration_sha256'][:12]} "
                f"(cells: {', '.join(sp['cell_ids'])}); "
                f"run `bth parity supersede --record {res.record_id}` to review."
            )


@parity_app.command(name="supersede")
def parity_supersede_cmd(
    record: str = "",
    *,
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    apply: bool = False,
    from_run: Annotated[list[str] | None, cyclopts.Parameter(name="--from-run")] = None,
    to_run: str = "",
    reason: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """List a record's evidence runs, propose run->run supersession edges, and record edges (#4124)."""
    from bathos.campaign_edges import CycleRejectedError
    from bathos.errors import (
        ParityRecordConfigError,
        ParityStoreError,
        ParitySupersedeError,
        SupersededTargetNotFoundError,
    )
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )
    from bathos.parity.supersede import supersede_parity_runs

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            rep = supersede_parity_runs(
                record=record,
                decl_path=decl_path or None,
                parity_store=parity_store or None,
                catalog_dir=catalog_dir or None,
                project_root=project_root or None,
                apply=apply,
                from_runs=tuple(from_run or ()),
                to_run=to_run,
                reason=reason,
            )
    except (
        ParitySupersedeError,
        ParityRecordConfigError,
        ParityDeclareError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        CycleRejectedError,
        SupersededTargetNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(rep.to_dict(), indent=2, sort_keys=True))
        return

    if rep.resolved_options.from_config or record.strip():
        print(rep.resolved_options.format_summary())
    cur_sha_disp = rep.current_declaration_sha256[:12] if rep.current_declaration_sha256 else "none"
    print(
        f"parity supersede {rep.record_id}: current_decl={cur_sha_disp}, mode={rep.mode}, "
        f"runs={len(rep.evidence_runs)}"
    )
    for row in rep.evidence_runs:
        dsha = str(row.get("declaration_sha256") or "none")[:12]
        csha = str(row.get("code_sha") or "unknown")[:12]
        trig = f" triggers={','.join(row['triggers'])}" if row.get("triggers") else ""
        print(
            f"  - {row['run_id']}: decl={dsha} code={csha} status={row['status']} "
            f"pooling={row['current_pooling']}{trig}"
        )
    if rep.proposed_edges:
        print(f"proposed edges ({len(rep.proposed_edges)}):")
        for pe in rep.proposed_edges:
            print(
                f"  - {pe['entity_id']} -> {pe['superseded_by_id']} "
                f"(cells={','.join(pe['cell_ids'])}; triggers={','.join(pe['triggers'])})"
            )
    else:
        print("proposed edges: none")
    if rep.unpaired_candidates:
        print(f"unpaired candidates ({len(rep.unpaired_candidates)}):")
        for uc in rep.unpaired_candidates:
            print(
                f"  - {uc['run_id']} (triggers={','.join(uc['triggers'])}; no strictly later healthy run)"
            )
    if rep.recorded_edges:
        print(f"recorded edges ({len(rep.recorded_edges)}):")
        for re_edge in rep.recorded_edges:
            print(
                f"  - {re_edge['entity_id']} -> {re_edge['superseded_by_id']} "
                f"(id={re_edge['id']}, reason={re_edge['reason']!r})"
            )
    for note in rep.warnings:
        print(f"WARNING: {note}")


def _print_not_checked(lines: list[str]) -> None:
    """What an imported record left unchecked, worded and prefixed as ``parity import`` does."""
    for line in lines:
        print(f"unrepeatable: {line}")


@parity_app.command(name="register")
def parity_register_cmd(
    declaration_path: str = "",
    *,
    record: str = "",
    result_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    campaign_id: str = "",
    grade_run_id: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Validate, verify (``grade --verify``), and durably anchor a parity record (WP04)."""
    from bathos.errors import (
        ParityAnchorShaMismatchError,
        ParityBackendVersionMismatchError,
        ParityRecordConfigError,
        ParityRegisterError,
        ParityStoreError,
        ParityVerifyError,
    )
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.grader import ParityGradeError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.portable import not_checked_lines
    from bathos.parity.register import register_parity_record
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.sealed_dump import SealedDumpError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )
    from bathos.parity.superseded_note import superseded_line

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=declaration_path,
            json_out=json_out,
        )
        if not resolved.declaration:
            raise ParityRecordConfigError(
                "declaration_path or --record <id> (with [parity.records.<id>].declaration) is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = register_parity_record(
                resolved.declaration,
                result_path=result_path or None,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                campaign_id=campaign_id or None,
                grade_run_id=grade_run_id or None,
            )
            unchecked = not_checked_lines(
                res.result_path, parity_store=resolved.store, start_dir=res.decl_path
            )
    except (
        ParityRecordConfigError,
        ParityRegisterError,
        ParityAnchorShaMismatchError,
        ParityDeclareError,
        ParityLedgerError,
        ParityGradeError,
        ParityValidationError,
        ParityVerifyError,
        ParityBackendVersionMismatchError,
        CellEvidenceError,
        SealedDumpError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ValueError,
        OSError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    superseded = ""
    with contextlib.suppress(OSError, ValueError):
        superseded = superseded_line(
            json.loads(Path(res.result_path).read_bytes()),
            parity_store=resolved.store,
            catalog_dir=resolved.catalog or None,
            decl_path=res.decl_path,
        )
    payload = {
        "ok": True,
        "record_id": res.record_id,
        "declaration_sha256": res.declaration_sha256,
        "result_sha256": res.result_sha256,
        "decl_path": str(res.decl_path),
        "result_path": str(res.result_path),
        "grade_run_id": res.grade_run_id,
        "anchor_kind": res.anchor.kind,
        "ledger_entry_id": res.registered_ledger_entry_id
        or (res.ledger_entry.entry_id if res.ledger_entry is not None else None),
        "result_file_ledger_entry_id": None,
        "registration_note": (
            "Result JSON retains ledger_entry_id=null to preserve result_sha256 and "
            "`bth parity grade --verify` replay invariants; query via `bth parity where-registered`."
        ),
        "environment_differences": list(res.environment_differences),
        **({"inputs_note": res.inputs_note} if res.inputs_note else {}),
        "headline": res.headline,
        **({"not_established": res.not_established} if res.not_established else {}),
        "graded_by": res.graded_by,
        "claim_note": res.claim_note,
        **({"superseded_note": superseded} if superseded else {}),
        **({"not_checked": unchecked} if unchecked else {}),
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        env_note = (
            f" (environment differs: {', '.join(res.environment_differences)})"
            if res.environment_differences
            else ""
        )
        run_note = f" grade_run={res.grade_run_id}" if res.grade_run_id else ""
        ledger_note = f" ledger={payload['ledger_entry_id']}" if payload["ledger_entry_id"] else ""
        print(
            f"registered {res.record_id}: decl={res.declaration_sha256[:12]} "
            f"result={res.result_sha256[:12]}{ledger_note}{run_note}{env_note}"
        )
        print(f"headline: {res.headline}{f' {res.counts}' if res.counts else ''}")
        if res.not_established:
            print(res.not_established)
        print(res.graded_by)
        if superseded:
            print(superseded)
        if res.claim_note:
            print(res.claim_note)
        _print_not_checked(unchecked)
        if res.inputs_note:
            print(f"INPUTS: {res.inputs_note}")
        print(
            "note: result JSON keeps ledger_entry_id=null to preserve result_sha256 / --verify; "
            "run `bth parity where-registered <result>` to inspect registration.",
            file=sys.stderr,
        )


@parity_app.command(name="where-registered")
def parity_where_registered_cmd(
    path: str = "",
    *,
    record: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Look up registration state (ledger, anchor, store metadata) for a parity result or declaration (#4157)."""
    from bathos.errors import ParityRecordConfigError, ParityRegisterError, ParityStoreError
    from bathos.parity.register import where_registered
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=path if path and not path.strip().lower().endswith(".json") else "",
            project_root=str(Path(path).resolve().parent) if path else "",
            json_out=json_out,
        )
        target: str | None = path or (resolved.declaration or None)
        if not target and not record:
            raise ParityRecordConfigError(
                "path (result JSON or declaration TOML) or --record <id> is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            info = where_registered(
                target,
                record_id=record or None,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
            )
    except (
        ParityRecordConfigError,
        ParityRegisterError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ValueError,
        OSError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(info, indent=2, sort_keys=True))
        return

    status = "REGISTERED" if info["registered"] else "UNREGISTERED"
    ledger = info["ledger_entry_id"] or "none"
    decl_sha = (info["declaration_sha256"] or "")[:12] or "none"
    res_sha = (info["result_sha256"] or "")[:12] or "none"
    print(
        f"{status} {info['record_id']}: decl={decl_sha} result={res_sha} "
        f"ledger={ledger} anchor={info['anchor_registered']}"
    )
    if info["graded_by"]:
        print(info["graded_by"])
    print(f"note: {info['note']}")


@parity_app.command(name="ingest")
def parity_ingest_cmd(
    bundle_path: str,
    *,
    parity_store: str = "",
    start_dir: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Ingest and verify a standalone cisternal-core parity bundle (WP32)."""
    from bathos.parity.ingest import (
        ParityIngestError,
        ParitySchemaDisagreementError,
        ingest_parity_bundle,
    )
    from bathos.parity.judgement import JudgementError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    try:
        res = ingest_parity_bundle(
            bundle_path,
            parity_store=parity_store or None,
            start_dir=start_dir or None,
        )
    except (
        ParitySchemaDisagreementError,
        ParityIngestError,
        JudgementError,
        ParityLedgerError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ValueError,
        OSError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if json_out:
        print(json.dumps({"ok": True, **res}, indent=2, sort_keys=True))
    else:
        ord_label = "self-attested ordering" if res["self_attested_ordering"] else "anchored"
        print(
            f"ingested {res['record_id']}: cells={len(res['ingested_cells'])}, "
            f"judgements={res['judgements_imported']}, ordering={ord_label}"
        )


@parity_app.command(name="amend")
def parity_amend_cmd(
    declaration_path: str = "",
    *,
    record: str = "",
    judgement_id: str = "",
    reason: str = "",
    derived_from_observation: str = "",
    phase: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    judgement_store: str = "",
    out: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Write a new amended declaration version with ``[amendment]`` and ledger entry (WP04).

    Existing evidence runs tied to the prior declaration SHA will grade as
    ``not_run`` / ``ordering_other_version`` under the amended declaration until
    re-run under the new sidecar link or superseded.
    """
    from bathos.errors import ParityAmendError, ParityRecordConfigError, ParityStoreError
    from bathos.parity.amend import amend_parity_record
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.judgement import JudgementError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=declaration_path,
            json_out=json_out,
        )
        if not resolved.declaration:
            raise ParityRecordConfigError(
                "declaration_path or --record <id> (with [parity.records.<id>].declaration) is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = amend_parity_record(
                resolved.declaration,
                judgement_id=judgement_id or None,
                reason=reason or None,
                derived_from_observation=derived_from_observation or None,
                phase=phase or None,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                output_path=out or None,
                judgement_store=judgement_store or None,
            )
    except (
        ParityRecordConfigError,
        ParityAmendError,
        ParityDeclareError,
        ParityLedgerError,
        JudgementError,
        ParityValidationError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        ValueError,
        OSError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    payload = {
        "ok": True,
        "record_id": res.record_id,
        "declaration_sha256": res.declaration_sha256,
        "previous_declaration_sha256": res.previous_declaration_sha256,
        "supersedes": res.supersedes,
        "head_commit": res.head_commit,
        "decl_path": str(res.decl_path),
        "blob_path": str(res.blob_path),
        "ledger_entry_id": res.ledger_entry.entry_id,
        "ledger_supersedes": res.ledger_entry.supersedes,
        "results_seen": res.results_seen,
        "judgement_id": res.judgement_id,
        "reason": res.reason,
        "derived_from_observation": res.derived_from_observation,
        "phase": res.phase,
        "prior_evidence_run_count": len(res.prior_evidence_run_ids),
        "prior_evidence_run_ids": list(res.prior_evidence_run_ids),
        "prior_evidence_effect": (
            "not_run / ordering_other_version" if res.prior_evidence_run_ids else None
        ),
        "warning": res.evidence_warning,
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"amended {res.record_id}: sha256={res.declaration_sha256[:12]} "
            f"supersedes={res.supersedes} ledger={res.ledger_entry.entry_id}"
        )
        if res.evidence_warning:
            print(res.evidence_warning, file=sys.stderr)


parity_report_app = cyclopts.App(
    name="report", help="Parity report generation and rendering (WP30a)."
)
parity_app.command(parity_report_app)


@parity_report_app.command(name="build")
def parity_report_build_cmd(
    result_path: str = "",
    *,
    record: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    mode_state_dir: str = "",
    out: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Build T2 parity report JSON, T3 bundle manifest, and T0/T1 badges from a result JSON."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.badge import BadgeValidationError, ReportLintError, display_badge
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.graded_by import graded_line, run_by_lines
    from bathos.parity.grader import ParityGradeError, ParityVerifyError
    from bathos.parity.not_established import not_established_note
    from bathos.parity.record_config import discover_record_results
    from bathos.parity.report import ParityReportVerifyError, build_parity_report
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    def _on_verified(note: str | None, _differs: object) -> None:
        if note:
            print(note, file=sys.stderr if json_out else sys.stdout)

    from bathos.parity.portable import not_checked_lines

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=decl_path,
            json_out=json_out,
        )
        eff_res_path = result_path
        if not eff_res_path and resolved.declaration:
            found_res = discover_record_results(Path(resolved.declaration), resolved.record_id)
            if found_res:
                eff_res_path = str(found_res[-1][1])
        if not eff_res_path:
            raise ParityRecordConfigError(
                "result_path or --record <id> (with an existing result JSON) is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            built = build_parity_report(
                eff_res_path,
                decl_path=resolved.declaration,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                mode_state_dir=mode_state_dir or None,
                output_path=out or None,
                on_verified=_on_verified,
            )
            out_p, report = built
            if built.replaced_note:
                print(built.replaced_note, file=sys.stderr if json_out else sys.stdout)
            unchecked = not_checked_lines(
                eff_res_path, parity_store=resolved.store, start_dir=resolved.declaration
            )
    except (
        ParityRecordConfigError,
        FileNotFoundError,
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        ValueError,
        ParityDeclareError,
        ParityGradeError,
        ParityValidationError,
        ParityVerifyError,
        ParityReportVerifyError,
        CellEvidenceError,
        GateLadderConfigError,
        BadgeValidationError,
        ReportLintError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if json_out:
        # Printed only; the report file holds the report alone.
        shown = {**report, "not_checked": unchecked} if unchecked else report
        print(json.dumps(shown, indent=2, sort_keys=True))
    else:
        for line in display_badge(report):
            print(line)
        print(f"report: {out_p}")
        if note := not_established_note(report, report_path=out_p):
            print(note)
        for line in (graded_line(report), *run_by_lines(report)):
            print(line)
        _print_not_checked(unchecked)


@parity_report_app.command(name="verify")
def parity_report_verify_cmd(
    report_path: str = "",
    *,
    record: str = "",
    result_path: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    mode_state_dir: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Verify full T0 -> T1 -> T2 -> T3 parity report chain and optional result/declaration replay."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.badge import BadgeValidationError
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.grader import ParityGradeError, ParityVerifyError
    from bathos.parity.record_config import discover_record_reports
    from bathos.parity.report import ParityReportVerifyError, verify_parity_report
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=decl_path,
            json_out=json_out,
        )
        eff_report_path = report_path
        if not eff_report_path and resolved.declaration:
            found_reps = discover_record_reports(Path(resolved.declaration), resolved.record_id)
            if found_reps:
                eff_report_path = str(found_reps[-1][1])
        if not eff_report_path:
            raise ParityRecordConfigError(
                "report_path or --record <id> (with an existing report JSON) is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            info = verify_parity_report(
                eff_report_path,
                result_path=result_path or None,
                decl_path=resolved.declaration,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                mode_state_dir=mode_state_dir or None,
            )
    except (
        ParityRecordConfigError,
        FileNotFoundError,
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        ValueError,
        ParityDeclareError,
        ParityGradeError,
        ParityValidationError,
        ParityVerifyError,
        ParityReportVerifyError,
        CellEvidenceError,
        GateLadderConfigError,
        BadgeValidationError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if not info.get("result_verified"):
        _emit_parity_cli_error(
            ParityReportVerifyError(
                "Report verification did not complete result/declaration replay"
            ),
            json_out=json_out,
        )

    unchecked = info.get("not_checked", [])
    if json_out:
        print(json.dumps(info, indent=2, sort_keys=True))
    else:
        if info.get("environment_note"):
            print(info["environment_note"])
        withheld_part = (
            f", withheld={info['withheld_members']}" if info.get("withheld_members") else ""
        )
        print(
            f"VERIFIED: {info['report_path']} "
            f"(bundle={info['bundle_sha256'][:12]}, present={info['present_members']}, "
            f"absent={info['absent_members']}{withheld_part}, result_verified={info['result_verified']})"
        )
        if info.get("not_established"):
            print(info["not_established"])
        if info.get("audit_note"):
            print(info["audit_note"])
        if info.get("skipped_cells"):
            print(f"skipped array replay for withheld cell(s): {', '.join(info['skipped_cells'])}")
        _print_not_checked(unchecked)


@parity_report_app.command(name="render")
def parity_report_render_cmd(
    report_path: str = "",
    *,
    record: str = "",
    format: str = "md",
    out: str = "",
) -> None:
    """Render a ``parity_report.v1`` JSON file to Markdown or HTML (reads only JSON)."""
    from bathos.errors import ParityRecordConfigError
    from bathos.parity.badge import ReportLintError
    from bathos.parity.record_config import discover_record_reports
    from bathos.parity.report import (
        ParityReportVerifyError,
        render_report_html,
        render_report_markdown,
    )

    try:
        resolved = _resolve_parity_record_for_cli(record, json_out=False, stdout_is_json=True)
        eff_report = report_path
        if not eff_report and resolved.declaration:
            found_reps = discover_record_reports(Path(resolved.declaration), resolved.record_id)
            if found_reps:
                eff_report = str(found_reps[-1][1])
        if not eff_report:
            raise ParityRecordConfigError(
                "report_path or --record <id> (with an existing report JSON) is required"
            )
    except ParityRecordConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    rpath = Path(eff_report)
    if not rpath.is_file():
        print(f"Error: report file not found: {rpath}", file=sys.stderr)
        raise SystemExit(1)
    fmt = format.strip().lower()
    try:
        report = json.loads(rpath.read_text(encoding="utf-8"))
        if fmt in ("md", "markdown"):
            text = render_report_markdown(report)
        elif fmt == "html":
            text = render_report_html(report)
        else:
            print(f"Error: unsupported render format {format!r}; expected md|html", file=sys.stderr)
            raise SystemExit(1)
        if out:
            Path(out).write_text(text, encoding="utf-8")
            print(f"wrote {out}")
        else:
            print(text, end="")
    except (
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        TypeError,
        ValueError,
        ParityReportVerifyError,
        ReportLintError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


@parity_report_app.command(name="show")
def parity_report_show_cmd(
    report_path: str = "",
    *,
    record: str = "",
    decl_path: str = "",
    layer: str = "L1",
    disclosure: str = "",
    section: str = "",
    cell: str = "",
    only_problems: Annotated[bool, cyclopts.Parameter(name="--only-problems")] = False,
    with_links: Annotated[bool, cyclopts.Parameter(name="--with-links")] = True,
    parity_store: str = "",
    include_t3: Annotated[bool, cyclopts.Parameter(name="--include-t3")] = False,
    portable_manifest: str = "",
    verify: Annotated[bool, cyclopts.Parameter(name="--verify")] = False,
    result_path: str = "",
    catalog_dir: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Progressive L0-L3 read of a ``parity_report.v1`` JSON file."""
    from bathos.errors import ParityRecordConfigError
    from bathos.parity.badge import ReportLintError
    from bathos.parity.report import ParityReportVerifyError, show_parity_report

    try:
        payload = show_parity_report(
            report_path,
            record=record,
            decl_path=decl_path,
            layer=disclosure or layer,
            section=section,
            cell_id=cell,
            only_problems=only_problems,
            with_links=with_links,
            include_t3=include_t3,
            portable_manifest=portable_manifest,
            parity_store=parity_store,
            verify=verify,
            result_path=result_path,
            catalog_dir=catalog_dir,
            project_root=str(Path.cwd()),
        )
    except (
        ParityRecordConfigError,
        ParityReportVerifyError,
        ReportLintError,
        FileNotFoundError,
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if json_out:
        out = {k: v for k, v in payload.items() if k != "markdown"}
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
    else:
        print(payload.get("markdown") or "", end="")


@parity_report_app.command(name="diff")
def parity_report_diff_cmd(
    report_a: str = "",
    report_b: str = "",
    *,
    record: str = "",
    decl_path: str = "",
    out: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Compare two ``parity_report.v1`` JSON files and emit cell/verdict/overlay/kind/metric diffs as JSON (WP30b)."""
    from bathos.errors import ParityRecordConfigError
    from bathos.parity.record_config import discover_record_reports
    from bathos.parity.report_diff import ParityReportDiffError, diff_parity_report_files

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            decl_path=decl_path,
            json_out=json_out,
            stdout_is_json=True,
        )
        eff_a = report_a
        eff_b = report_b
        if (not eff_a or not eff_b) and resolved.declaration:
            found_reps = [
                p
                for _, p in discover_record_reports(Path(resolved.declaration), resolved.record_id)
            ]
            if not eff_a and not eff_b:
                if len(found_reps) < 2:
                    raise ParityReportDiffError(
                        f"Need at least two reports for record {resolved.record_id!r} to diff (found {len(found_reps)})"
                    )
                eff_a = str(found_reps[-2])
                eff_b = str(found_reps[-1])
            elif eff_a and not eff_b:
                if not found_reps:
                    raise ParityReportDiffError(
                        f"No report found for record {resolved.record_id!r} to diff against {eff_a}"
                    )
                eff_b = str(found_reps[-1])
        if not eff_a or not eff_b:
            raise ParityReportDiffError(
                "report_a and report_b (or --record <id> with two reports) are required"
            )
        diff = diff_parity_report_files(eff_a, eff_b)
    except (
        ParityRecordConfigError,
        ParityReportDiffError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    rendered = json.dumps(diff, indent=2, sort_keys=True) + "\n"
    if out:
        Path(out).write_text(rendered, encoding="utf-8")
        if not json_out:
            print(f"wrote {out}")
            return
    print(rendered, end="")


@parity_app.command(name="export")
def parity_export_cmd(
    report_path: str = "",
    *,
    record: str = "",
    out: str = "",
    result_path: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    include_weights: bool = False,
    withheld: Annotated[list[str] | None, cyclopts.Parameter(name="--withheld")] = None,
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Export a verified parity record into a deterministic portable PAX ``.tar`` (WP58)."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.badge import BadgeValidationError
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.grader import ParityGradeError, ParityVerifyError
    from bathos.parity.portable import PortableRecordError, export_portable_record
    from bathos.parity.record_config import discover_record_reports
    from bathos.parity.report import ParityReportVerifyError
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    if not out.strip():
        _emit_parity_cli_error(
            ValueError("--out <file> is required for bth parity export"), json_out=json_out
        )

    withheld_map: dict[str, str] = {}
    for raw_item in withheld or ():
        if "=" in raw_item:
            sha_part, reason_part = raw_item.split("=", 1)
        elif ":" in raw_item:
            sha_part, reason_part = raw_item.split(":", 1)
        else:
            _emit_parity_cli_error(
                ValueError(f"--withheld entry must be <sha256>=<reason>, got {raw_item!r}"),
                json_out=json_out,
            )
            return
        withheld_map[sha_part.strip()] = reason_part.strip()

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=decl_path,
            json_out=json_out,
        )
        eff_report = report_path
        if not eff_report and resolved.declaration:
            found_reps = discover_record_reports(Path(resolved.declaration), resolved.record_id)
            if found_reps:
                eff_report = str(found_reps[-1][1])
        if not eff_report:
            raise ParityRecordConfigError(
                "report_path or --record <id> (with an existing report JSON) is required"
            )
        with allow_in_repo_parity_store(allow_in_repo_store):
            info = export_portable_record(
                eff_report,
                out,
                result_path=result_path or None,
                decl_path=resolved.declaration,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                include_weights=include_weights,
                withheld_members=withheld_map or None,
            )
    except (
        ParityRecordConfigError,
        FileNotFoundError,
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        ValueError,
        ParityDeclareError,
        ParityGradeError,
        ParityValidationError,
        ParityVerifyError,
        ParityReportVerifyError,
        PortableRecordError,
        CellEvidenceError,
        BadgeValidationError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if json_out:
        print(json.dumps(info, indent=2, sort_keys=True))
    else:
        print(
            f"exported {info['record_id']} -> {info['out_path']} "
            f"(sha256={info['tar_sha256'][:12]}, members={info['member_count']}, "
            f"withheld={info['withheld_members']}, absent={info['absent_members']}, "
            f"weights_included={info['weights_included']})"
        )
        from bathos.parity.graded_by import graded_line

        try:
            report_obj = json.loads(Path(eff_report).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report_obj = None
        print(graded_line(report_obj))
        _print_not_checked(info.get("not_checked", []))


@parity_app.command(name="import")
def parity_import_cmd(
    tar_path: str,
    *,
    parity_store: str = "",
    out_dir: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Verify and import a portable parity ``.tar`` into ``--parity-store`` and verify clean-shell (WP58).

    Bundles from separately graded projects need one import store each, or one shared grading
    store. A store that imported with bathos 0.24.0 is not repaired by importing again: import
    into a new store.
    """
    from bathos.errors import ParityStoreError
    from bathos.parity.badge import BadgeValidationError
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.grader import ParityGradeError, ParityVerifyError
    from bathos.parity.portable import PortableRecordError, import_portable_record
    from bathos.parity.report import ParityReportVerifyError
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    if not parity_store.strip():
        _emit_parity_cli_error(
            ValueError("--parity-store <dir> is required for bth parity import"),
            json_out=json_out,
        )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            info = import_portable_record(
                tar_path,
                parity_store=parity_store,
                out_dir=out_dir or None,
            )
    except (
        FileNotFoundError,
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        KeyError,
        ValueError,
        ParityDeclareError,
        ParityGradeError,
        ParityValidationError,
        ParityVerifyError,
        ParityReportVerifyError,
        PortableRecordError,
        CellEvidenceError,
        BadgeValidationError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)

    if json_out:
        print(json.dumps(info, indent=2, sort_keys=True))
    else:
        if info.get("environment_note"):
            print(info["environment_note"])
        print(info["t0"])
        print(info["t1"])
        if info.get("not_established"):
            print(info["not_established"])
        print(info["graded_by"])
        for line in info.get("run_by", ()):
            print(line)
        print(info["exported_by"])
        print(info["replay_statement"])
        print(info["store_statement"])
        for chk in info.get("unrepeatable_checks", ()):
            print(f"unrepeatable: {chk}")
        print(
            f"VERIFIED: {info['report_path']} "
            f"(bundle={info['bundle_sha256'][:12]}, present={info['present_members']}, "
            f"withheld={info['withheld_members']}, absent={info['absent_members']}, "
            f"result_verified={info['result_verified']})"
        )


parity_checklist_app = cyclopts.App(
    name="checklist",
    help="Checklist helpers for reference source sets and discrepancies (WP44).",
)
parity_app.command(parity_checklist_app)


@parity_checklist_app.command(name="import")
def parity_checklist_import_cmd(
    checklist_path: str,
    *,
    out: str = "",
    paper_source: str = "paper",
    comparator_source: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Import a §3.14.2 literature checklist JSON/TOML into ``*.discrepancies.bth.toml``."""
    from bathos.parity.discrepancy import DiscrepancyError, import_literature_checklist

    try:
        res = import_literature_checklist(
            Path(checklist_path),
            out_path=out or None,
            paper_source=paper_source,
            comparator_source=comparator_source or None,
        )
    except (DiscrepancyError, FileNotFoundError, OSError, ValueError) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    payload = {
        "ok": True,
        "matched_count": res.matched_count,
        "discrepancies_count": len(res.discrepancies),
        "ours_defects": res.ours_defects,
        "out_path": str(res.out_path) if res.out_path is not None else None,
        "toml_text": res.toml_text,
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"imported {len(res.discrepancies)} discrepancies "
            f"(matched={res.matched_count}, ours_defects={len(res.ours_defects)})"
            + (f" -> {res.out_path}" if res.out_path is not None else "")
        )
        if res.out_path is None and res.toml_text:
            print(res.toml_text, end="")
        for od in res.ours_defects:
            print(f"OURS DEFECT (no comparator): {od.get('element', '')}: {od.get('notice', '')}")


parity_discrepancies_app = cyclopts.App(
    name="discrepancies",
    help="Discrepancy register commands (WP44).",
)
parity_app.command(parity_discrepancies_app)


@parity_discrepancies_app.command(name="register")
def parity_discrepancies_register_cmd(
    discrepancies_path: str,
    *,
    record_id: str,
    decl_path: str = "",
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Register ``*.discrepancies.bth.toml`` entries in the parity ledger and stamp ``created``."""
    from bathos.errors import ParityStoreError
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.discrepancy import DiscrepancyError, register_discrepancies
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = register_discrepancies(
                discrepancies_path,
                record_id=record_id,
                parity_store=parity_store or None,
                decl_path=decl_path or None,
            )
    except (
        DiscrepancyError,
        ParityDeclareError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        FileNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    payload = {
        "ok": True,
        "discrepancies_path": str(res.discrepancies_path),
        "discrepancies_sha256": res.discrepancies_sha256,
        "entries_registered": res.entries_registered,
        "created_by_id": dict(res.created_by_id),
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"registered {res.entries_registered} discrepancies "
            f"(sha256={res.discrepancies_sha256[:12]}) -> {res.discrepancies_path}"
        )


parity_metrics_app = cyclopts.App(
    name="metrics",
    help="Metric-choice ledger queries, verification, and OD16 graduation report (WP15).",
)
parity_app.command(parity_metrics_app)


def _emit_metrics_rows(rows: list[dict[str, object]], *, json_out: bool, label: str) -> None:
    if json_out:
        print(
            json.dumps({"ok": True, "count": len(rows), "entries": rows}, indent=2, sort_keys=True)
        )
    else:
        print(f"{label}: {len(rows)} entry(ies)")
        for row in rows:
            print(
                f"  - {row.get('precedent_id', row.get('entry_id', ''))} "
                f"metric={row.get('metric_id', '')} kind={row.get('parity_kind', '')} "
                f"output={row.get('output_type', '')} tool={row.get('tool', '')}"
            )


@parity_metrics_app.command(name="list")
def parity_metrics_list_cmd(
    *,
    record_id: str = "",
    by_kind: Annotated[str, cyclopts.Parameter(name="--by-kind")] = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """List metric-choice ledger entries (optionally filtered by record, kind, or overturned)."""
    from bathos.errors import ParityStoreError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.metric_ledger import MetricLedgerError, query_metrics_list
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            rows = query_metrics_list(
                parity_store or None,
                record_id=record_id or None,
                kind=by_kind or None,
                overturned=overturned,
                include_seeds=include_seeds,
            )
    except (
        MetricLedgerError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return
    _emit_metrics_rows(rows, json_out=json_out, label="metrics")


@parity_metrics_app.command(name="by-output")
def parity_metrics_by_output_cmd(
    output_type: str,
    *,
    purpose: str = "",
    same_purpose: Annotated[str, cyclopts.Parameter(name="--same-purpose")] = "",
    by_kind: Annotated[str, cyclopts.Parameter(name="--by-kind")] = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Query metric-choice entries by output type and optional purpose."""
    from bathos.errors import ParityStoreError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.metric_ledger import MetricLedgerError, query_metrics_by_output
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            rows = query_metrics_by_output(
                parity_store or None,
                output_type=output_type,
                purpose=purpose or None,
                same_purpose=same_purpose or None,
                kind=by_kind or None,
                overturned=overturned,
                include_seeds=include_seeds,
            )
    except (
        MetricLedgerError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return
    _emit_metrics_rows(rows, json_out=json_out, label=f"metrics(output={output_type})")


@parity_metrics_app.command(name="by-tool")
def parity_metrics_by_tool_cmd(
    tool: str,
    *,
    by_kind: Annotated[str, cyclopts.Parameter(name="--by-kind")] = "",
    overturned: bool = False,
    include_seeds: bool = False,
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Query metric-choice entries by tool / implementation."""
    from bathos.errors import ParityStoreError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.metric_ledger import MetricLedgerError, query_metrics_by_tool
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            rows = query_metrics_by_tool(
                parity_store or None,
                tool=tool,
                kind=by_kind or None,
                overturned=overturned,
                include_seeds=include_seeds,
            )
    except (
        MetricLedgerError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return
    _emit_metrics_rows(rows, json_out=json_out, label=f"metrics(tool={tool})")


@parity_metrics_app.command(name="precedents")
def parity_metrics_precedents_cmd(
    *,
    output_type: str = "",
    purpose: str = "",
    same_purpose: Annotated[str, cyclopts.Parameter(name="--same-purpose")] = "",
    by_kind: Annotated[str, cyclopts.Parameter(name="--by-kind")] = "",
    metric_id: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Query metric precedents (including seed agreement measures and derived entries)."""
    from bathos.errors import ParityStoreError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.metric_ledger import MetricLedgerError, query_metric_precedents
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            rows = query_metric_precedents(
                parity_store or None,
                output_type=output_type or None,
                purpose=purpose or None,
                same_purpose=same_purpose or None,
                kind=by_kind or None,
                metric_id=metric_id or None,
                overturned=overturned,
                include_seeds=include_seeds,
            )
    except (
        MetricLedgerError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return
    _emit_metrics_rows(rows, json_out=json_out, label="precedents")


@parity_metrics_app.command(name="verify")
def parity_metrics_verify_cmd(
    *,
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Verify the metric-choice ledger hash chain and detect orphan entries."""
    from bathos.errors import ParityStoreError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.metric_ledger import MetricLedgerError, verify_metric_ledger
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = verify_metric_ledger(parity_store or None)
    except (
        MetricLedgerError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res, indent=2, sort_keys=True))
    elif res["ok"]:
        print(f"OK: metric ledger clean (entries={res['entries_checked']})")
    else:
        for f in res["findings"]:
            print(f"Error: {f['message']}", file=sys.stderr)
    if not res["ok"]:
        raise SystemExit(1)


@parity_metrics_app.command(name="graduation-report")
def parity_metrics_graduation_report_cmd(
    *,
    parity_store: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Emit OD16 graduation report (proposes only, never writes corpus cards)."""
    from bathos.errors import ParityStoreError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.metric_ledger import MetricLedgerError, build_od16_graduation_report
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = build_od16_graduation_report(parity_store or None)
    except (
        MetricLedgerError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(
            f"OD16 graduation report: {len(res['proposals'])} proposal(s), "
            f"{len(res['rejected'])} rejected, cards_written={res['cards_written']}"
        )


@parity_app.command(name="stale")
def parity_stale_cmd(
    record: str,
    *,
    against: str = "",
    reference_head: Annotated[tuple[str, ...], cyclopts.Parameter(name="--reference-head")] = (),
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    result_path: str = "",
    project_root: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Assess unified per-cell pin staleness for a parity record against target revisions (WP45)."""
    from bathos.errors import ParityRecordConfigError, ParityStaleError, ParityStoreError
    from bathos.parity.pins import assess_record_staleness
    from bathos.parity.record_config import looks_like_path_target
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        cfg_record = "" if looks_like_path_target(record) else record
        resolved = _resolve_parity_record_for_cli(
            cfg_record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=decl_path,
            project_root=project_root,
            json_out=json_out,
        )
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = assess_record_staleness(
                record,
                decl_path=resolved.declaration,
                result_path=result_path or None,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                against_rev=against or None,
                reference_heads=list(reference_head) if reference_head else None,
            )
    except (
        ParityRecordConfigError,
        ParityStaleError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(f"{res['record_id']}: {res['freshness_token']}")
        for sc in res.get("stale_cells", []):
            print(f"  - {sc['cell_id']} ({sc['verdict']}): {', '.join(sc['overlays'])}")


@parity_app.command(name="readiness")
def parity_readiness_cmd(
    record: str,
    *,
    bar: Annotated[Literal["preprint", "submission"], cyclopts.Parameter(name="--bar")],
    write_table: Annotated[str, cyclopts.Parameter(name="--write-table")] = "",
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    result_path: str = "",
    report_path: str = "",
    mode_state_dir: str = "",
    project_root: str = "",
    ci_status: str = "",
    gate_nc_status: Annotated[str, cyclopts.Parameter(name="--gate-nc-status")] = "",
    against: str = "",
    reference_head: Annotated[tuple[str, ...], cyclopts.Parameter(name="--reference-head")] = (),
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Evaluate C1-C11 case-study readiness at --bar preprint|submission (WP50)."""
    from bathos.errors import (
        ParityReadinessError,
        ParityRecordConfigError,
        ParityStaleError,
        ParityStoreError,
    )
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.readiness import evaluate_readiness
    from bathos.parity.record_audit import AuditUsageError
    from bathos.parity.record_config import looks_like_path_target
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        cfg_record = "" if looks_like_path_target(record) else record
        resolved = _resolve_parity_record_for_cli(
            cfg_record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            decl_path=decl_path,
            project_root=project_root,
            json_out=json_out,
        )
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = evaluate_readiness(
                record,
                bar=bar,
                write_table=write_table or None,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
                decl_path=resolved.declaration,
                result_path=result_path or None,
                report_path=report_path or None,
                mode_state_dir=mode_state_dir or None,
                ci_status=ci_status or None,
                gate_nc_status=gate_nc_status or None,
                against_rev=against or None,
                reference_heads=list(reference_head) if reference_head else None,
            )
    except (
        ParityRecordConfigError,
        ParityReadinessError,
        ParityStaleError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        AuditUsageError,
        GateLadderConfigError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res, indent=2, sort_keys=True))
        if not res["ready"]:
            raise SystemExit(1)
        return

    if res["ready"]:
        print(f"READY ({res['bar']}): {res['record_id']} — C1..C11 met")
        if res["labels"]:
            print(f"labels: {', '.join(res['labels'])}")
        if res["waivers"]:
            w_desc = ", ".join(f"{w['entry_id']} ({w['detail']})" for w in res["waivers"])
            print(f"waivers ({len(res['waivers'])}): {w_desc}")
        if res["table_path"]:
            print(f"table: {res['table_path']}")
        return

    unmet = ", ".join(res["unmet_criteria"])
    print(
        f"NOT READY ({res['bar']}): {res['record_id']} — unmet: {unmet}",
        file=sys.stderr,
    )
    for cid in res["unmet_criteria"]:
        print(f"  {cid}: {res['criteria'][cid]['summary']}", file=sys.stderr)
    if res["labels"]:
        print(f"  labels: {', '.join(res['labels'])}", file=sys.stderr)
    if res["waivers"]:
        w_desc = ", ".join(f"{w['entry_id']} ({w['detail']})" for w in res["waivers"])
        print(f"  waivers ({len(res['waivers'])}): {w_desc}", file=sys.stderr)
    raise SystemExit(1)


def _load_cli_json_value(raw: str, *, label: str) -> Any:
    """Load a JSON object/array from a filesystem path or an inline JSON literal."""
    text = str(raw).strip()
    if not text:
        raise ValueError(f"{label} is empty")
    path = Path(text)
    try:
        is_file = path.is_file()
    except OSError:
        is_file = False
    if is_file:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Failed to read {label} from {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be a JSON file path or JSON literal: {exc}") from exc


def _load_cli_npz_arrays(path_str: str, *, label: str) -> dict[str, Any]:
    import zipfile

    from bathos.parity.npy_stdlib import decode_npz

    path = Path(path_str)
    if not path.is_file():
        raise FileNotFoundError(f"{label} not found: {path}")
    try:
        decoded = decode_npz(path.read_bytes())
    except (OSError, ValueError, zipfile.BadZipFile, EOFError, KeyError) as exc:
        raise ValueError(f"Failed to decode {label} at {path}: {exc}") from exc
    return dict(decoded)


parity_nc_app = cyclopts.App(
    name="nc",
    help="Negative-control evidence commands for G23.",
)
parity_app.command(parity_nc_app)


@parity_nc_app.command(name="record")
def parity_nc_record_cmd(
    record_id: str,
    *,
    use_id: Annotated[str, cyclopts.Parameter(name="--use-id")],
    run_id: Annotated[str, cyclopts.Parameter(name="--run-id")],
    actor: Annotated[str, cyclopts.Parameter(name="--actor")],
    ours_npz: Annotated[str, cyclopts.Parameter(name="--ours-npz")] = "",
    reference_npz: Annotated[str, cyclopts.Parameter(name="--reference-npz")] = "",
    per_input: Annotated[str, cyclopts.Parameter(name="--per-input")] = "",
    compared_calls: Annotated[
        str,
        cyclopts.Parameter(
            name="--compared-calls",
            help="JSON array, or a file of it: cc.records from bathos.parity.compared_call.",
        ),
    ] = "",
    n_crashed: Annotated[int, cyclopts.Parameter(name="--n-crashed")] = 0,
    defect_location: Annotated[
        str, cyclopts.Parameter(name="--defect-location")
    ] = "implementation",
    nc_id: Annotated[str, cyclopts.Parameter(name="--nc-id")] = "",
    nc_run_id: Annotated[str, cyclopts.Parameter(name="--nc-run-id")] = "",
    tested_cell_id: Annotated[tuple[str, ...], cyclopts.Parameter(name="--tested-cell-id")] = (),
    cell_specs: Annotated[str, cyclopts.Parameter(name="--cell-specs")] = "",
    parity_store: str = "",
    project_root: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Record standalone G23 negative-control evidence via ``write_negative_control_evidence``."""
    from collections.abc import Mapping as MappingABC
    from collections.abc import Sequence as SequenceABC

    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.grader_kinds import write_negative_control_evidence
    from bathos.parity.judgement import JudgementError, parse_actor
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
        require_parity_store,
        resolve_start_dir,
    )

    try:
        if not str(record_id).strip():
            raise ValueError("record_id is required")
        if not str(use_id).strip():
            raise ValueError("--use-id is required")
        if not str(run_id).strip():
            raise ValueError("--run-id is required")
        actor_obj = _load_cli_json_value(actor, label="--actor")
        if not isinstance(actor_obj, MappingABC):
            raise ValueError("--actor must be a JSON object")
        try:
            actor_payload = parse_actor(actor_obj).to_dict()
        except JudgementError as exc:
            raise ValueError(f"--actor is invalid: {exc}") from exc

        if not ours_npz and not reference_npz and not per_input:
            raise ValueError(
                "discriminating evidence is required: pass --ours-npz/--reference-npz or --per-input"
            )

        ours_arrays = _load_cli_npz_arrays(ours_npz, label="--ours-npz") if ours_npz else None
        reference_arrays = (
            _load_cli_npz_arrays(reference_npz, label="--reference-npz") if reference_npz else None
        )

        per_input_obj: dict[str, Any] | None = None
        if per_input:
            loaded_pi = _load_cli_json_value(per_input, label="--per-input")
            if not isinstance(loaded_pi, MappingABC):
                raise ValueError("--per-input must be a JSON object")
            per_input_obj = dict(loaded_pi)

        compared_calls_obj: list[dict[str, Any]] = []
        if compared_calls:
            loaded_cc = _load_cli_json_value(compared_calls, label="--compared-calls")
            if not isinstance(loaded_cc, SequenceABC) or isinstance(loaded_cc, (str, bytes)):
                raise ValueError("--compared-calls must be a JSON array")
            for item in loaded_cc:
                if not isinstance(item, MappingABC):
                    raise ValueError("--compared-calls entries must be JSON objects")
                compared_calls_obj.append(dict(item))

        cell_specs_obj: list[dict[str, Any]] | None = None
        if cell_specs:
            loaded_cs = _load_cli_json_value(cell_specs, label="--cell-specs")
            if not isinstance(loaded_cs, SequenceABC) or isinstance(loaded_cs, (str, bytes)):
                raise ValueError("--cell-specs must be a JSON array")
            cell_specs_obj = []
            for item in loaded_cs:
                if not isinstance(item, MappingABC):
                    raise ValueError("--cell-specs entries must be JSON objects")
                cell_specs_obj.append(dict(item))

        resolved = _resolve_parity_record_for_cli(
            record_id,
            parity_store=parity_store,
            project_root=project_root,
            json_out=json_out,
        )
        with allow_in_repo_parity_store(allow_in_repo_store):
            store, _store_res = require_parity_store(
                explicit=resolved.store,
                start_dir=resolve_start_dir(project_root) if project_root else None,
                allow_in_repo=allow_in_repo_store,
            )
            out_path = write_negative_control_evidence(
                store=store,
                record_id=str(record_id).strip(),
                use_id=str(use_id).strip(),
                run_id=str(run_id).strip(),
                actor=actor_payload,
                ours_arrays=ours_arrays,
                reference_arrays=reference_arrays,
                per_input=per_input_obj,
                compared_calls=compared_calls_obj,
                n_crashed=int(n_crashed),
                defect_location=str(defect_location),
                nc_id=nc_id.strip() or None,
                nc_run_id=nc_run_id.strip() or None,
                tested_cell_ids=list(tested_cell_id) if tested_cell_id else None,
                cell_specs=cell_specs_obj,
            )
        if not compared_calls_obj and not any(
            cs.get("compared_calls") for cs in cell_specs_obj or ()
        ):
            print(
                "WARNING: no --compared-calls: this control will not count. A recorded control is "
                "never rewritten, so record it with its calls under a new run.",
                file=sys.stderr,
            )
    except (
        ParityRecordConfigError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        JudgementError,
        FileNotFoundError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    payload = {
        "ok": True,
        "record_id": str(record_id).strip(),
        "use_id": str(use_id).strip(),
        "run_id": str(run_id).strip(),
        "path": str(out_path),
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    print(
        f"recorded negative control {payload['record_id']}/{payload['use_id']}: {payload['path']}"
    )


parity_history_app = cyclopts.App(
    name="history",
    help="Query parity record history and diff historical revisions (WP47).",
)
parity_app.command(parity_history_app)


_HISTORY_SOURCE_TAGS = {
    "imported": " [imported report]",
    "local_result": " [rebuilt from a result; no report file]",
}


def _one_line(value: object) -> str:
    """Text taken from a file, kept on one line."""
    return "".join(c if c.isprintable() else " " for c in str(value))


def _history_tags(rec: dict) -> str:
    """Where a row's report came from, and what is wrong with it."""
    tags = _HISTORY_SOURCE_TAGS.get(str(rec.get("report_source") or ""), "")
    if rec.get("report_stale"):
        tags += " [OUT OF DATE]"
    if rec.get("report_check"):
        tags += f" [{rec['report_check']}]"
    return tags


def _report_unreadable_history(res: dict, *, json_out: bool, record: str = "") -> None:
    """Show each unreadable file that may belong to this request, once, on one stream.

    Text mode prints on stdout with the result. With ``--json`` the lines go to stderr.
    """
    files = res.get("unreadable_files") or []
    other = res.get("unreadable_other_records") or 0
    stream = sys.stderr if json_out else sys.stdout

    def _clean(value: object) -> str:
        return "".join(c if c.isprintable() else " " for c in str(value))

    if res.get("ledger_note"):
        print(f"WARNING: {_clean(res['ledger_note'])}", file=stream)
    if files:
        print(
            f"PARTIAL: {len(files)} unreadable file(s) may belong to "
            f"{record or 'this request'}; this history may be incomplete:",
            file=stream,
        )
        for item in files:
            print(f"  - {_clean(item['path'])}: {_clean(item['reason'])}", file=stream)
    if other:
        print(
            f"note: {other} unreadable file(s) of other records not shown; run "
            "`bth parity history` without --record to list them.",
            file=stream,
        )


@parity_history_app.default
def parity_history_cmd(
    *,
    tool: str = "",
    reference: str = "",
    record: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """List immutable parity record versions in chronological order with badges (WP47)."""
    from bathos.errors import ParityRecordConfigError, ParityStoreError
    from bathos.parity.history import ParityHistoryError, query_parity_history
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.schema import SchemaVersionError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        resolved = _resolve_parity_record_for_cli(
            record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            json_out=json_out,
        )
        with allow_in_repo_parity_store(allow_in_repo_store):
            res = query_parity_history(
                tool=tool,
                reference=reference,
                record_id=record,
                parity_store=resolved.store,
                catalog_dir=resolved.catalog,
            )
    except (
        ParityRecordConfigError,
        ParityHistoryError,
        ParityLedgerError,
        SchemaVersionError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    _report_unreadable_history(res, json_out=json_out, record=record)
    if json_out:
        print(json.dumps(res, indent=2, sort_keys=True))
        return

    print(
        f"parity history: {res['count']} record(s) "
        f"(std {res['standard_version']}, probe {res['probe_contract_version']})"
    )
    for rec in res["records"]:
        badge_t0 = (rec.get("badge") or {}).get("t0") or "(no badge)"
        label_suffix = f" [{rec['schema_label']}]" if rec.get("schema_label") else ""
        ref_rel = f" ref={rec['reference_release']}" if rec.get("reference_release") else ""
        source = _history_tags(rec)
        print(
            f"- {rec['revision']} (tool={rec['tool'] or 'unknown'}{ref_rel})"
            f"{label_suffix}{source}: {_one_line(badge_t0)}"
        )
        if rec["graded_by"]:
            print(f"    {rec['graded_by']}")
        if rec.get("superseded_note"):
            print(f"    {_one_line(rec['superseded_note'])}")
        for line in rec["run_by"]:
            print(f"    {line}")
        versions = rec.get("report_versions") or []
        if len({v["graded_by"] for v in versions} | {rec["graded_by"]}) > 1:
            for v in versions:
                print(f"    report version {v['report_version']}: {v['graded_by']}")
        if rec.get("report_note"):
            print(f"    note: {_one_line(rec['report_note'])}")
        for line in rec.get("not_checked") or ():
            print(f"    unrepeatable: {line}")
        for line in rec.get("cannot_establish") or ():
            print(f"    cannot establish: {_one_line(line)}")
        for member in rec.get("withheld") or ():
            line = (
                f"    withheld {member.get('section') or 'member'} "
                f"{str(member.get('sha256') or '')[:12]}: {member.get('reason') or ''}"
            )
            # The reason comes from an imported bundle: keep it on one line.
            print(_one_line(line))
    if res["evidence_note"]:
        print(res["evidence_note"])


@parity_history_app.command(name="diff")
def parity_history_diff_cmd(
    rev_a: str,
    rev_b: str,
    *,
    tool: str = "",
    reference: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    out: str = "",
    allow_in_repo_store: Annotated[bool, cyclopts.Parameter(name="--allow-in-repo-store")] = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Compare two parity record revisions in history and report regressions (WP47)."""
    from bathos.errors import ParityStoreError
    from bathos.parity.history import ParityHistoryError, diff_parity_history
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.report_diff import ParityReportDiffError
    from bathos.parity.schema import SchemaVersionError
    from bathos.parity.store import (
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        allow_in_repo_parity_store,
    )

    try:
        with allow_in_repo_parity_store(allow_in_repo_store):
            diff = diff_parity_history(
                rev_a,
                rev_b,
                tool=tool,
                reference=reference,
                parity_store=parity_store or None,
                catalog_dir=catalog_dir or None,
            )
    except (
        ParityHistoryError,
        ParityLedgerError,
        ParityReportDiffError,
        SchemaVersionError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        _emit_parity_cli_error(exc, json_out=json_out)
        return

    _report_unreadable_history(diff, json_out=json_out)
    rendered = json.dumps(diff, indent=2, sort_keys=True) + "\n"
    if out:
        Path(out).write_text(rendered, encoding="utf-8")
        if not json_out:
            print(f"wrote {out}")
            return
    if json_out:
        print(rendered, end="")
        return

    print(f"diff: {diff['rev_a']['revision']} -> {diff['rev_b']['revision']}")
    for side in ("rev_a", "rev_b"):
        rec = diff[side]
        source = _history_tags(rec)
        if source or rec.get("report_note"):
            print(f"  {side}{source}: {_one_line(rec.get('report_note') or '')}")
    if diff["has_regressions"]:
        print(f"regressions ({len(diff['regressions'])}):")
        for reg in diff["regressions"]:
            if reg["kind"] == "cell_verdict_regression":
                print(
                    f"  - REGRESSION cell {reg['cell_id']} ({reg.get('use_id')}): "
                    f"{reg['from']} -> {reg['to']}"
                )
            else:
                print(f"  - REGRESSION clause {reg['clause_id']}: {reg['from']} -> {reg['to']}")
    else:
        print("regressions: none")
    print(rendered, end="")


if __name__ == "__main__":
    from bathos.remote_exec import refuse_on_login_node

    refuse_on_login_node(sys.argv[1:])
    app()
