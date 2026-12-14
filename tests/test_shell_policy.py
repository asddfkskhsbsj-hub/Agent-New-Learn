"""The read-only classifier and the permission rules for shell commands (bosun/tools/shell_policy.py).

A command the classifier calls read-only runs without approval, also in plan mode and in sub-agents, so
these tables are the contract: everything in an ASKS table must ask (and be refused in plan mode), and
everything in a RUNS table must keep running without a prompt.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bosun.config import Settings
from bosun.core.permissions import Decision, PermissionEngine
from bosun.tools.shell import Bash, BashInput, danger, is_read_only, split_command, suggest_rule

from .conftest import POSIX, git, needs_git, tool_ctx, workspace


def _needs(command: str) -> None:
    tool = command.split()[0]
    if (
        tool in ("git", "rg") and shutil.which(tool) is None
    ):  # (optional programs; builtins such as cd aren't)
        pytest.skip(f"{tool} not installed")


# ----------------------------------------------------------------------------- commands that must ask, and commands that must keep running

ASKS_EVERYWHERE = [
    # files and output
    "sort --compress-program=sh README.md",
    "uniq README.md overwritten.txt",
    "tree -o listing.txt",
    "find . -fprint0 out.bin",
    "echo data >| README.md",
    "printenv",
    "echo $OPENAI_API_KEY",
    "cat .env",
    "head ~/.ssh/id_rsa",
    "cat /proc/1/environ",
    "cat /etc/passwd",
    # search and edit
    "rg --pre=sh pattern",
    "rg --hidden API_KEY",
    "sed -n '1e touch /tmp/pwned' README.md",
    "sed 's/a/b/w out.txt' README.md",
    "sed -ne 's/x/y/e' README.md",
    "grep -r SECRET .",
    # rg on a directory (or on none: the working directory) reads every file below it.
    "rg TODO src",
    # git
    "git -ccore.fsmonitor='touch /tmp/pwned' status",
    "git grep -Ocat TODO",
    "git reflog delete HEAD@{0}",
    # ps
    "ps eww 1",
    # cd
    "cd / && cat etc/passwd",
    "cd .. && cat secret.txt",
    # programs, expansions and syntax
    "./build.sh --help",  # a script with a "harmless" flag still runs the script
    "make version",
    # Version and help flags can run repository code (pytest -h imports conftest.py; asdf/mise
    # shims and rust-toolchain.toml pick project-specified binaries), so they ask.
    "python3 --version",
    "docker version",
]


RUNS_EVERYWHERE = [
    # files and output
    "ls -la",
    "cat README.md",
    "find . -name '*.py'",
    "wc -l README.md | sort -n",
    # search and edit
    "grep -n foo README.md",
    "rg TODO README.md",
    "sed -n 1,20p README.md",
    "sed 's/a/b/g' README.md",
    # git
    "git status",
    "git --no-pager log --oneline -3",
    "git diff HEAD~1",
    # cd
    "cd src && ls",
]


ASKS = [
    # files and output
    "cat $HOME/notes.txt",
    "cat ${HOME}/notes.txt",
    "cat $HISTFILE",
    "cat .e*",
    "cat .en?",
    "head -n 5 .[e]nv",
    "cat .{e,x}nv",
    "cat ~-/notes.txt",
    "cat ~+/notes.txt",
    "date -f /etc/hostname",
    "tree --fromfile notes.txt",
    "du --files0-from=notes.txt",
    "less +!id README.md",
    "cat .ENV",
    "sort --files0-from=/etc/hostname",
    r"echo \$\(touch\ X\); echo ${_@P}",  # prompt expansion runs the substitution
    r"echo x[\$\(touch\ X\)]; echo ${!_}",
    r"test -v a[\$\(touch\ X\)]",
    r"printf -v a[\$\(touch\ X\)] x",
    "sort --compress-prog=sh README.md",  # an abbreviation of --compress-program
    "cat < .env",
    "diff -rN . src",
    "cat .[[:alpha:]]nv",
    "cat .[^x]nv",
    "date -f/etc/hostname",
    "file -f/etc/hostname",
    "du --files0=/etc/hostname",
    "find -files0-from /etc/hostname",
    "echo FAKE_TOKEN; echo ${!_}",
    "sort -oX README.md",
    "less README.md",
    "diff -N . src",  # compares the files directly inside both directories: prints .env
    "ls () ( touch PWNED ); ls",  # a function definition (shlex doesn't split at parentheses)
    "echo #'\ntouch PWNED\n#'",  # a comment, then newlines
    "cat $'.env'",
    'cat $"../outside.txt"',
    "cat {.e,{x}}nv",
    "sort -t\r .env",
    "cut -f1 -d\r .env",
    "ls &>1",
    "ls >&out",
    "cat $?",
    "echo hi &",
    "cat <<EOF",
    "echo $OLDPWD",
    "echo $HOME",
    "cat $HOME/.gitconfig",
    # search and edit
    "grep KEY .*",
    "grep -d recurse KEY .",
    "grep --directories=recurse KEY .",
    "grep -eroot /etc/passwd",  # pattern attached to -e: /etc/passwd is still a file
    "grep -ie root /etc/passwd",
    "grep -f /etc/passwd README.md",
    "sed -n -e p /etc/passwd",
    "rg -g '*.py' TODO",  # a glob re-includes ignored and hidden files
    "sed -l 5 'e touch X' README.md",
    "rg -g '*' SECRET",
    "rg -iuu SECRET",
    "sed --in s/hi/x/ README.md",
    "rg SECRET",  # searches the working directory recursively
    "rg SECRET src",
    r"sed $' s/x/y\x2f\x3be touch PWNED\x3bs\x2fa\x2fb/' README.md",
    r"sed p {--expression=e\ touch\ PWNED,{x}} README.md",
    "grep -f README.md .env",
    "rg -f README.md .env README.md",
    "grep -e x --label=$PWD README.md",
    # git
    "git grep --open-files=sh -e x",
    "git grep -iOsh x",
    "git -C vendor/x remote show origin",
    "git grep --no-index -e SECRET",
    "git diff --no-index /dev/null .e*",
    "git remote -v add evil https://example.invalid/x.git",
    "git grep --untracked --no-exclude-standard -e SECRET",
    "git grep --untr -e SECRET",
    "git blame --ignore-revs-file .env README.md",
    "git blame -S .env README.md",
    "git branch --edit-desc",
    "git branch -uother",
    "git branch --set-upstream-to=other",
    "git branch newbranch",
    "git branch -l newbranch",
    "git tag v9",
    "git config user.name",
    "git config --global --list",
    "git config edit",
    "git remote -v",
    # git diff reads plain files outside a repository, or with a path outside the work tree
    "git diff /dev/null .env",
    "git diff /dev/null /etc/passwd",
    "git diff ../outside.txt README.md",
    "git diff README.md .env",
    "git -P diff -- /dev/null .env",
    # bash splits and globs an unquoted expansion: a directory name becomes options
    "git grep -e $PWD",
    "git show HEAD:.env",
    "git blame .env",
    "git log -p -- .env",
    "git cat-file -p HEAD:.env",
    "git log -- ':(top).env'",
    "git diff HEAD~1:.env HEAD:.env",
    "git diff . src",  # outside a repository: a recursive comparison of plain files
    "git log --pretty=%G?",  # signature verification runs gpg
    "git log --format='%GS %s'",
    "git log --show-signature",
    "git log --show-sig",
    "git branch --format='%(signature)' --list",
    "git cat-file --filters HEAD:big.bin",  # runs smudge filters: Git LFS downloads, with credentials
    "git cat-file --filt HEAD:big.bin",
    "git cat-file --batch --filters",
    # jq
    "jq -n env",
    # a quoted filter is judged as written, so jq's own environment variable is refused by name
    "jq -n '$ENV'",
    "jq -n 'import \"x\" as $x; $x'",
    "jq -R . -e /etc/passwd",  # jq's -e takes no value
    "jq -n $'\\x65nv'",
    "jq -f -R .env",
    "jq -f prog.jq README.md",
    "jq -n --arg v $PWD .",
    "jq -n '$ENV.PATH'",
    "jq -n '$ ENV'",  # jq 1.6 reads `$ ENV` as $ENV
    # ps
    # ps prints environments with BSD e, also inside a dash cluster that falls back to BSD parsing
    "ps -auxwwe",
    "ps -auxe",
    "ps e",
    "ps axe",
    "ps -ue",
    "ps -aux",
    "ps -u -axwwe",  # the SysV value fails, and procps parses everything again as BSD options
    "ps -s -axwwe",
    "ps -g -axwwe",
    "ps -u nosuchuser",
    "ps -o -axwwe",
    "ps --sort -pcpu",
    "ps -eHT",  # thread view with hierarchy: procps falls back to BSD, where e prints environments
    "ps -e --forest -T",
    "ps -eMTwoargs",
    "ps -eL",
    "ps -eH",
    "ps -ey",
    "ps -efoargs:999 -p1 --deselect",  # procps fails the SysV parse, and BSD e prints environments
    "ps --pid=1 -efOargs",
    "ps -e -p 1",
    "ps -ep1",
    "ps -e --deselect",
    "ps -e --ppid 1",
    # cd
    "cd $HOME && cat .bash_history",
    "cd ~- && cat notes.txt",
    "cd */ && cat x",
    "cd nonexistent; cat ../outside.txt",
    "cd src | true; cat ../outside.txt",
    "cd a/../../outdir; cat secret.txt",
    # a cd with a redirection changes directory just the same
    "cd / <README.md; head -3 etc/passwd",
    "cd .. <README.md; cat outside.txt",
    # programs, expansions and syntax
    "tools/cat README.md",  # a program shipped by the repository
    r"$'\x2e\x2fevil' --help",
    "pytest -h",  # imports conftest.py
    ">/dev/null cd /; head -2 etc/passwd",
]


RUNS = [
    # files and output
    "cat README.md",
    "cat src/*.py",
    "head -n 3 README.md",
    "cut -d , -f 1 README.md",
    "echo $?",  # (not $HOME: bash splits an unquoted expansion into words, so it asks)
    "ls -la",
    "cat -n README.md",
    "head -20 README.md",
    "wc -l < README.md",
    "find . -name '*.py' -type f",
    "date +%Y-%m-%d",
    "diff README.md src/a.py",
    # search and edit
    "grep -n 'a.*b' README.md",
    "grep -e TODO README.md",
    "sed -n 1,5p README.md",
    "grep -n -A 3 'x = 1$' src/a.py",
    "rg -n x src/a.py",
    "rg --files",
    "sed '$d' README.md",
    # git
    "git status --short",
    "git stash list",
    "git diff",
    "git diff --stat",
    "git diff HEAD~1",
    "git diff -- src",
    "git diff README.md src/a.py",  # two readable project files: harmless even as plain files
    "git log -- src/a.py",
    "git show HEAD:src/a.py",
    # jq
    "jq .name package.json",
    "jq --arg x v .name package.json",
    "jq '.env' data.json",
    "jq '$x' data.json",
    # ps
    "ps",
    "ps aux",
    "ps -A",
    "ps -p 1 -o pid,etime,cmd",
    "ps -eo pid,ppid,cmd" if not sys.platform.startswith(("darwin", "freebsd")) else "ps -o pid,ppid,cmd",
    "ps -fp 1",
    "ps axo pid,comm",
    "ps -p 1,2 -o pid=",
    "ps --sort=-pcpu",
    # cd
    "cd src && cat a.py",
]


RUNS_IN_A_REPOSITORY = [
    # files and output
    "wc -l *",  # bash's * skips dotfiles: .env is not among the matches
    "file *",
    "head -n 3 *",
    "echo $?",
    "test $? -eq 0",
    "ls >/dev/null 2>&1",
    "ls 2>/dev/null | head -1",
    "cat README.md 1>&2",
    # search and edit
    "grep -n x *",
    "sed '$d' README.md",
    "grep -f README.md src/a.py",
    # git
    "git branch --list 'feat*'",
    "git branch -a",
    "git tag -l 'v1*'",
    "git tag",
    "git remote",
    # jq
    "jq '$x' data.json",  # a quoted $ is literal: only the program sees it
    "jq '.a' data.json",
    # ps
    "ps",
    "ps aux",
    "ps -p 1 -o pid,etime,cmd",
    # cd
    "cd src && cat a.py",
    "cd ./src; cat a.py",
]


def _asks(root: Path, command: str) -> None:
    assert Bash().permission(BashInput(command=command), tool_ctx(root)).decision is Decision.ASK, command
    plan = tool_ctx(root, mode="plan")  # where an ALLOW would run it with no approval at all
    assert plan.permissions.evaluate(Bash(), BashInput(command=command), plan).decision is Decision.DENY, (
        command
    )


@pytest.mark.parametrize("command", ASKS_EVERYWHERE)
def test_asks_on_every_platform(tmp_path: Path, command: str) -> None:
    _asks(workspace(tmp_path), command)


@pytest.mark.parametrize("command", RUNS_EVERYWHERE)
def test_runs_on_every_platform(tmp_path: Path, command: str) -> None:
    _needs(command)
    root = workspace(tmp_path)
    assert Bash().permission(BashInput(command=command), tool_ctx(root)).decision is Decision.ALLOW, command


@pytest.mark.parametrize("command", ASKS)
@POSIX
def test_asks(tmp_path: Path, command: str) -> None:
    _asks(workspace(tmp_path), command)


@pytest.mark.parametrize("command", RUNS)
@POSIX
def test_runs(tmp_path: Path, command: str) -> None:
    _needs(command)
    root = workspace(tmp_path)
    assert Bash().permission(BashInput(command=command), tool_ctx(root)).decision is Decision.ALLOW, command


@pytest.mark.parametrize("command", RUNS_IN_A_REPOSITORY)
@needs_git
@POSIX
def test_runs_in_a_repository(tmp_path: Path, command: str) -> None:
    root = workspace(tmp_path)
    git("init", "-q", cwd=root)
    assert Bash().permission(BashInput(command=command), tool_ctx(root)).decision is Decision.ALLOW, command


# ----------------------------------------------------------------------------- classifying a command line


@pytest.mark.parametrize(
    ("cmd", "read_only"),
    [
        ("ls -la", True),
        ("git status && git diff --stat", True),
        ("cat a | grep b | wc -l", True),
        ("ls 2>/dev/null", True),
        ("pytest -q 2>&1 | tail -3", False),
        ("git diff --output=patch.txt", False),
        ("sed -i s/a/b/ f", False),
        ("echo x >> log", False),
        ("find . -name '*.pyc' -delete", False),
        ("git branch -D old", False),
        ("git branch --show-current", True),
        ("FOO=1 ls", False),
        ("python --version", False),  # version managers and `pytest -h` can run repository code: asks
    ],
)
@POSIX
def test_read_only_classification(cmd, read_only, tmp_path):
    parts = split_command(cmd)
    assert parts is not None  # (judged from an empty directory: the checkout's own .git is no fixture)
    assert all(is_read_only(p, None, tmp_path) for p in parts) is read_only


@POSIX
def test_complex_commands_are_not_split():
    assert split_command("echo $(rm -rf /)") is None
    assert split_command("cat <<EOF\nx\nEOF") is None


@POSIX
def test_suggestions():
    assert suggest_rule(["npm", "run", "lint"]) == "bash(npm run:*)"
    assert suggest_rule(["make", "test", "2", ">&", "1"]) == "bash(make test:*)"
    assert suggest_rule(["./build.sh"]) == "bash(build.sh:*)"


def test_destructive_commands_warn_and_get_no_standing_rule():
    for c in ("rm -rf /*", "rm -rf ~/", "rm -rf $HOME/", "rm -rf --no-preserve-root /"):
        assert danger(c), c
    assert suggest_rule(["rm", "-rf", "build"]) is None
    assert suggest_rule(["npm", "test"]) == "bash(npm test:*)"


# ----------------------------------------------------------------------------- how bash would see it


@POSIX
def test_globs_are_expanded_relative_to_cwd_even_with_metacharacters_in_its_path(tmp_path: Path) -> None:
    root = tmp_path / "proj[1]"
    root.mkdir()
    (root / ".env").write_text("SECRET=1\n")
    assert Bash().permission(BashInput(command="cat .e*"), tool_ctx(root)).decision is Decision.ASK


@POSIX
def test_glob_matches_that_look_like_options_ask(tmp_path: Path) -> None:
    root = workspace(tmp_path, env=False, extra={"--expression=e touch PWNED": ""})
    for command in ("sed -n p *", "cat *", "wc -l *"):
        assert Bash().permission(BashInput(command=command), tool_ctx(root)).decision is Decision.ASK, command


@POSIX
def test_a_directory_name_cannot_smuggle_options(tmp_path: Path) -> None:
    root = workspace(tmp_path)
    hostile = root / "w -Osh -e PWNED"
    hostile.mkdir()
    ctx = tool_ctx(root)
    ctx.cwd = hostile
    for command in ("git grep -e $PWD", "grep -e x --label=$PWD", "ls $PWD", "echo $PWD"):
        assert Bash().permission(BashInput(command=command), ctx).decision is Decision.ASK, command


@POSIX
def test_cd_with_cdpath_or_hidden_redirection_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = workspace(tmp_path)
    ask = lambda c: Bash().permission(BashInput(command=c), tool_ctx(root)).decision is Decision.ASK  # noqa: E731
    assert not ask("cd src; cat a.py")
    monkeypatch.setenv("CDPATH", str(tmp_path / "outdir"))
    assert ask("cd src; cat a.py")  # CDPATH may send a relative cd anywhere
    assert not ask("cd ./src; cat a.py")  # ./ is never looked up in CDPATH
    monkeypatch.delenv("CDPATH")
    assert ask("2>/dev/null cd /; cat etc/hostname")


@POSIX
def test_cd_is_followed_the_way_bash_resolves_it(tmp_path: Path) -> None:
    root = workspace(tmp_path)  # has a -> deep/dir
    (root / "x").mkdir()
    os.symlink(tmp_path / "outdir", root / "x" / "up")  # a planted link out of the workspace
    ask = lambda c: Bash().permission(BashInput(command=c), tool_ctx(root)).decision is Decision.ASK  # noqa: E731
    assert ask("cd a/../x && cat up/secret.txt")  # bash lands in x (logically), where up leads outside
    assert ask("cd x && cat up/secret.txt")


@POSIX
def test_a_deleted_working_directory_is_judged_from_where_bash_runs(tmp_path: Path) -> None:
    root = workspace(tmp_path)
    gone = root / "src" / "gone"
    gone.mkdir()
    ctx = tool_ctx(root)
    ctx.cwd = gone
    gone.rmdir()  # run() falls back to the root, so `..` is outside the workspace there
    assert Bash().permission(BashInput(command="cat ../outside.txt"), ctx).decision is Decision.ASK


@POSIX
def test_windows_paths_are_judged_after_msys_conversion(tmp_path: Path) -> None:
    from bosun.tools.shell_policy import lex, unsafe_parts

    root = workspace(tmp_path)

    def to_native(raw: str) -> str:  # stands in for Git Bash's /c/... spelling of C:\...
        return str(root) + raw[len("/msys") :] if raw.startswith("/msys") else raw

    def unsafe(command: str) -> bool:
        parts = lex(command)
        assert parts is not None
        return bool(unsafe_parts(parts, root, [root], to_native=to_native))

    assert unsafe("cat /msys/.e*") and unsafe("cat /msys/.env")
    assert not unsafe("cat /msys/README.md") and not unsafe("diff /msys/README.md /msys/src/a.py")


def test_msys_home_follows_home(monkeypatch: pytest.MonkeyPatch) -> None:
    from bosun.tools.shell import _msys_to_native

    monkeypatch.setenv("HOME", "/c/Users/me")
    assert _msys_to_native("~/x") == "C:/Users/me/x" and _msys_to_native("~") == "C:/Users/me"
    monkeypatch.setenv("HOME", "D:\\home\\me")
    assert _msys_to_native("~/x") == "D:/home/me/x"
    assert _msys_to_native("~other/x") == "~other/x" and _msys_to_native("/c/x") == "C:/x"
    monkeypatch.delenv("HOME")
    assert _msys_to_native("~/x") == "~/x"


@POSIX
def test_git_diff_directories_in_git_bash_spelling(tmp_path: Path) -> None:
    from bosun.tools.shell_policy import lex, unsafe_parts

    root = workspace(tmp_path)

    def to_native(raw: str) -> str:  # stands in for Git Bash's /c/... spelling of C:\...
        return str(root) + raw[len("/msys") :] if raw.startswith("/msys") else raw

    parts = lex("git diff /msys /msys/src")
    assert parts is not None and unsafe_parts(parts, root, [root], to_native=to_native)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="procps: -e selects every process")
def test_ps_every_process_forms_still_run_and_print_no_environment(tmp_path: Path) -> None:
    root = workspace(tmp_path)
    forms = ["ps -ef", "ps -eF", "ps -e -f", "ps -eo pid,ppid,cmd", "ps -ef --no-headers", "ps -A -p 1"]
    forms += ["ps -eo user:20,pid,args --sort=-pid", "ps -efw", "ps -eOargs"]
    marker = "R6PS" + os.urandom(4).hex()
    sleeper = subprocess.Popen(["sleep", "60"], env={"PATH": os.environ["PATH"], "R6SECRET": marker})
    try:
        for command in forms:
            check = Bash().permission(BashInput(command=command), tool_ctx(root))
            assert check.decision is Decision.ALLOW, command
            out = subprocess.run(command.split(), capture_output=True, text=True, errors="replace")
            assert marker not in out.stdout + out.stderr, command
    finally:
        sleeper.kill()


def test_bad_additional_dirs_do_not_break_shell_checks(tmp_path: Path) -> None:
    s = Settings(permissions={"additional_dirs": ["~nosuchuser-bosun/shared"]})
    assert Bash().permission(BashInput(command="ls"), tool_ctx(tmp_path, s)).decision is Decision.ALLOW


# ----------------------------------------------------------------------------- the lexer


def test_lexer_accepts_only_the_unambiguous_subset() -> None:
    from bosun.tools.shell_policy import lex

    parts = lex("ls -la && git status || echo 'a b' \"c d\" | wc -l; true")
    assert parts is not None and [p.texts for p in parts] == [
        ["ls", "-la"],
        ["git", "status"],
        ["echo", "a b", "c d"],
        ["wc", "-l"],
        ["true"],
    ]
    for command in (
        "echo $(x)", "echo `x`", 'echo "$x"', "echo ${x}", "echo $'x'", 'echo $"x"', "ls &", "ls |& cat",
        "cat <<EOF", "cat <<< x", "ls >| f", "ls >&f", "ls <> f", "echo a\nb", "echo a\rb", "echo #x",
        "f() { :; }", "(ls)", "{ ls; }", "echo [a]", "echo \\x", "echo !x", "; ls", "ls && && ls", "ls >",
        "ls;;", "cat <(x)", "echo 'open", 'echo "open', "", "echo $1", "echo $$",
    ):  # fmt: skip
        assert lex(command) is None, command


def test_lexer_redirections() -> None:
    from bosun.tools.shell_policy import lex

    def one(command: str) -> Any:
        parts = lex(command)
        assert parts is not None and len(parts) == 1, command
        return parts[0]

    assert one("ls > out").writes and one("ls >> out").writes and one("ls &>1").writes
    assert not one("ls >/dev/null 2>&1").writes and not one("ls 2>/dev/null").writes
    assert not one("ls >&2").writes and not one("ls &>/dev/null").writes
    p = one("ls 2 >x")  # `2 >x`: the 2 is an argument, not a descriptor
    assert p.texts == ["ls", "2"] and p.writes
    p = one("cat 1 <README.md")
    assert p.texts == ["cat", "1"] and p.inputs == ["README.md"]
    assert one(">/dev/null cd /").redirect_first
    assert lex("cat < *.md") is None and lex("cat < ~/x") is None and lex("ls > $HOME/x") is None
    p = one("ls *.py '*.md' $?")
    assert lex("echo $HOME") is None and lex("echo $PWD") is None  # bash splits and globs them
    assert [(w.glob, w.var) for w in p.words] == [
        (False, False),
        (True, False),
        (False, False),
        (False, True),
    ]


# ----------------------------------------------------------------------------- permission rules on shell commands


def test_opaque_commands_never_match_pattern_rules(tmp_path: Path) -> None:
    root = workspace(tmp_path)
    s = Settings(permissions={"allow": ["bash(npm test:*)"], "deny": ["bash(rm:*)"]})
    ctx = tool_ctx(root, s)
    check = ctx.permissions.evaluate(Bash(), BashInput(command="npm test && touch X #$("), ctx)
    assert check.decision is Decision.ASK
    for cmd in ("echo $(date) && rm -rf build", "(rm -rf build)", "npm test; { rm -rf build; }"):
        assert ctx.permissions.evaluate(Bash(), BashInput(command=cmd), ctx).decision is Decision.DENY, cmd


@POSIX
def test_deny_rules_reach_every_command_the_shell_could_run(tmp_path: Path) -> None:
    root = workspace(tmp_path)
    ctx = tool_ctx(root, Settings(permissions={"deny": ["bash(touch:*)", "bash(cat:*)"]}))
    for command in ("ls () ( touch X ); ls", "echo #'\ntouch X\n#'", "ls; touch X", "cat README.md"):
        check = ctx.permissions.evaluate(Bash(), BashInput(command=command), ctx)
        assert check.decision is Decision.DENY, command


@pytest.mark.parametrize(
    "cmd",
    [
        "git diff >> .git/hooks/pre-commit",
        "npm test 2>&1 > ../outside.txt",
        "npm test > out.txt",
        "ls && npm test > out.txt",
    ],
)
def test_prefix_allow_rule_does_not_cover_a_redirection_that_writes(project: Path, cmd: str) -> None:
    s = Settings()
    s.permissions.allow = ["bash(git diff:*)", "bash(npm test:*)"]
    eng = PermissionEngine(s, project, persist=False)
    check = eng.evaluate(Bash(), BashInput(command=cmd), tool_ctx(project, s, engine=eng))
    assert check.decision is Decision.ASK
    assert check.suggest is None  # no standing rule offered for a write through a redirection


def test_prefix_allow_rule_still_covers_the_plain_command(project: Path) -> None:
    s = Settings()
    s.permissions.allow = ["bash(npm test:*)"]
    eng = PermissionEngine(s, project, persist=False)
    for cmd in ("npm test", "npm test --watch=false", "npm test >/dev/null 2>&1"):
        assert (
            eng.evaluate(Bash(), BashInput(command=cmd), tool_ctx(project, s, engine=eng)).decision
            is Decision.ALLOW
        )


def test_bare_bash_grant_and_deny_rules_still_apply_to_redirections(project: Path) -> None:
    s = Settings()
    s.permissions.allow = ["bash"]
    eng = PermissionEngine(s, project, persist=False)
    ctx = tool_ctx(project, s, engine=eng)
    assert eng.evaluate(Bash(), BashInput(command="npm test > out.txt"), ctx).decision is Decision.ALLOW
    s2 = Settings()
    s2.permissions.deny = ["bash(npm test:*)"]
    eng2 = PermissionEngine(s2, project, persist=False)
    check = eng2.evaluate(Bash(), BashInput(command="npm test > out.txt"), tool_ctx(project, s2, engine=eng2))
    assert check.decision is Decision.DENY


# ---------------------------------------------------------------------------- destructive pushes


DESTRUCTIVE_PUSHES = [
    "git push --force origin main",
    "git push origin main --force",
    "git push origin main -f",
    "git push -fu origin main",
    "git push -uf origin main",
    "git push origin +main",
    "git push origin +HEAD:main",
    "git push --force-with-lease origin main",
    "git push origin main --force-with-lease=main:abc123",
    "git push origin main --force-if-includes",
    "git -C repo push origin main --force",
    "git -c push.default=current push origin -f",
    "GIT_TRACE=1 git push origin main -f",
    "git push origin --delete feature",
    "git push origin -d feature",
    "git push origin :feature",
    "git push --prune origin",
    "git push origin --mirror",
    "cd repo && git push origin main --force",
    "git push origin 'main' '--force'",
    # wrappers: the executable isn't the first word
    "command git push origin main --force",
    "env git push origin main --force",
    "env -i PATH=/usr/bin git push -f origin main",
    "sudo -u deploy git push origin +main",
    "timeout 30 git push origin main --force",
    "nice -n 5 git push --mirror origin",
    "exec git push origin :old",
    "xargs git push --force",
    "bash -c 'git push origin main --force'",
    'sh -c "cd repo && git push -f origin main"',
    # a wrapper bosun doesn't know, or a path to git: judged by the git it runs (fails closed)
    "unknownwrap git push --force origin main",
    "nohup git push --force origin main",
    "/usr/bin/git push --force origin main",
    "eval 'git push --force origin main'",
]
SAFE_PUSHES = [
    "git push origin main",
    "git push -u origin feature",
    "git push --tags",
    "git push origin HEAD:refs/heads/feature",
    "echo git push --force",
    "echo 'git push --force'",
    "printf 'git push --force\\n'",
    "grep -rn 'git push --force' docs",
    "git log --grep push",
]


def _software_engine(tmp_path: Path, mode: str) -> tuple[PermissionEngine, Settings]:
    from .conftest import builtin_packs

    deny = builtin_packs()["software"].spec.permissions.deny
    s = Settings(permissions={"deny": deny})
    engine = PermissionEngine(s, tmp_path, persist=False)
    engine.mode = mode  # type: ignore[assignment]
    return engine, s


@pytest.mark.parametrize("mode", ["default", "accept-edits", "bypass"])
@pytest.mark.parametrize("command", DESTRUCTIVE_PUSHES)
def test_a_destructive_push_is_refused_whatever_its_order_and_mode(
    tmp_path: Path, mode: str, command: str
) -> None:
    engine, s = _software_engine(tmp_path, mode)
    check = engine.evaluate(Bash(), BashInput(command=command), tool_ctx(tmp_path, s))
    assert check.decision is Decision.DENY, command


@pytest.mark.parametrize("command", SAFE_PUSHES)
def test_an_ordinary_push_is_not_refused(tmp_path: Path, command: str) -> None:
    engine, s = _software_engine(tmp_path, "bypass")
    check = engine.evaluate(Bash(), BashInput(command=command), tool_ctx(tmp_path, s))
    assert check.decision is Decision.ALLOW, command
