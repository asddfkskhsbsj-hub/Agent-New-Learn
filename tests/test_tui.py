"""End-to-end TUI test: the real `bosun` binary in a pseudo-terminal, rendered by a VT100 emulator."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

pexpect = pytest.importorskip("pexpect")
pyte = pytest.importorskip("pyte")

pytestmark = [pytest.mark.tui, pytest.mark.skipif(os.name == "nt", reason="needs a POSIX pty")]


class Terminal:
    def __init__(
        self, args: list[str], cwd: Path, env: dict[str, str], cols: int = 110, rows: int = 48
    ) -> None:
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.child = pexpect.spawn(args[0], args[1:], cwd=str(cwd), env=env, dimensions=(rows, cols))

    def pump(self, seconds: float = 0.2) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                self.stream.feed(self.child.read_nonblocking(65536, timeout=0.05))
            except pexpect.TIMEOUT:
                pass
            except pexpect.EOF:
                return

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display)

    def wait_for(self, needle: str, timeout: float = 15.0) -> str:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.pump(0.2)
            if needle in self.text():
                return self.text()
        raise AssertionError(f"{needle!r} never appeared on screen:\n{self.text()}")

    def send(self, keys: str) -> None:
        self.child.send(keys)


@pytest.fixture
def term(tmp_path: Path, bosun_home: Path):
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "notes.md").write_text("# Notes\n")
    script = tmp_path / "script.json"
    script.write_text(
        json.dumps(
            [
                {"text": "Let me look.", "tools": [{"name": "glob", "input": {"pattern": "*.md"}}]},
                {"text": "Found **1** file:\n\n- `notes.md`\n"},
                {
                    "tools": [
                        {
                            "name": "bash",
                            "input": {"command": "touch made-by-bosun.txt", "description": "Create a file"},
                        }
                    ]
                },
                {"text": "Created it."},
                {"text": " ".join(f"word{i}" for i in range(400)), "delay": 0.03},
                {"text": "Stopped as asked."},
            ]
        )
    )
    exe = shutil.which("bosun") or str(Path(sys.executable).parent / "bosun")
    env = {
        **os.environ,
        "BOSUN_HOME": str(bosun_home),
        "BOSUN_FAKE_SCRIPT": str(script),
        "BOSUN_FAKE_DELAY": "0.005",
        "TERM": "xterm-256color",
        "COLUMNS": "110",
        "LINES": "48",
    }
    t = Terminal([exe], proj, env)
    yield t, proj
    if t.child.isalive():
        t.child.terminate(force=True)


def test_interactive_session(term):
    t, proj = term
    t.wait_for("shift+tab modes")
    t.send("which files are here?\r")
    screen = t.wait_for("Found 1 file")
    assert "⏺ glob(*.md)" in screen and "⎿  Found 1 file" in screen
    assert "**" not in screen  # markdown is rendered, not echoed raw

    t.send("create a file\r")
    screen = t.wait_for("don't ask again")
    assert "Create a file" in screen and "touch made-by-bosun.txt" in screen
    t.send("1")  # approve once
    t.wait_for("Created it.")
    assert (proj / "made-by-bosun.txt").exists()

    t.send("write a lot\r")
    t.wait_for("esc to interrupt")
    t.pump(0.6)
    t.send("\x1b")  # Esc interrupts the streaming response
    t.wait_for("Interrupted")
    t.send("ok\r")
    t.wait_for("Stopped as asked.")

    t.send("/cost\r")
    t.wait_for("Session cost")
    t.send("/exit\r")
    t.child.expect(pexpect.EOF, timeout=20)
    t.stream.feed(t.child.before or b"")
    assert "saved" in t.text()
