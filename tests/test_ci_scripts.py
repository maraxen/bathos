"""Unit and negative-control tests for scripts/ci/shard_tests.py and scripts/ci/already_tested.py."""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_CI_DIR = REPO_ROOT / "scripts" / "ci"


def _load_script(name: str):
    path = SCRIPTS_CI_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"bathos_ci_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


shard_tests = _load_script("shard_tests")
already_tested = _load_script("already_tested")


# ---------------------------------------------------------------------------
# shard_tests.py tests
# ---------------------------------------------------------------------------


def test_shard_tests_discovers_recursively_and_partitions_real_repo():
    files = shard_tests.discover_tests(REPO_ROOT / "tests")
    # Ensure both top-level and nested tests (e.g. tests/runlog/test_*.py) are discovered.
    assert any("/runlog/" in f for f in files)
    assert all(Path(f).name.startswith("test_") and f.endswith(".py") for f in files)

    shards = shard_tests.partition_tests(files, total=6)
    assert len(shards) == 6
    shard_tests.verify_partition(files, shards)

    flattened = [p for s in shards for p in s]
    assert len(flattened) == len(files)
    assert set(flattened) == set(files)

    # Deterministic across calls.
    assert shard_tests.partition_tests(files, total=6) == shards


def test_shard_tests_cli_verify_partition_and_shard_output(tmp_path: Path):
    tests_dir = tmp_path / "tests"
    (tests_dir / "nested").mkdir(parents=True)
    for name in ("test_a.py", "test_b.py", "test_c.py", "helper.py"):
        (tests_dir / name).write_text("", encoding="utf-8")
    (tests_dir / "nested" / "test_d.py").write_text("", encoding="utf-8")

    out = io.StringIO()
    err = io.StringIO()
    code = shard_tests.main(
        [
            "--verify-partition",
            "--total",
            "2",
            "--tests-dir",
            str(tests_dir),
            "--durations",
            str(tmp_path / "missing.json"),
        ],
        stdout=out,
        stderr=err,
    )
    assert code == 0, err.getvalue()
    assert "Verified 2 shards" in out.getvalue()
    assert "4 test files" in out.getvalue()

    collected: list[str] = []
    for shard_idx in (1, 2):
        s_out = io.StringIO()
        s_err = io.StringIO()
        rc = shard_tests.main(
            [
                "--shard",
                str(shard_idx),
                "--total",
                "2",
                "--tests-dir",
                str(tests_dir),
                "--durations",
                str(tmp_path / "missing.json"),
            ],
            stdout=s_out,
            stderr=s_err,
        )
        assert rc == 0, s_err.getvalue()
        lines = [line for line in s_out.getvalue().splitlines() if line]
        assert lines
        collected.extend(lines)

    assert len(collected) == 4
    assert len(set(collected)) == 4


def test_shard_tests_verify_partition_detects_duplicates_and_omissions():
    files = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    with pytest.raises(ValueError, match="duplicate"):
        shard_tests.verify_partition(files, [["tests/test_a.py", "tests/test_b.py"], ["tests/test_b.py", "tests/test_c.py"]])

    with pytest.raises(ValueError, match="missing="):
        shard_tests.verify_partition(files, [["tests/test_a.py"], ["tests/test_b.py"]])

    with pytest.raises(ValueError, match="empty"):
        shard_tests.verify_partition(files, [["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"], []])


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["--total", "0", "--verify-partition"],
        ["--total", "-2", "--verify-partition"],
        ["--total", "4", "--shard", "0"],
        ["--total", "4", "--shard", "5"],
        ["--total", "4"],
        ["--total", "4", "--shard", "1", "--verify-partition"],
    ],
)
def test_shard_tests_invalid_cli_args_exit_two(bad_argv: list[str]):
    with pytest.raises(SystemExit) as exc_info:
        shard_tests.main(bad_argv, stdout=io.StringIO(), stderr=io.StringIO())
    assert exc_info.value.code == 2


def test_shard_tests_empty_discovery_and_empty_shard_errors(tmp_path: Path):
    empty_tests = tmp_path / "empty_tests"
    empty_tests.mkdir()
    (empty_tests / "not_a_test.py").write_text("", encoding="utf-8")

    err = io.StringIO()
    rc = shard_tests.main(
        ["--verify-partition", "--total", "2", "--tests-dir", str(empty_tests)],
        stdout=io.StringIO(),
        stderr=err,
    )
    assert rc == 1
    assert "no test_*.py files found" in err.getvalue()

    few_tests = tmp_path / "few_tests"
    few_tests.mkdir()
    (few_tests / "test_only.py").write_text("", encoding="utf-8")
    err2 = io.StringIO()
    rc2 = shard_tests.main(
        ["--shard", "1", "--total", "3", "--tests-dir", str(few_tests)],
        stdout=io.StringIO(),
        stderr=err2,
    )
    assert rc2 == 1
    assert "empty" in err2.getvalue()


