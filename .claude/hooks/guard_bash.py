#!/usr/bin/env python3
"""Claude Code PreToolUse guard for Bash commands in the Akesis repository.

Deterministic, stdlib-only, no network. Denies commands that destroy uncommitted work, stage
everything, merge, force-push or read secrets; asks before commits, pushes and anything aimed at
the development database port. Protects everything under .claude/hooks/ from writes, and asks about
archives, patches and Git configuration that can change it. Commands it cannot analyze are asked
about; malformed hook input is denied. This is defense-in-depth against mistakes, NOT a security
boundary: what a script or build tool writes internally is not visible here.

Disable: remove the PreToolUse entry from .claude/settings.json, or set
AKESIS_DISABLE_BASH_GUARD=1 for one session. Tests: tests/unit/test_claude_bash_guard.py.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any

SECRET_FILE = re.compile(
    r"(^|/)(\.env(\.(?!example$|sample$|template$)[\w.-]+)?|\.envrc|id_rsa|id_ed25519|credentials\.json"
    r"|[\w.-]+\.pem|[\w.-]+\.key|proc/[^/\s]+/environ)$"
)
# Names a secret file can have, and ordinary names, to judge what a glob such as `.env*` can match.
SECRET_SAMPLES = (
    *(".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"),
    *("x.pem", "x.key", "credentials.json", "environ"),
)
PLAIN_SAMPLES = ("README.md", "main.py", "data.json", "notes.txt", "Makefile", ".gitignore")
SECRET_NAME = re.compile(r"(?i)(^|_)(TOKEN|SECRET|PASSW(OR)?D|KEY|APIKEY|CREDENTIALS?|PAT)(_|$)")
SECRET_VAR = re.compile(r"\$\{?[#!]?([A-Za-z_]\w*)")
# `${!name}` reads the variable whose name is in `name` (`${!prefix*}` only lists names).
INDIRECT = re.compile(r"\$\{!([A-Za-z_]\w*)(?![\w*@])")
# `n=GITHUB_TOKEN`: `n` now names a secret, for `${!n}` or a nameref (`declare -n n=…; $n`).
SECRET_ALIAS = re.compile(r"(?<![\w$])([A-Za-z_]\w*)=(['\"]?)([A-Za-z_]\w*)\2(?!\w)")
NAMEREF = re.compile(r"(?<![\w-])(declare|typeset|local)\s+(-\w+\s+)*-[a-zA-Z]*n")
# /proc/<pid>/environ after normalisation: self, thread-self, a pid, or one built by expansion.
PROC_ENVIRON = re.compile(r"(^|/)(self|thread-self|\d+|[^/\s]*[$*?\[][^/\s]*)/environ$")
DEV_DB_PORT = re.compile(r"(?<!\d)5436(?!\d)")
BRACE = re.compile(r"\{[^{}\s]*(,|\.\.)[^{}\s]*\}")
DEV_DB = re.compile(r"akesis-postgres|postgres_data|(?<!\d)5436(?!\d)")
TEMP_DIRS = ("/tmp", "/var/tmp")
BRACE_LIMIT = 64


# Commands that run another command from their arguments. Every argument suffix is inspected, so
# their option syntax (`env -u NAME`, `timeout 5`, `sudo -E`) needs no per-tool table.
WRAPPERS = frozenset(
    "env sudo doas command builtin exec time nohup nice ionice timeout stdbuf setsid xargs flock "
    "unshare strace ltrace watch parallel chronic find uv uvx poetry pipx npx trap su "
    "script busybox runuser chroot systemd-run tmux screen".split()
)
# Interpreters whose one-liner (`python3 -c CODE`) can run anything; CODE is not parsed.
INTERPRETERS = re.compile(r"^(python[\d.]*|perl|ruby|node|php|lua)$")
SPAWNING_CODE = re.compile(
    r"system|popen|subprocess|spawn|exec|child_process|`|rmtree|unlink|remove|\.env|id_rsa"
    r"|id_ed25519|environ|credential|\.pem|token|settings[.\w]*\.json|guard_(bash|edit)"
)
SHELLS = frozenset("sh bash zsh dash ksh fish".split())
# Programs judged on their own; an unknown program whose arguments start one of them may run it.
GUARDED = frozenset("git gh rm docker docker-compose podman ssh".split()) | SHELLS
# Global options. An option that is not listed asks: it may take a value, and reading that value
# as the subcommand would hide what really runs.
GIT_VALUED = frozenset("-C -c --git-dir --work-tree --namespace --config-env --attr-source".split())
GIT_FLAGS = frozenset(
    "-v --version -h --help --exec-path --html-path --man-path --info-path -p --paginate -P "
    "--no-pager --no-replace-objects --no-lazy-fetch --no-optional-locks --no-advice --bare "
    "--literal-pathspecs --glob-pathspecs --noglob-pathspecs --icase-pathspecs".split()
)
DOCKER_VALUED = frozenset(
    "--context -c --host -H --config --log-level -l --tlscacert --tlscert --tlskey".split()
)
DOCKER_FLAGS = frozenset("-D --debug --tls --tlsverify -v --version --help".split())
GH_API_VALUED = frozenset(
    "--method --header --field --raw-field --input --jq --template --preview --cache "
    "--hostname".split()
)
GH_API_FLAGS = frozenset("--include --paginate --slurp --silent --verbose --help".split())
GH_API_LETTERS = {
    "X": "--method",
    "H": "--header",
    "F": "--field",
    "f": "--raw-field",
    "q": "--jq",
    "t": "--template",
    "p": "--preview",
}
# awk program text, string literals removed: system(), a pipe to or from a command, a coprocess.
AWK_SPAWNS = re.compile(r"\bsystem\s*\(|\|\s*getline|\|&|\bprintf?\b[^;}\n]*(?<!\|)\|(?!\|)")
AWK_STRING = re.compile(r'"((?:\\.|[^"\\\n])*)"')
# pytest and mypy options that write files or directories.
TEST_WRITES = re.compile(
    r"^(--junit-?xml|--basetemp|--log-file|--cache-dir|--result-log|--report-log|--cov-report"
    r"|--[a-z-]+-report|-o)"
)
# Programs that only print or search their arguments, never run them.
INERT = frozenset(
    "echo printf grep egrep fgrep rg man which type whereis whatis apropos help".split()
)
# Programs that only read the guard's own files (`cat`, linters, `python3 guard_bash.py`); any
# other program naming them may change them. Interpreter one-liners are judged by SPAWNING_CODE.
READERS = INERT | frozenset(
    "cat less more head tail wc diff cmp ls stat file jq bat md5sum sha256sum".split()
    + "ruff mypy pytest".split()
)
DELETERS = frozenset("rm rmdir unlink shred mv".split())
GUARD_NAMES = frozenset(("settings.json", "settings.local.json", "guard_bash.py", "guard_edit.py"))
# Writers that copy over or link to a path; naming a .git path with one of them asks.
COPIERS = frozenset("cp ln install rsync dd truncate tee".split())
# find tests. A name test with a literal part (`*.pyc`) or -empty narrows -delete; the others may
# match everything (`-regex '.+'`, `-size -100G`), so they cannot be shown to narrow it.
FIND_NAMES = frozenset("-name -iname -path -ipath -wholename -iwholename".split())
FIND_UNSURE = frozenset(
    "-regex -iregex -newer -mtime -mmin -atime -amin -ctime -cmin -size -user -group -links -perm "
    "-uid -gid -inum -samefile -used -newermt -newerct -newerat -lname -ilname -fstype".split()
)
FIND_BROADENING = frozenset("-o -or , ! -not".split())  # alternatives and negation widen a match
SSH_VALUED = frozenset("BbcDEeFIiJLlmOoPpQRSWw")  # ssh options that take a value
COMMAND_OPTION = re.compile(r"-[a-zA-Z]*c|--command")  # `script -qc CMD`, `su -c CMD`, `expect -c`
KEYWORDS = frozenset("! { } if then elif else fi while until do done coproc".split())
ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*(\[[^]]*\])?\+?=")
OPERATORS = ("<<<", "<<-", "&>>", "&&", "||", ";;", "|&", "<<", ">>", ">&", "<&", "<>", ">|", "&>")
PROTECTED = frozenset(
    ("main", "heads/main", "refs/heads/main", "origin/main", "refs/remotes/origin/main")
)
# Archive and patch tools write the files named inside their input, which this guard cannot see.
UNPACKERS = frozenset("patch gpatch tar gtar bsdtar unzip cpio 7z 7za".split())
# Git subcommands that only read, or stage, the paths they name. Others may write them.
GIT_READS = frozenset(
    "add stage diff diff-tree log show status blame grep ls-files ls-tree rev-parse rev-list "
    "cat-file check-ignore check-attr hash-object merge-base describe shortlog".split()
)
# Inline interpreter code that names the hook configuration, or unpacks an archive.
HOOK_CODE = re.compile(r"\.claude|guard_(bash|edit)")
ARCHIVE_CODE = re.compile(r"unpack_archive|extractall|tarfile|zipfile|ZipFile")
# Git settings that disable or replace hooks / run a program on ordinary commands.
HOOK_CONFIG = ("core.hookspath", "core.fsmonitor")
COMMAND_CONFIG = re.compile(
    r"core\.(sshcommand|pager|editor|askpass|gitproxy|attributesfile|worktree)$|sequence\.editor$"
    r"|(alias|pager|include|includeif|filter|credential|gpg|url|uploadpack)\."
    r"|diff\.(external$|.*\.(command|textconv)$)|merge\..*\.driver$"
)
INERT_VALUES = ("", "cat", "false")  # `-c core.pager=cat`: runs nothing that changes files
GIT_CONFIG_ENV = re.compile(r"^GIT_CONFIG(_GLOBAL|_SYSTEM|_PARAMETERS|_COUNT|_(KEY|VALUE)_\d+)?=")
# Environment variables that name a program Git (or its pager) runs, with their harmless values.
_QUIET = ("", "true", "false", ":", "cat", "/bin/true", "/bin/false")
RUNS_PROGRAM: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("GIT_PAGER", "PAGER"), (*_QUIET, "less", "more")),
    **dict.fromkeys(("GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "VISUAL", "EDITOR"), _QUIET),
    **dict.fromkeys(("GIT_ASKPASS", "SSH_ASKPASS", "GIT_EXTERNAL_DIFF"), _QUIET),
    **dict.fromkeys(("GIT_SSH", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND"), ("",)),
    **dict.fromkeys(("GIT_EXEC_PATH", "GIT_TEMPLATE_DIR", "LESSOPEN", "LESSCLOSE"), ("",)),
    # lesskey files and content can set LESSOPEN, which less runs
    **dict.fromkeys(("LESSKEY", "LESSKEYIN", "LESSKEY_CONTENT"), ("",)),
    **dict.fromkeys(("LESSKEY_SYSTEM", "LESSKEYIN_SYSTEM"), ("",)),
}
# `LESS` holds less options: `+!cmd` runs a command, `-O FILE` overwrites, `--lesskey-*` loads
# settings. Only display flags are harmless; each word is matched alone, so this stays linear.
LESS_FLAG = re.compile(
    r"-?[FRXSKQMJWGeEiImnqrs]+|-x\d+"
    r"|--(RAW-CONTROL-CHARS|quit-if-one-screen|no-init|chop-long-lines|ignore-case)"
)
CONFIG_HOMES = ("HOME", "XDG_CONFIG_HOME")  # Git reads its global configuration from there
ENV_SETTING = re.compile(r"^([A-Za-z_]\w*)\+?=(.*)", re.DOTALL)
EXPORTERS = frozenset(("export", "declare", "typeset", "readonly", "local"))
ASSIGNED = re.compile(r"(?<!\w)(\w+)=([^\s;]*)")
LOOPED = re.compile(r"(?<![\w-])for\s+(\w+)\s+in\s([^;\n]*)")
LINK_LIMIT = 1000  # distinct write targets resolved through symlinks; more are asked about
MAX_DEPTH = 8
MAX_WRAPPED_ARGS = 200
MAX_COMMAND = 200_000  # characters; longer commands are asked about, bounding the hook's run time


class Unanalyzable(Exception):
    """The command uses syntax this guard cannot follow."""


@dataclass
class Word:
    text: str
    dynamic: bool = False  # value depends on expansion, so the text is not what will run
    redirect: bool = False


@dataclass
class Command:
    words: list[Word] = field(default_factory=list)
    heredocs: list[str] = field(default_factory=list)
    piped: bool = False  # reads the previous command's output
    secret_heredoc: bool = False  # an unquoted heredoc body expands a secret-named variable


def _parse(src: str, depth: int = 0) -> list[Command]:
    """Tokenize shell source into simple commands, including nested substitutions."""
    if depth > MAX_DEPTH:
        raise Unanalyzable("nested too deeply")
    commands: list[Command] = []
    _scan(src, 0, False, commands, depth)
    return commands


def _scan(src: str, i: int, nested: bool, out: list[Command], depth: int) -> int:
    """Scan from i; when nested, stop after the `)` closing a `$(`. Returns the next index."""
    if depth > MAX_DEPTH:
        raise Unanalyzable("nested too deeply")
    cmd = Command()
    text: list[str] = []
    started = dynamic = redirect = False
    heredoc: str | None = None  # operator awaiting its delimiter
    pending: list[tuple[str, bool, bool, Command]] = []  # delimiter, strip tabs, quoted, owner
    quoted = False
    parens = 0

    def end_word() -> None:
        nonlocal started, dynamic, redirect, heredoc, quoted
        if not started:
            return
        value = "".join(text)
        if heredoc:
            pending.append((value, heredoc == "<<-", quoted, cmd))
            heredoc = None
        else:
            cmd.words.append(Word(value, dynamic, redirect))
        text.clear()
        started = dynamic = redirect = quoted = False

    def end_command(piped: bool = False) -> None:
        nonlocal cmd
        end_word()
        # owners are appended in order and cmd is the newest command, so checking the last pending
        # heredoc is enough; scanning all of them made `cat <<A <<A … ; ; ;` quadratic
        if cmd.words or cmd.heredocs or pending and pending[-1][3] is cmd:
            out.append(cmd)
            cmd = Command()
        cmd.piped = piped or cmd.piped

    def substitution(at: int) -> int:
        """Handle `$...` or a backtick at `at`, in or outside double quotes."""
        nonlocal dynamic
        if src[at] == "`":
            stop = _backtick(src, at, out, depth)
        elif src.startswith("$(", at):
            stop = _scan(src, at + 2, True, out, depth + 1)
        elif src.startswith("${", at):
            stop = src.find("}", at) + 1
            if not stop or "$(" in src[at:stop] or "`" in src[at:stop]:
                raise Unanalyzable("complex parameter expansion")
        else:
            stop = at + 1
            if not (stop < len(src) and (src[stop].isalnum() or src[stop] in "_@*#?!$-")):
                text.append("$")
                return stop
        dynamic = True
        text.append(src[at:stop])
        return stop

    while i < len(src):
        c = src[i]
        if c == "\\":
            if src.startswith("\\\n", i):  # line continuation
                i += 2
                continue
            text.append(src[i + 1 : i + 2])
            started = quoted = True
            i += 2
        elif c == "'":
            j = src.find("'", i + 1)
            if j < 0:
                raise Unanalyzable("unterminated quote")
            text.append(src[i + 1 : j])
            started = quoted = True
            i = j + 1
        elif c == '"':
            started = quoted = True
            i += 1
            while i < len(src) and src[i] != '"':
                if src[i] == "\\" and src[i + 1 : i + 2] in ('"', "\\", "$", "`", "\n"):
                    text.append(src[i + 1 : i + 2].replace("\n", ""))
                    i += 2
                elif src[i] in "$`":
                    i = substitution(i)
                else:
                    text.append(src[i])
                    i += 1
            if i >= len(src):
                raise Unanalyzable("unterminated quote")
            i += 1
        elif src.startswith("$'", i):
            raise Unanalyzable("$'...' quoting")
        elif c in "$`":
            started = True
            i = substitution(i)
        elif c == "#" and not started:
            j = src.find("\n", i)
            i = len(src) if j < 0 else j
        elif c in " \t\r":
            end_word()
            i += 1
        elif c == "\n":
            end_command()
            i += 1
            for delim, strip, literal, owner in pending:
                body = []
                while True:
                    if i >= len(src):  # also catches `(( x << 2 ))` mistaken for a heredoc
                        raise Unanalyzable("unterminated heredoc")
                    j = src.find("\n", i)
                    j = len(src) if j < 0 else j
                    line = src[i:j]
                    i = j + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    body.append(line)
                joined = "\n".join(body)
                owner.heredocs.append(joined)
                if not literal:  # an unquoted heredoc still runs its substitutions
                    _heredoc_body(joined, out, depth, owner)
            pending.clear()
        elif c in ";&|()<>":
            op = next((o for o in OPERATORS if src.startswith(o, i)), c)
            i += len(op)
            if "<" in op or ">" in op:
                if started and "".join(text).isdigit():  # file descriptor, as in 2>&1
                    text.clear()
                    started = False
                end_word()
                if op in ("<<", "<<-"):
                    heredoc = op
                else:
                    redirect = True
            else:
                if op == "(":
                    parens += 1
                elif op == ")":
                    if nested and not parens:
                        if cmd.words and cmd.words[0].text == "case":
                            raise Unanalyzable("case inside $(...)")
                        end_command()
                        return i
                    parens -= 1
                end_command(piped=op in ("|", "|&"))
                redirect = False  # `<(cmd)`: the command inside is not a redirect target
        else:
            if c in "*?[" or c == "{" and BRACE.match(src, i):  # match at i: no O(n) slice
                dynamic = True
            text.append(c)
            started = True
            i += 1
    end_command()
    if nested:
        raise Unanalyzable("unterminated $(")
    return i


def _backtick(src: str, at: int, out: list[Command], depth: int) -> int:
    """Parse the `...` substitution opening at `at` into out. Returns the index after it."""
    j = at + 1
    while j < len(src) and src[j] != "`":
        j += 2 if src[j] == "\\" else 1
    if j >= len(src):
        raise Unanalyzable("unterminated backtick")
    out.extend(_parse(src[at + 1 : j].replace("\\`", "`"), depth + 1))
    return j + 1


def _heredoc_body(body: str, out: list[Command], depth: int, owner: Command) -> None:
    """Parse the substitutions an unquoted heredoc body runs. As in double quotes, `\\` escapes
    `$`, a backtick, `\\` and newline; everything else is literal text."""
    i = 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
        elif body.startswith("$(", i):  # $((...)) arithmetic parses as a nested group
            i = _scan(body, i + 2, True, out, depth + 1)
        elif body[i] == "`":
            i = _backtick(body, i, out, depth)
        else:
            found = SECRET_VAR.match(body, i)
            if found and _secret_name(found.group(1)):
                owner.secret_heredoc = True
            indirect = INDIRECT.match(body, i)
            if indirect and indirect.group(1) in _CONTEXT["aliases"]:
                owner.secret_heredoc = True
            i += 1


def _long(args: list[str], *options: str) -> bool:
    """A long option, including git's unambiguous abbreviations (`--har` for `--hard`)."""
    names = [a.split("=", 1)[0] for a in args if a.startswith("--") and len(a) > 2]
    return any(option.startswith(name) for name in names for option in options)


