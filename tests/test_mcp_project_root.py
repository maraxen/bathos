"""Regression and integration tests for MCP project_root hardening (#7234, Track M2)."""

from __future__ import annotations

import ast
import asyncio
import contextvars
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastmcp import Client

import bathos.mcp as mcp_mod
from bathos import mcp_auth
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.compact import compact
from bathos.errors import AmbiguousWorkspaceRootError, BathosErrorCode
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner

MCP_SOURCE = Path(__file__).resolve().parents[1] / "src" / "bathos" / "mcp.py"


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    return env


def _make_project_repo(
    root: Path,
    slug: str = "proj_a",
    *,
    catalog_dir: Path | None = None,
    with_git: bool = True,
    with_remote: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    cat = catalog_dir or (root / ".bth" / "catalog")
    init_catalog(cat)
    lines = [
        "[project]",
        f'slug = "{slug}"',
        f'root = "{root}"',
        f'catalog_dir = "{cat}"',
    ]
    if with_remote:
        lines += [
            "",
            "[remotes.origin]",
            'host = "cluster.example.org"',
            'path = "/srv/bathos/cat"',
        ]
    (root / ".bth.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if with_git:
        env = _git_env()
        subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
        subprocess.run(["git", "add", ".bth.toml"], cwd=root, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, env=env, check=True)
    return cat


@pytest.fixture
def mcp_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    token_file = tmp_path / "mcp_token"
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(token_file))
    monkeypatch.setattr(mcp_auth, "_stdio_transport", False)
    monkeypatch.delenv("BTH_MCP_REQUIRE_TOKEN", raising=False)
    return mcp_auth.get_or_create_token()


@pytest.fixture
def outside_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    outside = tmp_path / "outside_cwd"
    outside.mkdir()
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)
    monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)
    monkeypatch.chdir(outside)
    return outside


# ---------------------------------------------------------------------------
# 1. AST Regression Guard over src/bathos/mcp.py
# ---------------------------------------------------------------------------


def test_mcp_py_has_no_unauthorized_cwd_or_zero_arg_workspace_calls() -> None:
    """Verify zero unauthorized Path.cwd()/os.getcwd() or zero-arg config/workspace helpers."""
    tree = ast.parse(MCP_SOURCE.read_text(encoding="utf-8"), filename=str(MCP_SOURCE))
    zero_arg_helpers = {
        "find_project_config",
        "resolve_workspace",
        "soft_project_slug",
        "require_project_slug",
    }

    cwd_violations: list[str] = []
    zero_arg_violations: list[str] = []

    def _visit(node: ast.AST, top_func: str | None, depth: int) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            next_top = node.name if depth == 0 else top_func
            next_depth = depth + 1
            for child in ast.iter_child_nodes(node):
                _visit(child, next_top, next_depth)
            return

        if isinstance(node, ast.Call):
            fn = node.func
            name = (
                fn.id
                if isinstance(fn, ast.Name)
                else (fn.attr if isinstance(fn, ast.Attribute) else None)
            )
            if name in ("cwd", "getcwd", "getcwdb"):
                # Only top-level _resolve_project_root may call Path.cwd().
                if not (top_func == "_resolve_project_root" and depth == 1):
                    cwd_violations.append(
                        f"L{node.lineno} ({top_func or '<module>'}): {ast.unparse(node)}"
                    )
            elif name in zero_arg_helpers and len(node.args) == 0 and len(node.keywords) == 0:
                zero_arg_violations.append(
                    f"L{node.lineno} ({top_func or '<module>'}): {ast.unparse(node)}"
                )

        for child in ast.iter_child_nodes(node):
            _visit(child, top_func, depth)

    _visit(tree, None, 0)

    assert not cwd_violations, "Unauthorized cwd/getcwd calls in mcp.py:\n" + "\n".join(
        cwd_violations
    )
    assert not zero_arg_violations, (
        "Zero-arg config/workspace/slug calls in mcp.py:\n" + "\n".join(zero_arg_violations)
    )


# ---------------------------------------------------------------------------
# 2. Sentinel & Non-"workspace" Normalization
# ---------------------------------------------------------------------------


def test_sentinel_root_normalization_and_workspace_exclusion() -> None:
    for sentinel in (None, "", "   ", ".", "./", ".\\", "sub/..", Path("")):
        assert mcp_mod._normalize_root_arg(sentinel) is None

    # Logical "workspace" string must NOT be treated as a special sentinel or middleware arg.
    assert mcp_mod._normalize_root_arg("workspace") == Path("workspace")
    assert mcp_mod._normalize_root_arg("workspace", require_absolute=True) is None
    assert "workspace" not in mcp_mod._WORKSPACE_ARG_NAMES

    with pytest.raises(TypeError):
        mcp_mod._normalize_root_arg(False)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        mcp_mod._normalize_root_arg(b"/tmp/repo")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="NUL"):
        mcp_mod._normalize_root_arg("/tmp/\x00bad")


# ---------------------------------------------------------------------------
# 3. sync_tool / mcp_sync_tool
# ---------------------------------------------------------------------------


