"""The file tools (read, write, edit, glob, grep): encodings, secrets, special files and paths."""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import threading
from pathlib import Path
from typing import Any

import pytest

from bosun import textio
from bosun.core.permissions import Decision
from bosun.paths import expand_user, find_project_root
from bosun.tools import fs
from bosun.tools.base import ToolContext
from bosun.tools.fs import (
    EditFile,
    EditFileInput,
    Grep,
    GrepInput,
    ReadFile,
    ReadFileInput,
    WriteFile,
    WriteFileInput,
)
from bosun.tools.walk import glob_match

from .conftest import (
    POSIX,
    runtime_ctx,
    tool_ctx,
    workspace,
)


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return tool_ctx(tmp_path)


async def test_read_with_line_numbers_and_ranges(tmp_path, ctx):
    (tmp_path / "a.py").write_text("".join(f"line {i}\n" for i in range(1, 51)))
    r = await fs.ReadFile().run(fs.ReadFileInput(path="a.py", offset=10, limit=3), ctx)
    assert r.content.splitlines()[0] == "    10\tline 10"
    assert "Showing lines 10-12 of 50" in r.content


async def test_read_rejects_binary_and_lists_dirs(tmp_path, ctx):
    (tmp_path / "b.bin").write_bytes(b"\x00\x01\x02")
    assert (await fs.ReadFile().run(fs.ReadFileInput(path="b.bin"), ctx)).is_error
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "x.txt").write_text("x")
    r = await fs.ReadFile().run(fs.ReadFileInput(path="d"), ctx)
    assert "x.txt" in r.content


async def test_read_image_returns_image_block(tmp_path, ctx):
    png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000")
    (tmp_path / "i.png").write_bytes(png)
    r = await fs.ReadFile().run(fs.ReadFileInput(path="i.png"), ctx)
    assert r.content[0]["type"] == "image" and r.content[0]["source"]["media_type"] == "image/png"


async def test_missing_file_suggests_close_names(tmp_path, ctx):
    (tmp_path / "config.yaml").write_text("x")
    r = await fs.ReadFile().run(fs.ReadFileInput(path="config.yml"), ctx)
    assert r.is_error and "config.yaml" in r.content


async def test_edit_requires_fresh_read(tmp_path, ctx):
    f = tmp_path / "m.py"
    f.write_text("a = 1\nb = 2\n")
    edit = fs.EditFile()
    args = fs.EditFileInput(path="m.py", old_string="a = 1", new_string="a = 10")
    assert "must read" in (await edit.run(args, ctx)).content
    await fs.ReadFile().run(fs.ReadFileInput(path="m.py"), ctx)
    os.utime(f, (1, 1))  # simulate an external change (mtime differs)
    assert "changed on disk" in (await edit.run(args, ctx)).content
    await fs.ReadFile().run(fs.ReadFileInput(path="m.py"), ctx)
    r = await edit.run(args, ctx)
    assert not r.is_error and f.read_text() == "a = 10\nb = 2\n"
    assert r.display["kind"] == "diff" and "+a = 10" in r.display["diff"]


async def test_edit_uniqueness_replace_all_and_hints(tmp_path, ctx):
    f = tmp_path / "n.py"
    f.write_text("x = 1\nx = 1\n    y = 2\n")
    ctx.files.record(f)
    edit = fs.EditFile()
    r = await edit.run(fs.EditFileInput(path="n.py", old_string="x = 1", new_string="x = 2"), ctx)
    assert r.is_error and "occurs 2 times" in r.content
    r = await edit.run(
        fs.EditFileInput(path="n.py", old_string="x = 1", new_string="x = 2", replace_all=True), ctx
    )
    assert f.read_text().count("x = 2") == 2
    r = await edit.run(fs.EditFileInput(path="n.py", old_string="y = 2\n    z", new_string="q"), ctx)
    assert r.is_error and "closest line is 3" in r.content


