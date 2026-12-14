"""Ops tools: read-only diagnostics for troubleshooting a running system.

``probe`` runs one of a fixed catalogue of diagnostics. Each probe is an argument vector chosen
here, with the model only filling validated parameters (a unit name, a namespace, a line count), run
without a shell and with bosun's own API keys removed from its environment. That is why probes need
no approval: the model can't turn ``systemctl status`` into ``systemctl stop``, and nothing it
writes reaches a shell. Programs are looked up on absolute PATH entries outside the project, so a
repository can't ship its own ``kubectl``. Probes that open network connections (dns, tcp, http) ask
first unless the target is this machine.

``log_search`` reads log files (plain or .gz) and groups matching lines into recurring messages, so
"what is failing, how often, since when" takes one call instead of paging through megabytes.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import ipaddress
import os
import platform
import re
import shutil
import socket
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from bosun import regexsafe
from bosun.core.permissions import Decision, PermissionCheck
from bosun.paths import display_path, is_within
from bosun.procutil import group_kwargs, kill_tree, scrub_env, which
from bosun.providers import all_key_envs
from bosun.tools.base import Tool, ToolContext, ToolResult, error
from bosun.tools.walk import looks_secret

PROBE_TIMEOUT_S = 20.0
MAX_OUTPUT = 60_000
HTTP_BODY_MAX = 16_384  # bytes of a response body the http probe reads before closing the connection
UNIT = re.compile(
    r"^[A-Za-z0-9@._:-]{1,200}$"
)  # systemd units, containers (a leading dash is refused: _param)
K8S_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
SINCE = re.compile(r"^(\d{1,4})([smhd])$")

ProbeName = Literal[
    "overview",
    "disk",
    "memory",
    "processes",
    "ports",
    "failed_units",
    "service",
    "journal",
    "docker_ps",
    "docker_logs",
    "k8s_pods",
    "k8s_events",
    "k8s_describe",
    "k8s_logs",
    "dns",
    "tcp",
    "http",
]
NETWORK_PROBES = {"dns", "tcp", "http"}
PROBE_HELP = {
    "overview": "host, OS, uptime, load, CPUs, memory, disk, busiest processes",
    "disk": "space and inodes per filesystem",
    "memory": "memory and swap",
    "processes": "this host's processes by CPU, with their state (lines = how many; state = D for processes "
    "waiting on I/O, R running, Z zombies)",
    "ports": "listening TCP/UDP sockets and their processes",
    "failed_units": "systemd units in a failed state",
    "service": "systemd status of a unit (target = unit)",
    "journal": "systemd journal (target = unit, or warnings and above for all units; since, lines)",
    "docker_ps": "all containers and their state",
    "docker_logs": "a container's recent logs (target = container; since, lines)",
    "k8s_pods": "pods with status and restarts (namespace, or all)",
    "k8s_events": "recent Kubernetes events, newest last (namespace, or all)",
    "k8s_describe": "kubectl describe pod (target = pod, namespace)",
    "k8s_logs": "a pod's logs (target = pod, namespace; previous = the crashed container's)",
    "dns": "resolve a host name (target = host)",
    "tcp": "can this machine open a TCP connection (target = host:port)",
    "http": "GET a URL: status, latency, headers, start of the body (target = URL)",
}


class ProbeInput(BaseModel):
    probe: ProbeName = Field(
        description="Which diagnostic: " + "; ".join(f"{k}: {v}" for k, v in PROBE_HELP.items())
    )
    target: str | None = Field(
        None, description="Unit, container, pod, host, host:port or URL, as the probe needs."
    )
    namespace: str | None = Field(
        None, description="Kubernetes namespace (k8s_* probes); omit for all namespaces."
    )
    since: str | None = Field(
        None, description="How far back for logs and journals, e.g. 30m, 2h, 1d (default 1h)."
    )
    lines: int = Field(200, ge=1, le=2000, description="Most lines or processes to return.")
    previous: bool = Field(False, description="k8s_logs: logs of the previous (crashed) container.")
    state: Literal["D", "R", "S", "T", "Z"] | None = Field(
        None,
        description="processes: only processes in this state: D uninterruptible (waiting on I/O), R running, "
        "S sleeping, T stopped, Z zombie.",
    )


@dataclass
class _Run:
    argv: list[str]
    note: str = ""


def _param(value: str | None, pattern: re.Pattern[str], what: str) -> str:
    if not value:
        raise ValueError(f"this probe needs {what}")
    if value.startswith("-") or not pattern.match(value):
        raise ValueError(f"invalid {what}: {value!r}")
    return value


def _since(value: str | None) -> tuple[str, int]:
    """("1h", seconds); default an hour."""
    value = (value or "1h").strip().lower()
    m = SINCE.match(value)
    if not m:
        raise ValueError(f"since must look like 30m, 2h or 1d, not {value!r}")
    n, unit = int(m[1]), m[2]
    return value, n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def _loopback(host: str) -> bool:
    if host.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


CLUSTER_PROBES = {
    "k8s_pods": "kubectl",
    "k8s_events": "kubectl",
    "k8s_describe": "kubectl",
    "k8s_logs": "kubectl",
    "docker_ps": "docker",
    "docker_logs": "docker",
}


def _probe_env(ctx: ToolContext) -> dict[str, str]:
    env = {**os.environ, "LC_ALL": "C", "SYSTEMD_PAGER": "", "PAGER": "cat", "NO_COLOR": "1"}
    # bosun's own API keys are removed; cloud and cluster credentials stay, kubectl needs them.
    scrub_env(env, all_key_envs(ctx.settings), ctx.settings.shell.scrub_env_extra, credentials=False)
    return env


def cluster_target(program: str, ctx: ToolContext) -> tuple[str, str] | None:
    """(what, endpoint) ``program`` (kubectl or docker) would reach as configured now: the context and its
    API server, or the daemon. None when it isn't installed (the probe then reaches nothing); ("", "") when
    bosun can't tell."""
    exe = which(program, exclude=[ctx.root])
    if exe is None:
        return None
    env = _probe_env(ctx)
    if program == "docker" and env.get("DOCKER_HOST"):
        return ("DOCKER_HOST", env["DOCKER_HOST"])
    argv = (
        [
            exe,
            "config",
            "view",
            "--minify",
            "-o",
            'jsonpath={.current-context}{"\\t"}{.clusters[0].cluster.server}',
        ]
        if program == "kubectl"
        else [exe, "context", "inspect", "--format", "{{.Name}}\t{{.Endpoints.docker.Host}}"]
    )
    try:
        out = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            cwd=str(ctx.root),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ("", "")
    name, _, endpoint = out.stdout.strip().partition("\t")
    return (name, endpoint.strip()) if out.returncode == 0 and endpoint.strip() else ("", "")