def _short(args: list[str], letters: str) -> bool:
    return any(
        a.startswith("-") and not a.startswith("--") and set(a[1:]) & set(letters) for a in args
    )


Verdict = tuple[str, str] | None


def _worst(*verdicts: Verdict) -> Verdict:
    for wanted in ("deny", "ask"):
        for verdict in verdicts:
            if verdict and verdict[0] == wanted:
                return verdict
    return None


def _git(words: list[Word]) -> Verdict:
    at = 1  # an index: slicing per option made `git -f -f -f …` quadratic
    config_ask: Verdict = None
    while at < len(words) and words[at].text.startswith("-"):
        option = words[at].text
        valued = option in GIT_VALUED
        name = option.split("=", 1)[0]
        attached = "=" in option and (name in GIT_VALUED or name in ("--exec-path", "--list-cmds"))
        if not (valued or option in GIT_FLAGS or attached):
            return "ask", f"Unrecognised git option `{option[:40]}`; the command cannot be judged."
        if option in ("-c", "--config-env") and at + 1 < len(words):
            config_ask = _worst(config_ask, _git_override(words[at + 1].text))
        elif option.startswith("--exec-path="):
            config_ask = "ask", "git --exec-path runs Git subcommands from another directory."
        elif option.startswith("--config-env="):
            config_ask = _worst(config_ask, _git_override(option.split("=", 1)[1]))
        elif option == "-C" and at + 1 < len(words) and ".claude" in words[at + 1].text:
            if not any(w.text in GIT_READS for w in words[at + 2 : at + 3]):
                config_ask = "ask", "git -C .claude may change the hooks or guard settings."
        at += 2 if valued else 1
    rest = words[at:]
    if not rest:
        return config_ask
    sub = rest[0].text
    args = [w.text for w in rest[1:]]
    if rest[0].dynamic:
        return "ask", "The git subcommand is built by shell expansion."
    return _worst(_git_rule(sub, args), config_ask, _git_dynamic(sub, rest[1:]))


