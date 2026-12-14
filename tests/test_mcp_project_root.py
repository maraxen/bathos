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