def _local_endpoint(endpoint: str) -> bool:
    """A unix socket, a Windows named pipe, or a loopback address: this machine."""
    if endpoint.startswith(("unix://", "npipe://")):
        return True
    try:
        host = urlsplit(endpoint).hostname or ""
    except ValueError:
        return False
    return bool(host) and _loopback(host)


def _host_of(args: ProbeInput) -> str:
    t = (args.target or "").strip()
    if args.probe == "http":
        try:
            return urlsplit(t).hostname or ""
        except ValueError:  # e.g. http://[::1]@evil/: not a host anyone can name, so not loopback
            return ""
    if args.probe == "tcp":
        return t.rsplit(":", 1)[0].strip("[]")
    return t


def plan_probe(args: ProbeInput) -> _Run:
    """The argument vector for a command probe (raises ValueError for bad parameters)."""
    n = str(args.lines)
    mac = platform.system() == "Darwin"
    p = args.probe
    if p == "disk":
        return _Run(["df", "-hP"])
    if p == "processes":
        if mac:
            return _Run(["ps", "-Ao", "pid,ppid,user,stat,%cpu,%mem,etime,comm", "-r"])
        return _Run(["ps", "-eo", "pid,ppid,user,stat,%cpu,%mem,etime,comm", "--sort=-%cpu"])
    if p == "ports":
        if mac:
            return _Run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"])
        return _Run(["ss", "-tulpn"])
    if p == "failed_units":
        return _Run(["systemctl", "--failed", "--no-pager", "--no-legend"])
    if p == "service":
        unit = _param(args.target, UNIT, "a unit name")
        return _Run(["systemctl", "status", "--no-pager", f"--lines={n}", "--", unit])
    if p == "journal":
        since, _ = _since(args.since)
        argv = ["journalctl", "--no-pager", "-o", "short-iso", "-n", n, "--since", f"-{since}"]
        if args.target:
            argv += ["-u", _param(args.target, UNIT, "a unit name")]
        else:
            argv += ["-p", "warning"]
        return _Run(argv)
    if p == "docker_ps":
        return _Run(
            ["docker", "ps", "-a", "--format", "table {{.Names}}\t{{.Status}}\t{{.Image}}\t{{.Ports}}"]
        )
    if p == "docker_logs":
        _, secs = _since(args.since)  # docker and kubectl take Go durations, which have no "d"
        name = _param(args.target, UNIT, "a container name")
        return _Run(["docker", "logs", "--timestamps", "--tail", n, "--since", f"{secs}s", "--", name])
    if p in ("k8s_pods", "k8s_events"):
        ns = (
            ["-n", _param(args.namespace, K8S_NAME, "a namespace")]
            if args.namespace
            else ["--all-namespaces"]
        )
        if p == "k8s_pods":
            return _Run(["kubectl", "get", "pods", "-o", "wide", *ns])
        return _Run(["kubectl", "get", "events", "--sort-by=.lastTimestamp", *ns])
    if p == "k8s_describe":
        pod = _param(args.target, K8S_NAME, "a pod name")
        namespace = _param(args.namespace or "default", K8S_NAME, "a namespace")
        return _Run(["kubectl", "describe", "pod", pod, "-n", namespace])
    if p == "k8s_logs":
        _, secs = _since(args.since)
        pod = _param(args.target, K8S_NAME, "a pod name")
        namespace = _param(args.namespace or "default", K8S_NAME, "a namespace")
        argv = [
            "kubectl",
            "logs",
            pod,
            "-n",
            namespace,
            f"--tail={n}",
            f"--since={secs}s",
            "--timestamps",
            "--all-containers",
        ]
        if args.previous:
            argv.append("--previous")
        return _Run(argv)
    raise ValueError(f"{p} is not a command probe")


