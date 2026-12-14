"""The sandbox's network allowlist (``sandbox.allowed_hosts``): a filtering HTTP proxy in bosun's process.

A sandboxed command has no network of its own. With an allowlist, bosun starts this proxy for the command's
lifetime and points the command's proxy variables (``HTTPS_PROXY``, ``npm_config_https_proxy``, ...) at
it; the proxy accepts ``CONNECT host:port`` and plain ``http://`` requests only for a host and port the
allowlist names, and refuses the rest with 403 (each refused host is reported to the model). Tools that
ignore proxy variables have no network at all, so the allowlist fails closed.

How the command reaches the proxy: on Linux the sandbox has its own network namespace, so the proxy listens
on a Unix socket in the call's scratch directory (bound into the sandbox) and a small bridge, run inside
the sandbox with bosun's interpreter, listens on 127.0.0.1:3128 there and forwards each connection to that
socket. On macOS, Seatbelt lets the command connect to the proxy's loopback port and nowhere else. Either
way the proxy wants a per-call secret (``Proxy-Authorization``), so no other process can use it.

Every request goes through a tunnel to the one host it named: a plain HTTP request is rewritten to origin
form with a Host header naming that host and ``Connection: close``, so neither a forged Host nor a second
request on the same connection can reach another site behind the same address. Inside an HTTPS tunnel the
proxy sees only the name it was asked for: a front end that routes by the Host inside TLS (domain fronting,
where a CDN still allows it) can reach another site of that CDN, so list hosts you trust, not shared CDNs. Upstream, the proxy uses bosun's own proxy settings (``HTTPS_PROXY``, ``NO_PROXY``), which a
corporate network or a cloud sandbox may require.

A host name is checked by where it leads too: the proxy resolves it, refuses it when any address it resolves
to is not public (loopback, private, link-local, ...), and connects to an address it checked, so a second
lookup can't send the connection elsewhere. Only an entry that is itself an IP address, or ``localhost``,
reaches a non-public address. Through an upstream proxy the name is sent on (the upstream's own policy is
by name): bosun still refuses a name it resolves to a non-public address, and the upstream's lookup is the
last word. A configured upstream bosun can't use is an error, never a reason to connect directly.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
import re
import secrets
import socket
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

log = logging.getLogger(__name__)

DEFAULT_PORTS = (80, 443)
BRIDGE_PORT = 3128  # inside the sandbox's own network namespace (Linux): always free there
_HEAD_LIMIT = 32 * 1024
_HEAD_TIMEOUT = 30.0
_CONNECT_TIMEOUT = 20.0
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
# The variables tools read their proxy from: HTTPS_PROXY, http_proxy, ALL_PROXY, npm_config_https_proxy,
# YARN_HTTPS_PROXY, GLOBAL_AGENT_HTTP_PROXY, ... and the bypass lists, which are dropped.
# Request headers the proxy sets itself, or that belong to the hop to the proxy (plain HTTP).
_HOP_HEADERS = frozenset(
    {"host", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "upgrade", "te"}
)
_PROXY_VAR = re.compile(r"(?:^|_)(?:https?|all)_proxy$", re.I)
_NO_PROXY_VAR = re.compile(r"(?:^|_)no_proxy$", re.I)


# ---------------------------------------------------------------------------------------------- allowlist


def parse_pattern(raw: str) -> tuple[str, bool, tuple[int, ...]]:
    """``example.com``, ``*.example.com`` (its subdomains, not itself) or either with ``:port``:
    (host, wildcard, ports). Raises ValueError for anything else."""
    text = raw.strip().lower().rstrip(".")
    if "/" in text or "@" in text:
        raise ValueError(f"{raw!r}: name a host (pypi.org), not a URL")
    host = text
    ports: tuple[int, ...] = DEFAULT_PORTS
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError(f"{raw!r}: the port must be a number from 1 to 65535")
        ports = (int(port),)
    wildcard = host.startswith("*.")
    name = host[2:] if wildcard else host
    try:
        ipaddress.IPv4Address(name)
        is_ip = True
    except ValueError:
        is_ip = False
    named = bool(_HOST.fullmatch(name)) and ("." in name or name == "localhost")
    if (is_ip and wildcard) or not (is_ip or named):
        raise ValueError(
            f"{raw!r}: name a host (example.com), its subdomains (*.example.com), or either with :port"
        )
    return name, wildcard, ports


@dataclass(frozen=True, slots=True)
class AllowList:
    entries: tuple[tuple[str, bool, tuple[int, ...]], ...]

    @classmethod
    def parse(cls, patterns: Iterable[str]) -> AllowList:
        return cls(tuple(parse_pattern(p) for p in patterns))

    def allows(self, host: str, port: int) -> bool:
        h = host.lower().rstrip(".")
        for name, wildcard, ports in self.entries:
            if port not in ports:
                continue
            if h.endswith("." + name) if wildcard else h == name:
                return True
        return False


# ---------------------------------------------------------------------------------------------- upstream


@dataclass(frozen=True, slots=True)
class Upstream:
    """bosun's own proxy, as its environment names it (None: connect directly)."""

    host: str
    port: int
    auth: str | None  # a Proxy-Authorization value

    @staticmethod
    def for_target(host: str, port: int) -> Upstream | None:
        if urllib.request.proxy_bypass(host):
            return None
        proxies = urllib.request.getproxies()
        url = proxies.get("https" if port != 80 else "http") or proxies.get("https") or proxies.get("http")
        if not url:
            return None
        u = urlsplit(url if "://" in url else f"http://{url}")
        if u.scheme not in ("http", "") or not u.hostname:  # configured, so never bypassed by going direct
            raise ConnectionError(
                f"bosun's upstream proxy is {u.scheme}://{u.hostname or ''}, and only http:// proxies are supported"
            )
        auth = None
        if u.username is not None:
            raw = f"{unquote(u.username)}:{unquote(u.password or '')}"
            auth = "Basic " + base64.b64encode(raw.encode()).decode()
        return Upstream(u.hostname, u.port or 8080, auth)


