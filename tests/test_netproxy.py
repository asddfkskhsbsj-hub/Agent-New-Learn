"""The sandbox's network allowlist (bosun.netproxy): host patterns, the filtering proxy's protocol, the
upstream proxy it chains through, and (where a sandbox works) a command reaching only allowed hosts."""

from __future__ import annotations

import asyncio
import base64
import http.server
import os
import shutil
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from bosun import netproxy, sandbox
from bosun.config import ConfigError, Settings, load_settings
from bosun.netproxy import AllowList, FilterProxy, parse_pattern
from bosun.tools.shell import Bash, BashInput

from .conftest import tool_ctx

LIVE, WHY_NOT = sandbox.find_backend()

PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy")


@pytest.fixture(autouse=True)
def no_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """The proxy connects directly unless a test names an upstream (this machine's settings don't count)."""
    for v in (*PROXY_VARS, "no_proxy"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(netproxy.urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(netproxy.urllib.request, "proxy_bypass", lambda host: False)


# ------------------------------------------------------------------------------------------ patterns


def test_host_patterns() -> None:
    allow = AllowList.parse(["pypi.org", "*.npmjs.org", "example.com:8443", "10.0.0.5", "LOCALHOST:9000"])
    assert allow.allows("pypi.org", 443) and allow.allows("PyPI.org.", 80)
    assert not allow.allows("evil-pypi.org", 443) and not allow.allows("pypi.org.evil.com", 443)
    assert not allow.allows("pypi.org", 22)  # 80 and 443 unless a port is named
    assert allow.allows("registry.npmjs.org", 443) and not allow.allows("npmjs.org", 443)
    assert allow.allows("example.com", 8443) and not allow.allows("example.com", 443)
    assert allow.allows("10.0.0.5", 443) and not allow.allows("10.0.0.6", 443)
    assert allow.allows("localhost", 9000)
    for bad in (
        "*",
        "*.com:x",
        "com",
        "http://pypi.org",
        "pypi.org/simple",
        "*.10.0.0.1",
        "a b.org",
        "x.org:0",
    ):
        with pytest.raises(ValueError):
            parse_pattern(bad)


def test_config_checks_the_hosts(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="name a host"):
        load_settings(tmp_path, {"sandbox": {"allowed_hosts": ["https://pypi.org"]}})
    s = load_settings(
        tmp_path, {"sandbox": {"mode": "on", "allowed_hosts": ["pypi.org", "*.pythonhosted.org"]}}
    )
    assert s.sandbox.allowed_hosts == ["pypi.org", "*.pythonhosted.org"]


def test_status_and_auto_allow_with_an_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "find_backend", lambda exclude=(): ("bwrap", "/usr/bin/bwrap"))
    s = Settings.model_validate(
        {"sandbox": {"mode": "on", "auto_allow": True, "allowed_hosts": ["pypi.org"]}}
    )
    st = sandbox.status(s)
    assert "network: 1 host" in st.describe() and st.auto_allows
    full = Settings.model_validate(
        {"sandbox": {"mode": "on", "network": True, "allowed_hosts": ["pypi.org"]}}
    )
    assert "network on" in sandbox.status(full).describe()  # (the whole network: the list doesn't apply)


def test_proxy_variables_all_point_at_the_proxy() -> None:
    env = {
        "HTTPS_PROXY": "http://corp:3128",
        "npm_config_https_proxy": "http://corp:3128",
        "YARN_HTTPS_PROXY": "http://corp:3128",
        "NO_PROXY": "localhost,internal.corp",
        "no_proxy": "x",
        "CLOUDSDK_PROXY_PORT": "3128",  # not a proxy URL: left alone
    }
    netproxy.proxy_env(env, "http://bosun:t@127.0.0.1:3128")
    assert env["HTTPS_PROXY"] == env["npm_config_https_proxy"] == env["YARN_HTTPS_PROXY"] == env["http_proxy"]
    assert "NO_PROXY" not in env and "no_proxy" not in env and env["CLOUDSDK_PROXY_PORT"] == "3128"


def test_wrapping_adds_the_bridge_or_the_port_rule(tmp_path: Path) -> None:
    pol = sandbox.Policy((tmp_path,), (), (), False, allowed_hosts=("pypi.org",))
    linux = sandbox.wrap(
        "bwrap", "bwrap", pol, ["bash", "-c", "x"], cwd=tmp_path, scratch=tmp_path, proxy=tmp_path / "p"
    )
    i = linux.argv.index("-c")
    real = os.path.realpath(sys.executable)  # (a venv's python is a link; /tmp is replaced in the sandbox)
    assert linux.argv[i - 2 : i] == [real, "-I"] and linux.argv[-3:] == ["bash", "-c", "x"]
    assert "--share-net" not in linux.argv
    profile, _ = sandbox.seatbelt_profile(pol, proxy_port=50123)
    lines = profile.splitlines()
    assert lines.index("(deny network*)") < lines.index(
        '(allow network-outbound (remote ip "localhost:50123"))'
    )


# ------------------------------------------------------------------------------------------ the proxy


class Origin:
    """A TCP server that records what it receives and answers each request with a fixed HTTP response."""

    def __init__(self) -> None:
        self.received = b""
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def __aenter__(self) -> Origin:
        async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            while data := await r.read(65536):
                self.received += data
                if data.endswith(b"\r\n\r\n"):
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
                    await w.drain()
            w.close()

        self._server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: Any) -> None:
        assert self._server is not None
        self._server.close()


