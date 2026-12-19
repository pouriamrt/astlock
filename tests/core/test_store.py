import threading

import pytest

from astlock.core.store import FileKey, LockConflict, LockStore, Target

FILE = FileKey("src/a.py", "src/a.py")


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    store = LockStore(tmp_path / "sub" / "locks.db", clock)
    yield store
    store.close()


def target(name):
    return Target(name, "function", 1, 2, "hash")


def held(store):
    return {(lock.symbol, lock.agent_id) for lock in store.locks()}


def test_lock_records_what_was_claimed(store):
    store.claim(FILE, [Target("f", "function", 3, 9, "abc")], "a", ttl=60)
    (lock,) = store.locks()
    assert (lock.path, lock.symbol, lock.agent_id, lock.kind) == ("src/a.py", "f", "a", "function")
    assert (lock.line_start, lock.line_end, lock.source_hash) == (3, 9, "abc")
    assert (lock.created_at, lock.last_heartbeat, lock.ttl) == (1000, 1000, 60)


def test_same_symbol_is_refused_and_names_the_holder(store):
    store.claim(FILE, [target("f")], "a")
    with pytest.raises(LockConflict, match="f is locked by a"):
        store.claim(FILE, [target("f")], "b")


def test_same_symbol_in_another_file_is_free(store):
    store.claim(FILE, [target("f")], "a")
    store.claim(FileKey("b.py", "b.py"), [target("f")], "b")
    assert len(store.locks()) == 2


def test_reclaim_by_owner_keeps_created_at(store, clock):
    store.claim(FILE, [target("f")], "a")
    clock.now += 50
    store.claim(FILE, [target("f")], "a")
    (lock,) = store.locks()
    assert (lock.created_at, lock.last_heartbeat) == (1000, 1050)


@pytest.mark.parametrize(("first", "second"), [("C", "C.m"), ("C.m", "C"), ("C", "C.D.m")])
def test_class_and_method_locks_conflict_both_ways(store, first, second):
    store.claim(FILE, [target(first)], "a")
    with pytest.raises(LockConflict):
        store.claim(FILE, [target(second)], "b")
    store.claim(FILE, [target(second)], "a")


@pytest.mark.parametrize(("first", "second"), [("C.m", "C.n"), ("C", "Cat"), ("<module>", "f")])
def test_unrelated_names_do_not_conflict(store, first, second):
    store.claim(FILE, [target(first)], "a")
    store.claim(FILE, [target(second)], "b")


def test_claim_is_all_or_nothing(store):
    store.claim(FILE, [target("g")], "a")
    with pytest.raises(LockConflict):
        store.claim(FILE, [target("f"), target("g")], "b")
    assert held(store) == {("g", "a")}


def test_expired_lock_is_free_for_others(store, clock):
    store.claim(FILE, [target("f")], "a", ttl=60)
    clock.now += 59
    assert store.blockers(FILE, ["f"], "b")
    clock.now += 1
    store.claim(FILE, [target("f")], "b")
    assert held(store) == {("f", "b")}


def test_heartbeat_extends_live_locks_but_revives_nothing(store, clock):
    store.claim(FILE, [target("f")], "a", ttl=60)
    clock.now += 50
    assert store.heartbeat("a") == 1
    clock.now += 50
    assert held(store) == {("f", "a")}
    clock.now += 60
    assert store.heartbeat("a") == 0
    assert store.locks() == []


def test_gc_counts_only_expired(store, clock):
    store.claim(FILE, [target("f")], "a", ttl=10)
    store.claim(FILE, [target("g")], "a", ttl=100)
    clock.now += 20
    assert store.gc() == 1


def test_release_only_your_own(store):
    store.claim(FILE, [target("f"), target("g")], "a")
    assert not store.release(FILE, "f", "b")
    assert store.release(FILE, "f", "a")
    assert store.release_all("b") == 0
    assert store.release_all("a") == 1


def test_only_one_of_many_racing_agents_wins(tmp_path):
    db = tmp_path / "locks.db"
    LockStore(db).close()
    barrier = threading.Barrier(8)
    wins = []

    def race(agent):
        store = LockStore(db)
        barrier.wait()
        try:
            # Alternate class and method: the primary key alone would not catch this race.
            store.claim(FILE, [target("C" if int(agent) % 2 else "C.m")], agent)
            wins.append(agent)
        except LockConflict:
            pass
        finally:
            store.close()

    threads = [threading.Thread(target=race, args=(str(n),)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(wins) == 1
