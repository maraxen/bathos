---
title: Sprint 211, bathos 0.24.1 for the parity paper
description: Order of work, gates, trial run and release procedure for 0.24.1, composed after the Opus review of 2026-12-23
status: draft
task_id: 261223_s211_0241_release
date: '261223'
---
# Sprint 211: bathos 0.24.1 for the parity paper

Praxia sprint 239. Composed against main `1ff0eb7a` (PR 284 merged). Follows sprint 210.

## Goal
The paper campaign starts on a released bathos whose verdicts, labels, commit names and bundles can be cited, and there is a set way to ship fixes afterwards.

## Owner decisions (2026-12-23)
- 0.24.1 holds all planned fixes plus version stamps (4362), bundle export (4391) and double ingest (4419).
- The unpushed-code check refuses by default, after a short cluster test.
- A failed run overridden to `pass` by a post-mortem is not claim evidence.
- A release candidate and a trial run come before 0.24.1.
- During the campaign: one pinned version; quick patch releases only for fixes that can change a verdict; one final regrade.
- The owner approves every merge and every publish.

Debt 4363 (run bundles silently leave out outputs) was added to the bundle track by the coordinator as part of "bundles".

## Tracks
| Track | Backlog | Work | Starts after |
|---|---|---|---|
| A | 7420 | Balanced CI shards, faster freshness tests, superseded-runs fix | now |
| B | 7332, 7418 | Explorer (PR 282) with the corrected history and import fix | now |
| C | 7419 | Option hints, run scoring, never-run cells, measured commit | now |
| D | 7331 | Unpushed-code check (PR 283): blockers B1 to B5 and warnings W1 to W7, W9, W10; then the cluster test | now |
| E | 7421 | Clean-room labels and the skill's clean-room steps | now |
| F | 7422 | Bundles: receipts, double ingest, left-out outputs | B merged (same files) |
| G | 7423 | Version stamps: design note first, then code | B and C merged (same files) |
| H | 7424 | Release candidate, trial, release, procedure | A to G merged |
| I | 7425 | Signals skill, written by Sonnet 5.6 | now; does not block 0.24.1 |

A to E can be built in parallel. They merge one at a time: A, B, C, E, D, then F and G. After each merge, the others take in main and regenerate the plugin bundle; generated files are never resolved by hand.

## Gate for each pull request
1. Every reviewer finding has a test that fails without the fix. Tests use the real command line and the layout real use creates.
2. Two reviewers who did not write it, with different lenses: does it meet the owner decision on every path, and can it still mislead. Majors on evidence paths (B, C, E, G) get an Opus review.
3. CI green, then the owner decides the merge.

Work is committed to a branch from the first day; nothing lives only in /tmp.

## Cluster test (track D)
Two very short CPU jobs on Engaging at low priority. They check that the approval survives submission, what is left of git on the node, that the node's bathos knows the approval, that a stale copy is refused, a wrapper with and without `--bth-attest`, and the final record. The node needs the branch's bathos version, so installation there must be arranged with the owner first (backlog 7323).

## Trial run (track H)
The criteria are committed before the trial starts. It uses the installed release candidate, a throwaway store and an agent that starts cold with the shipped skills.

1. **Normal path:** goal and plan, golden fixtures, declare, run, ingest twice, grade, report, history, explorer, export, import on a second machine, amend, regrade, supersede.
2. **Clean room:** one toy package with sealed sessions and an audit.
3. **Upgrade:** 0.23.1 to the candidate, with an existing store; plugin update; `bth-mcp` restarted.
4. **Many agents:** several worktrees share one catalog.
5. **Planted faults, all of which must be caught:** a failed run, cells never run, a script outside the implementation's repository, an edited report, a refused import, a missing ledger, a changed or leaking spec, an audit without `--spec`, unpushed code, a missing output.

6. **Faults reported by the paper session (2026-12-23, seen on 0.23.1, not yet reproduced here).** Wanted: a refusal or a visible warning.
   - a reference file changed after its run and then sealed;
   - a tolerance whose `applies_to` names no component;
   - two sidecar outcomes true at once, the milder one listed first;
   - a negative control naming a function that does not exist (debt 4326);
   - harness and port in two repositories: different commits, a dirty port checkout, a non-editable install (debt 4325);
   - one planned cell never run while all others pass;
   - no `reference_members` where the limit gate needs them;
   - constant and all-zero outputs, with and without `allow_constant`;
   - a second ingest of one record, and an imported pass over a local failure;
   - a cell that picks the port's rows by matching the reference. bathos may be unable to see this. If so, say it in the skill and the paper; it does not block.
7. **Control:** a faultless port must pass.

Before the trial starts, each fault is run once on the candidate's code. Any that is neither refused nor warned about is fixed or put to the owner. The paper session offers to run the candidate on made-up arrays through its expaloma package; the owner decides.

A fault that is missed (unless noted above), or a correct run that is refused, blocks 0.24.1. Such fixes go into rc2 and the affected part is repeated. Annoyances are filed for 0.24.2.

## Releases during the campaign
| Class | Example | Action |
|---|---|---|
| 1. Can change a verdict, label or cited fact | wrong commit, false pass | Tell the campaign at once. Patch release with only that fix. List the affected records; regrade those |
| 2. Blocks work, verdicts are right | false refusal, crash | Workaround first. Patch release if there is none |
| 3. Everything else | wording, speed | Collect for a batched release; the campaign need not upgrade |

- Each release note says which class it is, which records are affected and whether to regrade.
- The campaign upgrades at a point it chooses, all agents together. Two versions never grade at the same time.
- Class 1 fixes rerun the trial's planted faults before release. Every new fault found gets added to that list.
- At the end, one final regrade on one version covers all paper records.
- A published version is never replaced; a bad one is yanked and followed by the next number.

## Assumptions
Verified: the publish workflow accepts a tag only if it equals the declared version; CI shards balance by duration once `scripts/ci/test_durations.json` exists; the four reviewed patches for track C apply together on main without conflicts in Python files.

Not verified, check first:
- `0.24.1rc1` is accepted by the plugin manifest, the version tests and `bth plugin update`.
- The reviewers' draft patches are correct; none has had an independent review.
- One failure of `test_nc1_one_gate_at_shadow_preprint_met_submission_unmet` with a draft patch is unexplained.
- Changing the badge text for version stamps may make older reports fail verification (debt 4424); the design note for track G must settle this.

## Not in this sprint
Debts 4420 to 4423, 4425 (evidence checks, A-B-A declarations, validity cache, full hook matching, run leftovers), 4397 (clean-up command for old index copies), 4364 and 4341 (interrupted runs, Modal attestation), and clean-room D8 to D13 except where track F covers them. Backlog 7375 and 7376.

Review reports: `dsp_ecb105844e0b61b1.1.md`, `dsp_08ff22542d0471fd.1.md`, `dsp_74f5409d69de4f1a.1.md` and `dsp_7c1e4914c077134e.1.md` in `.praxia/subagent_outputs/` of the main checkout. Draft patches: `~/scratch/261223_s210_backup/`.
