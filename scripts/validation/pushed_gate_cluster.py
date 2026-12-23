"""Cluster test of the pushed-branch gate (#4272; PR 283 review, "cluster-job test").

A laptop cannot show these six points; two short CPU jobs can:

1. the multi-line `export BTH_PUSHED_ATTESTATION=...` survives `myxcel submit-job` and sbatch,
   with a large value (102 entries);
2. what `myxcel push` leaves on the node (`.git`, `.myxcel_provenance.json`);
3. the bathos on the node knows the attestation;
4. a stale copy on the node (`--no-push-first`) is refused;
5. a wrapper script passes with `--bth-attest` and is refused without it;
6. after sync and fold the record shows `checked_by = attestation` and the right `head_match`.

Preconditions: the gate branch is installed both here and on the node (`bth --version` on
each), and a myxcel remote and preset exist for a short CPU job.

Procedure:

    python scripts/validation/pushed_gate_cluster.py make --dir /path/to/scratch/bth-gate
    # add the [remotes.<name>] / cluster settings to the scratch .bth.toml, commit, push
    # run the two `bth submit` commands that `make` prints, keep each job log
    bth sync <remote>                       # from the scratch project
    bth run -- uv run python scripts/validation/pushed_gate_cluster.py check \\
        --job1-log job1.log --job2-log job2.log --catalog-dir ~/.bth/catalog

The scratch project's "origin" is a local bare repository: the gate reads only local
remote-tracking refs, so nothing is sent to a real git remote.

Expected: every boolean true, and `head_match` = "claimed" for a node copy without `.git` that
has `.myxcel_provenance.json`, "verified" for a copy with `.git`, "none" with neither. If the
node has `.git`, job 2's old copy is itself pushed code, so it passes with
`checked_by = local`; `stale_refused` is then false and that is a finding to record.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
from pathlib import Path

log = logging.getLogger("pushed_gate_cluster")

N_EXTRA = 100  # entries attested with --bth-attest only, to make the value large

SIDECAR = """\
[experiment]
hypothesis = "pushed-gate cluster fixture"
stage_name = "validation"

[outcomes.pass]
condition = "ok"
decision = "fixture ran"

[result_schema]
ok = "bool"
"""

# Prints what the node looks like, then writes the result the sidecar asks for.
PROBE = """\
import base64
import json
import os
import zlib
from pathlib import Path

value = os.environ.get("BTH_PUSHED_ATTESTATION", "")
entries = 0
if value.startswith("v1:"):
    raw = value[3:]
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    entries = len(json.loads(zlib.decompress(data))["entries"])
root = Path(__file__).resolve().parents[2]
facts = {
    "chars": len(value),
    "entries": entries,
    "has_git": (root / ".git").exists(),
    "has_provenance": (root / ".myxcel_provenance.json").is_file(),
}
print("PROBE " + json.dumps(facts), flush=True)
with open(os.environ["BTH_RESULTS_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True}, fh)
"""

PLAIN = """\
import json
import os

with open(os.environ["BTH_RESULTS_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True}, fh)
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True)


def make(directory: Path) -> int:
    """Write the scratch project, commit it and push it to a local bare origin."""
    root = directory.resolve()
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"--dir must be empty or absent: {root}")
    analysis = root / "scripts" / "analysis"
    (analysis / "extra").mkdir(parents=True)
    (root / ".gitignore").write_text(".bth/\noutputs/\nattest.args\n*.log\n")
    (root / ".bth.toml").write_text('[project]\nslug = "bth-gate-scratch"\nroot = "."\n')
    scripts = {analysis / "probe.py": PROBE, analysis / "wrapped.py": PLAIN}
    scripts[analysis / "unattested.py"] = PLAIN
    extras = [analysis / "extra" / f"e{i:03d}.py" for i in range(N_EXTRA)]
    scripts.update(dict.fromkeys(extras, PLAIN))
    for path, body in scripts.items():
        path.write_text(body)
        path.with_name(f"{path.stem}.bth.toml").write_text(SIDECAR)
    (root / "job.sh").write_text("bth run -- python scripts/analysis/wrapped.py\n")
    (root / "job_unattested.sh").write_text("bth run -- python scripts/analysis/unattested.py\n")
    attest = [root / "scripts/analysis/wrapped.py", *extras]
    (root / "attest.args").write_text(
        " ".join(f"--bth-attest {p.relative_to(root)}" for p in attest) + "\n"
    )
    origin = root.parent / f"{root.name}.origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fixture")
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "-q", "-u", "origin", "main")
    command = "bth run -- python scripts/analysis/probe.py; bash job.sh; bash job_unattested.sh"
    print(f"cd {root}")
    print("# job 1 (points 1, 2, 3, 5, 6); it should exit 1 on the unattested step")
    print("# keep the job's stdout and stderr as job1.log")
    print(f"bth submit --wait --preset <preset> $(cat attest.args) -- '{command}'")
    print("# job 2 (point 4): change the probe, push to the local origin, do not push to the node")
    print("echo '# v2' >> scripts/analysis/probe.py")
    print("git commit -q -am v2 && git push -q")
    print(
        "bth submit --wait --preset <preset> --no-push-first -- "
        "'bth run -- python scripts/analysis/probe.py'"
    )
    return 0


