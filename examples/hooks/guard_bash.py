"""Example PreToolUse hook: block shell commands that touch protected paths or production.

Register it in .bosun/config.toml:

    [[hooks]]
    event = "PreToolUse"
    matcher = "^bash$"
    command = "python examples/hooks/guard_bash.py"

Contract: the event arrives as JSON on stdin. Exit 2 blocks the call and the text
on stderr is shown to the model as the reason; exit 0 lets it proceed (stdout may
carry {"decision": "approve"} to skip the approval prompt).
"""

from __future__ import annotations

import json
import re
import sys

PROTECTED = [r"\bterraform\s+(apply|destroy)\b", r"--context[= ]prod", r"\bkubectl\b.*\bprod", r"\.git/"]
AUTO_APPROVE = [r"^\s*(make|npm|pnpm)\s+(test|lint)\b"]


def main() -> int:
    event = json.load(sys.stdin)
    command = event.get("tool_input", {}).get("command", "")
    for pattern in PROTECTED:
        if re.search(pattern, command):
            print(
                f"Blocked by project policy (matches {pattern!r}). Ask a human to run this.", file=sys.stderr
            )
            return 2
    if any(re.search(p, command) for p in AUTO_APPROVE):
        print(json.dumps({"decision": "approve"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
