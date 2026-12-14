"""@-mentions in prompts and templates: what they may attach."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from bosun.config import Settings
from bosun.tools.base import FileTracker


def test_project_template_mentions_attach_only_readable_project_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bosun.ui.app import BosunApp

    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("PRIVATE KEY\n")
    (home / "notes.md").write_text("home notes\n")
    proj = home / "proj"
    proj.mkdir()
    (proj / "README.md").write_text("project readme\n")
    (proj / ".env").write_text("SECRET=1\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # what Path.home() reads on Windows
    fake: Any = types.SimpleNamespace(
        rt=types.SimpleNamespace(root=proj, settings=Settings(), attachment_redactor=None),
        agent=types.SimpleNamespace(shared={"cwd": proj}, files=FileTracker()),
        console=types.SimpleNamespace(print=lambda *a, **k: None),
    )
    text = "see @../.ssh/id_rsa @.env @README.md @~/notes.md"
    checked = json.dumps(BosunApp.expand_mentions(fake, text, checked=True))
    assert "PRIVATE KEY" not in checked and "SECRET" not in checked and "home notes" not in checked
    assert "project readme" in checked
    typed = json.dumps(BosunApp.expand_mentions(fake, text))  # the user's own words: attached as typed
    assert "PRIVATE KEY" in typed and "home notes" in typed  # (and ~ is expanded before joining)


def test_quoted_mentions_attach_paths_with_spaces(project: Path) -> None:
    from bosun.config import Settings
    from bosun.mentions import expand_mentions

    (project / "My Notes.md").write_text("hello\n")
    blocks, notes = expand_mentions(
        'read @"My Notes.md" please', root=project, cwd=project, settings=Settings(), files=FileTracker()
    )
    assert "hello" in blocks[0]["text"] and notes[0].level != "warn"
