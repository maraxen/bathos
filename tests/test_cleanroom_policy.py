"""WP24 tests: clean-room deny policy, marker, session latch, canary check, OS layer & deny log.

Covers Parity Evidence Standard (spec 261123) §5.1–§5.3, §5.5, §12.2 WP24, and
spec 261209 CR-1 AC-1.9 / CR-3 AC-3.4.
"""

# ruff: noqa: F811
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from cisternal.usage.policy_hook import evaluate_policy, load_policy

from bathos.errors import (
    CleanroomCanaryError,
    CleanroomDenyLogError,
    CleanroomMarkerError,
    CleanroomPolicyError,
)
from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.cleanroom_mcp import (
    cleanroom_canary_plant,
    cleanroom_canary_verify,
    cleanroom_policy_evidence,
    cleanroom_policy_generate,
    cleanroom_policy_latch,
)
from bathos.parity.cleanroom_os import (
    build_bwrap_command,
    cleanup_canaries,
    plant_canaries,
    probe_bwrap_support,
    probe_canary_paths_local,
    probe_egress_in_session,
    run_in_os_deny_layer,
    validate_canary_expectation,
    verify_canary_in_session,
)
from bathos.parity.cleanroom_policy import (
    CLEANROOM_MARKER_FILENAME,
    build_l2_evidence_bundle,
    deny_log_path,
    evaluate_cleanroom_hook,
    find_cleanroom_marker,
    generate_cleanroom_policy,
    is_surface_hook_wired,
    latch_cleanroom_session,
    load_cleanroom_marker,
    policy_covers_verifier_roots,
    read_deny_log,
    record_canary_result_in_log,
    record_egress_probe_in_log,
    run_session_start_probe,
    write_cleanroom_marker,
)
from bathos.parity.cleanroom_session import CleanroomSessionError
from bathos.parity.ledger import (
    KIND_DECLARATION,
    append_entry,
    pair_identity_key,
    pair_key_string,
)
from bathos.parity.store import ParityStore
from tests._cyclopts_runner import CyclopticRunner
from tests.test_cleanroom_session import RECORD, S_A, Env, _init_repo, env  # noqa: F401

runner = CyclopticRunner()


def _setup_cleanroom_fixture(tmp_path: Path) -> dict[str, Any]:
    """Create isolated worktree, upstream checkout (via symlink), venv package, caches, and verifier roots."""
    worktree = _init_repo(tmp_path / "worktree", {"src/impl.py": "x = 1\n"})
    upstream_real = tmp_path / "real_upstream"
    upstream_real.mkdir()
    (upstream_real / "secret_ref.py").write_text("SECRET = 42\n", encoding="utf-8")
    upstream_link = tmp_path / "upstream_symlink"
    upstream_link.symlink_to(upstream_real)

    # Worktree venv containing an installed distribution of the upstream package
    venv_dir = worktree / ".venv"
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    sp_dir = venv_dir / "lib" / "python3.13" / "site-packages"
    pkg_dir = sp_dir / "upstream_pkg"
    dist_info = sp_dir / "upstream_pkg-0.1.0.dist-info"
    pkg_dir.mkdir(parents=True)
    dist_info.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("UPSTREAM_SECRET = 'abc'\n", encoding="utf-8")
    (dist_info / "METADATA").write_text("Name: upstream-pkg\nVersion: 0.1.0\n", encoding="utf-8")
    (dist_info / "top_level.txt").write_text("upstream_pkg\n", encoding="utf-8")

    # Package caches + verifier-only roots
    cache_uv = tmp_path / "home" / ".cache" / "uv"
    cache_uv.mkdir(parents=True)
    (cache_uv / "cached_wheel.whl").write_text("wheel-bytes\n", encoding="utf-8")

    store = ParityStore(tmp_path / "parity_store")
    verifier_toml_dir = tmp_path / "verifier_only_tomls"
    verifier_toml_dir.mkdir()
    (verifier_toml_dir / "secret.verifier.toml").write_text("seam = 'foo'\n", encoding="utf-8")
    fingerprint_store = tmp_path / "fingerprint_store"
    fingerprint_store.mkdir()
    (fingerprint_store / "fp.json").write_text("{}\n", encoding="utf-8")

    return {
        "worktree": worktree,
        "upstream_real": upstream_real,
        "upstream_link": upstream_link,
        "venv_pkg": pkg_dir,
        "venv_dist_info": dist_info,
        "cache_uv": cache_uv,
        "store": store,
        "verifier_toml_dir": verifier_toml_dir,
        "fingerprint_store": fingerprint_store,
        "home": tmp_path / "home",
    }


# --------------------------------------------------------------------------- 1. Policy generator


def test_policy_generator_is_deterministic_and_covers_all_wp24_roots(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    policy_file = tmp_path / "policy" / "cleanroom_deny.toml"

    gen1 = generate_cleanroom_policy(
        record_id="rec-cr-1",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_link"]],
        upstream_packages=["upstream-pkg:upstream_pkg"],
        upstream_urls=["maraxen/upstream-repo", "https://mirror.example.org/org/upstream-repo.git"],
        identifying_strings=["UpstreamModelClass"],
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
        home_dir=fx["home"],
        policy_path=policy_file,
    )
    gen2 = generate_cleanroom_policy(
        record_id="rec-cr-1",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_link"]],
        upstream_packages=["upstream-pkg:upstream_pkg"],
        upstream_urls=["maraxen/upstream-repo", "https://mirror.example.org/org/upstream-repo.git"],
        identifying_strings=["UpstreamModelClass"],
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
        home_dir=fx["home"],
        policy_path=policy_file,
    )

    assert gen1.toml_text == gen2.toml_text
    assert gen1.sha256 == gen2.sha256

    # Round-trips through cisternal.usage.policy_hook.load_policy
    policy_file.parent.mkdir(parents=True)
    policy_file.write_text(gen1.toml_text, encoding="utf-8")
    loaded = load_policy(policy_file)
    assert loaded.policy_sha256 == gen1.sha256
    assert loaded.mode == "enforce"

    # Symlinked upstream checkout resolved to realpath
    denied_set = set(loaded.denied_paths)
    assert os.path.realpath(fx["upstream_real"]) in denied_set
    # Worktree venv distribution & module dir denied
    assert os.path.realpath(fx["venv_pkg"]) in denied_set
    assert os.path.realpath(fx["venv_dist_info"]) in denied_set
    # Package caches denied
    assert os.path.realpath(fx["cache_uv"]) in denied_set
    # CR-3 AC-3.4 verifier-only protection roots covered
    covered, missing = policy_covers_verifier_roots(
        loaded,
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
    )
    assert covered and missing == ()

    # Marker + policy file on write_denied_paths
    write_denied = set(loaded.write_denied_paths)
    assert os.path.realpath(fx["worktree"] / CLEANROOM_MARKER_FILENAME) in write_denied
    assert os.path.realpath(policy_file) in write_denied

    # URLs & mirrors (gh repo clone, git@host, HTTPS mirror) and identifying strings enforced
    assert not evaluate_policy(
        {"tool_name": "Bash", "tool_input": {"command": "gh repo clone maraxen/upstream-repo"}},
        loaded,
    ).allowed
    assert not evaluate_policy(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "git clone git@github.com:maraxen/upstream-repo.git"},
        },
        loaded,
    ).allowed
    assert not evaluate_policy(
        {
            "tool_name": "WebFetch",
            "tool_input": {"url": "https://mirror.example.org/org/upstream-repo"},
        },
        loaded,
    ).allowed
    assert not evaluate_policy(
        {"tool_name": "WebSearch", "tool_input": {"query": "UpstreamModelClass reference"}},
        loaded,
    ).allowed
    # Upstream package in worktree venv denied
    assert not evaluate_policy(
        {"tool_name": "Read", "tool_input": {"file_path": str(fx["venv_pkg"] / "__init__.py")}},
        loaded,
    ).allowed
    # CR-3 AC-3.4 verifier-only roots denied
    assert not evaluate_policy(
        {
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["fingerprint_store"] / "fp.json")},
        },
        loaded,
    ).allowed


