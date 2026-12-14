"""The tool families a domain pack can enable (``tools = [...]`` in pack.toml).

Packs are data: they choose among these, they never bring code. Each family is built only when a pack
asks for it, so a session without a pack loads none of their modules.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, get_args

from bosun.tools.base import Tool

ToolFamily = Literal["probe", "log_search", "incident", "runbook", "checks", "reconcile"]
FAMILIES: tuple[str, ...] = get_args(ToolFamily)


def _probe() -> list[Tool]:
    from bosun.tools.ops import Probe

    return [Probe()]


def _log_search() -> list[Tool]:
    from bosun.tools.ops import LogSearch

    return [LogSearch()]


def _incident() -> list[Tool]:
    from bosun.tools.incident import Incident

    return [Incident()]


def _runbook() -> list[Tool]:
    from bosun.tools.incident import Runbooks

    return [Runbooks()]


def _checks() -> list[Tool]:
    from bosun.tools.checks import RunChecks

    return [RunChecks()]


def _reconcile() -> list[Tool]:
    from bosun.tools.reconcile import Reconcile

    return [Reconcile()]


_BUILDERS: dict[str, Callable[[], list[Tool]]] = {
    "probe": _probe,
    "log_search": _log_search,
    "incident": _incident,
    "runbook": _runbook,
    "checks": _checks,
    "reconcile": _reconcile,
}
assert set(_BUILDERS) == set(FAMILIES), "every ToolFamily needs a builder"


def tool_families(families: list[str]) -> list[Tool]:
    """The tools of ``families``, each once, in the order given (unknown names are skipped: PackSpec
    validation already refused them)."""
    return [t for f in dict.fromkeys(families) if f in _BUILDERS for t in _BUILDERS[f]()]
