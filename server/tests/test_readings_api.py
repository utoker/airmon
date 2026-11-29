"""GET /api/readings: tier selection and stitching stored aggregates onto
fresh ones."""
from datetime import datetime, timedelta, timezone

import pytest

from app import main, rollup

HOUR = timedelta(hours=1)


@pytest.mark.parametrize(
    "seconds,label",
    [
        (3600, "5s"),          # 1h -> 720 raw points
        (10_000, "5s"),        # exactly 2000 x 5 s
        (10_001, "1m"),
        (6 * 3600, "1m"),      # 360
        (24 * 3600, "1m"),     # 1440
        (120_000, "1m"),       # exactly 2000 x 60 s
        (120_001, "1h"),
        (7 * 24 * 3600, "1h"),  # 168
    ],
)
def test_pick_tier(seconds, label):
    assert main._pick_tier(seconds)[0] == label


def now_utc():
    return datetime.now(timezone.utc)


def get(client, since, **params):
    r = client.get("/api/readings", params={"since": since.isoformat(), **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_last_hour_is_raw(client, add_samples):
    start = now_utc() - 2 * HOUR
    add_samples(start, 2 * 720)
    body = get(client, now_utc() - HOUR)
    assert body["resolution"] == "5s"
    assert body["bucket_seconds"] == 5
    assert 715 <= body["count"] <= 720
    assert body["count"] == len(body["readings"])
    first = body["readings"][0]
    assert first["n"] == 1
    assert "pm25_min" not in first
    times = [r["captured_at"] for r in body["readings"]]
    assert times == sorted(times)


def test_last_six_hours_is_per_minute(client, add_samples):
    add_samples(now_utc() - 7 * HOUR, 7 * 720)
    body = get(client, now_utc() - 6 * HOUR)
    assert body["resolution"] == "1m"
    assert body["bucket_seconds"] == 60
    assert 358 <= body["count"] <= 361
    # Full buckets away from the edges of the window.
    middle = body["readings"][1:-1]
    assert all(r["n"] == 12 for r in middle)
    r = middle[0]
    assert r["pm25_min"] <= r["pm25"] <= r["pm25_max"]


def test_last_week_stitches_stored_hours_onto_fresh_ones(client, conn, add_samples):
    now = now_utc()
    # Two days of history that only the hour tier still has, then the last
    # day as raw rows.
    raw_start = rollup.hour_floor(now - 24 * HOUR)
    add_samples(raw_start - 2 * 24 * HOUR, 2 * 24 * 720)
    rollup.backfill_all(conn, raw_start + HOUR)
    assert rollup.prune_raw(conn, raw_start).deleted == 2 * 24 * 720
    add_samples(raw_start, 24 * 720 - 12)  # up to about a minute ago

    body = get(client, now - 7 * 24 * HOUR)
    assert body["resolution"] == "1h"
    rows = body["readings"]
    stored = [r for r in rows if r["captured_at"] < raw_start.isoformat()]
    fresh = [r for r in rows if r["captured_at"] >= raw_start.isoformat()]
    assert len(stored) == 2 * 24
    assert all(r["n"] == 720 for r in stored)
    # The fresh side is aggregated on the fly, including the hour in progress.
    assert 24 <= len(fresh) <= 25
    assert fresh[0]["captured_at"] == raw_start.isoformat()
    assert fresh[0]["n"] == 720


def test_bad_resolution_is_rejected(client):
    r = client.get("/api/readings", params={"since": now_utc().isoformat(), "resolution": "10s"})
    assert r.status_code == 400
