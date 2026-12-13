"""rein-desktop and ``rein web --app``: the one-time launch code a started browser gets instead of the token,
the app window's lifetime, and the desktop entry point (rein.desktop, rein.web.window)."""

from __future__ import annotations

import asyncio
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from rein import desktop, projects
from rein import web as web_pkg
from rein.regexsafe import WORKER_FLAG
from rein.web import server as server_mod
from rein.web import window
from rein.web.controller import WebController
from rein.web.server import WebServer

from .conftest import POSIX
from .test_web import Client

# ---------------------------------------------------------------------------- the launch code


@pytest.fixture
async def served(make_runtime: Any) -> Any:
    rt = await make_runtime()
    server = WebServer(WebController(rt))
    await server.start()
    yield server
    await server.aclose()


async def test_a_started_browser_gets_a_one_time_code_never_the_token(served: WebServer) -> None:
    c = Client(served)
    url = served.launch_url()
    assert served.token not in url and "#launch=" in url  # (a command line is readable by every user)
    code = url.split("#launch=")[1]
    noauth = {"Content-Type": "application/json", "Origin": c.origin, "Authorization": ""}
    assert await c.post("launch", {"code": code}, **noauth) == (200, {"token": served.token})
    status, out = await c.post("launch", {"code": code}, **noauth)  # used once: gone
    assert status == 401 and "already used" in out["error"]
    other = served.launch_url().split("#launch=")[1]
    assert (await c.post("launch", {"code": other}, Origin="http://evil.example"))[0] == 403
    served.launch_codes[other] = time.monotonic() - 1  # expired
    assert (await c.post("launch", {"code": other}, **noauth))[0] == 401
    assert (await c.post("launch", {"code": 5}, **noauth))[0] == 401


async def test_launch_codes_expire_and_dont_pile_up(
    served: WebServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_mod, "LAUNCH_S", 0.0)
    for _ in range(5):
        served.launch_url()
    assert len(served.launch_codes) == 1  # expired ones are dropped as new ones are made


# ---------------------------------------------------------------------------- the window


def _fake_browser(bin_dir: Path, seconds: float) -> Path:
    exe = bin_dir / "chromium"
    exe.write_text(f'#!/bin/sh\necho "$@" > {bin_dir / "args"}\nsleep {seconds}\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe


@pytest.fixture
def browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A fake Chromium on PATH that records its arguments and stays open ``seconds``."""

    def make(seconds: float) -> Path:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        _fake_browser(bin_dir, seconds)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(window, "_NAMES", ("chromium",))
        return bin_dir / "args"

    return make


@POSIX
async def test_the_window_is_a_browser_in_app_mode_and_rein_stops_when_it_closes(browser: Any) -> None:
    args = browser(0.3)
    win = await window.open_window("http://127.0.0.1:1/#launch=abc")
    assert win is not None and win.profile.is_dir()
    t0 = time.monotonic()
    await asyncio.wait_for(web_pkg._until_closed(win, bench=None), 10)  # type: ignore[arg-type]
    assert time.monotonic() - t0 < 5
    seen = args.read_text()
    assert "--app=http://127.0.0.1:1/#launch=abc" in seen and f"--user-data-dir={win.profile}" in seen
    assert not win.profile.exists()  # (a throwaway profile: removed with the window)


@POSIX
async def test_two_windows_are_two_browsers(browser: Any) -> None:
    """A browser started with a profile another one uses hands the page over and exits at once: a second
    rein would stop as it opened. Each window has a profile of its own."""
    browser(1)
    first, second = (
        await window.open_window("http://127.0.0.1:1/"),
        await window.open_window("http://127.0.0.1:2/"),
    )
    assert first is not None and second is not None and first.profile != second.profile
    await asyncio.gather(first.wait(), second.wait())


@POSIX
async def test_stopping_rein_closes_the_window(browser: Any) -> None:
    browser(60)
    win = await window.open_window("http://127.0.0.1:1/")
    assert win is not None
    task = asyncio.create_task(web_pkg._until_closed(win, bench=None))  # type: ignore[arg-type]
    await asyncio.sleep(0.2)
    task.cancel()  # (Ctrl+C in rein's terminal)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert win.proc.returncode is not None and not win.profile.exists()


async def test_without_a_window_rein_stops_once_no_tab_is_left(
    served: WebServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_pkg, "IDLE_S", 2.0)
    tab = served.bench.connect()
    task = asyncio.create_task(web_pkg._until_closed(None, served.bench))
    await asyncio.sleep(1.5)
    assert not task.done()  # a tab is connected
    served.bench.disconnect(tab)
    await asyncio.wait_for(task, 5)


# ---------------------------------------------------------------------------- the desktop entry


def test_the_desktop_opens_the_project_used_last(
    tmp_path: Path, rein_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # (Path.home() on Windows)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    projects.register(a)
    time.sleep(0.01)
    projects.register(b)
    assert desktop.default_folder() == b
    b.rmdir()  # gone: the one before it
    assert desktop.default_folder() == a
    a.rmdir()
    assert desktop.default_folder() == tmp_path / "rein" and (tmp_path / "rein").is_dir()
    seen: list[list[str]] = []
    monkeypatch.setattr("rein.cli.main", lambda argv: seen.append(argv) or 0)
    assert desktop.main([str(tmp_path / "books")]) == 0
    assert seen == [["web", "--app", "--cwd", str(tmp_path / "books")]]


def test_the_frozen_executable_is_its_own_regex_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[bool] = []
    monkeypatch.setattr("rein._regexworker.main", lambda: ran.append(True))
    assert desktop.main([WORKER_FLAG]) == 0 and ran == [True]
    import importlib

    from rein import regexsafe

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    try:
        assert importlib.reload(regexsafe)._WORKER == [sys.executable, WORKER_FLAG]
    finally:
        monkeypatch.delattr(sys, "frozen")
        importlib.reload(regexsafe)


def test_the_smoke_check_passes_here() -> None:
    assert desktop.smoke() == 0


def test_rein_web_has_an_app_flag() -> None:
    from rein import cli

    assert cli._web_parser().parse_args(["--app"]).app and not cli._web_parser().parse_args([]).app


@POSIX
def test_without_a_console_the_log_is_yours_only(monkeypatch: pytest.MonkeyPatch, rein_home: Path) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    desktop._log_without_console()
    log = rein_home / "logs" / "desktop.log"
    print("hello")  # (now into the log)
    sys.stdout.flush()
    assert "hello" in log.read_text() and stat.S_IMODE(log.stat().st_mode) == 0o600


async def test_an_app_never_prints_the_token(make_runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    async def no_window(url: str) -> None:
        assert "#launch=" in url and "token" not in url
        return None

    monkeypatch.setattr(web_pkg, "open_window", no_window)
    monkeypatch.setattr(web_pkg, "IDLE_S", 0.2)  # (no tab ever connects: it stops after 3 x IDLE_S)
    rt = await make_runtime()
    out = io.StringIO()
    servers: list[WebServer] = []
    real = web_pkg.WebServer

    def capture(*a: Any, **kw: Any) -> WebServer:
        servers.append(real(*a, **kw))
        return servers[-1]

    monkeypatch.setattr(web_pkg, "WebServer", capture)
    assert await asyncio.wait_for(web_pkg.serve(rt, app=True, out=out), 20) == 0
    assert servers[0].token not in out.getvalue() and "own window" in out.getvalue()
