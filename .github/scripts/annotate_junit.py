"""Turn pytest's JUnit XML into GitHub annotations, so failures show on the commit's checks.

GitHub keeps 10 error annotations per step: the first nine failures get one each (with the end of
their traceback), and a warning lists every failing test by name.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:  # a property value also ends at `:` or `,`
    return _escape(text).replace(":", "%3A").replace(",", "%2C")


def main(path: str) -> int:
    if hasattr(sys.stdout, "reconfigure"):  # Windows consoles default to a code page; the runner reads UTF-8
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not Path(path).is_file():
        print(f"::warning title=pytest::{path} was not written (the run stopped before the report)")
        return 0
    failed: list[tuple[str, str]] = []
    total = 0
    for case in ET.parse(path).getroot().iter("testcase"):
        total += 1
        for kind in ("failure", "error"):
            el = case.find(kind)
            if el is not None:
                name = f"{case.get('classname', '')}::{case.get('name', '')}"
                failed.append((name, f"{el.get('message') or ''}\n{el.text or ''}"))
    for name, text in failed[:9]:
        print(f"::error title={_escape_property(name)}::{_escape(text[-2000:])}")
    names = ", ".join(name for name, _ in failed)
    print(f"::warning title=pytest::{len(failed)} of {total} tests failed: {_escape(names[:3000])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "junit.xml"))