class Probe(Tool):
    name = "probe"
    description = (
        "Run a read-only diagnostic on this machine or its services: system overview, disk, memory, "
        "processes, listening ports, systemd units and journal, Docker containers and logs, Kubernetes pods, "
        "events, describe and logs, DNS, TCP reachability, an HTTP check. Prefer it over the shell for "
        "these questions: it needs no approval (except network probes, and Docker or Kubernetes probes whose "
        "configured target is another machine) and its output is "
        "bounded. Missing tools (no kubectl, no systemd) are reported, not fatal."
    )
    Input = ProbeInput
    read_only = True

    def label(self, args: ProbeInput) -> str:
        extra = " ".join(x for x in (args.target, args.namespace and f"-n {args.namespace}") if x)
        return f"probe({args.probe}{' ' + extra if extra else ''})"

    def permission(self, args: ProbeInput, ctx: ToolContext) -> PermissionCheck:
        if args.probe in NETWORK_PROBES:
            host = _host_of(args)
            # An http probe asks every time, also on this machine: its response body goes to the model, and
            # a local service can be an unauthenticated admin endpoint (kubectl proxy, a Docker socket over
            # TCP); a GET is no promise of being harmless either. dns and tcp to loopback only report
            # whether a name resolves or a port answers, so they run without asking.
            if args.probe == "http" or not _loopback(host):
                where = "this machine" if _loopback(host) else (host or args.target)
                return PermissionCheck(
                    Decision.ASK,
                    title=f"Network check: {args.probe} {args.target}",
                    detail=f"bosun will contact {where} ({PROBE_HELP[args.probe]})"
                    + ("; the response goes to the model." if args.probe == "http" else "."),
                    subjects=[f"{args.probe} {host}"],
                    read_only=True,
                )
        if (program := CLUSTER_PROBES.get(args.probe)) is not None:
            # kubectl and docker reach whatever their configuration points at: a remote cluster's pod names,
            # events and logs would go to the model without the approval a network probe gets.
            target = cluster_target(program, ctx)
            if target is not None and not _local_endpoint(target[1]):
                name, endpoint = target
                kind = "Kubernetes" if program == "kubectl" else "Docker"
                where = f"{endpoint} ({name})" if endpoint else "a target bosun couldn't determine"
                return PermissionCheck(
                    Decision.ASK,
                    title=f"{kind} probe on {endpoint or 'an unknown target'}",
                    detail=f"bosun will run {program} against {where}; what it returns ("
                    + ("pod names, events, logs" if program == "kubectl" else "container names, logs")
                    + ") goes to the model.",
                    subjects=[f"{args.probe} {endpoint}"],
                    read_only=True,
                )
        return PermissionCheck(Decision.ALLOW, read_only=True)

    async def run(self, args: ProbeInput, ctx: ToolContext) -> ToolResult:
        try:
            if args.probe == "overview":
                text = await asyncio.to_thread(_overview, ctx.root)
            elif args.probe == "memory":
                text = await asyncio.to_thread(_memory)
            elif args.probe == "dns":
                text = await _dns(args.target)
            elif args.probe == "tcp":
                text = await _tcp(args.target)
            elif args.probe == "http":
                text = await _http(args.target)
            elif args.probe == "processes":
                # The host's table, whatever a command sandbox would show (bubblewrap gives a command a
                # process table of its own): this probe runs outside it, and says so.
                filtered = args.state is not None
                text = await _run_argv(
                    plan_probe(args).argv, ctx, limit_lines=None if filtered else args.lines
                )
                if filtered:
                    assert args.state is not None
                    text = _in_state(text, args.state, args.lines)
                text = f"{HOST_PROCESSES}\n{text}"
            else:
                plan = plan_probe(args)
                text = await _run_argv(plan.argv, ctx)
        except ValueError as e:
            return error(f"probe {args.probe}: {e}", summary="invalid parameters")
        except _Unavailable as e:
            return ToolResult(f"probe {args.probe} is not available here: {e}", summary="not available")
        except TimeoutError:  # (the program was killed; kubectl waits this long for a cluster it can't reach)
            return error(
                f"probe {args.probe} took longer than {PROBE_TIMEOUT_S:g} s and was stopped",
                summary="timed out",
            )
        lines = text.count("\n") + 1
        return ToolResult(text, summary=f"{lines} lines", preview=text[:3000])


