#!/usr/bin/env python3
"""PreToolUse hook. Exit 2 blocks the tool call and shows stderr to Claude; exit 0 allows it.

  1. .env.live may not be read by any tool. Shell commands may not mention it at all.
  2. kernel/circuit_breaker.py, risk/risk_wall.py, LOCKED_BY_BREAKER and STOP.flag may be read, never
     changed.

Shell rule for (2): a command segment naming a protected file is refused unless its program is on
the read-only list. Unparseable input and internal errors also exit 2 (exit 1 would NOT block).

This stops accidents and direct attempts. It is not a security boundary: a script that builds the
path at run time gets past any text inspection. Keep live keys off machines where agents run, and
require human review of kernel/ on the remote.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = ".env.live"
PROTECTED = (ROOT / "kernel/circuit_breaker.py", ROOT / "risk/risk_wall.py",
             ROOT / "runtime/desk/LOCKED_BY_BREAKER", ROOT / "runtime/desk/STOP.flag")

SECRET_RE = re.compile(r"\.env\.live(?!\.example\b)|\.env\.?[$`]", re.I)
PROTECTED_RE = re.compile(r"(?<!\w)(circuit_breaker|risk_wall)\.py|LOCKED_BY_BREAKER|STOP\.flag", re.I)

READ_TOOLS = {"Read", "Grep", "Glob", "LS", "NotebookRead", "SendUserFile"}
# Free text, not paths: documents may discuss the protected files.
TEXT_KEYS = {"content", "old_string", "new_string", "new_source", "prompt", "description", "message",
             "pattern", "query", "caption"}
READ_CMDS = {"cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "wc", "ls", "stat",
             "file", "diff", "cmp", "md5sum", "sha256sum", "echo", "printf", "test", "[", "cd", "nl"}
READ_GIT = {"add", "commit", "diff", "log", "show", "status", "blame", "ls-files"}
# Programs that change files when merely given a directory or a glob.
TREE_CMDS = {"rm", "mv", "chmod", "chown", "shred", "rsync", "sed", "perl", "find", "black", "isort",
             "autopep8", "ruff", "truncate"}


class Blocked(Exception):
    pass


def _strings(obj, key: str = ""):
    if isinstance(obj, str):
        yield key, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(v, str(k))
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v, key)


def _resolve(token: str, cwd: Path) -> Path:
    return Path(os.path.realpath(cwd / os.path.expanduser(token.removeprefix("file://"))))


def _braces(token: str) -> list[str]:
    m = re.search(r"\{([^{}]*,[^{}]*)\}", token)
    if not m:
        return [token]
    return [x for alt in m[1].split(",") for x in _braces(token[:m.start()] + alt + token[m.end():])]


def _is_secret(token: str, cwd: Path) -> bool:
    for t in _braces(token):
        name = t.rstrip("/").rsplit("/", 1)[-1].lower()
        # A shell glob matches a dotfile only if it starts with a literal dot.
        if name.startswith(".") and fnmatch.fnmatchcase(SECRET, name):
            # A bare `.*` is usually a regex; as a glob it matters only where the file exists.
            if name != ".*" or (_resolve(t, cwd).parent / SECRET).exists():
                return True
        if SECRET_RE.search(t) or _resolve(t, cwd).name.lower() == SECRET:
            return True
    return False


def _hits_protected(token: str, cwd: Path, tree: bool) -> bool:
    for t in _braces(token):
        parts = _resolve(t, cwd).parts
        for p in PROTECTED:
            # Component by component: a shell `*` does not cross a slash.
            if len(parts) > len(p.parts) or not all(
                    fnmatch.fnmatchcase(want.lower(), glob.lower()) for want, glob in zip(p.parts, parts)):
                continue
            if len(parts) == len(p.parts) or (tree and p.exists()):
                return True
    return False


def check_path(tool: str, value: str, cwd: Path) -> None:
    if "\n" in value or len(value) > 4096:
        return
    if _is_secret(value, cwd):
        raise Blocked(f"{SECRET} holds live credentials and may not be read by any tool")
    if tool not in READ_TOOLS and _hits_protected(value, cwd, tree=False):
        raise Blocked("the breaker, the risk wall and the lock and stop files may only be changed by a human")


def _is_read_only(prog: str, args: list[str]) -> bool:
    if prog == "git":
        return bool(args) and args[0] in READ_GIT
    if prog == "sed":
        return not any(re.match(r"-\w*i|--in-place", a) for a in args)
    if prog == "find":
        return not any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for a in args)
    if prog == "ruff":
        return args[:1] == ["check"] and "--fix" not in args
    return prog in READ_CMDS


def check_shell(command: str, cwd: Path) -> None:
    text = re.sub(r"\\\n", " ", command)
    text = re.sub(r"['\"\\]", "", text)  # .env.l"iv"e and .env.li\ve are the same file
    if SECRET_RE.search(text):
        raise Blocked(f"{SECRET} holds live credentials and may not be used in a shell command")
    for segment in re.split(r"&&|\|\||[;|&\n()`]", re.sub(r"\d?>&\d|&>", ">", text)):
        words = [w for w in re.sub(r"([<>]+)", r" \1 ", segment).split()]
        while words and (re.match(r"\w+=", words[0]) or words[0] in {"sudo", "command", "time", "then", "do"}):
            words.pop(0)
        if not words:
            continue
        prog, args = os.path.basename(words[0]), words[1:]
        for w in words:
            if _is_secret(w.split("=", 1)[-1], cwd):
                raise Blocked(f"this command would read {SECRET}")
        if prog in {"grep", "egrep", "fgrep"} and any(re.match(r"-\w*[rR]|--(dereference-)?recursive", a) for a in args):
            for d in [cwd, *(_resolve(a, cwd) for a in args if not a.startswith("-"))]:
                if (d / SECRET).exists():
                    raise Blocked(f"a recursive grep here would read {SECRET}; use the Grep tool or rg")

        for op, target in zip(words, words[1:]):
            if op.startswith(">") and (PROTECTED_RE.search(target) or _hits_protected(target, cwd, tree=False)):
                raise Blocked("shell redirect into a protected file")

        if not _is_read_only(prog, args):
            operands = args[:-1] if prog == "mv" else args  # moving INTO a parent directory is fine
            tree = prog in TREE_CMDS or (prog == "git" and args[:1] in (["restore"], ["checkout"], ["rm"], ["mv"]))
            if PROTECTED_RE.search(segment) or any(_hits_protected(a, cwd, tree) for a in operands):
                raise Blocked(f"`{prog}` could change the breaker, the risk wall or a lock or stop file; a human must do that")
        if prog == "cd" and args:
            cwd = _resolve(args[0], cwd)


def check(event: dict) -> None:
    tool, tool_input = event["tool_name"], event["tool_input"]
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        raise ValueError("unexpected hook payload")
    cwd = Path(event.get("cwd") or ROOT)
    for key, value in _strings(tool_input):
        if key == "command":
            check_shell(value, cwd)
        elif key not in TEXT_KEYS:
            check_path(tool, value, cwd)


def main() -> int:
    try:
        check(json.load(sys.stdin))
    except Blocked as e:
        print(f"BLOCKED by guard_sandbox: {e}.", file=sys.stderr)
        return 2
    except Exception as e:  # fail closed
        print(f"BLOCKED by guard_sandbox: could not inspect this call ({type(e).__name__}: {e}).", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