def test_shard_tests_lpt_duration_weighting_balances_heavy_files(tmp_path: Path):
    # Two heavy files adjacent in sorted order would land on the same shard under
    # round-robin if there are 2 shards, or imbalance heavily; LPT separates them.
    files = [
        "tests/test_a_heavy1.py",
        "tests/test_b_light1.py",
        "tests/test_c_heavy2.py",
        "tests/test_d_light2.py",
        "tests/test_e_unlisted.py",
    ]
    durations_path = tmp_path / "test_durations.json"
    durations_path.write_text(
        json.dumps(
            {
                "tests/test_a_heavy1.py": 100.0,
                "tests/test_c_heavy2.py": 95.0,
                "tests/test_b_light1.py": 2.0,
                "tests/test_d_light2.py": 2.0,
            }
        ),
        encoding="utf-8",
    )
    weights = shard_tests.load_durations(durations_path)
    assert weights is not None

    shards = shard_tests.partition_tests(files, total=2, durations=weights)
    shard_tests.verify_partition(files, shards)
    # The two heavy tests must be placed in distinct shards by LPT.
    assert ("tests/test_a_heavy1.py" in shards[0]) != ("tests/test_c_heavy2.py" in shards[0])
    assert ("tests/test_a_heavy1.py" in shards[1]) != ("tests/test_c_heavy2.py" in shards[1])


