"""GET /api/readings: tier selection and stitching stored aggregates onto
fresh ones.

A test that takes `api` runs twice: on the Pi's server (SQLite) and on the
read-only replica (DynamoDB Local), which must answer the same way. A test
that takes `client` is about the raw 5s tier, which only SQLite has; what
the replica does instead is in test_replica.py.
"""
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


def test_last_six_hours_is_per_minute(api, add_samples):
    add_samples(now_utc() - 7 * HOUR, 7 * 720)
    body = get(api, now_utc() - 6 * HOUR)
    assert body["resolution"] == "1m"
    assert body["bucket_seconds"] == 60
    assert 358 <= body["count"] <= 361
    # Full buckets away from the edges of the window.
    middle = body["readings"][1:-1]
    assert all(r["n"] == 12 for r in middle)
    r = middle[0]
    assert r["pm25_min"] <= r["pm25"] <= r["pm25_max"]


def test_last_week_stitches_stored_hours_onto_fresh_ones(api, conn, add_samples):
    now = now_utc()
    # Two days of history that only the hour tier still has, then the last
    # day as raw rows.
    raw_start = rollup.hour_floor(now - 24 * HOUR)
    add_samples(raw_start - 2 * 24 * HOUR, 2 * 24 * 720)
    rollup.backfill_all(conn, raw_start + HOUR)
    assert rollup.prune_raw(conn, raw_start).deleted == 2 * 24 * 720
    add_samples(raw_start, 24 * 720 - 12)  # up to about a minute ago

    body = get(api, now - 7 * 24 * HOUR)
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


# --- Ranges the raw rows don't cover ----------------------------------------------

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def starts(body):
    return [r["captured_at"] for r in body["readings"]]


@pytest.fixture
def ten_hours_two_still_raw(conn, add_samples):
    """Ten hours of history from T0. Raw rows remain for the last two only;
    the first eight are in the minute and hour tiers."""
    add_samples(T0, 10 * 720)
    rollup.backfill_all(conn, T0 + 10 * HOUR)
    assert rollup.prune_raw(conn, T0 + 8 * HOUR).deleted == 8 * 720


def test_until_bounds_a_range_older_than_raw(api, ten_hours_two_still_raw):
    # Before: `until` only bounded the on-the-fly part, so every stored
    # bucket up to the oldest raw row came back, 8 hours of them here.
    body = get(api, T0, until=(T0 + 2 * HOUR).isoformat(), resolution="1h")
    assert starts(body) == [T0.isoformat(), (T0 + HOUR).isoformat()]
    body = get(api, T0 + HOUR, until=(T0 + 2 * HOUR).isoformat(), resolution="1m")
    assert body["count"] == 60
    assert starts(body)[0] == (T0 + HOUR).isoformat()
    assert starts(body)[-1] == (T0 + HOUR + 59 * timedelta(minutes=1)).isoformat()


def test_stored_buckets_are_picked_by_their_start(api, ten_hours_two_still_raw):
    # A stored bucket can't be cut, so a range gets the buckets that start
    # inside it.
    body = get(api, T0 + timedelta(minutes=30),
               until=(T0 + timedelta(hours=2, minutes=30)).isoformat(), resolution="1h")
    assert starts(body) == [(T0 + HOUR).isoformat(), (T0 + 2 * HOUR).isoformat()]


def test_until_inside_the_raw_rows_still_stitches(api, ten_hours_two_still_raw):
    body = get(api, T0 + 6 * HOUR, until=(T0 + 9 * HOUR).isoformat(), resolution="1h")
    assert starts(body) == [(T0 + h * HOUR).isoformat() for h in (6, 7, 8)]
    assert [r["n"] for r in body["readings"]] == [720, 720, 720]


def test_stored_tiers_are_served_when_no_raw_rows_remain(api, conn, add_samples):
    # The agent has been down for longer than raw rows are kept.
    add_samples(T0, 3 * 720)
    rollup.backfill_all(conn, T0 + 3 * HOUR)
    assert rollup.prune_raw(conn, T0 + 3 * HOUR).deleted == 3 * 720
    body = get(api, T0, until=(T0 + 3 * HOUR).isoformat(), resolution="1h")
    assert starts(body) == [(T0 + h * HOUR).isoformat() for h in range(3)]
    assert get(api, T0, until=(T0 + 3 * HOUR).isoformat())["count"] == 180  # 1m


def test_bad_resolution_is_rejected(api):
    r = api.get("/api/readings", params={"since": now_utc().isoformat(), "resolution": "10s"})
    assert r.status_code == 400


# --- Point budget ----------------------------------------------------------------

def budget_request(client, span, resolution):
    params = {"since": (now_utc() - span).isoformat()}
    if resolution:
        params["resolution"] = resolution
    return client.get("/api/readings", params=params)


@pytest.mark.parametrize(
    "span,resolution",
    [
        (timedelta(seconds=60), "5s"),   # Home Assistant's query
        (timedelta(seconds=9_999), "5s"),
    ],
)
def test_raw_requests_within_the_budget(client, span, resolution):
    assert budget_request(client, span, resolution).status_code == 200


