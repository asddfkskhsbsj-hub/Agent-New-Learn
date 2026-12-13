"""Releases: the check that a tag matches the package and the changelog (.github/scripts/release.py), and
that this repository's own version and changelog are consistent with each other."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

import rein

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "release.py"
spec = importlib.util.spec_from_file_location("release", SCRIPT)
assert spec is not None and spec.loader is not None
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

CHANGELOG = """# Changelog

## Unreleased (0.3.0)

- next

## 0.2.0 - 2026-12-14

### Added

- the workspace

## 0.1.0 - 2026-12-13

- first
"""


def test_notes_are_the_versions_section() -> None:
    assert release.notes("0.2.0", CHANGELOG) == "### Added\n\n- the workspace\n"
    assert release.notes("0.1.0", CHANGELOG) == "- first\n"
    with pytest.raises(SystemExit, match=r"no dated section for 0\.3\.0"):
        release.notes("0.3.0", CHANGELOG)  # unreleased: renamed to "## 0.3.0 - date" when releasing
    with pytest.raises(SystemExit, match="is empty"):
        release.notes("1.0.0", "## 1.0.0 - 2027-01-01\n\n## 0.9.0 - 2026-12-01\n- x\n")


def test_a_tag_must_name_the_package_version(tmp_path: Path) -> None:
    out = tmp_path / "notes.md"
    wrong = subprocess.run(
        [sys.executable, str(SCRIPT), "v9.9.9", str(out)], capture_output=True, text=True, check=False
    )
    assert wrong.returncode != 0 and f"expected v{rein.__version__}" in wrong.stderr
    assert not out.exists()


def test_the_package_version_is_in_one_place_and_the_changelog_knows_it() -> None:
    assert release.package_version() == rein.__version__
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'dynamic = ["version"]' in pyproject and not re.search(r"^version\s*=", pyproject, re.MULTILINE)
    changelog = (ROOT / "CHANGELOG.md").read_text()
    released = re.search(
        rf"^## {re.escape(rein.__version__)} - \d{{4}}-\d{{2}}-\d{{2}}$", changelog, re.MULTILINE
    )
    upcoming = re.search(rf"^## Unreleased \({re.escape(rein.__version__)}\)$", changelog, re.MULTILINE)
    assert released or upcoming, f"CHANGELOG.md has no section for {rein.__version__}"
