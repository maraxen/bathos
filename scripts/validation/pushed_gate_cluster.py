"""Cluster test of the pushed-branch gate (#4272). Four short CPU jobs show what a laptop cannot.

1. the multi-line `export BTH_PUSHED_ATTESTATION=...` survives the submit path and sbatch with a
   large value (102 entries);
2. what `myxcel push` leaves on the node (`.git`, `.myxcel_provenance.json`);
3. a finding script with an import closure (a `src/` package) runs on the attestation, so does a
   wrapper given `--bth-attest`, and a wrapper without it is refused;
4. a stale copy on the node (`--no-push-first`) is refused as a mismatch;
5. a git-ignored module, submitted with `--bth-allow-unpushed-reason`, runs on the node;
6. a moved module leaves its old copy on the node, and the refusal names it.

Preconditions: this commit's bathos is installed here and on the node (`bth --version` on each),
and a myxcel remote and a CPU preset exist.

Procedure: `python scripts/validation/pushed_gate_cluster.py make --dir
<myxcel workspace>/bth-gate-scratch` (myxcel pushes the directory named after the project slug),
then follow the commands `make` prints. They use throwaway catalogs on both sides, one CPU, 2 GB,
5 minutes a job and low priority, and end with the cleanup commands. Nothing is sent to a real git remote: the scratch "origin" is a local bare
repository, and the gate reads only local remote-tracking refs.

Then record the result:

    bth run -- uv run python scripts/validation/pushed_gate_cluster.py check \\
        --logs <myxcel workspace>/bth-gate-scratch --catalog-dir <myxcel workspace>/bth-gate-scratch/node-catalog

Expected: every boolean true, and `head_match` = "claimed" for a node copy without `.git` that
has `.myxcel_provenance.json`, "none" without it. If the node has `.git`, a correct gate checks
locally and several expectations do not apply: the outcome is then "inconclusive".
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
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
import sys
import zlib
from pathlib import Path

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / "src"))

import hlp  # noqa: E402
from gatepkg import helper  # noqa: E402

value = os.environ.get("BTH_PUSHED_ATTESTATION", "")
entries = 0
if value.startswith("v1:"):
    raw = value[3:]
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    entries = len(json.loads(zlib.decompress(data))["entries"])
facts = {
    "chars": len(value),
    "entries": entries,
    "has_git": (root / ".git").exists(),
    "has_provenance": (root / ".myxcel_provenance.json").is_file(),
    "helper": helper.VERSION + hlp.VERSION,
}
print("PROBE " + json.dumps(facts), flush=True)
with open(os.environ["BTH_RESULTS_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True}, fh)
"""

# Imports a git-ignored module, which a push leaves out, so the import may fail on the node.
GENERATED = """\
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
try:
    from gatepkg import _version  # noqa: F401
except ImportError:
    pass
print("GENERATED ran", flush=True)
with open(os.environ["BTH_RESULTS_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True}, fh)
"""

PLAIN = """\
import json
import os

with open(os.environ["BTH_RESULTS_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True}, fh)
"""

# `bth submit --sbatch-arg X` appends X to `myxcel submit-job`. myxcel refuses --time as a raw
# sbatch flag, so the time limit goes through its --override.
LIMITS = " ".join(
    f"--sbatch-arg={token}"
    for token in (
        "--override=time=00:05:00",
        "--override=cpus_per_task=1",
        "--override=mem=2G",
        "--sbatch-arg=--nice=10000",
    )
)
NODE_CATALOG = "export BTH_CATALOG_DIR=$PWD/node-catalog; "


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True)


