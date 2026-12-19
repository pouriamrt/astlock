"""SQLite lock store. Knows names and nesting, nothing about source code or git."""

import sqlite3
import time
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..errors import AstlockError

DEFAULT_TTL = 600
# Must stay well below the Claude Code hook timeout: a timed-out hook lets the edit through.
BUSY_TIMEOUT_SECONDS = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS locks (
    path_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    path TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    source_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_heartbeat REAL NOT NULL,
    ttl INTEGER NOT NULL,
    PRIMARY KEY (path_key, symbol)
);
CREATE TABLE IF NOT EXISTS parsed_sources (
    path_key TEXT PRIMARY KEY,
    source TEXT NOT NULL
);
"""

_LOCK_COLUMNS = (
    "path_key, symbol, path, agent_id, kind, line_start, line_end, "
    "source_hash, created_at, last_heartbeat, ttl"
)


@dataclass(frozen=True)
class FileKey:
    """A repo-relative path: `path` as spelled, `key` as compared (case-folded where needed)."""

    path: str
    key: str


@dataclass(frozen=True)
class Target:
    """A symbol to lock, as it looks at claim time."""

    symbol: str
    kind: str
    line_start: int
    line_end: int
    source_hash: str


@dataclass(frozen=True)
class Lock:
    path_key: str
    symbol: str
    path: str
    agent_id: str
    kind: str
    line_start: int
    line_end: int
    source_hash: str
    created_at: float
    last_heartbeat: float
    ttl: int

    @property
    def expires_at(self) -> float:
        return self.last_heartbeat + self.ttl


class LockConflict(AstlockError):
    def __init__(self, blockers: dict[str, Lock]):
        self.blockers = blockers
        super().__init__(
            "; ".join(
                f"{name} is locked by {lock.agent_id} (lock on {lock.symbol})"
                for name, lock in blockers.items()
            )
        )


def covers(outer: str, inner: str) -> bool:
    """True if a lock on `outer` also protects `inner`."""
    return outer == inner or inner.startswith(outer + ".")


def overlaps(a: str, b: str) -> bool:
    return covers(a, b) or covers(b, a)


class LockStore:
    """Group a check with the claim it justifies inside one `transaction()`."""

    def __init__(self, db_path: Path, clock: Callable[[], float] = time.time):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._db = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        for statement in _SCHEMA.split(";"):
            self._db.execute(statement)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self) -> Generator[None]:
        """Take the write lock up front, so nobody can claim between our read and our write."""
        if self._db.in_transaction:
            yield
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def gc(self) -> int:
        """Delete expired locks and return how many went."""
        return self._db.execute(
            "DELETE FROM locks WHERE last_heartbeat + ttl <= ?", (self._clock(),)
        ).rowcount

    def locks(self, file: FileKey | None = None) -> list[Lock]:
        """Live locks, for one file or for all of them."""
        with self.transaction():
            self.gc()
            where, params = ("", ()) if file is None else ("WHERE path_key = ?", (file.key,))
            rows = self._db.execute(
                f"SELECT {_LOCK_COLUMNS} FROM locks {where} ORDER BY path, line_start, symbol",
                params,
            ).fetchall()
        return [Lock(*row) for row in rows]

    def blockers(
        self, file: FileKey, symbols: Iterable[str], agent_id: str | None
    ) -> dict[str, Lock]:
        """Map each symbol to another agent's lock that stops `agent_id` from touching it."""
        others = [lock for lock in self.locks(file) if lock.agent_id != agent_id]
        return {
            name: lock
            for name in symbols
            if (lock := next((o for o in others if overlaps(o.symbol, name)), None))
        }

    def claim(
        self, file: FileKey, targets: Iterable[Target], agent_id: str, ttl: int = DEFAULT_TTL
    ) -> None:
        """Lock every target or none of them. Claiming your own lock again refreshes it."""
        targets = list(targets)
        with self.transaction():
            if blocked := self.blockers(file, [t.symbol for t in targets], agent_id):
                raise LockConflict(blocked)
            now = self._clock()
            self._db.executemany(
                f"INSERT INTO locks ({_LOCK_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT (path_key, symbol) DO UPDATE SET "
                "last_heartbeat = excluded.last_heartbeat, ttl = excluded.ttl",
                [
                    (file.key, t.symbol, file.path, agent_id, t.kind, t.line_start, t.line_end,
                     t.source_hash, now, now, ttl)
                    for t in targets
                ],
            )  # fmt: skip

    def release(self, file: FileKey, symbol: str, agent_id: str) -> bool:
        """Drop the agent's own lock on exactly this symbol and return whether there was one."""
        return bool(
            self._db.execute(
                "DELETE FROM locks WHERE path_key = ? AND symbol = ? AND agent_id = ?",
                (file.key, symbol, agent_id),
            ).rowcount
        )

    def release_all(self, agent_id: str) -> int:
        """Delete every lock the agent holds and return how many went."""
        return self._db.execute("DELETE FROM locks WHERE agent_id = ?", (agent_id,)).rowcount

    def heartbeat(self, agent_id: str) -> int:
        """Refresh the agent's live locks. An expired lock stays expired."""
        with self.transaction():
            self.gc()
            return self._db.execute(
                "UPDATE locks SET last_heartbeat = ? WHERE agent_id = ?", (self._clock(), agent_id)
            ).rowcount

    def parsed_source(self, file: FileKey) -> str | None:
        """The newest version of this file that astlock has seen parse."""
        row = self._db.execute(
            "SELECT source FROM parsed_sources WHERE path_key = ?", (file.key,)
        ).fetchone()
        return row[0] if row else None

    def save_parsed_source(self, file: FileKey, source: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO parsed_sources (path_key, source) VALUES (?, ?)",
            (file.key, source),
        )