class Refused(Exception):
    """The destination is not one the allowlist lets a command reach (the message says why)."""


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _explicit(host: str) -> bool:
    """An allowlist entry that names its destination outright: an IP address, or localhost."""
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(i[4][0]) for i in infos))


async def open_tunnel(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to host:port, directly or through bosun's own proxy (CONNECT). Refused when the host
    resolves to a non-public address and the allowlist didn't name one (see the module's docstring)."""
    up = Upstream.for_target(host, port)
    try:
        addresses = await asyncio.wait_for(resolve(host, port), _CONNECT_TIMEOUT)
    except (OSError, TimeoutError):
        if up is None:
            raise
        addresses = []  # not resolvable here: the upstream resolves it
    if not _explicit(host):
        private = [a for a in addresses if not is_public(a)]
        if private:
            raise Refused(f"{host} resolves to {private[0]}, which is not a public address")
    if up is None:
        error: BaseException = OSError(f"{host} has no address")
        for address in addresses:  # the addresses checked above, never a second lookup
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, port), _CONNECT_TIMEOUT)
            except (OSError, TimeoutError) as e:
                error = e
        raise error
    reader, writer = await asyncio.wait_for(asyncio.open_connection(up.host, up.port), _CONNECT_TIMEOUT)
    head = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if up.auth:
        head += f"Proxy-Authorization: {up.auth}\r\n"
    writer.write((head + "\r\n").encode())
    await writer.drain()
    reply = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _CONNECT_TIMEOUT)
    status = reply.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[1] != b"200":
        writer.close()
        first = reply.split(b"\r\n", 1)[0].decode("latin-1")
        raise ConnectionError(f"upstream proxy refused {host}:{port}: {first}")
    return reader, writer


# ---------------------------------------------------------------------------------------------- the proxy


@dataclass
class FilterProxy:
    allow: AllowList
    token: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    refused: list[str] = field(default_factory=list)  # host[:port] the command asked for and didn't get
    _server: asyncio.AbstractServer | None = None
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    @property
    def credentials(self) -> str:
        return f"bosun:{self.token}"

    async def listen_unix(self, path: Path) -> None:
        self._server = await asyncio.start_unix_server(self._serve, path=str(path))

    async def listen_tcp(self) -> int:
        self._server = await asyncio.start_server(self._serve, host="127.0.0.1", port=0)
        return int(self._server.sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for t in list(self._tasks):
            t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.ensure_future(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                return
            if len(head) > _HEAD_LIMIT:
                return await _reply(writer, 431, "request head too large")
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                return await _reply(writer, 400, "not an HTTP/1 proxy request")
            method, target, version = parts
            headers = [ln for ln in lines[1:] if ln]
            if not self._authorized(headers):
                return await _reply(
                    writer,
                    407,
                    "proxy authentication required",
                    extra='Proxy-Authenticate: Basic realm="bosun"\r\n',
                )
            if method == "CONNECT":
                host, _, port_s = target.rpartition(":")
                host = host.strip("[]")
                rewritten = b""
            else:
                u = urlsplit(target)
                if u.scheme != "http" or not u.hostname:
                    return await _reply(writer, 400, "only http:// URLs and CONNECT go through this proxy")
                host, port_s = u.hostname, str(u.port or 80)
                path = (u.path or "/") + (f"?{u.query}" if u.query else "")
                # The server routes by Host, so it must name the host the allowlist checked (a shared front end
                # would otherwise send the request to another site), and the connection serves this request
                # only: a second one on it would carry its own Host, unchecked.
                kept = [h for h in headers if h.split(":", 1)[0].strip().lower() not in _HOP_HEADERS]
                authority = u.hostname if u.port in (None, 80) else f"{u.hostname}:{u.port}"
                head_lines = [f"{method} {path} {version}", f"Host: {authority}", *kept, "Connection: close"]
                rewritten = "\r\n".join([*head_lines, "", ""]).encode("latin-1")
            if not port_s.isdigit():
                return await _reply(writer, 400, "a host:port is needed")
            port = int(port_s)
            if not self.allow.allows(host, port):
                name = host if port in DEFAULT_PORTS else f"{host}:{port}"
                if name not in self.refused:
                    self.refused.append(name)
                return await _reply(writer, 403, f"bosun sandbox: {name} is not in sandbox.allowed_hosts")
            try:
                up_r, up_w = await open_tunnel(host, port)
            except Refused as e:
                name = host if port in DEFAULT_PORTS else f"{host}:{port}"
                if name not in self.refused:
                    self.refused.append(name)
                return await _reply(writer, 403, f"bosun sandbox: {e}")
            except (OSError, ConnectionError, TimeoutError) as e:
                return await _reply(writer, 502, f"could not reach {host}:{port}: {e}")
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                up_w.write(rewritten)
            await _pipe_both(reader, writer, up_r, up_w)
        except (ConnectionError, OSError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    def _authorized(self, headers: list[str]) -> bool:
        want = "Basic " + base64.b64encode(self.credentials.encode()).decode()
        for h in headers:
            name, _, value = h.partition(":")
            if name.strip().lower() == "proxy-authorization" and secrets.compare_digest(value.strip(), want):
                return True
        return False


async def _reply(writer: asyncio.StreamWriter, status: int, text: str, extra: str = "") -> None:
    reason = {400: "Bad Request", 403: "Forbidden", 407: "Proxy Authentication Required", 431: "Too Large"}
    body = (text + "\n").encode()
    head = (
        f"HTTP/1.1 {status} {reason.get(status, 'Bad Gateway')}\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n{extra}\r\n"
    )
    with contextlib.suppress(Exception):
        writer.write(head.encode() + body)
        await writer.drain()


async def _pipe_both(
    cr: asyncio.StreamReader, cw: asyncio.StreamWriter, ur: asyncio.StreamReader, uw: asyncio.StreamWriter
) -> None:
    async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while data := await r.read(65536):
                w.write(data)
                await w.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            with contextlib.suppress(Exception):
                if w.can_write_eof():
                    w.write_eof()

    try:
        await asyncio.gather(pipe(cr, uw), pipe(ur, cw))
    finally:
        with contextlib.suppress(Exception):
            uw.close()


# ---------------------------------------------------------------------------------------------- the command's side


def proxy_env(env: dict[str, str], url: str) -> None:
    """Point every proxy variable at ``url`` and drop the bypass lists (in place)."""
    for k in list(env):
        if _NO_PROXY_VAR.search(k):
            del env[k]
        elif _PROXY_VAR.search(k):
            env[k] = url
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[k] = url


# Runs inside the sandbox (Linux) with bosun's interpreter in isolated mode: listen on 127.0.0.1:<port> in the
# sandbox's network namespace and forward each connection to the proxy's Unix socket, then run the command
# and exit with its status. Standard library only; nothing from the project can be imported (-I).
BRIDGE = r"""
import socket, subprocess, sys, threading
path, port, cmd = sys.argv[1], int(sys.argv[2]), sys.argv[4:]
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(128)
def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass
def serve():
    while True:
        try:
            c, _ = srv.accept()
            u = socket.socket(socket.AF_UNIX)
            u.connect(path)
        except OSError:
            try:
                c.close()
            except Exception:
                pass
            continue
        threading.Thread(target=pipe, args=(c, u), daemon=True).start()
        threading.Thread(target=pipe, args=(u, c), daemon=True).start()
threading.Thread(target=serve, daemon=True).start()
rc = subprocess.call(cmd)
sys.exit(128 - rc if rc < 0 else rc)
"""
