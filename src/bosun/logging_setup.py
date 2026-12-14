"""Logging goes to a rotating file, never to the terminal the TUI owns.

Every line is redacted *after* formatting, so secrets are caught wherever they
appear: the message, its %-args, exception text and tracebacks.
"""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler

from bosun.paths import logs_dir

# Each pattern keeps a short, recognisable prefix (group 1) and drops the rest.
_SECRETS = [
    re.compile(r"(sk-ant-[A-Za-z0-9]{2})[A-Za-z0-9_\-]{10,}"),  # Anthropic
    re.compile(r"(sk-[A-Za-z0-9]{2})[A-Za-z0-9_\-]{14,}"),  # OpenAI (sk-proj-…), DeepSeek, OpenRouter
    re.compile(r"(AIza[0-9A-Za-z_\-]{2})[0-9A-Za-z_\-]{20,}"),  # Google API keys
    re.compile(r"(?i)((?:bearer|token)\s+)[A-Za-z0-9._~+/\-]{8,}=*"),
    re.compile(
        r"(?i)((?:api[_-]?key|x-api-key|x-goog-api-key|authorization|password|secret)[\"']?\s*[:=]\s*[\"']?)"
        r"[^\s\"',}]{6,}"
    ),
    re.compile(r"([?&](?:key|api_key|apikey|token|access_token)=)[^&\s\"']+"),  # keys in URLs
]


def redact(text: str) -> str:
    for rx in _SECRETS:
        text = rx.sub(lambda m: m.group(1) + "…", text)
    return text


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _QuietRotatingFileHandler(RotatingFileHandler):
    """Never prints into the terminal the TUI owns, and keeps logging when rotation fails.

    On Windows a rollover fails while another bosun process has the log open; this process then
    keeps appending to the current file instead of dropping every later record."""

    _rotation_failed = False

    def shouldRollover(self, record: logging.LogRecord) -> int:
        return 0 if self._rotation_failed else super().shouldRollover(record)

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            self._rotation_failed = True
            if self.stream is None:
                self.stream = self._open()

    def handleError(self, record: logging.LogRecord) -> None:
        return None


def setup_logging(debug: bool = False) -> None:
    level = logging.DEBUG if debug or os.environ.get("BOSUN_DEBUG") else logging.INFO
    log_dir = logs_dir()
    handler = _QuietRotatingFileHandler(
        log_dir / "bosun.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(_RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for noisy in ("httpx2", "httpcore", "httpcore2", "anthropic._base_client", "mcp", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
