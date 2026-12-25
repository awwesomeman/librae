"""Read-only database access for the console."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pandas as pd
import psycopg2
import streamlit as st

DSN_ENV = "LIBRAE_CONSOLE_DSN"
# Short enough that a refreshed status panel reads new rows, long enough that
# several open tabs share one query instead of each running their own.
CACHE_SECONDS = 10


# A runaway query is cancelled rather than left to load a small host.
STATEMENT_TIMEOUT = "30s"


def _connect(dsn: str) -> psycopg2.extensions.connection:
    conn = psycopg2.connect(dsn)
    # The role should already be read-only; this makes the session refuse
    # writes too, so a misconfigured DSN still cannot change anything.
    conn.set_session(readonly=True, autocommit=True)
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = %s", (STATEMENT_TIMEOUT,))
        # Stored times are UTC, and so are the console's buckets and days; a session zone
        # would move any calendar step or date the server computes.
        cur.execute("SET TIME ZONE 'UTC'")
    return conn


# How many open connections wait for the next query. A connection runs one query at a time, so
# reads made at once each take their own.
IDLE_CONNECTIONS = 4


@st.cache_resource(show_spinner=False)
def _idle(dsn: str) -> list[psycopg2.extensions.connection]:
    """The open connections no query is using; adding and taking one are atomic."""
    return []


def _fetch(conn: psycopg2.extensions.connection, sql: str, params: tuple[Any, ...]) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
        columns = [column.name for column in cur.description]
    return pd.DataFrame(rows, columns=columns)


@st.cache_data(ttl=CACHE_SECONDS, show_spinner=False)
def query(sql: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
    """Run one SELECT and return its rows; results are cached for ``CACHE_SECONDS``."""
    dsn = os.environ[DSN_ENV]  # the entry point stops before any page runs without it
    idle = _idle(dsn)
    while True:
        try:
            conn, waited = idle.pop(), True
        except IndexError:
            conn, waited = _connect(dsn), False
        try:
            return _fetch(conn, sql, params)
        except psycopg2.OperationalError:
            # Only a connection that dropped while idle is replaced; a cancelled or failing
            # query on a live connection surfaces as is.
            if not (waited and conn.closed):
                raise
        finally:
            if not conn.closed:
                if len(idle) < IDLE_CONNECTIONS:
                    idle.append(conn)
                else:
                    conn.close()


_cached = query


def forget_queries() -> None:
    """Have ``query`` read every row anew."""
    _cached.clear()


@st.cache_resource(show_spinner=False)
def _workers() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(2, thread_name_prefix="console-worker")


def at_once(*work: Callable[[], object]) -> list[object]:
    """What reads that do not wait for one another give, done at once.

    A page otherwise waits for a round trip to the database per query.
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