def _git_override(setting: str) -> Verdict:
    """`-c key=value` or `--config-env key=VAR` for one command."""
    key, _, value = setting.partition("=")
    key = key.lower()
    if key.startswith(("alias.", "clean.", "push.", "remote.")):
        return "ask", "git -c override can change what the command does."
    # hooksPath has no harmless value: `cat` or `false` is a directory Git runs hooks from.
    inert: tuple[str, ...] = INERT_VALUES
    if key in HOOK_CONFIG:
        inert = ("false",) if key == "core.fsmonitor" else ()
    if (key in HOOK_CONFIG or COMMAND_CONFIG.match(key)) and value not in inert:
        return "ask", f"git -c {key} can run a program or replace the repository's hooks."
    return None


def _environment(command: Command, name: str, leading: int) -> Verdict:
    """Variables that make Git run a program, read another configuration or append to a file.
    For git, gh and programs that only print, only the assignments before the program count; so
    too for shells, eval and ssh, whose script argument is analyzed as a command of its own."""
    own = INERT | SHELLS | {"git", "gh", "eval", "ssh"}
    words = command.words[:leading] if name in own else command.words
    worst: Verdict = None
    for word in words:
        found = ENV_SETTING.match(word.text)
        if not found:
            if name in EXPORTERS and (word.text in RUNS_PROGRAM or word.text == "LESS"):
                reason = f"Exporting {word.text} can make Git run a program."
                worst = _worst(worst, ("ask", reason))
            continue
        key, value = found[1], found[2]
        if key.startswith("GIT_CONFIG") and GIT_CONFIG_ENV.match(word.text):
            reason = "GIT_CONFIG_* variables can set core.hooksPath or core.fsmonitor."
            worst = _worst(worst, ("ask", reason))
        elif key in RUNS_PROGRAM and (word.dynamic or value not in RUNS_PROGRAM[key]):
            worst = _worst(worst, ("ask", f"{key} names a program that Git may run."))
        elif key == "LESS" and (
            word.dynamic or not all(LESS_FLAG.fullmatch(flag) for flag in value.split())
        ):
            reason = "These LESS options can make less run a program or write a file."
            worst = _worst(worst, ("ask", reason))
        elif key in CONFIG_HOMES and _CONTEXT["git"]:
            reason = f"{key} changes which Git configuration, and so which programs, apply."
            worst = _worst(worst, ("ask", reason))
        elif key.startswith("GIT_TRACE"):  # Git appends its trace to an absolute path
            if word.dynamic:
                worst = _worst(worst, _dynamic_write(Word(value, True, True)))
            elif value.startswith("/"):
                worst = _worst(worst, _guard_write(value, True, "git", False))
                worst = _worst(worst, _linked_write(value, True, "git"))
    return worst


def _git_config(args: list[str]) -> Verdict:
    """Persistent `git config` writes. Reading a setting stays allowed."""
    names: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("-f", "--file", "--blob", "--type", "--default", "--comment"):
            skip = True
        elif not arg.startswith("-"):
            names.append(arg)
    actions = ("set", "unset", "get", "list", "edit", "rename-section", "remove-section")
    action = names.pop(0) if names and names[0] in actions else ""
    reading = ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list")
    if action in ("get", "list") or "-l" in args or _long(args, *reading):
        return None
    sections = _long(args, "--edit", "--rename-section", "--remove-section")
    if action in ("edit", "rename-section", "remove-section") or "-e" in args or sections:
        return "ask", "git config edits whole sections, possibly core.hooksPath or core.fsmonitor."
    unset = action == "unset" or _long(args, "--unset", "--unset-all")
    writes = action == "set" or unset or len(names) > 1 or _long(args, "--add", "--replace-all")
    if not writes or not names:
        return None
    key = names[0].lower()
    if key in HOOK_CONFIG:
        if unset:
            return "ask", f"Unsetting {key} changes which hooks Git runs."
        return "deny", f"Setting {key} can run a program or disable the repository's Git hooks."
    if COMMAND_CONFIG.match(key):
        return "ask", f"git config {key} can make ordinary Git commands run a program."
    return None


def _git_dynamic(sub: str, args: list[Word]) -> Verdict:
    risky = (
        "reset",
        "clean",
        "checkout",
        "restore",
        "switch",
        "branch",
        "stash",
        "worktree",
        "config",
    )
    if sub in risky and any(w.dynamic for w in args):
        return "ask", f"git {sub} has arguments built by shell expansion."
    return None


