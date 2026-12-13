"""A small local HTTP server for the browser frontend (stdlib asyncio, no framework).

The page can make the agent run commands, so every request is checked before routing:

* it listens on loopback only, and the ``Host`` header must name that address and port (a DNS
  rebinding page can reach 127.0.0.1, but only under its own host name);
* the URL rein prints carries a per-run token in its fragment, which browsers never send anywhere;
  the page keeps it in localStorage (isolated per origin, port included) and sends it as a bearer
  header (the event stream, which can't set headers, as a query parameter). Not a cookie: browsers
  send localhost cookies to every port, so any other local server the browser visits would get it;
* a POST also needs an ``Origin`` of this server and a JSON content type;
* responses carry a strict Content-Security-Policy, and the page builds the DOM from text, never HTML.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from rein.config import ConfigError
from rein.core.session import SessionNotFound
from rein.web import panels, workspaces
from rein.web import reconciliation as recon
from rein.web.controller import Busy, WebController
from rein.web.workbench import Workbench

log = logging.getLogger(__name__)

MAX_HEAD = 32_768
MAX_BODY = 1_000_000
HEAD_TIMEOUT_S = 15.0
LAUNCH_S = 60.0  # how long a launch code (WebServer.launch_url) can be traded for the token
KEEPALIVE_S = 15.0
LOOPBACK = ("127.0.0.1", "::1")
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}


def _static_routes() -> dict[str, tuple[str, str]]:
    """URL path -> (file under static/, content type), for every file the package ships there: the page,
    its stylesheet, its ES modules (js/**). Exact paths only: nothing is resolved from the request. (None
    of these is private: the page asks for the token before it shows anything.)"""
    routes: dict[str, tuple[str, str]] = {}

    def walk(d: Any, prefix: str) -> None:
        for f in d.iterdir():
            if f.is_dir():
                walk(f, f"{prefix}{f.name}/")
            elif (ctype := TYPES.get(Path(f.name).suffix)) is not None and not f.name.startswith("."):
                routes[f"/{prefix}{f.name}"] = (f"{prefix}{f.name}", ctype)

    walk(resources.files("rein.web").joinpath("static"), "")
    routes["/"] = routes.pop("/index.html")
    return routes


STATIC = _static_routes()
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
REASONS = {
    200: "OK", 204: "No Content", 303: "See Other", 400: "Bad Request", 401: "Unauthorized",
    403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
    413: "Payload Too Large", 415: "Unsupported Media Type", 431: "Request Header Fields Too Large",
    500: "Internal Server Error",
}  # fmt: skip


class HttpError(Exception):
    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message or REASONS.get(status, "error"))
        self.status = status


_MISSING: Any = object()


def _arg(data: dict[str, Any], key: str, kind: type, limit: int, default: Any = _MISSING) -> Any:
    """``data[key]`` checked to be a ``kind`` (a string at most ``limit`` long); a 400 otherwise."""
    v = data.get(key, default)
    if (
        v is _MISSING
        or not isinstance(v, kind)
        or isinstance(v, bool)
        or (isinstance(v, str) and len(v) > limit)
    ):
        raise HttpError(
            400,
            f"{key} must be a {kind.__name__}" + (f" of at most {limit} characters" if kind is str else ""),
        )
    return v


def _int(data: dict[str, Any], key: str, default: int) -> int:
    v = data.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise HttpError(400, f"{key} must be a number")
    return v


def _keys(data: dict[str, Any], key: str) -> list[str]:
    v = data.get(key)
    if not isinstance(v, list) or len(v) > 500 or not all(isinstance(x, str) and len(x) <= 64 for x in v):
        raise HttpError(400, f"{key} must be a list of row keys")
    return v


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes = b""

    def json(self) -> dict[str, Any]:
        if not self.headers.get("content-type", "").lower().startswith("application/json"):
            raise HttpError(415, "send JSON")
        try:
            data = json.loads(self.body or b"{}")
        except ValueError as e:
            raise HttpError(400, "invalid JSON") from e
        if not isinstance(data, dict):
            raise HttpError(400, "expected a JSON object")
        return data


def _static(name: str) -> bytes:
    return resources.files("rein.web").joinpath("static", *name.split("/")).read_bytes()


class WebServer:
    def __init__(self, controller: WebController | Workbench, host: str = "127.0.0.1", port: int = 0) -> None:
        if host not in LOOPBACK:
            raise ValueError("the web UI listens on loopback only (127.0.0.1 or ::1)")
        self.bench = controller if isinstance(controller, Workbench) else Workbench(controller)
        self.host = host
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self.launch_codes: dict[str, float] = {}  # one-time code -> when it expires (launch_url)
        self.server: asyncio.Server | None = None
        self.streams: set[asyncio.Task[Any]] = set()

    @property
    def controller(self) -> WebController:
        """The active project's controller."""
        return self.bench.active

    def launch_url(self) -> str:
        """A link for a browser rein starts itself: a one-time code instead of the token, which the page
        trades for it (POST /api/launch) within LAUNCH_S. A program's command line can be read by every user
        of the machine (``ps``), so the token itself never goes on one."""
        now = time.monotonic()
        self.launch_codes = {c: t for c, t in self.launch_codes.items() if t > now}
        code = secrets.token_urlsafe(24)
        self.launch_codes[code] = now + LAUNCH_S
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/#launch={code}"

    def _launch(self, data: dict[str, Any]) -> dict[str, Any]:
        code = data.get("code")
        expires = self.launch_codes.pop(code, None) if isinstance(code, str) else None
        if expires is None or expires < time.monotonic():
            raise HttpError(401, "This link was already used or has expired: open the one rein printed.")
        return {"token": self.token}

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/#token={self.token}"

    def allowed_hosts(self) -> set[str]:
        hosts = {f"localhost:{self.port}"}
        hosts.add(f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}")
        return hosts

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, self.host, self.port, limit=MAX_HEAD)
        self.port = self.server.sockets[0].getsockname()[1]

    async def aclose(self) -> None:
        if self.server is not None:
            self.server.close()
        for t in list(self.streams):
            t.cancel()
        if self.server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.server.wait_closed(), 2)

    # ------------------------------------------------------------------ connection

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self.streams.add(task)
        try:
            req = await self._read(reader)
            await self._dispatch(req, writer)
        except HttpError as e:
            await self._send_json(writer, e.status, {"error": str(e)})
            if e.status == 413:  # read (and drop) what the client is still sending, so it sees the 413
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(_discard(reader, 16 * MAX_BODY), 2)
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError):
            pass
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("web request failed")
            with contextlib.suppress(Exception):
                await self._send_json(writer, 500, {"error": "internal error (see ~/.rein/logs)"})
        finally:
            if task is not None:
                self.streams.discard(task)
            with contextlib.suppress(Exception):
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 2)

    async def _read(self, reader: asyncio.StreamReader) -> Request:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
        except asyncio.LimitOverrunError as e:
            raise HttpError(431) from e
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, _version = lines[0].split(" ")
        except ValueError as e:
            raise HttpError(400, "malformed request line") from e
        headers: dict[str, str] = {}
        for ln in lines[1:]:
            if ln:
                k, sep, v = ln.partition(":")
                if not sep:
                    raise HttpError(400, "malformed header")
                headers[k.strip().lower()] = v.strip()
        if "transfer-encoding" in headers:
            raise HttpError(400, "chunked bodies are not accepted")
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError as e:
            raise HttpError(400, "bad Content-Length") from e
        if length < 0 or length > MAX_BODY:
            raise HttpError(413)
        body = await asyncio.wait_for(reader.readexactly(length), HEAD_TIMEOUT_S) if length else b""
        url = urlsplit(target)
        return Request(method.upper(), url.path, parse_qs(url.query), headers, body)

    # ------------------------------------------------------------------ routing

    def _authorized(self, req: Request) -> bool:
        scheme, _, token = req.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            token = (req.query.get("token") or [""])[0] if req.path == "/api/events" else ""
        return hmac.compare_digest(token.strip().encode(), self.token.encode())

    async def _dispatch(self, req: Request, w: asyncio.StreamWriter) -> None:
        if req.headers.get("host", "").lower() not in self.allowed_hosts():
            raise HttpError(403, "unexpected Host header")
        if req.method not in ("GET", "POST"):
            raise HttpError(405)
        if req.method == "POST":
            origin = req.headers.get("origin", "")
            if origin.removeprefix("http://").lower() not in self.allowed_hosts():
                raise HttpError(403, "cross-origin request refused")
        if req.method == "GET" and req.path in STATIC:
            name, ctype = STATIC[req.path]
            await self._send(w, 200, _static(name), ctype)
            return
        if not req.path.startswith("/api/"):
            raise HttpError(404)
        if req.method == "POST" and req.path == "/api/launch":  # (the one request a launch code makes)
            await self._send_json(w, 200, self._launch(req.json()))
            return
        if not self._authorized(req):
            raise HttpError(401, "Open the URL rein printed in the terminal.")
        if req.method == "GET" and req.path == "/api/events":
            await self._events(w)
            return
        if req.method != "POST":
            raise HttpError(405)
        await self._send_json(w, 200, await self._api(req.path.removeprefix("/api/"), req.json()))

    async def _api(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        c = self.controller

        def text(key: str, limit: int = 200_000) -> str:
            v = data.get(key)
            if not isinstance(v, str) or len(v) > limit:
                raise HttpError(400, f"{key} must be a string")
            return v

        def flag(key: str) -> bool:
            v = data.get(key)
            if not isinstance(v, bool):
                raise HttpError(400, f"{key} must be true or false")
            return v

        def number(key: str, default: int) -> int:
            return _int(data, key, default)

        b = self.bench
        views: dict[str, Any] = {
            "settings": lambda: panels.settings(c),
            "context": lambda: panels.context(c),
            "environment": lambda: panels.environment(c),
            "connectors": lambda: panels.connectors(c),
            "changes": lambda: panels.changes(c),
            "artifacts": lambda: panels.artifacts(c),
            "subagents": lambda: panels.subagents(c),
            "incident": lambda: panels.incident(c),
            "incident/export": lambda: panels.incident_export(c),
            "projects": lambda: {"items": b.projects_state()},
        }
        try:
            if name in views:
                return dict(views[name]())
            if name == "ping":
                pass  # lets the page tell a stale token (401) from a server that is gone
            elif name == "library":
                return panels.library(c, text("path", 1000) if "path" in data else "")
            elif name == "file":
                return panels.read_file(c, text("path", 1000))
            elif name == "subagent":
                return panels.subagent(c, text("id", 64))
            elif name == "audit":
                scope = text("scope", 16) if "scope" in data else "chat"
                return panels.audit(c, scope, number("limit", 200))
            elif name == "usage":
                return panels.usage(c, number("days", 30))
            elif name == "memory/list":
                return await panels.memories(c, text("query", 500) if "query" in data else "")
            elif name == "memory/add":
                return await panels.memory_add(c, text("text", 2000), text("scope", 16))
            elif name.startswith("reconciliation/"):
                return await asyncio.to_thread(
                    self._reconciliation, c, name.removeprefix("reconciliation/"), data
                )
            elif name == "memory/delete":
                return panels.memory_delete(c, data.get("id"))
            elif name == "instructions/save":
                return panels.save_instructions(text("text", panels.MAX_INSTRUCTIONS))
            elif name == "permissions/revoke":
                return panels.revoke(c, text("rule", 500))
            elif name == "project/open":
                await b.open(text("path", 1000))
            elif name == "project/remove":
                await b.remove(text("path", 1000))
            elif name == "project/rename":
                b.rename(text("path", 1000), text("name", 80))
            elif name == "project/pack":
                pack = data.get("pack")
                if pack is not None and not isinstance(pack, str):
                    raise HttpError(400, "pack must be a name or null")
                await b.set_pack(pack)
            elif name == "project/trust":
                trusted = flag("trusted")
                if trusted and data.get("confirm") != "trust":
                    raise HttpError(400, 'trusting a project needs "confirm": "trust"')
                await b.set_trust(trusted)
            elif name == "history":
                return c.history(text("session", 64), data.get("before"))
            elif name == "prompt":
                typed = text("text")  # (checked before the context is built from the report)
                ctx = await asyncio.to_thread(workspaces.prompt_context, c, data.get("context"))
                await c.prompt(typed, ctx)
            elif name == "interrupt":
                c.interrupt()
            elif name == "approve":
                fb = data.get("feedback")
                c.answer(text("id", 64), text("choice", 32), fb if isinstance(fb, str) else None)
            elif name == "session/new":
                c.new_session()
            elif name == "session/open":
                c.open_session(text("id", 64))
            elif name == "mode":
                c.set_mode(text("mode", 32))
            elif name == "effort":
                c.set_effort(text("effort", 32))
            elif name == "model":
                c.set_model(text("model", 200))
            else:
                raise HttpError(404, f"no API {name!r}")
        except Busy as e:
            raise HttpError(409, str(e)) from e
        except (ValueError, KeyError) as e:
            raise HttpError(400, str(e).strip("'\"")) from e
        except (SessionNotFound, FileNotFoundError) as e:
            raise HttpError(404, str(e)) from e
        except ConfigError as e:  # a pack or project config that can't be loaded
            raise HttpError(400, str(e)) from e
        except OSError as e:  # unreadable file or folder
            raise HttpError(400, f"cannot read it: {e.strerror or e}") from e
        return {"ok": True}

    @staticmethod
    def _reconciliation(c: WebController, action: str, data: dict[str, Any]) -> dict[str, Any]:
        """The reconciliation workspace (rein.web.reconciliation), off the event loop: a large report takes
        a moment to read. ValueError (a 400) says what is wrong with the request."""
        report = _arg(data, "report", str, 1000, "")  # ("" names no report: refused where one is needed)
        if action == "runs":
            return recon.runs(c)
        if action == "open":
            which = data.get("which", "open")
            return recon.open_run(
                c,
                report,
                which if isinstance(which, str) else "",
                _int(data, "offset", 0),
                _int(data, "limit", 100),
            )
        if action == "page":
            return recon.page(
                c, report, _arg(data, "list", str, 16), _int(data, "offset", 0), _int(data, "limit", 200)
            )
        if action == "resolve":
            return recon.resolve(
                c, report, _keys(data, "left"), _keys(data, "right"), _arg(data, "note", str, 2000)
            )
        if action == "revoke":
            return recon.revoke(c, report, _arg(data, "id", str, 64))
        if action == "dispose":
            return recon.dispose(
                c, report, data.get("rows"), data.get("disposition"), _arg(data, "note", str, 2000, "")
            )
        if action == "signoff":
            return recon.sign_off(c, report, _arg(data, "note", str, 2000, ""))
        if action == "reopen":
            return recon.reopen(c, report, _arg(data, "note", str, 2000))
        if action == "export":
            return recon.export(c, report)
        raise HttpError(404, f"no API 'reconciliation/{action}'")

    # ------------------------------------------------------------------ responses

    async def _events(self, w: asyncio.StreamWriter) -> None:
        tab = self.bench.connect()
        try:
            w.write(
                self._head(200, "text/event-stream; charset=utf-8", None, {"X-Accel-Buffering": "no"})
                + b"retry: 1500\n\n"
            )
            await w.drain()
            while True:
                try:
                    ev = await asyncio.wait_for(tab.queue.get(), KEEPALIVE_S)
                except TimeoutError:
                    w.write(b": keep-alive\n\n")
                    await w.drain()
                    continue
                if ev is None:
                    return
                batch, closing = [ev], False
                while not tab.queue.empty() and len(batch) < 500:  # coalesce a burst into one write
                    nxt = tab.queue.get_nowait()
                    if nxt is None:
                        closing = True
                        break
                    batch.append(nxt)
                w.write(b"".join(_sse(e) for e in _merge_text(batch)))
                await w.drain()
                if closing:
                    return
        finally:
            self.bench.disconnect(tab)

    def _head(
        self, status: int, ctype: str, length: int | None, extra: dict[str, str] | None = None
    ) -> bytes:
        headers = {
            "Content-Type": ctype,
            "Cache-Control": "no-store",
            **SECURITY_HEADERS,
            **(extra or {}),
        }
        if length is not None:
            headers["Content-Length"] = str(length)
            headers["Connection"] = "close"
        lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    async def _send(
        self,
        w: asyncio.StreamWriter,
        status: int,
        body: bytes,
        ctype: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        w.write(self._head(status, ctype, len(body), extra) + body)
        await w.drain()

    async def _send_json(self, w: asyncio.StreamWriter, status: int, data: dict[str, Any]) -> None:
        await self._send(w, status, json.dumps(data).encode(), "application/json")


async def _discard(reader: asyncio.StreamReader, limit: int) -> None:
    while limit > 0 and (chunk := await reader.read(min(65536, limit))):
        limit -= len(chunk)


def _sse(ev: dict[str, Any]) -> bytes:
    # One ASCII JSON line per event: json.dumps escapes every control character, so a data: line can't
    # be split, and a lone surrogate (undecodable tool output) can't break the UTF-8 encoding.
    return b"data: " + json.dumps(ev, default=str).encode() + b"\n\n"


def _merge_text(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adjacent text deltas become one event: a fast stream costs one DOM update per write, not per token."""
    out: list[dict[str, Any]] = []
    for ev in batch:
        if ev["type"] == "TextDelta" and out and out[-1]["type"] == "TextDelta":
            out[-1] = {"type": "TextDelta", "text": out[-1]["text"] + ev["text"]}
        else:
            out.append(ev)
    return out
