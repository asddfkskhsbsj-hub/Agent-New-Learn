"""The command line around the agent: piped input and redirected output."""

from __future__ import annotations

import io
import os

import pytest


def test_piped_stdin_is_read_without_select() -> None:
    from rein.cli import _read_pipe_windows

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

    code = "import sys\nfrom rein.cli import _read_pipe_windows\nprint(_read_pipe_windows(sys.stdin.fileno(), 0.2))\n"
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
    from rein.cli import _configure_stdio

    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="cp932")
    monkeypatch.setattr("sys.stdout", stream)
    _configure_stdio()
    print("日本 🙂")
    stream.flush()
    assert stream.encoding == "cp932"  # what PowerShell/cmd decode piped output with: left alone
    assert buf.getvalue().decode("cp932").startswith("日本 ?")
