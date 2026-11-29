"""Explicit transactions for connections opened in autocommit mode.

db.connect() opens connections with isolation_level=None, so every statement
commits on its own unless it runs inside BEGIN ... COMMIT.
"""
import sqlite3
from contextlib import contextmanager


@contextmanager
def transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK if the block raises.

    IMMEDIATE takes the write lock up front, so a check-then-write inside the
    block can't be invalidated by another writer partway through. Other
    writers wait (busy_timeout) until the block finishes.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
