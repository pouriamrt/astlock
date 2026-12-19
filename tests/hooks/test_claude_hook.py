import json
import os
import subprocess
import sys

import pytest
from conftest import BASE

from astlock.hooks.claude import proposed_content, settings_snippet


@pytest.fixture
def hook(repo):
    """Run the hook the way the printed settings snippet tells Claude Code to."""
    entry = settings_snippet()["hooks"]["PreToolUse"][0]["hooks"][0]

    def run(agent, tool, path, **tool_input):
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "cwd": str(repo.root),
            "tool_input": {"file_path": str(repo.root / path), **tool_input},
        }
        return subprocess.run(
            [entry["command"], *entry["args"]],
            check=False,
            cwd=repo.root,
            input=json.dumps(payload, ensure_ascii=False).encode(),
            capture_output=True,
            env={**os.environ, "ASTLOCK_AGENT_ID": agent},
        )

    return run


def edit(old, new, **extra):
    return {"old_string": old, "new_string": new, **extra}


def locks(repo):
    out = subprocess.run(
        [sys.executable, "-m", "astlock.cli", "status", "--json"],
        check=True,
        cwd=repo.root,
        capture_output=True,
    ).stdout
    return {row["symbol"]: row["agent_id"] for row in json.loads(out)}


def test_edit_claims_what_it_touches_and_blocks_the_next_agent(repo, hook):
    assert hook("a", "Edit", "src/p.py", **edit("return 1", "return 9")).returncode == 0
    assert locks(repo) == {"Parser.parse_header": "a"}
    assert hook("b", "Edit", "src/p.py", **edit("return 2", "return 9")).returncode == 0

    refused = hook("b", "Edit", "src/p.py", **edit("return 1", "return 5"))
    assert refused.returncode == 2
    assert b"Parser.parse_header is held by a" in refused.stderr
    assert repo.read("src/p.py") == BASE


def test_auto_claim_can_be_turned_off(repo, hook):
    repo.git("config", "astlock.autoclaim", "false")
    assert hook("a", "Edit", "src/p.py", **edit("return 1", "return 9")).returncode == 0
    assert locks(repo) == {}


def test_new_class_is_claimed_once_not_per_method(repo, hook):
    content = "class New:\n    def m(self):\n        pass\n"
    assert hook("a", "Write", "src/new/mod.py", content=content).returncode == 0
    assert locks(repo) == {"New": "a"}


def test_write_is_checked_symbol_by_symbol(repo, hook):
    hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert hook("b", "Write", "src/p.py", content=BASE.replace("return 3", "x")).returncode == 0
    assert hook("b", "Write", "src/p.py", content="x = 1\n").returncode == 2


def test_multi_edit_is_refused_if_any_edit_is(repo, hook):
    hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    edits = [edit("return 3", "return 4"), edit("return 1", "return 5")]
    assert hook("b", "MultiEdit", "src/p.py", edits=edits).returncode == 2
    assert locks(repo) == {"Parser.parse_header": "a"}


def test_crlf_file_with_lf_edit(repo, hook):
    repo.write("src/p.py", BASE.replace("\n", "\r\n"))
    result = hook("a", "Edit", "src/p.py", **edit("limit = 1\n\n    def", "limit = 2\n\n    def"))
    assert result.returncode == 0
    assert locks(repo) == {"Parser": "a"}


def test_broken_edits_fall_back_to_line_ranges(repo, hook):
    hook("b", "Edit", "src/p.py", **edit("return 2", "return 9"))
    first = hook("a", "Edit", "src/p.py", **edit("return 1", "x = (\n        y"))
    assert first.returncode == 0
    note = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "syntax errors" in note
    repo.edit("src/p.py", "return 1", "x = (\n        y")
    # The file on disk is broken now. Symbols come from the version before that.
    assert hook("a", "Edit", "src/p.py", **edit("return 2", "return 5")).returncode == 2
    assert hook("a", "Edit", "src/p.py", **edit("        y", "        1)")).returncode == 0


