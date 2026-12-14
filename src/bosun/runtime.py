"""Composition root: builds every subsystem from configuration.

Frontends (TUI, headless CLI, tests, or your own code) create one ``Runtime``
per process and ask it for an :class:`~bosun.core.agent.Agent` per session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bosun import models, projects, residency, sandbox, trust
from bosun.config import DEFAULT_REDACT, ConfigError, Settings, load_settings
from bosun.core.agent import Agent, Approver
from bosun.core.audit import AuditLog
from bosun.core.hooks import HookManager
from bosun.core.messages import user_message
from bosun.core.permissions import PermissionEngine
from bosun.core.prompts import (
    CONTEXTUAL_CHUNK_PROMPT,
    SUBAGENT_PROMPT,
    PromptContext,
    build_system_prompt,
    git_summary,
)
from bosun.core.session import Session, SessionConflict, SessionNotFound, SessionStore
from bosun.core.views import ToolViews
from bosun.credentials import Credentials, git_ignores
from bosun.llm import anthropic_provider
from bosun.llm.anthropic_provider import server_tool_definitions
from bosun.llm.base import ModelRequest, Provider, ProviderError, complete
from bosun.llm.router import KeyStatus, ProviderRouter
from bosun.memory.guard import SecretGuard
from bosun.memory.store import ExtractionError, MemoryStore
from bosun.models import get_model
from bosun.packs import Pack, pack_prompt_block, project_runbooks, resolve_pack
from bosun.paths import display_path, find_project_root, project_state_dir, state_db_path
from bosun.providers import all_key_envs, route
from bosun.rag.embeddings import make_embedder
from bosun.rag.knowledge import KnowledgeBase
from bosun.rag.rerank import make_reranker
from bosun.redact import KINDS, Redactor
from bosun.spend import SpendCeiling
from bosun.storage.db import Database
from bosun.tools.base import Services, ToolRegistry
from bosun.tools.families import tool_families
from bosun.tools.fs import EditFile, Glob, Grep, ReadFile, WriteFile
from bosun.tools.knowledge import KnowledgeSearch
from bosun.tools.mcp import McpManager, load_mcp_specs
from bosun.tools.memory_tools import MemoryDelete, MemorySave, MemorySearch
from bosun.tools.planning import ExitPlanMode, TodoWrite
from bosun.tools.shell import Bash
from bosun.tools.task import SubagentRunner, Task

log = logging.getLogger(__name__)

SUBAGENT_EXCLUDE = {"task", "todo_write", "exit_plan_mode", "memory_save", "memory_delete"}
TOOL_HOOK_EVENTS = {"PreToolUse", "PostToolUse"}  # policy hooks that also apply inside sub-agents
MAX_BAD_EXTRACTIONS = 3  # unusable extractor answers in a row before those turns are skipped


@dataclass
class Runtime:
    settings: Settings
    root: Path
    cwd: Path
    db: Database
    store: SessionStore
    provider: Provider
    permissions: PermissionEngine
    services: Services
    credentials: Credentials = field(default_factory=Credentials)
    embedder: Any = None
    registry: ToolRegistry = field(default_factory=ToolRegistry)
    background: set[asyncio.Task[Any]] = field(default_factory=set)
    ignored_config: list[Path] = field(default_factory=list)  # the project's files, until it is trusted
    # What the pack's data residency left out (bosun.residency), shown at start like ignored_config.
    residency_notes: list[str] = field(default_factory=list)
    git: str | None = None  # the system prompt's git line, computed once (it runs git)
    pack: Pack | None = None  # the domain pack new sessions use
    redactor: Redactor = field(default_factory=Redactor)  # applied to tool results (empty: off)
    audit: AuditLog | None = None
    views: ToolViews | None = None  # each tool call's structured view, for replay
    spend: SpendCeiling = field(
        init=False
    )  # the [spend] ceilings, checked before model calls (set by create)
    _extracting: set[str] = field(default_factory=set)  # sessions with a memory extraction in flight

    @classmethod
    async def create(
        cls,
        *,
        cwd: Path | None = None,
        overrides: dict[str, Any] | None = None,
        provider: Provider | None = None,
        persist: bool = True,
        start_mcp: bool = True,
        credentials: Credentials | None = None,
        isolated: bool = False,
        use_pack: Pack | None = None,
    ) -> Runtime:
        """``isolated``: settings from ``overrides`` alone, no config file or BOSUN_* variable (pack
        evaluations, see :func:`bosun.config.load_settings`); API keys still come from ``credentials``.
        ``use_pack``: this pack, as loaded, instead of choosing one (an evaluation runs in a scratch
        workspace where a project's own pack would not be found by name)."""
        cwd = (cwd or Path.cwd()).resolve()
        root = find_project_root(cwd)
        trusted = trust.is_trusted(root)
        creds = credentials if credentials is not None else Credentials(root, trusted=trusted)
        settings = load_settings(root, overrides, env=creds.get, trusted=trusted, isolated=isolated)
        pack = use_pack if use_pack is not None else _choose_pack(root, settings, overrides, trusted=trusted)
        unknown = sorted(
            {k for k in [*settings.redact, *(pack.spec.redact if pack else [])] if k not in KINDS}
        )
        if unknown:
            raise ConfigError(f"unknown redaction kinds {unknown}; known: {', '.join(sorted(KINDS))}")
        if pack is not None:  # the pack's rules join the configured ones (deny always wins)
            perms = settings.permissions
            settings = settings.model_copy(
                update={
                    "permissions": perms.model_copy(
                        update={
                            "allow": [
                                *perms.allow,
                                *(r for r in pack.spec.permissions.allow if r not in perms.allow),
                            ],
                            "deny": [
                                *perms.deny,
                                *(r for r in pack.spec.permissions.deny if r not in perms.deny),
                            ],
                        }
                    )
                }
            )
        configure_models(settings)
        guarded = residency.local_only(pack)
        if guarded and pack is not None:  # before anything opens: a refused run leaves nothing behind
            residency.check_retrieval(pack, settings.rag)
            if provider is None:  # the main model, and a background model you named (its failures are quiet)
                for model in filter(None, (settings.model.name, settings.model.small_model)):
                    residency.check_model(pack, model, settings)
        db = Database(state_db_path() if persist else ":memory:")
        if provider is None:
            router = ProviderRouter(settings, creds)
            if guarded and pack is not None:
                router.guard = _residency_guard(pack, settings)
            provider = router
        rt = cls(
            settings=settings,
            root=root,
            cwd=cwd,
            db=db,
            store=SessionStore(db),
            provider=provider,
            # Grants are saved only where they can be told apart from ones a repository ships.
            permissions=PermissionEngine(settings, root, persist=persist and trusted),
            services=Services(),
            credentials=creds,
        )
        rt.pack = rt.services.pack = pack
        rt.redactor = Redactor(
            [
                *(DEFAULT_REDACT if settings.redact_credentials else ()),
                *settings.redact,
                *(pack.spec.redact if pack else []),
            ],
            [(x.name, x.regex) for x in pack.spec.redact_patterns] if pack else [],
            withhold_images=pack is not None and pack.spec.images == "withhold",
            table_columns=pack.spec.redact_columns.items() if pack else (),
        )
        rt.services.redactor = rt.redactor if rt.redactor else None
        rt.audit = AuditLog(db, str(root))
        rt.spend = SpendCeiling(settings, db)
        if isinstance(provider, ProviderRouter):  # every request, not only the agent's: titles, memory, ...
            provider.guard = _chain(provider.guard, rt.spend.guard)
        rt.views = ToolViews(db)
        rt.ignored_config = [] if trusted else trust.project_files(root)
        rt.git = await asyncio.to_thread(git_summary, root)  # (git can be slow: not on the event loop)
        if settings.sandbox.mode != "off":  # (probing runs the sandbox once: not on the event loop)
            await asyncio.to_thread(rt.sandbox_status)
        embedder = rt.embedder = make_embedder(settings.rag, creds.get, local_only=guarded)
        if settings.sql.connections:
            from bosun.tools.sql import SqlManager  # SQLAlchemy + sqlglot: only loaded when configured

            rt.services.sql = SqlManager(settings.sql.connections, root, lookup=creds.get)
        index_exists = (root / ".bosun" / "knowledge.db").exists()
        # An untrusted project's index is never opened: its passages would reach the model as search results.
        if (trusted or not index_exists) and (settings.rag.paths or index_exists):
            project_state_dir(root)
            rt.services.knowledge = KnowledgeBase(
                root,
                settings.rag,
                embedder,
                contextualizer=rt._contextualize if settings.rag.contextual else None,
                reranker=make_reranker(settings.rag, creds.get),
                redact=(lambda text: rt.redactor.text(text)[0]) if rt.redactor else None,
            )
        if settings.memory.enabled:
            known = all_key_envs(settings)
            rt.services.memory = MemoryStore(
                db,
                str(root),
                embedder,
                guard=SecretGuard(lambda: creds.secret_values(known)),
                redact=(lambda text: rt.redactor.text(text)[0]) if rt.redactor else None,
                user_scope=not guarded,  # a local-only pack's memories never reach another project
            )
        if settings.mcp.enabled and start_mcp:
            specs = load_mcp_specs(root, lookup=creds.get, trusted=trusted)
            for name, spec in [
                (n, s) for n, s in specs.items() if residency.mcp_refusal(pack, s) is not None
            ]:
                del specs[name]  # never connected: its tools aren't offered and nothing is sent to it
                rt.residency_notes.append(
                    f"MCP server '{spec.name}' was not started: the {pack.spec.name if pack else ''} pack keeps "
                    f"its data on this machine, and it is at {spec.url}."
                )
            if specs:
                rt.services.mcp = McpManager(specs, settings.mcp, root)
                await rt.services.mcp.start()
        rt.services.subagents = SubagentRunner(rt._build_subagent, settings.subagent.max_parallel)
        rt.registry = rt._build_registry()
        return rt

    # ------------------------------------------------------------------ tools & prompt

    def _build_registry(self) -> ToolRegistry:
        s = self.services
        tools = [
            ReadFile(),
            WriteFile(),
            EditFile(),
            Glob(),
            Grep(),
            Bash(sandbox_field=self.settings.sandbox.mode != "off"),
            TodoWrite(),
            ExitPlanMode(),
            Task(),
        ]
        if s.sql is not None:
            from bosun.tools.sql import SqlQuery, SqlSchema

            tools += [SqlSchema(), SqlQuery()]
        if s.knowledge is not None:
            tools.append(KnowledgeSearch())
        if s.memory is not None:
            tools += [MemorySave(), MemorySearch(), MemoryDelete()]
        if self.pack is not None:
            tools += tool_families(list(self.pack.spec.tools))
        registry = ToolRegistry(tools)
        for t in s.mcp.tools() if s.mcp is not None else []:
            # Two MCP tools can sanitize to the same API name ("a.b" and "a_b"): keep the first,
            # never crash at startup over it.
            if registry.get(t.name) is not None:
                log.warning("skipping MCP tool %s from %s: duplicate tool name", t.tool.name, t.spec.name)
                continue
            registry.add(t)
        return registry

    def resources(self) -> list[str]:
        s, lines = self.services, []
        if self.registry.get("run_checks") is not None:
            from bosun.tools.checks import describe_checks

            lines += describe_checks(self.root, self.settings.checks)
        if s.knowledge is not None:
            st = s.knowledge.stats()
            paths = ", ".join(self.settings.rag.paths) or "(indexed paths)"
            lines.append(
                f"Knowledge base: {st['documents']} documents, {st['chunks']} chunks from {paths} "
                "(search with knowledge_search)."
            )
        if s.sql is not None:
            lines.append("SQL connections (inspect with sql_schema, query with sql_query):")
            lines += s.sql.describe()
        if s.mcp is not None:
            for st in s.mcp.status():
                if st["state"] == "connected":
                    lines.append(
                        f"MCP server '{st['name']}': {st['tools']} tools (prefixed mcp__{st['name']}__)."
                    )
        return lines

    def system_prompt(self, model: str) -> list[dict[str, Any]]:
        core = self.services.memory.core(self.settings.memory.core_limit) if self.services.memory else []
        return build_system_prompt(
            PromptContext(
                self.root,
                self.cwd,
                model,
                core_memories=core,
                resources=self.resources(),
                web=bool(server_tool_definitions(self.settings, get_model(model))),
                git=self.git,
                extra=self.pack_prompt(),
            )
        )

    def pack_prompt(self) -> list[str]:
        if self.pack is None:
            return []
        return pack_prompt_block(self.pack, [*self.pack.runbooks, *project_runbooks(self.root)])

    @property
    def attachment_redactor(self) -> Redactor | None:
        """For @-attached files: the same redaction, unless the pack leaves attachments alone."""
        if not self.redactor or (self.pack is not None and not self.pack.spec.redact_attachments):
            return None
        return self.redactor

    # ------------------------------------------------------------------ models & keys

    def model_refusal(self, model: str) -> str | None:
        """Why ``model`` can't be used here (the pack keeps its data on this machine), or None. The router
        refuses each request anyway; this lets a model switch be refused before the next turn."""
        guard = getattr(self.provider, "guard", None)
        if guard is None:
            return None
        try:
            guard(model)
        except ProviderError as e:
            return str(e)
        return None

    def small_model(self, main: str | None = None) -> str:
        """The model for background work: configured, else the main model's provider default.

        Never silently another provider: memory extraction sees conversation excerpts.
        """
        if self.settings.model.small_model:
            return self.settings.model.small_model
        main = main or self.settings.model.name
        p = route(main, self.settings).provider
        if not p.small_model:
            return main
        if p.custom or main.startswith(f"{p.name}/"):
            return f"{p.name}/{p.small_model}"
        return p.small_model

    def prewarm(self, model: str) -> None:
        """Load ``model``'s SDK in the background; call it once a frontend is waiting for input."""
        if (
            isinstance(self.provider, ProviderRouter)
            and route(model, self.settings).provider.kind == "anthropic"
        ):
            anthropic_provider.prewarm()

    def key_status(self, model: str) -> KeyStatus | None:
        """API-key status for ``model``'s provider (None for injected test providers)."""
        fn = getattr(self.provider, "key_status", None)
        return fn(model) if fn is not None else None

    def sandbox_status(self) -> sandbox.Status:
        """The OS sandbox for the agent's commands, as configured and as this machine provides it."""
        return sandbox.status(self.settings, exclude=[self.root])

    def startup_notes(self) -> list[str]:
        """Warnings every frontend shows when a project opens (besides key problems)."""
        notes = list(self.residency_notes)
        legacy = self.root / ".rein"
        if legacy.is_dir() and not (self.root / ".bosun").exists():
            notes.append(
                "This project has a .rein folder from before rein was renamed Bosun, and Bosun doesn't read it: "
                "rename it to .bosun to keep its settings (then trust the project again)."
            )
        if self.spend.active and not get_model(self.settings.model.name).priced:
            notes.append(
                f"No price is known for {self.settings.model.name}: the spend ceiling can't count its calls "
                f'(add price_in and price_out under [models."{self.settings.model.name}"]).'
            )
        box = self.sandbox_status()
        if box.broken:
            notes.append(
                f"The sandbox is required but unavailable ({box.detail}): no command can run."
                if box.mode == "required"
                else f"The sandbox is on but unavailable ({box.detail}): commands run unsandboxed, asking as usual."
            )
        return notes

    def key_warnings(self, model: str) -> list[str]:
        """Problems with the API key setup for ``model`` (empty for test providers)."""
        status = self.key_status(model)
        if status is None:
            return []
        out: list[str] = []
        p = status.profile
        if not status.ok:
            hint = (
                f"`bosun keys set {p.name}`"
                if p.name in ("anthropic", "openai", "gemini", "deepseek", "openrouter")
                else f"set {' or '.join(p.key_envs)}"
            )
            msg = f"No API key for {p.label} ({' or '.join(p.key_envs)}): {hint}, or add it to .env."
            if p.name == "anthropic":
                msg += " (An `ant auth login` profile also works.)"
            others = [s for s in self.provider.all_key_status() if s.ok and s.profile.needs_key]  # type: ignore[attr-defined]
            if others:
                names = ", ".join(f"{s.profile.name} ({s.env})" for s in others)
                example = others[0].profile.default_model
                msg += f" Keys found for: {names}" + (f"; try `bosun -m {example}`." if example else ".")
            out.append(msg)
        creds = self.credentials
        for path in creds.insecure_files():
            out.append(f"{path} is readable by other users: run chmod 600 {path}")
        env_file = self.root / ".env"
        if env_file.is_file() and git_ignores(self.root, ".env") is False:
            out.append(f"{display_path(env_file, self.root)} is not git-ignored: add .env to .gitignore")
        return out

    # ------------------------------------------------------------------ sessions & agents

    def new_session(self, model: str | None = None) -> Session:
        return self.store.create(str(self.root), model or self.settings.model.name)

    def load_session(self, ref: str | None) -> Session:
        sid = (
            self.store.latest(str(self.root))
            if ref in (None, "", "latest")
            else (self.store.resolve(ref) or ref)
        )
        if not sid:
            raise SessionNotFound("no previous session in this project")
        return self.store.load(sid)

    def agent_for(
        self, session: Session, approver: Approver | None = None, *, replacing: Agent | None = None
    ) -> Agent:
        """The agent for ``session``. ``replacing``: the frontend's previous agent, which must stop
        saving mode changes into its own session."""
        if replacing is not None:
            replacing.detach()
        mem = self.services.memory
        recall = self._recall_for(session) if mem is not None and self.settings.memory.auto_recall else None
        return Agent(
            settings=self.settings,
            provider=self.provider,
            session=session,
            store=self.store,
            tools=self.registry,
            permissions=self.permissions,
            hooks=self._hooks(self.settings.hooks, session.id),
            services=self.services,
            root=self.root,
            system=session.system or self.system_prompt(session.model),
            server_tools=server_tool_definitions(self.settings, get_model(session.model)),
            approver=approver,
            recall=recall,
            on_compacted=lambda summary: self._spawn(self._save_episode(session, summary)),
            redactor=self.redactor or None,
            audit=self.audit,
            views=self.views,
            spend=self.spend,
        )

    def _hooks(self, hooks: list[Any], session_id: str) -> HookManager:
        sh = self.settings.shell
        return HookManager(
            hooks,
            self.root,
            session_id,
            scrub=all_key_envs(self.settings) if sh.scrub_env else (),
            scrub_patterns=sh.scrub_env_extra,
        )

    def _recall_for(self, session: Session) -> Any:
        async def recall(text: str) -> list[str]:
            assert self.services.memory is not None
            seen = set(session.state.get("recalled", []))
            mems = await self.services.memory.recall(text, k=self.settings.memory.recall_k, already=seen)
            session.state["recalled"] = sorted(seen | {m.id for m in mems})
            return [m.render() for m in mems]

        return recall

    def _build_subagent(self, parent: Session) -> Agent:
        cfg = self.settings
        model = cfg.subagent.model or parent.model
        child = self.store.create(str(self.root), model, parent_id=parent.id, title="sub-agent")
        settings = cfg.model_copy(
            update={"context": cfg.context.model_copy(update={"max_turns": cfg.subagent.max_turns})}
        )
        tools = ToolRegistry(
            [t for t in self.registry if t.name not in SUBAGENT_EXCLUDE and (t.read_only or t.name == "bash")]
        )
        perms = PermissionEngine(cfg, self.root, persist=False)
        perms.mode = "plan"  # read-only: anything with side effects is refused, never prompted
        server_tools = server_tool_definitions(cfg, get_model(model))
        system = build_system_prompt(
            PromptContext(
                self.root,
                self.cwd,
                model,
                resources=self.resources(),
                web=bool(server_tools),
                git=self.git,
                extra=self.pack_prompt(),
            )
        )
        system[0] = {"type": "text", "text": SUBAGENT_PROMPT, "cache_control": {"type": "ephemeral"}}
        return Agent(
            settings=settings,
            provider=self.provider,
            session=child,
            store=self.store,
            tools=tools,
            permissions=perms,
            # The user's tool policy hooks (e.g. a PreToolUse guard on bash) apply here too; prompt and
            # session hooks belong to the lead agent's conversation.
            hooks=self._hooks([h for h in cfg.hooks if h.event in TOOL_HOOK_EVENTS], child.id),
            services=self.services,
            root=self.root,
            system=system,
            server_tools=server_tools,
            approver=None,
            depth=1,
            effort=cfg.subagent.effort,
            purpose="subagent",
            redactor=self.redactor or None,
            audit=self.audit,
            views=self.views,
            # The conversation's ceiling, checked before each of the child's calls: spent("session") of a child
            # counts its parent and every sibling, so a sub-agent stops where the lead agent would.
            spend=self.spend,
        )

    # ------------------------------------------------------------------ background work

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    async def _save_episode(self, session: Session, summary: str) -> None:
        if self.services.memory is not None and summary:
            try:
                await self.services.memory.add_episode(summary, session.id)
            except Exception:
                log.exception("saving episode failed")

    def after_turn(self, agent: Agent) -> None:
        st = agent.session.state
        st["user_turns"] = int(st.get("user_turns", 0)) + 1
        m = self.settings.memory
        if (
            self.services.memory is not None
            and m.auto_extract
            and st["user_turns"] - int(st.get("extract_turn", 0)) >= m.extract_every_turns
        ):
            st["extract_turn"] = st["user_turns"]
            self._spawn(self.extract_memories(agent.session))

    def memories_pending(self, session: Session) -> bool:
        """Whether ``session`` has turns that memory extraction hasn't seen (checked at exit)."""
        return (
            self.services.memory is not None
            and self.settings.memory.auto_extract
            and len(session.messages) > int(session.state.get("memory_cursor", 0)) + 1
        )

    async def save_memories(self, session: Session, timeout: float = 20.0) -> None:
        """Extract ``session``'s pending memories, bounded in time; failures only lose this pass."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.extract_memories(session), timeout=timeout)

    async def extract_memories(self, session: Session) -> list[str]:
        mem = self.services.memory
        if mem is None:
            return []
        if session.id in self._extracting:
            return []  # the previous extraction is still running; its successor picks these turns up
        cursor = int(session.state.get("memory_cursor", 0))
        end = len(session.messages)
        msgs = session.messages[cursor:end]
        self._extracting.add(session.id)
        changes: list[str] = []
        try:
            changes = await mem.extract(self.provider, self.small_model(session.model), msgs, session.id)
        except ExtractionError as e:
            # An unusable answer: these turns are tried again, but a window that keeps failing is skipped
            # so it can't hold memory up for the rest of the session.
            failures = int(session.state.get("memory_failures", 0)) + 1
            if failures < MAX_BAD_EXTRACTIONS:
                session.state["memory_failures"] = failures
                self._save_state(session)
                log.warning("memory extraction failed (%s); retried with the next turns", e)
                return []
            log.warning(
                "memory extraction failed %d times on the same turns (%s); skipping them", failures, e
            )
        except Exception as e:
            # The cursor stays where it was: the next extraction covers these messages again.
            log.warning("memory extraction failed: %s", e)
            return []
        finally:
            self._extracting.discard(session.id)
        session.state.pop("memory_failures", None)
        session.state["memory_cursor"] = max(end, int(session.state.get("memory_cursor", 0)))
        self._save_state(session)
        return changes

    def _save_state(self, session: Session) -> None:
        try:
            self.store.save_state(session)
        except SessionConflict as e:  # another process took the session over; its state wins
            log.warning("%s", e)

    async def _contextualize(self, doc: str, chunk: str) -> str:
        req = ModelRequest(
            model=self.small_model(),
            system=[],
            messages=[
                user_message(
                    {
                        "type": "text",
                        "text": f"<document>\n{doc[:150_000]}\n</document>",
                        "cache_control": {"type": "ephemeral"},
                    },
                    CONTEXTUAL_CHUNK_PROMPT.format(chunk=chunk),
                )
            ],
            max_tokens=400,
            effort="low",
            cache=False,
            allow_fallbacks=False,
            purpose="rag",
        )
        resp = await complete(self.provider, req)
        return "".join(b.get("text", "") for b in resp.content if b.get("type") == "text")

    async def drain(self, timeout: float = 20.0) -> None:
        if self.background:
            await asyncio.wait(list(self.background), timeout=timeout)

    async def aclose(self) -> None:
        await self.drain(10.0)
        pending = list(self.background)
        for t in pending:
            t.cancel()
        if pending:  # let cancelled work unwind (closing DB cursors, HTTP streams) before closing
            await asyncio.gather(*pending, return_exceptions=True)
        if self.services.mcp is not None:
            await self.services.mcp.aclose()
        if self.services.knowledge is not None:
            if (close_rr := getattr(self.services.knowledge.reranker, "aclose", None)) is not None:
                await close_rr()
            self.services.knowledge.close()
        if self.services.sql is not None:
            self.services.sql.close()
        if (close := getattr(self.embedder, "aclose", None)) is not None:
            await close()
        await self.provider.close()
        self.db.close()


def configure_models(settings: Settings) -> None:
    """Install ``[models.*]`` overrides and ``[providers.*]`` names into the model catalog."""
    models.configure(
        {mid: ov.model_dump(exclude_none=True) for mid, ov in settings.models.items()},
        {
            name: {
                k: v
                for k, v in (
                    ("context_window", pc.context_window),
                    ("max_output", pc.max_output),
                    ("vision", pc.vision),
                )
                if v is not None
            }
            for name, pc in settings.providers.items()
        },
    )


def _chain(*guards: Callable[[str], None] | None) -> Callable[[str], None]:
    """One router guard that runs each of ``guards`` (None: skipped) in order."""
    present = [g for g in guards if g is not None]

    def guard(model: str) -> None:
        for g in present:
            g(model)

    return guard


def _residency_guard(pack: Pack, settings: Settings) -> Callable[[str], None]:
    """The router's check of each request's model, for a pack whose data stays on this machine."""

    def guard(model: str) -> None:
        try:
            residency.check_model(pack, model, settings)
        except ConfigError as e:
            raise ProviderError(str(e)) from None

    return guard


def _choose_pack(
    root: Path, settings: Settings, overrides: dict[str, Any] | None, *, trusted: bool
) -> Pack | None:
    """The pack for this run: ``--pack`` first, then your choice for this project (made in bosun web and
    kept in ~/.bosun/projects.json), then ``pack =`` in the configuration or BOSUN_PACK."""
    name = (overrides or {}).get("pack")
    source = "--pack"
    if name is None:
        chosen = projects.get(root)
        if chosen is not None and chosen.pack is not None:
            name, source = chosen.pack, "registry"
        else:
            name, source = settings.pack, "config"
    try:
        return resolve_pack(name, root, trusted=trusted)
    except ValueError as e:
        # No silent fallback: running without the redaction and deny rules of a pack you chose is worse
        # than not starting. Say how to choose again instead.
        hint = {
            "registry": "it was chosen for this folder in bosun web: pick another in Plugins, or start with "
            "--pack none",
            "config": "set by `pack` in a config file or BOSUN_PACK",
            "--pack": "check the name with `bosun --pack none` and /pack",
        }[source]
        raise ConfigError(f"{e}; {hint}") from e
