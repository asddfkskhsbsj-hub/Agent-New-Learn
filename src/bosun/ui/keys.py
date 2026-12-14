"""Key watcher active while the agent works: Esc / Ctrl+C interrupt, typed text is queued.

The terminal is put into raw mode (no echo, no line buffering, no SIGINT), so
Ctrl+C arrives as a key instead of killing the process. Output processing is
untouched, so rich can keep drawing. A lone Esc is ambiguous with the start of
an escape sequence; prompt_toolkit's parser resolves it when we flush after a
short delay.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Callable

from prompt_toolkit.input import Input, create_input
from prompt_toolkit.keys import Keys


class KeyWatcher:
    def __init__(
        self, on_interrupt: Callable[[], None], on_typed: Callable[[str], None] | None = None
    ) -> None:
        self.on_interrupt = on_interrupt
        self.on_typed = on_typed
        self.buffer = ""
        self._input: Input | None = None
        self._stack: contextlib.ExitStack | None = None
        self._flush_handle: asyncio.TimerHandle | None = None

    @property
    def enabled(self) -> bool:
        return sys.stdin is not None and sys.stdin.isatty()

    def start(self) -> None:
        if not self.enabled or self._stack is not None:
            return
        inp = self._input = create_input()
        stack = contextlib.ExitStack()
        stack.enter_context(inp.raw_mode())
        stack.enter_context(inp.attach(self._ready))
        self._stack = stack

    def stop(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        if self._stack is not None:
            self._stack.close()
            self._stack = None
        if self._input is not None:
            with contextlib.suppress(Exception):
                self._input.close()
            self._input = None

    pause = stop
    resume = start

    def __enter__(self) -> KeyWatcher:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _ready(self) -> None:
        if self._input is None:
            return
        self._handle(self._input.read_keys())
        if self._flush_handle is not None:
            self._flush_handle.cancel()
        self._flush_handle = asyncio.get_running_loop().call_later(0.06, self._flush)

    def _flush(self) -> None:
        self._flush_handle = None
        if self._input is not None:
            self._handle(self._input.flush_keys())

    def _handle(self, keys: list) -> None:  # type: ignore[type-arg]
        for kp in keys:
            if kp.key in (Keys.Escape, Keys.ControlC):
                self.on_interrupt()
            elif kp.key in (Keys.Backspace, Keys.ControlH):
                self.buffer = self.buffer[:-1]
            elif kp.key in (Keys.ControlJ, Keys.ControlM, Keys.Enter):
                self.buffer += "\n" if self.buffer else ""
            elif isinstance(kp.key, str) and len(kp.key) == 1 and kp.key.isprintable():
                self.buffer += kp.key
            elif kp.key == Keys.BracketedPaste:
                self.buffer += kp.data
            else:
                continue
            if self.on_typed is not None:
                self.on_typed(self.buffer)