def test_mcp_sync_tool_with_explicit_project_root_outside_repo(
    tmp_path: Path, outside_dir: Path, mcp_token: str
) -> None:
    repo = tmp_path / "repo_sync"
    cat = _make_project_repo(repo, slug="sync_proj", with_remote=True)

    with patch.object(mcp_mod, "sync_catalog") as fake_sync:
        fake_sync.return_value = types.SimpleNamespace(
            transferred=2, duration_s=0.1, remote="origin", filtered=0
        )
        res = asyncio.run(
            mcp_mod.mcp_sync_tool(
                project_root=str(repo),
                token=mcp_token,
            )
        )
    assert res["ok"] is True, res
    assert res["remote"] == "origin"
    assert res["transferred"] == 2
    assert fake_sync.call_args.args[1].slug == "sync_proj"
    assert fake_sync.call_args.args[2] == cat
    assert Path.cwd() == outside_dir


def test_mcp_sync_tool_fails_closed_when_project_root_unset(
    outside_dir: Path, mcp_token: str
) -> None:
    res = asyncio.run(mcp_mod.mcp_sync_tool(token=mcp_token))
    assert res["ok"] is False
    assert res["error_code"] == BathosErrorCode.MISSING_CONFIG.value
    assert ".bth.toml" in res["error"] or "project_root" in res["error"]
    assert Path.cwd() == outside_dir


def test_mcp_sync_tool_honors_bth_workspace_root(
    tmp_path: Path, outside_dir: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo_env_sync"
    _make_project_repo(repo, slug="env_sync_proj", with_remote=True)
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))

    with patch.object(mcp_mod, "sync_catalog") as fake_sync:
        fake_sync.return_value = types.SimpleNamespace(
            transferred=1, duration_s=0.05, remote="origin", filtered=0
        )
        res = asyncio.run(mcp_mod.mcp_sync_tool(token=mcp_token))
    assert res["ok"] is True, res
    assert fake_sync.call_args.args[1].slug == "env_sync_proj"
    assert Path.cwd() == outside_dir


# ---------------------------------------------------------------------------
# 4. defect_declare_tool / defect_list_tool
# ---------------------------------------------------------------------------


def test_mcp_defect_declare_and_list_with_project_root_outside_repo(
    tmp_path: Path, outside_dir: Path, mcp_token: str
) -> None:
    repo = tmp_path / "repo_defect"
    _make_project_repo(repo, slug="def_proj")

    dec = asyncio.run(
        mcp_mod.mcp_defect_declare_tool(
            package="alynxr",
            defect_id="ALX-001",
            introduced="0.1.0",
            fixed="0.2.0",
            summary="regression",
            project_root=str(repo),
            token=mcp_token,
        )
    )
    assert dec["ok"] is True, dec
    assert dec["status"] == "declared"
    assert Path(dec["file"]).is_relative_to(repo / ".bth" / "instruments")
    assert not (outside_dir / ".bth").exists()

    lst = asyncio.run(
        mcp_mod.mcp_defect_list_tool(package="alynxr", project_root=str(repo))
    )
    assert lst["ok"] is True, lst
    assert lst["count"] == 1
    assert lst["defects"][0]["defect_id"] == "ALX-001"


def test_mcp_defect_tools_fail_closed_outside_repo(
    outside_dir: Path, mcp_token: str
) -> None:
    dec = asyncio.run(
        mcp_mod.mcp_defect_declare_tool(
            package="alynxr",
            defect_id="ALX-002",
            introduced="0.1.0",
            token=mcp_token,
        )
    )
    assert dec["ok"] is False
    assert dec["error_code"] == BathosErrorCode.MISSING_CONFIG.value
    assert not (outside_dir / ".bth").exists()

    lst = asyncio.run(mcp_mod.mcp_defect_list_tool(package="alynxr"))
    assert lst["ok"] is False
    assert lst["error_code"] == BathosErrorCode.MISSING_CONFIG.value


def test_mcp_defect_tools_honor_bth_workspace_root(
    tmp_path: Path, outside_dir: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo_defect_env"
    _make_project_repo(repo, slug="def_env")
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))

    dec = asyncio.run(
        mcp_mod.mcp_defect_declare_tool(
            package="xtrax",
            defect_id="XTX-001",
            introduced="0.1.0",
            token=mcp_token,
        )
    )
    assert dec["ok"] is True, dec
    assert Path(dec["file"]).is_relative_to(repo / ".bth" / "instruments")
    assert not (outside_dir / ".bth").exists()

    lst = asyncio.run(mcp_mod.mcp_defect_list_tool(package="xtrax"))
    assert lst["ok"] is True
    assert lst["count"] == 1


# ---------------------------------------------------------------------------
# 5. run_tool / mcp_run_tool / run_cli_tool flag isolation
# ---------------------------------------------------------------------------


