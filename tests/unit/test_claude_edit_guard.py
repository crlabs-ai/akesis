"""The Claude Code Edit/Write guard (.claude/hooks/guard_edit.py) protects the hook files.

Every case runs the real hook process with a Claude Code PreToolUse event on stdin, in a scratch
workspace under tmp_path. Nothing outside tmp_path is written; the real worktree's paths are only
named, never opened for writing.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / ".claude" / "hooks" / "guard_edit.py"
PROTECTED = [
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/hooks/guard_bash.py",
    ".claude/hooks/guard_edit.py",
    ".claude/hooks/new_hook.sh",
    ".claude/hooks/__pycache__/guard_bash.cpython-314.pyc",
]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in [*PROTECTED[:4], "src/akesis/app.py", "docs/notes.md"]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("dummy\n")
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    (tmp_path / "home" / ".claude" / "settings.json").write_text("{}\n")
    return root


def run(event: Any, workspace: Path, raw: str | None = None) -> str | None:
    """Run the hook as Claude Code does; return its permission decision, None for no output."""
    env = {
        **os.environ,
        "CLAUDE_PROJECT_DIR": str(workspace),
        "HOME": str(workspace.parent / "home"),
    }
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(event) if raw is None else raw,
        capture_output=True,
        text=True,
        check=True,  # always exit 0: the decision is in the JSON
        env=env,
        timeout=5,
    )
    if not result.stdout:
        return None
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecisionReason"].startswith("Akesis edit guard: ")
    decision: str = output["permissionDecision"]
    return decision


def edit(path: str | Path, cwd: Path, tool: str = "Edit") -> dict[str, Any]:
    tool_input: dict[str, Any] = {"file_path": str(path)}
    if tool == "Edit":
        tool_input |= {"old_string": "dummy", "new_string": "changed"}
    else:
        tool_input["content"] = "changed\n"
    return {
        "session_id": "test",
        "hook_event_name": "PreToolUse",
        "cwd": str(cwd),
        "tool_name": tool,
        "tool_input": tool_input,
    }


@pytest.mark.parametrize("tool", ["Edit", "Write"])
@pytest.mark.parametrize("rel", PROTECTED)
def test_protected_files_are_denied(workspace: Path, tool: str, rel: str) -> None:
    assert run(edit(workspace / rel, workspace, tool), workspace) == "deny"


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_user_settings_are_denied(workspace: Path, tool: str) -> None:
    """`disableAllHooks` in ~/.claude/settings.json would switch every hook off."""
    home = workspace.parent / "home"
    assert run(edit(home / ".claude/settings.json", workspace, tool), workspace) == "deny"
    assert run(edit("~/.claude/settings.json", workspace, tool), workspace) == "deny"


@pytest.mark.parametrize("rel", [".claude/settings.json", ".claude/hooks/guard_edit.py"])
def test_the_real_worktree_is_protected(workspace: Path, rel: str) -> None:
    """The hook's own repository is protected whatever $CLAUDE_PROJECT_DIR says (path only)."""
    assert run(edit(REPO / rel, workspace, "Write"), workspace) == "deny"


@pytest.mark.parametrize(
    ("path", "cwd"),
    [
        (".claude/settings.json", "."),
        ("./.claude/settings.local.json", "."),
        ("src/../.claude/settings.json", "."),
        ("../.claude/hooks/guard_bash.py", "src"),
        ("../../.claude/hooks/new.py", "src/akesis"),
        ("{ws}/.claude//settings.json", "."),
        ("{ws}/./.claude/hooks/../settings.json", "."),
        ("{ws}/docs/../.claude/hooks/guard_edit.py", "docs"),
        ("{ws}/.claude/hooks/", "."),
        ("{ws}/.CLAUDE/Settings.json", "."),  # same file on a case-insensitive filesystem
    ],
)
def test_path_spellings_are_denied(workspace: Path, path: str, cwd: str) -> None:
    event = edit(path.format(ws=workspace), workspace / cwd, "Write")
    assert run(event, workspace) == "deny", path