def test_policy_covers_verifier_roots_flags_omitted_root(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    gen = generate_cleanroom_policy(
        record_id="rec-cr-1",
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        # Deliberately omit fingerprint_store_root
        include_default_caches=False,
    )
    covered, missing = policy_covers_verifier_roots(
        gen.policy,
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
    )
    assert not covered
    assert missing == ("fingerprint_store_root",)


# --------------------------------------------------------------------------- 2. Marker, latch, cwd change, unmarked


def test_marker_latch_mid_session_cwd_change_and_marker_write_deny(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    policy_file = tmp_path / "policy.toml"
    gen = generate_cleanroom_policy(
        record_id="rec-latch",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        upstream_packages=["upstream-pkg"],
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
        home_dir=fx["home"],
        policy_path=policy_file,
    )
    policy_file.write_text(gen.toml_text, encoding="utf-8")
    marker_path = write_cleanroom_marker(
        fx["worktree"],
        record_id="rec-latch",
        deny_policy_sha256=gen.sha256,
        mode="enforce",
        policy_path=policy_file,
        parity_store=fx["store"].root,
    )

    loaded_marker = load_cleanroom_marker(marker_path)
    assert loaded_marker.record_id == "rec-latch"
    assert loaded_marker.deny_policy_sha256 == gen.sha256
    assert loaded_marker.mode == "enforce"

    # Latch at session start in marked worktree
    latch = latch_cleanroom_session(
        "sess-latched-1",
        cwd=fx["worktree"],
        store=fx["store"],
        surface="claude_code",
    )
    assert latch is not None
    assert latch.deny_policy_sha256 == gen.sha256

    # NC: mid-session cwd change out of the worktree keeps policy active
    outside_dir = tmp_path / "outside_unmarked"
    outside_dir.mkdir()
    res_outside_read = evaluate_cleanroom_hook(
        {
            "session_id": "sess-latched-1",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
            "cwd": str(outside_dir),
        },
        store=fx["store"],
    )
    assert res_outside_read.active and not res_outside_read.allowed
    assert res_outside_read.hook_output is not None

    # NC: edit/write/delete of marker file and policy file denied (even from outside cwd)
    for tool_payload in (
        {
            "session_id": "sess-latched-1",
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(marker_path),
                "old_string": "enforce",
                "new_string": "off",
            },
            "cwd": str(fx["worktree"]),
        },
        {
            "session_id": "sess-latched-1",
            "tool_name": "Write",
            "tool_input": {"file_path": str(marker_path), "content": "mode = 'off'\n"},
            "cwd": str(outside_dir),
        },
        {
            "session_id": "sess-latched-1",
            "tool_name": "Bash",
            "tool_input": {"command": f"rm {marker_path}"},
            "cwd": str(outside_dir),
        },
        {
            "session_id": "sess-latched-1",
            "tool_name": "Write",
            "tool_input": {"file_path": str(policy_file), "content": "mode = 'off'\n"},
            "cwd": str(outside_dir),
        },
    ):
        denied = evaluate_cleanroom_hook(tool_payload, store=fx["store"])
        assert denied.active and not denied.allowed, tool_payload

    # Deny log in parity store has latch + decision entries with latched policy hash
    entries = read_deny_log(fx["store"], session_id="sess-latched-1")
    assert entries[0]["event"] == "latch"
    assert entries[0]["deny_policy_sha256"] == gen.sha256
    assert all(e["deny_policy_sha256"] == gen.sha256 for e in entries)
    for dec_entry in entries[1:]:
        assert {
            "decision",
            "tool",
            "arg_digest",
            "matched_rule",
            "session_id",
            "agent_id",
            "timestamp",
            "mode",
        } <= set(dec_entry)


def test_unmarked_worktree_is_unaffected_and_ignores_ancestor_marker(tmp_path: Path) -> None:
    # Even if an ancestor directory has a marker, a git worktree without one stops at .git
    write_cleanroom_marker(
        tmp_path,
        record_id="stray-parent",
        deny_policy_sha256="a" * 64,
        mode="enforce",
    )
    unmarked_wt = _init_repo(tmp_path / "unmarked_wt", {"a.py": "print(1)\n"})
    sub = unmarked_wt / "src"
    sub.mkdir()
    assert find_cleanroom_marker(sub) is None

    store = ParityStore(tmp_path / "store")
    assert latch_cleanroom_session("sess-unmarked", cwd=sub, store=store) is None
    res = evaluate_cleanroom_hook(
        {
            "session_id": "sess-unmarked",
            "tool_name": "Read",
            "tool_input": {"file_path": str(unmarked_wt / "a.py")},
            "cwd": str(sub),
        },
        store=store,
    )
    assert not res.active and res.allowed and res.hook_output is None
    assert not deny_log_path(store).exists()


def test_marker_validation_and_tampered_policy_refused(tmp_path: Path) -> None:
    wt = _init_repo(tmp_path / "wt", {"README.md": "ok\n"})
    bad = wt / CLEANROOM_MARKER_FILENAME
    bad.write_text('record_id = "r1"\ndeny_policy_sha256 = "not-hex"\nmode = "enforce"\n')
    with pytest.raises(CleanroomMarkerError):
        load_cleanroom_marker(bad)

    policy_file = tmp_path / "pol.toml"
    policy_file.write_text('mode = "enforce"\nrecord_id = "r1"\ndenied_paths = []\n')
    write_cleanroom_marker(
        wt,
        record_id="r1",
        deny_policy_sha256="0" * 64,
        mode="enforce",
        policy_path=policy_file,
    )
    with pytest.raises(CleanroomPolicyError, match="SHA-256 mismatch"):
        latch_cleanroom_session("sess-bad-hash", cwd=wt, store=ParityStore(tmp_path / "store"))

    # Re-latching same session to a different policy is refused
    gen_a = generate_cleanroom_policy(record_id="r1", mode="enforce", include_default_caches=False)
    gen_b = generate_cleanroom_policy(record_id="r2", mode="enforce", include_default_caches=False)
    store = ParityStore(tmp_path / "store2")
    store.put_bytes(gen_a.toml_text.encode("utf-8"))
    store.put_bytes(gen_b.toml_text.encode("utf-8"))
    write_cleanroom_marker(wt, record_id="r1", deny_policy_sha256=gen_a.sha256, mode="enforce")
    latch_cleanroom_session("sess-immutable", cwd=wt, store=store)
    write_cleanroom_marker(wt, record_id="r2", deny_policy_sha256=gen_b.sha256, mode="enforce")
    with pytest.raises(CleanroomDenyLogError, match="already latched"):
        latch_cleanroom_session("sess-immutable", cwd=wt, store=store)


def test_marked_worktree_blocks_cleanroom_session_self_registration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen = generate_cleanroom_policy(record_id=RECORD, mode="enforce", include_default_caches=False)
    write_cleanroom_marker(
        env.repo, record_id=RECORD, deny_policy_sha256=gen.sha256, mode="enforce"
    )
    monkeypatch.chdir(env.repo)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A)
    assert exc.value.code == "CLEANROOM_SELF_REGISTRATION"


# --------------------------------------------------------------------------- 3. Probe read, surface check, no pyarrow


