"""Git pre-commit hook, and installing it."""

import shlex
import sqlite3
import sys
from pathlib import Path

from ..core.repo import Repo
from ..core.service import Astlock, agent_from_env, tolerate_unprintable_output
from ..errors import AstlockError

_MARKER = "# Installed by astlock."


def main() -> int:
    """Refuse the commit if it changes symbols another agent holds. Any non-zero exit stops git."""
    tolerate_unprintable_output()
    try:
        with Astlock(Repo.find(Path.cwd()), agent_from_env()) as app:
            check = app.check_commit()
            refused = [app.describe_blockers(decision) for decision in check.refused]
    except (AstlockError, OSError, sqlite3.Error) as exc:
        print(f"astlock: commit refused, because the check itself failed: {exc}", file=sys.stderr)
        return 1
    if check.ignored:
        print(f"astlock: not checked, not Python: {', '.join(check.ignored)}", file=sys.stderr)
    for note in check.notes:
        print(f"astlock: {note}", file=sys.stderr)
    if not refused:
        return 0
    files = " ".join(shlex.quote(decision.file.path) for decision in check.refused)
    print(
        "astlock: commit refused. It changes code another agent has locked.\n"
        + "\n".join(refused)
        + "\nTo keep only your own symbols of a file staged: astlock stage <file>\n"
        f"To unstage without touching the working copy: git restore --staged -- {files}",
        file=sys.stderr,
    )
    return 1


def hook_command() -> str:
    """Shell command that runs this hook with the interpreter astlock is installed in."""
    # Forward slashes, because Git for Windows runs hooks with its own sh.
    return f"{shlex.quote(Path(sys.executable).as_posix())} -P -m astlock.hooks.git"


def install(repo: Repo) -> Path:
    """Write the pre-commit shim. Never replaces a hook that isn't ours."""
    hooks = Path(
        repo.git("rev-parse", "--path-format=absolute", "--git-path", "hooks").decode().rstrip("\n")
    ).resolve()
    path = hooks / "pre-commit"
    if not any(hooks.is_relative_to(base) for base in (repo.root, repo.git_dir)):
        raise AstlockError(
            f"core.hooksPath points outside this repo ({hooks}), so a hook there would run for "
            f"other repos too. Add this line to a pre-commit hook yourself:\n  {hook_command()} || exit 1"
        )
    if path.exists() and _MARKER not in path.read_text("utf-8", "replace"):
        raise AstlockError(
            f"{path} already exists. Add this line to it:\n  {hook_command()} || exit 1"
        )
    hooks.mkdir(parents=True, exist_ok=True)
    # Bytes, because sh can't run a script with CRLF line endings.
    path.write_bytes(f"#!/bin/sh\n{_MARKER}\nexec {hook_command()}\n".encode())
    path.chmod(0o755)
    return path


if __name__ == "__main__":
    sys.exit(main())