class _Unavailable(Exception):
    pass


HOST_PROCESSES = "[processes on this host, read outside any command sandbox]"
# ps's state letter for "waiting on I/O" is D on Linux and U on macOS.
_STATE_LETTERS = {"D": ("D", "U")}


def _in_state(text: str, state: str, limit: int) -> str:
    """The processes probe's output keeping the rows whose STAT starts with ``state`` (the 4th column), at
    most ``limit`` of them, and a line that counts them: an empty answer says so instead of looking like
    nothing ran."""
    command, _, body = text.partition("\n")
    rows = body.splitlines()
    if not rows:
        return text
    head, rest = rows[0], rows[1:]
    letters = _STATE_LETTERS.get(state, (state,))
    keep = [r for r in rest if len(cols := r.split()) > 3 and cols[3].startswith(letters)]
    trailer = [r for r in rest if r.startswith("[")]  # (an exit status line)
    if keep:
        more = f", the first {limit} shown" if len(keep) > limit else ""
        count = f"[{len(keep)} process{'es' if len(keep) != 1 else ''} in state {state}{more}]"
    else:
        count = f"[no process on this host is in state {state}]"
    return "\n".join([command, head, *keep[:limit], *trailer, count])


async def _run_argv(argv: list[str], ctx: ToolContext, *, limit_lines: int | None = None) -> str:
    exe = which(argv[0], exclude=[ctx.root])
    if exe is None:
        raise _Unavailable(f"{argv[0]} is not installed (or not on PATH)")
    env = _probe_env(ctx)
    proc = await asyncio.create_subprocess_exec(
        exe,
        *argv[1:],
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(ctx.root),
        env=env,
        **group_kwargs(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT_S)
    except (TimeoutError, asyncio.CancelledError):
        await kill_tree(proc)
        raise
    text = out.decode("utf-8", "replace")
    if limit_lines is not None:
        text = "\n".join(text.splitlines()[: limit_lines + 1])
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT] + f"\n[... cut at {MAX_OUTPUT:,} characters ...]"
    status = "" if proc.returncode == 0 else f"\n[exit code {proc.returncode}]"
    return f"$ {' '.join(argv)}\n{text.rstrip()}{status}"


