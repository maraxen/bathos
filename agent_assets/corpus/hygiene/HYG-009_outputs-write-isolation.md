+++
id = "HYG-009"
title = "Keep runner, SLURM, and script logs isolated from declared [outputs] roots"
severity = "error"
source_check = "check_outputs_write_isolation"
tags = ["hygiene", "outputs", "isolation", "slurm"]
see_also = ["HYG-001", "HYG-006"]
+++

Declared `[outputs] roots` are treated as the managed artifact tree for a script. Writing
runner bookkeeping (`.bth/`), catalog or lock files, redirected stdout/stderr, CLI `--log-file`
targets, `[sanity].argv_suffix` log flags, `[cluster].log_dir`, `.bth.toml [slurm].log_dir`,
or `#SBATCH --output` / `--error` paths inside a declared `[outputs]` root pollutes the
artifact directory with operational logs and risks corrupting output manifests or cleanup.

**What to do.** Keep `[outputs] roots` narrowed to dedicated result directories (such as
`outputs/<experiment>`) and direct runner, SLURM, and script logs to a separate log location
outside those roots.
