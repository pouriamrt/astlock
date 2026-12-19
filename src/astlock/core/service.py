"""The library API. The CLI and both hooks are thin wrappers around `Astlock`."""

import io
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self

from ..analysis.changes import ChangeSet, detect_changes, merge_owned
from ..analysis.symbols import Resolver, Symbol, UnparsableSource, resolver_for
from ..errors import AstlockError
from .repo import Repo, decode_source, git_path_key, read_source, source_encoding
from .store import FileKey, Lock, LockStore, Target, covers

AGENT_ENV = "ASTLOCK_AGENT_ID"


def agent_from_env() -> str | None:
    return os.environ.get(AGENT_ENV, "").strip() or None


def tolerate_unprintable_output() -> None:
    """A legacy Windows code page can't print every identifier Python allows."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


@dataclass(frozen=True)
class Decision:
    """Whether one file's change may go ahead, and why not."""

    file: FileKey
    changes: dict[str, str]
    blockers: dict[str, Lock]
    note: str | None = None

    @property
    def allowed(self) -> bool:
        return not self.blockers


@dataclass(frozen=True)
class CommitCheck:
    refused: list[Decision]
    notes: list[str]
    ignored: list[str]
    """Staged files in languages astlock doesn't cover."""


@dataclass(frozen=True)
class StageResult:
    staged: list[str]
    skipped: dict[str, Lock | None]
    """Changed symbols left out, with the other agent's lock or None if nobody holds one."""