def _git_rule(sub: str, args: list[str]) -> Verdict:
    everything = (".", "./", ":/", "*", ":(top)")
    if sub in ("add", "stage") and (
        _long(args, "--all", "--update") or _short(args, "Au") or any(a in everything for a in args)
    ):
        return "deny", "Stage explicit paths only; `git add -A`/`.`/`-u` is not allowed."
    if sub == "reset" and _long(args, "--hard"):
        return "deny", "git reset --hard discards uncommitted work."
    if sub == "reset" and _long(args, "--keep", "--merge"):
        return "ask", "git reset --keep/--merge rewrites working-tree files, possibly the hooks."
    pager = any(re.match(r"-[nilIwvhHcEFGPqzp]*O", a) for a in args)  # `-nOvim`, not `-eFOO`
    if sub == "grep" and (pager or _long(args, "--open-files-in-pager")):
        return "ask", "git grep -O runs a program on the matching files."
    if sub == "clean" and (_short(args, "f") or _long(args, "--force")):
        return "deny", "git clean -f deletes untracked files."
    if sub in ("checkout", "restore", "switch"):
        forced = sub != "restore" and (_short(args, "f") or _long(args, "--force"))
        if forced or _long(args, "--discard-changes") or any(a in everything for a in args):
            return "deny", "Discarding all working-tree changes is not allowed."
    if sub == "rm" and not (_long(args, "--cached", "--dry-run") or _short(args, "n")):
        forced = _short(args, "f") or _long(args, "--force")
        if any(a in everything for a in args) and (forced or _short(args, "r")):
            if forced:
                return "deny", "git rm -f of the whole tree discards uncommitted work."
            return "ask", "git rm -r of the whole tree deletes every tracked file."
        if forced:
            return "ask", "git rm -f discards uncommitted changes in these paths."
    if sub == "stash" and args[:1] in (["drop"], ["clear"]):
        return "deny", "Dropping stashes deletes saved work."
    saving = sub == "stash" and (not args or args[0] in ("push", "save") or args[0][:1] == "-")
    if saving and (_short(args, "ua") or _long(args, "--include-untracked", "--all")):
        return "ask", "git stash -u/-a removes untracked files, the hooks and settings included."
    reports = _long(args, "--check", "--stat", "--numstat", "--summary")
    if sub == "apply" and (not reports or _long(args, "--apply")):
        return "ask", "git apply writes whatever files the patch names, possibly the hooks."
    if sub == "config":
        return _git_config(args)
    if sub in ("clone", "init"):
        if _long(args, "--template"):
            return "ask", f"git {sub} --template installs Git hooks from a directory."
        if sub == "clone":
            for at, arg in enumerate(args):
                if arg in ("-c", "--config") and at + 1 < len(args):
                    return _git_override(args[at + 1])
                if arg.startswith("--config="):
                    return _git_override(arg.split("=", 1)[1])
                if arg.startswith("-c") and len(arg) > 2:  # `-ccore.hooksPath=DIR`
                    return _git_override(arg[2:])
    if sub == "worktree" and args[:1] in (["remove"], ["prune"]):
        return "deny", "Removing worktrees can delete uncommitted work; ask the user to do it."
    if sub == "branch" and (_short(args, "dD") or _long(args, "--delete")):
        return "deny", "Deleting branches is left to the user."
    names = [a for a in args if not a.startswith("-")]
    if sub == "branch":
        # -f NAME [START], -m/-M [OLD] NEW, -C [SRC] DST: the moved or overwritten branch names.
        moved = names[:1] if _short(args, "f") or _long(args, "--force") else []
        if _short(args, "mM") or _long(args, "--move"):
            moved = names[:2]
        if _short(args, "C"):
            moved = names[-1:]
        if any(_protected(n) for n in moved):
            return "deny", "Moving, renaming or overwriting main is done by humans."
        if _short(args, "fMC") or _long(args, "--force"):
            return "ask", "git branch would overwrite an existing branch."
    if sub in ("checkout", "switch") and ("-B" in args or "-C" in args):
        at = args.index("-B" if "-B" in args else "-C")
        if _protected(args[at + 1] if at + 1 < len(args) else ""):
            return "deny", "Resetting main is done by humans."
        return "ask", f"git {sub} would reset an existing branch."
    if sub == "checkout" and not _short(args, "bBp") and _discards(args, names):
        return "ask", "git checkout with paths discards their uncommitted changes."
    if sub == "restore" and names:
        staged_only = (_short(args, "S") or _long(args, "--staged")) and not (
            _short(args, "W") or _long(args, "--worktree")
        )
        if not staged_only:
            return "ask", "git restore discards uncommitted changes in these paths."
    if sub == "read-tree":
        if _short(args, "u") and _long(args, "--reset"):
            return "deny", "git read-tree -u --reset discards uncommitted work."
        return "ask", "git read-tree rewrites the index."
    if sub == "checkout-index" and (_short(args, "f") or _long(args, "--force")):
        if _short(args, "a") or _long(args, "--all"):
            return "deny", "git checkout-index -a -f discards uncommitted work."
        return "ask", "git checkout-index -f overwrites working-tree files."
    if sub == "update-ref":
        if any(_protected(n) for n in names):
            return "deny", "Rewriting main is done by humans through a reviewed PR."
        return "ask", "git update-ref rewrites a ref directly."
    if sub in ("filter-branch", "filter-repo"):
        if _long(args, "--all", "--branches") or any(_protected(n) for n in names):
            return "deny", f"git {sub} would rewrite main's history."
        return "ask", f"git {sub} rewrites the history of the current branch, possibly main."
    if sub == "replace" and names:
        return "ask", "git replace changes which commit every ref resolves to."
    if sub == "symbolic-ref" and len(names) > 1:
        if _protected(names[0]):
            return "deny", "Rewriting main is done by humans through a reviewed PR."
        return "ask", "git symbolic-ref repoints a ref without updating the working tree."
    if sub == "reflog" and args[:1] in (["expire"], ["delete"]):
        return "ask", "Expiring the reflog removes the way to recover lost commits."
    if sub == "fetch" and any(":" in n and _protected(n) for n in names):
        return "deny", "Fetching into main is done by humans."
    if sub.startswith("credential") and any(a in ("fill", "get") for a in args):
        return "deny", "Printing stored Git credentials is not allowed."
    if sub in ("push", "send-pack"):
        refs = [a for a in args if not a.startswith("-")]
        if (
            _short(args, "fd")
            or _long(args, "--force", "--force-with-lease", "--mirror", "--delete", "--prune")
            or any(r.startswith(("+", ":")) and len(r) > 1 for r in refs)
        ):
            return "deny", "Force/delete pushes are not allowed."
        if _long(args, "--all", "--branches") or any(
            _protected(r) or r.rsplit(":", 1)[-1].startswith("refs/heads/*") for r in refs
        ):
            return "deny", "Merging or pushing to main is done by humans through a reviewed PR."
    if sub == "merge":
        return "deny", "Merging or pushing to main is done by humans through a reviewed PR."
    if sub in (
        "commit",
        "push",
        "send-pack",
        "rebase",
        "tag",
        "pull",
        "cherry-pick",
        "revert",
        "am",
    ):
        return "ask", f"git {sub} needs the user's explicit instruction for this change."
    return None


def _protected(ref: str) -> bool:
    """A ref or refspec whose destination is main (`main`, `HEAD:refs/heads/main`, `+x:main`)."""
    return ref.lstrip("+").rsplit(":", 1)[-1].rstrip("/") in PROTECTED


def _discards(args: list[str], names: list[str]) -> bool:
    """`git checkout [TREE] -- PATHS` or `git checkout TREE PATH`: paths are overwritten."""
    if "--" in args:
        return args.index("--") < len(args) - 1
    return len(names) > 1


def _gh(words: list[Word]) -> Verdict:
    args: list[str] = []
    flags: list[str] = []
    skip = False
    for word in words[1:]:
        if skip:
            skip = False
        elif word.text in ("-R", "--repo", "--hostname", "-h"):
            skip = True
        elif word.text.startswith("-"):
            flags.append(word.text)
        else:
            args.append(word.text)
    if (
        args[:2] == ["auth", "token"]
        or args[:2] == ["auth", "status"]
        and (_short(flags, "t") or "--show-token" in flags)
        or args[:2] == ["config", "get"]
        and "oauth_token" in args
        or args[:2] == ["auth", "git-credential"]
    ):
        return "deny", "Printing the GitHub token is not allowed."
    if args[:2] == ["pr", "merge"]:
        return "deny", "Akesis never merges automatically."
    if args[:1] == ["release"] or args[:2] in (["pr", "create"], ["workflow", "run"]):
        return "ask", "Publishing to GitHub needs the user's explicit instruction."
    if args[:2] == ["pr", "review"] and (_short(flags, "a") or _long(flags, "--approve")):
        return "ask", "Approving a pull request is a human reviewer's decision."
    if args[:2] in (["repo", "edit"], ["repo", "delete"], ["repo", "archive"], ["repo", "rename"]):
        return "ask", f"gh repo {args[1]} changes repository settings."
    if args[:1] in (["secret"], ["variable"]) and args[1:2] not in (["list"], ["get"]):
        return "ask", f"gh {args[0]} changes repository configuration."
    if args[:1] == ["api"]:
        return _gh_api([w.text for w in words[1:]])
    if any(w.dynamic for w in words[1:3]):
        return "ask", "The gh subcommand is built by shell expansion."
    return None


def _gh_api(texts: list[str]) -> Verdict:
    """`gh api`: GET reads are allowed; anything that writes, or a GraphQL mutation, asks.
    Flags are parsed as gh parses them (`-fk=v`, `-iXPUT`); an unrecognised one asks."""
    method = ""
    values: list[str] = []  # -f/-F/--field/--raw-field values, and --input
    positional: list[str] = []
    at = 0
    while at < len(texts):
        text = texts[at]
        at += 1
        flag, value = "", None
        if text.startswith("--") and len(text) > 2:
            flag, separator, attached = text.partition("=")
            if flag in GH_API_FLAGS:
                continue
            if flag not in GH_API_VALUED:
                return "ask", f"Unrecognised gh api flag `{flag[:40]}`."
            value = attached if separator else None
        elif text.startswith("-") and len(text) > 1:
            letters = text[1:].lstrip("i")  # -i (--include) takes no value and may be clustered
            if not letters:
                continue
            if letters[0] not in GH_API_LETTERS:
                return "ask", f"Unrecognised gh api flag `{text[:40]}`."
            flag = GH_API_LETTERS[letters[0]]
            value = letters[1:].removeprefix("=") or None
        else:
            positional.append(text)
            continue
        if value is None:
            value = texts[at] if at < len(texts) else ""
            at += 1
        if flag == "--method":
            method = value.upper()
        elif flag in ("--field", "--raw-field"):
            values.append(value)
        elif flag == "--input":
            values.append("@input")
    if positional[1:2] == ["graphql"]:
        query = " ".join(values)
        if (
            "=@" in query
            or "@input" in query
            or re.search(r"(?i)\bmutation\b|mergePullRequest|mergeBranch|AutoMerge", query)
        ):
            return "ask", "This GraphQL request may change GitHub state (mutation or unread file)."
        return None
    if method not in ("", "GET", "HEAD") or not method and values:
        return "ask", "gh api with a write method or request body changes GitHub state."
    return None


def _run(words: list[Word], command: Command, depth: int) -> Verdict:
    """Judge one argv, where words[0] is the program."""
    name = os.path.basename(words[0].text)
    args = [w.text for w in words[1:]]
    if words[0].dynamic and words[0].text not in ("[", "[["):
        return "ask", "The program name is built by shell expansion."
    if name == "git":
        return _git(words)
    if name == "gh":
        return _gh(words)
    if name == "eval":
        if any(w.dynamic for w in words[1:]):
            return "ask", "eval of an expanded value cannot be analyzed."
        return _analyze(" ".join(args), depth + 1)
    if name in SHELLS:
        for at, arg in enumerate(args):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg):
                script = next((w for w in words[at + 2 :] if not w.text.startswith("-")), None)
                if script is None or script.dynamic:
                    return "ask", f"{name} -c script cannot be analyzed."
                return _analyze(script.text, depth + 1)
        if command.heredocs:
            return _worst(*[_analyze(body, depth + 1) for body in command.heredocs])
        if command.piped or any(w.redirect for w in command.words):
            if all(a.startswith("-") or a == "/dev/stdin" for a in args) or "-s" in args:
                return "ask", f"{name} reads its script from input that cannot be analyzed."
    named = [a for a in args if not a.startswith("-")]
    prints = name == "printenv" or name in ("declare", "typeset") and "-p" in args
    if prints and any(SECRET_NAME.search(a) for a in named):
        return "deny", "Printing a secret environment variable is not allowed."
    if prints and any(w.dynamic and not w.text.startswith("-") for w in words[1:]):
        return "ask", f"{name} of a variable name built by expansion may print a secret."
    if name == "ps" and args and re.fullmatch(r"[a-zA-Z]*e[a-zA-Z]*", args[0]):
        return "deny", "ps e prints the environment of processes, tokens included."
    listing = name in ("printenv", "declare", "typeset") or name in ("export", "set") and not named
    if listing and not named and (name != "set" or not args):
        return "ask", f"{name} prints the whole environment, which can contain tokens."
    if name == "env" and _env_command(args) is None:
        return "ask", "env without a command prints the whole environment (tokens included)."
    if INTERPRETERS.match(name):
        for at, arg in enumerate(args[:-1]):
            if re.fullmatch(r"-[a-zA-Z]*[ceEr]", arg) and SPAWNING_CODE.search(args[at + 1]):
                return "ask", f"{name} one-liner may run commands or read files unseen here."
        return _inline_code(name, args, command)
    if name in ("awk", "gawk", "mawk"):
        if any(HOOK_CODE.search(a) for a in args):
            return "ask", f"{name} programs can write files; this one names the hook configuration."
        for arg in args:
            if AWK_SPAWNS.search(AWK_STRING.sub("S", arg)):
                return "ask", f"{name} program runs a command."
            if any(_secret_path(s) for s in AWK_STRING.findall(arg)):
                return "ask", f"{name} program names a secrets file."
    if name == "rg" and any(a.split("=", 1)[0] in ("--pre", "--hostname-bin") for a in args):
        return "ask", "This rg option runs another program."
    if name == "man" and any(re.match(r"-[a-zA-Z]*[PH]|--pager|--html", a) for a in args):
        return "ask", "This man option runs another program."
    if name in UNPACKERS:
        return _unpack(name, words, command)
    if name == "rm":
        return _rm(words[1:])
    if name == "find" and "-delete" in args:
        return _find_delete(words)
    if name in ("docker", "docker-compose", "podman"):
        return _docker(name, args)
    if name == "ssh":
        return _ssh(words, depth)
    return None


