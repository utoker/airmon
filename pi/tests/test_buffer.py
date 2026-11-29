"""buffer.db is the only copy of a reading until the server has it."""
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from buffer import Buffer


def reading(days_ago=0.0, **fields):
    t = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {
        "id": str(uuid.uuid4()),
        "captured_at": t.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "co2_warming": False,
        **fields,
    }


@pytest.fixture
def buf(tmp_path):
    return Buffer(str(tmp_path / "state" / "buffer.db"))


def test_unsent_oldest_first_up_to_limit(buf):
    rs = [reading(days_ago=d) for d in (1, 3, 2)]
    for r in rs:
        buf.append(r)
    got = buf.unsent(2)
    assert [r["id"] for r in got] == [rs[1]["id"], rs[2]["id"]]


def test_round_trip_keeps_fields(buf):
    r = reading(pm1=0.5, pm25=1.25, pm4=2.0, pm10=3.0, co2_ppm=612,
                co2_warming=True, temp_c=21.5, rh_pct=40.0)
    buf.append(r)
    assert buf.unsent(10) == [r]


def test_missing_sensor_fields_are_none(buf):
    r = reading()
    buf.append(r)
    got = buf.unsent(1)[0]
    assert got["pm25"] is None and got["co2_ppm"] is None and got["co2_warming"] is False


def test_mark_sent_removes_from_unsent(buf):
    rs = [reading() for _ in range(3)]
    for r in rs:
        buf.append(r)
    buf.mark_sent([rs[0]["id"], rs[2]["id"]])
    assert [r["id"] for r in buf.unsent(10)] == [rs[1]["id"]]
    assert buf.pending_count() == 1
    assert buf.sent_unsent_counts() == (2, 1)


def test_rows_survive_a_restart(tmp_path):
    path = str(tmp_path / "buffer.db")
    r = reading(pm25=1.0)
    Buffer(path).append(r)
    got = Buffer(path).unsent(10)
    assert [(g["id"], g["captured_at"], g["pm25"]) for g in got] == [
        (r["id"], r["captured_at"], 1.0)
    ]


def test_same_id_is_rejected(buf):
    r = reading()
    buf.append(r)
    with pytest.raises(sqlite3.IntegrityError):
        buf.append(r)


def test_prune_never_touches_unsent_rows(buf):
    old_unsent = reading(days_ago=30)
    old_sent = reading(days_ago=30)
    new_sent = reading(days_ago=1)
    for r in (old_unsent, old_sent, new_sent):
        buf.append(r)
    buf.mark_sent([old_sent["id"], new_sent["id"]])

    assert buf.prune_sent(older_than_days=7) == (1, 2)
    assert [r["id"] for r in buf.unsent(10)] == [old_unsent["id"]]
    assert buf.sent_unsent_counts() == (1, 1)