def make(directory: Path) -> int:
    """Write the scratch project, commit it and push it to a local bare origin."""
    root = directory.resolve()
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"--dir must be empty or absent: {root}")
    analysis = root / "scripts" / "analysis"
    (analysis / "extra").mkdir(parents=True)
    package = root / "src" / "gatepkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "helper.py").write_text('VERSION = "1"\n')
    (package / "_version.py").write_text('VERSION = "generated"\n')
    (analysis / "hlp.py").write_text('VERSION = "1"\n')
    (root / ".gitignore").write_text(
        ".bth/\noutputs/\nattest.args\n*.log\n_version.py\nnode-catalog/\nlocal-catalog/\n"
    )
    (root / ".bth.toml").write_text('[project]\nslug = "bth-gate-scratch"\nroot = "."\n')
    scripts = {analysis / "probe.py": PROBE, analysis / "gen.py": GENERATED}
    scripts[analysis / "wrapped.py"] = PLAIN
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
    print("\n".join(procedure(root, origin)))
    return 0


def procedure(root: Path, origin: Path) -> list[str]:
    """The commands to run, in order. Each job's output is kept as jobN.log."""
    submit = f"BTH_CATALOG_DIR=$PWD/local-catalog bth submit --wait --remote <remote> --preset <cpu-preset> {LIMITS}"
    run = NODE_CATALOG + "bth run -- python scripts/analysis/"
    job1 = f"{run}probe.py; bash job.sh; bash job_unattested.sh"
    return [
        f"cd {root}",
        "# job 1 (points 1, 2, 3). It should exit 1, on the unattested step.",
        f"{submit} $(cat attest.args) -- '{job1}'   # save the job's output as job1.log",
        "# job 2 (point 4): change an imported module, do not send it to the node",
        "echo 'VERSION = \"2\"' > src/gatepkg/helper.py",
        "git commit -q -am v2 && git push -q",
        f"{submit} --no-push-first -- '{run}probe.py'   # job2.log, should exit 1",
        "# job 3 (point 5): the one-off reason covers a git-ignored module",
        f"{submit} --bth-allow-unpushed-reason generated -- '{run}gen.py'   # job3.log",
        "# job 4 (point 6): move a module; a push never deletes, so the old copy stays",
        "git mv scripts/analysis/hlp.py src/hlp.py && git commit -q -m move && git push -q",
        f"{submit} -- '{run}probe.py'   # job4.log, should exit 1",
        "# bring the node's records back (node-catalog/ is git-ignored, so copy it explicitly):",
        "mkdir -p node-catalog",
        "myxcel pull-path <remote> <remote directory the push named>/node-catalog --dest node-catalog",
        "# then run `check`",
        "# cleanup, after `check`:",
        f"#   on the cluster: rm -rf <the remote directory the push named for {root.name}>",
        f"#   here: rm -rf {shlex.quote(str(root))} {shlex.quote(str(origin))}",
    ]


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


def evaluate(logs: list[str], catalog_dir: Path) -> dict:
    job1, job2, job3, job4 = logs
    facts = _probe_facts(job1)
    records = _records(job1, catalog_dir)
    probe = records.get("probe.py", {})
    wrapped = records.get("wrapped.py", {})
    generated = _records(job3, catalog_dir).get("gen.py", {})
    want = "claimed" if facts.get("has_provenance") else "none"
    if facts.get("has_git"):
        want = "verified"
    mismatch = "the attestation does not cover this code"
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
        "stale_refused": mismatch in job2 and "helper.py" in job2 and not _probe_facts(job2),
        "override_ran": "GENERATED ran" in job3
        and generated.get("checked_by") == "attestation"
        and generated.get("status") == "exempt",
        "moved_module_named": mismatch in job4
        and "here but not submitted" in job4
        and "hlp.py" in job4,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    mk = sub.add_parser("make")
    mk.add_argument("--dir", type=Path, required=True)
    chk = sub.add_parser("check")
    chk.add_argument("--logs", type=Path, required=True, help="directory with job1.log..job4.log")
    chk.add_argument("--catalog-dir", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "make":
        return make(args.dir)
    logs = [(args.logs / f"job{i}.log").read_text(errors="replace") for i in range(1, 5)]
    result = evaluate(logs, args.catalog_dir.expanduser())
    log.info("%s", json.dumps(result))
    out = os.environ.get("BTH_RESULTS_PATH")
    if out:
        Path(out).write_text(json.dumps(result))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
