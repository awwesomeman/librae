"""Read-only database access for the console."""

from __future__ import annotations

import contextlib
import os
import queue
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pandas as pd
import psycopg2
import streamlit as st

from librae.db import _CONNECT_PARAMS, _SILENCE_PARAMS, _params_unset_by

DSN_ENV = "LIBRAE_CONSOLE_DSN"
# Short enough that a refreshed status panel reads new rows, long enough that
# several open tabs share one query instead of each running their own.
CACHE_SECONDS = 10


# A runaway query is cancelled rather than left to load a small host.
STATEMENT_TIMEOUT = "30s"


def _connect(dsn: str) -> psycopg2.extensions.connection:
    # A connection to a server gone silent ends instead of holding its place in ``_places``.
    conn = psycopg2.connect(dsn, **_params_unset_by(dsn, {**_CONNECT_PARAMS, **_SILENCE_PARAMS}))
    try:
        # The role should already be read-only; this makes the session refuse
        # writes too, so a misconfigured DSN still cannot change anything.
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = %s", (STATEMENT_TIMEOUT,))
            # Stored times are UTC, and so are the console's buckets and days; a session zone
            # would move any calendar step or date the server computes.
            cur.execute("SET TIME ZONE 'UTC'")
    except BaseException:
        conn.close()  # nobody holds it, and its place is given to another
        raise
    return conn


# The most connections the console opens, whatever the number of its readers. Two fewer than a
# role limited to five can have, for a second console while one is replaced and a session by hand.
MOST_CONNECTIONS = 3
# How long, in seconds, a read waits for one of them. By then a statement that was running when it
# began to wait has ended, by itself or at ``STATEMENT_TIMEOUT``.
CONNECTION_WAIT = 30


class ConsoleBusy(psycopg2.OperationalError):
    """Every connection stayed in use for as long as a read waits for one."""


@st.cache_resource(show_spinner=False)
def _places(dsn: str) -> queue.LifoQueue[psycopg2.extensions.connection | None]:
    """A place for each connection the console may have: the open one that no query is using, or
    None where there is none. Last in, first out, so that no more are opened than are needed."""
    places = queue.LifoQueue()
    for _ in range(MOST_CONNECTIONS):
        places.put(None)
    return places


def _fetch(conn: psycopg2.extensions.connection, sql: str, params: tuple[Any, ...]) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
        columns = [column.name for column in cur.description]
    return pd.DataFrame(rows, columns=columns)


@st.cache_data(ttl=CACHE_SECONDS, show_spinner=False)
def query(sql: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
    """Run one SELECT and return its rows; results are cached for ``CACHE_SECONDS``.

    It waits its turn where all of ``MOST_CONNECTIONS`` are in use. A thread holds a connection
    only while its one statement runs and never waits for another meanwhile, so none can wait
    for each other.
    """
    dsn = os.environ[DSN_ENV]  # the entry point stops before any page runs without it
    places = _places(dsn)
    try:
        conn = places.get(timeout=CONNECTION_WAIT)
    except queue.Empty:
        raise ConsoleBusy(
            f"all {MOST_CONNECTIONS} database connections of the console stayed in use "
            f"for {CONNECTION_WAIT} s"
        ) from None
    try:
        if conn is not None:
            try:
                return _fetch(conn, sql, params)
            except psycopg2.OperationalError:
                # Only a connection that dropped, as it can while idle, is replaced; a cancelled
                # or failing query on a live connection surfaces as is.
                if not conn.closed:
                    raise
        conn = _connect(dsn)
        return _fetch(conn, sql, params)
    finally:
        places.put(None if conn is None or conn.closed else conn)


_cached = query


def forget_queries() -> None:
    """Have ``query`` read every row anew."""
    _cached.clear()


@st.cache_resource(show_spinner=False)
def _workers() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(2, thread_name_prefix="console-worker")


def at_once(*work: Callable[[], object]) -> list[object]:
    """What reads that do not wait for one another give, done at once.

    A page otherwise waits for a round trip to the database per query. Those past
    ``MOST_CONNECTIONS`` follow as the first ones end.
    """
    with ThreadPoolExecutor(len(work), thread_name_prefix="console-reader") as readers:
        return [done.result() for done in [readers.submit(each) for each in work]]


def read_ahead(*work: Callable[[], object]) -> None:
    """``at_once`` for a page about to draw the parts that need these reads. A part whose read
    failed reads it itself, and says so where it fails again."""
    with contextlib.suppress(psycopg2.Error):
        at_once(*work)


def later[T](work: Callable[[], T]) -> Future[T]:
    """Start a slow measurement away from the page, which answers its reader meanwhile.

    Streamlit runs one script at a time for a reader, and a part of a page that is asked to
    draw again waits for the one that is running. ``work`` must not draw.
    """
    return _workers().submit(work)


SETTLED_SECONDS = 3600


# Bounded, as each set of a page's controls reads rows of its own and they stay for an hour.
@st.cache_data(ttl=SETTLED_SECONDS, max_entries=32, show_spinner=False)
def settled_query(sql: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
    """``query`` for rows that stay as they are once written, such as a closed trade's
    excursions, cached for ``SETTLED_SECONDS`` so a slow read is not repeated each refresh."""
    return query(sql, params)


# Bounded, as one long read can hold megabytes.
@st.cache_data(max_entries=32, show_spinner=False)
def backtest_query(sql: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
    """``query`` for the rows of a backtest, which never change once it has been stored."""
    return query(sql, params)


def clear_query_cache() -> None:
    forget_queries()
    settled_query.clear()
    backtest_query.clear()
