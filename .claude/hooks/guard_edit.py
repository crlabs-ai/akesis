#!/usr/bin/env python3
"""Claude Code PreToolUse guard for the Edit and Write tools in the Akesis repository.

Denies edits to the files that register and implement the repository's hooks:
`.claude/settings.json`, `.claude/settings.local.json`, everything under `.claude/hooks/` (this
file and guard_bash.py included) and the user's `~/.claude/settings.json` (`disableAllHooks`).
Paths are resolved against the hook event's cwd and the workspace, normalised, followed through
symlinks, and compared by inode (hard links). Input that cannot be read or resolved is denied.

Scope: Edit and Write tool calls only. Bash commands are judged by guard_bash.py. Neither is an
operating-system security boundary: other tools, MCP servers and processes outside Claude Code
need their own controls. Stdlib-only, no network. Tests: tests/unit/test_claude_edit_guard.py.
"""

from __future__ import annotations

import json
import os
import sys

SETTINGS = ("settings.json", "settings.local.json")
FILE_TOOLS = frozenset(("Edit", "Write", "MultiEdit", "NotebookEdit"))
PATH_KEYS = ("file_path", "notebook_path")
# Longer paths cannot be opened (ENAMETOOLONG); resolving 100,000 components took over 1 s.
PATH_MAX = 4096
Verdict = tuple[str, str] | None


def _workspaces() -> list[str]:
    """This file's own repository (`<root>/.claude/hooks/guard_edit.py`) and $CLAUDE_PROJECT_DIR."""
    roots = [os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))]
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if project and os.path.isabs(project):
        roots.append(project)
    return roots


def _protected(roots: list[str]) -> tuple[list[str], list[str]]:
    """(files, directories) to protect, each spelled both as written and with symlinks resolved."""
    files = [os.path.join(os.path.expanduser("~"), ".claude", "settings.json")]
    dirs = []
    for root in roots:
        files += [os.path.join(root, ".claude", name) for name in SETTINGS]
        dirs.append(os.path.join(root, ".claude", "hooks"))
    files += [os.path.realpath(f) for f in files]
    dirs += [os.path.realpath(d) for d in dirs]
    return files, dirs


def _inodes(files: list[str], dirs: list[str]) -> set[tuple[int, int]]:
    """Identities of the protected files that exist, to catch hard links and symlinks to them."""
    found = set()
    for path in files + [os.path.join(d, n) for d in dirs for n in _listing(d)]:
        try:
            st = os.stat(path)
        except OSError:
            continue
        found.add((st.st_dev, st.st_ino))
    return found


def _listing(directory: str) -> list[str]:
    try:
        return os.listdir(directory)
    except OSError:
        return []


def _candidates(path: str, bases: list[str]) -> set[str]:
    """Every spelling of the target: from each base, with `~` expanded, normalised, resolved.
    The path is also resolved as written: the system follows `link/..` through the link, while
    normpath would drop both parts first."""
    spelled = {path, os.path.expanduser(path)}
    joined = {os.path.join(b, p) for b in bases for p in spelled}
    absolute = {os.path.normpath(p) for p in joined}
    return absolute | {os.path.realpath(p) for p in absolute | joined}


def _hits(candidate: str, files: list[str], dirs: list[str]) -> bool:
    # casefold: on a case-insensitive filesystem `.Claude/Settings.json` is the same file
    c = candidate.casefold()
    return any(c == f.casefold() for f in files) or any(
        c == d.casefold() or c.startswith(d.casefold() + os.sep) for d in dirs
    )


def check(path: str, cwd: str | None, roots: list[str]) -> Verdict:
    """Judge one target path. cwd is the hook event's cwd; relative paths are resolved from it
    and from every workspace root, and any spelling that reaches a protected file denies."""
    if "\0" in path or not path.strip() or len(path) > PATH_MAX:
        return "deny", "The target path cannot be resolved."
    bases = ([cwd] if cwd else []) + roots
    files, dirs = _protected(roots)
    candidates = _candidates(path, bases)
    if any(_hits(c, files, dirs) for c in candidates):
        return "deny", f"{path} registers or implements the repository's Claude Code hooks."
    inodes = _inodes(files, dirs)
    for candidate in candidates:
        try:
            st = os.stat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            continue  # a new file: its resolved path was judged above
        except OSError as error:  # loops, permissions, overlong names: cannot be shown safe
            return "deny", f"The target path cannot be resolved ({type(error).__name__})."
        if (st.st_dev, st.st_ino) in inodes:
            return "deny", f"{path} is a link to a hook or hook configuration file."
    return None


def judge(raw: str) -> Verdict:
    """Judge a PreToolUse event. A file tool whose target cannot be read is denied; another tool
    is judged only by the path it names, if any."""
    event = json.loads(raw)
    if not isinstance(event, dict):
        return "deny", "Malformed hook input."
    tool = event.get("tool_name")
    tool_input = event.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return "deny", "Hook input without a tool name and input."
    paths = [tool_input[k] for k in PATH_KEYS if k in tool_input]
    if tool in FILE_TOOLS and not paths:
        return "deny", f"{tool} call without a target path."
    if not all(isinstance(p, str) for p in paths):
        return "deny", "The target path is not a string."
    cwd = event.get("cwd")
    cwd = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None
    roots = _workspaces()
    verdicts = [check(p, cwd, roots) for p in paths]
    return next((v for v in verdicts if v), None)


def main() -> int:
    try:
        verdict = judge(sys.stdin.read())
    except Exception as error:  # never let a guard bug authorize an edit
        verdict = "deny", f"The edit guard could not check this call ({type(error).__name__})."
    if verdict:
        decision, reason = verdict
        output = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": f"Akesis edit guard: {reason}",
            }
        }
        print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
