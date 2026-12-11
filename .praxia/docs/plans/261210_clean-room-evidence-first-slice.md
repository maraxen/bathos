---
title: 'Clean-room evidence, first build slice: stage loader, session records, claim refusal'
description: 'Implementation plan for the first slice of spec 261209_clean-room-evidence-completion (r16): AC-8.7 stage loader, CR-1 session records, and the CR-8 claim refusal that needs no assessment.'
status: draft
task_id: 261209_clean-room-isolation-evidence
date: '261210'
sprint: ''
backlog_ids: ''
---
# Clean-room evidence, first build slice: stage loader, session records, claim refusal

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record clean-room sessions in the parity ledger with stored collector evidence, load the five clean-room gate stages, and refuse every independence claim that has no assessment.

**Architecture:** Flat modules beside `parity/judgement.py`, following its `*_cli.py` / `*_mcp.py` split. Pure logic (git hashing, evidence, lineage) is separate from ledger writes, so each can be tested without a store. The claim check gains one predicate and one new refusal path; nothing else in `claim.py` changes behaviour.

**Tech Stack:** Python 3.13, cyclopts, PyArrow ledger (`parity/ledger.py`), `git` subprocess, pytest.

**Spec:** `.praxia/docs/specs/261209_clean-room-evidence-completion.md` at r16. Section references below are to that file. Read §4 "Staging of refusals", CR-1, and the "Claims" part of CR-8 before starting.

**Revision 2 (2026-12-10):** applies the high-level review recorded in spec section 18 (H-01 to H-11) and owner decisions OD-CR17 and OD-CR18. Task 5 is split into 5a and 5b; fixtures are real captures; `seal` names one `open`.

## Scope

In: AC-8.7; CR-1 (AC-1.1 to AC-1.5, AC-1.7, AC-1.9, and the fixtures AC-1.6 names); from CR-8 the single predicate (AC-8.6), the `cleanroom_record_id` field, store access, and the refusals `no_assessment` and `cleanroom_store_unavailable`, with `legacy_claim_unassessed` on `claim validate`, and the finding `cleanroom_label_not_claimed` (OD-CR18).

Out, with the reason:

- `bth cleanroom assess`, the five axis states, waivers, the other refusal codes (CR-2, CR-8): order 3 in §6.
- The `open`-time refusals for an unreleased spec and an exposed lineage (CR-4, CR-7): the spec says CR-1 does not depend on them.
- Exposure entries written at a verifier or spec-author `open` (CR-7). Nothing is lost by waiting: the `open` entry stores `upstream_identities[]` and CR-7 counts the entry itself as a source (spec CR-7 "Sources"). Task 5a leaves one named call site.
- The `preexisting_code` gap (OD-CR17) is computed at `assess`, order 3. This slice only has to allow an empty starting tree and store the first `open`'s tree hash, which it does anyway.

**Consequence to accept before merging this slice:** once Task 7 lands, every claim that asserts independence is refused with `no_assessment` until order 3 is built, because no assessment can exist yet. A count on 2026-12-10 found 157 claim files in 23 projects and none asserting independence, so nothing registered today changes.

## Global Constraints

- Ledger conventions for the new kind are in §5 "Ledger conventions": `declaration_sha256` is the record's current declaration sha256, `pair_key` the record's pair key string.
- Structural refusals (`CLEANROOM_ACTOR_CONFLICT`, `CLEANROOM_SELF_REGISTRATION`) and input validation refuse at every gate stage and write nothing (§4).
- No derived value is passed by the caller: `worktree_head`, `tip`, `impl_tree_sha256`, `refs_snapshot_sha256`, `commits[]`, `paths[]` and `collector_evidence` are computed by the command and stored (CR-1).
- Logic that `assess` will reuse reads stored entries only, never a live collector or the reflog.
- No claim-check output outside a delimited `claim_text` field contains `independent` as a whole word: regex `(?<![A-Za-z0-9_])independent(?![A-Za-z0-9_])` (AC-8.4).
- No default path in library code for the parity store; resolve it with `resolve_parity_store` (existing five layers).
- New exception classes need a `BathosErrorCode` and a `RESOLUTION_HINTS` entry; `tests/test_errors.py` enforces both.
- Tests: `uv run pytest <one file>` only. Never the whole suite locally. Tests must not touch the real `~/.bth` (`tests/real_home_guard.py`).
- Diagnostics through `logging`, not `print`.
- **Pair rule.** Two `SessionPair` values are the same actor when both have a `dispatch_id` and the ids are equal, or both have none and the `session_id`s are equal. Otherwise they differ. Do not route this through `parse_actor`, which requires a name.
- **Identity of an `open`:** (`record_id`, `role`, `session_key`, `segment`). A key alone does not name one.

### Entry payloads (kind `cleanroom_session`)

Orders 2 and 3 read these, so the keys are fixed here. Where CR-1 names a field, the key is that name. `record_id`, `declaration_sha256` and `pair_key` are `append_entry` arguments, not payload keys.