def _inline_code(name: str, args: list[str], command: Command) -> Verdict:
    """Code given to an interpreter (-c, -e, a heredoc, a pipe) that can write the hooks."""
    code = list(command.heredocs)
    flags = "cepEr" if name == "node" else "ceEr"  # `node -p CODE` evaluates; `perl -p` does not
    for at, arg in enumerate(args):
        if re.fullmatch(rf"-[a-zA-Z]*[{flags}]|--eval|--print", arg):
            code += args[at + 1 : at + 2]
        elif arg.startswith(("-c", "-e", "--eval=", "--print=")):
            code.append(arg)
        if arg == "-m" and args[at + 1 : at + 2] in (["tarfile"], ["zipfile"]):
            if any(a.startswith(("-e", "--extract")) for a in args[at + 2 :]):
                return "ask", f"{name} -m {args[at + 1]} unpacks files this guard cannot see."
    if any(HOOK_CODE.search(c) or ARCHIVE_CODE.search(c) for c in code):
        return "ask", f"{name} code names the hook configuration or unpacks an archive."
    # In Python, JavaScript and Lua a backtick runs nothing (docstrings, template literals).
    quoting = name.startswith(("python", "node", "lua"))
    if any(SPAWNING_CODE.search(c.replace("`", "") if quoting else c) for c in code):
        return "ask", f"{name} code may run commands or read files unseen here."
    if command.piped and _CONTEXT["mention"] and all(a.startswith("-") for a in args):
        return "ask", f"{name} runs piped code in a command that names .claude."
    return None


def _values(words: list[Word], letter: str, long: str) -> list[Word]:
    """The values of `-C DIR`, `-xfC DIR`, `-CDIR`, `--directory DIR` and `--directory=DIR`."""
    found: list[Word] = []
    for at, word in enumerate(words):
        text = word.text
        cluster = text.startswith("-") and not text.startswith("--") and text.endswith(letter)
        if (text == long or cluster) and at + 1 < len(words):
            found.append(words[at + 1])
        elif text.startswith(long + "="):
            found.append(Word(text[len(long) + 1 :], word.dynamic))
        elif text.startswith("-" + letter) and len(text) > 2:
            found.append(Word(text[2:], word.dynamic))
    return found


def _temporary(destinations: list[Word]) -> bool:
    """Every destination is a literal temp directory that does not hold or lie in the workspace."""
    workspace = os.path.realpath(_CONTEXT["workspace"]) + "/"
    for word in destinations:
        if word.dynamic or not word.text.startswith("/"):
            return False
        path = os.path.realpath(word.text) + "/"
        if not path.startswith(tuple(t + "/" for t in TEMP_DIRS)):
            return False
        if path.startswith(workspace) or workspace.startswith(path):
            return False
    return bool(destinations)


def _unpack(name: str, words: list[Word], command: Command) -> Verdict:
    """Extraction and patching ask, unless they only list or check, or write to a temp directory."""
    args = [w.text for w in words[1:]]
    ask = "ask", f"{name} writes files named inside its input, possibly the hooks or settings."
    if _long(args, "--help", "--version"):
        return None
    if name in ("patch", "gpatch"):
        fed = command.piped or command.heredocs or any(w.redirect for w in command.words)
        named = any(not a.startswith("-") or a.startswith(("-i", "--input")) for a in args)
        if _long(args, "--dry-run") or not (fed or named):  # `pytest -k patch`: nothing to apply
            return None
        away = _temporary(_values(words[1:], "d", "--directory"))
        return None if away and not (_short(args, "o") or _long(args, "--output")) else ask
    if name in ("tar", "gtar", "bsdtar"):
        old = args[0] if args and not args[0].startswith("-") else ""  # `tar xzf a.tgz`
        if _long(args, "--to-command", "--use-compress-program", "--checkpoint-action"):
            return ask
        if not ("x" in old or _short(args, "x") or _long(args, "--extract", "--get")):
            return None
        if "O" in old or _short(args, "O") or _long(args, "--to-stdout"):
            return None
        if "P" in old or _short(args, "P") or _long(args, "--absolute-names"):
            return ask
        return None if _temporary(_values(words[1:], "C", "--directory")) else ask
    if name == "unzip":
        if _short([a for a in args if not a.startswith("-d")], "lvtZpz"):
            return None
        return None if _temporary(_values(words[1:], "d", "--directory")) else ask
    if name == "cpio":
        writes = _short(args, "ip") or _long(args, "--extract", "--pass-through")
        if not writes or _short(args, "t") or _long(args, "--list"):
            return None
        return None if _temporary(_values(words[1:], "D", "--directory")) else ask
    if args[:1] not in (["x"], ["e"]):  # 7z
        return None
    return None if _temporary(_values(words[1:], "o", "--output")) else ask


def _find_delete(words: list[Word]) -> Verdict:
    """`find [-H|-L|-P] START… EXPR` with -delete. Every START is judged. Only tests before the
    first -delete narrow it (find evaluates left to right). Without a test it deletes START and
    everything below it, judged as `rm -r START`. A name test with a literal part, or -empty,
    narrows it: only START's location is judged. Anything else (-o, !, -regex, -mtime, -size, or a
    test after -delete) cannot be shown to narrow it: deny outside the workspace, else ask."""
    at = 1  # an index, not repeated rest[1:] slices: those made `find a a a …` quadratic
    while at < len(words) and (words[at].text in ("-H", "-L", "-P") or words[at].text[:2] == "-O"):
        at += 1
    if at < len(words) and words[at].text == "-D":
        at += 2
    first = at
    while at < len(words) and not words[at].text.startswith("-"):
        if words[at].text in ("(", ")", "!", ","):
            break
        at += 1
    starts, rest = words[first:at], words[at:]
    expression = [w.text for w in rest]
    if any(re.search(r"(^|/|\*)\.git(/|$|\*)", a) for a in expression):
        return "deny", "Deleting the repository's Git metadata (.git) is not allowed."
    before = expression[: expression.index("-delete")] if "-delete" in expression else expression
    dynamic = any(w.dynamic for w in rest[: len(before)])
    tests = [(a, before[at + 1]) for at, a in enumerate(before[:-1]) if a in FIND_NAMES]
    blocked = dynamic or bool(FIND_BROADENING & set(before))  # an alternative may match anything
    narrows = "-empty" in before or any(_narrow(pattern) for _, pattern in tests)
    confident = narrows and not blocked  # further tests are ANDed: they only narrow more
    unsure = not confident and (blocked or bool(FIND_UNSURE & set(before)))
    worst: Verdict = None
    expanded_starts: list[Word] = []
    for word in starts or [Word(".")]:
        expanded, verdict = _expanded(word)
        expanded_starts += expanded
        worst = _worst(worst, verdict)
    for start in expanded_starts:
        path = os.path.normpath(os.path.join(_CONTEXT["cwd"], start.text))
        if path == _CONTEXT["workspace"] + "/.claude":
            worst = _worst(worst, ("ask", "find -delete in .claude can delete the hooks."))
        broad = _rm_target(start, True)
        if not (confident or unsure) or broad is None:
            worst = _worst(worst, broad)
            continue
        where = _rm_target(Word(start.text.rstrip("/") + "/x", start.dynamic), False)
        if confident or where:
            worst = _worst(worst, where)
        else:
            reason = "find -delete with this expression may delete everything below START."
            worst = _worst(worst, ("ask", reason))
    return worst


def _narrow(pattern: str) -> bool:
    """A find name pattern with a literal part (`*.pyc`, `__pycache__`), not `*`, `.*`, `[!.]*`."""
    return bool(re.sub(r"\[[^]]*\]|[*?./]", "", pattern))