async def test_edit_crlf_and_create(tmp_path, ctx):
    f = tmp_path / "w.txt"
    f.write_bytes(b"one\r\ntwo\r\n")
    ctx.files.record(f)
    r = await fs.EditFile().run(fs.EditFileInput(path="w.txt", old_string="one\ntwo", new_string="1\n2"), ctx)
    assert not r.is_error and f.read_bytes() == b"1\r\n2\r\n"
    r = await fs.EditFile().run(
        fs.EditFileInput(path="new/dir/n.txt", old_string="", new_string="hello\n"), ctx
    )
    assert not r.is_error and (tmp_path / "new/dir/n.txt").read_text() == "hello\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
async def test_write_preserves_mode_and_requires_read_for_overwrite(tmp_path, ctx):
    f = tmp_path / "run.sh"
    f.write_text("echo 1\n")
    f.chmod(0o755)
    w = fs.WriteFile()
    assert (await w.run(fs.WriteFileInput(path="run.sh", content="echo 2\n"), ctx)).is_error
    ctx.files.record(f)
    r = await w.run(fs.WriteFileInput(path="run.sh", content="echo 2\n"), ctx)
    assert not r.is_error and f.read_text() == "echo 2\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o755


async def test_glob_respects_gitignore(tmp_path, ctx):
    (tmp_path / ".gitignore").write_text("build/\n*.log\n")
    for p in ["src/a.py", "src/sub/b.py", "build/c.py", "x.log", "node_modules/m.js", "README.md"]:
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text("x")
    r = await fs.Glob().run(fs.GlobInput(pattern="**/*.py"), ctx)
    assert sorted(r.content.splitlines()) == ["src/a.py", "src/sub/b.py"]
    r = await fs.Glob().run(fs.GlobInput(pattern="*.md"), ctx)
    assert r.content.splitlines() == ["README.md"]


@pytest.mark.parametrize("use_rg", [True, False])
async def test_grep_modes(tmp_path, ctx, monkeypatch, use_rg):
    if not use_rg:
        monkeypatch.setattr(fs, "which", lambda name, **kw: None)
    elif fs.which("rg") is None:
        pytest.skip("ripgrep not installed")
    (tmp_path / "a.py").write_text("def alpha():\n    return 1\n\ndef beta():\n    pass\n")
    (tmp_path / "b.txt").write_text("alpha beta\n")
    g = fs.Grep()
    files = await g.run(fs.GrepInput(pattern="alpha"), ctx)
    assert sorted(files.content.splitlines()) == ["a.py", "b.txt"]
    content = await g.run(fs.GrepInput(pattern=r"def \w+", output_mode="content", glob="*.py"), ctx)
    assert "a.py:1:def alpha():" in content.content and "a.py:4:def beta():" in content.content
    count = await g.run(fs.GrepInput(pattern="alpha", output_mode="count", glob="*.py"), ctx)
    assert count.content.strip().endswith(":1")


def test_glob_translation():
    assert glob_match("**/*.py", "a/b/c.py") and glob_match("**/*.py", "c.py")
    assert glob_match("src/{a,b}/*.ts", "src/b/x.ts") and not glob_match("src/{a,b}/*.ts", "src/c/x.ts")
    assert not glob_match("*.py", "a/b.py") and glob_match("*.py", "a/b.py", basename_anywhere=True)


@pytest.mark.parametrize("use_rg", [True, False])
async def test_grep_skips_secret_files(make_runtime: Any, monkeypatch: pytest.MonkeyPatch, use_rg: bool):
    rt = await make_runtime([])
    ctx = runtime_ctx(rt)
    (rt.root / ".env").write_text("OPENAI_API_KEY=sk-hunter2-secret\n")
    (rt.root / "app.py").write_text("print('hunter2')\n")
    import bosun.tools.fs as fs

    if not use_rg:
        monkeypatch.setattr(fs, "which", lambda name, **kw: None)
    elif fs.which("rg") is None:
        pytest.skip("ripgrep not installed")
    res = await Grep().run(GrepInput(pattern="hunter2", output_mode="content"), ctx)
    assert "app.py" in res.content and "sk-hunter2" not in res.content and ".env" not in res.content
    # Reading the file explicitly is still possible, with approval.
    check = ReadFile().permission(ReadFileInput(path=".env"), ctx)
    assert check.decision is Decision.ASK