| Key | In | Value |
|---|---|---|
| `event` | both | `"open"` or `"seal"` |
| `session_key`, `role`, `segment`, `surface`, `session_id`, `dispatch_id` | both | as given; `dispatch_id` is `""` for a top-level session |
| `opened_by`, `prompt_author` | open | `{"kind": "session", "session_id": s, "dispatch_id": d}` or `{"kind": "person", "name": n}`; `prompt_author` may be null for a role other than implementer |
| `agent_id`, `model`, `prompt_sha256`, `deny_policy_sha256`, `spec_sha256` | open | strings, `""` when not given |
| `upstreams`, `upstream_identities` | open | lists; the second is the full identity set the session was opened with |
| `worktree`, `worktree_head`, `paths`, `impl_tree_sha256`, `refs_snapshot_sha256` | open, implementer only | computed by the command |
| `transcript_sha256`, `retention`, `collector_evidence` | seal | `retention` is `"copied"` or `"referenced"` (the spec's values) |
| `tip`, `paths`, `impl_tree_sha256`, `commits` | first seal of a segment, implementer only | computed |
| `evidence_only` | seal | `true` on a repeat seal, which carries no git values; absent otherwise |

## Review Focus

1. A transcript file that is empty, not JSONL, or has a truncated last line: `seal` refuses as input validation and writes nothing (Task 4, Task 5).
2. `dispatches.jsonl` with a malformed line among good ones: the bad line is skipped, and counts for the dispatch id come from the good lines (Task 4).
3. A path in `[implementation] paths` with a trailing slash or a leading `./`: the declaration is invalid, so the tree hash never depends on spelling (Task 2).
4. `open` run from a directory that is not a git repository, or a worktree whose HEAD is unborn: refused with a message naming the worktree, nothing written (Task 5).
5. Two `open` calls racing for the same key, role and segment: one entry results, through `append_entry`'s `dedupe_check` (Task 5).

## File Structure

| File | Responsibility |
|---|---|
| `src/bathos/parity/gate_ladder.py` (modify) | Gate names and stage loading for the five clean-room gates |
| `src/bathos/parity/schema.py` (modify, near `:2147`) | `[implementation] paths` validation |
| `src/bathos/parity/cleanroom_git.py` (create) | `impl_tree_sha256`, refs snapshot, commit list. Git subprocess only |
| `src/bathos/parity/cleanroom_evidence.py` (create) | Root check, dispatch-record read, `collector_evidence`, `bound`, parent, lineage. No ledger |
| `src/bathos/parity/cleanroom_session.py` (create) | `open` / `seal` entries, refusals, role disjointness, chain findings |
| `src/bathos/parity/cleanroom_cli.py`, `cleanroom_mcp.py` (create) | Thin command and tool layers |
| `src/bathos/parity/cleanroom_claim.py` (create) | `claims_independence`, the claim check for this slice |
| `src/bathos/claim.py` (modify `:466-534` and its three call sites) | Use the predicate; thread `project_root` |
| `src/bathos/sidecar.py` (modify `:499-511`) | `cleanroom_record_id` on `PortProvenanceEntry` |
| `src/bathos/errors.py` (modify) | New codes and hints |
| `tests/test_cleanroom_*.py` (create, one per module) | |

---

### Task 1: Clean-room gate stages (AC-8.7)

**Files:** Modify `src/bathos/parity/gate_ladder.py:35-56, 321-351`. Test `tests/test_cleanroom_gate_stages.py`.

**Interfaces, produces:**

```python
CLEANROOM_GATE_NAMES: tuple[str, ...] = (
    "clean_room_hook", "cleanroom_spec_review", "cleanroom_similarity",
    "cleanroom_licence", "cleanroom_exposure",
)
CLEANROOM_AXIS_GATE: dict[str, str]  # isolation -> clean_room_hook, spec_review -> cleanroom_spec_review, ...

def load_cleanroom_gate_stages(
    mode_state_dir: Path | str | None = None, *, start_dir: Path | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """(stage per gate name, names with finding gate_unconfigured)."""
```

`load_parity_gate_stages` keeps its return shape (G codes only); `grader.py:4440` depends on it. A mode-state file is matched by `feature.name == "parity.<gate name>"`. `GATE_FAMILIES["PF6"]` becomes the five names (owner decision OD-CR4; the epic's own gate count is revised in the epic, not here).

- [ ] **Step 1: Failing tests**

```python
def test_missing_files_resolve_to_shadow_with_finding(tmp_path):
    stages, unconfigured = load_cleanroom_gate_stages(tmp_path)
    assert stages == {name: "shadow" for name in CLEANROOM_GATE_NAMES}
    assert set(unconfigured) == set(CLEANROOM_GATE_NAMES)

def test_configured_gate_is_read(tmp_path):
    # write parity.cleanroom_exposure.toml with render_gate_mode_state_template, current_stage="enforce"
    stages, unconfigured = load_cleanroom_gate_stages(tmp_path)
    assert stages["cleanroom_exposure"] == "enforce"
    assert "cleanroom_exposure" not in unconfigured

def test_g_code_loader_unchanged(tmp_path):
    # same directory also holds parity.g08.toml
    assert set(load_parity_gate_stages(tmp_path)) == {"G08"}

def test_pf6_family_lists_five_gates():
    assert GATE_FAMILIES["PF6"] == CLEANROOM_GATE_NAMES
```

- [ ] **Step 2:** Run `uv run pytest tests/test_cleanroom_gate_stages.py -q`. Expected: ImportError.
- [ ] **Step 3:** Implement. Share the directory resolution with `load_parity_gate_stages` by extracting its first 14 lines into `_resolve_mode_state_dir(mode_state_dir, start_dir) -> Path | None`.
- [ ] **Step 4:** Run that file and `uv run pytest tests/test_parity_gate_ladder.py -q`. Expected: pass. `test_corpus_layout_matches_six_families` asserts a total of 31 gates at `tests/test_parity_gate_ladder.py:186`; it becomes 35 in this commit.
- [ ] **Step 5:** Commit `feat(parity): load clean-room gate stages (AC-8.7)`.

### Task 2: `[implementation] paths` (OD-CR13)

**Files:** Modify `src/bathos/parity/schema.py` in the `[implementation]` block at `:2147-2184`. Test `tests/test_cleanroom_impl_paths.py`.

**Interfaces, produces:** `implementation_paths(declaration: Mapping[str, Any]) -> tuple[str, ...]` in `schema.py`; empty tuple when the field is absent. Issue code `G01_IMPL_PATHS` for every invalid form.

Rules (CR-1 "Implementation paths"): optional at declaration time; when present, a non-empty list of non-empty strings; each is repo-relative and literal. Invalid: absolute, any `..` segment, any of `*?[`, a leading `./`, a trailing `/`, a duplicate.

- [ ] **Step 1: Failing tests.** One parametrised test over `["src/*.py", "/abs", "a/../b", "./src", "src/", ""]` asserting a `G01_IMPL_PATHS` issue at `implementation.paths`; one for `paths = []`; one for a duplicate; one asserting `["src/pkg", "README.md"]` validates and `implementation_paths` returns it; one asserting a declaration without the field validates unchanged. Build declarations with `tests/_parity_judgements.render_test_declaration`.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the file and `uv run pytest tests/test_parity_schema.py -q`.
- [ ] **Step 5:** Commit `feat(parity): [implementation] paths on parity records`.

### Task 3: Git values (AC-1.7)

**Files:** Create `src/bathos/parity/cleanroom_git.py`. Test `tests/test_cleanroom_git.py`.

**Interfaces, produces:**

```python
class CleanroomGitError(RuntimeError): ...   # .reason in {"worktree_missing","not_a_worktree","bad_commit"}

def impl_tree_sha256(repo: Path, commit: str, paths: Sequence[str]) -> str
def missing_paths(repo: Path, commit: str, paths: Sequence[str]) -> tuple[str, ...]   # declared paths with no entry
def empty_tree_sha256(paths: Sequence[str]) -> str     # the value when no path has an entry
def head_commit(worktree: Path) -> str
def dirty_paths(worktree: Path, paths: Sequence[str]) -> tuple[str, ...]
def refs_snapshot(repo: Path) -> bytes            # sorted "ref sha\n" lines: heads, tags, reflog tips
def commits_since(repo: Path, snapshot: bytes) -> tuple[str, ...]   # rev-list --all --reflog minus reachable from snapshot
```

`impl_tree_sha256` is fixed by the spec: sha256 of `canonical_json({"paths": sorted(paths), "entries": [[mode, type, object_sha, path], ...]})`, entries from `git ls-tree -r -z --full-tree <commit> -- <paths>` sorted bytewise by path. Pass paths with `--literal-pathspecs` so `*` in a directory name matches only itself. A path with no entry contributes nothing and does not raise (OD-CR17: a reimplementation may start from nothing); callers that must refuse use `missing_paths`. Use `canonical_json` from `parity/schema.py:385`.

- [ ] **Step 1: Failing tests**, on a repository built in `tmp_path` holding `src/a*b/x.py`, `src/a/x.py`, `src/ab/y.py`, `src/a/deep/z.py`:

```python
def test_argument_order_does_not_matter(repo): ...        # (["src/a","src/ab"]) == (["src/ab","src/a"])
def test_path_matches_itself_and_below_only(repo): ...    # ["src/a"] excludes src/ab and src/a*b
def test_star_in_name_is_literal(repo): ...               # ["src/a*b"] has exactly one entry
def test_missing_path_contributes_nothing(repo): ...      # (['src/a','nope']) has the entries of ['src/a'] but a different value (paths are hashed)
def test_missing_paths_lists_them(repo): ...              # missing_paths(..., ['src/a','nope']) == ('nope',)
def test_no_entry_at_all_equals_empty_tree_value(repo): ...   # impl_tree_sha256(..., ['nope']) == empty_tree_sha256(['nope'])
def test_mode_change_alone_changes_value(repo): ...       # chmod +x, commit, value differs
def test_paths_are_inside_the_hash(repo): ...             # ["src"] != ["src/a","src/ab","src/a*b"]
def test_commits_since_lists_only_new_commits(repo): ...  # snapshot, two commits, one on a deleted branch -> both listed
def test_dirty_paths_ignores_changes_outside_paths(repo): ...
```

- [ ] **Step 2:** Run; expect ImportError.
- [ ] **Step 3:** Implement with `subprocess.run([...], check=True, capture_output=True)`, `-z` output split on `\0`.
- [ ] **Step 4:** Run; expect pass.
- [ ] **Step 5:** Commit `feat(parity): impl_tree_sha256 and refs snapshot for clean-room sessions`.

### Task 4: Collector evidence and lineage (AC-1.6)

**Files:** Create `src/bathos/parity/cleanroom_evidence.py`. Test `tests/test_cleanroom_evidence.py`. Fixtures under `tests/fixtures/cleanroom/`.

**Interfaces, produces:**

```python
@dataclass(frozen=True)
class SessionPair:
    session_id: str
    dispatch_id: str = ""          # empty for a top-level session

EVIDENCE_VERSION = 1
VERIFIED_TRANSCRIPT_VERSIONS = frozenset({"2.1.341"})

def root_check(transcript: Path, session_id: str) -> bool
def transcript_versions(transcript: Path) -> tuple[str, ...]      # sorted distinct top-level "version" values; records without one are skipped
def transcript_agent_match(transcript: Path, join_agent_id: str) -> bool
def version_findings(evidence: Mapping[str, Any]) -> tuple[str, ...]   # ("collector_version_unverified",) or ()
def read_collector_evidence(
    pair: SessionPair, *, transcript: Path, dispatch_records: Path | None,
) -> dict[str, Any]
def is_bound(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool
def is_complete(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool
def known_parent(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> SessionPair | None
def has_known_lineage(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool
def lineage_unknown_cause(open_payload: Mapping[str, Any], evidence: Mapping[str, Any] | None) -> str
    # one of: "unsealed","records_unread","records_count","nested","unreadable","root_check","ids_mismatch","agent_mismatch"
def resolve_dispatch_records(explicit: Path | None, *, worktree: Path) -> Path | None
```

Every field name and rule is in CR-1 "`collector_evidence`", "Root check", "Complete evidence", "Two states" and "Parent"; copy them, do not paraphrase. Evidence keys: subagent `mint_count`, `join_count`, and when both are 1 `mint_session_id`, `mint_prompt_sha256`, `join_agent_id`, `spawn_depth`, `parent_agent_id_present`, `mint_sha256`, `join_sha256`, `meta_sha256`, and `transcript_agent_match` (null when `join_count` is not 1); top-level `root_seen`; both kinds `evidence_version` and `transcript_versions`.

Decisions the spec leaves open, made here:

- `resolve_dispatch_records`: explicit argument, else env `BTH_PRAXIA_DISPATCH_RECORDS` (empty or `none` disables), else `<primary checkout>/.praxia/dispatches.jsonl`, where the primary checkout is the parent of `git rev-parse --git-common-dir` (A28). Returns `None` when disabled or the file is absent; evidence then has `mint_count = join_count = None` (not read), which is different from 0 (read, no record). `lineage_unknown_cause` gives `records_unread` for the first and `records_count` for the second.
- Records carry an explicit `kind` field: `"mint"` or `"join"`. Classify by `kind`; a line with any other `kind`, or none, is ignored. Both carry `dispatch_id`. A `mint` holds `session_id` and `prompt_sha256`; a `join` holds `agent_id` and `meta_path`. See `tests/fixtures/cleanroom/dispatches.jsonl` for the real shape.
- `meta_path` in a `join` record is absolute on a real machine. When it is relative, resolve it against the directory of the dispatch-records file (the fixtures rely on this).
- A top-level transcript begins with header records that have only `type` and `sessionId`; its message records carry `isSidechain: false`. A subagent's records carry `agentId` and `isSidechain: true`. The root check is the spec's rule, not a test for the key's presence.
- The record hashes are sha256 of the raw line bytes without the newline.
- A transcript that is empty or has an unparsable line raises `ValueError`; `seal` turns that into a refusal.

- [ ] **Step 1: Failing tests.** Fixtures already exist under `tests/fixtures/cleanroom/`: real records captured on Claude Code 2.1.341 with ids replaced and message text dropped (`dispatches.jsonl`, a depth-1 and a depth-2 meta file, and top-level, subagent and nested transcripts). Do not hand-write record shapes. Build each test's variant by copying a fixture into `tmp_path` and changing one field. One test per line of AC-1.6:

```python
def test_two_subagents_of_one_session_are_different_actors(): ...
def test_depth_1_no_parent_agent_id_has_top_level_parent(): ...      # known_parent == SessionPair(S, "")
def test_depth_2_with_parent_agent_id_is_lineage_unknown(): ...      # cause == "nested"
def test_two_join_records_not_bound(): ...
def test_no_mint_record_not_bound(): ...
def test_top_level_transcript_with_nested_agent_id_passes_root_check(): ...
def test_subagent_transcript_fails_root_check(): ...
def test_transcript_with_second_session_id_fails_root_check(): ...
def test_meta_unreadable_is_bound_but_not_complete(): ...            # cause == "unreadable"
def test_opener_session_must_equal_mint_session(): ...
def test_implementer_prompt_sha_must_equal_mint(): ...
def test_agent_id_given_at_open_must_equal_join(): ...
def test_malformed_dispatch_line_is_skipped(): ...                   # Review Focus 2
def test_empty_or_truncated_transcript_raises(): ...                 # Review Focus 1
def test_env_none_disables_dispatch_records(monkeypatch): ...
def test_unread_records_give_null_counts_not_zero(): ...             # cause == "records_unread"
def test_record_with_unknown_kind_is_ignored(): ...
def test_subagent_transcript_agent_id_must_equal_join(): ...         # not bound, cause == "agent_mismatch"
def test_subagent_transcript_without_agent_id_is_not_bound(): ...    # the canary for a moved key
def test_evidence_carries_version_and_transcript_versions(): ...     # 1 and ("2.1.341",)
def test_unlisted_transcript_version_gives_finding(): ...            # collector_version_unverified
def test_unmodified_real_fixtures_are_bound_with_known_parent(): ... # the captured mint, join, meta and subagent transcript, untouched
```

- [ ] **Step 2:** Run; expect ImportError.
- [ ] **Step 3:** Implement. Read `dispatches.jsonl` once per call, line by line. The checks in this module stream the transcript and never hold it whole (they reach tens of megabytes). One pass may compute the root check, the versions and the agent match together. The implementer copy in Task 5b is separate: `ParityStore.put_bytes` takes the whole byte string, and there the store API wins.
- [ ] **Step 4:** Run; expect pass.
- [ ] **Step 5:** Commit `feat(parity): collector evidence, bound and lineage for clean-room sessions`.

### Task 5a: Session `open` (AC-1.1, AC-1.9)

Task 5 is in two parts with one module and one test file. 5a covers `open`, the structural refusals and the lookups. 5b covers `seal`, repeat `seal` and the chain findings. In the lists below, the `seal`, repeat-seal and chain items belong to 5b; everything else to 5a. Each part ends with its own commit.

**Files:** Create `src/bathos/parity/cleanroom_session.py`. Modify `src/bathos/parity/ledger.py:65-67` (add `KIND_CLEANROOM_SESSION = "cleanroom_session"`) and `src/bathos/errors.py`. Test `tests/test_cleanroom_session.py`.

**Interfaces, consumes:** Tasks 2, 3, 4; `append_entry(..., dedupe_check=...)` and `read_entries` from `parity/ledger.py`; `JudgementActor`, `parse_actor`, `same_actor` from `parity/judgement.py`; `ParityStore.put_bytes`.

**Produces:**

```python
ROLES = ("spec_author", "spec_reviewer", "implementer", "verifier")

class CleanroomSessionError(RuntimeError): ...     # .code, e.g. "CLEANROOM_ACTOR_CONFLICT"

def session_key(surface: str, pair: SessionPair) -> str
def open_session(store: ParityStore, *, record_id: str, role: str, surface: str,
                 pair: SessionPair, agent_id: str = "", model: str = "",
                 opened_by: JudgementActor, segment: int = 0,
                 worktree: Path | None = None, prompt_sha256: str = "",
                 prompt_author: JudgementActor | None = None,
                 deny_policy_sha256: str = "", spec_sha256: str = "",
                 upstreams: Sequence[str] = (), caller_session_id: str = "",
                 ) -> ParityLedgerEntry
def seal_session(store: ParityStore, *, record_id: str, role: str, key: str, segment: int, transcript: Path,
                 dispatch_records: Path | None = None, caller_session_id: str = "",
                 ) -> ParityLedgerEntry | None      # None when nothing is written
def session_entries(store: ParityStore, record_id: str) -> list[ParityLedgerEntry]
def same_lineage(a: SessionPair, b: SessionPair,
                 parents: Mapping[SessionPair, SessionPair | None],
                 role_holders: Collection[SessionPair]) -> bool
def session_counts(store: ParityStore, record_id: str) -> tuple[int, int]   # (registered, bound)
def current_declaration(store: ParityStore, record_id: str) -> tuple[Mapping[str, Any], str, str]
    # (declaration, declaration_sha256, pair_key string) of the record's latest entry of kind "declaration":
    # read_entries + latest_per_record for the sha, the blob from the store, pair_key_string(pair_identity_key(...)).
    # Raises CleanroomSessionError("record_not_found") when the record has none.
def find_open(store: ParityStore, *, record_id: str, role: str, key: str, segment: int) -> ParityLedgerEntry | None
@dataclass(frozen=True)
class KeyStatus:
    registered: bool      # an open entry of this record has the key
    sealed: bool
    bound: bool           # is_bound over the open payload and the stored evidence
def key_status(store: ParityStore, record_id: str, key: str) -> KeyStatus
def implementer_chain_findings(entries: Sequence[ParityLedgerEntry]) -> tuple[str, ...]
    # subset of: "unsessioned_change","overlapping_segments","segment_unsealed"
```

Behaviour, each line from CR-1:

- `open` for an implementer: refused `record_has_no_impl_paths`, `worktree_dirty`, and when `prompt_author` is missing. A declared path with no entry is allowed at `open` (OD-CR17). Stores the refs snapshot in the store and its sha256 in the entry.
- `open` for a verifier or spec author with no upstream on the record and none given: refused `record_has_no_modules`. The entry stores `upstream_identities[]`: the union of the record's module upstreams and those given. Leave one function `_record_exposure_at_open(...)` that does nothing in this slice and carries a comment naming CR-7.
- `CLEANROOM_SELF_REGISTRATION`: `role == "implementer"`, `pair.dispatch_id == ""` and `caller_session_id == pair.session_id`. The WP24 marker check is a named no-op.
- `CLEANROOM_ACTOR_CONFLICT`: the role-disjointness rules, with the parent of a pair that has a `dispatch_id` taken as (`session_id`, empty) at `open`.
- A second `open` for the same key, role and segment is idempotent and returns the existing entry. Segment N+1 before segment N is sealed is refused.
- `seal` finds its `open` with `find_open`; no match is refused. An implementer `seal` refuses a declared path with no entry at `tip` (`impl_path_missing`) and uncommitted changes under a path. Also: `worktree_missing`; refs snapshot blob missing refused; a `transcript_sha256` different from a prior seal of the segment is `CLEANROOM_SEAL_CONFLICT`; the same sha256 follows "Repeat `seal`" (writes only when stored evidence is not complete and the new reading is); an implementer transcript is copied into the store and verified, others are hashed with `retention = "referenced"`.

- [ ] **Step 1: Failing tests.** One test per NC of CR-1 that this slice can observe, named after it. Required set:

```python
def test_open_implementer_appends_entry_with_computed_git_values(...)   # AC-1.1
def test_seal_implementer_copies_and_verifies_transcript(...)           # AC-1.2
def test_lineage_related_implementer_and_reviewer_refused(...)          # CLEANROOM_ACTOR_CONFLICT
def test_roleless_orchestrator_may_dispatch_three_roles(...)
def test_spec_author_dispatching_its_reviewer_refused(...)
def test_open_without_impl_paths_refused(...)
def test_open_with_empty_declared_path_is_allowed(...)                 # OD-CR17; stored hash == empty_tree_sha256(paths)
def test_seal_with_empty_declared_path_refused(...)                    # impl_path_missing, 5b
def test_one_session_two_roles_seal_names_the_right_open(...)          # same key as spec_author and verifier; 5b
def test_open_stores_upstream_identities(...)
def test_key_status_registered_sealed_bound(...)
def test_current_declaration_unknown_record_refused(...)
def test_second_open_same_key_role_segment_is_idempotent(...)
def test_segment_1_before_segment_0_sealed_refused(...)
def test_seal_unknown_key_refused(...)
def test_seal_different_transcript_sha_is_seal_conflict(...)
def test_seal_after_worktree_removed_refused(...)
def test_seal_with_refs_snapshot_missing_refused(...)
def test_implementer_open_without_prompt_author_refused(...)
def test_self_registration_refused_and_ledger_byte_identical(...)       # AC-1.9: compare ledger dir listing and bytes
def test_repeat_seal_fills_incomplete_evidence_once(...)
def test_repeat_seal_over_complete_evidence_writes_nothing(...)
def test_repeat_seal_reading_incomplete_evidence_writes_nothing(...)
def test_tree_hash_differs_from_previous_seal_is_unsessioned_change(...)
def test_two_open_implementer_sessions_is_overlapping_segments(...)
def test_open_outside_a_git_repository_refused(...)                     # Review Focus 4
def test_concurrent_open_yields_one_entry(...)                          # Review Focus 5: two threads
def test_every_refusal_leaves_ledger_unchanged(...)                     # parametrised; the parameter list must name every refusal in "Behaviour" above, one id each
```

- [ ] **Step 2:** Run; expect ImportError.
- [ ] **Step 3:** Implement. Validate everything before the first write; the only writes are the refs snapshot blob, the transcript blob and one `append_entry`.
- [ ] **Step 4:** Run the file and `uv run pytest tests/test_errors.py tests/test_parity_ledger.py -q`.
- [ ] **Step 5:** Commit 5a as `feat(parity): clean-room session open (CR-1)`, with the 5b tests marked `xfail(strict=True)`.

### Task 5b: Session `seal` and chain findings (AC-1.2)

**Files:** Modify `src/bathos/parity/cleanroom_session.py`, `tests/test_cleanroom_session.py`.

**Interfaces:** as listed under 5a (`seal_session`, `implementer_chain_findings`, `key_status.sealed` and `.bound`). Consumes Task 4's `read_collector_evidence`, `is_bound`, `is_complete`.

- [ ] **Step 1:** Remove the `xfail` marks from the `seal`, repeat-seal and chain tests; run; expect failures.
- [ ] **Step 2:** Implement. The only writes are the transcript blob and one `append_entry`.
- [ ] **Step 3:** Run the file and `uv run pytest tests/test_errors.py tests/test_parity_ledger.py -q`.
- [ ] **Step 4:** Commit `feat(parity): clean-room session seal and chain findings (CR-1)`.

### Task 6: Commands, tools and the declare report (AC-1.1 to AC-1.5)

**Files:** Create `src/bathos/parity/cleanroom_cli.py`, `src/bathos/parity/cleanroom_mcp.py`. Modify `src/bathos/cli_cyclopts.py` (register `cleanroom_app` beside `judgement_app`, imported at `:30`), `src/bathos/mcp.py` (two tools, pattern at `:12159-12175`), `src/bathos/parity/declare.py:61, 324-330`. Tests `tests/test_cleanroom_cli.py`, `tests/test_cleanroom_mcp.py`.

**Interfaces, produces:** commands `bth cleanroom session open` and `bth cleanroom session seal <key>`; MCP tools `cleanroom_session_open` and `cleanroom_session_seal`; `DeclareResult.sessions_registered: bool` and `.sessions_bound: bool`.

- Flags for `open`: `--record`, `--role`, `--surface` (default `claude_code`), `--session-id`, `--dispatch-id`, `--agent-id`, `--model`, `--segment`, `--worktree`, `--prompt-file` (hashed by the command), `--prompt-author`, `--deny-policy-sha256`, `--spec-sha256`, `--upstream` (repeatable), `--opened-by-person NAME`, `--parity-store`, `--json`. Without `--opened-by-person`, `opened_by` is the session in env `CLAUDE_CODE_SESSION_ID`; with neither, refuse.
- `open` prints the `session_key`. `seal` takes `--record`, `--role`, `--segment`, `--transcript`, `--dispatch-records`.
- `declare`: a string in `implementer_sessions[]` equal to a `session_key` of the record is looked up; any other string is legacy. `sessions_registered` is true when every listed string is a key; `sessions_bound` when every one is also bound. Use `key_status` from Task 5a per listed string. Legacy strings give both false, and the declaration validates as before (AC-1.4).

- [ ] **Step 1: Failing tests.** `open` then `seal` through the cyclopts runner (`tests/_cyclopts_runner.py`) prints a 64-hex key and leaves two ledger entries; `--json` output parses and carries `session_key`; a refusal exits non-zero with the code in the message; `declare` reports `(False, False)` for legacy strings, `(True, False)` for a registered-only key and `(True, True)` for a bound one; each MCP tool returns the same payload as its command, and the standard error envelope on refusal.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3:** Implement, following `judgement_cli.py:53-110` for error handling.
- [ ] **Step 4:** Run both files and `uv run pytest tests/test_parity_judgement_cli.py -q` (shared registration).
- [ ] **Step 5:** Commit `feat(cli): bth cleanroom session open/seal with MCP mirror`.

### Task 7: Claim refusal (AC-8.6 and the two refusals)

**Files:** Create `src/bathos/parity/cleanroom_claim.py`. Modify `src/bathos/claim.py:466-534` and call sites `:1113, :2828, :3122`; `src/bathos/sidecar.py:499-511` and its parser. Test `tests/test_cleanroom_claim.py`.

**Interfaces, produces:**

```python
def claims_independence(confound: Mapping[str, Any]) -> bool
    # true if any of: reference_parity.independent, reference_parity.clean_room,
    # reference_parity.claims_independence, confound.independent, confound.clean_room

@dataclass(frozen=True)
class IndependenceCheck:
    refused: bool
    code: str                # "", "no_assessment", "legacy_claim_unassessed", "cleanroom_store_unavailable"
    findings: tuple[str, ...]   # e.g. ("cleanroom_label_not_claimed",)
    lines: tuple[str, ...]   # the first line is always "independence: not evidenced" in this slice

def check_independence_claim(meta: Mapping[str, Any], run_id: str, *,
                             project_root: Path | None, registered: bool = False) -> IndependenceCheck
def label_without_claim(meta: Mapping[str, Any]) -> bool
    # true when any port_provenance entry of the run has relationship == "clean_room"
```

- `PortProvenanceEntry.cleanroom_record_id: str = ""`. A module entry's own value wins; the top-level value is the default (CR-8 "Run-to-record mapping").
- `_check_port_provenance_for_claim(meta, confound, run_id, *, project_root: Path | None = None)`: when `claims_independence(confound)` is true it calls `check_independence_claim` **before** the early return at `:476-478`, and adds one error per refusal. When false, behaviour is what it is today and the store is never resolved.
- This slice's refusals: `cleanroom_store_unavailable` when `resolve_parity_store(start_dir=project_root)` gives no store or `verify_chain` fails; otherwise `no_assessment` in every case, since no `cleanroom_assessment` entry can exist yet. Write the lookup for a `cleanroom_assessment` ledger entry now (kind constant only), so order 3 adds the passing path without restructuring.
- The existing error text at `claim.py:519-520` and the note "parity proves behaviour, never independence" stay as they are.
- `claim validate` on an already-registered claim is still refused (no grandfathering, OD-CR10): the code `legacy_claim_unassessed` takes the place of `no_assessment` in the message, and the file is not rewritten. Of the three call sites, the one reached from `claim validate` passes `registered=True` when the claim's id is already in the claim register; name that call site in the commit message.
- **Label without the assertion (OD-CR18).** When `claims_independence(confound)` is false and `label_without_claim(meta)` is true, add the finding `cleanroom_label_not_claimed` and the line `independence: not evidenced (not claimed)`. Never an error, and the store is not resolved.
- **Where the lines go.** `_check_port_provenance_for_claim` returns (errors, notes). The existing note stays first: `claim.py:3128` reads `pp_notes[0]` and `tests/test_parity_wp22_provenance.py:798` pins it. Append `IndependenceCheck.lines` after it.

- [ ] **Step 1: Failing tests**

```python
@pytest.mark.parametrize("confound", FIVE_MAPPINGS)   # one per key
def test_claims_independence_true_for_each_key(confound): ...

def test_predicate_is_the_one_claim_py_uses(): ...        # AST check: claim.py holds no second boolean over those keys
def test_run_without_port_provenance_refused_no_assessment(...)
def test_run_without_cleanroom_record_id_refused(...)
def test_record_id_not_in_store_refused(...)
def test_store_unresolved_refused_store_unavailable(...)
def test_broken_ledger_chain_refused_store_unavailable(...)
def test_non_independence_claim_never_resolves_store(monkeypatch): ...   # resolve_parity_store patched to raise
def test_output_has_no_whole_word_independent(...)        # the AC-8.4 regex over every line and error
def test_first_line_is_not_evidenced(...)
def test_module_entry_record_id_overrides_top_level(...)
def test_registered_claim_refused_with_legacy_claim_unassessed(...)
def test_clean_room_label_without_claim_gives_finding_not_error(...)
def test_existing_note_stays_first(...)
def test_refusal_is_the_same_at_shadow_advisory_enforce(...)   # stages from Task 1 do not change it
```

- [ ] **Step 2:** Run; expect ImportError.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the file, then the existing claim tests that reach this function: `uv run pytest tests/test_claim_attest_parity.py tests/test_claim_regime_parity.py tests/test_parity_2322_non_record.py tests/test_parity_wp22_provenance.py -q`. Any test there that asserts an independence claim passes must now expect `no_assessment`; list each such change in the commit message.
- [ ] **Step 5:** Commit `feat(claim): refuse independence claims without a clean-room assessment (R5)`.

### Task 8: Close out

- [ ] `CHANGELOG.md` entry under Unreleased; one paragraph in the `using-bathos` skill source on `bth cleanroom session` and on the new refusal.
- [ ] `uv run ruff check` and `uv run ty check` on the new modules and tests: clean.
- [ ] Run the eight new test files once more, one invocation each.
- [ ] **End to end, by the orchestrator, on a real dispatch:** declare a throwaway record with `[implementation] paths` in a scratch repository and a scratch parity store; `open` an implementer with a minted dispatch id before dispatching; dispatch a subagent that makes one commit under the paths; `seal` with its real transcript. Expect `bound`, a known parent, one commit in `commits[]`. This is the only check against live collector files, and it shows whether `open` can precede a dispatch whose worktree the harness creates (review H-04).
- [ ] Full suite on Engaging via `sbatch`, not locally. Report the job's result, not its exit code.
- [ ] Two reviewers with different lenses (spec adherence; the failure modes in Review Focus), reconciled, before opening a PR.

## Assumptions

| # | Assumption | State |
|---|---|---|
| P1 | `append_entry` accepts a new `kind` string without a schema change | verified, read `ledger.py:348-359` and `:69-82`: `kind` is a free string column |
| P2 | `load_parity_gate_stages` has one caller that depends on G-code keys | verified, `grader.py:4440` |
| P3 | `_check_port_provenance_for_claim` has exactly three call sites | verified, `claim.py:1113, 2828, 3122` |
| P4 | `git --literal-pathspecs ls-tree` treats `*` literally on the git versions in use | unverified. Task 3's `test_star_in_name_is_literal` is the probe; if it fails, use `:(literal)` pathspec magic |
| P5 | No existing test asserts that an independence claim passes validation | likely. A search of `tests/` found one test that sets an independence key, `tests/test_parity_wp22_provenance.py:785`, and it expects a refusal. Task 7 Step 4 confirms |
| P6 | `tests/_cyclopts_runner.py` can drive a nested sub-app (`cleanroom session open`) | unverified. Check before Task 6; `parity report` is an existing nested app to copy |
| P7 | The dispatch-record and meta-file shapes are those of Claude Code 2.1.341 with the praxia hooks of 2026-12-10 | verified at n = 1 per shape (spec A25, A27, A28). The fixtures under `tests/fixtures/cleanroom/` are captures of those records with ids replaced; all 432 lines of the live dispatch file carry `kind` (229 `mint`, 203 `join`) |
| P8 | No mode-state file exists yet for any clean-room gate | verified, listed 2026-12-10: `.praxia/mode_state/` holds ten files, and its parity files are `parity.alias_review.toml`, `parity.g01.toml`, `parity.g02.toml` and `parity.g04.toml` |
