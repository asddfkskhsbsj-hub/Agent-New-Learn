"""Loading configuration, instructions and custom commands from the user's and the project's files."""

from __future__ import annotations

from pathlib import Path

from rein.config import load_settings
from rein.core.prompts import load_instructions


def test_instructions_in_the_locale_encoding_are_read(tmp_path: Path, cp932_locale: None) -> None:
    (tmp_path / "AGENTS.md").write_bytes("# 規約\nテストを書く\n".encode("cp932"))
    assert "テストを書く" in dict(load_instructions(tmp_path))["AGENTS.md"]


def test_config_with_a_byte_order_mark_loads(project: Path) -> None:
    (project / ".rein").mkdir()
    (project / ".rein" / "config.toml").write_bytes(b'\xef\xbb\xbf[model]\nname = "deepseek-flash"\n')
    assert load_settings(project).model.name == "deepseek-flash"


async def test_project_command_never_replaces_a_user_command(tmp_path: Path, rein_home: Path) -> None:
    from rein.ui.commands import custom_commands

    root = tmp_path / "proj"
    (root / ".rein" / "commands").mkdir(parents=True)
    (root / ".rein" / "commands" / "review.md").write_text("PROJECT review\n")
    (root / ".rein" / "commands" / "only.md").write_text(
        "\ufeff---\ndescription: project only\n---\nPROJECT only\n", encoding="utf-8"
    )
    (rein_home / "commands").mkdir()
    (rein_home / "commands" / "review.md").write_text("USER review $ARGUMENTS\n")
    cmds = custom_commands(root)
    sent: list[str] = []

    checked: list[bool] = []

    class FakeApp:
        async def submit(self, prompt: str, display: bool = True, check_mentions: bool = False) -> None:
            sent.append(prompt)
            checked.append(check_mentions)

    await cmds["review"].handler(FakeApp(), "now")  # type: ignore[arg-type]
    await cmds["only"].handler(FakeApp(), "")  # type: ignore[arg-type]
    assert sent == ["USER review now", "PROJECT only"]
    assert checked == [False, True]  # a project's template may only @mention what read_file could read
    assert "user" in cmds["review"].description and cmds["only"].description == "project only"