def test_mcp_run_tool_with_project_root_and_fail_closed(
    tmp_path: Path, outside_dir: Path, mcp_token: str
) -> None:
    repo = tmp_path / "repo_run"
    cat = _make_project_repo(repo, slug="run_proj")
    script = repo / "probe.py"
    script.write_text("print('ok')\n", encoding="utf-8")

    captured: list[dict] = []

    def fake_run_script(**kwargs):
        captured.append(kwargs)
        return 0

    with patch.object(mcp_mod, "run_script", side_effect=fake_run_script):
        res = asyncio.run(
            mcp_mod.mcp_run_tool(
                script_path=str(script),
                no_sidecar=True,
                project_root=str(repo),
                token=mcp_token,
            )
        )
    assert res["ok"] is True, res
    assert res["success"] is True
    assert captured[0]["project_slug"] == "run_proj"
    assert captured[0]["catalog_dir"] == cat
    assert captured[0]["cwd"] == repo
    assert Path.cwd() == outside_dir

    # Unset project_root outside repo must fail closed with structured MISSING_CONFIG (not SystemExit)
    fail = asyncio.run(
        mcp_mod.mcp_run_tool(
            script_path=str(script),
            no_sidecar=True,
            token=mcp_token,
        )
    )
    assert fail["ok"] is False
    assert fail["error_code"] == BathosErrorCode.MISSING_CONFIG.value


def test_mcp_run_tool_honors_bth_workspace_root(
    tmp_path: Path, outside_dir: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo_run_env"
    _make_project_repo(repo, slug="run_env_proj")
    script = repo / "probe.py"
    script.write_text("pass\n", encoding="utf-8")
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))

    captured: list[dict] = []
    with patch.object(mcp_mod, "run_script", side_effect=lambda **kw: captured.append(kw) or 0):
        res = asyncio.run(
            mcp_mod.mcp_run_tool(script_path=str(script), no_sidecar=True, token=mcp_token)
        )
    assert res["ok"] is True, res
    assert captured[0]["project_slug"] == "run_env_proj"
    assert captured[0]["cwd"] == repo
    assert Path.cwd() == outside_dir


def test_run_cli_tool_never_steals_unprefixed_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Constraint #3: `bth run script.py --project-root data/` must pass `--project-root` to script."""
    repo = tmp_path / "repo_cli_run"
    _make_project_repo(repo, slug="cli_run_proj")
    monkeypatch.chdir(repo)

    _, bound, _ = cli_app.parse_args(["run", "script.py", "--project-root", "data/"])
    assert bound.arguments["script_path"] == "script.py"
    assert bound.arguments["args"] == ("--project-root", "data/")
    assert "project_root" not in bound.arguments

    runner = CyclopticRunner()
    captured: list[dict] = []
    with patch.object(mcp_mod, "run_script", side_effect=lambda **kw: captured.append(kw) or 0):
        res = runner.invoke(
            cli_app,
            ["run", "--bth-project-root", str(repo), "--no-sidecar", "probe.py", "--project-root", "data/"],
        )
    assert res.exit_code == 0, res.output
    assert captured[0]["cwd"] == repo
    assert captured[0]["argv"][-3:] == ["probe.py", "--project-root", "data/"]


# ---------------------------------------------------------------------------
# 6. Other Updated Tools (list_outputs, outputs_summary, check, lint, campaigns, etc.)
# ---------------------------------------------------------------------------


