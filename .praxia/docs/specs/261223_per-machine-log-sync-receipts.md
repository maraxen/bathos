---
title: Per-machine log sync with receipts
description: Pull one machine's whole run-log mirror in one step, and record what arrived so gaps are visible.
status: partial
task_id: 261223_sync-reliability-0242
date: '261223'
backlog_ids: ''
adversarial_review: ''
---
# Per-machine log sync with receipts

**Status: steps 1 to 3 approved by the owner on 2026-12-23 for 0.24.2, and built.** Step 4 is not started.
The sync bug fixes are separate (PR #285).

## Problem

A run finishes on the cluster and the local index does not know, and nothing says so. Two runs hit
this on 2026-12: `d68a7884` and `c4042377`, both finished on Engaging, both absent locally.

- Sync works per project, and needs that project to declare a remote. 23 of 43 projects declare none.
- `bth sync --run` asks the cluster's own index for the run. SLURM jobs append to the log without
  updating that index, so the likely answer is `run_not_found` (read in code, not checked on Engaging).
- No record of what arrived. A log file that was never pulled, or was pulled half-written, looks
  the same as one that does not exist.

## What we already have

The write side is already the small, atomic record log we want. Every event is one JSON line, written
once and fsynced, with a unique id that ingest uses to drop duplicates. Each is written twice: to the
project, and to `~/.bth/log-mirror/<project_id>/`, which holds every project on that machine.

The missing half is the read side: fetch all of it, and acknowledge what was received.

## Goals

1. One command brings in everything a machine recorded, for every project, with no per-project setup.
2. Missing data is reported, never silent.
3. Safe to interrupt and repeat.

**Non-goals:** changing the event format's meaning, syncing outputs, two-way log sync, a server or
daemon, git as transport (pushed copies may have no git metadata), parity ledgers (see Later).

## Design

### 1. Pull the whole mirror

```
bth sync --machine engaging      # all projects on that machine
bth sync --machine engaging --run d68a7884
```

- Source: remote `~/.bth/log-mirror/`. Destination: local `~/.bth/log-remote/<machine>/`.
- Transport: the existing `cluster.pull_path` (`myxcel pull-path`). It copies only changed files,
  keeps partial progress, and never deletes.
- Ingest gains one root kind, `machine-mirror`, listing each `<project_id>/` and `_null/<slug>/`.
  Copies that also arrive by the old route are dropped by event id.
- `--run` pulls first, then looks in the **local** index. The cluster's index is not consulted.
- `<machine>` is a myxcel profile name that is also an ssh host, so no `.bth.toml` entry is needed.

### 2. Receipts

Before pulling, list the remote files with their sizes over ssh (`find`; no `bth` needed there).
After pulling, write `~/.bth/log-remote/<machine>/receipt.json` atomically:

```json
{"v": 1, "machine": "engaging", "listed_at": "...", "completed_at": "...",
 "segments": {"<project_id>/<segment>.jsonl":
   {"remote_bytes": 18231, "local_bytes": 18231, "complete_bytes": 18231, "events": 42,
    "last_seq": 42, "gap": false, "mtime_ns": 0}},
 "problems": [{"segment": "...", "problem": "gap"}]}
```

`failed_at` and `error` are written before the pull and removed after it, so a pull that is killed reads as
unfinished. Whether the received files are indexed is read from the index itself, not from the receipt.

A segment is **received** when `local_bytes >= remote_bytes` as listed. Files still being written may
be longer by the time they are copied; that is fine, and ingest already ignores an unfinished last line.

No received copy is lost. Each local segment is hard-linked aside before the pull, and the pulled file is
accepted only if it continues that copy. Otherwise the copy goes back and the segment is reported as
shorter or changed. This does not depend on the receipt.

A problem stays reported for as long as it is true, even if the file is later removed from the machine.
There is no command to accept one: the 3,455 segments on Engaging have none. Add one if that changes.

### 3. Make lost tails visible

Sequence numbers start again in each file, so a lost final line leaves no gap to see. Each new file's
first event will carry `prev: {writer, last_seq}` for the same process's previous file. The index can
then tell "that file ended at 41" from "we only hold 40". This also covers a failed mirror write,
which today drops one event from the mirror and starts a new file. The final file of a process
that dies has no successor; a started run with no finish event is the signal there.

### 4. `bth sync --status`

```
engaging: synced 2h ago, 412 segments, 1 problem
  <project_id>/node1234.881.1.jsonl: events missing inside it
  2 lines received but not indexed (damaged or conflicting): see `bth verify`
  3 runs started over 7 days ago with no finish event: ...
```

Reads local files only, so it is instant and works offline. Exits 1 on a problem, an unfinished sync or segments not
indexed yet, not for unfinished runs or lines that were set aside,
and `bth sync --machine` prints the same summary when it ends.

### 5. First pull

Measured on Engaging's mirror on 2026-12-23 (1.66 GB, 3,455 files), importing into a copy of the local index:
pull 71 s, receipt 11 s, first import 6 to 7 minutes and 5.5 GB of memory (on a heavily loaded machine). It found 964 runs and 4,330 events that
the local index did not have. Later pulls move only new data. While the first import runs, other `bth`
commands wait up to 60 s for the index, then carry on without refreshing it; their events are not lost.

The import writes run rows one at a time, which is its largest cost. Batching that touches the fold code
and is left for later. Pre-seeding from earlier per-project pulls was dropped: the pull is not the slow part.

## Failure behaviour

| Event | Result |
|---|---|
| Pull interrupted | Files stay; receipt keeps the last completed state and marks the pull incomplete; rerun resumes |
| ssh or login failure | Exit 1, receipt unchanged |
| Machine has no mirror directory | Reported as "no log found on <machine>", exit 1 |
| Project unknown locally | Still pulled and indexed under its project id |
| Same event id, different content | Quarantined as `eid_conflict`, as today; shown in status |

## Assumptions

| Assumption | State |
|---|---|
| The mirror holds every project on the machine | verified, `runlog/writer.py:30-40` |
| Fallback writes go to the mirror too | verified, `runlog/writer.py:262` |
| Pull is incremental, resumable and never deletes | verified in myxcel source, `rsync.py:1497` |
| Ingest accepts an extra envelope field | verified, `_validate_envelope` in `runlog/ingest.py` |
| Old `bth` versions ignore `prev` when reading | unverified; same validator, check the oldest supported release |
| myxcel permits the parent `~/.bth/log-mirror/`, not only one project under it | verified by dry run on Engaging, 2026-12-23 (4 s) |
| Compute nodes write to the `~/.bth` that is pulled | verified for the 4 nodes seen in naurmalade's log |
| The two missing runs are in Engaging's mirror | verified: both present, from `run.started` to `run.finished` |

## Approaches considered

| Approach | Verdict |
|---|---|
| **Pull the machine's mirror, with receipts** | **Recommended.** Reuses the existing log, copy and dedup |
| Keep per-project sync, add remotes to every project | Leaves 23 projects to configure, and new ones to forget; still no receipts |
| Push events to a shared database or service | Needs a reachable server from compute nodes; the log would still be required for when it is down |
| Commit logs to git | Pushed copies may lack git metadata, and logs are large; fine as an optional archive |

## Acceptance

1. Runs from two projects with no configured remote, finished on a remote whose index was never
   updated, are found locally after one `bth sync --machine`.
2. Killing the pull midway, then rerunning, gives the same index as one clean pull.
3. A second pull with nothing new transfers no files and adds no events.
4. A withheld segment, a truncated segment and a hole inside a segment are each reported by
   `bth sync --status` with exit 1. A dropped mirror event starts a new file, so it needs step 4.
5. Tests use a real rsync, not a mock of its output.

## Order of work

1. Time the first ingest of the full mirror on a copy of the index. Done, see First pull.
2. Machine pull, ingest root and `--run` lookup.
3. Receipt and `bth sync --status`.
4. The `prev` link.

Steps 1 to 3 are the 0.24.2 candidate. Step 4 changes what is written, so it can wait for 0.24.3.

## Later, each with its own design

- **Smaller events.** `run.outputs_hashed` makes up most of the 2 GB of event data. Store the output
  list as a content-addressed blob, with its hash and count in the event. New events only: rewriting old
  ones would raise `eid_conflict`.
- **Update the index in place.** Each ingest copies the whole index file (208 MB here) first.
- **Parity ledgers with several writers.** One chain per writer, merged by union, each entry recording
  the other heads it had seen. PR #285 only refuses a fork; it does not let two hosts both append.
- **Resumable parity evidence pulls.** They restage from scratch each time under a 120 s limit.
