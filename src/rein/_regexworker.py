"""The worker process for rein.regexsafe: runs one function on a pickled call and pickles the answer.

Started as ``python -P -m rein._regexworker`` (``-P``: the working directory is not put on the import
path, so a project folder can't shadow rein's modules), fed ``(module, function, args)`` on stdin, and
killed by the parent when its deadline passes. Only rein starts it, with its own payload.
"""

from __future__ import annotations

import importlib
import pickle
import sys


def main() -> None:
    module, name, args = pickle.load(sys.stdin.buffer)
    fn = getattr(importlib.import_module(module), name)
    try:
        out: tuple[str, object] = ("ok", fn(*args))
    except ValueError as e:
        out = ("refused", str(e))
    except BaseException as e:  # reported to the parent rather than lost
        out = ("error", f"{type(e).__name__}: {e}")
    sys.stdout.buffer.write(pickle.dumps(out))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
