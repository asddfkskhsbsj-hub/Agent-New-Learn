"""Encoding-aware text I/O.

Most files are UTF-8, but legacy code pages are common, especially on Windows (cp932 on Japanese
systems, GBK, cp1252). Decoding such a file with ``errors="replace"`` and writing it back as UTF-8
silently turns every non-ASCII character into U+FFFD. So text is decoded with the first codec that
fits *strictly* and, when a file is edited, encoded back with that same codec:

1. a byte-order mark decides (UTF-8 with BOM, UTF-16);
2. UTF-8;
3. the system's preferred (locale) encoding, when that isn't UTF-8;
4. otherwise UTF-8 with ``surrogateescape``: undecodable bytes survive a round trip unchanged, and
   :attr:`Decoded.exact` is False so callers can refuse edits whose meaning would be ambiguous.
"""

from __future__ import annotations

import codecs
import locale
import re
from dataclasses import dataclass
from pathlib import Path

_SURROGATES = re.compile(r"[\ud800-\udfff]")


@dataclass(frozen=True, slots=True)
class Decoded:
    text: str
    encoding: str  # codec that decoded the bytes (and encodes them back)
    exact: bool = True  # False: no codec fit; undecodable bytes are kept as lone surrogates
    bom: bytes = b""  # a byte-order mark the codec doesn't write itself (UTF-16 LE/BE)
    # False when encoding the text gives different bytes (cp932 has duplicate codes for ≒, 髙 ...):
    # an edit must then splice bytes instead of re-encoding the whole file.
    roundtrip: bool = True

    @property
    def label(self) -> str:
        """Human-readable encoding name, for notes shown to the model."""
        return self.encoding if self.exact else "unknown encoding (not valid UTF-8)"


def legacy_encodings() -> list[str]:
    """Codecs tried after UTF-8: the locale's preferred encoding when it isn't UTF-8."""
    try:
        name = codecs.lookup(locale.getpreferredencoding(False)).name
    except (LookupError, ValueError):
        return []
    return [] if name in ("utf-8", "ascii") else [name]


def decode(data: bytes) -> Decoded:
    if data.startswith(codecs.BOM_UTF8):
        try:
            return Decoded(data.decode("utf-8-sig"), "utf-8-sig")
        except UnicodeDecodeError:
            pass
    else:
        for bom, enc in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
            if data.startswith(bom):
                try:
                    return Decoded(data[len(bom) :].decode(enc), enc, bom=bom)
                except UnicodeDecodeError:
                    break
    try:
        return Decoded(data.decode("utf-8"), "utf-8")
    except UnicodeDecodeError:
        pass
    for enc in legacy_encodings():
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        return Decoded(text, enc, roundtrip=_encodes_back(text, enc, data))
    return Decoded(data.decode("utf-8", "surrogateescape"), "utf-8", exact=False)


def _encodes_back(text: str, enc: str, data: bytes) -> bool:
    try:
        return text.encode(enc) == data
    except UnicodeEncodeError:
        return False


def encode(text: str, like: Decoded) -> bytes:
    """``text`` in the encoding of ``like``. Raises ``UnicodeEncodeError`` if it can't be represented."""
    return like.bom + text.encode(like.encoding, "strict" if like.exact else "surrogateescape")


def stream_codec(like: Decoded) -> str:
    """The codec name to open a file with for streaming (it consumes the byte-order mark itself)."""
    return "utf-16" if like.bom else like.encoding


def read_text(path: Path, limit: int | None = None) -> Decoded:
    """Decode a file (or its first ``limit`` bytes; a character cut at the limit becomes U+FFFD)."""
    with open(path, "rb") as f:
        data = f.read() if limit is None else f.read(limit)
    if limit is not None and len(data) == limit:
        # A multi-byte character may be cut at the limit: decode what is complete.
        for cut in range(4):
            d = decode(data[: len(data) - cut] if cut else data)
            if d.exact:
                return d
    return decode(data)


def printable(text: str) -> str:
    """``text`` without lone surrogates (from undecodable bytes), safe to print, log or send."""
    if not _SURROGATES.search(text):
        return text
    return _SURROGATES.sub("�", text)


def looks_binary(sample: bytes) -> bool:
    """NUL bytes mean binary, unless the sample is UTF-16 text (which is full of them)."""
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return False
    return b"\x00" in sample


def decode_output(data: bytes) -> str:
    """Process output for display: UTF-8, else the locale's (or Windows OEM) code page, else replace."""
    candidates = ["utf-8", *legacy_encodings()]
    try:
        candidates.append(codecs.lookup("oem").name)  # Windows console programs write the OEM code page
    except LookupError:
        pass
    for enc in dict.fromkeys(candidates):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")
