import os
import subprocess
from textwrap import dedent

import pytest

BASE = dedent("""\
    import os


    class Parser:
        limit = 1

        def parse_header(self):
            return 1

        def parse_body(self):
            return 2


    def helper():
        return 3
    """)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Keep the developer's git config, hooks and agent ID out of the tests."""
    for name in [n for n in os.environ if n.startswith(("GIT_", "ASTLOCK_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")


class GitRepo:
    def __init__(self, root):
        self.root = root

    def git(self, *args, check=True, env=None):
        done = subprocess.run(
            ["git", *args],
            check=False,
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, **(env or {})},
        )
        assert not check or done.returncode == 0, done.stderr
        return done

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
        return target

    def read(self, path):
        return (self.root / path).read_bytes().decode()

    def edit(self, path, old, new):
        text = self.read(path)
        assert old in text
        return self.write(path, text.replace(old, new))

    def show(self, spec):
        return self.git("show", spec).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo with src/p.py committed. Its name has a space, as Windows home folders often do."""
    root = tmp_path / "my repo"
    root.mkdir()
    repo = GitRepo(root)
    repo.git("init", "-q", "-b", "main")
    repo.write("src/p.py", BASE)
    repo.git("add", "-A")
    repo.git("commit", "-qm", "base")
    monkeypatch.chdir(root)
    return repo
