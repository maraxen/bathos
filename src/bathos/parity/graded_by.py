"""Which bathos version graded a parity record, and how that is shown (debt #4362).

A result already stores ``grader_version``. A build that is not a release (an editable or git
install) also stores ``grader_build``: the commit and whether it had uncommitted changes. Both
are facts of the grading time. A ``--verify`` replay carries them over and never computes them.

Every surface words them with :func:`graded_line`. The values can come from an imported bundle,
so only a plain version string and a hex commit are ever shown.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from bathos import runtime_info

BUILD_KEY = "grader_build"
BUILD_FIELDS = frozenset({"commit", "commit_dirty", "commit_source"})
REPORT_BUILDER_KEY = "report_built_by"
RUN_BY_KEY = "run_by"
BASE_GRADERS_KEY = "base_graded_by"
UNKNOWN_LINE = "graded by an unknown bathos version"
RUNNER_ADAPTER_NAME = "bathos-parity-runner"

_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+!_-]{0,63}")
_RECORD_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}")
_COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")


def current_build() -> dict[str, Any] | None:
    """The running build's commit facts, or ``None`` for a release.

    ``get_bathos_identity`` also reports a non-editable install from a local folder or wheel
    file as a release, so such a build records its version only.
    """
    identity = runtime_info.get_bathos_identity()
    if identity.commit_source == "wheel_release":
        return None
    return {
        "commit": identity.commit,
        "commit_dirty": identity.commit_dirty,
        "commit_source": identity.commit_source,
    }


def current_stamp(version: str) -> dict[str, Any]:
    """``{"version": ...}``, plus ``"build"`` when the running build is not a release."""
    build = current_build()
    return {"version": version, **({"build": build} if build is not None else {})}


def stamp_of(obj: Mapping[str, Any]) -> dict[str, Any] | None:
    """The grading stamp a result or report records, or ``None`` when it records no version.

    A result records ``grader_version``; a report records the grade version as
    ``generator.version``.
    """
    version = obj.get("grader_version")
    if not isinstance(version, str) or not version:
        generator = obj.get("generator")
        version = generator.get("version") if isinstance(generator, Mapping) else None
    if not isinstance(version, str) or not version:
        return None
    build = obj.get(BUILD_KEY)
    return {"version": version, **({"build": dict(build)} if isinstance(build, Mapping) else {})}


def describe(stamp: Any) -> str:
    """``0.24.1`` or ``0.24.1rc1 (commit abc1234, uncommitted changes)``; "" if unusable."""
    if not isinstance(stamp, Mapping):
        return ""
    version = stamp.get("version")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        return ""
    build = stamp.get("build")
    if not isinstance(build, Mapping):
        return version
    commit = build.get("commit")
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        return f"{version} (unreleased build, commit unknown)"
    dirty = build.get("commit_dirty")
    if dirty is True:
        return f"{version} (commit {commit[:7]}, uncommitted changes)"
    if dirty is False:
        return f"{version} (commit {commit[:7]})"
    return f"{version} (commit {commit[:7]}, uncommitted changes unknown)"


def graded_line(obj: Mapping[str, Any] | None) -> str:
    """One line for a result or report: who graded it, who built the report if different, and
    who graded the base records of a chain."""
    text = describe(stamp_of(obj)) if isinstance(obj, Mapping) else ""
    line = f"graded by bathos {text}" if text else UNKNOWN_LINE
    built = describe(obj.get(REPORT_BUILDER_KEY)) if isinstance(obj, Mapping) else ""
    if built:
        line += f"; report built by bathos {built}"
    bases = obj.get(BASE_GRADERS_KEY) if isinstance(obj, Mapping) else None
    for base in bases if isinstance(bases, list) else ():
        if not isinstance(base, Mapping):
            continue
        record_id, graded = base.get("record_id"), describe(base.get("grader"))
        if graded and isinstance(record_id, str) and _RECORD_RE.fullmatch(record_id):
            line += f"; base {record_id} graded by bathos {graded}"
    return line


def run_by_lines(report: Mapping[str, Any]) -> list[str]:
    """``run by parity-run X`` for each standalone runner version behind a report."""
    versions = report.get(RUN_BY_KEY)
    if not isinstance(versions, list):
        return []
    return [
        f"run by parity-run {v}"
        for v in versions
        if isinstance(v, str) and _VERSION_RE.fullmatch(v)
    ]
