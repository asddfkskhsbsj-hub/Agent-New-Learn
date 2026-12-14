"""Which shell commands are provably read-only, so the bash tool may run them without approval.

The verdict bypasses approval in every mode (plan mode and sub-agents included), so it is an
**allowlist**, not a denylist. A simple command counts as read-only only when:

* its program is a bare name that resolves (as bash would, through ``PATH``) to an executable outside
  the workspace, or is a bash builtin, so a repository can't ship its own ``cat``;
* no token contains a shell expansion the classifier can't evaluate (``${...}``, ``$(...)``,
  ``$name`` except a few harmless variables, ``$'...'``), since ``${x@P}``, ``${!x}`` and array
  subscripts can run code;
* every option is one this table lists for that command: an unknown option, or an abbreviation of a
  known one (``--in`` for ``--in-place``), means "not provably read-only";
* every operand or option value that names a file to read passes the same checks as ``read_file``:
  no secret file, nothing outside the workspace, no expansion it can't evaluate. Globs are expanded
  (hidden files included) and every match is vetted, and bracket expressions are refused because
  bash's syntax (``[[:alpha:]]``, ``[^x]``) differs from Python's.

Everything else needs approval, which is safe, merely slower. This is a convenience for running
inspection commands quickly; it is not a sandbox.
"""

from __future__ import annotations

import glob as globlib
import itertools
import os
import re
import shlex
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from bosun.paths import expand_user, is_within
from bosun.tools.gitcheck import repository_ok, tracks_secret
from bosun.tools.walk import looks_secret

# ----------------------------------------------------------------------------- splitting


def split_command(command: str) -> list[list[str]] | None:
    """Split into simple commands (token lists). None means "too complex to judge"."""
    if "<<" in command or "$(" in command or "`" in command or "<(" in command or ">(" in command:
        return None
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        return None
    parts: list[list[str]] = [[]]
    for tok in tokens:
        if tok in (";", "&&", "||", "|", "&", "|&", ";;"):
            if parts[-1]:
                parts.append([])
        else:
            parts[-1].append(tok)
    return [p for p in parts if p]


def redirects(tokens: list[str]) -> tuple[list[str], bool, list[str]]:
    """(tokens without redirections, whether one writes a file, files read by ``<``)."""
    out: list[str] = []
    writes = False
    inputs: list[str] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t and set(t) <= set("<>&|") and ("<" in t or ">" in t):
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if out and out[-1].isdigit():
                out.pop()  # the fd number in "2>"
            if ">" in t and not ((t == ">&" and target.isdigit()) or target == "/dev/null"):
                writes = True  # also `<>` (read-write) and `&>N`, which writes a file named N
            elif t == "<" and target:
                inputs.append(target)
            i += 2
            continue
        out.append(t)
        i += 1
    return out, writes, inputs


def strip_redirects(tokens: list[str]) -> tuple[list[str], bool]:
    """Remove redirections; report whether any of them writes to a file."""
    out, writes, _ = redirects(tokens)
    return out, writes


def subject(tokens: list[str]) -> str:
    """Normalized simple command used for rule matching (redirections removed)."""
    return " ".join(strip_redirects(tokens)[0]) or " ".join(tokens)


def fragments(command: str) -> list[str]:
    """Every place a command could start in ``command`` (deny rules are checked against all of them), and
    for a destructive ``git push`` its canonical forms (``push_forms``), wherever its options were written."""
    pieces = [
        p.strip() for p in [command, *re.split(r"&&|\|\||[;&|\n(){}`]|\$\(|[<>]\(", command)] if p.strip()
    ]
    return [*pieces, *(f for p in pieces for f in push_forms(p.split()))]


# git's options that take the next word as their value, before the subcommand (git -C dir push ...).
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})


# Commands that never run their arguments: a git push among their words is text (echo "git push -f").
_INERT = frozenset(
    {"echo", "printf", "grep", "egrep", "fgrep", "rg", "ag", "cat", "less", "more", "head", "tail", "wc"}
    | {"sort", "uniq", "diff", "comm", "true", "false", ":", "test", "[", "man", "which", "type", "help"}
)


def push_forms(words: list[str], depth: int = 0) -> list[str]:
    """For a ``git push`` that rewrites or deletes remote history, the forms a deny rule names, whatever the
    order its options and refspecs were written in: ``git push --force`` (--force, -f in a cluster like -fu,
    --force-with-lease, --force-if-includes, a +refspec), ``git push --delete`` (--delete, -d, --prune, a
    :refspec) and ``git push --mirror``. A deny rule matches prefixes, so ``git push origin main --force``
    would slip past ``git push --force*`` without these. Empty for anything else.

    It fails closed about wrappers: a ``git ... push`` anywhere in the words counts (command git, env git,
    sudo, timeout, nice, xargs, exec...), and so does one inside a quoted script (bash -c '...'), unless the
    command is one that never runs its arguments (echo, printf, grep...)."""
    w = [x.strip("'\"") for x in words]
    i = 0
    while i < len(w) and "=" in w[i] and not w[i].startswith("-"):  # VAR=value ...
        i += 1
    if i >= len(w) or w[i].rsplit("/", 1)[-1] in _INERT:
        return []
    out: list[str] = []
    if depth < 3:  # a script passed as one word (bash -c "git push -f"): its own commands
        for x in w[i:]:
            if any(c.isspace() for c in x):
                out += [f for piece in fragments(x) for f in push_forms(piece.split(), depth + 1)]
    for j in range(i, len(w)):
        if w[j].rsplit("/", 1)[-1] == "git":
            out += _destructive_push(w[j + 1 :])
    return list(dict.fromkeys(out))


def _destructive_push(after_git: list[str]) -> list[str]:
    """The canonical forms for the words after ``git`` when they are a destructive push, else []."""
    w, i = after_git, 0
    while i < len(w) and w[i].startswith("-"):
        i += 2 if w[i] in _GIT_VALUE_OPTIONS else 1
    if i >= len(w) or w[i] != "push":
        return []
    force = delete = mirror = False
    for arg in w[i + 1 :]:
        if arg == "--":
            continue
        if arg.startswith("--"):
            name = arg.split("=", 1)[0]
            force |= name in ("--force", "--force-with-lease", "--force-if-includes")
            delete |= name in ("--delete", "--prune")
            mirror |= name == "--mirror"
        elif arg.startswith("-") and len(arg) > 1:
            force |= "f" in arg[1:]
            delete |= "d" in arg[1:]
        else:
            force |= arg.startswith("+")
            delete |= arg.startswith(":") and len(arg) > 1
    return [
        *(["git push --force", "git push -f"] if force else []),
        *(["git push --delete", "git push -d"] if delete else []),
        *(["git push --mirror"] if mirror else []),
    ]


# ----------------------------------------------------------------------------- strict lexer
#
# shlex is not bash: comments, function definitions, `$'...'`, nested braces and control characters all
# split differently. Approval decisions are therefore made on a lexer that accepts only a small subset
# of bash whose meaning is unambiguous, and returns None for everything else (which then always asks).
#
# Accepted: words of plain characters, '...' (literal), "..." without $, ` or backslash, the operators
# && || | ; and the redirections >/dev/null 2>/dev/null &>/dev/null 2>&1 >&2 <file. Unquoted * ? are
# globs and a leading ~ is a tilde expansion (both resolved and vetted later); $? (the last exit status:
# digits) is the only expansion. Rejected: control characters (newline, CR...), unquoted # ( ) { } [ ] ` \ !,
# $ in any other form, a lone &, |&, ;;, heredocs and every other redirection.
#
# No $NAME, not even $HOME or $PWD: bash splits an unquoted expansion into words and globs them, so its
# value decides how many arguments, and which options, the program gets (in a directory named
# `w -Osh`, `git grep -e $PWD` runs `git grep -e /…/w -Osh`, and -O runs a program).