def _ssh(words: list[Word], depth: int) -> Verdict:
    """`ssh [OPTIONS] HOST [COMMAND…]`: the remote shell runs the arguments joined by spaces. That
    string is judged here, but no local check secures the remote machine: secret disclosure is
    denied, anything else the guard would block or any remote deletion asks."""
    at, host = 1, None
    while at < len(words):
        text = words[at].text
        if text == "--" and host is None:
            at += 1
        elif text.startswith("-") and len(text) > 1:  # options, also after HOST as OpenSSH allows
            for k, letter in enumerate(text[1:]):
                if letter in SSH_VALUED:
                    value = text[k + 2 :]
                    if not value and at + 1 < len(words):
                        at += 1
                        value = words[at].text
                    if letter == "o" and re.match(r"(?i)\s*(proxy|local)command", value):
                        return "ask", "ssh -o ProxyCommand/LocalCommand runs a local command."
                    break
            at += 1
        elif host is None:
            host, at = words[at], at + 1
        else:
            break
    remote = words[at:]
    if not remote:
        return None  # interactive login
    if any(w.dynamic for w in remote):
        return "ask", "The remote ssh command is built by local shell expansion."
    if depth >= 3:  # `ssh h ssh h …`: each level re-parses the rest, so bound the work
        return "ask", "ssh nested this deeply cannot be analyzed."
    saved = dict(_CONTEXT)
    _CONTEXT["remote"] = True
    try:
        verdict = _analyze(" ".join(w.text for w in remote), depth + 1)
    finally:
        _CONTEXT.update(saved)
    if verdict is None:
        return None
    # ponytail: secret denials are recognised by their reason text; tag verdicts if this grows
    if verdict[0] == "deny" and re.search(r"(?i)secret|token|credential", verdict[1]):
        return "deny", f"Remote command over ssh: {verdict[1]}"
    return "ask", f"Remote command over ssh may be destructive: {verdict[1]}"


def _env_command(args: list[str]) -> int | None:
    """Index in args of the command `env` runs, or None when env only prints the environment."""
    at = 0
    while at < len(args):
        arg = args[at]
        if arg in ("-u", "--unset", "-C", "--chdir"):
            at += 2
        elif arg.startswith("-S") or arg.startswith("--split-string"):
            return at  # the string is the command; the wrapper code re-parses it
        elif arg.startswith("-") or ASSIGNMENT.match(arg):
            at += 1
        else:
            return at
    return None


def _rm(words: list[Word]) -> Verdict:
    """Deny deleting /, home, the workspace or anything outside it (except temp dirs); ask when
    the target is built by expansion or relative to a directory changed earlier in the command."""
    recursive = False
    targets: list[Word] = []
    options = True
    for word in words:
        if options and word.text == "--":
            options = False
        elif options and word.text.startswith("-") and len(word.text) > 1:
            recursive = recursive or bool(re.search(r"^-[a-zA-Z]*[rR]|^--recursive", word.text))
        else:
            targets.append(word)
    worst: Verdict = None
    for word in targets:
        expanded, verdict = _expanded(word)
        worst = _worst(worst, verdict, *[_rm_target(w, recursive) for w in expanded])
    return worst


def _expanded(word: Word) -> tuple[list[Word], Verdict]:
    """The words an unquoted `{a,b}` stands for, and a question when they cannot all be listed."""
    if not word.dynamic or not BRACE.search(word.text):
        return [word], None
    texts = _braces(word.text)
    words = [Word(text, True) for text in texts if text]
    if len(texts) >= BRACE_LIMIT or any(BRACE.search(text) for text in texts):
        return words, ("ask", f"`{word.text[:60]}` has brace expansions that cannot be checked.")
    return words, None


def _rm_target(word: Word, recursive: bool) -> Verdict:
    if _CONTEXT["remote"]:
        return "ask", "Deleting files on a remote machine cannot be checked here."
    text = _home(word.text)
    if recursive and text in (".", "./", "..", "../", "*", "./*", "/home"):
        return "deny", "Recursive delete of a root, home or working directory."
    if "$" in text or "`" in text or "{}" in text or text.startswith("~"):
        return "ask", "rm target is built by shell expansion; the guard cannot see what it deletes."
    if not text.startswith("/") and _CONTEXT["moved"]:
        return "ask", "rm with a relative path after a directory change cannot be checked."
    parts = text.split("/")
    glob = next((at for at, part in enumerate(parts) if re.search(r"[*?\[]", part)), None)
    base = "/".join(parts[:glob]) if glob is not None else text  # what a glob deletes inside
    if text.startswith("/"):
        base = base or "/"
    path = os.path.normpath(os.path.join(_CONTEXT["cwd"], base or "."))
    protected = _protected_path(path)
    if protected:
        return "deny", f"Deleting {protected} is not allowed."
    workspace = _CONTEXT["workspace"]
    inside = path.startswith(workspace + "/")
    named = glob is not None and re.sub(r"[*?.]", "", parts[glob])  # `akesis-*`, not `*` or `.*`
    temp = any(path.startswith(t + "/") or path == t and named for t in TEMP_DIRS)
    if path == workspace:
        if glob is None or recursive:
            return "deny", "Deleting the workspace or everything in it is not allowed."
        return None  # `rm *.pyc` at the top of the workspace
    if inside or temp:
        return None
    return "deny", f"Deleting {path} is outside the workspace (root, home or another project)."


def _home(text: str) -> str:
    home: str = _CONTEXT["home"]
    for prefix in ("~", "$HOME", "${HOME}"):
        if text == prefix or text.startswith(prefix + "/"):
            return home + text[len(prefix) :]
    return text


def _protected_path(path: str) -> str | None:
    """What `path` would destroy: the repository's Git metadata (`.git` anywhere in the workspace,
    including submodules) or the files that load and configure this guard, or a directory
    holding them. None for anything else."""
    workspace, home = _CONTEXT["workspace"], _CONTEXT["home"]
    if ".git" in path.split("/") and not any(path.startswith(t + "/") for t in TEMP_DIRS):
        return "the repository's Git metadata (.git)"
    hooks = workspace + "/.claude/hooks"  # everything in it: a planted json.py disarms the hooks
    if path == hooks or path.startswith(hooks + "/"):
        return "the Bash guard's configuration"
    holder = path.startswith((workspace + "/.claude", home + "/.claude"))
    if any(c == path or holder and c.startswith(path + "/") for c in _CONTEXT["config"]):
        return "the Bash guard's configuration"
    return None


def _guard_files(command: Command, name: str, words: list[Word]) -> Verdict:
    """Writes to `.git`, to `.claude/hooks/` or to the guard's settings. Redirects and DELETERS are
    denied. Other programs that name one ask, unless they only read it (`cat`, `ruff check`,
    `python3 FILE`); COPIERS that name a `.git` path ask. Paths inside options are checked too
    (`of=PATH`, `--output=PATH`, `-oPATH`), and write targets are followed through symlinks."""
    if any(re.match(r"AKESIS_DISABLE_BASH_GUARD=", w.text) for w in command.words):
        return "ask", "AKESIS_DISABLE_BASH_GUARD turns the Bash guard off."
    args = [w.text for w in words[1:]]
    reads, script = _reads_guard(name, words[1:], args)
    moved, inside = _CONTEXT["moved"], _CONTEXT["inside"]
    in_place = name == "sed" and (_short(args, "i") or _long(args, "--in-place"))
    writer = "tee" if in_place else name  # `sed -i` changes a file as COPIERS do
    worst: Verdict = None
    if name in COPIERS | DELETERS and any(a.rstrip("/").endswith("/.claude") for a in args):
        worst = "ask", f"{name} of a .claude directory can replace the hooks."
    targets: list[tuple[Word, Word]] = []  # (word as written, each word it expands to)
    expands = name in DELETERS | COPIERS
    for written in command.words:
        expanded, verdict = _expanded(written) if expands else ([written], None)
        worst = _worst(worst, verdict)
        for one in expanded:
            listed = one is not written and not re.search(r"[$`*?\[]", one.text)
            targets.append((written, Word(one.text, False, written.redirect) if listed else one))
    for written, word in targets:
        text = word.text
        reader = reads or written is script
        if word.redirect:
            reader = False
        if word.dynamic:
            if not reader and name != "for":
                worst = _worst(worst, _dynamic_write(word))
            continue
        if not reader:
            worst = _worst(worst, _linked_write(text, word.redirect, writer))
        within = inside and (word.redirect or written is not words[0])
        if not (".git" in text or ".claude" in text or within or moved and "settings" in text) and (
            not (moved and text.endswith(("guard_bash.py", "guard_edit.py")))
        ):
            continue
        for candidate in _option_paths(text):
            worst = _worst(worst, _guard_write(candidate, word.redirect, writer, reader))
    return worst


def _dynamic_write(word: Word) -> Verdict:
    """A write target built by expansion that may reach the hooks."""
    text = word.text
    if word.redirect and os.path.basename(text) in GUARD_NAMES:
        return "ask", "Redirect to a guard file path built by expansion."
    if ".claude" in text:
        return "ask", "A path under .claude built by expansion may be a hook."
    if "$" in text or "`" in text:
        held = any(v in _CONTEXT["hook_vars"] for v in SECRET_VAR.findall(text))
        if held or word.redirect and _CONTEXT["mention"]:
            return "ask", "A write target built from a variable may be under .claude."
    if any(_reaches_hooks(t) for t in _braces(text)):
        return "ask", f"`{text[:60]}` can match files under .claude."
    return None


def _reaches_hooks(pattern: str) -> bool:
    """A glob that can match `.claude`, something in it, or something in `.claude/hooks`."""
    if not re.search(r"[*?\[]", pattern):
        return False
    parts = os.path.normpath(os.path.join(_CONTEXT["cwd"], _home(pattern))).split("/")
    workspace = _CONTEXT["workspace"].split("/")
    hooks = [*workspace, ".claude", "hooks"]
    return len(parts) > len(workspace) and all(
        part == real or bool(real) and _glob_matches(part, real)
        for part, real in zip(parts, hooks, strict=False)
    )


