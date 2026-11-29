"""POST /api/readings: the Pi replays anything it isn't sure was stored, so
the server must count a replayed reading id, not store it twice."""
import uuid
from datetime import datetime, timedelta, timezone

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def reading(k, **fields):
    """The agent's wire format: UTC with a Z suffix, millisecond precision."""
    t = T0 + timedelta(seconds=5 * k, milliseconds=123)
    return {
        "id": str(uuid.uuid4()),
        "captured_at": t.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "pm25": float(k),
        **fields,
    }


def post(client, *readings):
    r = client.post("/api/readings", json={"readings": list(readings)})
    assert r.status_code == 200, r.text
    return r.json()


def stored(conn):
    return conn.execute("SELECT id, captured_at, pm25 FROM readings ORDER BY captured_at").fetchall()


def test_replayed_batch_is_counted_not_inserted(client, conn):
    batch = [reading(k) for k in range(3)]
    assert post(client, *batch) == {"inserted": 3, "duplicates": 0, "total": 3}
    # The agent lost the response (timeout, crash before mark_sent) and resends.
    assert post(client, *batch) == {"inserted": 0, "duplicates": 3, "total": 3}
    assert len(stored(conn)) == 3


def test_replay_mixed_with_new_readings(client, conn):
    old = [reading(k) for k in range(2)]
    post(client, *old)
    assert post(client, *old, reading(2)) == {"inserted": 1, "duplicates": 2, "total": 3}
    assert len(stored(conn)) == 3


def test_same_id_twice_in_one_batch(client, conn):
    r = reading(0)
    assert post(client, r, r) == {"inserted": 1, "duplicates": 1, "total": 2}
    assert len(stored(conn)) == 1


def test_first_copy_wins(client, conn):
    r = reading(0)
    post(client, r)
    post(client, {**r, "pm25": 999.0})
    assert stored(conn)[0]["pm25"] == 0.0


def test_stored_timestamp_is_utc_with_offset(client, conn):
    post(client, reading(0))
    # Z on the wire, +00:00 in the db: every stored captured_at has the same
    # suffix, which is what makes string comparison on it safe.
    assert stored(conn)[0]["captured_at"] == "2026-11-20T12:00:00.123000+00:00"


def test_empty_batch_is_rejected(client):
    assert client.post("/api/readings", json={"readings": []}).status_code == 422


def test_naive_captured_at_is_rejected(client, conn):
    r = client.post("/api/readings", json={"readings": [{**reading(0), "captured_at": "2026-11-20T12:00:00"}]})
    assert r.status_code == 422
    assert stored(conn) == []


def test_captured_at_in_another_timezone_is_stored_as_utc(client, conn):
    post(client, {**reading(0), "captured_at": "2026-11-20T07:00:00.123-05:00"})
    assert stored(conn)[0]["captured_at"] == "2026-11-20T12:00:00.123000+00:00"