def _overview(root: Path) -> str:
    rows = [
        f"host: {platform.node()}  os: {platform.system()} {platform.release()} ({platform.machine()})",
        f"cpus: {os.cpu_count()}",
    ]
    with contextlib.suppress(OSError, AttributeError):
        l1, l5, l15 = os.getloadavg()
        rows.append(f"load: {l1:.2f} {l5:.2f} {l15:.2f} (1/5/15 min)")
    up = Path("/proc/uptime")
    if up.is_file():
        with contextlib.suppress(OSError, ValueError):
            secs = float(up.read_text().split()[0])
            rows.append(f"uptime: {timedelta(seconds=int(secs))}")
    rows.append(_memory())
    for mount in dict.fromkeys(["/", str(root)]):
        with contextlib.suppress(OSError):
            du = shutil.disk_usage(mount)
            rows.append(
                f"disk {mount}: {du.used / du.total:.0%} used, {du.free / 2**30:.1f} GiB free of {du.total / 2**30:.1f}"
            )
    return "\n".join(rows)


def _memory() -> str:
    info = Path("/proc/meminfo")
    if not info.is_file():
        return "memory: /proc/meminfo is not available on this system (use probe processes)"
    vals: dict[str, int] = {}
    with contextlib.suppress(OSError, ValueError):
        for line in info.read_text().splitlines():
            key, _, rest = line.partition(":")
            vals[key] = int(rest.split()[0])
    total, avail = vals.get("MemTotal", 0), vals.get("MemAvailable", 0)
    st, sf = vals.get("SwapTotal", 0), vals.get("SwapFree", 0)
    if not total:
        return "memory: unknown"
    gib = 1024 * 1024
    return (
        f"memory: {(total - avail) / total:.0%} used, {avail / gib:.1f} GiB available of {total / gib:.1f}"
        + (f"; swap {(st - sf) / gib:.1f} of {st / gib:.1f} GiB used" if st else "; no swap")
    )


async def _dns(target: str | None) -> str:
    host = (target or "").strip()
    if not host or host.startswith("-") or len(host) > 253:
        raise ValueError("dns needs a host name")
    t0 = time.monotonic()
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except socket.gaierror as e:
        return f"{host}: does not resolve ({e.strerror or e})"
    addrs = sorted({str(i[4][0]) for i in infos})
    return f"{host} -> {', '.join(addrs)}  ({(time.monotonic() - t0) * 1000:.0f} ms)"


async def _tcp(target: str | None) -> str:
    t = (target or "").strip()
    host, sep, port = t.rpartition(":")
    if not sep or not port.isdigit() or not 0 < int(port) < 65536 or not host:
        raise ValueError("tcp needs host:port")
    host = host.strip("[]")
    t0 = time.monotonic()
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, int(port)), 8)
    except (OSError, TimeoutError) as e:
        return f"{host}:{port}: cannot connect ({type(e).__name__}: {e}) after {(time.monotonic() - t0) * 1000:.0f} ms"
    w.close()
    with contextlib.suppress(Exception):
        await w.wait_closed()
    return f"{host}:{port}: connected in {(time.monotonic() - t0) * 1000:.0f} ms"


