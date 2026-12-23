# Clean-room order

The commands for a port whose implementer must not read the reference. `parity-report` covers grading. Check flags with `--help`.

**How this was tested.** Steps 1 to 10 ran once from a cold start on a toy package and ended at `L2-hook + L3`. All transcripts and person judgements were **synthetic**, and the hook was fed JSON by hand. No live Claude Code hook has been exercised. So it is untested whether a live hook logs the same argument digest that the transcript gives; where they differ, the audit withholds L2. The reference identities in the toy declaration were invented. The OS layer (`L2-os`) was not tested.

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
2. `bth cleanroom spec-scan --spec SPEC.md --upstream-root <upstream> --fail-on-flags`. It exits 1 while there are flags. Remove what should not be in the spec; a flag that stays (a public interface name, say) is decided in step 7.
3. Build the registry, from the checkout. Write `surface.json` **outside** it: a new file inside makes drift record `not_run(dirty_checkout)`. Without a drift record the parity audit fails.
   - `bth registry extract . --commit <sha> --repo <url> --config registry.toml --out <outside impl>/surface.json`
   - `bth registry build --surface <outside impl>/surface.json --config registry.toml`
   - `bth registry drift <registry_id> --checkout .`
4. `bth judgement add <file>.toml` for each judgement the declaration cites.
5. `bth cleanroom policy generate --record <record> --worktree <impl> --output <outside impl>/policy.toml --upstream-checkout <dir> --upstream-package <name> --upstream-url <url> --identifying-string <name> --parity-store <store> --verifier-toml-dir <dir> --write-marker`
   Repeat the upstream flags for each copy.
6. Put the policy's sha256 (step 5 prints it) in `[provenance].deny_policy_sha256` (see below), then `bth parity declare <decl> --verifier-toml <file> --require-verifier-toml`.
7. A person decides each spec flag: a judgement with step `issue_clean_room`, subject `spec_flag:<flag_id>`. Any edit to the spec changes every flag id.
8. Open the sessions, then latch:
   - `bth cleanroom session open --record <record> --role spec_author --session-id <id> --upstream <upstream url> --opened-by-person <name>` (and the same for `verifier`). Without `--upstream` this stops with `record_has_no_modules` unless the declaration lists module upstreams.
   - `bth cleanroom session open --record <record> --role implementer --session-id <sid> --segment 0 --worktree <impl> --prompt-author <name> --deny-policy-sha256 <sha> --spec-sha256 <sha> --opened-by-person <name>`
   - `bth cleanroom policy latch --session-id <sid> --worktree <impl>`
9. The implementer works. **Every commit carries a `Session-Id: <sid>` trailer.** After its first tool call, check that the hook recorded it, and stop if this prints nothing:

   `grep '"event":"decision"' <store>/cleanroom/deny_log.jsonl | grep '"session_id":"<sid>"'`

10. After the session has ended and made its last commit:
    - `bth cleanroom session seal <key> --record <record> --role implementer --segment 0 --transcript <file>` (seal the other roles too)
    - `bth cleanroom audit <record> --worktree <impl> --upstream-checkout <upstream> --spec <impl>/SPEC.md --transcript <each subagent or other implementer transcript> --require-l3`

`<key>` is what `session open` printed. `--spec` and `--upstream-checkout` are required: without them L3 is withheld, and `<upstream>` must be one of the directories the deny policy denies. Do not pass `--base-commit`, `--impl-path` or `--policy`. The audit takes these from the ledger and declaration, and a different value withholds L3. It prints the values it used.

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

**Do not test the hook with a denied call in the implementer session.** The audit then fails L3: the call is either an upstream access in the transcript, or a denial that no transcript has. Test denial in a throwaway session and record.

A change to the declared paths after the seal needs a new segment, or a person's judgement on each commit. Do not amend or rebase sealed commits: the audit requires each sealed commit in the history of HEAD.

## Changing the spec or adding components

- **Spec, before declaring:** scan again, then declare the new hash.
- **Spec, after declaring:** append the new hash to `spec_sha256` (never replace it), `bth parity amend <decl> --reason <text>`, and have a person decide the new flags. Always audit with the last declared spec.
- **If the implementer had started:** seal the current segment, then open the next one with `--segment 1` and the new hash.
- **Components added before results:** seal first, amend the paths and cells, then open a new segment. Not tested with these commands.
- **Components added after results:** use a second record with its own deny policy, its own checkout and a new implementer session. Amending the first record makes its existing results grade as not run.

## After the run: check by hand

1. Every implementer session, and every subagent it started, has a transcript in the audit. The audit counts `Agent` calls against subagent transcripts, but cannot tell that a transcript is complete.
2. The read log in the audit JSON matches those transcripts.
3. Every denial in `deny_log` is explained.
4. Read `git log` for the declared paths from before the first open. The audit does not check code that was already there.
5. A person reads the similarity flags. Copied code does not fail the audit.
6. Keep the parity store, the repository, the spec, the policy and all transcripts. The exported bundle does not carry the clean-room evidence, and a bundle whose evidence came from `parity-run` and `bth parity ingest` currently fails `bth parity import`.

Rerun `bth cleanroom audit` for any record audited with an older bathos. `bth parity audit` reads the stored audit and does not recompute it.

## What the labels show

| Label | It shows | It does not show |
|---|---|---|
| `none` | The store holds no readable declaration | Anything |
| `L1` | A declaration exists. With no `NO_DECLARED_SPEC` finding, it also names a spec | That the implementer did not read upstream |
| `L2-hook` | A denied probe read, and a hook decision in enforce mode, between session open and seal, for every tool call in the collected transcripts | That the hook ran for a call that no transcript holds; reads by scripts or unlisted routes |
| `L2-os` | `L2-hook`, and a logged canary check found the denied files invisible | That no read was attempted; access outside the policy |
| `L3` (beside a level) | The audit looked for violations in the commits, transcripts, spec and deny log it was given, and found none | That the author was independent; that transcripts are complete; who authored a commit; that code was not copied |

**The deny log is not tamper-evident.** It is a plain file in the store. Removing or adding a line changes what the audit finds, and `bth cleanroom policy hook-eval` writes the same entry as the hook. The audit shows that violations were looked for, not that the author was independent.

Read the level from `bth cleanroom audit`. `bth cleanroom policy evidence` does not see transcripts or the seal, so it can say `L2-hook` where the audit says `L1`. Report a level together with these limits.
