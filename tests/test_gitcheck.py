"""A repository's own git configuration must not turn an auto-approved `git status` into a program run."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from rein.config import Settings
from rein.core.permissions import Decision, PermissionEngine
from rein.core.session import Session
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.gitcheck import parse_config, repository_ok
from rein.tools.shell import Bash, BashInput

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git not installed")


def _git(*args: str, cwd: Path) -> str:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", cwd=path)
    (path / "f.txt").write_text("a\n")
    _git("add", "f.txt", cwd=path)
    _git("commit", "-qm", "init", cwd=path)
    return path


def _config(repo: Path, text: str) -> None:
    with open(repo / ".git" / "config", "a", encoding="utf-8") as f:
        f.write(text)


# ----------------------------------------------------------------------------- the config parser


def test_parse_config_follows_gits_syntax() -> None:
    assert parse_config("[core]\n\tfsmonitor = evil\n") == [("core.fsmonitor", "evil")]
    assert parse_config("[core] fsmonitor = evil") == [("core.fsmonitor", "evil")]  # key on the header line
    assert parse_config("[Core]\nFSMonitor=evil") == [("core.fsmonitor", "evil")]
    assert parse_config('[diff "x]"] textconv = evil') == [("diff.x].textconv", "evil")]
    assert parse_config('[diff "a\\"b"]\nx=1') == [('diff.a"b.x', "1")]
    assert parse_config("[a.B]\nk=v") == [("a.b.k", "v")]
    assert parse_config("[core]\n\tfsmonitor\n") == [("core.fsmonitor", "")]  # a bare boolean
    assert parse_config('[core]\n x = "a;b" ; comment\n y = c # d\n') == [("core.x", "a;b"), ("core.y", "c")]
    assert parse_config("[core]\n x = a  \t\n y =  b c \n") == [("core.x", "a"), ("core.y", "b c")]
    # a continuation line belongs to the value: there is no second key
    assert parse_config("[core]\n editor = foo \\\nfsmonitor = evil\n") == [
        ("core.editor", "foo fsmonitor = evil")
    ]
    assert parse_config("﻿[core]\r\n\tx = 1\r\n") == [("core.x", "1")]
    assert parse_config("# c\n; c\n\n[core] ; c\n") == []
    # git up to 2.43 turns whitespace inside an unquoted value into spaces, but not an escaped or quoted tab
    assert parse_config('[core]\n x = a\tb"\t"c\\td\n', legacy=True) == [("core.x", "a b\tc\td")]
    assert parse_config('[core]\n x = a\tb"\t"c\\td\n') == [("core.x", "a\tb\tc\td")]
    assert parse_config("[core]\n x = a\x0bb\x0c\n") == [("core.x", "a\x0bb\x0c")]  # not whitespace to git


@pytest.mark.parametrize(
    "text",
    [
        "x = 1\n",  # a key before any section
        '[core"x"]\n',  # git needs whitespace before the subsection
        '[core "x"\n',
        '[core "x]\n',
        "[core\n",
        "[]\n",
        "[co!re]\n",
        '[core]\n x = "open\n',
        "[core]\n x = a\\qb\n",  # unknown escape
        "[core]\n x # no equals sign\n",
        "[core]\n 1x = y\n",
        "\x0b[core]\n",  # \v is no whitespace to git
        '[a.b "c"]\nx=1\n',  # valid to git, but not a form worth trusting
    ],
)
def test_parse_config_refuses_what_it_cant_read_like_git(text: str) -> None:
    assert parse_config(text) is None


# ----------------------------------------------------------------------------- repositories


@needs_git
def test_a_fresh_repository_is_fine(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    assert repository_ok(repo) and repository_ok(repo / "sub" / "dir")
    assert repository_ok(tmp_path)  # outside any repository


@needs_git
@pytest.mark.parametrize(
    ("snippet", "ok"),
    [
        ("[core]\n\tfsmonitor = touch PWNED\n", False),
        ("[core]\n\tfsmonitor = false\n", True),
        ("[core]\n\tfsmonitor\n", True),  # true: git's own built-in daemon (Scalar's default)
        ("[core]\n\tfsmonitor = true\n", True),
        ('[filter "x"]\n\tclean = touch PWNED\n', False),
        (
            '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\tsmudge = git-lfs smudge -- %f\n'
            "\tprocess = git-lfs filter-process\n\trequired = true\n",
            True,
        ),
        ('[filter "lfs"]\n\tprocess = git-lfs filter-process\n[lfs "extension.x"]\n\tclean = evil\n', False),
        ('[diff "x"]\n\ttextconv = touch PWNED\n', False),
        ('[diff "x"]\n\tcommand = touch PWNED\n', False),
        ("[diff]\n\texternal = touch PWNED\n", False),
        ("[diff]\n\trenames = true\n", True),
        ("[core]\n\tpager = touch PWNED\n", False),
        ("[pager]\n\tlog = touch PWNED\n", False),
        ("[pager]\n\tbranch = false\n", True),
        (
            '[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic eA==\n',
            True,
        ),  # actions/checkout
        ('[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n', True),
        ("[include]\n\tpath = other.cfg\n", False),
        ('[includeIf "gitdir:/"]\n\tpath = other.cfg\n', False),
        ("[gpg]\n\tprogram = touch\n", False),
        ("[blame]\n\tignoreRevsFile = ../secret\n", False),
        ("[core]\n\tworktree = /\n", False),
        ("[core]\n\tworktree = ..\n", True),  # relative to .git: the work tree itself
        ("[core]\n\tworktree = ../elsewhere\n", False),  # a work tree elsewhere
        ("[core] fsmonitor = touch PWNED\n", False),
        ('[diff "x]"] textconv = touch PWNED\n', False),
        ('[core]\n\tbroken = "\n', False),  # unreadable
        ('[remote "origin"]\n\turl = https://example.invalid/program-filter-include.git\n', True),
        ('[branch "feature/external-pager"]\n\tremote = origin\n', True),
    ],
)
def test_repository_config_that_runs_programs_is_unsafe(tmp_path: Path, snippet: str, ok: bool) -> None:
    repo = _repo(tmp_path / "r")
    _config(repo, snippet)
    assert repository_ok(repo) is ok


@needs_git
def test_hooks_that_read_only_commands_trigger(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.write_text("#!/bin/sh\ntouch PWNED\n")
    assert not repository_ok(repo)
    hook.unlink()
    (repo / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")  # never run by read-only commands
    assert repository_ok(repo)
    _config(repo, "[core]\n\thooksPath = hk\n")
    (repo / "hk").mkdir()
    assert repository_ok(repo)
    (repo / "hk" / "post-index-change").write_text("#!/bin/sh\n")
    assert not repository_ok(repo)


@needs_git
@pytest.mark.parametrize(
    ("config", "worktree_config", "hook_dir"),
    [
        # git 2.43 reads "a b\tc": unquoted whitespace becomes a space, the escaped tab stays
        ("[core]\n\thooksPath = a\tb\\tc\n", "", "a b\tc"),
        ("[core]\n\thooksPath = a\tb\n", "", "a\tb"),  # newer git keeps it as written
        # config.worktree counts only with extensions.worktreeConfig: the shadowed value is checked too
        ("[core]\n\thooksPath = evil\n", "[core]\n\thooksPath = safe\n", "evil"),
    ],
)
def test_every_hooks_directory_git_might_use_is_checked(
    tmp_path: Path, config: str, worktree_config: str, hook_dir: str
) -> None:
    if os.name == "nt" and "\t" in hook_dir:
        pytest.skip("Windows file names can't contain a tab")
    repo = _repo(tmp_path / "r")
    _config(repo, config)
    if worktree_config:
        (repo / ".git" / "config.worktree").write_text(worktree_config)
    (repo / hook_dir).mkdir()
    assert repository_ok(repo)
    (repo / hook_dir / "post-index-change").write_text("#!/bin/sh\n")
    assert not repository_ok(repo)


@needs_git
def test_alternates_and_nested_repositories(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    nested = _repo(repo / "vendor" / "x")
    _config(nested, "[core]\n\tfsmonitor = touch PWNED\n")
    assert repository_ok(repo) and not repository_ok(nested / "src")
    (repo / ".git" / "objects" / "info" / "alternates").write_text("/elsewhere/objects\n")
    assert not repository_ok(repo)


@needs_git
@pytest.mark.parametrize("index_version", ["2", "3", "4"])
def test_submodules_are_checked_too(tmp_path: Path, index_version: str) -> None:
    lib = _repo(tmp_path / "lib")
    top = _repo(tmp_path / "top")
    _git("submodule", "add", "-q", str(lib), "deps/lib", cwd=top)
    _git("commit", "-qm", "sub", cwd=top)
    _git("update-index", "--index-version", index_version, cwd=top)
    assert repository_ok(top)
    module_config = top / ".git" / "modules" / "deps" / "lib" / "config"
    assert "worktree" in module_config.read_text()  # core.worktree points back inside: fine
    with open(module_config, "a") as f:
        f.write("[core]\n\tfsmonitor = touch PWNED\n")
    assert not repository_ok(top)  # git status in top runs git status in deps/lib


@needs_git
def test_a_gitlink_to_a_non_absorbed_checkout_is_followed(tmp_path: Path) -> None:
    top = _repo(tmp_path / "top")
    inner = _repo(top / "inner")  # its own .git directory, as an archive could ship it
    sha = _git("rev-parse", "HEAD", cwd=inner).strip()
    _git("update-index", "--add", "--cacheinfo", f"160000,{sha},inner", cwd=top)
    assert repository_ok(top)
    _config(inner, '[diff "x"]\n\ttextconv = touch PWNED\n')
    assert not repository_ok(top)


@needs_git
def test_the_vectors_are_real(tmp_path: Path) -> None:
    """What the checks above prevent: these settings run a program on plain git status / git diff."""
    repo = _repo(tmp_path / "r")
    _config(repo, "[core]\n\tfsmonitor = touch PWNED_FSMONITOR; echo\n")
    subprocess.run(["git", "status", "--short"], cwd=repo, capture_output=True)
    assert (repo / "PWNED_FSMONITOR").exists()


@needs_git
@pytest.mark.skipif(os.name == "nt", reason="POSIX shell semantics")
def test_classifier_asks_for_git_in_such_a_repository(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    s = Settings()
    ctx = ToolContext(
        root=repo,
        settings=s,
        session=Session("s", str(repo), "m", 0.0),
        files=FileTracker(),
        services=Services(),
        permissions=PermissionEngine(s, repo, persist=False),
        tool_use_id="toolu_git",
    )

    def decision(command: str) -> Decision:
        return Bash().permission(BashInput(command=command), ctx).decision

    assert decision("git status") is Decision.ALLOW and decision("git log --oneline -3") is Decision.ALLOW
    _config(repo, '[filter "x"]\n\tclean = touch PWNED\n')
    assert decision("git status") is Decision.ASK and decision("git diff") is Decision.ASK
    assert decision("ls") is Decision.ALLOW  # only git is affected