async def _http(target: str | None) -> str:
    import httpx2

    url = (target or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("http needs an http:// or https:// URL")
    t0 = time.monotonic()
    data = b""
    try:
        async with (
            httpx2.AsyncClient(timeout=10, follow_redirects=False) as client,
            client.stream("GET", url, headers={"User-Agent": "bosun-probe"}) as r,
        ):
            async for chunk in r.aiter_bytes():  # only the start of the body is read: a hard byte cap
                data += chunk
                if len(data) >= HTTP_BODY_MAX:
                    break
    except httpx2.HTTPError as e:
        return f"GET {url}: failed ({type(e).__name__}: {e}) after {(time.monotonic() - t0) * 1000:.0f} ms"
    ms = (time.monotonic() - t0) * 1000
    keep = ("content-type", "content-length", "server", "location", "cache-control", "retry-after", "date")
    headers = "\n".join(f"  {k}: {v}" for k, v in r.headers.items() if k.lower() in keep)
    try:
        body = data[:HTTP_BODY_MAX].decode(r.encoding or "utf-8", "replace")[:2000]
    except LookupError:  # a charset Python doesn't know
        body = data[:HTTP_BODY_MAX].decode("utf-8", "replace")[:2000]
    return f"GET {url}\nstatus: {r.status_code} {r.reason_phrase}  ({ms:.0f} ms)\nheaders:\n{headers}\nbody (start):\n{body}"


# ---------------------------------------------------------------------------- log_search

_LEVELS = {
    "error": re.compile(r"\b(error|err|fatal|crit(ical)?|panic|exception|traceback|fail(ed|ure)?)\b", re.I),
    "warning": re.compile(
        r"\b(warn(ing)?|error|err|fatal|crit(ical)?|panic|exception|traceback|fail(ed|ure)?)\b", re.I
    ),
}
_TS = [
    (re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:[.,]\d+)?(Z|[+-]\d{2}:?\d{2})?"), "iso"),
    (re.compile(r"^([A-Z][a-z]{2}) +(\d{1,2}) (\d{2}:\d{2}:\d{2})"), "syslog"),
]
_MONTHS = {
    m: i
    for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1
    )
}
_NORMALIZE = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<time>"),
    (re.compile(r"\"[^\"]{0,200}\"|'[^']{0,200}'"), '"…"'),
    (re.compile(r"\d+(?:\.\d+)?"), "#"),
]
READ_TAIL = 20 * 1024 * 1024  # bytes read from the end of each file
MATCH_LINE_MAX = 8192  # characters of each line the pattern is tried on
SEARCH_DEADLINE = 30.0  # seconds a search with the model's own pattern may take, in its worker process
GZ_MAX = 512 * 1024 * 1024  # stop inflating a .gz past this (its tail is then the tail of what was read)


def _parse_ts(line: str, year: int) -> float | None:
    for rx, kind in _TS:
        m = rx.search(line[:64])
        if not m:
            continue
        try:
            if kind == "iso":
                tz = m[3]
                stamp = f"{m[1]}T{m[2]}" + (
                    "+00:00" if tz in (None, "Z") else tz if ":" in tz else f"{tz[:3]}:{tz[3:]}"
                )
                dt = datetime.fromisoformat(stamp)
                if tz is None:  # no zone written: the machine's local time
                    dt = datetime.fromisoformat(f"{m[1]}T{m[2]}").astimezone()
                return dt.timestamp()
            month = _MONTHS.get(m[1])
            if month is None:
                return None
            return (
                datetime.strptime(f"{year}-{month:02d}-{int(m[2]):02d} {m[3]}", "%Y-%m-%d %H:%M:%S")
                .astimezone()
                .timestamp()
            )
        except ValueError:
            return None
    return None


def signature(line: str) -> str:
    """A log line with its variable parts (numbers, ids, addresses, times, quoted values) replaced."""
    s = line.strip()
    for rx, repl in _NORMALIZE:
        s = rx.sub(repl, s)
    return " ".join(s.split())[:240]


class LogSearchInput(BaseModel):
    path: str = Field(
        description="A log file (plain or .gz) or a directory of them (searched one level deep)."
    )
    pattern: str | None = Field(None, description="Regular expression a line must match (case-insensitive).")
    level: Literal["any", "warning", "error"] = Field(
        "error", description="Keep only lines that look like this level or worse."
    )
    since: str | None = Field(
        None, description="Only lines with a timestamp in this window, e.g. 30m, 6h, 2d."
    )
    top: int = Field(15, ge=1, le=100, description="How many recurring messages to list.")
    recent: int = Field(
        20, ge=0, le=200, description="How many of the latest matching lines to show verbatim."
    )


@dataclass
class _Group:
    count: int = 0
    first: float | None = None
    last: float | None = None
    sample: str = ""