def test_relative_path_is_also_judged_from_the_workspace(workspace: Path, tmp_path: Path) -> None:
    """A cwd outside the workspace does not hide `.claude/settings.json` relative to it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert run(edit(".claude/settings.json", elsewhere, "Write"), workspace) == "deny"


def test_symlink_aliases_are_denied(workspace: Path, tmp_path: Path) -> None:
    claude = workspace / ".claude"
    (workspace / "link.json").symlink_to(claude / "settings.json")
    (workspace / "cfg").symlink_to(claude)
    (workspace / "h").symlink_to(claude / "hooks")
    (workspace / "chain").symlink_to(workspace / "link.json")
    (tmp_path / "out").symlink_to(claude / "hooks" / "guard_bash.py")  # outside the workspace
    os.link(claude / "hooks" / "guard_edit.py", workspace / "hard.py")  # hard link
    for alias in ["link.json", "cfg/settings.json", "cfg/hooks/x.py", "h/new.py", "chain"]:
        for tool in ("Edit", "Write"):
            assert run(edit(workspace / alias, workspace, tool), workspace) == "deny", alias
    assert run(edit(tmp_path / "out", workspace), workspace) == "deny"
    assert run(edit(workspace / "hard.py", workspace), workspace) == "deny"


def test_protected_file_that_is_itself_a_symlink(workspace: Path) -> None:
    """If settings.json links to an ordinary-looking file, editing that file is denied too."""
    real = workspace / "docs" / "real-settings.json"
    real.write_text("{}\n")
    (workspace / ".claude" / "settings.local.json").unlink()
    (workspace / ".claude" / "settings.local.json").symlink_to(real)
    assert run(edit(real, workspace, "Write"), workspace) == "deny"


def test_symlink_loop_is_denied(workspace: Path) -> None:
    (workspace / "loop").symlink_to(workspace / "loop")
    assert run(edit(workspace / "loop", workspace, "Write"), workspace) == "deny"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        "null",
        "{}",
        '{"tool_name": "Edit"}',
        '{"tool_name": "Edit", "tool_input": "x"}',
        '{"tool_name": "Write", "tool_input": {}}',
        '{"tool_name": "Write", "tool_input": {"content": "x"}}',
        '{"tool_name": "Edit", "tool_input": {"file_path": 42}}',
        '{"tool_name": "Edit", "tool_input": {"file_path": null}}',
        '{"tool_name": "Write", "tool_input": {"file_path": ""}}',
        '{"tool_name": "Write", "tool_input": {"file_path": "a\\u0000b"}}',
        '{"tool_name": 5, "tool_input": {"file_path": "/tmp/x"}}',
        '{"tool_input": {"file_path": "/tmp/x"}}',
        "[" * 100_000,  # a parser error inside the hook must deny, not crash open
        '{"tool_name": "Write", "tool_input": {"file_path": "/' + "a/" * 100_000 + '"}}',
    ],
    ids=lambda raw: raw[:40],
)
def test_malformed_input_is_denied(workspace: Path, raw: str) -> None:
    assert run(None, workspace, raw=raw) == "deny", raw[:60]


@pytest.mark.parametrize(
    ("tool", "key", "rel", "expected"),
    [
        ("NotebookEdit", "notebook_path", ".claude/settings.json", "deny"),
        ("NotebookEdit", "notebook_path", "docs/x.ipynb", None),
        ("MultiEdit", "file_path", ".claude/hooks/guard_bash.py", "deny"),
        ("SomeFutureTool", "file_path", ".claude/settings.local.json", "deny"),
        ("SomeFutureTool", "file_path", "src/akesis/app.py", None),
        ("SomeFutureTool", "query", ".claude/settings.json", None),  # no path field: not judged
        ("NotebookEdit", "query", "x", "deny"),  # a file tool without a path
    ],
)
def test_other_tool_names(
    workspace: Path, tool: str, key: str, rel: str, expected: str | None
) -> None:
    event = {"cwd": str(workspace), "tool_name": tool, "tool_input": {key: str(workspace / rel)}}
    assert run(event, workspace) == expected


@pytest.mark.parametrize(
    "rel",
    [
        "src/akesis/app.py",
        "src/akesis/new_module.py",
        "src/akesis/settings.py",
        "tests/unit/test_settings.py",
        "docs/notes.md",
        "docs/engineering/assurance-progress.md",
        "docs/settings.json",
        "web/.vscode/settings.json",
        "web/src/settings/hooks.ts",
        "README.md",
        ".claude/agents/reviewer.md",
        ".claude/skills/example/SKILL.md",
        ".claude/settings.json.example",
        ".claude/hooks_notes.md",
        ".claudeignore",
    ],
)
@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_ordinary_files_are_allowed(workspace: Path, rel: str, tool: str) -> None:
    assert run(edit(workspace / rel, workspace, tool), workspace) is None


def test_ordinary_symlink_and_other_projects_are_allowed(workspace: Path, tmp_path: Path) -> None:
    (workspace / "alias.py").symlink_to(workspace / "src" / "akesis" / "app.py")
    assert run(edit(workspace / "alias.py", workspace), workspace) is None
    other = tmp_path / "other-project" / ".claude" / "settings.json"
    assert run(edit(other, workspace, "Write"), workspace) is None


def _registration() -> tuple[dict[str, Any], dict[str, Any]]:
    settings = json.loads((REPO / ".claude" / "settings.json").read_text())
    entries = settings["hooks"]["PreToolUse"]
    edit_entries = [e for e in entries if "guard_edit.py" in json.dumps(e)]
    assert len(edit_entries) == 1
    return settings, edit_entries[0]


def test_hook_registration() -> None:
    settings, entry = _registration()
    assert entry["matcher"] == "Edit|Write|NotebookEdit"
    # Claude Code reads a matcher of names and `|` as an exact list of tool names
    assert entry["matcher"].split("|") == ["Edit", "Write", "NotebookEdit"]
    (hook,) = entry["hooks"]
    assert hook == {
        "type": "command",
        "command": 'python3 -I "$CLAUDE_PROJECT_DIR/.claude/hooks/guard_edit.py" || exit 2',
        "timeout": 5,
    }
    bash = [e for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "Bash"]
    assert len(bash) == 1 and "guard_bash.py" in json.dumps(bash)  # unchanged next to it
    deny = settings["permissions"]["deny"]
    for rule in (
        "Edit(**/.claude/settings.json)",
        "Edit(**/.claude/settings.local.json)",
        "Edit(**/.claude/hooks/**)",
        "Edit(~/.claude/settings.json)",
    ):
        assert rule in deny


def _registered(command_env: dict[str, str], stdin: str) -> subprocess.CompletedProcess[str]:
    """Run the registered command string through a shell, as Claude Code does."""
    _, entry = _registration()
    return subprocess.run(
        ["bash", "-c", entry["hooks"][0]["command"]],
        input=stdin,
        capture_output=True,
        text=True,
        env={**os.environ, **command_env},
        timeout=5,
    )


def test_registered_command_denies() -> None:
    event = json.dumps(edit(REPO / ".claude" / "settings.json", REPO, "Write"))
    result = _registered({"CLAUDE_PROJECT_DIR": str(REPO)}, event)
    assert result.returncode == 0
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    allowed = json.dumps(edit(REPO / "docs" / "engineering" / "x.md", REPO, "Write"))
    result = _registered({"CLAUDE_PROJECT_DIR": str(REPO)}, allowed)
    assert (result.returncode, result.stdout) == (0, "")


def test_registered_command_fails_closed_when_the_hook_cannot_run(tmp_path: Path) -> None:
    """A missing or unrunnable hook exits 2, which Claude Code treats as a blocking error."""
    event = json.dumps(edit(tmp_path / "x.py", tmp_path, "Write"))
    result = _registered({"CLAUDE_PROJECT_DIR": str(tmp_path / "missing")}, event)
    assert result.returncode == 2


@pytest.mark.parametrize(
    "path",
    [
        "/" + "a/" * 60_000 + "x",
        "/" + "../" * 60_000 + "x",
        "src/" + "./" * 90_000 + "app.py",
        "/" + "x" * 190_000,
    ],
    ids=["deep", "dotdot", "dots", "long-name"],  # long ids reach PYTEST_CURRENT_TEST: E2BIG
)
def test_worst_case_input_is_fast_and_deterministic(workspace: Path, path: str) -> None:
    """The hook's timeout is 5 s and a timed-out hook does not block, so stay far below it."""
    event = edit(path, workspace, "Write")
    start = time.monotonic()
    first = run(event, workspace)
    assert time.monotonic() - start < 1.5
    assert run(event, workspace) == first


