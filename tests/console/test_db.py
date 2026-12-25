"""The console's own limit on its connections, against a role that may hold five."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pandas as pd
import psycopg2
import pytest
from librae.console import db
from psycopg2.errors import QueryCanceled

ROLE_LIMIT = 5
# Far longer than any read here takes: a test that waits for it has found a deadlock.
HANGS = 20


class _Connection:
    closed = False


class _Server:
    """Refuses a connection past the role's limit, as PostgreSQL does."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.connections: list[_Connection] = []
        self.most = self.opened = 0
        self.down = False
        self.running = threading.Semaphore(0)
        self.release = threading.Event()

    def connect(self, dsn: str) -> _Connection:
        with self.lock:
            live = [each for each in self.connections if not each.closed]
            if self.down:
                raise psycopg2.OperationalError("connection refused")
            if len(live) >= ROLE_LIMIT:
                raise psycopg2.OperationalError('too many connections for role "reader"')
            self.connections = [*live, _Connection()]
            self.opened += 1
            self.most = max(self.most, len(self.connections))
            return self.connections[-1]

    def fetch(self, conn: _Connection, sql: str, params: tuple) -> pd.DataFrame:
        if conn.closed:
            raise psycopg2.InterfaceError("connection already closed")
        if sql == "slow":
            raise QueryCanceled("canceling statement due to statement timeout")
        if sql == "drops":
            conn.closed = True
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        if sql == "holds":
            self.running.release()
            assert self.release.wait(HANGS)
        else:
            time.sleep(0.02)
        return pd.DataFrame({"read": [params]})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[_Server]:
    server = _Server()
    monkeypatch.setenv(db.DSN_ENV, f"dbname={request.node.name}")  # connections of its own
    monkeypatch.setattr(db, "_connect", server.connect)
    monkeypatch.setattr(db, "_fetch", server.fetch)
    db.query.clear()
    yield server
    server.release.set()
    db.query.clear()


def _together(*work: Callable[[], object]) -> list[object]:
    readers = ThreadPoolExecutor(len(work))
    try:
        return [done.result(timeout=HANGS) for done in [readers.submit(each) for each in work]]
    finally:
        readers.shutdown(wait=False, cancel_futures=True)


def test_more_reads_than_the_role_has_connections_wait_their_turn(server) -> None:
    read = _together(*(lambda n=n: db.query("quick", (n,)) for n in range(8)))
    assert [frame["read"].iloc[0] for frame in read] == [(n,) for n in range(8)]
    assert server.most <= db.MOST_CONNECTIONS < ROLE_LIMIT


def test_readers_and_measurements_that_each_read_at_once_do_not_hang(server) -> None:
    def at_once(of: str) -> list[object]:
        return db.at_once(*(lambda n=n: db.backtest_query("quick", (of, n)) for n in range(4)))

    measured = [db.later(lambda n=n: at_once(f"measurement {n}")) for n in range(4)]
    pages = _together(*(lambda n=n: at_once(f"reader {n % 3}") for n in range(6)))
    assert all(len(each) == 4 for each in pages)
    assert all(len(each.result(timeout=HANGS)) == 4 for each in measured)
    assert server.most <= db.MOST_CONNECTIONS


def test_a_read_that_fails_gives_its_connection_back(server) -> None:
    for n in range(ROLE_LIMIT + 1):
        with pytest.raises(QueryCanceled):
            db.query("slow", (n,))
    assert server.opened == 1  # a cancelled statement leaves its connection usable
    for n in range(ROLE_LIMIT + 1):
        with pytest.raises(psycopg2.OperationalError):
            db.query("drops", (n,))
    server.down = True
    for n in range(ROLE_LIMIT + 1):
        with pytest.raises(psycopg2.OperationalError, match="refused"):
            db.query("quick", (n,))
    server.down = False
    assert len(_together(*(lambda n=n: db.query("quick", (n,)) for n in range(8)))) == 8


def test_a_read_says_so_where_no_connection_comes_free(server, monkeypatch) -> None:
    monkeypatch.setattr(db, "CONNECTION_WAIT", 0.05)
    with ThreadPoolExecutor(ROLE_LIMIT) as readers:
        held = [readers.submit(db.query, "holds", (n,)) for n in range(db.MOST_CONNECTIONS)]
        assert all(server.running.acquire(timeout=HANGS) for _ in held)
        with pytest.raises(psycopg2.OperationalError, match="stayed in use"):
            db.query("quick")
        server.release.set()
        assert all(len(each.result(timeout=HANGS)) == 1 for each in held)
    assert len(db.query("quick")) == 1


@pytest.mark.parametrize("failure", [psycopg2.OperationalError, KeyboardInterrupt])
@pytest.mark.parametrize("step", ["set_session", "cursor"])
def test_a_connection_that_cannot_be_set_up_is_closed(step, failure, monkeypatch) -> None:
    conn = MagicMock()
    getattr(conn, step).side_effect = failure
    monkeypatch.setattr(psycopg2, "connect", lambda dsn, **params: conn)
    with pytest.raises(failure):
        db._connect("dbname=fake")
    conn.close.assert_called_once_with()
