"""Check an installed bosun (run it with the interpreter of a clean environment the wheel went into).

The command starts, the web UI's files and the built-in packs are in the package, each pack loads, and
every pack's evaluation scenarios pass when run from the installed package.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path

import bosun
from bosun.packs import BUILTIN_DIR, resolve_pack
from bosun.packs.evals import load_scenarios
from bosun.regexsafe import validate

assert "site-packages" in bosun.__file__, f"bosun imported from {bosun.__file__}, not from the installed wheel"

exe = shutil.which("bosun", path=str(Path(sys.executable).parent))
assert exe, "the bosun command is not installed"
subprocess.run([exe, "--help"], check=True, capture_output=True)

static = resources.files("bosun.web") / "static"
for name in ("index.html", "app.css", "app.js", "md.js", "views.js", "fonts/OFL.txt", "fonts/plex-sans-var-latin.woff2"):
    assert (static.joinpath(*name.split("/"))).is_file(), f"bosun/web/static/{name} is missing"

packs = sorted(p.name for p in BUILTIN_DIR.iterdir() if (p / "pack.toml").is_file())
assert packs == ["data", "finance", "healthcare", "ops", "software"], packs
for name in packs:
    pack = resolve_pack(name, None, trusted=False)
    assert pack is not None and pack.instructions and pack.runbooks, name
    assert load_scenarios(pack), f"{name} ships no evaluation scenarios"

# The scripted scenarios run the installed harness end to end (no API key): tools, rules, redaction, audit.
ran = subprocess.run([exe, "eval"], capture_output=True, text=True)
assert ran.returncode == 0, f"bosun eval failed:\n{ran.stdout}\n{ran.stderr}"

# validate() measures patterns in `python -P -m bosun._regexworker`, which must run from the package.
assert validate([r"MID-(?P<v>[0-9]{8})", r"\w+\w+x"]) == {
    r"MID-(?P<v>[0-9]{8})": None,
    r"\w+\w+x": "unsafe regular expression: it is slow on long repetitive input",
}, "the regex worker does not run from the installed package"

print(
    f"bosun {bosun.__version__} is installed: command, web UI, packs ({', '.join(packs)}), evals, regex worker"
)
