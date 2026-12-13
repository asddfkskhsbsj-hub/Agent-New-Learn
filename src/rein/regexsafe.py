"""Regular expressions from outside rein (a pack's redaction patterns, the model's log_search pattern).

Python's ``re`` backtracks and can't be interrupted, and cancelling ``asyncio.to_thread`` doesn't stop
the thread. So nothing here ever runs such a pattern in rein's own process before it has been measured,
and the measurement itself runs where it can be stopped:

1. The structure, checked by parsing only (no matching, so it can't hang): no backreferences, no
   repetition inside repetition, no alternation inside a repetition (``(a|aa){0,500}`` backtracks
   exponentially even though it is bounded), no unbounded repetition inside a lookaround, and at most two
   open-ended repetitions (``*``, ``+``, ``{n,}``).
2. A measurement in a separate process with a wall-clock deadline (:func:`validate`, run in
   ``rein._regexworker``): the pattern runs
   on hostile inputs of growing length and must stay fast and grow no faster than its input. The process
   is killed when the deadline passes, so a pattern the structure check missed is refused, not waited on.
3. Work on real input that must be bounded in time (a log search with a pattern) runs in such a process
   too, with its own deadline (:func:`run_async`).

rein's own detectors (``rein.redact``) are linear by construction and timed in the tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import pickle
import re
import re._constants as _c
import re._parser as _p
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any

MAX_LENGTH = 500  # characters of pattern
MAX_UNBOUNDED = 2  # open-ended repetitions per pattern
PROBE_BUDGET = 0.05  # seconds per probe; a linear pattern takes well under a millisecond on these
VALIDATE_DEADLINE = 10.0  # seconds for measuring a set of patterns, the worker's start included
_UNITS = ["a", "a.", "a-", "1 ", "aA1_-. ", "\t", "x" * 60 + "\n", "a@", "=", "0", "ab", "a b", "aa b"]
_LENGTHS = [64, 256, 1024, 2048, 8192]
_RETRIES = 4  # re-measurements of a check that trips (see measure)
_REPEATS = {_c.MAX_REPEAT, _c.MIN_REPEAT, _c.POSSESSIVE_REPEAT}
_verdicts: dict[tuple[str, int], str | None] = {}  # measured patterns, so each is measured once per process


class _Walk:
    def __init__(self) -> None:
        self.unbounded = 0

    def run(self, items: Any, *, in_repeat: bool, in_look: bool) -> str | None:
        for op, av in items:
            if op in (_c.GROUPREF, _c.GROUPREF_EXISTS):
                return "backreferences are not allowed"
            if op in _REPEATS:
                _lo, hi, sub = av
                many = hi > 1
                unbounded = hi == _c.MAXREPEAT
                if many and in_repeat:
                    return "a repetition inside a repetition (like (a+)+) can take exponential time"
                if unbounded and in_look:
                    return "an unbounded repetition inside a lookaround is too slow"
                if unbounded:
                    self.unbounded += 1
                    if self.unbounded > MAX_UNBOUNDED:
                        return f"more than {MAX_UNBOUNDED} open-ended repetitions (*, +, {{n,}}) can be very slow"
                if why := self.run(sub, in_repeat=in_repeat or many, in_look=in_look):
                    return why
            elif op == _c.BRANCH:
                if in_repeat:
                    return "alternatives inside a repetition (like (a|aa){0,500}) can take exponential time"
                for alt in av[1]:
                    if why := self.run(alt, in_repeat=in_repeat, in_look=in_look):
                        return why
            elif op in (_c.SUBPATTERN, _c.ATOMIC_GROUP):
                sub = av[-1] if op == _c.SUBPATTERN else av
                if why := self.run(sub, in_repeat=in_repeat, in_look=in_look):
                    return why
            elif op in (_c.ASSERT, _c.ASSERT_NOT):
                if why := self.run(av[1], in_repeat=in_repeat, in_look=True):
                    return why
        return None


def check(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """The compiled pattern if its structure is safe, else ValueError saying why. Parses only: never
    matches, so it can't hang. A pattern must also pass :func:`validate` before it runs in this process."""
    if len(pattern) > MAX_LENGTH:
        raise ValueError(f"pattern longer than {MAX_LENGTH} characters")
    try:
        compiled = re.compile(pattern, flags)
        tree = _p.parse(pattern, flags)
    except re.error as e:
        raise ValueError(f"invalid regular expression: {e}") from e
    if why := _Walk().run(tree.data, in_repeat=False, in_look=False):
        raise ValueError(f"unsafe regular expression: {why}")
    return compiled