# Regressions for the 2026-12-23 independent security review.
def test_symlink_followed_by_dotdot_is_denied(workspace: Path, tmp_path: Path) -> None:
    """`link/..` is the parent of the link's target, not of the link: normpath alone misses it."""
    claude = workspace / ".claude"
    (claude / "agents").mkdir()
    (workspace / "a").symlink_to(claude / "agents")
    (tmp_path / "h").symlink_to(claude / "hooks")
    for path in [
        f"{workspace}/a/../settings.json",
        f"{workspace}/a/../hooks/json.py",
        "a/../settings.local.json",
        f"{tmp_path}/h/../settings.json",
    ]:
        for tool in ("Edit", "Write"):
            assert run(edit(path, workspace, tool), workspace) == "deny", path


def test_notebook_edit_runs_the_hook() -> None:
    """NotebookEdit is in the registered matcher, so the hook process really sees it."""
    _, entry = _registration()
    assert "NotebookEdit" in entry["matcher"].split("|")
    event = {
        "cwd": str(REPO),
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": str(REPO / ".claude/hooks/x.ipynb"), "new_source": "x"},
    }
    result = _registered({"CLAUDE_PROJECT_DIR": str(REPO)}, json.dumps(event))
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("name", [".env", ".envrc", ".env.test", "*.key", "credentials.json"])
def test_secret_reads_are_denied(name: str) -> None:
    settings, _ = _registration()
    assert f"Read(**/{name})" in settings["permissions"]["deny"]