@pytest.mark.parametrize(
    "span,resolution",
    [
        (timedelta(hours=33), "1m"),
        (timedelta(days=7), "1h"),
        (timedelta(days=83), None),      # auto: 1992 hourly points
    ],
)
def test_requests_within_the_budget(api, span, resolution):
    assert budget_request(api, span, resolution).status_code == 200


def test_raw_request_over_the_budget_is_rejected(client, add_samples):
    add_samples(now_utc() - timedelta(hours=3), 3 * 720)
    r = budget_request(client, timedelta(days=3), "5s")  # was 51,840 rows
    assert r.status_code == 400
    assert "at most 10000 seconds" in r.json()["detail"]


@pytest.mark.parametrize(
    "span,resolution,limit",
    [
        (timedelta(hours=34), "1m", 120_000),
        (timedelta(days=84), "1h", 7_200_000),
        (timedelta(days=84), None, 7_200_000),
    ],
)
def test_requests_over_the_budget_are_rejected(api, add_samples, span, resolution, limit):
    add_samples(now_utc() - timedelta(hours=3), 3 * 720)
    r = budget_request(api, span, resolution)
    assert r.status_code == 400
    assert f"at most {limit} seconds" in r.json()["detail"]


# --- Timestamps ----------------------------------------------------------------

@pytest.mark.parametrize("param", ["since", "until"])
def test_naive_bounds_are_a_422_not_a_500(api, param):
    r = api.get("/api/readings", params={param: "2026-11-29T10:00:00"})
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


def test_bounds_in_another_timezone_pick_the_same_buckets(api, add_samples):
    add_samples(now_utc() - 3 * HOUR, 3 * 720)
    since = now_utc() - 2 * HOUR
    until = since + HOUR
    eastern = timezone(timedelta(hours=-5))
    utc = get(api, since, until=until.isoformat(), resolution="1m")
    local = get(api, since.astimezone(eastern),
                until=until.astimezone(eastern).isoformat(), resolution="1m")
    assert local == utc
    assert 59 <= utc["count"] <= 61


def test_a_range_shorter_than_a_second_is_empty_not_an_error(api):
    # No whole second, so no bucket can start in it.
    since = T0 + timedelta(seconds=10, milliseconds=200)
    body = get(api, since, until=(since + timedelta(milliseconds=500)).isoformat(), resolution="1m")
    assert body["count"] == 0 and body["readings"] == []


def test_since_must_be_before_until(api):
    t = now_utc()
    r = api.get("/api/readings", params={"since": t.isoformat(), "until": (t - HOUR).isoformat()})
    assert r.status_code == 400


def test_since_defaults_to_an_hour_before_until(client, add_samples):
    add_samples(now_utc() - 2 * HOUR, 2 * 720)
    body = client.get("/api/readings").json()
    assert body["resolution"] == "5s"
    assert 715 <= body["count"] <= 720


# --- Wire format ---------------------------------------------------------------
# Home Assistant and the dashboard parse these; keep them exactly as they are.

RAW_KEYS = ["captured_at", "pm1", "pm25", "pm4", "pm10", "co2_ppm", "co2_warming",
            "temp_c", "rh_pct", "n"]
AGG_KEYS = ["captured_at",
            "pm1", "pm1_min", "pm1_max", "pm25", "pm25_min", "pm25_max",
            "pm4", "pm4_min", "pm4_max", "pm10", "pm10_min", "pm10_max",
            "co2_ppm", "co2_min", "co2_max", "co2_warming", "co2_warming_n",
            "temp_c", "temp_min", "temp_max", "rh_pct", "rh_min", "rh_max", "n"]


def test_raw_point_wire_format(client, add_samples):
    add_samples(now_utc() - 10 * timedelta(minutes=1), 12, co2_ppm=612, co2_warming=1)
    point = get(client, now_utc() - HOUR)["readings"][0]
    assert list(point) == RAW_KEYS
    # Home Assistant's availability template checks `co2_warming is number`.
    assert point["co2_warming"] == 1 and type(point["co2_warming"]) is int
    assert point["co2_ppm"] == 612


def test_aggregate_point_wire_format(api, conn, add_samples):
    # A stored bucket (read back from the REAL columns) and a fresh one must
    # come out the same: co2_min/max as whole ppm either way.
    start = rollup.hour_floor(now_utc() - 3 * HOUR)
    add_samples(start, 3 * 720, co2_ppm=lambda i: 500 + i % 10)
    rollup.backfill_all(conn, start + 3 * HOUR)
    rollup.prune_raw(conn, start + HOUR)
    body = get(api, start, until=(start + 2 * HOUR).isoformat(), resolution="1m")
    assert body["resolution"] == "1m"
    stored, fresh = body["readings"][0], body["readings"][-1]
    for point in (stored, fresh):
        assert list(point) == AGG_KEYS
        assert (point["co2_min"], point["co2_max"]) == (500, 509)
        assert type(point["co2_min"]) is int
        assert point["co2_warming"] == 0


def test_openapi_documents_the_response_models(client):
    spec = client.get("/openapi.json").json()
    readings = spec["paths"]["/api/readings"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert readings["discriminator"]["propertyName"] == "resolution"
    assert {"RawPoint", "AggregatePoint", "PurifierTarget", "IngestResult"} <= set(spec["components"]["schemas"])