def measure(pattern: str, flags: int = 0) -> None:
    """Time the pattern on hostile inputs (ValueError if slow). Only ever called in a worker process.

    A run the scheduler interrupts only takes longer, so a check that trips is re-measured and the
    fastest run counts: on a busy machine one run can take milliseconds more than the pattern needs."""
    compiled = check(pattern, flags)

    def seconds(probe: str) -> float:
        t0 = time.perf_counter()
        for _ in compiled.finditer(probe):
            pass
        return time.perf_counter() - t0

    def grows(took: dict[int, float]) -> bool:
        # 4x the input: a linear pattern takes ~4x the time; well beyond that, it grows faster than its input
        return took[8192] > 0.002 and took[8192] > 10 * max(took[2048], 0.0002)

    for unit in _UNITS:
        probes = {n: (unit * (n // len(unit) + 1))[:n] for n in _LENGTHS}
        took: dict[int, float] = {}
        for n in _LENGTHS:  # growing: a slow pattern is caught on a short input, before a long one runs
            took[n] = seconds(probes[n])
            for _ in range(_RETRIES):
                if took[n] <= PROBE_BUDGET or took[n] > 10 * PROBE_BUDGET:  # (no pause is that long)
                    break
                took[n] = min(took[n], seconds(probes[n]))
            if took[n] > PROBE_BUDGET:
                raise ValueError("unsafe regular expression: it is slow on long repetitive input")
        for _ in range(_RETRIES):
            if not grows(took):
                break
            for n in (2048, 8192):
                took[n] = min(took[n], seconds(probes[n]))
        if grows(took):
            raise ValueError("unsafe regular expression: its time grows faster than its input")


def _measure_all(patterns: list[str], flags: int) -> list[str | None]:
    out: list[str | None] = []
    for p in patterns:
        try:
            measure(p, flags)
            out.append(None)
        except ValueError as e:
            out.append(str(e))
    return out


def validate(
    patterns: list[str], flags: int = 0, deadline: float = VALIDATE_DEADLINE
) -> dict[str, str | None]:
    """pattern -> None (safe) or why it is refused. Structure here; timing in a worker that is killed
    at the deadline (then every pattern still unmeasured is refused)."""
    out: dict[str, str | None] = {}
    todo: list[str] = []
    for p in dict.fromkeys(patterns):
        if (p, flags) in _verdicts:
            out[p] = _verdicts[(p, flags)]
            continue
        try:
            check(p, flags)
            todo.append(p)
        except ValueError as e:
            out[p] = _verdicts[(p, flags)] = str(e)
    if todo:
        status, value = run_sync(_measure_all, (todo, flags), deadline)
        for i, p in enumerate(todo):
            if status == "ok":
                verdict = value[i]
            elif status == "timeout":
                verdict = f"unsafe regular expression: checking it took longer than {deadline:g} s"
            else:
                verdict = f"could not check the pattern: {value}"
            out[p] = verdict
            if status != "error":  # (a worker that failed to start says nothing about the pattern)
                _verdicts[(p, flags)] = verdict
    return out


# ---------------------------------------------------------------------------- killable workers

# A fresh interpreter with -P (the working directory, possibly an untrusted project, is not importable),
# not multiprocessing: spawn re-runs the parent's __main__, which breaks rein embedded in other programs.
# A frozen build (rein-desktop, PyInstaller) has no interpreter to run -m with: its own executable is the
# worker when given WORKER_FLAG (rein.desktop).
WORKER_FLAG = "--rein-regex-worker"
_WORKER = (
    [sys.executable, WORKER_FLAG]
    if getattr(sys, "frozen", False)
    else [sys.executable, "-P", "-m", "rein._regexworker"]
)


def _payload(fn: Callable[..., Any], args: tuple[Any, ...]) -> bytes:
    return pickle.dumps((fn.__module__, fn.__name__, args))


def _answer(out: bytes) -> tuple[str, Any]:
    try:
        status, value = pickle.loads(out)  # (our own worker's reply)
    except Exception:  # (an empty or cut-off reply: the worker died)
        return ("error", "the worker stopped without an answer")
    return status, value


def run_sync(fn: Callable[..., Any], args: tuple[Any, ...], deadline: float) -> tuple[str, Any]:
    """("ok", result) | ("refused", why) | ("error", why) | ("timeout", None). ``fn`` must be a module-level
    function; the worker is killed when the deadline passes."""
    try:
        done = subprocess.run(
            _WORKER,
            input=_payload(fn, args),
            capture_output=True,
            timeout=deadline,
            cwd=tempfile.gettempdir(),
            check=False,
        )
    except subprocess.TimeoutExpired:  # (subprocess.run has killed it)
        return ("timeout", None)
    except OSError as e:
        return ("error", f"could not start the worker: {e}")
    return _answer(done.stdout)


async def run_async(fn: Callable[..., Any], args: tuple[Any, ...], deadline: float) -> tuple[str, Any]:
    """run_sync without blocking the event loop; cancelling it (an interrupted turn) kills the worker."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *_WORKER,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=tempfile.gettempdir(),
        )
    except OSError as e:
        return ("error", f"could not start the worker: {e}")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(_payload(fn, args)), deadline)
    except TimeoutError:
        return ("timeout", None)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
    return _answer(out)