def test_outputs_and_project_tools_honor_project_root_outside_repo(
    tmp_path: Path, outside_dir: Path, mcp_token: str
) -> None:
    repo = tmp_path / "repo_outputs"
    cat = _make_project_repo(repo, slug="out_proj")
    head_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    out_file = repo / "out.json"
    out_file.write_bytes(b"x" * 42)
    run = Run(
        project_slug="out_proj",
        command="python p.py",
        argv=["python", "p.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        output_paths=[str(out_file)],
    )
    write_run(run, cat)
    compact(cat)

    lo = asyncio.run(mcp_mod.mcp_list_outputs_tool(run_id=run.id, project_root=str(repo)))
    assert lo["ok"] is True, lo
    assert len(lo["files"]) == 1

    osumm = asyncio.run(mcp_mod.mcp_outputs_summary_tool(project_root=str(repo)))
    assert osumm["ok"] is True, osumm
    assert osumm["rows"][0]["project"] == "out_proj"
    assert osumm["rows"][0]["total_bytes"] == 42

    chk = asyncio.run(mcp_mod.mcp_check_tool(project_root=str(repo)))
    assert chk["ok"] is True, chk

    lnt = asyncio.run(mcp_mod.mcp_lint_tool(project_root=str(repo)))
    assert lnt["ok"] is True, lnt

    camp = asyncio.run(
        mcp_mod.mcp_campaign_create_tool(name="c1", project_root=str(repo), token=mcp_token)
    )
    assert camp["ok"] is True, camp
    clist = asyncio.run(mcp_mod.mcp_campaign_list_tool(project_root=str(repo)))
    assert clist["ok"] is True, clist
    assert clist["count"] == 1

    msg = mcp_mod._missing_catalog_message(
        repo / "custom" / "bathos.db", cat, project_root=str(repo)
    )
    assert str(cat) in msg
    assert Path.cwd() == outside_dir


# ---------------------------------------------------------------------------
# 7. Mocked cisternal.workspace & Live FastMCP Client Roots / Ambiguity Tests
# ---------------------------------------------------------------------------


def test_mocked_cisternal_workspace_context_and_ambiguity(
    tmp_path: Path,
    mcp_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a = tmp_path / "repo_mock_a"
    repo_other = tmp_path / "repo_mock_other"
    _make_project_repo(repo_a, slug="mock_a", with_remote=True)
    _make_project_repo(repo_other, slug="mock_other", with_remote=True)
    # Put server CWD inside repo_other so any silent CWD leak would hit mock_other.
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)
    monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)
    monkeypatch.chdir(repo_other)

    ws_root_var: contextvars.ContextVar[Path | None] = contextvars.ContextVar("mock.ws", default=None)
    ws_src_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("mock.src", default=None)

    class MockAmbiguousError(ValueError):
        pass

    MockAmbiguousError.__name__ = "AmbiguousWorkspaceRootError"

    def mock_resolve(
        explicit=None,
        *,
        pinned_env_vars=(),
        env_vars=(),
        fallback_cwd=True,
        allow_mcp_cwd_fallback=False,
        require_exists=False,
        require_dir=False,
    ):
        _ = (pinned_env_vars, env_vars, allow_mcp_cwd_fallback, require_exists, require_dir)
        if explicit is not None:
            return Path(explicit)
        src = ws_src_var.get()
        if src == "ambiguous_mcp_roots":
            raise MockAmbiguousError("Multiple MCP roots; pass project_root.")
        if src == "mcp_root":
            return ws_root_var.get()
        if src in ("no_mcp_roots", "roots_unavailable", "roots_error"):
            return None
        return Path.cwd() if fallback_cwd else None

    fake_cw = types.SimpleNamespace(
        workspace_root_var=ws_root_var,
        workspace_root_source_var=ws_src_var,
        AmbiguousWorkspaceRootError=MockAmbiguousError,
        resolve_workspace_root=mock_resolve,
    )
    monkeypatch.setitem(sys.modules, "cisternal.workspace", fake_cw)

    # 7a. mcp_root resolves repo_a (ignoring server CWD repo_other)
    tok_r = ws_root_var.set(repo_a)
    tok_s = ws_src_var.set("mcp_root")
    try:
        with patch.object(mcp_mod, "sync_catalog") as fake_sync:
            fake_sync.return_value = types.SimpleNamespace(
                transferred=1, duration_s=0.01, remote="origin", filtered=0
            )
            res = asyncio.run(mcp_mod.mcp_sync_tool(token=mcp_token))
        assert res["ok"] is True, res
        assert fake_sync.call_args.args[1].slug == "mock_a"
    finally:
        ws_src_var.reset(tok_s)
        ws_root_var.reset(tok_r)

    # 7b. ambiguous_mcp_roots fails closed across all tools (never reads repo_other)
    tok_s2 = ws_src_var.set("ambiguous_mcp_roots")
    try:
        for coro in (
            mcp_mod.mcp_sync_tool(token=mcp_token),
            mcp_mod.mcp_defect_declare_tool(package="p", defect_id="D-1", token=mcp_token),
            mcp_mod.mcp_defect_list_tool(),
            mcp_mod.mcp_run_tool(script_path="x.py", no_sidecar=True, token=mcp_token),
        ):
            err = asyncio.run(coro)
            assert err["ok"] is False
            assert err["error_code"] == BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT.value
    finally:
        ws_src_var.reset(tok_s2)

    # 7c. roots_unavailable fails closed without reading server CWD repo_other
    tok_s3 = ws_src_var.set("roots_unavailable")
    try:
        err = asyncio.run(mcp_mod.mcp_sync_tool(token=mcp_token))
        assert err["ok"] is False
        assert err["error_code"] == BathosErrorCode.MISSING_CONFIG.value
        assert mcp_mod._review_workspace() is None
    finally:
        ws_src_var.reset(tok_s3)

    # _review_workspace propagates AmbiguousWorkspaceRootError
    tok_s4 = ws_src_var.set("ambiguous_mcp_roots")
    try:
        with pytest.raises(AmbiguousWorkspaceRootError):
            mcp_mod._review_workspace()
    finally:
        ws_src_var.reset(tok_s4)


