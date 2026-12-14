"""Regular expressions from outside bosun: refused by structure, measured in a worker, killed at a deadline."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "pattern",
    [r"(a+)+$", r"(a|ab)*c", r"(?:a|aa){0,500}z", r"(\w)\1", r"(?=a+)b", r".*a.*b.*c", r"(?:x+y?)+"],
)
def test_unsafe_structures_are_refused_without_matching(pattern: str) -> None:
    import time

    from bosun.regexsafe import check

    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="unsafe regular expression"):
        check(pattern)  # parsing only: never runs the pattern, so it can't hang
    assert time.perf_counter() - t0 < 0.5


def test_slow_patterns_are_measured_in_a_worker_and_refused() -> None:
    import time

    from bosun.regexsafe import validate

    t0 = time.perf_counter()
    verdicts = validate([r"\w+\w+x", r"\d+\d+z", r"MID-(?P<v>[0-9]{8})"])
    assert "slow" in (verdicts[r"\w+\w+x"] or "") and "slow" in (verdicts[r"\d+\d+z"] or "")
    assert verdicts[r"MID-(?P<v>[0-9]{8})"] is None
    assert time.perf_counter() - t0 < 30


def test_a_worker_past_its_deadline_is_killed() -> None:
    import time

    from bosun.regexsafe import run_sync

    t0 = time.perf_counter()
    assert run_sync(time.sleep, (60,), 1.0) == ("timeout", None)
    assert time.perf_counter() - t0 < 10  # killed at the deadline, not after 60 s


async def test_an_async_worker_is_killed_at_its_deadline_or_on_interrupt_and_the_loop_stays_free() -> None:
    import time

    from bosun.regexsafe import run_async

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    t = asyncio.create_task(ticker())
    t0 = time.perf_counter()
    assert await run_async(time.sleep, (60,), 1.0) == ("timeout", None)
    assert time.perf_counter() - t0 < 10 and ticks > 20  # the loop kept running meanwhile
    job = asyncio.create_task(run_async(time.sleep, (60,), 60))
    await asyncio.sleep(0.5)
    t0 = time.perf_counter()
    job.cancel()  # an interrupted turn
    with pytest.raises(asyncio.CancelledError):
        await job
    assert time.perf_counter() - t0 < 10
    t.cancel()


@pytest.mark.parametrize(
    ("length", "stall", "times", "refused"),
    [
        (8192, 0.005, 1, None),  # one run interrupted: the growth check re-measures
        (8192, 0.005, 1000, "grows faster"),  # every run that slow: the pattern itself is
        (256, 0.06, 1, None),  # one run over the per-probe budget
        (256, 0.06, 1000, "slow on long repetitive input"),
    ],
)
def test_a_run_the_machine_interrupts_does_not_refuse_a_linear_pattern(
    monkeypatch: pytest.MonkeyPatch, length: int, stall: float, times: int, refused: str | None
) -> None:
    import re
    import time

    from bosun import regexsafe

    class Stalling:  # the pattern, with `times` of its runs on `length` characters taking `stall` longer
        def __init__(self, pattern: str) -> None:
            self.compiled, self.left = re.compile(pattern), times

        def finditer(self, text: str):  # type: ignore[no-untyped-def]
            if len(text) == length and self.left:
                self.left -= 1
                time.sleep(stall)
            return self.compiled.finditer(text)

    monkeypatch.setattr(regexsafe, "check", lambda pattern, flags=0: Stalling(pattern))
    if refused is None:
        regexsafe.measure(r"MID-(?P<v>[0-9]{8})")
    else:
        with pytest.raises(ValueError, match=refused):
            regexsafe.measure(r"MID-(?P<v>[0-9]{8})")


def test_ordinary_patterns_and_the_builtin_packs_pass() -> None:
    from bosun.packs import resolve_pack
    from bosun.regexsafe import check

    for pattern in (r"MID-(?P<v>[0-9]{8})", r"(?i)error.*timeout", r"\bERROR\b", r"(?:foo|bar)\s+\d{1,5}"):
        check(pattern)  # (an alternation outside any repetition is fine)
    for name in ("ops", "finance", "healthcare"):  # their patterns go through the same validator
        assert resolve_pack(name, None, trusted=False) is not None


def test_a_pack_with_an_unsafe_redaction_pattern_does_not_load(tmp_path: Path) -> None:
    from bosun.packs import load_pack

    d = tmp_path / "bad"
    d.mkdir()
    (d / "pack.toml").write_text(
        'name = "bad"\ntitle = "Bad"\nredact_patterns = [{ name = "x", regex = "(a+)+$" }]\n'
    )
    with pytest.raises(ValueError, match="unsafe"):
        load_pack(d, "user")
