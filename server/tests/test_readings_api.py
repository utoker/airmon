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


# --- Point budget ----------------------------------------------------------------

@pytest.mark.parametrize(
    "span,resolution",
    [
        (timedelta(seconds=60), "5s"),   # Home Assistant's query
        (timedelta(seconds=9_999), "5s"),
        (timedelta(hours=33), "1m"),
        (timedelta(days=7), "1h"),
        (timedelta(days=83), None),      # auto: 1992 hourly points
    ],
)
def test_requests_within_the_budget(client, span, resolution):
    params = {"since": (now_utc() - span).isoformat()}
    if resolution:
        params["resolution"] = resolution
    assert client.get("/api/readings", params=params).status_code == 200


@pytest.mark.parametrize(
    "span,resolution,limit",
    [
        (timedelta(days=3), "5s", 10_000),  # was 51,840 rows
        (timedelta(hours=34), "1m", 120_000),
        (timedelta(days=84), "1h", 7_200_000),
        (timedelta(days=84), None, 7_200_000),
    ],
)
def test_requests_over_the_budget_are_rejected(client, add_samples, span, resolution, limit):
    add_samples(now_utc() - timedelta(hours=3), 3 * 720)
    params = {"since": (now_utc() - span).isoformat()}
    if resolution:
        params["resolution"] = resolution
    r = client.get("/api/readings", params=params)
    assert r.status_code == 400
    assert f"at most {limit} seconds" in r.json()["detail"]


# --- Timestamps ----------------------------------------------------------------

@pytest.mark.parametrize("param", ["since", "until"])
def test_naive_bounds_are_a_422_not_a_500(client, param):
    r = client.get("/api/readings", params={param: "2026-11-29T10:00:00"})
    assert r.status_code == 422
    assert "timezone" in r.text


def test_bounds_in_another_timezone_mean_the_same_instant(client, add_samples):
    add_samples(now_utc() - 2 * HOUR, 2 * 720)
    since = now_utc() - HOUR
    eastern = since.astimezone(timezone(timedelta(hours=-5)))
    utc_count = get(client, since)["count"]
    # Before: "...-05:00" compared as a string against "...+00:00" rows
    # returned the whole two hours.
    assert get(client, eastern)["count"] == pytest.approx(utc_count, abs=2)
    assert 715 <= utc_count <= 720


def test_since_must_be_before_until(client):
    t = now_utc()
    r = client.get("/api/readings", params={"since": t.isoformat(), "until": (t - HOUR).isoformat()})
    assert r.status_code == 400


def test_since_defaults_to_an_hour_before_until(client, add_samples):
    add_samples(now_utc() - 2 * HOUR, 2 * 720)
    body = client.get("/api/readings").json()
    assert body["resolution"] == "5s"
    assert 715 <= body["count"] <= 720
