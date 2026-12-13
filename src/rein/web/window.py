"""``rein web --app``: the workbench in a window of its own instead of a browser tab.

A Chromium-family browser (Edge, Chrome, Chromium, Brave) is started in app mode (``--app=URL``: no tabs,
no address bar) with a profile of rein's own, so it runs as a separate process whose lifetime is the
window's: when you close the window, rein stops serving. Without one, the default browser opens the page
and rein stops a minute after the last tab closes. The desktop build (rein.desktop) runs this.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import webbrowser
from pathlib import Path

from rein.paths import rein_home

# Executable names on PATH, then the usual install locations per platform.
_NAMES = (
    "microsoft-edge",
    "msedge",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
)


def _candidates() -> list[str]:
    if sys.platform == "darwin":
        return [
            f"/Applications/{app}.app/Contents/MacOS/{app}"
            for app in ("Microsoft Edge", "Google Chrome", "Chromium", "Brave Browser")
        ]
    if os.name == "nt":
        roots = [os.environ.get(v, "") for v in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
        tails = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")
        return [str(Path(r) / t) for r in roots if r for t in tails]
    return []


def find_browser() -> str | None:
    """A Chromium-family browser that can open an app window, or None."""
    for name in _NAMES:
        if found := shutil.which(name):
            return found
    return next((c for c in _candidates() if Path(c).is_file()), None)


async def open_window(url: str) -> asyncio.subprocess.Process | None:
    """Open ``url`` as an app window; the browser process, whose exit is the window's closing. None when
    there is no such browser: the default browser gets the page instead (and rein can't see it close)."""
    exe = find_browser()
    if exe is not None:
        profile = rein_home() / "app-window"  # its own profile: a separate process, nothing of yours in it
        profile.mkdir(parents=True, exist_ok=True)
        try:
            return await asyncio.create_subprocess_exec(
                exe,
                f"--app={url}",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            pass
    await asyncio.to_thread(webbrowser.open, url)  # (blocking on some systems)
    return None
