"""Checks a release before it is published, and writes its notes (run by .github/workflows/release.yml).

    python .github/scripts/release.py v0.2.0 notes.md

The tag must be ``v`` + rein's ``__version__`` (src/rein/__init__.py, the one place a release changes it),
and CHANGELOG.md must have a dated section for that version: ``## 0.2.0 - 2026-12-14``. That section is
written to the notes file, which becomes the GitHub release's description. Exits non-zero with the reason
otherwise, so nothing is published from a tag that doesn't match what the package says it is.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SECTION = re.compile(
    r"^## (?P<version>\d+\.\d+\.\d+(?:[-.]?(?:a|b|rc)\d+)?) - (?P<date>\d{4}-\d{2}-\d{2})\s*$"
)


def package_version(root: Path = ROOT) -> str:
    text = (root / "src" / "rein" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__ = "([^"]+)"', text, re.MULTILINE)
    if m is None:
        raise SystemExit("src/rein/__init__.py has no __version__")
    return m.group(1)


def notes(version: str, changelog: str) -> str:
    """The body of CHANGELOG.md's section for ``version`` (without its heading)."""
    lines = changelog.splitlines()
    for i, line in enumerate(lines):
        m = SECTION.match(line)
        if m and m.group("version") == version:
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
            body = "\n".join(lines[i + 1 : end]).strip()
            if not body:
                raise SystemExit(f"CHANGELOG.md's section for {version} is empty")
            return body + "\n"
    raise SystemExit(
        f"CHANGELOG.md has no dated section for {version}: add '## {version} - YYYY-MM-DD' (an Unreleased "
        "section is renamed to that when releasing)"
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        raise SystemExit(__doc__)
    tag, out = argv
    version = package_version()
    if tag != f"v{version}":
        raise SystemExit(f"tag {tag} does not match the package version {version} (expected v{version})")
    Path(out).write_text(
        notes(version, (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")), encoding="utf-8"
    )
    print(f"release v{version}: checked; notes in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
