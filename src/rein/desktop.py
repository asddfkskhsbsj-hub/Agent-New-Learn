"""rein-desktop: rein web in a window of its own, for people who don't live in a terminal.

The desktop build (PyInstaller, packaging/build_desktop.py) runs this. It opens the project you used
last (the web UI's project list), or the folder you give it (``rein-desktop ~/books``), or else
``~/rein`` (created). The window is ``rein web --app`` (rein.web.window); closing it stops rein.

The same executable is also its own regex worker (``--rein-regex-worker``, rein.regexsafe): a frozen app
has no Python to run ``-m`` with. ``--smoke`` checks a build without opening anything: the web UI's files,
the built-in packs, a pack's patterns measured in the worker, and a page served on loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

from rein.regexsafe import WORKER_FLAG


def default_folder() -> Path:
    """The project used last that still exists, else ~/rein (created)."""
    from rein import projects

    for p in sorted(projects.load(), key=lambda p: -p.opened):
        if Path(p.path).is_dir():
            return Path(p.path)
    home = Path.home() / "rein"
    home.mkdir(exist_ok=True)
    return home


def _log_without_console() -> None:
    """A windowed app on Windows has no stdout or stderr: rein's messages go to ~/.rein/logs/desktop.log,
    readable by you only (it names the folders you work in)."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    from rein.paths import logs_dir, open_for_write

    path = logs_dir() / "desktop.log"
    fd = open_for_write(path, append=True, mode=0o600)
    with contextlib.suppress(OSError):  # (an older log made with the default mode)
        os.chmod(path, 0o600)
    log = os.fdopen(fd, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or log
    sys.stderr = sys.stderr or log


def smoke() -> int:
    """Exit 0 when this build works: packaged files, packs, the regex worker, and a page served."""
    from importlib import resources

    from rein.llm.fake import FakeProvider
    from rein.packs import BUILTIN_DIR, resolve_pack
    from rein.regexsafe import validate
    from rein.runtime import Runtime
    from rein.web.controller import WebController
    from rein.web.server import STATIC, WebServer

    static = resources.files("rein.web") / "static"
    assert {"/", "/js/main.js", "/app.css"} <= set(STATIC), sorted(STATIC)
    assert static.joinpath("js", "workspaces", "reconciliation.js").is_file()
    packs = sorted(p.name for p in BUILTIN_DIR.iterdir() if (p / "pack.toml").is_file())
    for name in packs:
        assert resolve_pack(name, None, trusted=False) is not None, name
    verdicts = validate([r"MID-(?P<v>[0-9]{8})", r"\w+\w+x"])
    assert verdicts[r"MID-(?P<v>[0-9]{8})"] is None and verdicts[r"\w+\w+x"], verdicts

    async def serve_once() -> None:
        with tempfile.TemporaryDirectory() as d:
            rt = await Runtime.create(cwd=Path(d), provider=FakeProvider([]), start_mcp=False)
            server = WebServer(WebController(rt))
            await server.start()
            try:
                base = f"http://127.0.0.1:{server.port}"
                page = await asyncio.to_thread(lambda: urllib.request.urlopen(f"{base}/", timeout=10).read())
                assert b"/js/main.js" in page
                req = urllib.request.Request(
                    f"{base}/api/settings",
                    data=b"{}",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {server.token}",
                        "Origin": base,
                        "Host": f"127.0.0.1:{server.port}",
                    },
                )
                settings = await asyncio.to_thread(lambda: json.load(urllib.request.urlopen(req, timeout=10)))
                assert {p["name"] for p in settings["packs"]["available"]} >= set(packs)
            finally:
                await server.aclose()
                await rt.aclose()

    asyncio.run(serve_once())
    print(
        f"rein-desktop works: {len(STATIC)} web files, packs {', '.join(packs)}, regex worker, a page served"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == [WORKER_FLAG]:
        from rein._regexworker import main as worker

        worker()
        return 0
    if args[:1] == ["--smoke"]:
        return smoke()
    _log_without_console()
    folder = Path(args[0]).expanduser() if args else default_folder()
    from rein.cli import main as cli

    return cli(["web", "--app", "--cwd", str(folder)])


if __name__ == "__main__":
    sys.exit(main())