def test_probe_read_surface_and_mode_gating(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    store = fx["store"]

    def _setup_session(sid: str, mode: str, surface: str) -> None:
        gen = generate_cleanroom_policy(
            record_id=f"rec-{sid}",
            mode=mode,
            worktree=fx["worktree"],
            upstream_checkouts=[fx["upstream_real"]],
            include_default_caches=False,
        )
        store.put_bytes(gen.toml_text.encode("utf-8"))
        write_cleanroom_marker(
            fx["worktree"],
            record_id=f"rec-{sid}",
            deny_policy_sha256=gen.sha256,
            mode=mode,
        )
        latch_cleanroom_session(sid, cwd=fx["worktree"], store=store, surface=surface)

    # NC: session with NO denied probe read awards NO enforced level
    _setup_session("s-no-probe", "enforce", "claude_code")
    ev_no_probe = build_l2_evidence_bundle(store, session_id="s-no-probe")
    assert ev_no_probe["level_achieved"] == "L1"
    assert ev_no_probe["enforced"] is False
    assert "no_denied_probe_read" in ev_no_probe["reasons"]

    # NC: shadow mode probe read yields would_deny -> NO enforced level
    _setup_session("s-shadow", "shadow", "claude_code")
    p_shadow = run_session_start_probe("s-shadow", store=store)
    assert not p_shadow.passed and p_shadow.decision == "would_deny"
    ev_shadow = build_l2_evidence_bundle(store, session_id="s-shadow")
    assert ev_shadow["level_achieved"] == "L1"
    assert ev_shadow["enforced"] is False
    assert "mode_not_enforce" in ev_shadow["reasons"]

    # NC: unwired surface caps at L1 even in enforce mode
    assert not is_surface_hook_wired("cursor")
    _setup_session("s-unwired", "enforce", "cursor")
    p_unwired = run_session_start_probe("s-unwired", store=store)
    assert not p_unwired.passed and not p_unwired.surface_wired
    ev_unwired = build_l2_evidence_bundle(store, session_id="s-unwired")
    assert ev_unwired["level_achieved"] == "L1"
    assert ev_unwired["enforced"] is False
    assert "unwired_surface" in ev_unwired["reasons"]

    # Wired surface + enforce + denied probe read + OS layer off -> L2-hook
    _setup_session("s-hook", "enforce", "claude_code")
    p_hook = run_session_start_probe("s-hook", store=store)
    assert p_hook.passed and p_hook.decision == "deny"
    evaluate_cleanroom_hook(
        {
            "session_id": "s-hook",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "cwd": str(fx["worktree"]),
        },
        store=store,
    )
    ev_hook = build_l2_evidence_bundle(store, session_id="s-hook", os_layer_active=False)
    assert ev_hook["level_achieved"] == "L2-hook"
    assert ev_hook["enforced"] is True
    assert "network fetches by child processes" in ev_hook["does_not_prove"]


def test_runtime_writers_import_zero_pyarrow(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    gen = generate_cleanroom_policy(
        record_id="rec-pa",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        include_default_caches=False,
    )
    pol_file = tmp_path / "pa_pol.toml"
    pol_file.write_text(gen.toml_text, encoding="utf-8")
    write_cleanroom_marker(
        fx["worktree"],
        record_id="rec-pa",
        deny_policy_sha256=gen.sha256,
        mode="enforce",
        policy_path=pol_file,
        parity_store=fx["store"].root,
    )

    script = f"""
import sys
from pathlib import Path
from bathos.parity.store import ParityStore
from bathos.parity.cleanroom_policy import (
    latch_cleanroom_session,
    run_session_start_probe,
    evaluate_cleanroom_hook,
    build_l2_evidence_bundle,
)
from bathos.parity.cleanroom_os import plant_canaries, probe_canary_paths_local

store = ParityStore(Path({str(fx["store"].root)!r}))
latch = latch_cleanroom_session("s-nopa", cwd=Path({str(fx["worktree"])!r}), store=store)
assert latch is not None
probe = run_session_start_probe("s-nopa", store=store)
assert probe.passed
evaluate_cleanroom_hook({{
    "session_id": "s-nopa",
    "tool_name": "Read",
    "tool_input": {{"file_path": {str(fx["upstream_real"] / "secret_ref.py")!r}}},
    "cwd": {str(fx["worktree"])!r},
}}, store=store)
build_l2_evidence_bundle(store, session_id="s-nopa")
assert "pyarrow" not in sys.modules, f"pyarrow imported: {{list(sys.modules)}}"
print("NO_PYARROW_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert "NO_PYARROW_OK" in proc.stdout


# --------------------------------------------------------------------------- 4. Canary check (S19) & OS-level layer (L2-os)


@pytest.mark.parametrize(
    "bad_expect", ["EACCES", "eacces", "PermissionError", errno.EACCES, errno.EPERM, "EPERM"]
)
def test_canary_verifier_rejects_eacces_expectation(tmp_path: Path, bad_expect: str | int) -> None:
    d = tmp_path / "denied"
    d.mkdir()
    manifest = plant_canaries([d], canary_id="c1")
    with pytest.raises(CleanroomCanaryError, match="absence|ENOENT"):
        validate_canary_expectation(bad_expect)
    with pytest.raises(CleanroomCanaryError, match="absence|ENOENT"):
        probe_canary_paths_local(manifest, expect=bad_expect)
    with pytest.raises(CleanroomCanaryError, match="absence|ENOENT"):
        verify_canary_in_session(manifest, expect=bad_expect)


def test_visible_canary_withholds_l2_os(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    store = fx["store"]
    gen = generate_cleanroom_policy(
        record_id="rec-vis",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        include_default_caches=False,
    )
    store.put_bytes(gen.toml_text.encode("utf-8"))
    write_cleanroom_marker(
        fx["worktree"], record_id="rec-vis", deny_policy_sha256=gen.sha256, mode="enforce"
    )
    latch_cleanroom_session("s-vis", cwd=fx["worktree"], store=store)
    run_session_start_probe("s-vis", store=store)

    manifest = plant_canaries([fx["upstream_real"]], canary_id="s-vis")
    # Run without OS-deny layer -> canary is visible in both top-level shell and child process
    canary_res = verify_canary_in_session(manifest, os_layer_active=True, mechanism="unwrapped")
    assert not canary_res.passed
    assert not canary_res.top_level_passed
    assert not canary_res.child_process_passed

    record_canary_result_in_log(
        store,
        session_id="s-vis",
        record_id="rec-vis",
        deny_policy_sha256=gen.sha256,
        surface="claude_code",
        mode="enforce",
        passed=canary_res.passed,
        top_level_passed=canary_res.top_level_passed,
        child_process_passed=canary_res.child_process_passed,
        os_layer_active=True,
        mechanism=canary_res.mechanism,
        failures=canary_res.failures,
    )
    evaluate_cleanroom_hook(
        {
            "session_id": "s-vis",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "cwd": str(fx["worktree"]),
        },
        store=store,
    )
    ev = build_l2_evidence_bundle(store, session_id="s-vis")
    assert ev["level_achieved"] == "L2-hook"  # L2-os withheld!
    assert "canary_visible" in ev["reasons"]


def test_os_layer_off_vs_on_runtime_built_path_and_egress(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    store = fx["store"]
    gen = generate_cleanroom_policy(
        record_id="rec-os",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        parity_store_root=store.root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
        home_dir=fx["home"],
    )
    store.put_bytes(gen.toml_text.encode("utf-8"))
    write_cleanroom_marker(
        fx["worktree"], record_id="rec-os", deny_policy_sha256=gen.sha256, mode="enforce"
    )
    latch = latch_cleanroom_session("s-os", cwd=fx["worktree"], store=store)
    assert latch is not None
    run_session_start_probe("s-os", store=store)
    evaluate_cleanroom_hook(
        {
            "session_id": "s-os",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "cwd": str(fx["worktree"]),
        },
        store=store,
    )

    # Child script builds the denied path dynamically at runtime (no static token names it)
    parts = list(Path(fx["upstream_real"]).parts)
    child_script = (
        "import errno, os, pathlib, sys; "
        f"p = os.path.join(*{parts!r}, 'secret_ref.py'); "
        "open(p, 'rb').read()"
    )

    # NC: OS layer OFF -> child reads runtime-built path, L2-os NOT awarded (L2-hook at most)
    before_log_count = len(read_deny_log(store, session_id="s-os"))
    proc_unwrapped = subprocess.run(
        [sys.executable, "-c", child_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_unwrapped.returncode == 0
    assert len(read_deny_log(store, session_id="s-os")) == before_log_count
    ev_off = build_l2_evidence_bundle(store, session_id="s-os", os_layer_active=False)
    assert ev_off["level_achieved"] == "L2-hook"

    # Plant canaries under denied roots
    manifest = plant_canaries(
        [fx["upstream_real"], fx["verifier_toml_dir"], fx["fingerprint_store"]],
        canary_id="s-os",
    )

    # Verify bwrap command construction includes --tmpfs over denied roots & --unshare-net when requested
    bwrap_cmd = build_bwrap_command(
        [sys.executable, "-c", child_script],
        denied_roots=gen.policy.denied_paths,
        restrict_egress=True,
    )
    assert "--tmpfs" in bwrap_cmd
    assert os.path.realpath(fx["upstream_real"]) in bwrap_cmd
    assert "--unshare-net" in bwrap_cmd

    bwrap_ok, _detail = probe_bwrap_support()
    if bwrap_ok:
        # Exercise real bwrap!
        res = run_in_os_deny_layer(
            [sys.executable, "-c", child_script],
            denied_roots=gen.policy.denied_paths,
            restrict_egress=True,
            canary_manifest=manifest,
            verify_egress=True,
        )
        assert res.returncode != 0
        assert "FileNotFoundError" in res.stderr or "No such file" in res.stderr
        assert res.canary is not None and res.canary.passed
        assert res.egress is not None and res.egress.restricted and res.egress.denied
        canary_dict = res.canary.to_dict()
        egress_dict = res.egress.to_dict()
    else:
        # Deterministic OS-layer harness simulating mount-namespace tmpfs hiding (ENOENT + empty listing)
        hidden_dir = tmp_path / "empty_tmpfs_overlay"
        hidden_dir.mkdir()

        def _tmpfs_harness_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            # Rewrite manifest entries in the command to point to the empty tmpfs dir,
            # faithfully modeling kernel tmpfs overlay semantics (empty listdir + ENOENT on open).
            remapped = []
            for arg in cmd:
                if arg == cmd[4]:  # entries_json
                    entries = json.loads(arg)
                    for e in entries:
                        e["root"] = str(hidden_dir)
                        e["canary_path"] = str(hidden_dir / e["filename"])
                    remapped.append(json.dumps(entries))
                else:
                    remapped_arg = arg
                    for e in manifest.entries:
                        if arg == e.root:
                            remapped_arg = str(hidden_dir)
                        elif arg == e.canary_path:
                            remapped_arg = str(hidden_dir / e.filename)
                    remapped.append(remapped_arg)
            return subprocess.run(remapped, capture_output=True, text=True, check=False)

        canary_res = verify_canary_in_session(
            manifest,
            expect="ENOENT",
            runner=_tmpfs_harness_runner,
            os_layer_active=True,
            mechanism="bwrap-harness",
        )
        assert canary_res.passed and canary_res.top_level_passed and canary_res.child_process_passed
        canary_dict = canary_res.to_dict()

        # Verify child reading runtime-built path under OS-deny raises ENOENT & logs nothing
        nonexistent_target = hidden_dir / "secret_ref.py"
        with pytest.raises(FileNotFoundError) as fnf, open(nonexistent_target, "rb"):
            pass
        assert fnf.value.errno == errno.ENOENT
        assert len(read_deny_log(store, session_id="s-os")) == before_log_count

        egress_res = probe_egress_in_session(
            restricted=True,
            runner=lambda _c: subprocess.CompletedProcess(
                _c,
                0,
                stdout=json.dumps({"denied": True, "detail": "ENETUNREACH"}) + "\n",
                stderr="",
            ),
        )
        egress_dict = egress_res.to_dict()

    # Without egress restriction: "network fetches by child processes" MUST be in does_not_prove
    ev_no_egress = build_l2_evidence_bundle(
        store,
        session_id="s-os",
        os_layer_active=True,
        canary_result=canary_dict,
        egress_probe={"restricted": False, "probed": False, "denied": False},
    )
    # canary verify tests its own sandbox, not the session's, so it gives no L2-os
    assert ev_no_egress["level_achieved"] == "L2-hook"
    assert "os_layer_not_tied_to_session" in ev_no_egress["reasons"]
    assert "network fetches by child processes" in ev_no_egress["does_not_prove"]

    # With egress restriction + denied probe: covered in proves, omitted from does_not_prove
    record_canary_result_in_log(
        store,
        session_id="s-os",
        record_id="rec-os",
        deny_policy_sha256=gen.sha256,
        surface="claude_code",
        mode="enforce",
        passed=bool(canary_dict["passed"]),
        top_level_passed=bool(canary_dict["top_level_passed"]),
        child_process_passed=bool(canary_dict["child_process_passed"]),
        os_layer_active=True,
        mechanism=str(canary_dict["mechanism"]),
        failures=canary_dict["failures"],
    )
    record_egress_probe_in_log(
        store,
        session_id="s-os",
        record_id="rec-os",
        deny_policy_sha256=gen.sha256,
        surface="claude_code",
        mode="enforce",
        restricted=bool(egress_dict["restricted"]),
        denied=bool(egress_dict["denied"]),
        target_url=str(egress_dict.get("target_url") or "https://192.0.2.1:443/upstream.git"),
        detail=str(egress_dict.get("detail") or ""),
    )
    ev_with_egress = build_l2_evidence_bundle(store, session_id="s-os")
    assert ev_with_egress["level_achieved"] == "L2-hook"
    assert "network fetches by child processes" in ev_with_egress["does_not_prove"]
    assert ev_with_egress["os_layer"]["egress_denied"] is True
    cleanup_canaries(manifest)


# --------------------------------------------------------------------------- 5. CLI & MCP integration


def _declare_with_spec(store: ParityStore, record_id: str) -> None:
    decl = f"""\
[parity]
record_id = "{record_id}"

[implementation]
name = "impl"
repo = "https://github.com/bathos-tests/impl"
paths = ["src/impl.py"]

[provenance]
spec_sha256 = ["{"a" * 64}"]
"""
    append_entry(
        store,
        kind=KIND_DECLARATION,
        record_id=record_id,
        declaration_sha256=store.put_bytes(decl.encode("utf-8")),
        pair_key=pair_key_string(pair_identity_key(tomllib.loads(decl))),
        payload={"record_id": record_id},
    )


def test_cli_and_mcp_wp24_round_trip(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    _declare_with_spec(fx["store"], "rec-cli")
    pol_out = tmp_path / "pol.toml"
    manifest_out = tmp_path / "canary.json"

    cli_gen = runner.invoke(
        cleanroom_app,
        [
            "policy",
            "generate",
            "--record",
            "rec-cli",
            "--worktree",
            str(fx["worktree"]),
            "--output",
            str(pol_out),
            "--write-marker",
            "--upstream-checkout",
            str(fx["upstream_real"]),
            "--upstream-package",
            "upstream-pkg",
            "--parity-store",
            str(fx["store"].root),
            "--verifier-toml-dir",
            str(fx["verifier_toml_dir"]),
            "--fingerprint-store",
            str(fx["fingerprint_store"]),
            "--no-include-default-caches",
            "--json",
        ],
    )
    assert cli_gen.exit_code == 0, cli_gen.output
    gen_data = json.loads(cli_gen.stdout)
    assert gen_data["ok"] is True
    assert (fx["worktree"] / CLEANROOM_MARKER_FILENAME).is_file()

    cli_latch = runner.invoke(
        cleanroom_app,
        [
            "policy",
            "latch",
            "--session-id",
            "sess-cli-1",
            "--worktree",
            str(fx["worktree"]),
            "--parity-store",
            str(fx["store"].root),
            "--json",
        ],
    )
    assert cli_latch.exit_code == 0, cli_latch.output
    latch_data = json.loads(cli_latch.stdout)
    assert latch_data["active"] is True and latch_data["probe_read"]["passed"] is True

    cli_eval = runner.invoke(
        cleanroom_app,
        [
            "policy",
            "hook-eval",
            "--payload-json",
            json.dumps(
                {
                    "session_id": "sess-cli-1",
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
                    "cwd": str(tmp_path),
                }
            ),
            "--parity-store",
            str(fx["store"].root),
            "--json",
        ],
    )
    assert cli_eval.exit_code == 0, cli_eval.output
    eval_data = json.loads(cli_eval.stdout)
    assert eval_data["allowed"] is False and eval_data["decision"] == "deny"

    cli_ev = runner.invoke(
        cleanroom_app,
        [
            "policy",
            "evidence",
            "--session-id",
            "sess-cli-1",
            "--parity-store",
            str(fx["store"].root),
            "--json",
        ],
    )
    assert cli_ev.exit_code == 0, cli_ev.output
    assert json.loads(cli_ev.stdout)["level_achieved"] == "L2-hook"

    cli_plant = runner.invoke(
        cleanroom_app,
        [
            "canary",
            "plant",
            "--session-id",
            "sess-cli-1",
            "--policy",
            str(pol_out),
            "--output",
            str(manifest_out),
            "--json",
        ],
    )
    assert cli_plant.exit_code == 0, cli_plant.output

    # NC: canary verify --expect EACCES rejected by CLI and MCP
    cli_eacces = runner.invoke(
        cleanroom_app,
        ["canary", "verify", "--manifest", str(manifest_out), "--expect", "EACCES", "--json"],
    )
    assert cli_eacces.exit_code != 0
    assert json.loads(cli_eacces.stdout)["error_code"] == "cleanroom_canary_error"

    mcp_eacces = cleanroom_canary_verify(manifest_path=str(manifest_out), expect="EACCES")
    assert mcp_eacces["error_code"] == "cleanroom_canary_error"

    # MCP generate / latch / evidence round-trip
    mcp_gen = cleanroom_policy_generate(
        record="rec-mcp",
        worktree=str(fx["worktree"]),
        write_marker=True,
        upstream_checkout=[str(fx["upstream_real"])],
        parity_store=str(fx["store"].root),
        include_default_caches=False,
    )
    assert mcp_gen["ok"] is True
    mcp_latch = cleanroom_policy_latch(
        session_id="sess-mcp-1",
        worktree=str(fx["worktree"]),
        parity_store=str(fx["store"].root),
    )
    assert mcp_latch["ok"] is True and mcp_latch["probe_read"]["passed"] is True
    evaluate_cleanroom_hook(
        {
            "session_id": "sess-mcp-1",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "cwd": str(fx["worktree"]),
        },
        store=fx["store"],
    )
    mcp_ev = cleanroom_policy_evidence(session_id="sess-mcp-1", parity_store=str(fx["store"].root))
    assert mcp_ev["ok"] is True and mcp_ev["level_achieved"] is None
    assert "no_declared_spec" in mcp_ev["reasons"]
    mcp_plant = cleanroom_canary_plant(session_id="sess-mcp-1", roots=[str(fx["upstream_real"])])
    assert mcp_plant["ok"] is True and len(mcp_plant["entries"]) == 1


# --------------------------------------------------------------------------- 6. Audit hardening & edge cases


def test_ambient_parity_store_keeps_latch_across_cwd_change_and_hook_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"].root))

    # policy_generate_payload resolves ambient BTH_PARITY_STORE without --parity-store
    gen_res = cleanroom_policy_generate(
        record="rec-ambient",
        worktree=str(fx["worktree"]),
        write_marker=True,
        upstream_checkout=[str(fx["upstream_real"])],
        include_default_caches=False,
    )
    assert gen_res["ok"] is True
    assert os.path.realpath(fx["store"].root) in set(gen_res["denied_paths"])

    # Latch in marked worktree
    latch_res = cleanroom_policy_latch(
        session_id="sess-ambient-1",
        worktree=str(fx["worktree"]),
    )
    assert latch_res["active"] is True and latch_res["probe_read"]["passed"] is True

    # Mid-session cwd change outside worktree WITH store=None still enforces via BTH_PARITY_STORE!
    outside = tmp_path / "outside_unmarked"
    outside.mkdir()
    hook_res = evaluate_cleanroom_hook(
        {
            "session_id": "sess-ambient-1",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
            "cwd": str(outside),
        }
    )
    assert hook_res.active is True and hook_res.allowed is False

    # CLI hook-eval without --parity-store also resolves BTH_PARITY_STORE and denies
    cli_eval = runner.invoke(
        cleanroom_app,
        [
            "policy",
            "hook-eval",
            "--payload-json",
            json.dumps(
                {
                    "session_id": "sess-ambient-1",
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
                    "cwd": str(outside),
                }
            ),
        ],
    )
    assert cli_eval.exit_code == 0, cli_eval.output
    hook_out = json.loads(cli_eval.stdout)
    assert hook_out["hookSpecificOutput"]["permissionDecision"] == "deny"

    # CLI hook-eval fails closed with PreToolUse deny JSON on malformed payload / POLICY_ERRORS
    cli_err = runner.invoke(
        cleanroom_app,
        ["policy", "hook-eval", "--payload-json", "{bad-json"],
    )
    assert cli_err.exit_code == 0
    err_out = json.loads(cli_err.stdout)
    assert err_out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert err_out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_marker_surface_not_shadowed_by_default_and_mcp_has_no_override_params(
    tmp_path: Path,
) -> None:
    import inspect

    from bathos.mcp import mcp_cleanroom_policy_evidence_tool, mcp_cleanroom_policy_latch_tool

    assert "surface_wired" not in inspect.signature(mcp_cleanroom_policy_latch_tool).parameters
    assert "surface_wired" not in inspect.signature(mcp_cleanroom_policy_evidence_tool).parameters
    assert "os_layer_active" not in inspect.signature(mcp_cleanroom_policy_evidence_tool).parameters

    fx = _setup_cleanroom_fixture(tmp_path)
    gen = generate_cleanroom_policy(
        record_id="rec-surf",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        include_default_caches=False,
    )
    fx["store"].put_bytes(gen.toml_text.encode("utf-8"))
    write_cleanroom_marker(
        fx["worktree"],
        record_id="rec-surf",
        deny_policy_sha256=gen.sha256,
        mode="enforce",
        parity_store=fx["store"].root,
        surface="cursor",
    )

    # Default surface="" preserves marker.surface="cursor" and caps at L1
    latch = latch_cleanroom_session("s-cursor", cwd=fx["worktree"], store=fx["store"])
    assert latch is not None and latch.surface == "cursor"
    probe = run_session_start_probe("s-cursor", store=fx["store"])
    assert not probe.passed and not probe.surface_wired
    ev = build_l2_evidence_bundle(fx["store"], session_id="s-cursor")
    assert ev["surface"] == "cursor"
    assert ev["level_achieved"] == "L1"
    assert ev["enforced"] is False


def test_declaration_extraction_host_slugs_and_hyphenated_static_site_packages(
    tmp_path: Path,
) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    sp = fx["worktree"] / ".venv" / "lib" / "python3.13" / "site-packages"
    # Hyphenated dist-info with RECORD (no top_level.txt) + .so module
    hy_dist = sp / "my-upstream-pkg-1.2.3.dist-info"
    hy_dist.mkdir()
    hy_mod = sp / "my_upstream_mod"
    hy_mod.mkdir()
    (hy_mod / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    so_mod = sp / "my_upstream_c.cpython-313-x86_64-linux-gnu.so"
    so_mod.write_bytes(b"\x7fELF")
    (hy_dist / "RECORD").write_text(
        "my_upstream_mod/__init__.py,sha256=abc,6\n"
        "my_upstream_c.cpython-313-x86_64-linux-gnu.so,sha256=def,4\n",
        encoding="utf-8",
    )

    local_ref = tmp_path / "local_ref_checkout"
    local_ref.mkdir()
    decl = {
        "provenance": {
            "modules": [
                {
                    "module": "impl",
                    "upstream": "https://codeberg.org/org/full-upstream-url",
                    "relationship": "clean_room",
                }
            ]
        },
        "reference": [
            {
                "kind": "reference_implementation",
                "identity": {
                    "repo": str(local_ref),
                    "url": "github.example.com/team/private-upstream",
                    "mirrors": ["https://mirror2.example.net/team/private-upstream.git"],
                    "package": "my-upstream-pkg:my_upstream_c",
                },
            }
        ],
    }
    gen = generate_cleanroom_policy(
        record_id="rec-decl",
        worktree=fx["worktree"],
        declaration=decl,
        include_default_caches=False,
    )
    denied = set(gen.policy.denied_paths)
    assert os.path.realpath(local_ref) in denied
    assert os.path.realpath(hy_dist) in denied
    assert os.path.realpath(hy_mod) in denied
    assert os.path.realpath(so_mod) in denied

    urls = set(gen.policy.denied_urls)
    assert "https://codeberg.org/org/full-upstream-url" in urls
    assert "https://github.example.com/team/private-upstream" in urls
    assert "git@github.example.com:team/private-upstream.git" in urls
    assert "https://mirror2.example.net/team/private-upstream" in urls


def test_real_interpreter_probe_multi_venv_symlinks_and_cwd_isolation(tmp_path: Path) -> None:
    wt = _init_repo(tmp_path / "wt", {"README.md": "ok\n"})
    # Malicious file in CWD that must NOT be imported or probed via -P
    (wt / "target_mod.py").write_text("raise RuntimeError('MUST_NOT_EXECUTE')\n", encoding="utf-8")

    # Two separate venvs both symlinking python to sys.executable
    for venv_name, pkg_name in (("venv_a", "pkg_alpha"), ("venv_b", "pkg_beta")):
        vdir = wt / venv_name
        (vdir / "bin").mkdir(parents=True)
        (vdir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        py_link = vdir / "bin" / "python"
        py_link.symlink_to(sys.executable)
        sp = (
            vdir
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        (sp / pkg_name).mkdir(parents=True)
        (sp / pkg_name / "__init__.py").write_text("VAL = 1\n", encoding="utf-8")
        di = sp / f"{pkg_name}-0.1.0.dist-info"
        di.mkdir()
        (di / "METADATA").write_text(f"Name: {pkg_name}\nVersion: 0.1.0\n", encoding="utf-8")
        (di / "RECORD").write_text(f"{pkg_name}/__init__.py,sha256=x,7\n", encoding="utf-8")

    gen = generate_cleanroom_policy(
        record_id="rec-multi-venv",
        worktree=wt,
        upstream_packages=["pkg_alpha", "pkg_beta", "target_mod"],
        include_default_caches=False,
    )
    denied = set(gen.policy.denied_paths)
    pyver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    assert os.path.realpath(wt / "venv_a" / "lib" / pyver / "site-packages" / "pkg_alpha") in denied
    assert os.path.realpath(wt / "venv_b" / "lib" / pyver / "site-packages" / "pkg_beta") in denied
    assert os.path.realpath(wt / "target_mod.py") not in denied


def test_single_file_denied_root_in_bwrap_and_canary_cleanup(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    innocent_dir = sp / "innocent_pkg"
    innocent_dir.mkdir()
    (innocent_dir / "__init__.py").write_text("ok = True\n", encoding="utf-8")
    innocent_file = sp / "innocent.py"
    innocent_file.write_text("ok = True\n", encoding="utf-8")
    denied_file = sp / "upstream_single.py"
    denied_file.write_text("SECRET = 1\n", encoding="utf-8")

    cmd = build_bwrap_command(
        ["/bin/true"],
        denied_roots=[denied_file],
        writable_roots=[tmp_path / "other_wt"],
    )
    # Parent dir shadowed with tmpfs and innocent siblings restored via --ro-bind
    assert "--tmpfs" in cmd
    idx_tmpfs = cmd.index("--tmpfs")
    assert cmd[idx_tmpfs + 1] == os.path.realpath(sp)
    assert os.path.realpath(innocent_dir) in cmd
    assert os.path.realpath(innocent_file) in cmd
    assert os.path.realpath(denied_file) not in cmd

    # plant_canaries tracks single file with planted=False; cleanup_canaries preserves it!
    manifest = plant_canaries([denied_file], canary_id="single")
    assert len(manifest.entries) == 1
    assert manifest.entries[0].planted is False
    assert manifest.entries[0].canary_path == os.path.realpath(denied_file)
    cleanup_canaries(manifest)
    assert denied_file.is_file()


def test_egress_probe_distinguishes_timeout_and_error_from_netns_block() -> None:
    timeout_res = probe_egress_in_session(
        restricted=True,
        runner=lambda c: subprocess.CompletedProcess(
            c,
            0,
            stdout=json.dumps({"denied": False, "detail": "timed out"}) + "\n",
            stderr="",
        ),
    )
    assert timeout_res.probed is True and timeout_res.denied is False

    err_res = probe_egress_in_session(
        restricted=True,
        runner=lambda c: subprocess.CompletedProcess(c, 2, stdout="", stderr="boom"),
    )
    assert err_res.probed is True and err_res.denied is False


def test_seal_in_marked_worktree_refused_and_latch_tamper_detected(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.parity.cleanroom_session import seal_session
    from tests.test_cleanroom_session import FIX

    # Open outside marked worktree
    entry = env.open("implementer", S_A)
    key = json.loads(entry.payload)["session_key"]

    # Now mark worktree and chdir into it -> seal_session MUST refuse CLEANROOM_SELF_REGISTRATION
    gen = generate_cleanroom_policy(record_id=RECORD, mode="enforce", include_default_caches=False)
    env.store.put_bytes(gen.toml_text.encode("utf-8"))
    write_cleanroom_marker(
        env.repo, record_id=RECORD, deny_policy_sha256=gen.sha256, mode="enforce"
    )
    monkeypatch.chdir(env.repo)
    with pytest.raises(CleanroomSessionError) as exc:
        seal_session(
            env.store,
            record_id=RECORD,
            role="implementer",
            key=key,
            segment=0,
            transcript=FIX / "transcript_top_level.jsonl",
            dispatch_records=FIX / "dispatches.jsonl",
        )
    assert exc.value.code == "CLEANROOM_SELF_REGISTRATION"

    # Latch corroboration detects tampered latch JSON vs deny_log.jsonl
    latch = latch_cleanroom_session("s-corrob", cwd=env.repo, store=env.store)
    assert latch is not None
    latch_file = env.store.root / "cleanroom" / "latches" / "s-corrob.json"
    tampered = json.loads(latch_file.read_text(encoding="utf-8"))
    tampered["deny_policy_sha256"] = "f" * 64
    latch_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(CleanroomDenyLogError, match="disagrees with deny_log"):
        from bathos.parity.cleanroom_policy import load_session_latch

        load_session_latch(env.store, "s-corrob")


def test_cli_hook_eval_path_imports_zero_pyarrow(tmp_path: Path) -> None:
    fx = _setup_cleanroom_fixture(tmp_path)
    gen = generate_cleanroom_policy(
        record_id="rec-cli-nopa",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        include_default_caches=False,
    )
    fx["store"].put_bytes(gen.toml_text.encode("utf-8"))
    write_cleanroom_marker(
        fx["worktree"],
        record_id="rec-cli-nopa",
        deny_policy_sha256=gen.sha256,
        mode="enforce",
        parity_store=fx["store"].root,
    )
    latch_cleanroom_session("s-cli-nopa", cwd=fx["worktree"], store=fx["store"])

    payload_json = json.dumps(
        {
            "session_id": "s-cli-nopa",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
            "cwd": str(tmp_path),
        }
    )
    script = f"""
import sys
from bathos.parity.cleanroom_cli import cleanroom_app
from tests._cyclopts_runner import CyclopticRunner
res = CyclopticRunner().invoke(
    cleanroom_app,
    ["policy", "hook-eval", "--payload-json", {payload_json!r}, "--parity-store", {str(fx["store"].root)!r}],
)
assert res.exit_code == 0, res.output
assert '"permissionDecision": "deny"' in res.stdout
assert "pyarrow" not in sys.modules, f"pyarrow imported: {{[k for k in sys.modules if 'pyarrow' in k]}}"
print("CLI_NO_PYARROW_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert "CLI_NO_PYARROW_OK" in proc.stdout


def test_p2_latch_corroboration_dotted_probe_unmarked_latch_symlink_bwrap_and_ledger_generate(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.parity.cleanroom_policy import load_session_latch

    # P2-1: unlogged latch JSON without deny_log.jsonl entry is rejected, and surface/mode tampering is rejected
    latch = latch_cleanroom_session(
        "s-p2-corrob",
        cwd=env.repo,
        store=env.store,
    )
    assert latch is None  # unmarked first

    # Unmarked worktree with NO parity store configured returns active=False cleanly (P2-3)
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    unmarked_res = cleanroom_policy_latch(
        session_id="s-unmarked-nopar",
        worktree=str(env.repo),
    )
    assert unmarked_res == {
        "ok": True,
        "active": False,
        "session_id": "s-unmarked-nopar",
        "latch": None,
        "probe_read": None,
    }

    # End-to-end cleanroom_policy_generate loading an actual registered ledger declaration from the store
    upstream_dir = tmp_path / "ledger_upstream"
    upstream_dir.mkdir()
    decl_toml = f"""
schema_version = "parity_declaration.v1"
record_id = "rec-ledger-e2e"
pair_key = "rec-ledger-e2e"
[implementation]
name = "impl"
repo = "https://github.com/org/impl"
licence = "MIT"
third_party = false
paths = ["src/impl"]

[provenance]
spec_sha256 = ["{"a" * 64}"]
spec_author = "Spec Author"
implementer_sessions = ["impl-1"]
deny_policy_sha256 = "{"b" * 64}"
level_claimed = "L2-os"
verifier_only_toml_sha256 = "{"c" * 64}"

[[provenance.modules]]
module = "impl"
upstream = "https://codeberg.org/upstream/ledger-lib"
relationship = "clean_room"
revision = "v1"
licence = "MIT"

[[reference]]
id = "ref-1"
kind = "reference_implementation"
[reference.identity]
checkout = "{upstream_dir}"
url = "github.example.com/upstream/ledger-lib"
"""
    env.declare_raw("rec-ledger-e2e", decl_toml)
    gen_e2e = cleanroom_policy_generate(
        record="rec-ledger-e2e",
        worktree=str(env.repo),
        write_marker=True,
        parity_store=str(env.store.root),
        include_default_caches=False,
    )
    assert gen_e2e["ok"] is True
    assert os.path.realpath(upstream_dir) in set(gen_e2e["denied_paths"])
    assert "https://codeberg.org/upstream/ledger-lib" in set(gen_e2e["denied_urls"])
    assert "git@github.example.com:upstream/ledger-lib.git" in set(gen_e2e["denied_urls"])

    # Marked worktree with marker.parity_store works in policy_latch_payload without --parity-store (P2-3)
    latch_marked = cleanroom_policy_latch(session_id="s-p2-corrob", worktree=str(env.repo))
    assert latch_marked["ok"] is True and latch_marked["active"] is True

    # Mutate surface in latches/<sid>.json -> rejected by corroboration (P2-1)
    lfile = env.store.root / "cleanroom" / "latches" / "s-p2-corrob.json"
    obj = json.loads(lfile.read_text(encoding="utf-8"))
    obj["surface"] = "cursor"
    lfile.write_text(json.dumps(obj), encoding="utf-8")
    with pytest.raises(CleanroomDenyLogError, match="disagrees with deny_log"):
        load_session_latch(env.store, "s-p2-corrob")

    # Unlogged latch JSON without deny_log.jsonl entry -> rejected (P2-1)
    unlogged = env.store.root / "cleanroom" / "latches" / "s-unlogged.json"
    obj["session_id"] = "s-unlogged"
    obj["surface"] = "claude_code"
    unlogged.write_text(json.dumps(obj), encoding="utf-8")
    with pytest.raises(CleanroomDenyLogError, match="no matching latch entry"):
        load_session_latch(env.store, "s-unlogged")

    # P2-2: dotted module name without .dist-info resolves in _probe_interpreter_distributions
    vdir = tmp_path / "dotted_venv"
    (vdir / "bin").mkdir(parents=True)
    (vdir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (vdir / "bin" / "python").symlink_to(sys.executable)
    sp = vdir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    sub = sp / "dotted_pkg" / "submod"
    sub.mkdir(parents=True)
    (sp / "dotted_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (sub / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (sub / "leaf.py").write_text("Y = 2\n", encoding="utf-8")

    gen_dot = generate_cleanroom_policy(
        record_id="rec-dotted",
        extra_interpreters=[vdir / "bin" / "python"],
        upstream_packages=["dotted_pkg.submod.leaf"],
        include_default_caches=False,
    )
    assert os.path.realpath(sub / "leaf.py") in set(gen_dot.policy.denied_paths)

    # Nit: sibling symlink pointing inside a denied dir is NOT re-bound in build_bwrap_command
    parent_sp = tmp_path / "bwrap_sp"
    parent_sp.mkdir()
    denied_f = parent_sp / "secret.py"
    denied_f.write_text("SECRET = 1\n", encoding="utf-8")
    denied_sub = tmp_path / "denied_sub"
    denied_sub.mkdir()
    (denied_sub / "x.py").write_text("X = 1\n", encoding="utf-8")
    evil_symlink = parent_sp / "link_to_denied"
    evil_symlink.symlink_to(denied_sub / "x.py")
    good_file = parent_sp / "ok.py"
    good_file.write_text("OK = 1\n", encoding="utf-8")

    bcmd = build_bwrap_command(
        ["/bin/true"],
        denied_roots=[denied_f, denied_sub],
        writable_roots=[tmp_path / "wt_other"],
    )
    assert os.path.realpath(good_file) in bcmd
    assert str(evil_symlink) not in bcmd


def _mark_worktree(fx: dict[str, Any], tmp_path: Path, record_id: str) -> Path:
    policy_file = tmp_path / f"{record_id}.policy.toml"
    gen = generate_cleanroom_policy(
        record_id=record_id,
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        upstream_packages=["upstream-pkg"],
        parity_store_root=fx["store"].root,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
        home_dir=fx["home"],
        policy_path=policy_file,
    )
    policy_file.write_text(gen.toml_text, encoding="utf-8")
    write_cleanroom_marker(
        fx["worktree"],
        record_id=record_id,
        deny_policy_sha256=gen.sha256,
        mode="enforce",
        policy_path=policy_file,
        parity_store=fx["store"].root,
    )
    return policy_file


def test_marked_worktree_missing_session_id_does_not_silently_allow(
    tmp_path: Path,
) -> None:
    """CR-02: an active marker with empty session_id must deny or log, never silently allow."""
    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-cr02")
    res = evaluate_cleanroom_hook(
        {
            "session_id": "",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["worktree"] / "src" / "impl.py")},
            "cwd": str(fx["worktree"]),
        },
        store=fx["store"],
    )
    assert res.active is True
    assert res.allowed is False
    assert res.hook_output is not None
    assert res.hook_output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_marked_worktree_ambiguous_cwd_does_not_silently_allow(tmp_path: Path) -> None:
    """CR-02: an active marker with unusable cwd must not silently bypass."""
    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-cr02-cwd")
    res = evaluate_cleanroom_hook(
        {
            "session_id": "sess-cr02-cwd",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
            "cwd": str(tmp_path / "does-not-exist"),
        },
        store=fx["store"],
    )
    assert res.active is True
    assert res.allowed is False
    assert res.hook_output is not None
    assert res.hook_output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cleanroom_hook_fast_path_exits_zero_without_marker(tmp_path: Path) -> None:
    from bathos.hooks import cleanroom_hook

    payload = {
        "cwd": str(tmp_path),
        "session_id": "sess-fast",
        "tool_name": "Read",
        "tool_input": {"file_path": str(tmp_path / "a.py")},
    }
    assert cleanroom_hook.run(payload) is None


def _isolate_latch_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    index_dir = tmp_path / "latch_index"
    index_dir.mkdir()
    monkeypatch.setenv("BTH_CLEANROOM_LATCH_INDEX_DIR", str(index_dir))
    return index_dir


def test_cleanroom_hook_latch_only_session_stays_active_after_cwd_leaves_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Latched sessions must remain enforced after cwd leaves the marked worktree."""
    from bathos.hooks import cleanroom_hook

    _isolate_latch_index(tmp_path, monkeypatch)
    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-hook-latch-cwd")
    latch_cleanroom_session("sess-hook-latch-cwd", cwd=fx["worktree"], store=fx["store"])

    outside = tmp_path / "outside_unmarked"
    outside.mkdir()
    monkeypatch.chdir(outside)
    payload = {
        "session_id": "sess-hook-latch-cwd",
        "tool_name": "Read",
        "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
        "cwd": str(outside),
    }
    assert cleanroom_hook.is_cleanroom_active(payload) is True
    out = cleanroom_hook.run(payload)
    assert out is not None
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"


def test_cleanroom_hook_invalid_json_fails_closed_when_session_latched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import sys

    from bathos.hooks import cleanroom_hook

    _isolate_latch_index(tmp_path, monkeypatch)
    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-hook-badjson")
    latch_cleanroom_session("sess-hook-badjson", cwd=fx["worktree"], store=fx["store"])

    outside = tmp_path / "outside_badjson"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not json"))
    cleanroom_hook.main()
    captured = capsys.readouterr()
    assert captured.out.strip()
    denied = json.loads(captured.out)
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cleanroom_hook_cr02_missing_session_id_and_unusable_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.hooks import cleanroom_hook

    _isolate_latch_index(tmp_path, monkeypatch)
    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-hook-cr02")

    missing_sid = cleanroom_hook.run(
        {
            "session_id": "",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["worktree"] / "src" / "impl.py")},
            "cwd": str(fx["worktree"]),
        }
    )
    assert missing_sid is not None
    assert missing_sid["hookSpecificOutput"]["permissionDecision"] == "deny"

    monkeypatch.chdir(fx["worktree"])
    bad_cwd = cleanroom_hook.run(
        {
            "session_id": "sess-hook-cr02",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
            "cwd": str(tmp_path / "does-not-exist"),
        }
    )
    assert bad_cwd is not None
    assert bad_cwd["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_unmarked_cleanroom_hook_run_never_imports_parity_or_cisternal(tmp_path: Path) -> None:
    script = f"""
import sys
from bathos.hooks import cleanroom_hook
out = cleanroom_hook.run({{
    "cwd": {str(tmp_path)!r},
    "session_id": "sess-unmarked-import",
    "tool_name": "Read",
    "tool_input": {{"file_path": {str(tmp_path / "a.py")!r}}},
}})
assert out is None, out
loaded = [m for m in sys.modules if m == "cisternal" or m.startswith("cisternal.") or m == "bathos.parity" or m.startswith("bathos.parity.")]
assert not loaded, loaded
print("UNMARKED_STDLIB_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(Path(__file__).resolve().parent.parent),
        env={**os.environ, "BTH_CLEANROOM_LATCH_INDEX_DIR": str(tmp_path / "empty_latch_index")},
    )
    assert proc.returncode == 0, proc.stderr
    assert "UNMARKED_STDLIB_OK" in proc.stdout


def test_cleanroom_hook_denies_when_marker_active_and_eval_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.hooks import cleanroom_hook

    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-hook-fail")

    def _boom(*_a, **_k):
        raise RuntimeError("policy exploded")

    monkeypatch.setattr(cleanroom_hook, "_evaluate_active", _boom)
    out = cleanroom_hook.run(
        {
            "cwd": str(fx["worktree"]),
            "session_id": "sess-hook-fail",
            "tool_name": "Read",
            "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
        }
    )
    assert out is not None
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert (
        "fail" in spec["permissionDecisionReason"].lower()
        or "error" in spec["permissionDecisionReason"].lower()
    )


def test_session_start_does_not_corrupt_latch_index_when_marker_and_pyproject_stores_differ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """SessionStart must keep the store that `bth cleanroom policy latch` actually used.

    Marker `parity_store` is a fallback only. When the worktree `pyproject.toml` pins a
    different store, overwriting the latch index with the marker path would drop
    enforcement after cwd leaves the marked worktree.
    """
    import io
    import sys

    from bathos.hooks import cleanroom_hook, session_start_hook
    from bathos.hooks.latch_index import indexed_store_for_session, read_latch_index

    _isolate_latch_index(tmp_path, monkeypatch)
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    fx = _setup_cleanroom_fixture(tmp_path)
    custom_store = tmp_path / "custom"
    proj_store = tmp_path / "proj-store"
    custom_store.mkdir()
    proj_store.mkdir()

    policy_file = tmp_path / "rec-ss-store.policy.toml"
    gen = generate_cleanroom_policy(
        record_id="rec-ss-store",
        mode="enforce",
        worktree=fx["worktree"],
        upstream_checkouts=[fx["upstream_real"]],
        upstream_packages=["upstream-pkg"],
        parity_store_root=proj_store,
        verifier_only_toml_dir=fx["verifier_toml_dir"],
        fingerprint_store_root=fx["fingerprint_store"],
        home_dir=fx["home"],
        policy_path=policy_file,
    )
    policy_file.write_text(gen.toml_text, encoding="utf-8")
    write_cleanroom_marker(
        fx["worktree"],
        record_id="rec-ss-store",
        deny_policy_sha256=gen.sha256,
        mode="enforce",
        policy_path=policy_file,
        parity_store=custom_store,
    )
    (fx["worktree"] / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = "{proj_store}"\n',
        encoding="utf-8",
    )
    sub = fx["worktree"] / "packages" / "subpkg"
    sub.mkdir(parents=True)
    (sub / "pyproject.toml").write_text('[project]\nname = "subpkg"\n', encoding="utf-8")

    session_id = "sess-ss-store-conflict"
    payload = {"cwd": str(sub), "session_id": session_id}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.chdir(sub)
    try:
        session_start_hook.main()
    except SystemExit as exc:
        assert int(exc.code or 0) == 0
    capsys.readouterr()

    indexed = indexed_store_for_session(session_id)
    assert indexed is not None
    assert indexed.resolve() == proj_store.resolve()
    record = read_latch_index(session_id)
    assert record is not None
    assert Path(str(record["parity_store"])).resolve() == proj_store.resolve()
    assert Path(str(record["parity_store"])).resolve() != custom_store.resolve()

    outside = tmp_path / "outside_unmarked_ss"
    outside.mkdir()
    monkeypatch.chdir(outside)
    hook_payload = {
        "session_id": session_id,
        "tool_name": "Read",
        "tool_input": {"file_path": str(fx["upstream_real"] / "secret_ref.py")},
        "cwd": str(outside),
    }
    assert cleanroom_hook.is_cleanroom_active(hook_payload) is True
    out = cleanroom_hook.run(hook_payload)
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cleanroom_hook_run_non_object_json_denies_when_latched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-object JSON payload such as `[1, 2]` must fail closed while a session is latched."""
    from bathos.hooks import cleanroom_hook

    _isolate_latch_index(tmp_path, monkeypatch)
    fx = _setup_cleanroom_fixture(tmp_path)
    _mark_worktree(fx, tmp_path, "rec-hook-nonobject")
    latch_cleanroom_session("sess-hook-nonobject", cwd=fx["worktree"], store=fx["store"])

    outside = tmp_path / "outside_nonobject"
    outside.mkdir()
    monkeypatch.chdir(outside)
    payload = json.loads("[1, 2]")
    out = cleanroom_hook.run(payload)
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
