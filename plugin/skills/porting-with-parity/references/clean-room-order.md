# Clean-room order

The commands for a port whose implementer must not read the reference. `parity-report` covers grading. Check flags with `--help`.

**How this was tested.** Steps 1 to 10 ran once from a cold start on a toy package and ended at `L2-hook` with a clean transcript search. All transcripts and person judgements were **synthetic**, and the hook was fed JSON by hand. No live Claude Code hook has been exercised. The audit matches calls to hook decisions by `tool_use_id`, which the hook logs and the transcript carries, and checks the argument digest second. That the record shapes match was checked read-only on stored transcripts, not on a live clean-room run. The reference identities in the toy declaration were invented.

## Before the implementer starts

None of this can be added afterwards.

- A parity store **outside** every checkout. In each shell that runs `bth` or the hook: `export BTH_PARITY_STORE=<store>`.
- The declaration names the implementation paths, the cell plan, every component you already know of, the spec hash and the deny policy hash.
- The spec is final, scanned, and its flags are decided by a person.
- The deny policy lists every copy of the upstream code and of any second implementation. The marker is in the implementer's checkout.
- The hook `bth-cleanroom-hook` (matcher `.*`) is installed in the implementer's harness.
- The sessions are opened, by you or a person. The implementer session is latched.
- The implementer is a **top-level session**, not a subagent. A subagent shares its parent's session id, so it latches the parent too.
- The implementer works in a checkout with no upstream code. Keep dispatch records of other roles out of it.
- Turn off web and search tools for the implementer. The hook does not stop every route to the code.

## Command order

Run `session open` and `session seal` from **outside** the implementer's checkout.

1. In the implementer's checkout, commit an interface stub, the spec, `.bth.toml` (`[project]` with `slug` and `root`), `registry.toml` (at least `repo`) and a `.gitignore` that names `.bathos-cleanroom.toml`. `registry extract` refuses a checkout with uncommitted files.
2. `bth cleanroom spec-scan --spec SPEC.md --upstream-root <upstream> --fail-on-flags`. It exits 1 while there are flags. Add `--json` to get each flag's `flag_id`, which step 7 needs. Plain English can be flagged (`code_expression`). Remove what should not be in the spec; a flag that stays (a public interface name, say) is decided in step 7.
3. Commit everything you mean to commit first, and nothing more until drift has run: drift compares the checkout's HEAD with the registry's commit (`head_mismatch`) and refuses uncommitted files (`dirty_checkout`). Build the registry, from the checkout. Write `surface.json` **outside** it: a new file inside makes drift record `not_run(dirty_checkout)`. Without a drift record the parity audit fails.
   - `bth registry extract . --commit <sha> --repo <url> --config registry.toml --out <outside impl>/surface.json`
   - `bth registry build --surface <outside impl>/surface.json --config registry.toml`
   - `bth registry drift <registry_id> --checkout .`
4. `bth judgement add <file>.toml` for each judgement the declaration cites.
5. `bth cleanroom policy generate --record <record> --worktree <impl> --output <outside impl>/policy.toml --upstream-checkout <dir> --upstream-package <name> --upstream-url <url> --identifying-string <name> --parity-store <store> --verifier-toml-dir <dir> --write-marker`
   Repeat the upstream flags for each copy.
6. Put the policy's sha256 (step 5 prints it) in `[provenance].deny_policy_sha256` (see below), then `bth parity declare <decl> --verifier-toml <file> --require-verifier-toml`.
7. A person decides each spec flag: a judgement with step `issue_clean_room`, subject `spec_flag:<flag_id>`. Any edit to the spec changes every flag id.
8. Open the sessions, then latch. Choose the implementer's session id before it starts (`claude --session-id <uuid>`), so that it is opened and latched before its first tool call; a call made earlier can never be matched:
   - `bth cleanroom session open --record <record> --role spec_author --session-id <id> --upstream <upstream url> --opened-by-person <name>` (and the same for `verifier`). Without `--upstream` this stops with `record_has_no_modules` unless the declaration lists module upstreams.
   - `bth cleanroom session open --record <record> --role implementer --session-id <sid> --segment 0 --worktree <impl> --prompt-author <name> --deny-policy-sha256 <sha> --spec-sha256 <sha> --opened-by-person <name>`
   - `bth cleanroom policy latch --session-id <sid> --worktree <impl>`
