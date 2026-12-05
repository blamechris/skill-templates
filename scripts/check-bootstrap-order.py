#!/usr/bin/env python3
"""check-bootstrap-order.py — the machine bootstrap in generic/session-lifecycle.md
must copy the shared usage engine before any script that imports it (#398).

`usage_accounting.py` is imported from their own directory by the usage scripts
in assets/scripts/. A new caller beside an old engine fails: an ImportError for
the row and checkpoint scripts, a KeyError at scan time for the trend. The
bootstrap block also copies callers into ~/.claude/scripts/, where
usage-trend.py may be a symlink into ~/.claude/usage-history/, so a caller copy
can land in either directory. The rule is therefore:

  1. Every directory that a fenced `cp` delivers an importer to also receives
     the engine from a fenced `cp`.
  2. Every engine copy happens in a command BEFORE the first command that
     copies any importer. A command copying both counts as a violation, since
     it cannot finish the other directory first.
  3. The prose says the two engine copies must be the same file version.

Importers are found structurally: any `import usage_accounting` or
`from usage_accounting import` statement anywhere in assets/scripts/*.py
(parsed with `ast`, so indented and comma-listed imports count and docstrings
do not), test files excluded. A new caller is covered the day it lands.

Limits: this reads fenced `cp` commands, including simple `sudo` and `command`
prefixes, in document order, with backslash continuations joined and
`&&`/`;`/`||` split. A relevant logical line that cannot be split into
parseable shell words exits 2, including ambiguous quoted separators.
The check does not run commands, follow `cd`, or resolve shell
variables beyond spelling `$HOME`/`${HOME}` as `~`. A command part that names
`assets/scripts` must be a parseable `cp` with plain sources, one destination
and supported options. Unknown flags, conditional copies and directory copies
make the check exit 2. Relevant lines with redirects, leftover control
operators, command substitutions, inline `#`, single quotes or backslashes
after line continuation also exit 2. An unquoted, standalone `~` destination
is supported. Attached option values can use an explicit path or an intact
`$HOME`/`${HOME}` expansion, including in double quotes. Other dollar syntax
and quotes adjoining `~` are unsupported. Paths with glob or brace expansions
exit 2, as do variable sources and destination variables outside the supported
home prefix. A source such as `$SCRIPTS/usage-row.py` does not spell
`assets/scripts`, so it is ignored.
Rule 3 is a text-presence test, so a sentence that negates it still passes
(the inversion class of #226).

Usage: check-bootstrap-order.py [--root DIR]
Exit:  0 the block copies the engine first, everywhere a caller goes
       1 at least one violation (every violation is reported)
       2 cannot check: the template or assets/scripts is missing, no importer
         was found, or no fenced `cp` copies an importer (a check over zero
         cases must not report success)
"""
import argparse
import ast
import re
import shlex
import sys
from pathlib import Path

ENGINE = "usage_accounting.py"
TEMPLATE = "generic/session-lifecycle.md"
ENGINE_MOD = "usage_accounting"
CP_SHORT_FLAGS = "fpv"
CP_LONG_FLAGS = {"--force", "--verbose"}
# Check the raw spelling before shlex removes quotes and escapes.
UNSUPPORTED_SHELL = re.compile(
    r"""[#<>|&()`'\\]|"~|~"|\$(?!\{HOME\}|HOME(?![A-Za-z0-9_]))"""
)
UNRESOLVED_PATH = re.compile(r"[*?\[${}]")
SAME_VERSION = re.compile(
    r"usage_accounting\.py`?[\s\S]{0,160}?\bsame\s+(?:file\s+)?version"
    r"|\bsame\s+(?:file\s+)?version[\s\S]{0,160}?usage_accounting\.py"
)


class Unparseable(Exception):
    pass


