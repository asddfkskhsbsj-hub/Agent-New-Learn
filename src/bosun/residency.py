"""Where a pack's data may be sent: a pack with ``models = "local"`` (healthcare) keeps it on this machine.

Redaction can't make free text safe: no pattern knows that "Jane" in "Jane was admitted" is a patient. So a
local-only pack refuses every service that would receive the text and isn't local:

- the model, checked when bosun starts and again on every request (``ProviderRouter.guard``), so switching
  models in a session, sub-agents, titles and compaction summaries are covered too;
- embeddings and the reranker of the knowledge base and memory, checked when bosun starts;
- MCP servers: one reached by URL that isn't local is not started (and its calls are refused). Any other is
  a separate program bosun can't see into, so each call asks you, showing what it sends, whatever the
  server's ``trust``, your allow rules, the permission mode or a hook say (``PermissionCheck.always_ask``).

Local means this machine: a loopback address or ``localhost`` written in the URL. A private-network address
proves nothing about whose machine it is (a colleague's, a shared server), so it counts as remote unless you
name it. Only you can widen this, for one pack, in your own ``~/.bosun/config.toml``::

    [packs.healthcare]
    local_hosts = ["10.0.4.2", "gpu.lab.internal"]   # servers on your network you trust with this data
    allow_remote = true                               # or: any provider (free text reaches it unredacted)

A project's config can't: a repository you open must not be able to send its clinical notes to a provider.
"""

from __future__ import annotations

import ipaddress
import tomllib
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlsplit

from bosun.config import ConfigError, PackConsent, Settings
from bosun.paths import bosun_home

if TYPE_CHECKING:
    from bosun.config import RagConfig
    from bosun.packs import Pack