9. The implementer works. **Every commit carries a `Session-Id: <sid>` trailer.** After its first tool call, check that the hook recorded it, and stop if this prints nothing:

   `grep '"event":"decision"' <store>/cleanroom/deny_log.jsonl | grep '"session_id":"<sid>"'`

10. After the session has ended and made its last commit:
    - `bth cleanroom session seal <key> --record <record> --role implementer --segment 0 --transcript <file>` (seal the other roles too)
    - `bth cleanroom audit <record> --worktree <impl> --upstream-checkout <upstream> --spec <impl>/SPEC.md --transcript <each subagent or other implementer transcript> --require-l3`

`<key>` is what `session open` printed. `--spec` and `--upstream-checkout` are required: without them the transcript search is `incomplete`, and `<upstream>` must be one of the directories the deny policy denies. Do not pass `--base-commit`, `--impl-path` or `--policy`. The audit takes these from the ledger and declaration, and a different value leaves the search not clean. It prints the values it used.

### The two things the commands need written

A verifier-only TOML, outside the implementer's checkout:

```toml
verifier_sessions = ["<verifier session id>"]
[live_reference]
entrypoint = "upstream.pkg:fn"
[reference_seam.root]
adapter = "torch_module"
locator = "upstream.core"
```

In the declaration, beside `[implementation].paths`. All six fields are required, and `spec_sha256` is a list:

```toml
[provenance]
spec_sha256 = ["<sha256 of SPEC.md>"]
spec_author = "<spec author session id>"
implementer_sessions = ["<implementer session id>"]
deny_policy_sha256 = "<printed by policy generate>"
level_claimed = "L2-hook"
verifier_only_toml_sha256 = "<sha256 of the verifier TOML>"
```

A scaffold from `bth parity scaffold` also holds placeholder hashes, ids and `@deadbeef`; `declare` refuses them until each is replaced with a real value.

**Do not test the hook with a denied call in the implementer session.** The transcript search is then not clean: the call is either an upstream access in the transcript, or a denial that no transcript has. Test denial in a throwaway session and record.

A change to the declared paths after the seal needs a new segment, or a person's judgement on each commit. Do not amend or rebase sealed commits: the audit requires each sealed commit in the history of HEAD. After a squash merge, check out the sealed commit (`git worktree add <dir> <commit>`) and audit with `--worktree <dir>`. Keep that checkout: without it the stored audit reads as not checked and shows no current level.

## Changing the spec or adding components

- **Spec, before declaring:** scan again, then declare the new hash.
- **Spec, after declaring:** append the new hash to `spec_sha256` (never replace it), `bth parity amend <decl> --reason <text>`, and have a person decide the new flags. Always audit with the last declared spec.
- **If the implementer had started:** seal the current segment, then open the next one with `--segment 1` and the new hash.
- **Components added before results:** seal first, amend the paths and cells, then open a new segment. Not tested with these commands.
- **Components added after results:** use a second record with its own deny policy, its own checkout and a new implementer session. Amending the first record makes its existing results grade as not run.

## After the run: check by hand

1. Every implementer session, and every subagent it started, has a transcript in the audit. The audit asks for the transcript of each subagent that an `Agent` result names, but cannot tell that a transcript is complete.
2. The read log in the audit JSON matches those transcripts.
3. Every denial in `deny_log` is explained.
4. Read `git log` for the declared paths from before the first open. The audit does not check code that was already there.
5. A person reads the similarity flags. Copied code does not fail the audit.
6. Keep the parity store, the repository, the spec, the policy and all transcripts. The exported bundle does not carry the clean-room evidence, and a bundle whose evidence came from `parity-run` and `bth parity ingest` currently fails `bth parity import`.

Rerun `bth cleanroom audit` for any record audited with an older bathos. `bth parity audit` reads the stored audit and does not recompute it.

## What the labels show