def test_fastmcp_client_roots_ambiguity_and_fail_closed_without_cwd_leak(
    tmp_path: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = tmp_path / "client_repo_a"
    repo_b = tmp_path / "client_repo_b"
    repo_other = tmp_path / "client_repo_other"
    _make_project_repo(repo_a, slug="client_a", with_remote=True)
    _make_project_repo(repo_b, slug="client_b", with_remote=True)
    _make_project_repo(repo_other, slug="client_other", with_remote=True)
    # Server CWD is inside repo_other!
    monkeypatch.chdir(repo_other)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)
    monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)

    async def _run_checks() -> None:
        # 1. Modern client (roots unavailable) must fail closed, never reading repo_other CWD.
        async with Client(mcp_mod.app, mode="auto") as client:
            res = await client.call_tool("sync", {"token": mcp_token})
            assert res.data["ok"] is False
            assert res.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value

            # Dot sentinel "." must also fail closed instead of reading repo_other CWD.
            res_dot = await client.call_tool("sync", {"project_root": ".", "token": mcp_token})
            assert res_dot.data["ok"] is False
            assert res_dot.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value

            # `run` under modern client without project_root must also fail closed, not read repo_other CWD.
            res_run = await client.call_tool(
                "run", {"script_path": "probe.py", "no_sidecar": True, "token": mcp_token}
            )
            assert res_run.data["ok"] is False
            assert res_run.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value

        # 2. Legacy single-root client resolves repo_a cleanly.
        async with Client(mcp_mod.app, roots=[repo_a.as_uri()], mode="legacy") as client:
            res_dec = await client.call_tool(
                "defect_declare",
                {
                    "package": "pkg1",
                    "defect_id": "D-ROOT-1",
                    "introduced": "0.1.0",
                    "token": mcp_token,
                },
            )
            assert res_dec.data["ok"] is True, res_dec.data
            assert Path(res_dec.data["file"]).is_relative_to(repo_a / ".bth" / "instruments")
            assert not (repo_other / ".bth" / "instruments").exists()

        # 3. Legacy multi-root client fails closed on ambiguity, even with BTH_WORKSPACE_ROOT set.
        monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo_other))
        async with Client(
            mcp_mod.app, roots=[repo_a.as_uri(), repo_b.as_uri()], mode="legacy"
        ) as client:
            res_amb = await client.call_tool("defect_list", {"package": "pkg1"})
            assert res_amb.data["ok"] is False
            assert res_amb.data["error_code"] == BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT.value

            # Explicit project_root overrides ambiguity cleanly!
            res_exp = await client.call_tool(
                "defect_list", {"package": "pkg1", "project_root": str(repo_a)}
            )
            assert res_exp.data["ok"] is True, res_exp.data
            assert res_exp.data["count"] == 1

    asyncio.run(_run_checks())


def test_run_tool_with_project_slug_and_abs_script_fails_closed_under_roots_unavailable(
    tmp_path: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: run must not leak server CWD when project_slug + abs script_path are passed."""
    repo_other = tmp_path / "server_cwd_repo"
    _make_project_repo(repo_other, slug="cwd_leak", with_remote=False)
    monkeypatch.chdir(repo_other)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)

    marker = repo_other / "should_not_exist.txt"
    ext_script = tmp_path / "abs_probe.py"
    ext_script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )

    async def _run_checks() -> None:
        async with Client(mcp_mod.app, mode="auto") as client:
            for extra in ({}, {"project_root": "."}):
                res = await client.call_tool(
                    "run",
                    {
                        "script_path": str(ext_script),
                        "project_slug": "cwd_leak",
                        "no_sidecar": True,
                        "token": mcp_token,
                        **extra,
                    },
                )
                assert res.data["ok"] is False, res.data
                assert res.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value

    asyncio.run(_run_checks())
    assert not marker.exists()
    assert not (repo_other / "outputs").exists()


def test_fallback_middleware_mixed_fileurl_roots_fails_closed_as_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: FileUrl non-local file://otherhost root mixed with local root fails closed."""
    from mcp.types import ListRootsResult, Root
    from pydantic import FileUrl

    repo_a = tmp_path / "fileurl_repo_a"
    repo_other = tmp_path / "fileurl_repo_other"
    _make_project_repo(repo_a, slug="fileurl_a")
    _make_project_repo(repo_other, slug="fileurl_other")
    monkeypatch.chdir(repo_other)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)

    # 1. Directly exercise _FallbackWorkspaceContextMiddleware with real FileUrl objects.
    class _Session:
        async def list_roots(self) -> ListRootsResult:
            return ListRootsResult(
                roots=[
                    Root(uri=FileUrl(repo_a.as_uri())),
                    Root(uri=FileUrl("file://otherhost/repo")),
                ]
            )

    class _FastMCPCtx:
        session = _Session()

    class _Ctx:
        fastmcp_context = _FastMCPCtx()

    mw = mcp_mod._FallbackWorkspaceContextMiddleware()
    root_path, source, roots = asyncio.run(mw._resolve_mcp_roots(_Ctx()))
    assert root_path is None
    assert source == "ambiguous_mcp_roots"
    assert roots == (repo_a.resolve(),)

    # 2. End-to-end through FastMCP Client with real mcp.types.Root / FileUrl serialization.
    async def _run_client() -> None:
        async with Client(
            mcp_mod.app,
            roots=[repo_a.as_uri(), "file://otherhost/repo"],
            mode="legacy",
        ) as client:
            res = await client.call_tool("defect_list", {})
            assert res.data["ok"] is False, res.data
            assert res.data["error_code"] == BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT.value

    asyncio.run(_run_client())


