from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from rein.core.events import Event
from rein.core.permissions import ApprovalRequest, ApprovalResponse
from rein.llm.fake import FakeProvider
from rein.runtime import Runtime


@pytest.fixture(autouse=True)
def rein_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path_factory.mktemp("rein_home")
    monkeypatch.setenv("REIN_HOME", str(home))
    # Test projects are trusted (their config takes effect); tests of the trust gate itself use
    # rein.trust.real_is_trusted.
    import rein.trust

    monkeypatch.setattr(rein.trust, "is_trusted", lambda root: True)
    for var in ("REIN_MODEL", "REIN_EFFORT", "REIN_PERMISSION_MODE", "VOYAGE_API_KEY", "REIN_FAKE_SCRIPT"):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    return root


def write_config(root: Path, toml: str) -> None:
    (root / ".rein").mkdir(exist_ok=True)
    (root / ".rein" / "config.toml").write_text(toml)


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
