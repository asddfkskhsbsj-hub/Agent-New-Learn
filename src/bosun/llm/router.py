"""Routes each request to the provider that serves its model.

The agent, sub-agents, compaction and background work all talk to one
:class:`ProviderRouter`; the model id in each request picks the backend
(see :func:`bosun.providers.route`), so ``/model gemini-3.8-flash`` mid-session,
a DeepSeek sub-agent or a cheap memory-extraction model all just work.
Backends are created lazily, so a missing key only matters for a provider
that is actually used.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx2

from bosun.config import Settings
from bosun.credentials import Credentials
from bosun.llm.anthropic_provider import AnthropicProvider
from bosun.llm.base import AuthError, ModelRequest, Provider, ProviderError, StreamEvent
from bosun.llm.openai_compat import OpenAICompatProvider
from bosun.providers import ProviderProfile, profiles, route

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class KeyStatus:
    profile: ProviderProfile
    env: str | None  # the variable that supplied the key
    source: str | None  # "environment" or a .env path
    value: str | None

    @property
    def ok(self) -> bool:
        return not self.profile.needs_key or self.value is not None


class ProviderRouter:
    def __init__(
        self,
        settings: Settings,
        credentials: Credentials | None = None,
        *,
        http_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.credentials = credentials or Credentials()
        self._transport = http_transport  # tests: a mock transport for the OpenAI-compatible backends
        self._profiles = profiles(settings)
        self.anthropic = AnthropicProvider(
            settings, credentials=self.credentials, profile=self._profiles["anthropic"]
        )
        self._backends: dict[str, Any] = {"anthropic": self.anthropic}
        # Called with each request's model before it is sent; raises to refuse it (bosun.residency).
        self.guard: Callable[[str], None] | None = None

    # The core asks the provider about Anthropic feature switches (compaction,
    # per-message effort); other providers never offer them (see models.py).
    @property
    def features(self) -> Any:
        return self.anthropic.features

    def key_status(self, model: str) -> KeyStatus:
        p = route(model, self.settings).provider
        found = self.credentials.first(p.key_envs) if p.key_envs else None
        if found is None:
            return KeyStatus(p, None, None, None)
        return KeyStatus(p, found[0], self.credentials.source(found[0]), found[1])

    def all_key_status(self) -> list[KeyStatus]:
        out = []
        for p in self._profiles.values():
            found = self.credentials.first(p.key_envs) if p.key_envs else None
            out.append(
                KeyStatus(
                    p,
                    *(found[0], self.credentials.source(found[0]), found[1]) if found else (None, None, None),
                )
            )
        return out

    def backend(self, model: str) -> tuple[Provider, str]:
        """(backend, model id to send) for ``model``."""
        if self.guard is not None:
            self.guard(model)
        r = route(model, self.settings)
        p = r.provider
        if p.name not in self._backends:
            if p.kind == "anthropic":
                self._backends[p.name] = AnthropicProvider(
                    self.settings, credentials=self.credentials, profile=p
                )
            else:
                found = self.credentials.first(p.key_envs) if p.key_envs else None
                self._backends[p.name] = OpenAICompatProvider(
                    p,
                    self.settings,
                    api_key=found[1] if found else None,
                    lookup=self.credentials.get,
                    transport=self._transport,
                )
        backend = self._backends[p.name]
        # Anthropic backends look models up by bare id; OpenAI-compatible ones keep the
        # full id (their catalog entries and overrides may be keyed by it) and strip it themselves.
        return backend, (r.model if p.kind == "anthropic" else model)

    def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        return self._stream(request)

    async def _stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        try:
            backend, model = self.backend(request.model)
            if model != request.model:
                request = dataclasses.replace(request, model=model)
            # aclosing: closing this generator must close the backend's HTTP stream right away.
            async with contextlib.aclosing(backend.stream(request)) as events:  # type: ignore[type-var]
                async for ev in events:
                    yield ev
        except AuthError as e:
            hint = self._other_keys_hint(request.model)
            if not hint:
                raise
            raise AuthError(f"{e} {hint}", status=e.status) from e

    def _other_keys_hint(self, model: str) -> str:
        current = route(model, self.settings).provider.name
        others = [
            s for s in self.all_key_status() if s.ok and s.profile.needs_key and s.profile.name != current
        ]
        if not others:
            return ""
        found = ", ".join(f"{s.profile.label} ({s.env})" for s in others)
        example = next((s.profile.default_model for s in others if s.profile.default_model), None)
        return f"Keys were found for: {found}." + (
            f" To use one, run `bosun -m {example}` or set BOSUN_MODEL={example} in .env." if example else ""
        )

    async def count_tokens(self, request: ModelRequest) -> int | None:
        try:
            backend, model = self.backend(request.model)
        except ProviderError as e:  # refused by the guard: an estimate will do, and nothing is sent
            log.info("not counting tokens: %s", e)
            return None
        return await backend.count_tokens(dataclasses.replace(request, model=model))

    async def model_info(self, model: str) -> dict[str, Any] | None:
        try:
            backend, api_model = self.backend(model)
        except ProviderError as e:
            log.info("not asking for model info: %s", e)
            return None
        info = getattr(backend, "model_info", None)
        return await info(api_model) if info is not None else None

    async def close(self) -> None:
        for name, b in self._backends.items():
            try:
                await b.close()
            except Exception:  # close the others regardless
                log.warning("closing the %s backend failed", name, exc_info=True)
