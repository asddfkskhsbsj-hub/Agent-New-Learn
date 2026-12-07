"""A small local HTTP server for the browser frontend (stdlib asyncio, no framework).

The page can make the agent run commands, so every request is checked before routing:

* it listens on loopback only, and the ``Host`` header must name that address and port (a DNS
  rebinding page can reach 127.0.0.1, but only under its own host name);
* the URL rein prints carries a per-run token; the page exchanges it for an HttpOnly, SameSite=Strict
  cookie whose name includes the port (cookies are shared across ports), and every API call needs it;
* a POST also needs an ``Origin`` of this server and a JSON content type, which a cross-site form
  cannot send;
* responses carry a strict Content-Security-Policy, and the page builds the DOM from text, never HTML.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass, field
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from rein.core.session import SessionNotFound
from rein.web.controller import Busy, WebController

log = logging.getLogger(__name__)

MAX_HEAD = 32_768
MAX_BODY = 1_000_000
HEAD_TIMEOUT_S = 15.0
KEEPALIVE_S = 15.0
LOOPBACK = ("127.0.0.1", "::1")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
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


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes = b""
    cookies: dict[str, str] = field(default_factory=dict)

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
    return resources.files("rein.web").joinpath("static", name).read_bytes()


class WebServer:
    def __init__(self, controller: WebController, host: str = "127.0.0.1", port: int = 0) -> None:
        if host not in LOOPBACK:
            raise ValueError("the web UI listens on loopback only (127.0.0.1 or ::1)")
        self.controller = controller
        self.host = host
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self.server: asyncio.Server | None = None
        self.streams: set[asyncio.Task[Any]] = set()

    @property
    def cookie(self) -> str:
        return f"rein_{self.port}"

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/?token={self.token}"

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
        cookies = {}
        for part in headers.get("cookie", "").split(";"):
            k, sep, v = part.strip().partition("=")
            if sep:
                cookies[k] = v
        return Request(method.upper(), url.path, parse_qs(url.query), headers, body, cookies)

    # ------------------------------------------------------------------ routing

    def _authorized(self, req: Request) -> bool:
        return hmac.compare_digest(req.cookies.get(self.cookie, ""), self.token)

    async def _dispatch(self, req: Request, w: asyncio.StreamWriter) -> None:
        if req.headers.get("host", "").lower() not in self.allowed_hosts():
            raise HttpError(403, "unexpected Host header")
        if req.method not in ("GET", "POST"):
            raise HttpError(405)
        if req.method == "POST":
            origin = req.headers.get("origin", "")
            if origin.removeprefix("http://").lower() not in self.allowed_hosts():
                raise HttpError(403, "cross-origin request refused")
        if req.method == "GET" and req.path == "/" and "token" in req.query:
            token = req.query["token"][0]
            if not hmac.compare_digest(token, self.token):
                raise HttpError(401, "This link is from another rein run: use the URL rein printed.")
            await self._send(
                w,
                303,
                b"",
                "text/plain",
                {
                    "Location": "/",
                    "Set-Cookie": f"{self.cookie}={self.token}; HttpOnly; SameSite=Strict; Path=/",
                },
            )
            return
        if req.method == "GET" and req.path in STATIC:
            if req.path == "/" and not self._authorized(req):
                await self._send(w, 401, _static("locked.html"), "text/html; charset=utf-8")
                return
            name, ctype = STATIC[req.path]
            await self._send(w, 200, _static(name), ctype)
            return
        if not req.path.startswith("/api/"):
            raise HttpError(404)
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

        try:
            if name == "prompt":
                await c.prompt(text("text"))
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
        except SessionNotFound as e:
            raise HttpError(404, str(e)) from e
        return {"ok": True}

    # ------------------------------------------------------------------ responses

    async def _events(self, w: asyncio.StreamWriter) -> None:
        tab = self.controller.connect()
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
            self.controller.disconnect(tab)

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
