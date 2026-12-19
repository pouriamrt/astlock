import json
import os

import pytest
from conftest import BASE

from astlock.cli import main


@pytest.fixture
def run(monkeypatch, capsys):
    def run(agent, *args):
        with monkeypatch.context() as patch:
            patch.setenv("ASTLOCK_AGENT_ID", agent)
            code = main(list(args))
        out, err = capsys.readouterr()
        return code, out, err

    return run


@pytest.fixture
def commit(repo, run):
    assert run("", "install-hooks")[0] == 0

    def commit(agent, *args):
        return repo.git(
            "commit", "-m", "change", *args, check=False, env={"ASTLOCK_AGENT_ID": agent}
        )

    return commit


def test_install_prints_settings_and_is_repeatable(repo, run):
    for _ in range(2):
        code, out, _ = run("", "install-hooks")
        assert code == 0
    snippet = json.loads(out[out.index("{") : out.rindex("}") + 1])
    (entry,) = snippet["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Edit|MultiEdit|Write"
    assert entry["hooks"][0]["onFailure"] == "block"
    shim = (repo.root / ".git/hooks/pre-commit").read_bytes()
    assert shim.startswith(b"#!/bin/sh\n")
    assert b"\r" not in shim


def test_install_keeps_an_existing_hook(repo, run):
    repo.write(".git/hooks/pre-commit", "#!/bin/sh\necho mine\n")
    code, _, err = run("", "install-hooks")
    assert (code, "astlock.hooks.git || exit 1" in err) == (2, True)
    assert "mine" in repo.read(".git/hooks/pre-commit")


def test_install_refuses_a_hooks_path_shared_with_other_repos(repo, run, tmp_path):
    repo.git("config", "core.hooksPath", str(tmp_path / "shared"))
    code, _, err = run("", "install-hooks")
    assert (code, "outside this repo" in err) == (2, True)
    assert not (tmp_path / "shared").exists()


def test_install_follows_a_hooks_path_inside_the_repo(repo, run):
    repo.git("config", "core.hooksPath", ".githooks")
    assert run("", "install-hooks")[0] == 0
    assert (repo.root / ".githooks/pre-commit").is_file()


def test_commit_touching_another_agents_symbol_is_refused(repo, run, commit):
    run("a", "claim", "src/p.py", "helper")
    repo.edit("src/p.py", "return 3", "return 4")
    refused = commit("b", "-a")
    assert refused.returncode == 1
    assert "helper is held by a" in refused.stderr
    assert commit("", "-a").returncode == 1
    assert commit("a", "-a").returncode == 0


def test_commit_checks_the_index_not_the_working_copy(repo, run, commit):
    run("a", "claim", "src/p.py", "helper")
    repo.edit("src/p.py", "return 1", "return 9")
    repo.git("add", "-A")
    repo.edit("src/p.py", "return 3", "return 4")
    assert commit("b").returncode == 0


def test_deleting_or_renaming_a_locked_file_is_refused(repo, run, commit):
    run("a", "claim", "src/p.py", "helper")
    repo.git("mv", "src/p.py", "src/q.py")
    assert commit("b").returncode == 1


def test_unparsable_staged_file_falls_back_to_line_ranges(repo, run, commit):
    run("a", "claim", "src/p.py", "helper")
    repo.edit("src/p.py", "return 3", "return (3")
    refused = commit("b", "-a")
    assert refused.returncode == 1
    assert "syntax errors" in refused.stderr


def test_non_python_files_are_ignored_out_loud(repo, commit):
    repo.write("notes.md", "hi")
    repo.git("add", "-A")
    done = commit("b")
    assert done.returncode == 0
    assert "not Python: notes.md" in done.stderr


def test_first_commit(repo, run, commit):
    repo.git("checkout", "-q", "--orphan", "fresh")
    run("a", "claim", "src/p.py", "helper")
    assert commit("b").returncode == 1
    assert commit("a").returncode == 0


def test_commit_from_a_linked_worktree(repo, run, commit, tmp_path):
    repo.git("worktree", "add", "-q", str(tmp_path / "wt"))
    run("a", "claim", "src/p.py", "helper")
    wt = tmp_path / "wt"
    (wt / "src/p.py").write_text(BASE.replace("return 3", "return 4"))
    done = repo.git("-C", str(wt), "commit", "-am", "x", check=False, env={"ASTLOCK_AGENT_ID": "b"})
    assert done.returncode == 1
    assert "helper is held by a" in done.stderr


def test_internal_failure_refuses_the_commit(repo, commit):
    repo.git("config", "astlock.ttl", "soon")
    repo.edit("src/p.py", "return 3", "return 4")
    done = commit("a", "-a")
    assert done.returncode == 1
    assert "check itself failed" in done.stderr


def test_unusable_database_is_an_error_not_a_crash(repo, run, commit):
    repo.write(".git/astlock/locks.db", "not a database, but long enough to look like one" * 50)
    repo.edit("src/p.py", "return 3", "return 4")
    done = commit("a", "-a")
    assert done.returncode == 1
    assert "check itself failed" in done.stderr
    assert "Traceback" not in done.stderr
    assert run("a", "status")[0] == 2


@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit")
def test_shim_is_executable(repo, run):
    run("", "install-hooks")
    assert os.access(repo.root / ".git/hooks/pre-commit", os.X_OK)
