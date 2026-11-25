import os
import stat
from pathlib import Path

import pytest

from rein.config import Settings
from rein.core.permissions import PermissionEngine
from rein.core.session import Session
from rein.tools import fs
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.walk import glob_match


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    s = Settings()
    return ToolContext(
        root=tmp_path,
        settings=s,
        session=Session("s", str(tmp_path), "m", 0.0),
        files=FileTracker(),
        services=Services(),
        permissions=PermissionEngine(s, tmp_path, persist=False),
    )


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