@pytest.mark.parametrize(
    ("tool_name", "base_args"),
    [
        ("avenue_list", {}),
        ("avenue_show", {"id": "av-1"}),
        ("avenue_validate", {}),
        ("avenue_record", {"id": "av-1", "title": "t", "status": "UNTESTED"}),
        ("avenue_update", {"id": "av-1", "title": "t2"}),
        ("avenue_reopen", {"id": "av-1", "reason": "r"}),
        ("finding_list", {}),
        ("finding_get", {"slug_or_id": "f-1"}),
        ("finding_create", {"question_slug": "q", "question": "Q?", "answer": "A"}),
        ("finding_update", {"slug_or_id": "f-1", "answer": "A2"}),
        (
            "supersede_edge_add",
            {
                "entity_type": "finding",
                "entity_id": "f-1",
                "superseded_by_type": "finding",
                "superseded_by_id": "f-2",
                "reason": "better",
            },
        ),
        ("verdict_list", {}),
        ("verdict_get", {"verdict_id_or_path": "v-1"}),
        ("verdict_validate", {"path": "v-1.toml"}),
        ("doc_inspect", {"path_or_slug": "d-1"}),
        ("escalation_list", {}),
        ("escalation_show", {"packet_id": "esc-1"}),
        ("escalation_create", {"packet_id": "esc-1"}),
        ("escalation_validate", {"path_or_id": "esc-1"}),
        ("escalation_resolve", {"packet_id": "esc-1", "chosen_option": "opt-a"}),
        ("outcome_record", {"run_id": "r-1", "outcome_label": "undecidable"}),
        ("outcome_blockers", {}),
        ("campaign_create", {"name": "c-fail"}),
        ("campaign_conclude", {"campaign_id": "c-1", "outcome_label": "inconclusive"}),
        ("archive_sweep", {}),
        ("session_start", {}),
        ("direction_check", {}),
        ("direction_unrun_arms", {}),
        ("direction_rollup", {}),
        ("direction_bind", {"campaign_id": "c-1"}),
        ("stepback_status", {"campaign_id": "c-1"}),
        ("stepback_trigger", {"campaign_id": "c-1"}),
        ("stepback_run", {"campaign_id": "c-1"}),
        ("stepback_record", {"campaign_id": "c-1"}),
        ("stepback_review", {"campaign_id": "c-1"}),
        ("stepback_escalate", {"campaign_id": "c-1", "target_level": 1, "reason": "r"}),
        ("stepback_show", {"campaign_id": "c-1"}),
        ("stepback_list", {}),
        ("stepback_resolve", {"campaign_id": "c-1"}),
        ("stepback_brief", {"campaign_id": "c-1"}),
        ("stepback_snooze", {"campaign_id": "c-1", "trigger_name": "stall"}),
        ("observe", {"list_all": True}),
        ("appraise", {"list_all": True}),
        ("parity_register", {"declaration_path": "decl.toml"}),
        ("parity_where_registered", {"target_path": "res.json"}),
        ("parity_amend", {"declaration_path": "decl.toml"}),
        ("parity_checklist_import", {"checklist_path": "check.json"}),
        ("parity_discrepancies_register", {"discrepancies_path": "disc.toml", "record_id": "r1"}),
        ("parity_metrics_list", {}),
        ("parity_metrics_by_output", {"output_type": "x"}),
        ("parity_metrics_by_tool", {"tool": "t"}),
        ("parity_metric_precedent", {}),
        ("parity_metrics_verify", {}),
        ("parity_metrics_graduation_report", {}),
        ("parity_audit", {}),
        ("parity_ledger_backfill", {}),
        ("parity_report_diff", {"report_a": "a.json", "report_b": "b.json"}),
        ("parity_stale", {"record": "r1"}),
        ("parity_readiness", {"record": "r1", "bar": "preprint"}),
        ("add_campaign_edge", {"child_campaign_id": "c2", "parent_campaign_id": "c1"}),
        ("get_campaign_parents", {"campaign_id": "c1"}),
        ("add_run_edge", {"child_run_id": "r2", "parent_run_id": "r1"}),
        ("get_run_parents", {"run_id": "r1"}),
        ("closing_verify", {"spec_path": "closing.toml"}),
        ("closing_dry_run", {"spec_path": "closing.toml"}),
    ],
)
def test_all_tool_families_fail_closed_without_cwd_leak(
    tmp_path: Path,
    mcp_token: str,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    base_args: dict[str, Any],
) -> None:
    """P0 regression sweep: every hardened MCP tool fails closed under roots_unavailable, '.', and ambiguity."""
    repo_a = tmp_path / "sweep_a"
    repo_b = tmp_path / "sweep_b"
    repo_other = tmp_path / "sweep_other"
    _make_project_repo(repo_a, slug="sweep_a")
    _make_project_repo(repo_b, slug="sweep_b")
    _make_project_repo(repo_other, slug="sweep_other")
    monkeypatch.chdir(repo_other)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)
    monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)

    root_param = (
        "workspace_root"
        if tool_name
        in {
            "verdict_list",
            "verdict_get",
            "verdict_validate",
            "doc_inspect",
            "escalation_list",
            "escalation_show",
            "escalation_create",
            "escalation_validate",
            "escalation_resolve",
            "outcome_record",
            "outcome_blockers",
            "stepback_status",
            "stepback_trigger",
            "stepback_run",
            "stepback_brief",
        }
        else "project_root"
    )
    payload_base = dict(base_args)
    if tool_name in {
        "avenue_record",
        "avenue_update",
        "avenue_reopen",
        "finding_create",
        "finding_update",
        "supersede_edge_add",
        "escalation_create",
        "outcome_record",
        "campaign_create",
        "campaign_conclude",
        "archive_sweep",
        "direction_bind",
        "observe",
        "appraise",
        "parity_register",
        "parity_amend",
        "parity_checklist_import",
        "parity_discrepancies_register",
        "parity_ledger_backfill",
        "add_campaign_edge",
        "add_run_edge",
        "closing_dry_run",
    }:
        payload_base["token"] = mcp_token

    async def _run_checks() -> None:
        async with Client(mcp_mod.app, mode="auto") as client:
            r1 = await client.call_tool(tool_name, payload_base)
            assert r1.data["ok"] is False, (tool_name, r1.data)
            assert r1.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value, (tool_name, r1.data)

            r_dot = await client.call_tool(tool_name, {**payload_base, root_param: "."})
            assert r_dot.data["ok"] is False, (tool_name, r_dot.data)
            assert r_dot.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value, (
                tool_name,
                r_dot.data,
            )

        async with Client(
            mcp_mod.app, roots=[repo_a.as_uri(), repo_b.as_uri()], mode="legacy"
        ) as client:
            r_amb = await client.call_tool(tool_name, payload_base)
            assert r_amb.data["ok"] is False, (tool_name, r_amb.data)
            assert r_amb.data["error_code"] == BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT.value, (
                tool_name,
                r_amb.data,
            )

    asyncio.run(_run_checks())