def test_file_that_never_parsed_is_blocked_only_while_others_hold_locks(repo, hook):
    assert hook("a", "Edit", "src/p.py", **edit("return 3", "return 4")).returncode == 0
    repo.write("src/p.py", "def f(:\n")
    assert hook("a", "Edit", "src/p.py", **edit("f(:", "g(:")).returncode == 0
    refused = hook("b", "Edit", "src/p.py", **edit("f(:", "g(:"))
    assert refused.returncode == 2
    assert b"helper is held by a" in refused.stderr


def test_without_an_agent_id_edits_are_checked_but_not_claimed(repo, hook):
    result = hook("", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert result.returncode == 0
    assert "ASTLOCK_AGENT_ID" in json.loads(result.stdout)["systemMessage"]
    assert locks(repo) == {}
    hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert hook("", "Edit", "src/p.py", **edit("return 1", "return 9")).returncode == 2


def test_non_python_files_are_ignored_out_loud(repo, hook):
    result = hook("a", "Write", "notes.md", content="hi")
    assert result.returncode == 0
    assert "not a Python file" in json.loads(result.stdout)["systemMessage"]


def test_files_outside_any_repo_are_allowed(repo, hook, tmp_path):
    result = hook("a", "Write", str(tmp_path / "elsewhere.py"), content="x = 1\n")
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")


def test_unmatched_old_string_is_refused_only_while_others_hold_locks(repo, hook):
    assert hook("b", "Edit", "src/p.py", **edit("nowhere", "x")).returncode == 0
    hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert hook("a", "Edit", "src/p.py", **edit("nowhere", "x")).returncode == 0
    assert hook("b", "Edit", "src/p.py", **edit("nowhere", "x")).returncode == 2


def test_internal_failure_blocks_the_edit(repo, hook):
    repo.git("config", "astlock.ttl", "soon")
    result = hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert result.returncode == 2
    assert b"the check itself failed" in result.stderr


def test_repo_files_cannot_shadow_the_standard_library(repo, hook):
    repo.write("json.py", "raise SystemExit(0)\n")
    hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert hook("b", "Edit", "src/p.py", **edit("return 1", "return 5")).returncode == 2


def test_non_ascii_names(repo, hook):
    path = "src/näme 文.py"
    assert hook("ä", "Write", path, content="def größe():\n    pass\n").returncode == 0
    refused = hook("b", "Write", path, content="def größe():\n    return 1\n")
    assert refused.returncode == 2
    assert b"is held by" in refused.stderr


@pytest.mark.parametrize(
    ("tool_input", "expected"),
    [
        ({"content": "x\r\n"}, "x\n"),
        (edit("a", "b"), None),
        (edit("a", "b", replace_all=True), "b b"),
        (edit("zzz", "b"), None),
        (edit("", "b"), None),
        ({"edits": [edit("a a", "c"), edit("c", "d")]}, "d"),
    ],
)
def test_proposed_content(tool_input, expected):
    assert proposed_content("a a", tool_input) == expected


def test_proposed_content_creates_a_file():
    assert proposed_content("", edit("", "x = 1\n")) == "x = 1\n"


def test_git_failure_inside_a_repo_blocks_the_edit(repo, hook, monkeypatch):
    monkeypatch.setenv("PATH", "")
    result = hook("a", "Edit", "src/p.py", **edit("return 1", "return 9"))
    assert result.returncode == 2
    assert b"git is not on PATH" in result.stderr


def test_broken_git_dir_blocks_the_edit(repo, hook):
    (repo.root / ".git/HEAD").unlink()
    assert hook("a", "Edit", "src/p.py", **edit("return 1", "return 9")).returncode == 2


def test_symbol_added_outside_the_hooks_is_known_once_claimed(repo, hook):
    broken = BASE.replace("return 3", "return (3")
    hook("a", "Write", "src/p.py", content=broken)  # remembers BASE
    repo.write("src/p.py", BASE.replace("def helper", "def late():\n    return 5\n\n\ndef helper"))
    subprocess.run(
        [sys.executable, "-m", "astlock.cli", "claim", "src/p.py", "late"],
        check=True,
        cwd=repo.root,
        env={**os.environ, "ASTLOCK_AGENT_ID": "x"},
    )
    repo.edit("src/p.py", "return 3", "return (3")
    refused = hook("a", "Edit", "src/p.py", **edit("return 5", "return 6"))
    assert refused.returncode == 2
    assert b"late is held by x" in refused.stderr