def _linked_write(text: str, redirect: bool, name: str) -> Verdict:
    """Judge a write target by where its symlinks lead, when that differs from its spelling."""
    if len(text) > 4096:
        return None  # longer than any path the system can open
    resolved: dict[str, str] = _CONTEXT["links"]
    worst: Verdict = None
    for candidate in _option_paths(text):
        if candidate.startswith("-") or "\0" in candidate:
            continue
        joined = os.path.join(_CONTEXT["cwd"], _home(candidate))
        if joined not in resolved:
            if len(resolved) >= LINK_LIMIT:
                return "ask", "Too many write targets to check for symlinks."
            resolved[joined] = os.path.realpath(joined)
        real = resolved[joined]
        if real == os.path.normpath(joined):
            continue
        workspace = _CONTEXT["workspace"]
        root = os.path.realpath(workspace)
        if real.startswith(root + "/"):
            real = workspace + real[len(root) :]
        protected = _protected_path(real)
        if protected:
            worst = _worst(worst, _write_verdict(protected, redirect, name, False))
    return worst


def _reads_guard(name: str, words: list[Word], args: list[str]) -> tuple[bool, Word | None]:
    """Whether `name` only reads the files it names; for an interpreter, the script it runs."""
    if INTERPRETERS.match(name):  # `python3 FILE` runs FILE; -c/-e/-m/-i/-p code may write
        for word in words:
            if re.fullmatch(r"-[a-zA-Z]*[ceEmirp][a-zA-Z.]*", word.text):
                return False, None
            if not word.text.startswith("-"):
                return False, word
        return False, None
    if name in ("git", "ruff", "less") and any(
        a.startswith(("--output", "--log-file")) or name != "git" and a.startswith(("-o", "-O"))
        for a in args
    ):
        return False, None
    if name in ("pytest", "mypy") and any(TEST_WRITES.match(a) for a in args):
        return False, None
    if name == "ruff":  # `ruff check --fix` and `ruff format` (without --check/--diff) write
        fixes = any(a.startswith(("--fix", "--unsafe-fixes")) for a in args)
        formats = "format" in args and not {"--check", "--diff"} & set(args)
        return not (fixes or formats), None
    if name == "git":
        at = 0
        while at < len(args) and args[at].startswith("-"):
            at += 2 if args[at] in GIT_VALUED else 1
        return at >= len(args) or args[at] in GIT_READS, None
    return name in READERS, None


def _option_paths(text: str) -> list[str]:
    """The paths a word can name: itself, after `=` (`of=P`, `--output=P`), after `-o` (`-oP`)."""
    paths = [text]
    if "=" in text:
        paths.append(text.split("=", 1)[1])
    if text.startswith("-") and not text.startswith("--") and len(text) > 2:
        paths.append(text[2:])
    return paths


def _guard_write(text: str, redirect: bool, name: str, reader: bool) -> Verdict:
    if os.path.basename(text) == ".gitconfig" and (redirect or name in COPIERS):
        return "ask", "Writing .gitconfig can set core.hooksPath or core.fsmonitor."
    if not text.startswith("/") and _CONTEXT["moved"]:  # `cd .claude && echo > settings.json`
        guard = os.path.basename(text) in GUARD_NAMES
        git = ".git" in text.split("/")
        if (guard or git) and (redirect or name in DELETERS or guard and not reader):
            return "ask", "A guard or .git file named relative to a changed directory."
        if git and name in COPIERS:
            return "ask", "A .git path named relative to a changed directory."
        if _CONTEXT["inside"] and not reader and name not in ("cd", "pushd", "popd"):
            return "ask", "A write relative to a directory under .claude."
        return None
    protected = _protected_path(os.path.normpath(os.path.join(_CONTEXT["cwd"], _home(text))))
    return _write_verdict(protected, redirect, name, reader) if protected else None


def _write_verdict(protected: str, redirect: bool, name: str, reader: bool) -> Verdict:
    if redirect or name in DELETERS:
        return "deny", f"Overwriting or removing {protected} is not allowed."
    if protected.startswith("the Bash guard") and not reader:
        return "ask", f"{name} may change {protected}."
    if protected.startswith("the repository's Git") and name in COPIERS:
        return "ask", f"{name} may overwrite or link {protected}."
    return None


def _docker(name: str, args: list[str]) -> Verdict:
    """Protect the dev database (container akesis-postgres, volume postgres_data, port 5436)."""
    if name == "docker-compose":
        args = ["compose", *args]
    remote = False
    at = 0  # an index: slicing per option was quadratic
    while at < len(args) and args[at].startswith("-"):  # global: --context, -H/--host, --config …
        option = args[at].split("=", 1)[0]
        if option not in DOCKER_VALUED | DOCKER_FLAGS:
            return "ask", f"Unrecognised {name} option `{option[:40]}`; it cannot be judged."
        remote = remote or option in ("--context", "-c", "--host", "-H")
        valued = "=" not in args[at] and option in DOCKER_VALUED
        at += 2 if valued else 1
    args = args[at:]
    if args[:1] == ["container"]:
        args = args[1:]
    sub, rest = (args[0], args[1:]) if args else ("", [])
    volumes = any(re.fullmatch(r"-[a-z]*v[a-z]*|--volumes(=true|=1)?", a) for a in rest)
    if sub == "volume" and rest[:1] in (["rm"], ["remove"], ["prune"]):
        return "deny", "Deleting Docker volumes can destroy the development database."
    if sub == "system" and rest[:1] == ["prune"] and _long(rest, "--volumes"):
        return "deny", "Pruning Docker volumes can destroy the development database."
    if sub == "compose" and "down" in rest and volumes:
        return "deny", "`compose down -v` deletes the development database volume."
    if sub == "compose" and any(a in ("down", "rm", "stop", "kill") for a in rest):
        return "ask", "This compose command stops or removes services, possibly akesis-postgres."
    if sub == "prune" or sub == "system" and rest[:1] == ["prune"]:
        return "ask", "Pruning removes stopped containers, possibly akesis-postgres."
    mutating = "rm stop kill restart pause exec update rename commit cp".split()
    if sub in mutating and any(DEV_DB.search(a) for a in rest):
        return "deny", "The development database container (akesis-postgres) is off-limits."
    if sub == "run" and any(re.search(r"akesis-postgres|postgres_data", a) for a in rest):
        return "deny", "Attaching to the development database container or volume is off-limits."
    if sub in mutating and any("$" in a or "`" in a for a in rest):
        return "ask", "The Docker target is built by shell expansion and may be akesis-postgres."
    if sub == "rm" and volumes:
        return "ask", "docker rm -v also deletes the container's volumes."
    if sub == "context" and rest[:1] == ["use"]:
        return "ask", "Switching the Docker context changes which daemon later commands affect."
    if remote and sub in ("rm", "stop", "kill", "volume", "system", "compose", "exec", "run"):
        return "ask", "A Docker command against another context or host cannot be checked."
    return None


# ponytail: module-level context for one decide() call (the hook is one process, one command);
# pass it explicitly if the guard is ever used concurrently.
_CONTEXT: dict[str, Any] = {"cwd": "/", "workspace": "/", "home": "/", "config": []}
_CONTEXT.update(aliases=set(), namerefs=set(), moved=False, remote=False)
_CONTEXT.update(inside=False, mention=False, git=False, hook_vars=set(), links={})


def _secret_name(variable: str) -> bool:
    return bool(SECRET_NAME.search(variable)) or variable in _CONTEXT["namerefs"]


def _secret_expansion(command: Command, name: str) -> Verdict:
    """`echo $GITHUB_TOKEN` prints a secret; any other use of one is asked about. `${!n}` reads the
    variable named by n: a secret when n was assigned a secret name, unknown otherwise (ask)."""
    expanded = command.secret_heredoc
    unknown = False
    for word in command.words:
        if not word.dynamic:
            continue
        if any(_secret_name(v) for v in SECRET_VAR.findall(word.text)):
            expanded = True
        for variable in INDIRECT.findall(word.text):
            expanded = expanded or variable in _CONTEXT["aliases"]
            unknown = unknown or variable not in _CONTEXT["aliases"]
    if not expanded:
        if unknown:
            return "ask", "Indirect expansion `${!name}` may read a secret variable."
        return None
    if name in ("echo", "printf", "print", "cat") or command.secret_heredoc:
        return "deny", "Printing a secret environment variable is not allowed."
    return "ask", "This command expands a secret environment variable."


def _secret_glob(command: Command) -> Verdict:
    """A wildcard that can only match secret files (`.env*`) is denied; one that can match both
    secret and ordinary files (`.*`, `*.json`) is asked about. A bare `*` skips dotfiles."""
    for word in command.words:
        if not word.dynamic:
            continue
        expansions = _braces(word.text)
        if len(expansions) >= BRACE_LIMIT:
            return "ask", f"`{word.text[:60]}` has too many brace expansions to check."
        for text in [part for one in expansions for part in _secret_parts(one)]:
            name = text.rsplit("/", 1)[-1]
            if SECRET_FILE.search(text):  # `.{env,x}` expands to `.env`
                return (
                    "deny",
                    "Never read or print a secrets file (.env, private key, credentials).",
                )
            if not re.search(r"[*?\[]", name) or not re.sub(r"[*?\[\]]", "", name):
                continue
            if any(_glob_matches(name, s) for s in SECRET_SAMPLES):
                if any(_glob_matches(name, s) for s in PLAIN_SAMPLES):
                    return "ask", f"`{word.text}` can match secret files."
                return (
                    "deny",
                    "Never read or print a secrets file (.env, private key, credentials).",
                )
    return None