class Astlock:
    """Locks of one repo, as seen by one agent. Opening it refreshes that agent's locks."""

    def __init__(
        self, repo: Repo, agent_id: str | None, clock: Callable[[], float] = time.time
    ) -> None:
        self.repo = repo
        self.agent_id = agent_id
        self.config = repo.config()
        self.clock = clock
        self.store = LockStore(repo.git_dir / "astlock" / "locks.db", clock)
        self.expired = self.store.gc()
        if agent_id:
            self.store.heartbeat(agent_id)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.store.close()

    def require_agent(self) -> str:
        if not self.agent_id:
            raise AstlockError(f"set {AGENT_ENV} to a name that is unique to this agent")
        return self.agent_id

    def claim(self, file: FileKey, symbol: str) -> Symbol:
        """Lock a symbol that exists in the working copy. Raises LockConflict if it's taken."""
        agent_id = self.require_agent()
        path = self.repo.root / file.path
        if not path.is_file():
            raise AstlockError(f"{file.path} does not exist")
        try:
            source = read_source(path)
            table = _resolver(file).parse(source)
        except UnparsableSource as exc:
            raise AstlockError(f"{file.path} has syntax errors: {exc}") from exc
        if symbol not in table.symbols:
            raise AstlockError(
                f"no symbol {symbol!r} in {file.path}. It has: {', '.join(table.symbols)}"
            )
        found = table.symbols[symbol]
        with self.store.transaction():
            self.store.claim(file, [_target(found)], agent_id, self.config.ttl)
            self.store.save_parsed_source(file, source)
        return found

    def check(self, file: FileKey, old: str, new: str) -> Decision:
        """Would this change be allowed? Claims nothing."""
        return self._decide(file, self._detect(file, old, new))

    def authorize_edit(self, file: FileKey, old: str, new: str) -> Decision:
        """Check an edit that is about to happen and, if configured, claim what it touches."""
        result = self._detect(file, old, new)
        with self.store.transaction():
            decision = self._decide(file, result)
            if not decision.allowed:
                return decision
            if result.parsed_source is not None:
                self.store.save_parsed_source(file, result.parsed_source)
            if self.agent_id and self.config.auto_claim:
                held = self._held(file)
                names = [n for n in result.symbols if not any(covers(h, n) for h in held)]
                outermost = [n for n in names if not any(o != n and covers(o, n) for o in names)]
                self.store.claim(
                    file,
                    [_target(result.symbols[n]) for n in outermost],
                    self.agent_id,
                    self.config.ttl,
                )
        return decision

    def check_commit(self) -> CommitCheck:
        """Check the index against HEAD."""
        check = CommitCheck([], [], [])
        fields = (
            self.repo.git("diff", "--cached", "--name-status", "--no-renames", "-z")
            .decode("utf-8", "surrogateescape")
            .split("\0")
        )
        for status, path in zip(fields[::2], fields[1::2], strict=False):
            if resolver_for(path) is None:
                check.ignored.append(path)
                continue
            old = "" if status == "A" else self._blob(f"HEAD:{path}")
            new = "" if status == "D" else self._blob(f":{path}")
            decision = self.check(git_path_key(path), old, new)
            if not decision.allowed:
                check.refused.append(decision)
            if decision.note:
                check.notes.append(f"{path}: {decision.note}")
        return check

    def stage(self, file: FileKey) -> StageResult:
        """Stage HEAD plus this agent's own symbols from the working copy.

        Starts from HEAD and not from the index, because agents in one checkout share the index
        and it may already hold someone else's change to this file.
        """
        self.require_agent()
        resolver = _resolver(file)
        file = self.repo.tracked_key(file)
        path = self.repo.root / file.path
        raw = path.read_bytes() if path.is_file() else b""
        in_head = self.repo.git("ls-tree", "HEAD", "--", file.path) if self._has_head() else b""
        old = self._blob(f"HEAD:{file.path}") if in_head else ""
        new = decode_source(raw)
        try:
            old_table, new_table = resolver.parse(old), resolver.parse(new)
        except UnparsableSource as exc:
            raise AstlockError(f"can't stage {file.path}, it has syntax errors: {exc}") from exc

        held = self._held(file)

        def is_mine(name: str) -> bool:
            return any(covers(h, name) for h in held)

        changes = detect_changes(old, new, resolver).changes
        mine = [name for name in changes if is_mine(name)]
        others = [name for name in changes if not is_mine(name)]
        blockers = self.store.blockers(file, others, self.agent_id)
        result = StageResult(mine, {name: blockers.get(name) for name in others})
        if not mine:
            return result
        if not others:
            self.repo.git("add", "--", file.path)
            return result

        merged = "\n".join(merge_owned(old_table, new_table, is_mine))
        last_line_from = new if new_table.owners and is_mine(new_table.owners[-1]) else old
        if last_line_from.endswith("\n"):
            merged += "\n"
        if not path.is_file() or not _is_exactly(mine, old, new, merged, resolver):
            raise AstlockError(
                f"can't separate your changes in {file.path} from {', '.join(others)}; "
                "wait until those are committed"
            )
        if b"\r\n" in raw:
            merged = merged.replace("\n", "\r\n")
        # --path applies the same line-ending filters as `git add`.
        blob = self.repo.git(
            "hash-object", "-w", "--stdin", f"--path={file.path}",
            stdin=merged.encode(source_encoding(raw), "surrogateescape"),
        ).decode().strip()  # fmt: skip
        mode = in_head.split(b" ", 1)[0].decode() if in_head else "100644"
        self.repo.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{file.path}")
        return result

    def describe_blockers(self, decision: Decision) -> str:
        """One line per refused symbol, naming the holder."""
        lines = []
        for name, lock in decision.blockers.items():
            via = "" if lock.symbol == name else f" through a lock on {lock.symbol}"
            left = max(0, round(lock.expires_at - self.clock()))
            lines.append(
                f"  {decision.file.path}: {name} is held by {lock.agent_id}{via} "
                f"(expires in {left}s unless refreshed)"
            )
        return "\n".join(lines)

    def _detect(self, file: FileKey, old: str, new: str) -> ChangeSet:
        return detect_changes(old, new, _resolver(file), self.store.parsed_source(file))

    def _decide(self, file: FileKey, result: ChangeSet) -> Decision:
        names = result.changes
        if not result.attributed:
            names = {lock.symbol: "modified" for lock in self.store.locks(file)}
        blockers = self.store.blockers(file, names, self.agent_id)
        return Decision(file, result.changes, blockers, result.note)

    def _held(self, file: FileKey) -> list[str]:
        return [lock.symbol for lock in self.store.locks(file) if lock.agent_id == self.agent_id]

    def _blob(self, spec: str) -> str:
        return decode_source(self.repo.git("cat-file", "blob", spec))

    def _has_head(self) -> bool:
        try:
            self.repo.git("rev-parse", "--verify", "--quiet", "HEAD")
        except AstlockError:
            return False
        return True


def _is_exactly(mine: list[str], old: str, new: str, merged: str, resolver: Resolver) -> bool:
    """Does `merged` have all of my changes and nobody else's?"""
    from_old = detect_changes(old, merged, resolver)
    to_new = detect_changes(merged, new, resolver)
    return (
        not from_old.note
        and set(from_old.changes) == set(mine)
        and not set(to_new.changes).intersection(mine)
    )


def _resolver(file: FileKey) -> Resolver:
    resolver = resolver_for(file.path)
    if resolver is None:
        raise AstlockError(
            f"{file.path} is not a Python file; astlock covers only .py files so far"
        )
    return resolver


def _target(symbol: Symbol) -> Target:
    return Target(symbol.name, symbol.kind, symbol.line_start, symbol.line_end, symbol.source_hash)
