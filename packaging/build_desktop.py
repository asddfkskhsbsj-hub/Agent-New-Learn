"""Build rein-desktop for this platform with PyInstaller, then check the result.

    pip install -e . pyinstaller==6.*      # (in a clean environment: everything installed is bundled)
    python packaging/build_desktop.py      # -> dist/rein-desktop-<platform>.zip (or .tar.gz)

The app is ``rein.desktop`` frozen as a folder (``--onedir``: starts fast and avoids the antivirus false
positives single-file builds get), windowed on Windows and macOS (no console; macOS gets ``rein.app``). The
web UI's files and the built-in packs ship as package data. The build is then run with ``--smoke``
(rein.desktop.smoke): it must serve a page, load every pack and run the regex worker from the frozen
executable, or the build fails. The archive is what release.yml attaches to a GitHub release.

The builds are not code-signed: Windows SmartScreen and macOS Gatekeeper warn on first start (macOS:
right-click, Open).
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
WORK = ROOT / "build" / "desktop"


def target() -> str:
    system = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(
        platform.system(), platform.system().lower()
    )
    machine = platform.machine().lower().replace("amd64", "x86_64").replace("aarch64", "arm64")
    return f"{system}-{machine}"


def build() -> Path:
    windowed = sys.platform in ("win32", "darwin")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir",
        "--name", "rein",
        "--distpath", str(WORK / "dist"), "--workpath", str(WORK / "work"), "--specpath", str(WORK),
        "--collect-data", "rein",  # the web UI's files, the built-in packs (pack.toml, runbooks, evals)
        "--collect-submodules", "rein",  # (imported lazily, by name: tools, providers, the regex worker)
        "--copy-metadata", "rein-agent",
        # Never imported by rein, but pulled in by libraries' optional imports when installed alongside.
        *(f"--exclude-module={m}" for m in ("pandas", "PIL", "lxml", "matplotlib", "tkinter", "pytest", "IPython")),
        *(["--windowed"] if windowed else []),
        str(ROOT / "packaging" / "rein_desktop.py"),
    ]  # fmt: skip
    subprocess.run(cmd, check=True)
    app = WORK / "dist" / ("rein.app" if sys.platform == "darwin" else "rein")
    if not app.exists():
        raise SystemExit(f"PyInstaller produced no {app}")
    return app


def executable(app: Path) -> Path:
    if sys.platform == "darwin":
        return app / "Contents" / "MacOS" / "rein"
    return app / ("rein.exe" if sys.platform == "win32" else "rein")


def smoke(app: Path) -> None:
    exe = executable(app)
    done = subprocess.run([str(exe), "--smoke"], capture_output=True, text=True, timeout=300)
    print(done.stdout, done.stderr, sep="\n")
    if done.returncode != 0:
        raise SystemExit(f"the build doesn't work: {exe} --smoke exited {done.returncode}")


def archive(app: Path) -> Path:
    DIST.mkdir(exist_ok=True)
    base = DIST / f"rein-desktop-{target()}"
    fmt = "gztar" if sys.platform.startswith("linux") else "zip"
    return Path(shutil.make_archive(str(base), fmt, root_dir=app.parent, base_dir=app.name))


def main() -> int:
    app = build()
    smoke(app)
    out = archive(app)
    print(f"built {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