| Label | It shows | It does not show |
|---|---|---|
| `none` | The store holds no readable declaration, or the declaration names no specification | Anything |
| `L1` | The record declares a specification (provenance.spec_sha256) | That the specification existed before the code, or what the implementer was given; that the implementer did not read upstream |
| `L2-hook` | A denied probe read, and a hook decision in enforce mode, between session open and seal by position in the log, for every tool call in the collected transcripts that ran; no `!` command, no call the API ran itself (`advisor` apart), no transcript type the reader does not know | That the deny policy covers the reference; that the hook ran for a call that no transcript holds; reads by scripts or unlisted routes |
| `L2-os` | Not awarded. `canary verify` tests a sandbox that it starts itself, not the session's | |

The transcript search is separate from the L levels: it is not a level and does not raise one. It is written after the level, for example `L1; transcript search clean (arguments of 6 of 6 tool calls searched)`.

| Search result | What it means |
|---|---|
| `clean` | The search looked for violations in the commits, transcripts, attached files, spec and deny log it was given, found none, and found each hook decision's call. It does not show that the author was independent, that transcripts are complete, who authored a commit, or that code was not copied |
| `not clean` | Something was found. The reasons are named |
| `incomplete` | Evidence is missing. The reasons are named |

A call that was rejected before it ran (a validation error, `File has not been read yet`, a user refusal) needs no hook decision. The audit lists these (`calls_never_run`). Read the lines marked `beside the level`: they say when no transcript call could have written the code, and which commits held code before the implementer started. A record opened or sealed by an older bathos has no log position, and gets `L1` and an `incomplete` search.

**The deny log is not tamper-evident.** It is a plain file in the store. Removing or adding a line changes what the audit finds, and `bth cleanroom policy hook-eval` writes the same entry as the hook. The audit shows that violations were looked for, not that the author was independent.

Read the level from `bth cleanroom audit`. `bth cleanroom policy evidence` does not see transcripts or the seal, so it can say `L2-hook` where the audit says `L1`. Report a level together with these limits.

## What must be in the evidence

**Everything must be accounted for.** Each session in `provenance.implementer_sessions` needs an implementer `session open` with that id or key; each segment a seal and a transcript; each hook decision up to the session's last seal, and each denial anywhere, a call in a transcript; each tool result its call; each subagent its own transcript. A session with hook decisions under the record that was never opened counts too. Anything missing gives no L2, and the search is not clean.

**A shell command that the user runs with `!`** in any transcript passed to the audit is seen by no hook, so it takes L2. Its text is searched like a call; its output is not. Run `bth` commands for the record from a separate terminal.

**What the reader does not know.** It keeps one list of the record, content-block and attachment types it understands. A transcript with any other type gets no L2 and no clean search, and the type is named. A call that the API runs itself (`server_tool_use`) is seen by no hook: `advisor` is said beside the level, every other one takes L2, and a clean search when its input does not say what it reached. A session or subagent that a transcript names as its source or its child must be collected. `system` records are not checked by subtype, and a launch that names no id has nothing to collect. A call that is in neither the transcripts nor the hook log cannot be seen.

**Known limits.** No live Claude Code session has run the hook yet: it has only been fed JSON by hand, so try one live run before quoting L2. A merge commit after the first implementer open gives `UNMAPPED_COMMIT` even if the other branch touched no declared path; audit the sealed commit in its own worktree (`git worktree add`, then `--worktree`). Text that a person pasted into the conversation is not searched.

**The implementer must not let subagents edit the declared paths**: that gives `UNDECLARED_TRANSCRIPT_EDITOR`. A session closed while a call still waits for an answer leaves that call without a decision, which takes L2.

## A broken transcript line

Claude Code sometimes writes a record that is cut off, at times with the next record on the same line. The audit and `session seal` name the file and each broken line. Complete records on the line are read; the cut one may hold a tool call, so the audit gives no L2 and no clean search, and `seal` refuses the file. If the session was still running, end it and pass the finished file. A line that was written broken cannot be repaired, and a sealed copy cannot be replaced: do the work again under a new record. Do not edit the transcript.