@pytest.fixture
async def proxy_for() -> AsyncIterator[Any]:
    made: list[FilterProxy] = []

    async def make(*patterns: str) -> tuple[FilterProxy, int]:
        p = FilterProxy(AllowList.parse(patterns))
        made.append(p)
        return p, await p.listen_tcp()

    yield make
    for p in made:
        await p.close()


def _auth(p: FilterProxy) -> bytes:
    return b"Proxy-Authorization: Basic " + base64.b64encode(p.credentials.encode()) + b"\r\n"


async def _exchange(port: int, data: bytes, read_until: bytes = b"\r\n\r\n") -> tuple[bytes, Any, Any]:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    await w.drain()
    return await asyncio.wait_for(r.readuntil(read_until), 5), r, w


async def test_refuses_without_the_secret_and_outside_the_list(proxy_for: Any) -> None:
    p, port = await proxy_for("pypi.org")
    reply, _, w = await _exchange(port, b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 407")
    w.close()
    reply, _, w = await _exchange(port, b"CONNECT evil.example:443 HTTP/1.1\r\n" + _auth(p) + b"\r\n")
    assert reply.startswith(b"HTTP/1.1 403") and p.refused == ["evil.example"]
    w.close()
    reply, _, w = await _exchange(port, b"CONNECT pypi.org:22 HTTP/1.1\r\n" + _auth(p) + b"\r\n")
    assert reply.startswith(b"HTTP/1.1 403") and p.refused == ["evil.example", "pypi.org:22"]
    w.close()


async def test_connect_tunnels_to_an_allowed_host(proxy_for: Any) -> None:
    async with Origin() as origin:
        p, port = await proxy_for(f"localhost:{origin.port}")
        head = f"CONNECT localhost:{origin.port} HTTP/1.1\r\n".encode() + _auth(p) + b"\r\n"
        reply, r, w = await _exchange(port, head)
        assert reply.startswith(b"HTTP/1.1 200")
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        await w.drain()
        assert (await asyncio.wait_for(r.readuntil(b"hello"), 5)).endswith(b"hello")
        w.close()
        assert b"Proxy-Authorization" not in origin.received  # (never past the proxy)


async def test_plain_http_goes_only_to_the_host_it_named(proxy_for: Any) -> None:
    async with Origin() as origin:
        p, port = await proxy_for(f"localhost:{origin.port}")
        first = (
            f"GET http://localhost:{origin.port}/a?b=1 HTTP/1.1\r\nHost: localhost\r\n".encode()
            + _auth(p)
            + b"\r\n"
        )
        reply, r, w = await _exchange(port, first, b"hello")
        assert b"200 OK" in reply
        # a second request on the same connection naming another host still reaches only the first one
        w.write(b"GET http://evil.example/ HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        await w.drain()
        await asyncio.wait_for(r.readuntil(b"hello"), 5)
        w.close()
        assert origin.received.startswith(b"GET /a?b=1 HTTP/1.1\r\n")  # origin form, no proxy headers
        assert b"Proxy-Authorization" not in origin.received and b"evil.example" in origin.received
        assert p.refused == []


async def test_plain_http_names_the_allowed_host_and_serves_one_request(proxy_for: Any) -> None:
    # A shared front end routes by Host: a forged one would reach another site behind the allowed address.
    async with Origin() as origin:
        p, port = await proxy_for(f"localhost:{origin.port}")
        first = (
            f"GET http://localhost:{origin.port}/x HTTP/1.1\r\nHost: attacker.example\r\n".encode()
            + b"Connection: keep-alive\r\nhost: second.example\r\n"
            + _auth(p)
            + b"\r\n"
        )
        _, _r, w = await _exchange(port, first, b"hello")
        w.close()
        head = origin.received.split(b"\r\n\r\n", 1)[0].decode().lower().split("\r\n")
        assert [h for h in head if h.startswith("host:")] == [f"host: localhost:{origin.port}"]
        assert "connection: close" in head and "connection: keep-alive" not in head
        assert "example" not in "\n".join(head)


async def test_chains_through_bosuns_own_proxy(proxy_for: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bytes] = []

    async def upstream(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        seen.append(await r.readuntil(b"\r\n\r\n"))
        w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await w.drain()
        while data := await r.read(65536):  # echo through the tunnel
            w.write(data)
            await w.drain()
        w.close()

    server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    up_port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(
        netproxy.urllib.request, "getproxies", lambda: {"https": f"http://us%40er:pw@127.0.0.1:{up_port}"}
    )
    try:
        p, port = await proxy_for("registry.example")
        reply, r, w = await _exchange(port, b"CONNECT registry.example:443 HTTP/1.1\r\n" + _auth(p) + b"\r\n")
        assert reply.startswith(b"HTTP/1.1 200")
        w.write(b"ping")
        await w.drain()
        assert await asyncio.wait_for(r.readexactly(4), 5) == b"ping"
        w.close()
        assert seen[0].startswith(b"CONNECT registry.example:443 HTTP/1.1\r\n")
        assert b"Proxy-Authorization: Basic " + base64.b64encode(b"us@er:pw") in seen[0]
    finally:
        server.close()


def test_which_addresses_are_public() -> None:
    for private in ("127.0.0.1", "10.1.2.3", "192.168.0.9", "169.254.169.254", "100.64.0.1", "0.0.0.0"):
        assert not netproxy.is_public(private), private
    for private in ("::1", "fe80::1%eth0", "fd00::5", "::ffff:10.0.0.1", "224.0.0.1", "ff02::1"):
        assert not netproxy.is_public(private), private
    for public in ("151.101.0.223", "2606:4700::6810:84e5", "::ffff:151.101.0.223"):
        assert netproxy.is_public(public), public


@pytest.mark.parametrize(
    "answer",
    [["127.0.0.1"], ["10.0.0.7"], ["169.254.169.254"], ["::1"], ["151.101.0.223", "192.168.1.20"]],
    ids=["loopback", "private", "link-local", "loopback-v6", "one-of-several"],
)
async def test_an_allowed_name_that_resolves_to_a_private_address_is_refused(
    proxy_for: Any, monkeypatch: pytest.MonkeyPatch, answer: list[str]
) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return answer

    monkeypatch.setattr(netproxy, "resolve", resolve)
    async with Origin() as origin:
        p, port = await proxy_for(f"pypi.org:{origin.port}")
        head = f"CONNECT pypi.org:{origin.port} HTTP/1.1\r\n".encode() + _auth(p) + b"\r\n"
        reply, r, w = await _exchange(port, head)
        reply += await asyncio.wait_for(r.read(), 5)
        w.close()
        assert reply.startswith(b"HTTP/1.1 403") and b"not a public address" in reply
        assert p.refused == [f"pypi.org:{origin.port}"] and origin.received == b""


async def test_the_connection_goes_to_the_address_checked_not_a_second_lookup(
    proxy_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rebinding name: public when checked, private when looked up again. Only one lookup happens, and the
    # connection goes to the address that lookup returned (here the test's origin, counted as public).
    answers = [["127.0.0.1"], ["10.9.9.9"]]
    asked: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        asked.append(host)
        return answers[len(asked) - 1]

    monkeypatch.setattr(netproxy, "resolve", resolve)
    monkeypatch.setattr(netproxy, "is_public", lambda a: a == "127.0.0.1")
    connected: list[str] = []
    real = asyncio.open_connection

    async def open_connection(host: str, port: int, **kw: Any) -> Any:
        connected.append(host)
        return await real(host, port, **kw)

    monkeypatch.setattr(netproxy.asyncio, "open_connection", open_connection)
    async with Origin() as origin:
        p, port = await proxy_for(f"rebind.example:{origin.port}")
        head = f"CONNECT rebind.example:{origin.port} HTTP/1.1\r\n".encode() + _auth(p) + b"\r\n"
        reply, r, w = await _exchange(port, head)
        assert reply.startswith(b"HTTP/1.1 200")
        w.write(b"GET / HTTP/1.1\r\nHost: rebind.example\r\n\r\n")
        await w.drain()
        await asyncio.wait_for(r.readuntil(b"hello"), 5)
        w.close()
    assert asked == ["rebind.example"]
    assert "rebind.example" not in connected and connected[-1] == "127.0.0.1"


async def test_an_address_named_in_the_list_is_reached_as_named(proxy_for: Any) -> None:
    async with Origin() as origin:
        p, port = await proxy_for(f"127.0.0.1:{origin.port}")
        head = f"CONNECT 127.0.0.1:{origin.port} HTTP/1.1\r\n".encode() + _auth(p) + b"\r\n"
        reply, _, w = await _exchange(port, head)
        w.close()
        assert reply.startswith(b"HTTP/1.1 200")


async def test_through_an_upstream_a_private_answer_is_still_refused(
    proxy_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return ["10.0.0.7"]

    monkeypatch.setattr(netproxy, "resolve", resolve)
    monkeypatch.setattr(netproxy.urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:9"})
    p, port = await proxy_for("internal.example")
    head = b"CONNECT internal.example:443 HTTP/1.1\r\n" + _auth(p) + b"\r\n"
    reply, _, w = await _exchange(port, head)
    w.close()
    assert reply.startswith(b"HTTP/1.1 403") and p.refused == ["internal.example"]


async def test_an_upstream_bosun_cannot_use_never_means_going_direct(
    proxy_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        netproxy.urllib.request, "getproxies", lambda: {"https": "https://proxy.corp.example:3129"}
    )
    connected: list[int] = []
    real = asyncio.open_connection
    async with Origin() as origin:

        async def open_connection(host: str, port: int, **kw: Any) -> Any:
            if port == origin.port:  # the proxy going direct (the test's own client connects elsewhere)
                connected.append(port)
            return await real(host, port, **kw)

        monkeypatch.setattr(netproxy.asyncio, "open_connection", open_connection)
        p, port = await proxy_for(f"localhost:{origin.port}")
        head = f"CONNECT localhost:{origin.port} HTTP/1.1\r\n".encode() + _auth(p) + b"\r\n"
        reply, r, w = await _exchange(port, head)
        reply += await asyncio.wait_for(r.read(), 5)
        w.close()
        assert reply.startswith(b"HTTP/1.1 502") and b"only http:// proxies are supported" in reply
        assert connected == [] and origin.received == b""


# ------------------------------------------------------------------------------------------ live


@pytest.fixture
def origin_http() -> Iterator[int]:
    class Hello(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"ALLOWED-BODY"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hello)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()


# Speaks HTTP to the proxy named by HTTP_PROXY by hand, so no client library's bypass rules get in the way.
FETCH = r"""
import base64, os, socket, sys
from urllib.parse import urlsplit
p = urlsplit(os.environ["HTTP_PROXY"])
s = socket.create_connection((p.hostname, p.port), timeout=10)
auth = base64.b64encode(f"{p.username}:{p.password}".encode()).decode()
s.sendall(f"GET {sys.argv[1]} HTTP/1.1\r\nHost: x\r\nProxy-Authorization: Basic {auth}\r\nConnection: close\r\n\r\n".encode())
data = b""
while chunk := s.recv(65536):
    data += chunk
print(data.decode("latin-1").replace("\r\n", " | "))
"""


@pytest.mark.skipif(LIVE is None, reason=f"no working sandbox here: {WHY_NOT}")
async def test_live_a_command_reaches_only_allowed_hosts(tmp_path: Path, origin_http: int) -> None:
    script = tmp_path / "fetch.py"
    script.write_text(FETCH)
    s = Settings.model_validate({"sandbox": {"mode": "on", "allowed_hosts": [f"localhost:{origin_http}"]}})
    ctx = tool_ctx(tmp_path, s)
    py = shutil.which("python3") or sys.executable
    cmd = f"{py} fetch.py http://localhost:{origin_http}/ && {py} fetch.py http://denied.example/"
    res = await Bash(sandbox_field=True).run(BashInput(command=cmd, outside_sandbox=False), ctx)
    out = str(res.content)
    assert "ALLOWED-BODY" in out, out
    assert "403 Forbidden" in out and "refused denied.example" in out