@dataclass(slots=True)
class Word:
    text: str  # the value bash passes to the program (quotes removed)
    glob: bool = False  # contains an unquoted * or ? (bash expands it)
    var: bool = False  # contains an unquoted $NAME (bash substitutes it)


@dataclass(slots=True)
class Simple:
    words: list[Word]
    writes: bool = False  # an output redirection to something other than /dev/null
    inputs: list[str] = field(default_factory=list)  # files read through `<`
    redirect_first: bool = False  # a redirection before the command word (`>x cd /`)

    @property
    def texts(self) -> list[str]:
        return [w.text for w in self.words]


_PLAIN_REJECT = set("#(){}[]`\\!")
_VAR = re.compile(r"\$\?")


def lex(command: str) -> list[Simple] | None:
    """Simple commands of ``command`` if it stays within the unambiguous subset above, else None."""
    parts: list[Simple] = [Simple([])]
    buf: list[str] | None = None  # the word being built
    glob = var = False
    redirect: str | None = None  # an operator waiting for its target word
    i, n = 0, len(command)

    def finish_word() -> bool:
        nonlocal buf, glob, var, redirect
        if buf is None:
            return True
        word = Word("".join(buf), glob, var)
        buf, glob, var = None, False, False
        part = parts[-1]
        if redirect is None:
            part.words.append(word)
            return True
        op, redirect = redirect, None
        if word.glob or word.var or word.text.startswith("~"):
            return False  # bash would expand the target: can't tell which file it is
        if op == "<":
            part.inputs.append(word.text)
        elif word.text != "/dev/null":
            part.writes = True
        return True

    def new_part() -> bool:
        if not finish_word() or redirect is not None or not (parts[-1].words or parts[-1].writes):
            return False  # `; ls`, `ls && && x`, a redirection without a target
        parts.append(Simple([]))
        return True

    while i < n:
        c = command[i]
        if c in " \t":
            if not finish_word():
                return None
            i += 1
        elif ord(c) < 32 or c == "\x7f":
            return None  # newline, CR and other control characters split differently in bash
        elif c in _PLAIN_REJECT:
            return None
        elif c == "'":
            j = command.find("'", i + 1)
            if j == -1:
                return None
            buf = [*(buf or []), command[i + 1 : j]]
            i = j + 1
        elif c == '"':
            j = i + 1
            while j < n and command[j] != '"':
                if command[j] in "$`\\":
                    return None
                j += 1
            if j >= n:
                return None
            buf = [*(buf or []), command[i + 1 : j]]
            i = j + 1
        elif c == "$":
            m = _VAR.match(command, i)
            if m is None:
                return None  # $NAME, ${...}, $(...), $'...', $"...", $1, $$ ...
            buf = [*(buf or []), m.group(0)]
            var = True
            i = m.end()
        elif command.startswith(("|&", ";;", ";&"), i):
            return None  # stderr pipe, case terminators
        elif command.startswith(("&&", "||"), i):
            if not new_part():
                return None
            i += 2
        elif c in "|;":
            if not new_part():
                return None
            i += 1
        elif c in "<>" or command.startswith("&>", i):
            # an fd prefix is an all-digit word written right before the operator (`2>`, not `2 >`)
            if (
                buf is not None
                and "".join(buf).isdigit()
                and not glob
                and not var
                and i > 0
                and command[i - 1].isdigit()
            ):
                buf = None
            elif not finish_word():
                return None
            if redirect is not None:
                return None
            if not parts[-1].words:
                parts[-1].redirect_first = True
            m = re.match(r"&>>|&>|>>|>&|<&|>|<", command[i:])
            if m is None:
                return None
            op = m.group(0)
            i += len(op)
            if command.startswith(("<", ">", "|", "&"), i):
                return None  # << <<< <> >| and friends
            if op in (">&", "<&"):  # descriptor duplication: 2>&1, >&2
                k = i
                while k < n and command[k].isdigit():
                    k += 1
                if k == i or (k < n and command[k] not in " \t;|&"):
                    return None  # >&file writes a file; anything unusual asks
                i = k
            else:
                while i < n and command[i] in " \t":
                    i += 1
                redirect = op
        elif c == "&":
            return None  # a background job
        else:
            if c in "|;&<>":
                return None  # (unreachable: every operator is handled above; kept so a change can't leak one)
            if c in "*?":
                glob = True
            buf = [*(buf or []), c]
            i += 1
    if not finish_word() or redirect is not None:
        return None
    if not parts[-1].words and not parts[-1].writes:
        if len(parts) == 1:
            return None
        parts.pop()  # a trailing `;`
    return parts


# ----------------------------------------------------------------------------- warnings and rules

