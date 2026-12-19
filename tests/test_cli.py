import json
import sys

import pytest
from conftest import BASE

from astlock.cli import main
from astlock.core.repo import Repo, git_path_key
from astlock.core.service import Astlock


@pytest.fixture
def run(monkeypatch, capsys):
    def run(agent, *args):
        monkeypatch.setenv("ASTLOCK_AGENT_ID", agent)
        code = main(list(args))
        out, err = capsys.readouterr()
        return code, out, err

    return run


def status(run):
    return {row["symbol"]: row for row in json.loads(run("", "status", "--json")[1])}


def test_claim_conflict_and_release(repo, run):
    assert run("a", "claim", "src/p.py", "Parser.parse_header")[0] == 0
    code, _, err = run("b", "claim", "src/p.py", "Parser")
    assert (code, "locked by a" in err) == (1, True)
    assert run("b", "claim", "src/p.py", "Parser.parse_body")[0] == 0
    assert run("b", "release", "src/p.py", "Parser.parse_header")[0] == 2
    assert run("a", "release", "src/p.py", "Parser.parse_header")[0] == 0
    assert run("b", "claim", "src/p.py", "Parser")[0] == 0
    assert run("b", "release", "--all")[1] == "released 2 lock(s)\n"
    assert run("b", "status")[1] == "no locks\n"


def test_database_lives_in_the_git_dir(repo, run):
    run("a", "claim", "src/p.py", "helper")
    assert (repo.root / ".git/astlock/locks.db").is_file()


def test_claim_needs_an_agent_id(repo, run):
    for blank in ("", "  "):
        code, _, err = run(blank, "claim", "src/p.py", "helper")
        assert (code, "ASTLOCK_AGENT_ID" in err) == (2, True)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("src/p.py", "nope"), "It has: <module>, Parser, Parser.parse_header"),
        (("src/missing.py", "f"), "does not exist"),
        (("notes.md", "f"), "covers only .py files"),
        (("../outside.py", "f"), "not in a git working tree"),
    ],
)
def test_claim_errors(repo, run, args, message):
    repo.write("notes.md", "hi")
    code, _, err = run("a", "claim", *args)
    assert (code, message in err) == (2, True), err


def test_works_from_a_subdirectory(repo, run, monkeypatch):
    monkeypatch.chdir(repo.root / "src")
    assert "src/p.py" in run("a", "claim", "p.py", "helper")[1]


def test_status_follows_the_symbol_when_lines_move(repo, run):
    run("a", "claim", "src/p.py", "helper")
    before = status(run)["helper"]
    repo.write("src/p.py", "# one\n# two\n" + BASE)
    after = status(run)["helper"]
    assert after["line_start"] == before["line_start"] + 2
    assert after["state"] == "unchanged"
    repo.edit("src/p.py", "return 3", "return 4")
    assert status(run)["helper"]["state"] == "modified"
    repo.write("src/p.py", "x = 1\n")
    assert status(run)["helper"]["state"] == "missing"
    repo.write("src/p.py", "x = (\n")
    assert status(run)["helper"]["state"] == "unparsable"


def test_lock_survives_code_moving_above_it(repo, run):
    run("a", "claim", "src/p.py", "helper")
    repo.write("src/p.py", "# one\n# two\n" + BASE)
    new = repo.write("new.txt", repo.read("src/p.py").replace("return 3", "return 4"))
    assert run("b", "check", "src/p.py", "--new-content", str(new))[0] == 1


def test_check_reports_changes_and_claims_nothing(repo, run):
    run("a", "claim", "src/p.py", "helper")
    new = repo.write("new.txt", BASE.replace("return 1", "return 9"))
    code, out, _ = run("b", "check", "src/p.py", "--new-content", str(new))
    assert (code, out) == (0, "modified: Parser.parse_header\nallowed\n")
    assert set(status(run)) == {"helper"}

    new = repo.write("new.txt", BASE.replace("return 3", "return (3"))
    code, out, err = run("b", "check", "src/p.py", "--new-content", str(new))
    assert code == 1
    assert "syntax errors" in out
    assert "helper is held by a" in err