def test_consolidate_catalog_rejects_empty_or_dot_sentinel(
    tmp_path: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_other = tmp_path / "consolidate_cwd"
    _make_project_repo(repo_other, slug="consolidate_cwd")
    monkeypatch.chdir(repo_other)

    async def _run_checks() -> None:
        async with Client(mcp_mod.app, mode="auto") as client:
            for bad_root in ("", "."):
                res = await client.call_tool(
                    "consolidate_catalog", {"root": bad_root, "token": mcp_token}
                )
                assert res.data["ok"] is False, res.data
                assert res.data["error_code"] == BathosErrorCode.MISSING_CONFIG.value

    asyncio.run(_run_checks())


def test_bth_workspace_root_honored_without_cwd_leak_across_families(
    tmp_path: Path, mcp_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 regression + family dispatch: BTH_WORKSPACE_ROOT routes to target repo, never CWD."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact

    repo_a = tmp_path / "target_repo_a"
    repo_other = tmp_path / "server_cwd_repo_b"
    _make_project_repo(repo_a, slug="target_a")
    _make_project_repo(repo_other, slug="cwd_b")
    cat_a = tmp_path / "cat_a"
    cat_b = tmp_path / "cat_b"
    init_catalog(cat_a)
    compact(cat_a)
    init_catalog(cat_b)
    compact(cat_b)
    parity_a = tmp_path / "parity_a"
    parity_a.mkdir()
    # Point repo_a and repo_other .bth.toml / pyproject.toml to distinct stores so leakage is observable.
    (repo_a / ".bth.toml").write_text(
        f'[project]\nslug = "target_a"\nroot = {str(repo_a)!r}\ncatalog_dir = {str(cat_a)!r}\n',
        encoding="utf-8",
    )
    (repo_a / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = {str(parity_a)!r}\n',
        encoding="utf-8",
    )
    (repo_other / ".bth.toml").write_text(
        f'[project]\nslug = "cwd_b"\nroot = {str(repo_other)!r}\ncatalog_dir = {str(cat_b)!r}\n',
        encoding="utf-8",
    )

    # Seed repo_a-only finding, closure avenue, and escalation packet (none exist in repo_other).
    (repo_a / ".bth" / "findings").mkdir(parents=True, exist_ok=True)
    (repo_a / ".bth" / "findings" / "f_a.toml").write_text(
        'id = "f-a-only"\nquestion_slug = "q_a"\nquestion = "QA?"\nanswer = "AA"\n'
        'status = "tentative"\ncreated_at = "2026-12-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    from bathos.closures import record_avenue

    record_avenue(
        id="av-a-only",
        title="Avenue A",
        status="UNTESTED",
        evidence_strength="none",
        workspace_root=repo_a,
        catalog_dir=cat_a,
    )
    from bathos.epistemic import create_escalation_packet

    (repo_a / "logs").mkdir(parents=True, exist_ok=True)
    (repo_a / "logs" / "a.txt").write_text("evidence\n", encoding="utf-8")
    create_escalation_packet(
        packet_id="esc-a-1",
        decision_question="Which path for target_a?",
        what_was_tried=["checked baseline"],
        evidence_paths=["logs/a.txt"],
        options=[
            {"id": "opt_1", "label": "Option 1", "description": "Proceed with option 1"},
            {"id": "opt_2", "label": "Option 2", "description": "Stop this branch"},
        ],
        cost_per_option={
            "opt_1": "2 GPU-hours",
            "opt_2": "0.5 GPU-hours",
        },
        recommendation="opt_1",
        recommendation_basis="lower error",
        blocked_scope={
            "description": "Scope blocked for target_a",
            "independent_work_note": "Other probes stay unblocked",
            "campaigns": ["camp-a"],
        },
        created_by="agent",
        workspace_root=repo_a,
    )

    monkeypatch.chdir(repo_other)
    monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)
    monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty_xdg"))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo_a))

    async def _run_checks() -> None:
        async with Client(mcp_mod.app, mode="auto") as client:
            f_res = await client.call_tool("finding_list", {})
            assert f_res.data["ok"] is True, f_res.data
            assert [f["id"] for f in f_res.data["findings"]] == ["f-a-only"]

            a_res = await client.call_tool("avenue_list", {})
            assert a_res.data["ok"] is True, a_res.data
            assert [a["id"] for a in a_res.data["avenues"]] == ["av-a-only"]

            v_res = await client.call_tool("verdict_list", {})
            assert v_res.data["ok"] is True, v_res.data

            e_res = await client.call_tool("escalation_list", {})
            assert e_res.data["ok"] is True, e_res.data
            assert e_res.data["count"] == 1

            es_res = await client.call_tool("escalation_show", {"packet_id": "esc-a-1"})
            assert es_res.data["ok"] is True, es_res.data
            assert es_res.data["packet"]["id"] == "esc-a-1"

            ob_res = await client.call_tool("outcome_blockers", {})
            assert ob_res.data["ok"] is True, ob_res.data
            assert [p["id"] for p in ob_res.data["open_escalation_packets"]] == ["esc-a-1"]

            # outcome_record reaches repo_a's cat_a (reports run_not_found/epistemic error cleanly without CWD leak)
            with patch("bathos.epistemic.record_run_epistemic_outcome") as fake_rec:
                fake_rec.return_value = {"ok": True, "run_id": "r1"}
                or_res = await client.call_tool(
                    "outcome_record",
                    {
                        "run_id": "r1",
                        "outcome_label": "stopped",
                        "deciding_check": "chk",
                        "token": mcp_token,
                    },
                )
                assert or_res.data["ok"] is True, or_res.data
                assert Path(fake_rec.call_args.kwargs["workspace_root"]).resolve() == repo_a.resolve()
                assert Path(fake_rec.call_args.kwargs["catalog_dir"]).resolve() == cat_a.resolve()

            # campaign_create & campaign_conclude honor BTH_WORKSPACE_ROOT (finding 4)
            with patch.object(mcp_mod, "create_campaign") as fake_cc:
                fake_cc.return_value = types.SimpleNamespace(
                    id="c-a-1", name="c-a", mode="exploration", status="open", started_at="2026-12-01T00:00:00Z"
                )
                cc_res = await client.call_tool(
                    "campaign_create", {"name": "c-a", "token": mcp_token}
                )
                assert cc_res.data["campaign_id"] == "c-a-1", cc_res.data
                assert Path(fake_cc.call_args.kwargs["workspace_root"]).resolve() == repo_a.resolve()
                assert Path(fake_cc.call_args.kwargs["catalog_dir"]).resolve() == cat_a.resolve()

            with (
                patch("bathos.campaigns.prepare_catalog_for_conclude"),
                patch.object(mcp_mod, "conclude_campaign") as fake_conc,
            ):
                conc_res = await client.call_tool(
                    "campaign_conclude",
                    {"campaign_id": "c-a-1", "outcome_label": "inconclusive", "token": mcp_token},
                )
                assert conc_res.data["status"] == "concluded", conc_res.data
                assert Path(fake_conc.call_args.kwargs["workspace_root"]).resolve() == repo_a.resolve()
                assert Path(fake_conc.call_args.kwargs["catalog_dir"]).resolve() == cat_a.resolve()

            ss_res = await client.call_tool("session_start", {})
            assert ss_res.data["ok"] is True, ss_res.data
            assert (repo_a / ".bth").exists()

            ua_res = await client.call_tool("direction_unrun_arms", {})
            assert ua_res.data["ok"] is True, ua_res.data

            sw_res = await client.call_tool("archive_sweep", {"dry_run": True})
            assert sw_res.data["ok"] is True, sw_res.data

            sb_res = await client.call_tool("stepback_list", {})
            assert sb_res.data["ok"] is True, sb_res.data

            pa_res = await client.call_tool("parity_metrics_list", {})
            assert pa_res.data["ok"] is True, pa_res.data

            obs_res = await client.call_tool("observe", {"list_all": True, "token": mcp_token})
            assert obs_res.data["ok"] is True, obs_res.data

    asyncio.run(_run_checks())
    assert not (repo_other / ".bth" / "findings").exists()
    assert not (repo_other / ".bth" / "escalations").exists()