def test_shard_tests_load_durations_malformed_json_errors(tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text('["not", "a", "dict"]', encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        shard_tests.load_durations(bad)


# ---------------------------------------------------------------------------
# already_tested.py tests
# ---------------------------------------------------------------------------

SHA = "1" * 40
TREE = "a" * 40
HEAD = "2" * 40
REPO = "mariellerossi/bathos"
API = "https://api.example.invalid"
TOKEN = "test-token-not-a-secret"
CHANGED = ["src/bathos/query.py", "tests/test_query.py"]
PULLS_URL = f"{API}/repos/{REPO}/commits/{SHA}/pulls"
STATUSES_URL = f"{API}/repos/{REPO}/commits/{HEAD}/statuses?per_page=100"
RUN_URL = "https://github.example.invalid/mariellerossi/bathos/actions/runs/42"


def _good_pr(**overrides: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": 171,
        "merged_at": "2026-11-30T10:00:00Z",
        "merge_commit_sha": SHA,
        "head": {"sha": HEAD},
    }
    pr.update(overrides)
    return pr


def _good_status(**overrides: Any) -> dict[str, Any]:
    st: dict[str, Any] = {
        "context": "bathos-ci/tested-tree",
        "state": "success",
        "description": TREE,
        "creator": {"login": "github-actions[bot]"},
        "target_url": RUN_URL,
    }
    st.update(overrides)
    return st


class FakeAPI:
    def __init__(self, routes: dict[str, Any]):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    def __call__(self, url: str, token: str) -> Any:
        self.calls.append((url, token))
        if url not in self.routes:
            raise AssertionError(f"unexpected URL in test: {url}")
        value = self.routes[url]
        return value() if callable(value) else value


def _happy_routes(**overrides: Any) -> dict[str, Any]:
    routes: dict[str, Any] = {
        PULLS_URL: [_good_pr()],
        STATUSES_URL: [_good_status()],
    }
    routes.update(overrides)
    return routes


def _run_decide(
    routes: dict[str, Any],
    *,
    changed: list[str] | None = None,
    tree: str = TREE,
    sha: str = SHA,
    token: str = TOKEN,
    repo: str = REPO,
):
    api = FakeAPI(routes)
    decision = already_tested.decide(
        sha=sha,
        tree=tree,
        changed=CHANGED if changed is None else changed,
        repo=repo,
        token=token,
        api_base=API,
        fetch=api,
    )
    return decision, api


def test_already_tested_clean_match_true():
    d, api = _run_decide(_happy_routes())
    assert d.already_tested is True, d.reason
    assert d.pr_number == 171
    assert d.head_sha == HEAD
    assert d.status_url == RUN_URL
    assert [u for u, _ in api.calls] == [PULLS_URL, STATUSES_URL]
    assert all(t == TOKEN for _, t in api.calls)


@pytest.mark.parametrize(
    "ci_path",
    [
        ".github/workflows/test.yml",
        ".github/CODEOWNERS",
        "scripts/ci/already_tested.py",
        "scripts/ci/shard_tests.py",
    ],
)
def test_already_tested_ci_machinery_paths_refused_without_api_calls(ci_path: str):
    d, api = _run_decide(_happy_routes(), changed=["src/bathos/cli_cyclopts.py", ci_path])
    assert d.already_tested is False
    assert api.calls == []


def test_already_tested_wrong_bot_login_is_false():
    d, _ = _run_decide(
        _happy_routes(**{STATUSES_URL: [_good_status(creator={"login": "some-human"})]})
    )
    assert d.already_tested is False

    st = _good_status()
    del st["creator"]
    d2, _ = _run_decide(_happy_routes(**{STATUSES_URL: [st]}))
    assert d2.already_tested is False


def test_already_tested_wrong_context_or_state_is_false():
    d_ctx, _ = _run_decide(
        _happy_routes(**{STATUSES_URL: [_good_status(context="rust-ci/tested-tree")]})
    )
    assert d_ctx.already_tested is False

    d_state, _ = _run_decide(
        _happy_routes(**{STATUSES_URL: [_good_status(state="pending")]})
    )
    assert d_state.already_tested is False


def test_already_tested_mismatched_tree_sha_is_false():
    d, _ = _run_decide(
        _happy_routes(**{STATUSES_URL: [_good_status(description="b" * 40)]})
    )
    assert d.already_tested is False


def test_already_tested_multiple_or_missing_prs_is_false():
    d_zero, _ = _run_decide({PULLS_URL: []})
    assert d_zero.already_tested is False

    d_two, _ = _run_decide(
        {
            PULLS_URL: [_good_pr(number=171), _good_pr(number=172)],
            STATUSES_URL: [_good_status()],
        }
    )
    assert d_two.already_tested is False
    assert "need exactly one" in d_two.reason

    d_unmerged, _ = _run_decide(
        {PULLS_URL: [_good_pr(merged_at=None)], STATUSES_URL: [_good_status()]}
    )
    assert d_unmerged.already_tested is False

    d_mismatch, _ = _run_decide(
        {PULLS_URL: [_good_pr(merge_commit_sha="3" * 40)], STATUSES_URL: [_good_status()]}
    )
    assert d_mismatch.already_tested is False


def test_already_tested_missing_token_is_false_with_no_api_calls():
    d, api = _run_decide(_happy_routes(), token="")
    assert d.already_tested is False
    assert api.calls == []


def test_already_tested_api_and_json_errors_fail_closed():
    def http_500():
        raise urllib.error.HTTPError(PULLS_URL, 500, "Server Error", {}, None)

    def timeout():
        raise TimeoutError("timed out")

    def bad_json():
        return json.loads("{bad")

    for routes in (
        {PULLS_URL: http_500},
        _happy_routes(**{STATUSES_URL: http_500}),
        {PULLS_URL: timeout},
        {PULLS_URL: bad_json},
        {PULLS_URL: {"message": "Not Found"}},
        _happy_routes(**{STATUSES_URL: {"message": "Not Found"}}),
    ):
        d, _ = _run_decide(routes)
        assert d.already_tested is False


def test_already_tested_main_github_output_and_bad_args(tmp_path: Path):
    changed_file = tmp_path / "changed.txt"
    changed_file.write_text("\n".join(CHANGED) + "\n", encoding="utf-8")
    gh_out = tmp_path / "github_output"
    gh_out.write_text("", encoding="utf-8")
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")

    stdout = io.StringIO()
    code = already_tested.main(
        [
            "--sha",
            SHA,
            "--tree",
            TREE,
            "--changed",
            str(changed_file),
            "--repo",
            REPO,
            "--api-base",
            API,
        ],
        env={
            "GITHUB_TOKEN": TOKEN,
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        fetch=FakeAPI(_happy_routes()),
        stdout=stdout,
    )
    assert code == 0
    assert stdout.getvalue() == ""
    assert gh_out.read_text(encoding="utf-8") == "already_tested=true\n"
    assert "PR: #171" in summary.read_text(encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        already_tested.main(["--sha", SHA], env={}, fetch=FakeAPI({}), stdout=io.StringIO())
    assert exc_info.value.code == 2


def test_already_tested_local_http_server_no_external_network(tmp_path: Path):
    """Exercise default_fetch + --api-base end-to-end against a local loopback server."""

    class Handler(http.server.BaseHTTPRequestHandler):
        status_code = 200

        def do_GET(self):  # noqa: N802
            if self.status_code != 200:
                self.send_response(self.status_code)
                self.end_headers()
                self.wfile.write(b'{"message": "error"}')
                return
            if self.path == f"/repos/{REPO}/commits/{SHA}/pulls":
                payload = [_good_pr()]
            elif self.path == f"/repos/{REPO}/commits/{HEAD}/statuses?per_page=100":
                payload = [_good_status()]
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        changed_file = tmp_path / "changed.txt"
        changed_file.write_text("\n".join(CHANGED) + "\n", encoding="utf-8")
        api_base = f"http://127.0.0.1:{port}"

        out_ok = io.StringIO()
        code_ok = already_tested.main(
            [
                "--sha",
                SHA,
                "--tree",
                TREE,
                "--changed",
                str(changed_file),
                "--repo",
                REPO,
                "--api-base",
                api_base,
            ],
            env={"GITHUB_TOKEN": TOKEN},
            stdout=out_ok,
        )
        assert code_ok == 0
        assert out_ok.getvalue() == "already_tested=true\n"

        Handler.status_code = 500
        out_err = io.StringIO()
        code_err = already_tested.main(
            [
                "--sha",
                SHA,
                "--tree",
                TREE,
                "--changed",
                str(changed_file),
                "--repo",
                REPO,
                "--api-base",
                api_base,
            ],
            env={"GITHUB_TOKEN": TOKEN},
            stdout=out_err,
        )
        assert code_err == 0
        assert out_err.getvalue() == "already_tested=false\n"
    finally:
        server.shutdown()
        server.server_close()


def test_real_home_guard_includes_chair_token_path():
    from tests import real_home_guard

    assert "BTH_CHAIR_TOKEN_PATH" in real_home_guard.BTH_PATH_ENV_VARS


# ---------------------------------------------------------------------------
# update_test_durations.py tests (debt #4396)
# ---------------------------------------------------------------------------

_DURATIONS_SCRIPT = SCRIPTS_CI_DIR / "update_test_durations.py"


def _update_durations(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_DURATIONS_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _durations_tree(tmp_path: Path) -> Path:
    (tmp_path / "tests" / "nested").mkdir(parents=True)
    for name in ("tests/test_a.py", "tests/nested/test_b.py", "tests/test_c.py"):
        (tmp_path / name).write_text("", encoding="utf-8")
    return tmp_path


def test_durations_from_junit_sum_per_file(tmp_path: Path):
    root = _durations_tree(tmp_path)
    # xunit1 carries `file`; the default xunit2 only carries a dotted classname.
    (root / "junit.xml").write_text(
        "<testsuites><testsuite>"
        '<testcase file="tests/test_a.py" classname="tests.test_a" name="x" time="1.5"/>'
        '<testcase file="tests/test_a.py" classname="tests.test_a" name="y" time="2.0"/>'
        '<testcase classname="tests.nested.test_b.TestThing" name="z" time="0.25"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    res = _update_durations("junit.xml", "--output", "out.json", cwd=root)
    assert res.returncode == 0, res.stderr
    assert json.loads((root / "out.json").read_text()) == {
        "tests/nested/test_b.py": 0.25,
        "tests/test_a.py": 3.5,
    }


def test_durations_from_pytest_output_and_from_shard_json(tmp_path: Path):
    root = _durations_tree(tmp_path)
    (root / "pytest.log").write_text(
        "===== slowest durations =====\n"
        "2.00s call     tests/test_a.py::test_x[a b]\n"
        "0.50s setup    tests/test_a.py::test_x[a b]\n"
        "shard\tstep\t2026-01-01T00:00:00Z 4.00s call tests/nested/test_b.py::T::t\n"
        "3 passed in 9.00s\n",
        encoding="utf-8",
    )
    (root / "shard.json").write_text('{"tests/test_c.py": 7.0}', encoding="utf-8")
    res = _update_durations("pytest.log", "shard.json", "--output", "out.json", cwd=root)
    assert res.returncode == 0, res.stderr
    out = json.loads((root / "out.json").read_text())
    assert out == {"tests/nested/test_b.py": 4.0, "tests/test_a.py": 2.5, "tests/test_c.py": 7.0}
    # What it writes is what the shard script reads.
    assert shard_tests.load_durations(root / "out.json") == out


def test_durations_refuse_input_without_timings(tmp_path: Path):
    root = _durations_tree(tmp_path)
    (root / "quiet.log").write_text("....\n3 passed in 9.00s\n", encoding="utf-8")
    res = _update_durations("quiet.log", "--output", "out.json", cwd=root)
    assert res.returncode == 1
    assert "no per-test durations" in res.stderr
    assert not (root / "out.json").exists()