class LogSearch(Tool):
    name = "log_search"
    description = (
        "Search log files and group the matching lines into recurring messages (numbers, ids, addresses and "
        "times normalised), with counts and first/last seen. Use it to answer what is failing, how often and "
        "since when, before reading raw logs. Reads plain and .gz logs; looks at the last 20 MB of each file."
    )
    Input = LogSearchInput
    read_only = True
    rule_kind = "path"

    def _target(self, args: LogSearchInput, ctx: ToolContext) -> Path:
        return ctx.resolve(args.path)

    @staticmethod
    def _roots(ctx: ToolContext) -> list[Path]:
        """Where logs may be read without asking: the workspace and the pack's log directories."""
        from bosun.tools.fs import workspace_roots

        pack = ctx.services.pack
        log_dirs = []
        for raw in pack.spec.log_dirs if pack is not None else []:
            # Resolved as the target is: on Windows a drive-less "/var/log" belongs to the project's drive,
            # not to whatever drive the process happens to run from.
            with contextlib.suppress(ValueError):
                log_dirs.append(ctx.resolve(raw))
        return [*workspace_roots(ctx.root, ctx.settings), *log_dirs]

    def permission(self, args: LogSearchInput, ctx: ToolContext) -> PermissionCheck:
        try:
            p = self._target(args, ctx)  # resolved: a symlink is judged by where it points
        except ValueError as e:
            return PermissionCheck(Decision.DENY, reason=str(e))
        secret = ctx.settings.permissions.protect_secrets and looks_secret(p)
        if not secret and any(is_within(p, r) for r in self._roots(ctx)):
            return PermissionCheck(Decision.ALLOW, subjects=[str(p)], read_only=True)
        return PermissionCheck(
            Decision.ASK,
            title=f"Search logs in {display_path(p, ctx.root)}",
            detail="This is outside the project and the pack's log directories"
            + (", and looks like it may hold secrets." if secret else "."),
            subjects=[str(p)],
            read_only=True,
        )

    def label(self, args: LogSearchInput) -> str:
        return f"log_search({args.path}{' /' + args.pattern + '/' if args.pattern else ''})"

    async def run(self, args: LogSearchInput, ctx: ToolContext) -> ToolResult:
        try:
            if args.pattern:  # the structure here (parsing only); measured and run in a killable worker below
                regexsafe.check(args.pattern, re.I)
            window = _since(args.since)[1] if args.since else None
        except (re.error, ValueError) as e:
            return error(f"log_search: {e}", summary="invalid parameters")
        target = self._target(args, ctx)
        if target.is_dir():
            # The directory was approved, not whatever its entries link to: each file is judged by its
            # real path, so a link that leaves the allowed roots or names a secret file is skipped.
            allowed = [target, *self._roots(ctx)]
            picked: list[Path] = []
            for f in target.iterdir():
                real = f.resolve()
                if not real.is_file() or looks_secret(f) or looks_secret(real):
                    continue
                if f.is_symlink() and not any(is_within(real, r) for r in allowed):
                    continue
                picked.append(real)
            files = sorted(picked, key=lambda f: f.stat().st_mtime, reverse=True)[:40]
        elif target.is_file():
            files = [target]
        else:
            return error(f"No such file or directory: {args.path}", summary="not found")
        if not args.pattern:  # fixed patterns only: a thread will do
            return await asyncio.to_thread(self._scan, files, None, args, window, ctx.root)
        # The model's own pattern runs in a separate process with a wall-clock deadline, killed when the
        # deadline passes (or the turn is interrupted): Python can't stop a regex inside this process.
        status, value = await regexsafe.run_async(
            _search_worker, (files, args.pattern, args, window, ctx.root), SEARCH_DEADLINE
        )
        if status == "ok":
            return value  # type: ignore[no-any-return]
        if status == "timeout":
            return error(
                f"log_search: stopped after {SEARCH_DEADLINE:g} s. Use a simpler pattern, or search fewer or "
                "smaller files.",
                summary="stopped at the time limit",
            )
        return error(
            f"log_search: {value}", summary="invalid parameters" if status == "refused" else "failed"
        )

    def _scan(
        self,
        files: list[Path],
        rx: re.Pattern[str] | None,
        args: LogSearchInput,
        window: int | None,
        root: Path,
    ) -> ToolResult:
        level = _LEVELS.get(args.level)
        cutoff = time.time() - window if window else None
        year = datetime.now(UTC).year
        groups: dict[str, _Group] = {}
        recent: list[str] = []
        scanned = matched = undated = 0
        read_errors: list[str] = []
        for f in files:
            try:
                lines = _tail_lines(f)
            except OSError as e:
                read_errors.append(f"{display_path(f, root)}: {e}")
                continue
            for line in lines:
                scanned += 1
                if level is not None and not level.search(line):
                    continue
                if rx is not None and not rx.search(line[:MATCH_LINE_MAX]):
                    continue
                ts = _parse_ts(line, year)
                if cutoff is not None:
                    if ts is None:
                        undated += 1
                        continue
                    if ts < cutoff:
                        continue
                matched += 1
                g = groups.setdefault(signature(line), _Group())
                g.count += 1
                if ts is not None:
                    g.first = ts if g.first is None else min(g.first, ts)
                    g.last = ts if g.last is None else max(g.last, ts)
                if not g.sample:
                    g.sample = line.strip()[:400]
                recent.append(line.rstrip()[:400])
                if len(recent) > args.recent:
                    recent.pop(0)
        when = lambda t: datetime.fromtimestamp(t).strftime("%m-%d %H:%M:%S") if t else "?"  # noqa: E731
        out = [
            f"Scanned {scanned:,} lines in {len(files)} file(s); {matched:,} matched"
            + (f" (level {args.level})" if args.level != "any" else "")
            + (f", window {args.since}" if args.since else "")
            + (f"; {undated:,} lines had no timestamp and were skipped" if undated else "")
            + "."
        ]
        if groups:
            out.append(f"\nTop recurring messages ({min(args.top, len(groups))} of {len(groups)}):")
            for i, (sig, g) in enumerate(sorted(groups.items(), key=lambda kv: -kv[1].count)[: args.top], 1):
                out.append(
                    f"{i:>2}. ×{g.count:<6} first {when(g.first)}  last {when(g.last)}\n    {g.sample}"
                )
                if sig != g.sample:
                    out.append(f"    pattern: {sig}")
        if recent:
            out.append(f"\nLatest {len(recent)} matching lines:")
            out += [f"  {r}" for r in recent]
        if read_errors:
            out.append("\nCould not read: " + "; ".join(read_errors))
        top = max(groups.values(), key=lambda g: g.count).count if groups else 0
        return ToolResult(
            "\n".join(out),
            summary=f"{matched:,} matches, {len(groups)} distinct" + (f", top ×{top}" if top else ""),
            preview="\n".join(out[:12]),
        )


