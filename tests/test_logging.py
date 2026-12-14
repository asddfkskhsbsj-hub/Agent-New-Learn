"""bosun's own log: redacted, never noisy on the console, and kept when rotation fails."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from bosun.logging_setup import _RedactingFormatter, redact


def test_log_lines_are_redacted_everywhere(tmp_path: Path):
    keys = [
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "sk-proj-abcdefghijklmnopqrstuvwxyz0123",
        "sk-0123456789abcdef0123456789abcdef",
        "AIzaSyA1234567890abcdefghijklmnopqrstu",
    ]
    handler = logging.FileHandler(tmp_path / "t.log")
    handler.setFormatter(_RedactingFormatter("%(message)s"))
    logger = logging.getLogger("bosun.test.redact")
    logger.addHandler(handler)
    try:
        logger.warning("request headers %s", {"Authorization": f"Bearer {keys[1]}"})
        logger.warning("url https://x.test/v1?key=%s&alt=sse", keys[3])
        try:
            raise RuntimeError(f"bad key {keys[0]} and {keys[2]}")
        except RuntimeError:
            logger.exception("call failed")
    finally:
        handler.close()
        logger.removeHandler(handler)
    out = (tmp_path / "t.log").read_text()
    for k in keys:
        assert k not in out
    assert "sk-ant-ap…" in out and redact("api_key=supersecretvalue") == "api_key=…"


def test_log_handler_never_prints_tracebacks(capsys: pytest.CaptureFixture[str]) -> None:
    from bosun.logging_setup import _QuietRotatingFileHandler

    h = _QuietRotatingFileHandler(os.devnull)
    h.handleError(logging.makeLogRecord({"msg": "x"}))
    assert capsys.readouterr().err == ""
    h.close()


def test_failed_log_rotation_keeps_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from logging.handlers import RotatingFileHandler

    from bosun.logging_setup import _QuietRotatingFileHandler

    log_file = tmp_path / "bosun.log"
    h = _QuietRotatingFileHandler(log_file, maxBytes=50, backupCount=2, encoding="utf-8")

    def locked(self: Any, source: str, dest: str) -> None:
        raise PermissionError("in use by another process")

    monkeypatch.setattr(RotatingFileHandler, "rotate", locked)
    for i in range(20):
        h.emit(logging.makeLogRecord({"msg": f"record {i}"}))
    h.close()
    assert log_file.read_text(encoding="utf-8").count("record") == 20
