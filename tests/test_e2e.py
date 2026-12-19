"""Two agents in one checkout, driven only through the hooks, the CLI and git."""

import json
import os
import subprocess
import sys
import time

import pytest
from conftest import BASE

from astlock.hooks.claude import settings_snippet


class Agent:
    def __init__(self, repo, name):
        self.repo = repo
        self.env = {**os.environ, "ASTLOCK_AGENT_ID": name}

    def run(self, *command, stdin=None):
        return subprocess.run(
            command,
            check=False,
            cwd=self.repo.root,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env,
        )

    def astlock(self, *args):
        return self.run(sys.executable, "-m", "astlock.cli", *args)

    def commit(self, *args):
        return self.run("git", "commit", "-m", "change", *args)

    def edit(self, path, old, new):
        """What Claude Code does: ask the hook, and write only if it doesn't exit 2."""
        (hook,) = settings_snippet()["hooks"]["PreToolUse"][0]["hooks"]
        payload = {
            "tool_name": "Edit",
            "cwd": str(self.repo.root),
            "tool_input": {
                # str() gives backslashes on Windows, as Claude Code does.
                "file_path": str(self.repo.root / path),
                "old_string": old,
                "new_string": new,
            },
        }
        done = self.run(hook["command"], *hook["args"], stdin=json.dumps(payload))
        if done.returncode != 2:
            self.repo.edit(path, old, new)
        return done


@pytest.fixture
def agents(repo):
    a, b = Agent(repo, "agent-a"), Agent(repo, "agent-b")
    assert a.astlock("install-hooks").returncode == 0
    return a, b


def test_different_methods_in_one_file_both_get_committed(repo, agents):
    a, b = agents
    assert a.edit("src/p.py", "return 1", "return 10").returncode == 0
    assert b.edit("src/p.py", "return 2", "return 20").returncode == 0

    # A plain `git add` would sweep up the other agent's change, so the hook stops it.
    assert a.commit("-a").returncode == 1

    for agent in (a, b):
        assert agent.astlock("stage", "src/p.py").returncode == 0
        done = agent.commit()
        assert done.returncode == 0, done.stderr

    first = BASE.replace("return 1", "return 10")
    assert repo.show("HEAD~1:src/p.py") == first
    assert repo.show("HEAD:src/p.py") == first.replace("return 2", "return 20")
    assert repo.git("status", "--porcelain").stdout == ""


def test_same_method_is_refused_at_edit_and_at_commit(repo, agents):
    a, b = agents
    assert a.edit("src/p.py", "return 1", "return 10").returncode == 0

    refused = b.edit("src/p.py", "return 10", "return 99")
    assert refused.returncode == 2
    assert "Parser.parse_header is held by agent-a" in refused.stderr
    assert "return 99" not in repo.read("src/p.py")

    # b goes around the edit hook, for example with sed.
    repo.edit("src/p.py", "return 10", "return 99")
    refused = b.commit("-a")
    assert refused.returncode == 1
    assert "Parser.parse_header is held by agent-a" in refused.stderr
    assert repo.show("HEAD:src/p.py") == BASE


def test_stale_lock_expires_and_the_other_agent_gets_through(repo, agents):
    a, b = agents
    repo.git("config", "astlock.ttl", "8")
    assert a.edit("src/p.py", "return 1", "return 10").returncode == 0
    assert b.edit("src/p.py", "return 10", "return 99").returncode == 2

    time.sleep(8.2)
    assert b.edit("src/p.py", "return 10", "return 99").returncode == 0
    assert b.commit("-a").returncode == 0
    assert a.edit("src/p.py", "return 99", "return 1").returncode == 2