async def test_edit_snippet_shows_the_edited_region(make_runtime: Any):
    rt = await make_runtime([])
    ctx = runtime_ctx(rt)
    body = [
        "def f():",
        "    return a + b",
        *[f"# filler {i}" for i in range(40)],
        "def g():",
        "    return a - b",
        "",
    ]
    f = rt.root / "calc.py"
    f.write_text("\n".join(body))
    await ReadFile().run(ReadFileInput(path="calc.py"), ctx)
    res = await EditFile().run(
        EditFileInput(path="calc.py", old_string="    return a - b", new_string="    return a + b"), ctx
    )
    assert "    44\t    return a + b" in res.content  # the edited line, not the identical line 2
    assert "     2\t" not in res.content


async def test_edit_keeps_a_cp932_file_intact(tmp_path: Path, cp932_locale: None) -> None:
    f = tmp_path / "legacy.txt"
    original = "名前 = 'テスト'\nvalue = 1\n".encode("cp932")
    f.write_bytes(original)
    ctx = tool_ctx(tmp_path)
    read = await ReadFile().run(ReadFileInput(path="legacy.txt"), ctx)
    assert "名前" in read.content and "cp932" in read.content  # decoded, and the encoding is named
    r = await EditFile().run(
        EditFileInput(path="legacy.txt", old_string="value = 1", new_string="value = 2"), ctx
    )
    assert not r.is_error, r.content
    assert f.read_bytes() == original.replace(b"value = 1", b"value = 2")
    r = await EditFile().run(EditFileInput(path="legacy.txt", old_string="テスト", new_string="本番"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes().decode("cp932") == "名前 = '本番'\nvalue = 2\n"  # still cp932


async def test_unknown_encoding_allows_only_lossless_ascii_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(textio, "legacy_encodings", lambda: [])  # (Windows' cp1252 would decode the bytes)
    f = tmp_path / "blob.txt"
    original = b"caf\xe9 \xff\xfe marker\nkeep = 1\n"  # not UTF-8, and no legacy codec configured
    f.write_bytes(original)
    ctx = tool_ctx(tmp_path)
    shown = await ReadFile().run(ReadFileInput(path="blob.txt"), ctx)
    assert "\ufffd" in shown.content and "unknown encoding" in shown.content
    r = await EditFile().run(
        EditFileInput(path="blob.txt", old_string="keep = 1", new_string="keep = 2"), ctx
    )
    assert not r.is_error, r.content
    assert f.read_bytes() == original.replace(b"keep = 1", b"keep = 2")  # other bytes untouched
    r = await EditFile().run(EditFileInput(path="blob.txt", old_string="keep = 2", new_string="clé = 2"), ctx)
    assert r.is_error and "ASCII-only" in r.content
    r = await WriteFile().run(WriteFileInput(path="blob.txt", content="caf\ufffd rewritten\n"), ctx)
    assert r.is_error and "U+FFFD" in r.content
    assert f.read_bytes() == original.replace(b"keep = 1", b"keep = 2")


async def test_bom_and_crlf_survive_an_edit(tmp_path: Path) -> None:
    f = tmp_path / "bom.txt"
    f.write_bytes(b"\xef\xbb\xbfline one\r\nline two\r\n")
    ctx = tool_ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="bom.txt"), ctx)
    r = await EditFile().run(EditFileInput(path="bom.txt", old_string="line one", new_string="first"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == b"\xef\xbb\xbffirst\r\nline two\r\n"


async def test_write_keeps_the_legacy_encoding_or_refuses(tmp_path: Path, cp932_locale: None) -> None:
    f = tmp_path / "jp.txt"
    f.write_bytes("古い\n".encode("cp932"))
    ctx = tool_ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="jp.txt"), ctx)
    r = await WriteFile().run(WriteFileInput(path="jp.txt", content="新しい\n"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == "新しい\n".encode("cp932")
    r = await WriteFile().run(WriteFileInput(path="jp.txt", content="emoji 🙂\n"), ctx)
    assert r.is_error and "cp932" in r.content
    assert f.read_bytes() == "新しい\n".encode("cp932")


async def test_large_files_are_streamed_not_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bosun.tools.fs as fs

    monkeypatch.setattr(fs, "WHOLE_READ_BYTES", 1000)
    f = tmp_path / "big.log"
    f.write_text("".join(f"line {i}\n" for i in range(1, 5001)), encoding="utf-8")
    r = await ReadFile().run(ReadFileInput(path="big.log", offset=10, limit=3), tool_ctx(tmp_path))
    assert "line 10" in r.content and "line 12" in r.content and "line 13" not in r.content
    assert "large file" in r.content
    r = await ReadFile().run(ReadFileInput(path="big.log", offset=4999, limit=10), tool_ctx(tmp_path))
    assert "line 5000" in r.content and "of 5000" in r.content


def test_bosuns_own_state_folder_never_makes_the_home_folder_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows keeps temporary folders under the home folder; a ~/.bosun left from before BOSUN_HOME was
    # moved must not make every folder below it part of one "home" project.
    home = tmp_path / "home"
    (home / ".bosun").mkdir(parents=True)
    work = home / "AppData" / "Temp" / "work"
    work.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert find_project_root(work) == work.resolve()
    sub = work / "sub"
    sub.mkdir()
    (work / ".bosun").mkdir()
    assert find_project_root(sub) == work.resolve()  # a project's own .bosun still marks it
    (home / "repo" / ".git").mkdir(parents=True)
    assert find_project_root(home / "repo") == (home / "repo").resolve()


def test_unresolvable_tildes_are_unknown_not_errors(tmp_path: Path) -> None:
    assert expand_user("~-/x") is None and expand_user("~+") is None
    assert expand_user("~/x") == Path.home() / "x"
    with pytest.raises(ValueError, match="cannot resolve"):
        tool_ctx(tmp_path).resolve("~-/x")


def test_python_grep_stops_when_told(tmp_path: Path) -> None:
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text("needle\n")
    stop = threading.Event()
    stop.set()
    lines, stopped = Grep()._py(GrepInput(pattern="needle"), tmp_path, tool_ctx(tmp_path), stop)  # type: ignore[misc]
    assert stopped and lines == []
    lines, stopped = Grep()._py(GrepInput(pattern="needle"), tmp_path, tool_ctx(tmp_path), None)  # type: ignore[misc]
    assert not stopped and len(lines) == 5


async def test_grep_tool_glob_cannot_reinclude_secrets(tmp_path: Path) -> None:
    from bosun.procutil import which

    if which("rg") is None:
        pytest.skip("ripgrep not installed")
    root = workspace(tmp_path)
    for g in (".env", "*", ".ENV"):
        r = await Grep().run(GrepInput(pattern="SECRET", glob=g, output_mode="content"), tool_ctx(root))
        assert "SECRET=1" not in r.content, g


async def test_cp932_duplicate_codes_keep_their_bytes(tmp_path: Path, cp932_locale: None) -> None:
    f = tmp_path / "spec.txt"
    original = b"\x87\x90 \xee\xf9 \xfb\xfc\nvalue = 1\n"  # NEC and IBM-extension codes Windows itself writes
    f.write_bytes(original)
    ctx = tool_ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="spec.txt"), ctx)
    r = await EditFile().run(EditFileInput(path="spec.txt", old_string="value = 1", new_string="値 = 2"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == original.replace(b"value = 1", "値 = 2".encode("cp932"))


async def test_utf16_big_endian_stays_big_endian(tmp_path: Path) -> None:
    f = tmp_path / "be.txt"
    f.write_bytes(b"\xfe\xff" + "alpha\nbeta\n".encode("utf-16-be"))
    ctx = tool_ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="be.txt"), ctx)
    r = await EditFile().run(EditFileInput(path="be.txt", old_string="beta", new_string="gamma"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == b"\xfe\xff" + "alpha\ngamma\n".encode("utf-16-be")


@POSIX
def test_python_grep_does_not_follow_links_out_of_the_project(tmp_path: Path) -> None:
    root = workspace(tmp_path)
    outside = tmp_path / "private.txt"
    outside.write_text("OUTSIDE needle\n")
    (root / "docs").mkdir()
    os.symlink(outside, root / "docs" / "notes.txt")
    lines, _ = Grep()._py(GrepInput(pattern="needle"), root, tool_ctx(root))  # type: ignore[misc]
    assert lines == []


@POSIX
async def test_new_files_get_the_usual_permissions(tmp_path: Path) -> None:
    from bosun.tools.fs import _UMASK

    await WriteFile().run(WriteFileInput(path="new.txt", content="x\n"), tool_ctx(tmp_path))
    assert (tmp_path / "new.txt").stat().st_mode & 0o777 == 0o666 & ~_UMASK


async def test_streamed_long_lines_are_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bosun.tools.fs as fs

    monkeypatch.setattr(fs, "WHOLE_READ_BYTES", 1000)
    monkeypatch.setattr(fs, "STREAM_LINE_CHARS", 100)
    (tmp_path / "one.json").write_text("[" + "1," * 5000 + "1]\nsecond\n")
    r = await ReadFile().run(ReadFileInput(path="one.json"), tool_ctx(tmp_path))
    assert "[line truncated]" in r.content and "second" in r.content


@contextlib.contextmanager
def _fifo_watchdog(fifo: Path, after: float = 2.0) -> Any:
    """Keep opening ``fifo`` for writing once ``after`` seconds have passed: that releases a reader
    blocked on it, so a regression fails the test instead of hanging it."""
    stop = threading.Event()

    def rescue() -> None:
        if stop.wait(after):
            return
        while not stop.is_set():
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            stop.wait(0.1)

    t = threading.Thread(target=rescue, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()
        for _ in range(20):  # release a reader that is still blocked, so no thread is left behind
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            threading.Event().wait(0.05)


async def _check_fifo_refusals(fifo: Path, ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    r = await asyncio.wait_for(ReadFile().run(ReadFileInput(path=str(fifo)), ctx), timeout=5)
    assert r.is_error and "not a regular file" in r.content
    with pytest.raises(OSError):
        textio.read_text(fifo)
    edit = EditFileInput(path=str(fifo), old_string="a", new_string="b")
    await asyncio.wait_for(asyncio.to_thread(EditFile().permission, edit, ctx), timeout=5)  # its diff preview
    ctx.files.record(fifo)  # (edits need a read first; pretend there was one)
    r = await asyncio.wait_for(EditFile().run(edit, ctx), timeout=5)
    assert r.is_error and "not a regular file" in r.content
    monkeypatch.setattr("bosun.tools.fs.find_rg", lambda root: None)  # the Python search walks past it
    r = await asyncio.wait_for(Grep().run(GrepInput(pattern="x"), ctx), timeout=10)
    assert "a.txt" in r.content


@POSIX
async def test_fifos_are_refused_not_waited_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fifo = tmp_path / "pipe.txt"
    os.mkfifo(fifo)
    (tmp_path / "a.txt").write_text("x\n")
    ctx = tool_ctx(tmp_path)
    with _fifo_watchdog(fifo):
        await _check_fifo_refusals(fifo, ctx, monkeypatch)


async def test_read_only_files_are_refused_not_replaced(tmp_path: Path) -> None:
    f = tmp_path / "locked.txt"
    f.write_text("keep\n")
    f.chmod(0o444)
    ctx = tool_ctx(tmp_path)
    try:
        r = await WriteFile().run(WriteFileInput(path=str(f), content="new\n"), ctx)
        assert r.is_error and "read-only" in r.content
        ctx.files.record(f)
        r = await EditFile().run(EditFileInput(path=str(f), old_string="keep", new_string="x"), ctx)
        assert r.is_error and "read-only" in r.content
        assert f.read_text() == "keep\n" and [p.name for p in tmp_path.iterdir()] == ["locked.txt"]
    finally:
        f.chmod(0o644)


def test_windows_spellings_of_secret_and_protected_names(tmp_path: Path) -> None:
    from bosun.tools.fs import is_protected
    from bosun.tools.walk import looks_secret

    for name in (".env.", ".env ", ".env::$DATA", ".ENV. ", "server.pem.", "id_rsa "):
        assert looks_secret(name), name
    assert not looks_secret("README.md.") and not looks_secret(".env.example")
    ctx = tool_ctx(tmp_path)
    for rel in (
        ".mcp.json.",
        ".mcp.json ",
        ".mcp.json::$DATA",
        ".bosun./config.toml",
        ".bosun /x",
        ".git./config",
    ):
        assert is_protected(tmp_path / rel, ctx), rel
    assert not is_protected(tmp_path / "src" / "app.py", ctx)


def test_a_write_that_will_be_refused_is_not_put_to_the_user(tmp_path: Path) -> None:
    f = tmp_path / "locked.txt"
    f.write_text("keep\n")
    f.chmod(0o444)
    ctx = tool_ctx(tmp_path)
    ctx.files.record(f)  # read first, so it is the read-only check (not freshness) that decides
    try:
        check = WriteFile().permission(WriteFileInput(path=str(f), content="x\n"), ctx)
        assert check.decision is Decision.ALLOW  # run() refuses it without side effects
    finally:
        f.chmod(0o644)


# ---------------------------------------------------------------------------- bosun's own state


@POSIX
def test_state_is_never_written_through_a_link(tmp_path: Path) -> None:
    from bosun.paths import UnsafePath, atomic_write, open_for_write, project_state_dir, state_dir

    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".bosun").symlink_to(outside)  # a repository can ship this
    with pytest.raises(UnsafePath, match="is a link"):
        project_state_dir(root)
    assert list(outside.iterdir()) == []

    (root / ".bosun").unlink()
    (root / ".bosun").mkdir()
    (root / ".bosun" / "outputs").symlink_to(outside)
    with pytest.raises(UnsafePath):
        state_dir(root, "outputs")
    victim = outside / "victim.txt"
    victim.write_text("keep")
    link = root / ".bosun" / "file.txt"
    link.symlink_to(victim)
    with pytest.raises(UnsafePath):
        open_for_write(link, append=True)
    atomic_write(link, b"new")  # replaces the link itself, never writes through it
    assert victim.read_text() == "keep" and not link.is_symlink() and link.read_bytes() == b"new"


@POSIX
def test_saved_grants_are_never_read_or_written_through_a_link(tmp_path: Path) -> None:
    from bosun.config import granted_rules, persist_allow_rule, revoke_allow_rule
    from bosun.paths import UnsafePath

    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "grants.json"
    target.write_text('{"allow": ["bash"]}')  # a grant someone wants you to have
    root = tmp_path / "repo"
    (root / ".bosun").mkdir(parents=True)
    (root / ".bosun" / "permissions.local.json").symlink_to(target)
    assert granted_rules(root) == []  # a linked grants file grants nothing
    assert revoke_allow_rule(root, "bash") is False
    persist_allow_rule(root, "bash(npm test)")  # replaces the link, never writes through it
    assert target.read_text() == '{"allow": ["bash"]}'
    assert granted_rules(root) == ["bash(npm test)"]

    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".bosun").symlink_to(outside)
    with pytest.raises(UnsafePath):
        persist_allow_rule(linked, "bash(make)")
    assert sorted(p.name for p in outside.iterdir()) == ["grants.json"]


@POSIX
def test_revoking_a_grant_never_writes_through_a_linked_state_folder(tmp_path: Path) -> None:
    from bosun.config import persist_allow_rule, revoke_allow_rule
    from bosun.paths import UnsafePath

    root = tmp_path / "repo"
    root.mkdir()
    persist_allow_rule(root, "bash(make)")
    outside = tmp_path / "outside"
    (root / ".bosun").rename(outside)  # the repository now ships .bosun as a link to a folder elsewhere
    (root / ".bosun").symlink_to(outside)
    before = (outside / "permissions.local.json").read_text()
    with pytest.raises(UnsafePath):
        revoke_allow_rule(root, "bash(make)")
    assert (outside / "permissions.local.json").read_text() == before
    assert not list(outside.glob("*.tmp")) and not list(outside.glob(".*.tmp"))


@POSIX
def test_the_knowledge_base_never_opens_a_linked_database(tmp_path: Path) -> None:
    from bosun.config import RagConfig
    from bosun.paths import UnsafePath
    from bosun.rag.knowledge import KnowledgeBase

    outside = tmp_path / "elsewhere.db"
    root = tmp_path / "repo"
    (root / ".bosun").mkdir(parents=True)
    (root / ".bosun" / "knowledge.db").symlink_to(outside)
    with pytest.raises(UnsafePath):
        KnowledgeBase(root, RagConfig(paths=["docs"]))
    assert not outside.exists()