def test_commands_refresh_locks_and_gc_counts_expired(repo, run, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("astlock.core.service.Astlock.__init__.__defaults__", (lambda: now[0],))
    repo.git("config", "astlock.ttl", "60")
    run("a", "claim", "src/p.py", "helper")
    now[0] += 50
    run("a", "status")
    now[0] += 50
    assert run("a", "heartbeat")[1] == "refreshed 1 lock(s)\n"
    now[0] += 60
    assert run("a", "gc")[1] == "deleted 1 expired lock(s)\n"


def test_bad_config_is_reported(repo, run):
    repo.git("config", "astlock.ttl", "soon")
    code, _, err = run("a", "status")
    assert (code, "astlock.ttl" in err) == (2, True)


def test_stage_takes_only_your_symbols(repo, run):
    run("a", "claim", "src/p.py", "Parser.parse_header")
    run("b", "claim", "src/p.py", "Parser.parse_body")
    repo.edit("src/p.py", "return 1", "return 10")
    repo.edit("src/p.py", "return 2", "return 20")
    code, out, _ = run("a", "stage", "src/p.py")
    assert code == 0
    assert "staged: Parser.parse_header" in out
    assert "skipped: Parser.parse_body (held by b)" in out
    assert repo.show(":src/p.py") == BASE.replace("return 1", "return 10")
    # b's stage starts from HEAD, so it replaces a's staged change instead of adding to it.
    run("b", "stage", "src/p.py")
    assert repo.show(":src/p.py") == BASE.replace("return 2", "return 20")


def test_stage_separates_neighbouring_new_functions(repo, run):
    both = BASE + "\n\ndef from_a():\n    pass\n\n\ndef from_b():\n    pass\n"
    repo.write("src/p.py", both)
    run("a", "claim", "src/p.py", "from_a")
    run("b", "claim", "src/p.py", "from_b")
    assert run("b", "stage", "src/p.py")[0] == 0
    assert repo.show(":src/p.py") == BASE + "\n\ndef from_b():\n    pass\n"


def test_stage_handles_removal_next_to_another_agents_edit(repo, run):
    run("a", "claim", "src/p.py", "Parser.parse_header")
    run("b", "claim", "src/p.py", "Parser.parse_body")
    repo.edit("src/p.py", "    def parse_header(self):\n        return 1\n\n", "")
    repo.edit("src/p.py", "return 2", "return 20")
    assert run("a", "stage", "src/p.py")[0] == 0
    staged = repo.show(":src/p.py")
    assert "parse_header" not in staged
    assert "return 2\n" in staged


def test_stage_whole_file_when_everything_is_yours(repo, run):
    run("a", "claim", "src/p.py", "helper")
    repo.write("src/p.py", "\n" + BASE.replace("return 3", "return 4"))
    run("a", "stage", "src/p.py")
    assert repo.git("diff", "--name-only").stdout == ""


def test_stage_before_the_first_commit_and_with_nothing_yours(repo, run):
    repo.git("checkout", "-q", "--orphan", "fresh")
    repo.git("rm", "-rq", "--cached", ".")
    code, _, err = run("a", "stage", "src/p.py")
    assert (code, "nothing of yours" in err) == (1, True)
    run("a", "claim", "src/p.py", "helper")
    assert run("a", "stage", "src/p.py")[0] == 0
    assert repo.show(":src/p.py").strip() == "def helper():\n    return 3"


def test_stage_keeps_crlf_out_of_the_index_when_autocrlf_is_on(repo, run):
    repo.git("config", "core.autocrlf", "true")
    run("a", "claim", "src/p.py", "helper")
    run("b", "claim", "src/p.py", "Parser")
    changed = BASE.replace("return 3", "return 4").replace("return 1", "return 9")
    repo.write("src/p.py", changed.replace("\n", "\r\n"))
    assert run("a", "stage", "src/p.py")[0] == 0
    blob = repo.git("cat-file", "blob", ":src/p.py").stdout
    assert blob == BASE.replace("return 3", "return 4")


def test_stage_refuses_a_broken_file(repo, run):
    run("a", "claim", "src/p.py", "helper")
    repo.edit("src/p.py", "return 3", "return (3")
    code, _, err = run("a", "stage", "src/p.py")
    assert (code, "syntax errors" in err) == (2, True)


def test_linked_worktrees_share_locks(repo, run, monkeypatch, tmp_path):
    repo.git("worktree", "add", "-q", str(tmp_path / "wt"))
    run("a", "claim", "src/p.py", "helper")
    monkeypatch.chdir(tmp_path / "wt")
    assert run("b", "claim", "src/p.py", "helper")[0] == 1


def test_stage_keeps_a_missing_final_newline(repo, run):
    repo.write("src/p.py", BASE.rstrip("\n"))
    repo.git("commit", "-qam", "no final newline")
    run("a", "claim", "src/p.py", "Parser.parse_header")
    run("b", "claim", "src/p.py", "helper")
    repo.edit("src/p.py", "return 1", "return 10")
    repo.edit("src/p.py", "return 3", "return 30")
    assert run("a", "stage", "src/p.py")[0] == 0
    blob = repo.git("cat-file", "blob", ":src/p.py").stdout
    assert blob == BASE.rstrip("\n").replace("return 1", "return 10")


def test_stage_includes_a_move_of_your_symbol(repo, run):
    run("a", "claim", "src/p.py", "helper")
    run("b", "claim", "src/p.py", "Parser.parse_header")
    helper = "def helper():\n    return 3\n"
    repo.write(
        "src/p.py",
        BASE.replace("\n\n" + helper, "")
        .replace("class Parser", helper + "\n\nclass Parser")
        .replace("return 1", "return 10"),
    )
    assert "staged: helper" in run("a", "stage", "src/p.py")[1]
    staged = repo.show(":src/p.py")
    assert staged.count("def helper") == 1
    assert staged.index("def helper") < staged.index("class Parser")
    assert "return 10" not in staged


@pytest.mark.skipif(sys.platform == "linux", reason="paths are case-sensitive on Linux")
def test_stage_uses_gits_spelling_of_the_path(repo):
    with Astlock(Repo.find(repo.root), "a") as app:
        wrong_case = git_path_key("SRC/P.py")
        app.claim(wrong_case, "helper")
        repo.edit("src/p.py", "return 3", "return 4")
        app.stage(wrong_case)
    assert repo.git("ls-files").stdout == "src/p.py\n"
    assert repo.git("diff", "--name-only").stdout == ""


def test_stage_of_an_emptied_file_removes_only_your_symbols(repo, run):
    run("a", "claim", "src/p.py", "helper")
    run("b", "claim", "src/p.py", "Parser")
    repo.write("src/p.py", "")
    assert run("a", "stage", "src/p.py")[0] == 0
    staged = repo.show(":src/p.py")
    assert "helper" not in staged
    assert "parse_body" in staged