# Never offered as "don't ask again": one approval must not become a standing licence. Interpreters and
# command wrappers run whatever their arguments say.
NO_STANDING_RULE = {
    "rm", "rmdir", "dd", "mkfs", "shred", "truncate", "chmod", "chown", "kill", "pkill", "killall", "sudo",
    "su", "doas", "mv", "python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php", "bash",
    "sh", "zsh", "dash", "fish", "pwsh", "powershell", "cmd", "env", "xargs", "eval", "exec", "nohup",
    "timeout", "nice", "time", "watch", "command", "builtin", "source", ".", "ssh", "curl", "wget",
}  # fmt: skip
TWO_WORD_TOOLS = {
    "npm", "pnpm", "yarn", "bun", "npx", "uv", "poetry", "pip", "cargo", "go", "make", "docker", "kubectl",
    "git", "dotnet", "mvn", "gradle", "rake", "bundle", "deno", "terraform", "gh", "just",
}  # fmt: skip
DANGEROUS = [
    (
        re.compile(
            r"\brm\s+(?:(?:-[a-zA-Z]*[rRf][a-zA-Z]*|--recursive|--force)\s+)+"
            r"[\"']?(?:/\*?|~(?:/\*?)?|\$HOME(?:/\*?)?|\$\{HOME\}(?:/\*?)?|\*|\.\.?(?:/\*?)?)[\"']?(?:\s|$)"
        ),
        "recursive delete of a broad path",
    ),
    (re.compile(r"--no-preserve-root"), "disables rm's protection of /"),
    (re.compile(r"\bsudo\b"), "runs with elevated privileges"),
    (re.compile(r"\b(mkfs|fdisk|diskutil\s+erase)\b|\bdd\s+if="), "can destroy disks or partitions"),
    (re.compile(r"\bgit\s+push\b.*(--force|-f\b)"), "force-push rewrites remote history"),
    (re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f)"), "discards local changes"),
    (re.compile(r"(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b"), "pipes a download into a shell"),
    (re.compile(r"\bchmod\s+-R\s+777\b|\bchown\s+-R\b"), "recursive permission change"),
    (re.compile(r":\(\)\s*\{.*\};\s*:"), "fork bomb"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"), "shuts the machine down"),
    (re.compile(r">\s*/dev/(sd|nvme|disk)"), "writes to a raw device"),
]


def danger(command: str) -> str | None:
    for rx, why in DANGEROUS:
        if rx.search(command):
            return why
    return None


def suggest_rule(tokens: list[str]) -> str | None:
    tokens = [t for t in strip_redirects(tokens)[0] if "=" not in t or t.startswith("-")] or tokens
    cmd = os.path.basename(tokens[0])
    if cmd in NO_STANDING_RULE:
        return None
    if cmd in TWO_WORD_TOOLS and len(tokens) > 1 and not tokens[1].startswith("-"):
        return f"bash({cmd} {tokens[1]}:*)"
    return f"bash({cmd}:*)"


# ----------------------------------------------------------------------------- the allowlist


def _f(*names: str) -> frozenset[str]:
    return frozenset(names)


@dataclass(frozen=True, slots=True)
class Spec:
    """The options a read-only command may take; anything else means "not provably read-only"."""

    short: str = ""  # option letters without a value
    short_val: str = ""  # option letters that take a value (attached, or the next token)
    long: frozenset[str] = frozenset()  # long options without a value (``--color=never`` is fine too)
    long_val: frozenset[str] = frozenset()  # long options that take a value (``=V`` or the next token)
    any_option: bool = False  # every option is harmless: the command only prints names or metadata
    forbidden: frozenset[str] = frozenset()  # with any_option: these long options (and abbreviations)
    file_opts: frozenset[str] = frozenset()  # value names a file that is read (vetted like operands)
    pattern_opts: frozenset[str] = frozenset()  # value is the pattern/script/filter itself
    pairs: tuple[tuple[str, bool], ...] = ()  # options with two values (jq --arg N V); True: 2nd is a file
    pattern_first: bool = False  # without a pattern option, the first operand is the pattern/script
    reads_operands: bool = False  # operands are files whose contents are printed (vetted)
    digits: bool = False  # -NUM is allowed (head -20, fold -80)
    # Operands must be regular files: on a directory the command reads every file inside it (diff compares
    # directories, and with -N prints files that exist on one side only, .env included; rg recurses).
    files_only: bool = False
    needs_operand: bool = False  # without a file operand the command searches the working directory (rg)
    max_operands: int | None = None


_GREP = Spec(
    short="ivwxclLnhHoqsbaIEFGPzZTUy",
    short_val="emABCf",
    long=_f(
        "--ignore-case", "--no-ignore-case", "--invert-match", "--word-regexp", "--line-regexp", "--count",
        "--files-with-matches", "--files-without-match", "--line-number", "--no-filename", "--with-filename",
        "--only-matching", "--quiet", "--silent", "--no-messages", "--byte-offset", "--text",
        "--extended-regexp", "--fixed-strings", "--basic-regexp", "--perl-regexp", "--null", "--null-data",
        "--initial-tab", "--line-buffered", "--color", "--colour", "--context",
    ),
    long_val=_f("--max-count", "--after-context", "--before-context", "--regexp", "--file", "--label", "--binary-files"),
    file_opts=_f("-f", "--file"),
    pattern_opts=_f("-e", "--regexp", "-f", "--file"),
    pattern_first=True,
    reads_operands=True,
)  # fmt: skip
_SUMS = Spec(
    short="bctwz",
    long=_f("--binary", "--check", "--tag", "--text", "--zero", "--ignore-missing", "--quiet", "--status", "--strict", "--warn"),
    reads_operands=True,
)  # fmt: skip
_ANY = Spec(any_option=True)

SPECS: dict[str, Spec] = {
    "cat": Spec(
        short="AbeEnstTuv",
        long=_f("--show-all", "--number-nonblank", "--show-ends", "--number", "--squeeze-blank", "--show-tabs", "--show-nonprinting"),
        reads_operands=True,
    ),
    "head": Spec(short="qvz", short_val="nc", long=_f("--quiet", "--silent", "--verbose", "--zero-terminated"),
                 long_val=_f("--lines", "--bytes"), digits=True, reads_operands=True),
    "tail": Spec(short="qvzfFr", short_val="ncs", long=_f("--quiet", "--silent", "--verbose", "--zero-terminated", "--retry", "--follow"),
                 long_val=_f("--lines", "--bytes", "--pid", "--sleep-interval", "--max-unchanged-stats"), digits=True, reads_operands=True),
    "wc": Spec(short="cmlLw", long=_f("--bytes", "--chars", "--lines", "--words", "--max-line-length"), long_val=_f("--total"), reads_operands=True),
    "nl": Spec(short="p", short_val="bdfhilnsvw", long=_f("--no-renumber"),
               long_val=_f("--body-numbering", "--section-delimiter", "--footer-numbering", "--header-numbering", "--line-increment",
                           "--join-blank-lines", "--number-format", "--number-separator", "--starting-line-number", "--number-width"),
               reads_operands=True),
    "tac": Spec(short="br", short_val="s", long=_f("--before", "--regex"), long_val=_f("--separator"), reads_operands=True),
    "rev": Spec(reads_operands=True),
    "fold": Spec(short="bs", short_val="w", long=_f("--bytes", "--spaces"), long_val=_f("--width"), digits=True, reads_operands=True),
    "expand": Spec(short="i", short_val="t", long=_f("--initial"), long_val=_f("--tabs"), digits=True, reads_operands=True),
    "column": Spec(short="tx", short_val="sco", long=_f("--table", "--fillrows"),
                   long_val=_f("--separator", "--output-separator", "--output-width", "--table-columns"), reads_operands=True),
    "comm": Spec(short="123iz", long=_f("--check-order", "--nocheck-order", "--total", "--zero-terminated"),
                 long_val=_f("--output-delimiter"), reads_operands=True),
    "cut": Spec(short="nsz", short_val="bcdf", long=_f("--complement", "--only-delimited", "--zero-terminated"),
                long_val=_f("--bytes", "--characters", "--fields", "--delimiter", "--output-delimiter"), reads_operands=True),
    "sort": Spec(short="bdfghiMnRrVcCmsuz", short_val="ktS",
                 long=_f("--ignore-leading-blanks", "--dictionary-order", "--ignore-case", "--general-numeric-sort",
                         "--human-numeric-sort", "--ignore-nonprinting", "--month-sort", "--numeric-sort", "--random-sort",
                         "--reverse", "--version-sort", "--merge", "--stable", "--unique", "--zero-terminated", "--check"),
                 long_val=_f("--key", "--field-separator", "--buffer-size", "--parallel"), reads_operands=True),
    "uniq": Spec(short="cdDiuz", short_val="fsw",
                 long=_f("--count", "--repeated", "--all-repeated", "--ignore-case", "--unique", "--zero-terminated", "--group"),
                 long_val=_f("--skip-fields", "--skip-chars", "--check-chars"), reads_operands=True, max_operands=1),
    "diff": Spec(short="qsiwbBEZaytTpNu", short_val="UCWFID",
                 long=_f("--brief", "--report-identical-files", "--ignore-case", "--ignore-tab-expansion",
                         "--ignore-trailing-space", "--ignore-space-change", "--ignore-all-space", "--ignore-blank-lines",
                         "--strip-trailing-cr", "--text", "--side-by-side", "--left-column", "--suppress-common-lines",
                         "--expand-tabs", "--initial-tab", "--show-c-function", "--minimal", "--speed-large-files",
                         "--normal", "--new-file", "--unidirectional-new-file", "--color", "--unified", "--context"),
                 long_val=_f("--width", "--label", "--show-function-line", "--ignore-matching-lines", "--tabsize", "--ifdef"),
                 reads_operands=True, files_only=True),
    "cmp": Spec(short="bls", short_val="in", long=_f("--print-bytes", "--verbose", "--quiet", "--silent"),
                long_val=_f("--bytes", "--ignore-initial"), reads_operands=True, files_only=True),
    "md5sum": _SUMS, "sha1sum": _SUMS, "sha224sum": _SUMS, "sha256sum": _SUMS, "sha384sum": _SUMS,
    "sha512sum": _SUMS, "b2sum": _SUMS,
    "shasum": Spec(short="bctwz0", short_val="a", long=_SUMS.long, long_val=_f("--algorithm"), reads_operands=True),
    "file": Spec(short="bikLhN0",
                 long=_f("--brief", "--mime", "--mime-type", "--mime-encoding", "--keep-going", "--dereference",
                         "--no-dereference", "--no-pad", "--print0", "--extension", "--apple"),
                 reads_operands=True),
    "grep": _GREP, "egrep": _GREP, "fgrep": _GREP,
    "rg": Spec(
        short="isSvwxclnNoqFPUaHI0bp",
        short_val="emABCtTMjErf",
        long=_f("--ignore-case", "--smart-case", "--case-sensitive", "--invert-match", "--word-regexp", "--line-regexp",
                "--count", "--count-matches", "--files-with-matches", "--files-without-match", "--line-number",
                "--no-line-number", "--only-matching", "--quiet", "--fixed-strings", "--pcre2", "--multiline", "--text",
                "--with-filename", "--no-filename", "--heading", "--no-heading", "--vimgrep", "--json", "--stats",
                "--column", "--no-column", "--trim", "--files", "--type-list", "--null", "--byte-offset", "--pretty",
                "--no-messages", "--passthru", "--crlf", "--no-config"),
        long_val=_f("--max-count", "--after-context", "--before-context", "--context", "--type", "--type-not",
                    "--max-columns", "--max-depth", "--max-filesize", "--sort", "--sortr", "--regexp", "--file",
                    "--replace", "--threads", "--encoding", "--color", "--colors", "--path-separator",
                    "--context-separator", "--field-match-separator", "--field-context-separator"),
        file_opts=_f("-f", "--file"),
        pattern_opts=_f("-e", "--regexp", "-f", "--file"),
        pattern_first=True,
        reads_operands=True,
        files_only=True,
        needs_operand=True,
    ),
    "sed": Spec(short="nErszu", short_val="el",
                long=_f("--quiet", "--silent", "--regexp-extended", "--separate", "--null-data", "--zero-terminated",
                        "--unbuffered", "--posix", "--sandbox", "--debug"),
                long_val=_f("--expression", "--line-length"), pattern_opts=_f("-e", "--expression"),
                pattern_first=True, reads_operands=True),
    "jq": Spec(short="rjacnesSCMR",
               long=_f("--raw-output", "--join-output", "--ascii-output", "--compact-output", "--null-input",
                       "--exit-status", "--slurp", "--sort-keys", "--color-output", "--monochrome-output", "--raw-input",
                       "--tab", "--seq", "--stream", "--stream-errors", "--args", "--jsonargs", "--raw-output0", "--unbuffered"),
               long_val=_f("--indent"),  # no -f/--from-file: the filter it loads is invisible here
               pairs=(("--arg", False), ("--argjson", False), ("--slurpfile", True), ("--rawfile", True)),
               pattern_first=True, reads_operands=True),
    "tree": Spec(short="adfxiqsDFhpugvtrnCJl", short_val="LPI",
                 long=_f("--gitignore", "--noreport", "--dirsfirst", "--prune", "--matchdirs", "--ignore-case"),
                 long_val=_f("--filelimit", "--charset", "--sort", "--timefmt")),
    "ls": _ANY, "stat": _ANY, "df": _ANY, "basename": _ANY, "dirname": _ANY, "realpath": _ANY, "readlink": _ANY,
    "which": _ANY, "id": _ANY, "seq": _ANY, "sleep": _ANY, "tr": _ANY,
    "du": Spec(any_option=True, forbidden=_f("--files0-from")),
    "uname": Spec(any_option=True, max_operands=0),
    "uptime": Spec(any_option=True, max_operands=0),
    "whoami": Spec(max_operands=0),
    "hostname": Spec(short="sfdiIAa", long=_f("--short", "--fqdn", "--long", "--domain", "--ip-address",
                                              "--all-ip-addresses", "--all-fqdns", "--alias"), max_operands=0),
    "pwd": Spec(short="LP", max_operands=0),
    "echo": Spec(any_option=True),
    "printf": Spec(),  # no options: `printf -v` assigns, and subscripts can run code
    "true": Spec(any_option=True),
    "false": Spec(any_option=True),
    "type": Spec(any_option=True),
}  # fmt: skip
BUILTINS = {"cd", "test", "[", "echo", "printf", "pwd", "true", "false", "type"}
SAFE_GIT = {
    "status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog", "merge-base",
    "cat-file", "ls-tree", "grep", "reflog", "whatchanged", "branch", "tag", "remote", "stash",
}  # fmt: skip
SAFE_GIT_GLOBAL = {"--no-pager", "-P", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects"}
# Options that write files, run programs or read files outside the repository (abbreviations count).
# cat-file --filters runs smudge filters: Git LFS's downloads what isn't stored locally, and its
# credential helper and ssh command come with it.
_GIT_FORBIDDEN = (
    "--output", "--open-files-in-pager", "--no-index", "--contents", "--untracked", "--no-exclude-standard",
    "--ignore-revs-file", "--file", "--show-signature", "--filters",
)  # fmt: skip
# Format placeholders that verify signatures, which runs gpg on bytes the repository supplies
_GIT_SIGNATURE_FORMAT = re.compile(r"%G|%\(signature", re.IGNORECASE)
# In a repository that tracks a secret-named file, commands that may print the contents of files
# their words don't name ask (_git_prints_content). Diff options that print contents, or test them
# (pickaxe); git takes abbreviations of long options, so a prefix of one counts, except where it is a
# real option's own name:
_GIT_PATCH = (
    "--patch", "--unified", "--patch-with-raw", "--patch-with-stat", "--binary", "--word-diff",
    "--color-words", "--function-context", "--cc", "--dd", "--remerge-diff", "--check", "--pickaxe-regex",
    "--pickaxe-all", "--textconv", "--ext-diff",
)  # fmt: skip
_GIT_PATCH_EXACT = {"--color", "--text"}
_GIT_PATCH_LETTERS = set("puUWcLSG")  # -p, -U3, -W, -c, -L1,5:f, -Sstring, -Gregex
# ... and the options that make show, diff and stash show print names and counts instead of a patch
_GIT_NO_PATCH = {
    "-s", "--no-patch", "--stat", "--numstat", "--shortstat", "--dirstat", "--summary", "--name-only",
    "--name-status", "--raw", "--compact-summary", "--quiet",
}  # fmt: skip
# A revision git show prints as a file when it names a blob: an object id (`git show --stat <id>`)
_GIT_MAYBE_BLOB = re.compile(r"[0-9a-fA-F]{4,64}(?:\^\{(?:blob)?\})?")
_GIT_BRANCH_LIST = {
    "-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--verbose", "--show-current", "--column",
    "--no-column", "--color", "--no-color", "-i", "--ignore-case", "--omit-empty",
}  # fmt: skip
_GIT_BRANCH_VALUE = {
    "--contains",
    "--no-contains",
    "--merged",
    "--no-merged",
    "--points-at",
    "--sort",
    "--format",
}
_FIND_VALUE = {
    "-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-type", "-xtype", "-maxdepth",
    "-mindepth", "-mtime", "-mmin", "-atime", "-amin", "-ctime", "-cmin", "-newer", "-anewer", "-cnewer",
    "-size", "-perm", "-user", "-group", "-uid", "-gid", "-links", "-inum", "-regex", "-iregex",
    "-regextype", "-printf", "-lname", "-ilname", "-samefile", "-used",
}  # fmt: skip
_FIND_FLAG = {
    "-print", "-print0", "-ls", "-prune", "-not", "!", "-o", "-or", "-a", "-and", "(", ")", "-depth",
    "-follow", "-xdev", "-mount", "-readable", "-writable", "-executable", "-empty", "-true", "-false",
    "-quit", "-noleaf", "-daystart", "-nouser", "-nogroup", "-ignore_readdir_race",
    "-noignore_readdir_race", "-nowarn", "-warn", "-L", "-P", "-H",
}  # fmt: skip

# Expansions whose value is harmless wherever it lands: $? is digits. Any $NAME is not, even a
# "harmless" variable: unquoted, bash splits and globs its value (see the lexer notes).
_BENIGN_VARS = {"?"}
_EXPANSION = re.compile(r"\$(\{|\(|\[|'|\"|[A-Za-z_][A-Za-z0-9_]*|[0-9!@*#?$-])")
_JQ_UNSAFE = re.compile(r"(?<![\w.])(?:env|ENV)\b|\binput_filename\b|\bimport\b|\binclude\b|\$__prog")
_BRACE_EXPANSION = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
_MAX_GLOB_MATCHES = 1000

_SED_ADDR = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/)"
_SED_RANGE = re.compile(rf"^{_SED_ADDR}(?:\s*,\s*(?:{_SED_ADDR}|[+~]\d+))?")
_SED_SUBST = re.compile(r"^s(.)(?:(?!\1)[^\\]|\\.)*\1(?:(?!\1)[^\\]|\\.)*\1[gpiImM0-9]*$")
_SED_TRANSLIT = re.compile(r"^y(.)(?:(?!\1)[^\\]|\\.)*\1(?:(?!\1)[^\\]|\\.)*\1$")


def has_expansion(tok: str, *, benign_ok: bool = True) -> bool:
    """Whether ``tok`` contains a shell expansion the classifier can't evaluate."""
    for m in _EXPANSION.finditer(tok):
        if benign_ok and m.group(1) in _BENIGN_VARS:
            continue
        return True
    return bool(_BRACE_EXPANSION.search(tok))


def _sed_script_ok(script: str) -> bool:
    """Only plain print/delete/substitute scripts: GNU sed's ``e`` runs commands, ``w`` writes files."""
    for piece in re.split(r"[;\n]", script):
        p = piece.strip()
        if m := _SED_RANGE.match(p):
            p = p[m.end() :].strip()
        p = p.removeprefix("!").strip()
        if not p or re.fullmatch(r"[pdqQ=lnNDPhHgGxz]", p):
            continue
        if _SED_SUBST.match(p) or _SED_TRANSLIT.match(p):
            continue
        return False
    return True


@dataclass(slots=True)
class _Parsed:
    operands: list[str]
    files: list[str]  # option values that name files to read
    patterns: list[str]  # option values that are the pattern/script/filter
    pattern_given: bool = False  # a pattern option was used (-e PAT or -f FILE): every operand is a file


def parse_options(spec: Spec, args: list[str]) -> _Parsed | None:
    """Split ``args`` by ``spec``; None when an option isn't allowed (unknown, abbreviated, forbidden)."""
    res = _Parsed([], [], [])
    pairs = dict(spec.pairs)
    i, only_operands = 0, False
    while i < len(args):
        a = args[i]
        if only_operands or a == "-" or not a.startswith("-"):
            res.operands.append(a)
        elif a == "--":
            only_operands = True
        elif a.startswith("--"):
            name, eq, value = a.partition("=")
            if spec.any_option:
                if any(len(name) >= 3 and f.startswith(name) for f in spec.forbidden):
                    return None
            elif name in pairs:  # jq --arg NAME VALUE, --rawfile NAME FILE
                if i + 2 >= len(args):
                    return None
                if pairs[name]:
                    res.files.append(args[i + 2])
                i += 2
            elif name in spec.long_val:
                if not eq:
                    i += 1
                    if i >= len(args):
                        return None
                    value = args[i]
                res.pattern_given = res.pattern_given or name in spec.pattern_opts
                (
                    res.files if name in spec.file_opts else res.patterns if name in spec.pattern_opts else []
                ).append(value)
            elif name not in spec.long:
                return None  # unknown, or an abbreviation (getopt accepts those: --in is --in-place)
        else:  # a cluster of short options: -n, -ie PAT, -iePAT, -n5, -20
            letters = a[1:]
            if spec.any_option:
                pass
            elif spec.digits and letters.isdigit():
                pass
            else:
                for k, ch in enumerate(letters):
                    if ch in spec.short:
                        continue
                    if ch in spec.short_val:
                        value = letters[k + 1 :]
                        if not value:
                            i += 1
                            if i >= len(args):
                                return None
                            value = args[i]
                        opt = f"-{ch}"
                        res.pattern_given = res.pattern_given or opt in spec.pattern_opts
                        (
                            res.files
                            if opt in spec.file_opts
                            else res.patterns
                            if opt in spec.pattern_opts
                            else []
                        ).append(value)
                        break
                    return None
        i += 1
    if spec.max_operands is not None and len(res.operands) > spec.max_operands:
        return None
    return res


# ----------------------------------------------------------------------------- vetting


PathOk = Callable[[str], bool]


def vet_operand(
    tok: str,
    cwds: Sequence[Path],
    path_ok: PathOk | None,
    *,
    glob: bool | None = None,
    to_native: Callable[[str], str] = str,
) -> bool:
    """Whether reading ``tok`` as a file is provably harmless (no secrets, inside the workspace).

    ``glob`` says whether bash expands it (an unquoted * or ?); None means "assume it does if it can".
    """
    if has_expansion(tok, benign_ok=False):
        return False  # cat $HOME/x, cat {.e,x}nv
    tok = to_native(tok)
    if tok.startswith("~") and expand_user(tok) is None:
        return False  # ~- / ~+ are $OLDPWD / $PWD: somewhere we can't see
    if "[" in tok:
        return False  # bash bracket expressions ([[:alpha:]], [^x]) aren't Python's: can't expand them faithfully
    candidates = [tok]
    if glob if glob is not None else ("*" in tok or "?" in tok):
        home = expand_user(tok) if tok.startswith("~") else None
        pattern = str(home) if home is not None else tok
        for cwd in cwds:
            try:  # include_hidden=False is bash's default: `*` skips dotfiles, `.e*` still matches .env
                if os.path.isabs(pattern):
                    found = list(itertools.islice(globlib.iglob(pattern), _MAX_GLOB_MATCHES + 1))
                    shown = found
                else:  # relative to cwd, without cwd's own path becoming part of the pattern
                    shown = list(
                        itertools.islice(globlib.iglob(pattern, root_dir=cwd), _MAX_GLOB_MATCHES + 1)
                    )
                    found = [str(cwd / m) for m in shown]
            except (OSError, ValueError, re.error):
                return False
            if len(found) > _MAX_GLOB_MATCHES:
                return False
            if any(m.startswith("-") for m in shown):
                return False  # a file named --expression=... would reach the program as an option
            candidates += found  # `cat .e*` reads .env: every match must pass on its own
    for c in candidates:
        if looks_secret(c) or ("/proc/" in c.replace("\\", "/") and "environ" in c):
            return False
        for cwd in cwds:  # the real target: symlinks, and Windows short names such as ENV~1
            p = expand_user(c)
            if p is not None and looks_secret((p if p.is_absolute() else cwd / p).resolve()):
                return False
        if path_ok is not None and not path_ok(c):
            return False
    return True


def _regular_file(tok: str, cwds: Sequence[Path], to_native: Callable[[str], str] = str) -> bool:
    """``tok`` names one regular file from every possible working directory (no glob, no directory)."""
    if tok == "-":
        return True
    if any(c in tok for c in "*?["):
        return False
    p = expand_user(to_native(tok))
    return p is not None and all((p if p.is_absolute() else c / p).is_file() for c in cwds)


def resolve_program(name: str, cwd: Path, extra_dirs: Sequence[Path] = ()) -> Path | None:
    """The executable bash would run for a bare ``name`` (PATH order; relative entries count from cwd)."""
    dirs: list[Path] = [*extra_dirs]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        dirs.append(
            Path(entry) if os.path.isabs(entry) else cwd / entry
        )  # "" and "." are the working directory
    names = [name, f"{name}.exe"] if os.name == "nt" else [name]
    for folder in dirs:
        for n in names:
            c = folder / n
            if c.is_file() and os.access(c, os.X_OK):
                return c
    return None


# ----------------------------------------------------------------------------- commands


def _git_read_only(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in SAFE_GIT_GLOBAL:
            i += 1
        elif args[i] == "--version" and len(args) == 1:
            return True
        else:
            return False  # -C, -c, --git-dir, --exec-path...: other repositories and configs can run programs
    if i >= len(args):
        return True
    sub, rest = args[i], args[i + 1 :]
    if sub not in SAFE_GIT:
        return False
    for a in rest:
        name = a.split("=", 1)[0]
        if name.startswith("--") and len(name) >= 4 and any(f.startswith(name) for f in _GIT_FORBIDDEN):
            return False  # git accepts unambiguous abbreviations of long options too
        if _GIT_SIGNATURE_FORMAT.search(a):
            return False  # --pretty=%G?, --format=%(signature): verifying signatures runs gpg
        if a.startswith("-") and not a.startswith("--"):
            if sub == "grep" and any(ch in a for ch in "Of"):
                return False  # -O<pager> runs a program; -f FILE reads patterns from any file
            if sub == "blame" and "S" in a:
                return False  # -S <revs-file> reads any file and echoes its lines in errors
    if sub == "reflog":
        return not rest or rest[0] == "show" or rest[0].startswith("-")
    if sub == "branch":  # listing only: every option known, values only for the listing filters
        i = 0
        while i < len(rest):
            name, eq, _ = rest[i].partition("=")
            if name in _GIT_BRANCH_VALUE:
                i += 1 if eq else 2
                continue
            if not (name in _GIT_BRANCH_LIST or (not name.startswith("-") and "--list" in rest)):
                return False  # -u/--set-upstream-to and --edit-description write .git/config; NAME creates
            i += 1  # (patterns only after --list: before git 2.20, `-l NAME` created a branch)
        return True
    if sub == "tag":  # listing: `git tag NAME` creates a tag
        listing = any(a in ("-l", "--list") for a in rest)
        return all(
            a in ("-l", "--list")
            or re.fullmatch(r"-n\d*", a)
            or a.startswith("--sort=")
            or (listing and not a.startswith("-"))
            for a in rest
        )
    if sub == "remote":
        return not rest  # names only: -v and get-url print URLs, which can embed tokens
    if sub == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    return True


def _git_words_ok(args: list[str], cwds: Sequence[Path], to_native: Callable[[str], str] = str) -> bool:
    """Words of any read-only git command: none may name a secret file, in a pathspec or the path half of
    ``REV:path`` (``git show HEAD:.env``, ``git blame .env``). A committed secret is in every clone of
    the repository, but reading it still needs the same approval as ``cat .env``.

    For ``git diff``: two paths with a directory among them are compared recursively, file by file, when
    git falls back to plain files (outside a repository, or one git won't use): ``git diff . src`` prints
    every file that exists on one side only.
    """
    words = [a for a in args if not a.startswith("-")]
    for w in words:
        # REV:path names a file after any colon: :0:.env (an index stage), HEAD@{<date> 12:00:00}:.env
        names = [w, *(w[i + 1 :] for i, ch in enumerate(w) if ch == ":")]
        names.append(re.sub(r"^:(?:\([^)]*\)|[/!^]+)?", "", w))  # pathspec magic: :(top).env, :/.env
        if any(n and looks_secret(n) for n in names):
            return False
    if words and words[0] == "diff":
        found = [
            p
            for w in words[1:]
            if (p := expand_user(to_native(w))) is not None and any((c / p).exists() for c in cwds)
        ]
        if len(found) >= 2 and any((c / f).is_dir() for f in found for c in cwds):
            return False
    return True


def _git_prints_content(args: list[str], cwds: Sequence[Path], to_native: Callable[[str], str] = str) -> bool:
    """Whether a read-only git command may print the contents of files its words don't name (which
    matters in a repository that tracks a secret): grep and cat-file can; log and whatchanged
    with a patch option; show, diff and stash show unless told to print names and counts. Not blame,
    nor anything limited to files named on the command line (``git log -p -- app.py``,
    ``git show HEAD:app.py``): _git_words_ok has vetted those names."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 1
    sub, rest = (args[i], args[i + 1 :]) if i < len(args) else ("", [])
    if sub in ("grep", "cat-file"):
        return True
    if sub == "status":  # -v prints the staged changes as a patch, -vv the unstaged ones too
        return any(
            (a.startswith("--") and len(n := a.split("=", 1)[0]) > 2 and "--verbose".startswith(n))
            or (a.startswith("-") and not a.startswith("--") and "v" in a)
            for a in rest
        )
    if sub == "reflog":  # (reflog show takes log's options, -p included)
        sub, rest = "log", rest[1:] if rest[:1] == ["show"] else rest
    if sub == "stash":
        sub, rest = ("show" if rest[:1] == ["show"] else "log"), rest[1:]
    if sub not in ("diff", "log", "show", "whatchanged"):
        return False
    options: list[str] = []
    words: list[str] = []
    paths: list[str] | None = None
    for k, a in enumerate(rest):
        if a == "--":
            paths = rest[k + 1 :]
            break
        (options if a.startswith("-") else words).append(a)

    def found(w: str, test: Callable[[Path], bool]) -> bool:
        p = expand_user(to_native(w))
        return p is not None and all(test(c / p) for c in cwds)

    if paths is None:  # without --, git takes a word that isn't a revision but an existing path as a path
        paths = [w for w in words if found(w, Path.exists)]
        words = [w for w in words if w not in paths]
    full = any(len(n := a.split("=", 1)[0]) > 2 and "--full-diff".startswith(n) for a in options)
    if paths and all(found(w, Path.is_file) for w in paths) and not full:  # (--full-diff: whole commits)
        if not any(_GIT_MAYBE_BLOB.fullmatch(w) for w in words):
            return False  # (a blob's id is printed whatever the paths)
    if sub == "show" and words and all(re.fullmatch(r"[^:]*:(?!/).*", w) for w in words):
        return False  # REV:path: a named file, or a tree's names (git diff of two trees prints files)
    patch = any(
        (a.startswith("--") and (n := a.split("=", 1)[0]) not in _GIT_PATCH_EXACT and len(n) > 2
         and any(o.startswith(n) for o in _GIT_PATCH))
        or (not a.startswith("--") and _GIT_PATCH_LETTERS & set(a[1:]))
        for a in options
    )  # fmt: skip
    if sub in ("log", "whatchanged"):
        return patch  # (whatchanged prints --raw: names and object ids)
    quiet = any(a.split("=", 1)[0] in _GIT_NO_PATCH for a in options)
    blob = sub == "show" and any(_GIT_MAYBE_BLOB.fullmatch(w) for w in words)
    return patch or not quiet or blob


def _git_diff_paths(args: list[str]) -> list[str]:
    """Words of a ``git diff`` that git may open as plain files.

    Outside a repository (or one git refuses as unsafe, such as a checkout owned by another user), and
    whenever a path lies outside the work tree, ``git diff A B`` compares the files themselves, as if
    --no-index were given: ``git diff /dev/null .env`` prints .env. So every word that isn't an option
    is vetted like a file ``cat`` would read; a revision such as ``HEAD~1`` or ``main`` passes that too.
    """
    words = [a for a in args if not a.startswith("-")]
    return words[1:] if words and words[0] == "diff" else []


# ps: procps parses dash options the SysV way, and when that fails (a user list naming no user, for one)
# it parses every argument again as BSD options, where `e` prints each process's environment. So only
# forms that parse the same way in both modes are accepted: flag clusters, pid lists and output
# formats, never a user, group or session list, and never BSD `e`.
# SysV flags without a value. Not u or x (`-aux` falls back to BSD), and not the thread views (T, L) or
# the hierarchy ones (H, M, --forest): procps refuses their combinations (`-eHT`) and parses everything
# again as BSD options, `e` included. Nor y, which fails on its own. And `e` (every process) never
# with a pid list, --deselect or a BSD word: some such combinations still fail the SysV way
# (`ps -efoargs:999 -p1 --deselect`). What is left leaks nothing on procps-ng 4.0.4: 23,000+ lists of
# flag clusters with `e`, as many with formats and sort keys added, and 15,000+ combinations without
# `e` of every value option and BSD words.
_PS_FLAGS = set("AadfFjlNw")
if not sys.platform.startswith(("darwin", "freebsd", "openbsd", "netbsd")):
    _PS_FLAGS.add("e")  # procps and MSYS: every process. On macOS and the BSDs -e prints environments.
_PS_BSD_FLAGS = set("aAxuwrfjlvsXSTch")  # BSD flags, without e
_PS_PIDS = re.compile(r"[0-9]+(?:,[0-9]+)*")
_PS_FORMAT = re.compile(r"[A-Za-z][A-Za-z0-9_:=%+.,]*(?:[ ,][A-Za-z][A-Za-z0-9_:=%+.,]*)*")
_PS_SORT = re.compile(r"[-+]?[A-Za-z_]+(?:,[-+]?[A-Za-z_]+)*")
_PS_VALUE = {"o": _PS_FORMAT, "O": _PS_FORMAT, "p": _PS_PIDS, "q": _PS_PIDS}  # SysV: -o FMT, -p PIDS ...
_PS_BSD_VALUE = {"o": _PS_FORMAT, "O": _PS_FORMAT, "p": _PS_PIDS}  # BSD: o FMT, p PIDS (as last letter)
_PS_LONG_VALUE = {"--pid": _PS_PIDS, "--ppid": _PS_PIDS, "--quick-pid": _PS_PIDS, "--format": _PS_FORMAT}
_PS_LONG = {"--no-headers", "--no-heading", "--headers", "--cumulative", "--deselect"}


def _ps_read_only(args: list[str]) -> bool:
    i, every, picked = 0, False, False  # SysV `e` seen; a pid list, --deselect or a BSD word seen
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            picked = picked or name in ("--pid", "--ppid", "--quick-pid", "--deselect")
            if a in _PS_LONG:
                i += 1
                continue
            if name == "--sort":  # (only attached: a separate value may start with -)
                if not (eq and _PS_SORT.fullmatch(value)):
                    return False
                i += 1
                continue
            rx = _PS_LONG_VALUE.get(name)
            if rx is None:
                return False
            if not eq:
                i += 1
                if i >= len(args):
                    return False
                value = args[i]
            if not rx.fullmatch(value):
                return False
            i += 1
            continue
        dash = a.startswith("-") and len(a) > 1
        letters = a[1:] if dash else a
        flags, values = (_PS_FLAGS, _PS_VALUE) if dash else (_PS_BSD_FLAGS, _PS_BSD_VALUE)
        if not letters:
            return False
        k = 0
        while k < len(letters) and letters[k] in flags:
            k += 1
        every = every or (dash and "e" in letters[:k])
        picked = picked or not dash or (k < len(letters) and letters[k] in "pq")
        if k < len(letters):  # a value option: the rest of the word (SysV only), else the next word
            rx = values.get(letters[k])
            if rx is None:
                return False
            value = letters[k + 1 :]
            if value and not dash:
                return False
            if not value:
                i += 1
                if i >= len(args):
                    return False
                value = args[i]
            if not rx.fullmatch(value):  # (never a word that starts with -)
                return False
        i += 1
    return not (every and picked)


def _find_read_only(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        a = args[i]
        if a in _FIND_VALUE or re.fullmatch(r"-newer[aBcmt][aBcmt]", a):
            i += 2
            continue
        if a not in _FIND_FLAG and (a.startswith("-") or a in ("!", "(", ")")):
            return False  # -exec, -delete, -fprint, -files0-from, -D ...
        i += 1
    return True


def _date_read_only(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-d", "--date"):
            i += 1
        elif not (
            a.startswith("+")
            or a in ("-u", "--utc", "--universal", "-R", "--rfc-email", "--debug")
            or a.startswith(("-I", "--iso-8601", "--rfc-3339=", "--date="))
            or (a.startswith("-d") and len(a) > 2)
        ):
            return False  # -s/--set, -f/--file (prints the file's lines), -r ...
        i += 1
    return True


def _simple_from_tokens(tokens: list[str]) -> Simple:
    """A :class:`Simple` from shlex-style tokens (the older API): globs and variables assumed where possible."""
    words, writes, inputs = redirects(tokens)
    return Simple(
        [Word(t, glob="*" in t or "?" in t, var="$" in t) for t in words],
        writes=writes,
        inputs=inputs,
        redirect_first=bool(tokens) and bool(set(tokens[0]) & set("<>")),
    )


def is_read_only(
    tokens: list[str] | Simple,
    path_ok: PathOk | None = None,
    cwd: Path | Sequence[Path] | None = None,
    *,
    program_ok: Callable[[str], bool] | None = None,
    to_native: Callable[[str], str] = str,
) -> bool:
    """Whether a simple command provably has no side effects (and reads nothing sensitive).

    ``tokens`` is a :class:`Simple` from :func:`lex` (or plain tokens, judged conservatively).
    ``path_ok`` vets files the command reads (the bash tool passes a workspace check); ``cwd`` is the
    working directory, or every directory it may be after an earlier ``cd``; ``program_ok`` vets
    where the program resolves (default: found on PATH, outside the working directory).
    """
    lexed = isinstance(tokens, Simple)
    sc = tokens if isinstance(tokens, Simple) else _simple_from_tokens(tokens)
    cwds = [Path.cwd()] if cwd is None else ([cwd] if isinstance(cwd, Path) else list(cwd))
    if not sc.words or sc.writes or sc.redirect_first:
        return False
    texts = sc.texts
    prog, args = texts[0], texts[1:]
    if any(c in prog for c in "=/\\$") or sc.words[0].glob:
        return False  # VAR=value prefixes; a path such as tools/cat can be a program shipped by the repo
    if lexed:  # the lexer leaves only $? unexpanded; '$x' in quotes is the literal text the program gets
        if any(w.var and has_expansion(w.text) for w in sc.words):
            return False
    elif any(has_expansion(t) for t in texts):
        return False  # ${x@P}, ${!x}, $_ ... can run code or print secrets
    if not all(vet_operand(t, cwds, path_ok, glob=False, to_native=to_native) for t in sc.inputs):
        return False  # cat < .env
    if prog == "cd":  # the directory change itself is harmless; unsafe_parts follows where it leads
        # (only a cd without redirections: `cd / <file` changes directory just the same, unfollowed)
        return not sc.inputs and len([a for a in args if not a.startswith("-")]) <= 1
    if prog not in BUILTINS:
        ok = program_ok or (
            lambda n: (p := resolve_program(n, cwds[0])) is not None and not is_within(p, cwds[0])
        )
        if not ok(prog):
            return False
    if prog == "git":  # (a repository's own config can make even `git status` run programs)
        return (
            not any(w.glob for w in sc.words)
            and _git_read_only(args)
            and all(repository_ok(c, None if path_ok is None else lambda d: path_ok(str(d))) for c in cwds)
            and _git_words_ok(args, cwds, to_native)
            and not (_git_prints_content(args, cwds, to_native) and any(tracks_secret(c) for c in cwds))
            and all(
                vet_operand(a, cwds, path_ok, glob=False, to_native=to_native) for a in _git_diff_paths(args)
            )
        )
    if prog == "find":
        return _find_read_only(args)  # its operands are start points and patterns: names only
    if prog == "date":
        return _date_read_only(args)
    if prog in ("test", "["):
        return "-v" not in args and "-R" not in args  # -v evaluates array subscripts
    if prog == "ps":
        return _ps_read_only(args)
    spec = SPECS.get(prog)
    if spec is None:
        return False
    if any(w.glob and w.text.startswith("-") for w in sc.words):
        return False  # a glob in an option: its matches decide what the option means
    parsed = parse_options(spec, args)
    if parsed is None:
        return False
    operands = parsed.operands
    if (
        prog == "rg"
        and not operands
        and not parsed.pattern_given
        and any(a in ("--files", "--type-list") for a in args)
    ):
        return True  # lists file names or types; reads no contents
    if spec.pattern_first and not parsed.pattern_given:
        if not operands:
            return False
        parsed.patterns.append(operands[0])
        operands = operands[1:]
    if spec.needs_operand and not operands:
        return False  # `rg PATTERN` searches the whole working directory, secret files included
    if spec.files_only and not all(_regular_file(op, cwds, to_native) for op in operands):
        return False
    if prog == "sed" and not all(_sed_script_ok(s) for s in parsed.patterns):
        return False
    if prog == "jq" and any(_JQ_UNSAFE.search(t) for t in args):
        return False  # env / $__prog_args print the environment; import/include read other files
    if not spec.reads_operands:
        return True
    globbed = {w.text for w in sc.words if w.glob}
    files = [(f, False) for f in parsed.files] + [(op, op in globbed) for op in operands]
    return all(vet_operand(f, cwds, path_ok, glob=g, to_native=to_native) for f, g in files if f != "-")


def unsafe_parts(
    parts: Sequence[list[str] | Simple],
    cwd: Path,
    roots: Sequence[Path],
    *,
    extra_dirs: Sequence[Path] = (),
    to_native: Callable[[str], str] = str,
) -> list[list[str]]:
    """Simple commands (as word lists) that need approval.

    ``cd`` is followed conservatively: a later command is judged against every directory it may run
    in (the ``cd`` may fail, or run in a pipeline's subshell), and a ``cd`` target must lie inside the
    workspace both as bash's logical path and as the physical one.
    """

    def inside(p: Path) -> bool:
        return any(is_within(p, r) for r in roots)

    cwds = [cwd]

    def path_ok(raw: str) -> bool:
        p = expand_user(to_native(raw))
        return p is not None and all(inside(p if p.is_absolute() else c / p) for c in cwds)

    def program_ok(name: str) -> bool:
        for c in cwds:
            found = resolve_program(name, c, extra_dirs)
            if found is None or inside(found):
                return False
        return True

    unsafe: list[list[str]] = []
    for part in parts:
        sc = part if isinstance(part, Simple) else _simple_from_tokens(part)
        texts = sc.texts
        if texts and texts[0] == "cd" and not sc.writes and not sc.redirect_first and not sc.inputs:
            target = [w for w in sc.words[1:] if not w.text.startswith("-")]
            raw = to_native(target[0].text) if len(target) == 1 and not target[0].glob else ""
            dest = (
                None
                if not raw or has_expansion(raw, benign_ok=False) or any(c in raw for c in "*?[")
                else expand_user(raw)
            )
            if (
                dest is not None
                and not dest.is_absolute()
                and os.environ.get("CDPATH")
                and not raw.startswith(".")
            ):
                dest = None  # CDPATH may send a relative `cd` anywhere
            new = [] if dest is None else [dest if dest.is_absolute() else c / dest for c in cwds]
            logical = [Path(os.path.normpath(d)) for d in new]  # bash's cd resolves .. before symlinks
            if dest is None or not all(inside(d) for d in [*new, *logical]):
                unsafe.append(texts)  # `cd`, `cd -`, `cd $HOME`, `cd ~-`, `cd */`, or outside the workspace
                continue
            # bash's cd lands on the logical path (`a/../x` is x, whatever a links to): judge from there
            cwds = list(dict.fromkeys([*cwds, *(d.resolve() for d in new), *(d.resolve() for d in logical)]))
            continue
        if not is_read_only(sc, path_ok, cwds, program_ok=program_ok, to_native=to_native):
            unsafe.append(texts)
    return unsafe