def _search_worker(
    files: list[Path], pattern: str, args: LogSearchInput, window: int | None, root: Path
) -> ToolResult:
    """In the worker process: measure the model's pattern, then search with it."""
    regexsafe.measure(pattern, re.I)  # ValueError (reported as refused) if it is slow on hostile input
    return LogSearch()._scan(files, re.compile(pattern, re.I), args, window, root)


def _tail_lines(path: Path) -> list[str]:
    """The last READ_TAIL bytes of a (possibly gzipped) log, as lines."""
    if path.suffix == ".gz":
        chunks: deque[bytes] = deque()
        held = 0
        with gzip.open(path, "rb") as g:
            inflated = 0
            while inflated < GZ_MAX and (chunk := g.read(1 << 20)):  # a gzip bomb costs bounded time
                inflated += len(chunk)
                chunks.append(chunk)
                held += len(chunk)
                while held - len(chunks[0]) >= READ_TAIL:  # keep only what the tail needs
                    held -= len(chunks.popleft())
        data = b"".join(chunks)[-READ_TAIL:]
        if held > READ_TAIL:
            data = data.split(b"\n", 1)[-1]
    else:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - READ_TAIL))
            data = f.read()
            if size > READ_TAIL:
                data = data.split(b"\n", 1)[-1]  # drop the partial first line
    return data.decode("utf-8", "replace").splitlines()
