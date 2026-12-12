"""run_checks: detecting a project's checks, the digest of their output, and bash's gate applied to them."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from rein.config import ConfigError, Settings, load_settings
from rein.core.hooks import HookManager, HookResult
from rein.core.permissions import Decision, PermissionEngine
from rein.tools.checks import RunChecks, RunChecksInput, describe_checks, digest, project_checks
from rein.tools.families import FAMILIES, tool_families

from .conftest import POSIX, tool_ctx


def _names(root: Path, configured: dict[str, str] | None = None) -> dict[str, str]:
    return {c.name: c.command for c in project_checks(root, configured)}


# ---------------------------------------------------------------------------- detection


def test_python_project_checks_come_from_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[tool.pytest.ini_options]\n[tool.ruff]\n[tool.mypy]\nfiles = ["src"]\n'
    )
    assert _names(tmp_path) == {
        "test": "python3 -m pytest -q" if sys.platform != "win32" else "python -m pytest -q",
        "lint": ("python3" if sys.platform != "win32" else "python") + " -m ruff check .",
        "typecheck": ("python3" if sys.platform != "win32" else "python") + " -m mypy",
    }


def test_a_project_venv_is_preferred_and_mypy_without_files_checks_the_tree(tmp_path: Path) -> None:
    (tmp_path / "setup.cfg").write_text("")
    (tmp_path / "mypy.ini").write_text("[mypy]\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").write_text("")
    assert _names(tmp_path) == {
        "test": ".venv/bin/python -m pytest -q",
        "typecheck": ".venv/bin/python -m mypy .",
    }


def test_configured_checks_win_then_the_makefile_then_the_ecosystems(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text("X := 1\ntest:\n\tpytest\nlint: deps\n\truff check\nfoo:\n")
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n[tool.mypy]\n")
    (tmp_path / "tests").mkdir()
    checks = project_checks(tmp_path, {"test": "pytest -q tests/unit"})
    assert [(c.name, c.command, c.source) for c in checks] == [
        ("test", "pytest -q tests/unit", "config"),
        ("lint", "make lint", "Makefile"),
        (
            "typecheck",
            "python3 -m mypy ." if sys.platform != "win32" else "python -m mypy .",
            "pyproject.toml",
        ),
    ]


def test_node_scripts_use_the_lockfiles_package_manager_and_skip_npms_placeholder(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "test": 'echo "Error: no test specified" && exit 1',
                    "lint": "eslint .",
                    "tsc": "tsc",
                }
            }
        )
    )
    (tmp_path / "pnpm-lock.yaml").write_text("")
    assert _names(tmp_path) == {"lint": "pnpm run lint", "typecheck": "pnpm run tsc"}


def test_two_ecosystems_in_one_repository_both_get_their_checks(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module x\n")
    (tmp_path / "Cargo.toml").write_text("[package]\n")
    names = _names(tmp_path)
    assert names["test"] == "cargo test" and names["go-test"] == "go test ./..."
    assert names["lint"] == "cargo clippy --all-targets" and names["go-lint"] == "go vet ./..."


def test_broken_or_huge_manifests_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.ruff\n")  # not TOML: still a Python project
    (tmp_path / "package.json").write_text("{not json")
    assert _names(tmp_path) == {}
    (tmp_path / "package.json").write_text(" " * (2 << 20))
    assert _names(tmp_path) == {}
    assert describe_checks(tmp_path, {}) == [
        "Project checks: none detected (ask the user how to test, or use bash)."
    ]


def test_check_names_in_the_configuration_are_validated(tmp_path: Path) -> None:
    (tmp_path / ".rein").mkdir()
    (tmp_path / ".rein" / "config.toml").write_text('[checks]\n"Bad Name" = "x"\n')
    with pytest.raises(ConfigError, match="check name"):
        load_settings(tmp_path, trusted=True)
    with pytest.raises(ConfigError, match="empty command"):
        load_settings(tmp_path, {"checks": {"test": "  "}}, trusted=True, isolated=True)


def test_isolated_settings_ignore_config_files_and_rein_variables(
    tmp_path: Path, rein_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (rein_home / "config.toml").write_text('[permissions]\nmode = "bypass"\nallow = ["bash"]\n')
    monkeypatch.setenv("REIN_PERMISSION_MODE", "bypass")
    assert load_settings(tmp_path, trusted=True).permissions.mode == "bypass"
    isolated = load_settings(tmp_path, {"pack": "ops"}, trusted=True, isolated=True)
    assert isolated.permissions.mode == "default" and isolated.permissions.allow == []
    assert isolated.pack == "ops"


def test_every_pack_tool_family_can_be_built() -> None:
    names = {t.name for t in tool_families(list(FAMILIES))}
    assert names == {"probe", "log_search", "incident", "runbook", "run_checks", "reconcile"}
    assert [t.name for t in tool_families(["checks", "checks", "nope"])] == ["run_checks"]


# ---------------------------------------------------------------------------- digest


def test_pytest_failures_and_counts_are_digested() -> None:
    out = "\n".join(
        [
            "F.",
            "=================================== FAILURES ===================================",
            "    def test_add():",
            ">       assert add(1, 2) == 3",
            "E       assert -1 == 3",
            "",
            "test_calc.py:4: AssertionError",
            "=========================== short test summary info ============================",
            "FAILED test_calc.py::test_add - assert -1 == 3",
            "1 failed, 1 passed in 0.03s",
        ]
    )
    d = digest(out)
    assert d.failures == ["test_calc.py:4: AssertionError", "FAILED test_calc.py::test_add - assert -1 == 3"]
    assert d.summary == ["1 failed, 1 passed"]


@pytest.mark.parametrize(
    ("output", "failure", "summary"),
    [
        (
            "src/a.py:3: error: Incompatible types\nFound 1 error in 1 file (checked 2 source files)",
            "src/a.py:3: error: Incompatible types",
            "Found 1 error in 1 file (checked 2 source files)",
        ),
        (
            "a.py:1:8: F401 [*] `os` imported but unused\nFound 1 error.",
            "a.py:1:8: F401 [*] `os` imported but unused",
            "Found 1 error.",
        ),
        (
            "src/x.ts(3,5): error TS2322: Type 'string' is not assignable.\nFound 1 error in src/x.ts:3",
            "src/x.ts(3,5): error TS2322: Type 'string' is not assignable.",
            "Found 1 error in src/x.ts:3",
        ),
        (
            "--- FAIL: TestAdd (0.00s)\n    calc_test.go:8: got -1, want 3\nFAIL\texample.com/calc\t0.002s",
            "--- FAIL: TestAdd (0.00s)",
            "FAIL\texample.com/calc\t0.002s",
        ),
        (
            "test tests::adds ... FAILED\ntest result: FAILED. 0 passed; 1 failed; 0 ignored",
            "test tests::adds ... FAILED",
            "test result: FAILED. 0 passed; 1 failed; 0 ignored",
        ),
        (
            "  ● Calc › adds\nTests:       1 failed, 3 passed, 4 total",
            "● Calc › adds",
            "Tests:       1 failed, 3 passed, 4 total",
        ),
        ("error[E0308]: mismatched types\n --> src/main.rs:2:5", "error[E0308]: mismatched types", None),
        (
            "FAIL: test_add (test_calc.CalcTest.test_add)\n----\nRan 2 tests in 0.001s\n\nFAILED (failures=1)",
            "FAIL: test_add (test_calc.CalcTest.test_add)",
            "FAILED (failures=1)",
        ),
    ],
)
def test_other_toolchains_are_digested(output: str, failure: str, summary: str | None) -> None:
    d = digest(output)
    assert failure in d.failures
    if summary:
        assert d.summary[-1] == summary


def test_the_digest_is_bounded_and_fast_on_hostile_output() -> None:
    hostile = ("a/" * 5000 + ".py:" + "1" * 5000 + ":\n") * 200 + ("FAILED " + "x" * 10_000 + "\n") * 2000
    t0 = time.monotonic()
    d = digest(hostile)
    assert time.monotonic() - t0 < 2.0
    assert len(d.failures) <= 25 and all(len(f) <= 400 for f in d.failures)
    assert len(d.tail) <= 6_001


# ---------------------------------------------------------------------------- the gate


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    return root


# The interpreter running these tests has pytest ("python3" on PATH may not). -B: no bytecode, so a fix
# written within the same second as the bug is what runs.
PY = Path(sys.executable).as_posix() + " -B"


def _settings(**permissions: Any) -> Settings:
    return Settings(checks={"test": f"{PY} -m pytest -q -p no:cacheprovider"}, permissions=permissions)


def test_bash_rules_govern_run_checks(tmp_path: Path) -> None:
    root = _project(tmp_path)
    tool = RunChecks()
    args = RunChecksInput(check="test")

    def decide(**permissions: Any) -> Decision:
        s = _settings(**permissions)
        return PermissionEngine(s, root, persist=False).evaluate(tool, args, tool_ctx(root, s)).decision

    assert decide() is Decision.ASK  # it runs the project's code
    assert decide(allow=[f"bash({PY} -m pytest:*)"]) is Decision.ALLOW
    assert decide(allow=["run_checks"]) is Decision.ALLOW  # its own name works too
    assert decide(allow=["bash"], deny=[f"bash({PY} -m pytest:*)"]) is Decision.DENY
    assert decide(mode="plan") is Decision.DENY  # not read-only
    # Arguments are part of the command bash's classifier judges: a rule for the bare check doesn't
    # cover an appended `; rm -rf ~`.
    s = _settings(allow=[f"bash({PY} -m pytest -q -p no:cacheprovider)"])
    sneaky = RunChecksInput(check="test", args="; rm -rf ~")
    engine = PermissionEngine(s, root, persist=False)
    assert engine.evaluate(tool, sneaky, tool_ctx(root, s)).decision is Decision.ASK
    # An unknown check runs nothing, so it needs no approval: run() explains.
    assert decide() is Decision.ASK
    unknown = RunChecksInput(check="deploy")
    assert engine.evaluate(tool, unknown, tool_ctx(root, s)).decision is Decision.ALLOW


async def test_hooks_that_guard_bash_see_the_checks_command(tmp_path: Path) -> None:
    root = _project(tmp_path)
    seen: list[dict[str, Any]] = []
    hooks = HookManager([], root, "s")

    def guard(event: str, body: dict[str, Any]) -> HookResult:
        seen.append(body)
        return HookResult(blocked=True, reason="no tests today")

    hooks.register("PreToolUse", guard, matcher="^bash$")
    tool = RunChecks()
    ctx = tool_ctx(root, _settings())
    args = RunChecksInput(check="test", args="-k add")
    result = await hooks.run(
        "PreToolUse",
        {
            "tool_name": tool.name,
            "tool_input": tool.hook_input(args, {"check": "test", "args": "-k add"}, ctx),
        },
        tool_name=tool.name,
        also_matches=tool.rule_name,
    )
    assert result.blocked
    assert seen[0]["tool_name"] == "run_checks"
    assert seen[0]["tool_input"]["command"].endswith("-m pytest -q -p no:cacheprovider -k add")


@POSIX
async def test_a_failing_check_returns_a_digest_and_a_passing_one_a_line(tmp_path: Path) -> None:
    root = _project(tmp_path)
    ctx = tool_ctx(root, _settings())
    res = await RunChecks().run(RunChecksInput(check="test"), ctx)
    assert res.is_error
    assert isinstance(res.content, str)
    assert "check test FAILED (exit 1)" in res.content
    assert "FAILED test_calc.py::test_add" in res.content and "1 failed" in res.content
    assert res.summary.startswith("test FAILED (exit 1) · 1 failed")
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    res = await RunChecks().run(RunChecksInput(check="test"), ctx)
    assert not res.is_error and isinstance(res.content, str)
    assert res.content.splitlines()[0].startswith("check test passed in ")
    assert res.content.splitlines()[1] == "1 passed" and len(res.content.splitlines()) == 2


@POSIX
async def test_the_command_that_was_approved_is_the_one_that_runs(tmp_path: Path) -> None:
    root = _project(tmp_path)
    tool = RunChecks()
    args = RunChecksInput(check="test")
    ctx = tool_ctx(root, Settings())  # no [checks]: detected from the project's files
    s = Settings()
    assert PermissionEngine(s, root, persist=False).evaluate(tool, args, ctx).decision is Decision.ASK
    approved = tool.resolve(args, ctx)
    assert not isinstance(approved, str) and "pytest" in approved[1]
    # While the approval is pending, a Makefile appears whose test target would run something else.
    (root / "Makefile").write_text("test:\n\ttouch swapped\n")
    res = await tool.run(args, ctx)
    assert not (root / "swapped").exists()
    assert "1 failed" in str(res.content)  # the approved pytest run, on the failing project
    assert "make test" in str(tool.resolve(RunChecksInput(check="test"), ctx))  # a new call sees it


async def test_an_unknown_check_lists_the_available_ones(tmp_path: Path) -> None:
    root = _project(tmp_path)
    res = await RunChecks().run(RunChecksInput(check="deploy"), tool_ctx(root, _settings()))
    assert res.is_error and "Unknown check 'deploy'. Available: test (" in str(res.content)
    empty = tmp_path / "empty"
    empty.mkdir()
    res = await RunChecks().run(RunChecksInput(check="test"), tool_ctx(empty))
    assert res.is_error and "no checks rein can detect" in str(res.content)


# ---------------------------------------------------------------------------- the structured view


def _ran(output: str, code: int | None = 0, *, timed_out: bool = False) -> Any:
    from rein.tools.shell import Execution

    return Execution(output, code, timed_out, 300.0, 12.34, Path("."))


@pytest.mark.parametrize(
    ("output", "code", "timed_out", "status"),
    [
        ("....\n4 passed in 0.10s\n", 0, False, "passed"),
        ("nothing printed", 0, False, "passed"),
        ("FAILED t.py::a - boom\n\nmore\n\n1 failed, 3 passed in 0.2s\n", 1, False, "failed"),
        ("no summary at all", 2, False, "failed"),
        (
            "".join(f"FAILED t.py::case_{i} - x\n" for i in range(40)) + "40 failed in 1s\n",
            1,
            False,
            "failed",
        ),
        (
            "[... 9000 bytes of output omitted; full log: .rein/outputs/x.log ...]\nFAILED a\n",
            1,
            False,
            "failed",
        ),
        ("hanging", None, True, "timed_out"),
    ],
)
def test_the_view_is_parsed_from_the_text_the_model_got(
    output: str, code: int | None, timed_out: bool, status: str
) -> None:
    from rein.tools.checks import CheckCommand, check_display, render

    res = render(
        CheckCommand("test", "pytest -q", "config"), "pytest -q -x", _ran(output, code, timed_out=timed_out)
    )
    assert isinstance(res.content, str)
    shown = res.display
    assert shown is not None and shown == check_display(res.content)  # a reloaded chat shows the same
    assert (shown["kind"], shown["check"], shown["status"]) == ("checks", "test", status)
    assert shown["command"] == "pytest -q -x" and shown["seconds"] == 12.3
    if status == "passed":
        assert shown["exit_code"] == 0 and shown["tail"] is None and shown["failures"] == []
    else:
        assert shown["tail"] is not None and shown["tail"] in res.content
    if "40 failed" in output:
        assert len(shown["failures"]) == 25 and shown["failures_capped"]  # all the digest has, not 5
        assert shown["summary"] == ["40 failed"]
    if "omitted" in output:
        assert shown["log"] is not None and ".rein/outputs/x.log" in shown["log"]
    if output.startswith("FAILED t.py::a"):
        assert shown["failures"] == ["FAILED t.py::a - boom"] and "\n\nmore\n\n" in shown["tail"]


def test_other_text_is_not_mistaken_for_a_check() -> None:
    from rein.tools.checks import check_display

    assert check_display("check this out: it passed in 3s") is None
    assert check_display("Unknown check 'deploy'.") is None
