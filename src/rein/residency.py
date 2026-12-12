"""Where a pack's data may be sent: a pack with ``models = "local"`` (healthcare) keeps it on this machine.

Redaction can't make free text safe: no pattern knows that "Jane" in "Jane was admitted" is a patient. So a
local-only pack refuses every service that would receive the text and isn't local:

- the model, checked when rein starts and again on every request (``ProviderRouter.guard``), so switching
  models in a session, sub-agents, titles and compaction summaries are covered too;
- embeddings and the reranker of the knowledge base and memory, checked when rein starts.

Local means a loopback or private-network address (localhost, 127.0.0.1, 10.x, 192.168.x, fc00::/7, ...)
written in the URL. A server named by any other host name counts as remote: rein can't tell where it is.

Only you can lift this, for one pack, in your own ``~/.rein/config.toml``::

    [packs.healthcare]
    allow_remote = true

A project's config can't: a repository you open must not be able to send its clinical notes to a provider.
"""

from __future__ import annotations

import ipaddress
import tomllib
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from rein.config import ConfigError, PackConsent, Settings
from rein.paths import rein_home

if TYPE_CHECKING:
    from rein.config import RagConfig
    from rein.packs import Pack

ANTHROPIC_DEFAULT = "https://api.anthropic.com"
# Loopback, RFC 1918, link-local, IPv6 unique-local. Not ipaddress's is_private: it counts 2002::/16 (6to4,
# which embeds any IPv4 address) as private, and its definition changes between Python versions.
_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        *("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"),
        *("::1/128", "fc00::/7", "fe80::/10"),
    )
)


def is_local(url: str | None) -> bool:
    """Is ``url``'s host this machine or a private network, by its literal address?"""
    if not url:
        return False
    host = (urlsplit(url if "//" in url else f"//{url}").hostname or "").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:  # ::ffff:10.0.0.1
        ip = ip.ipv4_mapped
    return any(ip in net for net in _LOCAL_NETWORKS)


def model_endpoint(model: str, settings: Settings) -> str:
    """The base URL the requests for ``model`` go to."""
    from rein.providers import route

    p = route(model, settings).provider
    if p.base_url:
        return p.base_url
    if p.kind == "anthropic":
        return (None if p.custom else settings.api.base_url) or ANTHROPIC_DEFAULT
    return ""  # an OpenAI-compatible provider without a base_url can't be called at all


def consented(pack: str) -> bool:
    """``[packs.<pack>] allow_remote = true`` in your own config (rein home), never a project's."""
    path = rein_home() / "config.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, tomllib.TOMLDecodeError):
        return False  # an unreadable file grants nothing (load_settings reports it)
    raw: Any = data.get("packs", {}).get(pack) if isinstance(data.get("packs"), dict) else None
    try:
        return PackConsent.model_validate(raw).allow_remote if isinstance(raw, dict) else False
    except ValueError:
        return False


def local_only(pack: Pack | None) -> bool:
    """Does ``pack`` keep its data on this machine (and you haven't lifted that)?"""
    return pack is not None and pack.spec.models == "local" and not consented(pack.spec.name)


def _refusal(pack: str, what: str, where: str) -> str:
    return (
        f"The {pack} pack keeps its data on this machine, and {what} is sent to {where or 'an unknown host'}. "
        f"Use a local model (for example --model ollama/<model>, or a [providers.<name>] endpoint on "
        f"localhost or your network's address). If your agreement with that provider covers this data, "
        f"you can allow it in ~/.rein/config.toml:\n\n"
        f"[packs.{pack}]\n"
        f"allow_remote = true  # notes, letters and other free text can reach the provider unredacted"
    )


def check_model(pack: Pack, model: str, settings: Settings) -> None:
    """ConfigError unless ``model`` is served locally (or the pack allows remote models)."""
    if not local_only(pack):
        return
    where = model_endpoint(model, settings)
    if not is_local(where):
        raise ConfigError(_refusal(pack.spec.name, f"model {model}", where))


def check_retrieval(pack: Pack, rag: RagConfig) -> None:
    """ConfigError when a local-only pack's knowledge base or memory would use a remote embedding service
    or reranker you configured. (``embeddings = "auto"`` then picks only local ones: make_embedder.)"""
    if not local_only(pack):
        return
    name = pack.spec.name
    if rag.embeddings == "voyage" or (
        rag.embeddings == "openai-compatible" and not is_local(rag.embedding_base_url)
    ):
        where = (
            "api.voyageai.com" if rag.embeddings == "voyage" else rag.embedding_base_url or "api.openai.com"
        )
        raise ConfigError(_refusal(name, "text to embed (rag.embeddings)", where))
    if rag.rerank == "voyage" or (rag.rerank == "http" and not is_local(rag.rerank_base_url)):
        where = "api.voyageai.com" if rag.rerank == "voyage" else rag.rerank_base_url or ""
        raise ConfigError(_refusal(name, "passages to rerank (rag.rerank)", where))