def _probe_facts(text: str) -> dict:
    found = re.findall(r"^PROBE (\{.*\})$", text, flags=re.MULTILINE)
    return json.loads(found[-1]) if found else {}


def _records(text: str, catalog_dir: Path) -> dict[str, dict]:
    """script file name -> stored pushed_gate record, for every run id the job log names."""
    from bathos.query import get_run

    out: dict[str, dict] = {}
    for run_id in re.findall(r'"run_id": "([0-9a-f-]{36})"', text):
        run = get_run(run_id, catalog_dir, allow_cool_fallback=True)
        if run is None:
            continue
        meta = run.metadata if isinstance(run.metadata, dict) else json.loads(run.metadata or "{}")
        name = next((Path(a).name for a in run.argv if a.endswith(".py")), "")
        out[name] = meta.get("pushed_gate") or {}
    return out


def evaluate(job1: str, job2: str, catalog_dir: Path) -> dict:
    facts = _probe_facts(job1)
    records = _records(job1, catalog_dir)
    probe = records.get("probe.py", {})
    wrapped = records.get("wrapped.py", {})
    if facts.get("has_git"):
        want = "verified"
    else:
        want = "claimed" if facts.get("has_provenance") else "none"
    return {
        "attestation_intact": facts.get("entries") == N_EXTRA + 2 and facts.get("chars", 0) > 4000,
        "node_has_git": bool(facts.get("has_git")),
        "node_has_provenance": bool(facts.get("has_provenance")),
        "node_attested": probe.get("checked_by") == "attestation"
        and probe.get("status") == "passed",
        "wrapper_attested": wrapped.get("checked_by") == "attestation",
        "unattested_refused": "unpushed_run_code" in job1 and "unattested.py" not in records,
        "head_match": str(probe.get("head_match", "")),
        "head_match_right": probe.get("head_match") == want,
        "stale_refused": "unpushed_run_code" in job2 and not _probe_facts(job2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    mk = sub.add_parser("make")
    mk.add_argument("--dir", type=Path, required=True)
    chk = sub.add_parser("check")
    chk.add_argument("--job1-log", type=Path, required=True)
    chk.add_argument("--job2-log", type=Path, required=True)
    chk.add_argument("--catalog-dir", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "make":
        return make(args.dir)
    result = evaluate(
        args.job1_log.read_text(errors="replace"),
        args.job2_log.read_text(errors="replace"),
        args.catalog_dir.expanduser(),
    )
    log.info("%s", json.dumps(result))
    out = os.environ.get("BTH_RESULTS_PATH")
    if out:
        Path(out).write_text(json.dumps(result))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
