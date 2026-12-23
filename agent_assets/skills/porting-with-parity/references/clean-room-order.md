# Clean-room order

The commands for a port whose implementer must not read the reference. `parity-report` covers grading. Check flags with `--help`.

**How this was tested.** Steps 1 to 9 ran once on a toy package. All transcripts and person judgements were **synthetic**, and the hook was fed JSON by hand. No live Claude Code hook has been exercised. The OS layer (`L2-os`) was not tested.

## Before the implementer starts

None of this can be added afterwards.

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

1. Commit an interface stub and the spec. Add `.bathos-cleanroom.toml` to `.gitignore`. `.bth.toml` needs `[project]` with `slug` and `root`.
2. `bth cleanroom spec-scan --spec SPEC.md --upstream-root <upstream> --fail-on-flags`
3. Build the registry. The config file needs `repo`. Without a drift record the parity audit fails.
   - `bth registry extract . --commit <sha> --repo <url> --config registry.toml --out surface.json`
   - `bth registry build --surface surface.json --config registry.toml`
   - `bth registry drift <registry_id> --checkout .`
4. `bth judgement add <file>.toml` for each judgement the declaration cites.
5. `bth cleanroom policy generate --record <record> --worktree <impl> --output <outside impl>/policy.toml --upstream-checkout <dir> --upstream-package <name> --upstream-url <url> --identifying-string <name> --parity-store <store> --verifier-toml-dir <dir> --write-marker`
   Repeat the upstream flags for each copy.
6. Put the policy's sha256 in `[provenance].deny_policy_sha256`, then `bth parity declare <decl> --verifier-toml <file> --require-verifier-toml`.
7. A person decides each spec flag: a judgement with step `issue_clean_room`, subject `spec_flag:<flag_id>`. Any edit to the spec changes every flag id.
8. Open the sessions, then latch:
   - `bth cleanroom session open --record <record> --role spec_author --session-id <id> --opened-by-person <name>` (and the same for `verifier`)
   - `bth cleanroom session open --record <record> --role implementer --session-id <sid> --segment 0 --worktree <impl> --prompt-author <name> --deny-policy-sha256 <sha> --spec-sha256 <sha> --opened-by-person <name>`
   - `bth cleanroom policy latch --session-id <sid> --worktree <impl>`
9. The implementer works. **Every commit carries a `Session-Id: <sid>` trailer.** After its first tool call, check that the hook recorded it, and stop if this prints nothing:

   `grep '"event":"decision"' <store>/cleanroom/deny_log.jsonl | grep '"session_id":"<sid>"'`

10. After the session has ended and made its last commit:
    - `bth cleanroom session seal <key> --record <record> --role implementer --segment 0 --transcript <file>` (seal the other roles too)
    - `bth cleanroom audit <record> --upstream-checkout <upstream> --spec SPEC.md --transcript <each other implementer transcript> --require-l3`

**Do not test the hook with a denied call in the implementer session.** The audit then fails L3: the call is either an upstream access in the transcript, or a denial that no transcript has. Test denial in a throwaway session and record.

A change to the declared paths after the seal needs a new segment, or a person's judgement on each commit.

## Changing the spec or adding components

- **Spec, before declaring:** scan again, then declare the new hash.
- **Spec, after declaring:** append the new hash to `spec_sha256` (never replace it), `bth parity amend <decl> --reason <text>`, and have a person decide the new flags. Always audit with the last declared spec.
- **If the implementer had started:** seal the current segment, then open the next one with `--segment 1` and the new hash.
- **Components added before results:** seal first, amend the paths and cells, then open a new segment. Not tested with these commands.
- **Components added after results:** use a second record with its own deny policy, its own checkout and a new implementer session. Amending the first record makes its existing results grade as not run.

## After the run: check by hand

1. Every implementer session, and every subagent it started, has a transcript in the audit.
2. The read log in the audit JSON matches those transcripts.
3. Every denial in `deny_log` is explained.
4. Read `git log` for the declared paths from before the first open. The audit does not check code that was already there.
5. A person reads the similarity flags. Copied code does not fail the audit.
6. Keep the parity store, the repository, the spec, the policy and all transcripts. The exported bundle does not carry the clean-room evidence, and a bundle whose evidence came from `parity-run` and `bth parity ingest` currently fails `bth parity import`.

Rerun `bth cleanroom audit` for any record audited with an older bathos. `bth parity audit` reads the stored audit and does not recompute it.

## What the labels show

| Label | It shows | It does not show |
|---|---|---|
| `L1` | A declaration and spec existed | That the implementer did not read upstream |
| `L2-hook` | The deny log has a probe and at least one hook decision in enforce mode | That the hook ran for every call (`bth cleanroom policy hook-eval` writes the same entry); reads by scripts or unlisted routes |
| `L3` | No violation was found in the commits, transcripts, spec and deny log the audit was given | That transcripts are complete; who authored a commit; that code was not copied |

Read the level from `bth cleanroom audit`. `bth cleanroom policy evidence` can say `L2-hook` right after a latch, with no hook decision. Report a level together with these limits.
