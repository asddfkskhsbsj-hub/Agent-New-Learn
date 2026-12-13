"""``rein web --app``: the workbench in a window of its own instead of a browser tab.

A Chromium-family browser (Edge, Chrome, Chromium, Brave) is started in app mode (``--app=URL``: no tabs,
no address bar) with a throwaway profile of its own, so it runs as a separate process whose lifetime is the
window's: when you close the window, rein stops serving. Without one, the default browser opens the page
and rein stops a minute after the last tab closes. The desktop build (rein.desktop) runs this.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import webbrowser
from dataclasses import dataclass
from pathlib import Path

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


@dataclass
class Window:
    """An app window: the browser process (its exit is the window's closing) and its throwaway profile."""

    proc: asyncio.subprocess.Process
    profile: Path

    async def wait(self) -> None:
        """Until the window closes; when rein stops first (cancelled), the window is closed. Either way its
        profile is removed."""
        try:
            await self.proc.wait()
        finally:
            if self.proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(self.proc.wait()), 5)
            shutil.rmtree(self.profile, ignore_errors=True)


async def open_window(url: str) -> Window | None:
    """Open ``url`` as an app window. Its browser gets a profile of its own, made for this window: a browser
    started with a profile another one already uses hands the page to that one and exits at once (a second
    rein would stop as it opened). None when there is no such browser: the default browser gets the page
    instead, and rein can't see it close."""
    exe = find_browser()
    if exe is not None:
        profile = Path(tempfile.mkdtemp(prefix="rein-window-"))  # (owner-only, like every mkdtemp folder)
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                f"--app={url}",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return Window(proc, profile)
        except OSError:
            shutil.rmtree(profile, ignore_errors=True)
    await asyncio.to_thread(webbrowser.open, url)  # (blocking on some systems)
    return None
