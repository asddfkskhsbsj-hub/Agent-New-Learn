"""Decoding text the way Windows and other locales write it."""

from __future__ import annotations

import pytest

from bosun import textio


def test_decode_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(textio, "legacy_encodings", lambda: [])  # (a cp932 or cp1252 locale decodes \xff)
    assert textio.decode("ü".encode()).encoding == "utf-8"
    assert textio.decode(b"\xff\xfeh\x00i\x00").text == "hi"
    assert not textio.looks_binary(b"\xff\xfeh\x00i\x00") and textio.looks_binary(b"a\x00b")
    d = textio.decode(b"\xff")
    assert not d.exact and textio.encode(d.text, d) == b"\xff"
    assert textio.printable(d.text) == "\ufffd"


def test_console_output_in_the_locale_code_page_is_readable(cp932_locale: None) -> None:
    assert textio.decode_output("エラー".encode("cp932")) == "エラー"
    assert textio.decode_output("ok ✓".encode()) == "ok ✓"