def _braces(text: str, limit: int = BRACE_LIMIT) -> list[str]:
    """Brace expansion (`a{b,c}` -> `ab`, `ac`), innermost first, capped at `limit` results."""
    found = re.search(r"\{([^{}]*,[^{}]*)\}", text)
    if not found:
        return [text]
    expanded: list[str] = []
    for part in found.group(1).split(","):
        expanded += _braces(text[: found.start()] + part + text[found.end() :], limit)
        if len(expanded) >= limit:
            break
    return expanded[:limit]


def _glob_matches(pattern: str, sample: str) -> bool:
    """Shell glob semantics: a leading dot must be matched explicitly."""
    return (sample[0] != "." or pattern[0] == ".") and fnmatch.fnmatchcase(sample, pattern)


def _secret_path(text: str) -> bool:
    """A secrets file, also normalisation (`/proc/self/./environ`, `/proc/1/task/2/environ`)."""
    if SECRET_FILE.search(text):
        return True
    if "environ" not in text:
        return False
    norm = os.path.normpath(text)
    return bool(SECRET_FILE.search(norm) or PROC_ENVIRON.search(norm))


def _secret_parts(text: str) -> list[str]:
    """Where a word can name a file: itself, after `=` `;` `,` (`--file=P`, `f=@P;type=x`), after
    a short option (`-d@P`), without a leading `@` or `<`. `--exclude=.env` names it to skip it."""
    if text.startswith(("--exclude", "--ignore")):
        return []
    if text[:1] not in ("-", "@", "<") and "=" not in text and ";" not in text and "," not in text:
        return [text]  # nearly every word: the commands near the length limit stay fast
    parts = [text, *re.split(r"[=;,]", text)]
    if text.startswith("-") and not text.startswith("--"):
        cluster = re.match(r"-[a-zA-Z]*", text)  # `-sT.env`, `-sd@.env`
        parts += [text[2:], text[cluster.end() if cluster else 1 :], text.partition("@")[2]]
    return [part.lstrip("@<") for part in parts]


def _command(command: Command, depth: int) -> Verdict:
    if any(_secret_path(part) for w in command.words for part in _secret_parts(w.text)):
        return "deny", "Never read or print a secrets file (.env, private key, credentials)."
    if _CONTEXT["moved"] and any(w.text in ("environ", "./environ") for w in command.words):
        return "ask", "`environ` after a directory change may be /proc/<pid>/environ."
    words = [w for w in command.words if not w.redirect]
    at = 0  # an index: slicing per keyword or assignment made `! ! ! …` and `a=1 a=1 …` quadratic
    while at < len(words):
        if words[at].text == "function":
            at += 2
        elif words[at].text in KEYWORDS or ASSIGNMENT.match(words[at].text):
            at += 1
        else:
            break
    leading, words = at, words[at:]
    program = os.path.basename(words[0].text) if words else ""
    overridden = _environment(command, program, leading)
    if not words:
        return overridden
    name = os.path.basename(words[0].text)
    chdir = name == "env" and any(w.text.startswith(("-C", "--chdir")) for w in words[1:])
    if name in ("cd", "pushd", "popd") or chdir:  # later relative rm targets become ambiguous
        _CONTEXT["moved"] = True
        held = _CONTEXT["hook_vars"]
        if any(".claude" in w.text or held & set(SECRET_VAR.findall(w.text)) for w in words[1:]):
            _CONTEXT["inside"] = True
    verdicts = [overridden, _run(words, command, depth), _guard_files(command, name, words)]
    verdicts += [_secret_expansion(command, name), _secret_glob(command)]
    if name in WRAPPERS:
        if len(words) > MAX_WRAPPED_ARGS:
            verdicts.append(("ask", f"{name} has too many arguments to analyze."))
        for at in range(1, min(len(words), MAX_WRAPPED_ARGS)):
            word = words[at]
            if " " in word.text:  # env -S "cmd", watch "cmd", trap "cmd" EXIT
                script = re.sub(r"^(-S|--split-string=)", "", word.text)
                verdicts.append(_analyze(script, depth + 1))
            if word.dynamic and COMMAND_OPTION.fullmatch(words[at - 1].text):
                verdicts.append(("ask", f"{name} runs a command built by shell expansion."))
            pattern = name == "find" and words[at - 1].text in FIND_NAMES  # `-name patch`
            if not word.dynamic and not word.text.startswith("-") and not pattern:
                # A window, not words[at:]: judging every full suffix is O(n²) and passed the 5 s
                # hook timeout (`env rm rm …`). Longer commands already ask (above).
                verdicts.append(_run(words[at : at + MAX_WRAPPED_ARGS], command, depth))
                if name == "xargs" and os.path.basename(word.text) in ("git", "gh", "rm", "docker"):
                    verdicts.append(("ask", "xargs adds arguments this guard cannot see."))
    if name in ("xargs", "parallel") and command.piped and _CONTEXT["mention"]:
        writers = DELETERS | COPIERS | {"touch", "sed", "patch", "tar"}
        if any(os.path.basename(w.text) in writers for w in words[1:]):
            verdicts.append(("ask", f"{name} may write files under .claude named on its input."))
    if any(re.match(r"DOCKER_(HOST|CONTEXT)=", w.text) for w in command.words):
        verdicts.append(
            ("ask", "Switching the Docker host or context changes which daemon is hit.")
        )
    if name not in WRAPPERS | INERT | GUARDED and not INTERPRETERS.match(name):
        verdicts.append(_hidden(name, words, command, depth))
    port = any(DEV_DB_PORT.search(t) for t in [w.text for w in command.words] + command.heredocs)
    if port and name not in ("grep", "rg", "git"):
        verdicts.append(
            ("ask", "Port 5436 is the dev database (akesis-postgres); tests use a disposable one.")
        )
    return _worst(*verdicts)


def _hidden(name: str, words: list[Word], command: Command, depth: int) -> Verdict:
    """An unknown program (`ssh host git …`, `fakeroot rm -rf /`, `expect -c 'spawn …'`) that
    would run a guarded command is asked about: the guard cannot tell whether it runs it."""
    for at in range(1, min(len(words), MAX_WRAPPED_ARGS)):
        word = words[at]
        if word.dynamic:
            continue
        inner: Verdict = None
        if os.path.basename(word.text) in GUARDED:
            inner = _run(words[at : at + MAX_WRAPPED_ARGS], command, depth)
            if len(words) - at > MAX_WRAPPED_ARGS:
                inner = inner or ("ask", "too many arguments to check")
        elif " " in word.text and COMMAND_OPTION.fullmatch(words[at - 1].text):
            inner = _analyze(word.text, depth + 1)
        if inner:
            return "ask", f"{name} may run a guarded command ({inner[1]})"
    beyond = words[MAX_WRAPPED_ARGS:]  # one cheap pass: a guarded program past the window asks
    if any(os.path.basename(w.text) in GUARDED or COMMAND_OPTION.fullmatch(w.text) for w in beyond):
        return "ask", f"{name} has a guarded command past the {MAX_WRAPPED_ARGS}-word window."
    return None


def _analyze(source: str, depth: int = 0) -> Verdict:
    try:
        commands = _parse(source, depth)
    except Unanalyzable as error:
        return "ask", f"Cannot analyze this command ({error})."
    return _worst(*[_command(command, depth) for command in commands])


def decide(command: str, cwd: str | None = None) -> Verdict:
    """Return (decision, reason) with decision 'deny' or 'ask', or None to allow.

    cwd is where the command runs (the hook event's `cwd`); the workspace is $CLAUDE_PROJECT_DIR,
    else cwd. Both only matter for judging `rm` targets."""
    here = os.path.abspath(cwd or os.getcwd())
    workspace = os.environ.get("CLAUDE_PROJECT_DIR") or here
    workspace = os.path.normpath(os.path.abspath(workspace))
    home = os.path.expanduser("~")
    config = [f"{workspace}/.claude/{n}" for n in ("settings.json", "settings.local.json")]
    config += [f"{workspace}/.claude/hooks/guard_{n}.py" for n in ("bash", "edit")]
    config.append(f"{home}/.claude/settings.json")
    _CONTEXT.update(
        cwd=here, workspace=workspace, home=home, config=config, moved=False, remote=False
    )
    real = os.path.realpath(here) + "/"
    held = [(m[1], m[2]) for pattern in (ASSIGNED, LOOPED) for m in pattern.finditer(command)]
    _CONTEXT.update(
        inside=real.startswith(os.path.realpath(workspace) + "/.claude/"),
        mention=".claude" in command,
        git=bool(re.search(r"(?<![\w.-])git(?![\w.-])", command)),
        hook_vars={variable for variable, value in held if ".claude" in value},
        links={},
    )
    if len(command) > MAX_COMMAND:
        return "ask", f"Commands over {MAX_COMMAND} characters are not analyzed."
    aliases = {m[1] for m in SECRET_ALIAS.finditer(command) if SECRET_NAME.search(m[3])}
    _CONTEXT.update(aliases=aliases, namerefs=aliases if NAMEREF.search(command) else set())
    return _analyze(command)


def _from_event(raw: str) -> Verdict:
    """Judge a PreToolUse event. Anything that might be Bash but cannot be read is denied."""
    event = json.loads(raw)
    if not isinstance(event, dict):
        return "deny", "Malformed hook input."
    if event.get("tool_name", "Bash") != "Bash":
        return None
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return "deny", "Bash event without a readable command."
    cwd = event.get("cwd")
    return decide(command, cwd if isinstance(cwd, str) and cwd.startswith("/") else None)


def main() -> int:
    if os.environ.get("AKESIS_DISABLE_BASH_GUARD") == "1":
        return 0
    try:
        verdict = _from_event(sys.stdin.read())
    except Exception as error:  # never let a guard bug authorize a command
        verdict = "deny", f"The guard could not check this command ({type(error).__name__})."
    if verdict:
        decision, reason = verdict
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": decision,
                        "permissionDecisionReason": f"Akesis guard: {reason}",
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
