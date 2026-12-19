"""Everything that talks to git or turns file bytes into text."""

import io
import subprocess
import sys
import tokenize
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from ..errors import AstlockError
from .store import DEFAULT_TTL, FileKey


class NotInRepo(AstlockError):
    pass


@dataclass(frozen=True)
class Config:
    auto_claim: bool = True
    ttl: int = DEFAULT_TTL


def run_git(args: list[str], cwd: Path, stdin: bytes | None = None) -> bytes:
    """Run git and return stdout. Bytes throughout, because paths and blobs have no fixed encoding."""
    try:
        done = subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=cwd,
            input=stdin,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AstlockError("git is not on PATH") from exc
    if done.returncode:
        raise AstlockError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


class Repo:
    def __init__(self, root: Path, git_dir: Path):
        self.root = root
        self.git_dir = git_dir
        """The common git directory, shared by all linked worktrees."""

    @classmethod
    def find(cls, start: Path) -> "Repo":
        """The repo containing `start`, which may be a path that doesn't exist yet."""
        while not start.is_dir():
            start = start.parent
        try:
            out = run_git(
                ["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
                start,
            )
        except AstlockError as exc:
            # Only "there is no repo here" may count as outside; hooks let such files through.
            if any((folder / ".git").exists() for folder in (start, *start.parents)):
                raise
            raise NotInRepo(f"{start} is not in a git working tree ({exc})") from exc
        root, git_dir = out.decode("utf-8", "surrogateescape").splitlines()
        return cls(Path(root).resolve(), Path(git_dir).resolve())

    def file_key(self, path: Path) -> FileKey:
        """Key for an absolute path, or one relative to the current directory."""
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            raise NotInRepo(f"{path} is outside the repo at {self.root}")
        return git_path_key(resolved.relative_to(self.root).as_posix())

    def tracked_key(self, file: FileKey) -> FileKey:
        """The same file as git spells it, which may differ in case from what the user typed."""
        for path in self.git("ls-files", "-z").decode("utf-8", "surrogateescape").split("\0"):
            if (tracked := git_path_key(path)).key == file.key:
                return tracked
        return file

    def git(self, *args: str, stdin: bytes | None = None) -> bytes:
        return run_git(list(args), self.root, stdin)

    def config(self) -> Config:
        # git exits 1 when nothing matches, so ask for the whole list instead of --get-regexp.
        entries = self.git("config", "--list", "-z").decode("utf-8", "replace").split("\0")
        values = dict(entry.partition("\n")[::2] for entry in entries)
        auto_claim = values.get("astlock.autoclaim", "true").lower()
        ttl = values.get("astlock.ttl", str(DEFAULT_TTL))
        if not ttl.isdecimal() or int(ttl) == 0:
            raise AstlockError(f"git config astlock.ttl must be a number of seconds, not {ttl!r}")
        if auto_claim not in ("true", "yes", "on", "1", "", "false", "no", "off", "0"):
            raise AstlockError(
                f"git config astlock.autoclaim must be true or false, not {auto_claim!r}"
            )
        return Config(auto_claim not in ("false", "no", "off", "0"), int(ttl))


def git_path_key(path: str) -> FileKey:
    """Key for a path as git spells it: relative to the root, with forward slashes."""
    key = unicodedata.normalize("NFC", path)
    if sys.platform in ("win32", "darwin"):  # case-insensitive file systems by default
        key = key.casefold()
    return FileKey(path, key)


def source_encoding(data: bytes) -> str:
    """Encoding from the BOM or coding comment, as Python itself would read the file."""
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        data.decode(encoding)
    except (SyntaxError, UnicodeDecodeError):
        return "utf-8"
    return encoding


def decode_source(data: bytes) -> str:
    return data.decode(source_encoding(data), "surrogateescape")


def read_source(path: Path) -> str:
    """Text of a source file, or "" if it doesn't exist."""
    try:
        return decode_source(path.read_bytes())
    except FileNotFoundError:
        return ""