ANTHROPIC_DEFAULT = "https://api.anthropic.com"
# Loopback only: this machine. (Not ipaddress's is_private and its kin: a private address can be anyone's
# machine, and is_private counts 2002::/16, 6to4, which embeds any IPv4 address.)
_LOOPBACK = tuple(ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128"))
Where = Literal["machine", "listed", "remote"]  # this machine; a host you listed for the pack; anything else


def host_of(url: str | None) -> str:
    if not url:
        return ""
    return (urlsplit(url if "//" in url else f"//{url}").hostname or "").rstrip(".").lower()


def is_local(url: str | None) -> bool:
    """Is ``url``'s host this machine, by its literal address (or ``localhost``)?"""
    host = host_of(url)
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:  # ::ffff:127.0.0.1
        ip = ip.ipv4_mapped
    return any(ip in net for net in _LOOPBACK)


def where(pack: Pack | None, url: str | None) -> Where:
    """Which of the three ``url`` is, for ``pack`` (a host you listed in its ``local_hosts``)."""
    if is_local(url):
        return "machine"
    if pack is not None and host_of(url) and host_of(url) in _consent(pack.spec.name).local_hosts_set:
        return "listed"
    return "remote"


def model_endpoint(model: str, settings: Settings) -> str:
    """The base URL the requests for ``model`` go to."""
    from bosun.providers import route

    p = route(model, settings).provider
    if p.base_url:
        return p.base_url
    if p.kind == "anthropic":
        return (None if p.custom else settings.api.base_url) or ANTHROPIC_DEFAULT
    return ""  # an OpenAI-compatible provider without a base_url can't be called at all


class _Consent:
    def __init__(self, given: PackConsent | None) -> None:
        self.allow_remote = bool(given and given.allow_remote)
        self.local_hosts_set = {h.strip().rstrip(".").lower() for h in (given.local_hosts if given else [])}


def _consent(pack: str) -> _Consent:
    """``[packs.<pack>]`` in your own config (bosun home), never a project's; unreadable grants nothing."""
    path = bosun_home() / "config.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, tomllib.TOMLDecodeError):
        return _Consent(None)  # (load_settings reports it)
    raw: Any = data.get("packs", {}).get(pack) if isinstance(data.get("packs"), dict) else None
    try:
        return _Consent(PackConsent.model_validate(raw) if isinstance(raw, dict) else None)
    except ValueError:
        return _Consent(None)


def consented(pack: str) -> bool:
    """``[packs.<pack>] allow_remote = true`` in your own config."""
    return _consent(pack).allow_remote


def _permitted(pack: Pack, url: str | None) -> bool:
    return where(pack, url) != "remote"


def local_only(pack: Pack | None) -> bool:
    """Does ``pack`` keep its data on this machine (and you haven't lifted that)?"""
    return pack is not None and pack.spec.models == "local" and not consented(pack.spec.name)


def _lan_example(endpoint: str) -> str:
    """The endpoint's host when it is a private address (likely a server of yours), else a placeholder: a
    refusal must not suggest listing a public provider as a server on your network."""
    host = host_of(endpoint)
    try:
        return host if ipaddress.ip_address(host).is_private else "10.0.4.2"
    except ValueError:
        return "10.0.4.2"


def _refusal(pack: str, what: str, endpoint: str) -> str:
    return (
        f"The {pack} pack keeps its data on this machine, and {what} is sent to {endpoint or 'an unknown host'}. "
        f"Use a model on this machine (for example --model ollama/<model>), or name a server on your network "
        f"you trust with this data, or allow any provider whose agreement covers it, in ~/.bosun/config.toml:\n\n"
        f"[packs.{pack}]\n"
        f'local_hosts = ["{_lan_example(endpoint)}"]  # a server you run, on your network\n'
        f"allow_remote = true  # or any provider: notes and letters can reach it unredacted"
    )


def check_model(pack: Pack, model: str, settings: Settings) -> None:
    """ConfigError unless ``model`` is served locally (or the pack allows remote models)."""
    if not local_only(pack):
        return
    endpoint = model_endpoint(model, settings)
    if not _permitted(pack, endpoint):
        raise ConfigError(_refusal(pack.spec.name, f"model {model}", endpoint))


class _McpServer(Protocol):  # bosun.tools.mcp.McpServerSpec, without importing the MCP machinery
    name: str
    transport: str
    url: str | None
    command: str | None


def mcp_refusal(pack: Pack | None, server: _McpServer) -> str | None:
    """Why ``server`` must not be used by this pack (an MCP server at a remote URL), or None."""
    if not local_only(pack) or server.transport == "stdio":
        return None
    assert pack is not None
    if _permitted(pack, server.url):
        return None
    host = urlsplit(server.url or "").hostname or server.url or ""
    return _refusal(pack.spec.name, f"what the model gives MCP server '{server.name}'", host)


def mcp_disclosure(pack: Pack | None, server: _McpServer) -> str | None:
    """The warning shown with each call to a local MCP server under a local-only pack, or None."""
    if not local_only(pack):
        return None
    assert pack is not None
    what = (
        f"the local program {server.command}"
        if server.transport == "stdio"
        else f"the service at {server.url}"
    )
    return (
        f"The {pack.spec.name} pack keeps its data on this machine. This sends the input above to MCP server "
        f"'{server.name}', {what}, which bosun can't see into: approve only if you know it keeps the data here."
    )


def check_retrieval(pack: Pack, rag: RagConfig) -> None:
    """ConfigError when a local-only pack's knowledge base or memory would use a remote embedding service
    or reranker you configured. (``embeddings = "auto"`` then picks only local ones: make_embedder.)"""
    if not local_only(pack):
        return
    name = pack.spec.name
    if rag.embeddings == "voyage" or (
        rag.embeddings == "openai-compatible" and not _permitted(pack, rag.embedding_base_url)
    ):
        where = (
            "api.voyageai.com" if rag.embeddings == "voyage" else rag.embedding_base_url or "api.openai.com"
        )
        raise ConfigError(_refusal(name, "text to embed (rag.embeddings)", where))
    if rag.rerank == "voyage" or (rag.rerank == "http" and not _permitted(pack, rag.rerank_base_url)):
        where = "api.voyageai.com" if rag.rerank == "voyage" else rag.rerank_base_url or ""
        raise ConfigError(_refusal(name, "passages to rerank (rag.rerank)", where))
