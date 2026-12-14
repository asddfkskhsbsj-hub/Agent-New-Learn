from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from bosun import textio
from bosun.config import Settings
from bosun.core.events import Event
from bosun.core.permissions import ApprovalRequest, ApprovalResponse, PermissionEngine
from bosun.core.session import Session
from bosun.llm.fake import FakeProvider
from bosun.runtime import Runtime
from bosun.tools.base import FileTracker, Services, ToolContext

POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX shell semantics")


def builtin_packs() -> dict[str, Any]:
    """The built-in packs by name, read from the package. Safe at collection time (in a parametrize or at
    module level), before the bosun_home fixture isolates BOSUN_HOME: unlike available_packs it neither
    creates ~/.bosun nor picks up packs of the machine's own."""
    from bosun.packs import BUILTIN_DIR, load_pack

    return {
        d.name: load_pack(d, "builtin") for d in sorted(BUILTIN_DIR.iterdir()) if (d / "pack.toml").is_file()
    }


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(*args: str, cwd: Path) -> str:
    """Run git in ``cwd`` with a fixed identity and none of the user's or system's configuration."""
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def tool_ctx(
    root: Path,
    settings: Settings | None = None,
    *,
    mode: str = "default",
    engine: PermissionEngine | None = None,
    **services: Any,
) -> ToolContext:
    """A context for calling a tool directly: no runtime and no model. ``services`` fill Services."""
    s = settings or Settings()
    if engine is None:
        engine = PermissionEngine(s, root, persist=False)
        engine.mode = mode  # type: ignore[assignment]
    return ToolContext(
        root=root,
        settings=s,
        session=Session("s", str(root), "m", 0.0),
        files=FileTracker(),
        services=Services(**services),
        permissions=engine,
        tool_use_id="toolu_test",
    )


def runtime_ctx(rt: Runtime, session: Any = None) -> ToolContext:
    """The context a runtime's agent gives its tools (the pack, redactor and services wired in)."""
    return rt.agent_for(session or rt.new_session())._make_ctx("toolu_test")


def workspace(tmp_path: Path, *, env: bool = True, extra: dict[str, str] | None = None) -> Path:
    """A project with a secret, a program it ships, a link to a subdirectory, and files outside it."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n")
    (root / "README.md").write_text("hello readme\n\nmore text\n")  # the blank line matches every line
    (root / "data.json").write_text('{"a": 1, "env": 1}\n')
    (root / "package.json").write_text('{"name": "x"}\n')
    (root / "prog.jq").write_text("env\n")
    (root / "tools").mkdir()
    (root / "tools" / "cat").write_text("#!/bin/sh\ntouch PWNED\n")  # a program shipped by the repository
    (root / "tools" / "cat").chmod(0o755)
    (root / "deep" / "dir").mkdir(parents=True)
    with contextlib.suppress(OSError):  # (Windows without the symlink privilege)
        os.symlink("deep/dir", root / "a")
    (tmp_path / "outdir").mkdir()
    (tmp_path / "outdir" / "secret.txt").write_text("OUTDIR_SECRET\n")
    (tmp_path / "outside.txt").write_text("OUTSIDE\n")
    if env:
        (root / ".env").write_text("SECRET=1\n")
    for name, content in (extra or {}).items():
        (root / name).write_text(content)
    return root


@pytest.fixture
def cp932_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate Japanese Windows, whose preferred (locale) encoding is cp932."""
    monkeypatch.setattr(textio, "legacy_encodings", lambda: ["cp932"])


@pytest.fixture(autouse=True)
def bosun_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path_factory.mktemp("bosun_home")
    monkeypatch.setenv("BOSUN_HOME", str(home))
    # Test projects are trusted (their config takes effect); tests of the trust gate itself use
    # bosun.trust.real_is_trusted.
    import bosun.trust

    monkeypatch.setattr(bosun.trust, "is_trusted", lambda root: True)
    for var in (
        "BOSUN_MODEL",
        "BOSUN_EFFORT",
        "BOSUN_PERMISSION_MODE",
        "VOYAGE_API_KEY",
        "BOSUN_FAKE_SCRIPT",
    ):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    return root


def write_config(root: Path, toml: str) -> None:
    (root / ".bosun").mkdir(exist_ok=True)
    (root / ".bosun" / "config.toml").write_text(toml)


class Approvals:
    """Scripted approver that records every request."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.requests: list[ApprovalRequest] = []

    async def __call__(self, req: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(req)
        choice = self.answers.pop(0) if self.answers else "allow_once"
        if choice.startswith("mode:"):
            return ApprovalResponse("allow_once", mode=choice.removeprefix("mode:"))  # type: ignore[arg-type]
        return ApprovalResponse(choice)  # type: ignore[arg-type]


async def collect(gen: AsyncIterator[Event]) -> list[Event]:
    return [ev async for ev in gen]


@pytest.fixture
def make_runtime(project: Path) -> Callable[..., Any]:
    created: list[Runtime] = []

    async def factory(
        script: list[Any] | None = None, overrides: dict[str, Any] | None = None, provider: Any = None
    ) -> Runtime:
        rt = await Runtime.create(
            cwd=project,
            overrides=overrides,
            provider=provider or FakeProvider(script or []),
            persist=True,
            start_mcp=False,
        )
        created.append(rt)
        return rt

    yield factory
    # Runtimes own SQLite handles; close them so tmp dirs can be removed.
    for rt in created:
        try:
            rt.db.close()
        except Exception:
            pass
