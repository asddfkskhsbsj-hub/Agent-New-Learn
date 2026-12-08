"""Regular expressions from outside rein (a pack's redaction patterns, the model's log_search pattern)
are checked before they run, because Python's ``re`` backtracks and can't be interrupted.

Two checks. The structure: no backreferences, no repetition inside repetition, no alternation inside an
unbounded repetition, no unbounded repetition inside a lookaround (each of these can take exponential
time), and at most two open-ended repetitions in all (``*``, ``+``, ``{n,}``), which bounds the worst
case at cubic. Then a measurement on hostile inputs of growing length (64 to 2,048 characters), stopping at
the first that is slow: this catches the quadratic and cubic cases the structure still allows (``\\w+\\w+x``
on a long word) after a fraction of a second, never after minutes. A pattern that fails is refused with the
reason. (rein's own detectors are linear by construction and timed in the tests.)
"""

from __future__ import annotations

import re
import re._constants as _c
import re._parser as _p
import time
from typing import Any

MAX_LENGTH = 500  # characters of pattern
MAX_UNBOUNDED = 2  # open-ended repetitions per pattern
PROBE_BUDGET = 0.05  # seconds per probe; a linear pattern takes well under a millisecond on these
_UNITS = ["a", "a.", "a-", "1 ", "aA1_-. ", "\t", "x" * 60 + "\n", "a@", "=", "0", "ab", "a b"]
_LENGTHS = [64, 256, 1024, 2048]
_REPEATS = {_c.MAX_REPEAT, _c.MIN_REPEAT, _c.POSSESSIVE_REPEAT}


class _Walk:
    def __init__(self) -> None:
        self.unbounded = 0

    def run(self, items: Any, *, in_repeat: bool, in_unbounded: bool, in_look: bool) -> str | None:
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
                why = self.run(
                    sub, in_repeat=in_repeat or many, in_unbounded=in_unbounded or unbounded, in_look=in_look
                )
                if why:
                    return why
            elif op == _c.BRANCH:
                if in_unbounded:
                    return (
                        "alternatives inside an unbounded repetition (like (a|ab)*) can take exponential time"
                    )
                for alt in av[1]:
                    if why := self.run(alt, in_repeat=in_repeat, in_unbounded=in_unbounded, in_look=in_look):
                        return why
            elif op in (_c.SUBPATTERN, _c.ATOMIC_GROUP):
                sub = av[-1] if op == _c.SUBPATTERN else av
                if why := self.run(sub, in_repeat=in_repeat, in_unbounded=in_unbounded, in_look=in_look):
                    return why
            elif op in (_c.ASSERT, _c.ASSERT_NOT):
                if why := self.run(av[1], in_repeat=in_repeat, in_unbounded=in_unbounded, in_look=True):
                    return why
        return None


def check(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """The compiled pattern, or ValueError saying why it is refused."""
    if len(pattern) > MAX_LENGTH:
        raise ValueError(f"pattern longer than {MAX_LENGTH} characters")
    try:
        compiled = re.compile(pattern, flags)
        tree = _p.parse(pattern, flags)
    except re.error as e:
        raise ValueError(f"invalid regular expression: {e}") from e
    if why := _Walk().run(tree.data, in_repeat=False, in_unbounded=False, in_look=False):
        raise ValueError(f"unsafe regular expression: {why}")
    for unit in _UNITS:
        for n in _LENGTHS:  # growing: a slow pattern is caught on a short input, before a long one hangs
            probe = (unit * (n // len(unit) + 1))[:n]
            t0 = time.perf_counter()
            for _ in compiled.finditer(probe):
                pass
            if time.perf_counter() - t0 > PROBE_BUDGET:
                raise ValueError("unsafe regular expression: it is slow on long repetitive input")
    return compiled
