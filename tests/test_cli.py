"""The command line around the agent: piped input and redirected output."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest


def test_piped_stdin_is_read_without_select() -> None:
    from bosun.cli import _read_pipe_windows

    r, w = os.pipe()
    os.write(w, "diff --git ✓\n".encode())
    os.close(w)
    assert _read_pipe_windows(r, 1.0) == "diff --git ✓\n"
    os.close(r)
    r, w = os.pipe()
    try:  # a pipe nobody writes to: give up after the grace period instead of blocking forever
        assert _read_pipe_windows(r, 0.1) is None
    finally:
        os.close(w)
        os.close(r)


def test_abandoned_stdin_reader_does_not_abort_the_interpreter() -> None:
    import subprocess
    import sys

    code = "import sys\nfrom bosun.cli import _read_pipe_windows\nprint(_read_pipe_windows(sys.stdin.fileno(), 0.2))\n"
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:  # stdin stays open and silent while the child exits
        rc = proc.wait(timeout=30)
        err = proc.stderr.read().decode() if proc.stderr else ""
        assert rc == 0, err
        assert proc.stdout is not None and proc.stdout.read().strip() == b"None"
    finally:
        if proc.stdin is not None:
            proc.stdin.close()


def test_redirected_output_never_raises_on_unencodable_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from bosun.cli import _configure_stdio

    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="cp932")
    monkeypatch.setattr("sys.stdout", stream)
    _configure_stdio()
    print("日本 🙂")
    stream.flush()
    assert stream.encoding == "cp932"  # what PowerShell/cmd decode piped output with: left alone
    assert buf.getvalue().decode("cp932").startswith("日本 ?")


def test_settings_from_before_the_rename_move_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bosun.paths import migrate_legacy_home

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("BOSUN_HOME", raising=False)
    old = tmp_path / ".rein"
    old.mkdir()
    (old / "trusted.json").write_text("{}")
    note = migrate_legacy_home()
    assert note and "moved" in note
    assert (tmp_path / ".bosun" / "trusted.json").read_text() == "{}" and not old.exists()
    assert migrate_legacy_home() is None  # once
    old.mkdir()  # both exist: the new one wins, nothing is touched
    assert migrate_legacy_home() is None and old.is_dir()


def test_a_custom_home_is_never_moved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bosun.paths import migrate_legacy_home

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("BOSUN_HOME", str(tmp_path / "elsewhere"))
    (tmp_path / ".rein").mkdir()
    assert migrate_legacy_home() is None and (tmp_path / ".rein").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_bosuns_folder_is_private_to_you(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Transcripts, memory and the audit trail live there: with the usual umask (022) a new folder would be
    # readable by everyone on the machine.
    from bosun.paths import bosun_home

    old = os.umask(0o022)
    try:
        monkeypatch.setenv("BOSUN_HOME", str(tmp_path / "home"))
        assert bosun_home().stat().st_mode & 0o777 == 0o700
        (tmp_path / "home").chmod(0o755)  # one made by an earlier version is closed on the next start
        assert bosun_home().stat().st_mode & 0o777 == 0o700
    finally:
        os.umask(old)