def imports_engine(source):
    """True if any import statement in `source` names the engine module."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(a.name == ENGINE_MOD for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == ENGINE_MOD and not node.level:
            return True
    return False


def norm_dest(d):
    for home in ("${HOME}", "$HOME"):
        if d == home or d.startswith(home + "/"):
            d = "~" + d[len(home):]
    return d.rstrip("/") + "/"


def fenced_commands(text):
    """Logical shell lines inside ``` fences, continuations joined, in order."""
    out, in_fence, pending = [], False, None
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            if pending is not None:
                # Preserve a dangling escape for the command parser to reject.
                out.append(pending + "\\")
                pending = None
            continue
        if not in_fence:
            continue
        logical_line = (pending or "") + line
        if logical_line.lstrip().startswith("#"):
            pending = None
            continue
        trailing_escapes = len(line) - len(line.rstrip("\\"))
        if trailing_escapes % 2:
            pending = logical_line[:-1]
            continue
        out.append(logical_line)
        pending = None
    if pending is not None:
        out.append(pending + "\\")
    return out


def cp_operands(tokens):
    """Read sources and one destination from the supported subset of cp flags."""
    destination, sources = None, []
    options = True
    args = iter(tokens)
    for arg in args:
        if not options or arg == "-" or not arg.startswith("-"):
            sources.append(arg)
            continue
        if arg == "--":
            options = False
            continue
        if arg in CP_LONG_FLAGS:
            continue

        if arg.startswith("--"):
            option, attached, target = arg.partition("=")
            if option != "--target-directory":
                raise Unparseable
        else:
            # -t takes the rest of its cluster, or the next token, as its argument.
            flags, target_flag, target = arg[1:].partition("t")
            if any(flag not in CP_SHORT_FLAGS for flag in flags):
                raise Unparseable
            if not target_flag:
                continue
            attached = bool(target)
        if attached and target.startswith("~"):
            raise Unparseable
        if not attached:
            target = next(args, "")
            if target.startswith("-"):
                raise Unparseable
        if not target or destination is not None:
            raise Unparseable
        destination = target

    if destination is None and len(sources) >= 2:
        destination = sources.pop()
    if not destination or not sources:
        raise Unparseable
    destination = norm_dest(destination)
    if UNRESOLVED_PATH.search(destination) or any(
        not source or UNRESOLVED_PATH.search(source) for source in sources
    ):
        raise Unparseable
    return sources, destination


def mentions_scripts(line):
    """Detect the path in raw text or in complete tokens before a lexer error."""
    if "assets/scripts" in line:
        return True
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return any("assets/scripts" in token for token in lexer)
    except ValueError:
        return False


def cp_commands(lines):
    """(sources, destination) for each `cp` command, one per `;`/`&&`/`||` part."""
    out = []
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        parts = re.split(r"&&|;|\|\|", line)
        try:
            commands = [shlex.split(part) for part in parts]
        except ValueError:
            unsupported = True
        else:
            unsupported = any(UNSUPPORTED_SHELL.search(part) for part in parts)
        if unsupported:
            # An operator or a quote can change adjacent parts of this line.
            if mentions_scripts(line):
                raise Unparseable(line.strip())
            continue
        for part, toks in zip(parts, commands):
            relevant = "assets/scripts" in part or any("assets/scripts" in token for token in toks)
            while toks and toks[0] in ("sudo", "command"):
                toks = toks[1:]
            if not toks or toks[0] != "cp":
                if relevant:
                    raise Unparseable(part.strip())
                continue
            try:
                sources, destination = cp_operands(toks[1:])
            except Unparseable:
                if relevant:
                    raise Unparseable(part.strip()) from None
                continue
            out.append(([Path(source).name for source in sources], destination))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    root = Path(ap.parse_args().root)

    tpl, scripts = root / TEMPLATE, root / "assets" / "scripts"
    try:
        text = tpl.read_text(encoding="utf-8")
    except OSError as e:
        print(f"cannot check: {TEMPLATE} unreadable ({e})")
        return 2
    if not scripts.is_dir():
        print("cannot check: assets/scripts/ is missing")
        return 2
    importers = set()
    for p in sorted(scripts.glob("*.py")):
        if p.name == ENGINE or p.stem.endswith("_test") or p.stem.endswith(".test"):
            continue
        try:
            if imports_engine(p.read_text(encoding="utf-8")):
                importers.add(p.name)
        except (OSError, SyntaxError, ValueError) as e:
            print(f"cannot check: {p} unreadable or not parseable ({e})")
            return 2
    if not importers:
        print(f"cannot check: no script in assets/scripts imports {ENGINE}")
        return 2

    try:
        cmds = cp_commands(fenced_commands(text))
    except Unparseable as e:
        print(f"cannot check: a fenced command in {TEMPLATE} names assets/scripts but is not "
              f"plain sources and one destination: {e}")
        return 2
    first_caller = next((i for i, (srcs, _) in enumerate(cmds) if importers & set(srcs)), None)
    if first_caller is None:
        print(f"cannot check: no fenced `cp` in {TEMPLATE} copies a script that imports {ENGINE}")
        return 2

    errors = []
    caller_dests = {d for srcs, d in cmds if importers & set(srcs)}
    engine_at = {}  # dest -> index of the first command delivering the engine there
    for i, (srcs, d) in enumerate(cmds):
        if ENGINE in srcs and d in caller_dests:
            engine_at.setdefault(d, i)
    for d in sorted(caller_dests - set(engine_at)):
        errors.append(f"a caller is copied to {d} but {ENGINE} never is")
    for d, i in sorted(engine_at.items(), key=lambda kv: kv[1]):
        if i >= first_caller:
            srcs = cmds[first_caller][0]
            who = ", ".join(sorted(importers & set(srcs)))
            errors.append(
                f"{ENGINE} reaches {d} in copy command {i + 1}, not before copy command "
                f"{first_caller + 1}, which already copies its caller(s) {who}"
            )
    if not SAME_VERSION.search(text):
        errors.append(
            f"{TEMPLATE} no longer says the two copies of {ENGINE} must be the same file version"
        )

    for e in errors:
        print(f"::error file={TEMPLATE}::{e}")
    if errors:
        return 1
    print(
        f"OK: {ENGINE} reaches {', '.join(sorted(engine_at))} before any of "
        f"{len(importers)} importer(s) is copied"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
