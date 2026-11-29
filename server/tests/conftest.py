"""Shared fixtures: a fresh server.db per test, and a way to fill it."""
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db, purifier
from app.main import app
from app.tx import transaction


@pytest.fixture
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "server.db"
    monkeypatch.setenv("AIRMON_DB_PATH", str(path))
    db.init_db()
    return path


@pytest.fixture
def conn(db_file):
    with db.connect() as c:
        yield c


@pytest.fixture
def client(db_file):
    # Boosts live in module state, so don't let one leak between tests.
    purifier._boost_until.clear()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def add_samples(conn):
    """Insert raw rows the way POST /api/readings stores them.

    `count` rows, `step_s` apart, starting at `start` (an aware UTC datetime).
    pm25 is the row's index unless overridden, so a bucket's average tells you
    exactly which rows went into it. Other columns take a constant, or a
    function of the index.
    """

    def add(start: datetime, count: int, step_s: float = 5.0, **cols) -> None:
        cols.setdefault("pm25", float)
        names = ["id", "captured_at", *cols]
        rows = []
        for i in range(count):
            t = start + timedelta(seconds=i * step_s)
            vals = [v(i) if callable(v) else v for v in cols.values()]
            rows.append((str(uuid.uuid4()), t.isoformat(), *vals))
        with transaction(conn):
            conn.executemany(
                f"INSERT INTO readings ({', '.join(names)}) "
                f"VALUES ({', '.join('?' * len(names))})",
                rows,
            )

    return add
