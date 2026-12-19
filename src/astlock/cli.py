"""Command line. Exit codes: 0 done or allowed, 1 refused, 2 error."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from .analysis.symbols import UnparsableSource, resolver_for
from .core.repo import Repo, read_source
from .core.service import Astlock, agent_from_env, tolerate_unprintable_output
from .core.store import FileKey, Lock, LockConflict
from .errors import AstlockError
from .hooks import claude as claude_hook
from .hooks import git as git_hook


def main(argv: list[str] | None = None) -> int:
    tolerate_unprintable_output()
    args = _parser().parse_args(argv)
    try:
        # For a file argument, use the repo the file is in, not the one we're standing in.
        start = Path(args.file).resolve() if getattr(args, "file", None) else Path.cwd()
        with Astlock(Repo.find(start), agent_from_env()) as app:
            return args.run(app, args)
    except LockConflict as exc:
        print(f"astlock: refused. {exc}", file=sys.stderr)
        return 1
    except (AstlockError, OSError, sqlite3.Error) as exc:
        print(f"astlock: {exc}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="astlock", description="Lock functions and classes, not files, between coding agents."
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    claim = commands.add_parser("claim", help="lock a symbol")
    claim.add_argument("file")
    claim.add_argument("symbol", help="e.g. Parser.parse_header, or '<module>' for top-level code")
    claim.set_defaults(run=_claim)

    release = commands.add_parser("release", help="give up one lock, or all of yours")
    release.add_argument("file", nargs="?")
    release.add_argument("symbol", nargs="?")
    release.add_argument("--all", action="store_true")
    release.set_defaults(run=_release)

    status = commands.add_parser("status", help="list live locks")
    status.add_argument("--json", action="store_true")
    status.set_defaults(run=_status)

    check = commands.add_parser("check", help="would replacing a file's content be allowed?")
    check.add_argument("file")
    check.add_argument("--new-content", required=True, metavar="PATH")
    check.set_defaults(run=_check)

    stage = commands.add_parser("stage", help="git add, but only the symbols you hold")
    stage.add_argument("file")
    stage.set_defaults(run=_stage)

    commands.add_parser("heartbeat", help="refresh your locks").set_defaults(run=_heartbeat)
    commands.add_parser("gc", help="delete expired locks").set_defaults(run=_gc)
    commands.add_parser(
        "install-hooks", help="install the git hook and print the Claude Code settings"
    ).set_defaults(run=_install_hooks)
    return parser


def _claim(app: Astlock, args: argparse.Namespace) -> int:
    file = app.repo.file_key(Path(args.file))
    symbol = app.claim(file, args.symbol)
    print(f"claimed {symbol.name} in {file.path} (lines {symbol.line_start}-{symbol.line_end})")
    return 0


def _release(app: Astlock, args: argparse.Namespace) -> int:
    agent_id = app.require_agent()
    if args.all:
        if args.file:
            raise AstlockError("use either --all or a file and symbol")
        print(f"released {app.store.release_all(agent_id)} lock(s)")
        return 0
    if not args.symbol:
        raise AstlockError("release needs a file and a symbol, or --all")
    file = app.repo.file_key(Path(args.file))
    if not app.store.release(file, args.symbol, agent_id):
        raise AstlockError(f"{agent_id} holds no lock on {args.symbol} in {file.path}")
    print(f"released {args.symbol} in {file.path}")
    return 0


def _status(app: Astlock, args: argparse.Namespace) -> int:
    rows = [_current(app, lock) for lock in app.store.locks()]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no locks")
    for row in rows:
        print(
            f"{row['path']}:{row['line_start']}-{row['line_end']}  {row['symbol']}  "
            f"{row['agent_id']}  {row['state']}  expires in {row['expires_in']}s"
        )
    return 0


def _current(app: Astlock, lock: Lock) -> dict[str, object]:
    """The lock with its line range looked up in the file as it is now."""
    row = asdict(lock)
    del row["path_key"]
    row["expires_in"] = max(0, round(lock.expires_at - app.clock()))
    resolver = resolver_for(lock.path)
    assert resolver is not None, "only files with a resolver can be locked"
    try:
        symbols = resolver.parse(read_source(app.repo.root / lock.path)).symbols
    except UnparsableSource:
        return row | {"state": "unparsable"}
    symbol = symbols.get(lock.symbol)
    if symbol is None:
        return row | {"state": "missing"}
    return row | {
        "line_start": symbol.line_start,
        "line_end": symbol.line_end,
        "state": "unchanged" if symbol.source_hash == lock.source_hash else "modified",
    }


def _check(app: Astlock, args: argparse.Namespace) -> int:
    path, new_path = Path(args.file), Path(args.new_content)
    if not new_path.is_file():
        raise AstlockError(f"{new_path} does not exist")
    decision = app.check(app.repo.file_key(path), read_source(path), read_source(new_path))
    if decision.note:
        print(f"note: {decision.note}")
    for name, change in decision.changes.items():
        print(f"{change}: {name}")
    if not decision.allowed:
        print(f"astlock: refused.\n{app.describe_blockers(decision)}", file=sys.stderr)
        return 1
    print("allowed")
    return 0


def _stage(app: Astlock, args: argparse.Namespace) -> int:
    file: FileKey = app.repo.file_key(Path(args.file))
    result = app.stage(file)
    for name in result.staged:
        print(f"staged: {name}")
    for name, lock in result.skipped.items():
        print(f"skipped: {name} ({f'held by {lock.agent_id}' if lock else 'not claimed by you'})")
    if not result.staged:
        print(f"astlock: nothing of yours to stage in {file.path}", file=sys.stderr)
        return 1
    return 0


def _heartbeat(app: Astlock, args: argparse.Namespace) -> int:
    print(f"refreshed {app.store.heartbeat(app.require_agent())} lock(s)")
    return 0


def _gc(app: Astlock, args: argparse.Namespace) -> int:
    # Opening the store already deleted them.
    print(f"deleted {app.expired} expired lock(s)")
    return 0


def _install_hooks(app: Astlock, args: argparse.Namespace) -> int:
    # The Claude Code snippet goes out first, because installing the git hook can fail.
    print("Merge this into .claude/settings.local.json (it contains a path on this machine):\n")
    print(json.dumps(claude_hook.settings_snippet(), indent=2))
    print(f"\nInstalled the git hook at {git_hook.install(app.repo)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
