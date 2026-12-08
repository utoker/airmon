"""The read-only replica: the same API over DynamoDB (DynamoDB Local here,
never AWS). test_readings_api.py holds the tests both stores share; this
file holds what is particular to the replica, and the check that the two
stores return identical JSON for the same buckets."""
import os
import random
import struct
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import dynamo, main, rollup
from app.schema import AggregatePoint
from app.store import HOUR as HOUR_TIER
from app.store import MINUTE, SqliteStore

HOUR = timedelta(hours=1)
MIN = timedelta(minutes=1)
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def float32(x: float) -> float:
    """x as the SPS30 reports it: a 32-bit float, widened by the driver.
    Stored in full, these run to 17 significant digits."""
    return struct.unpack(">f", struct.pack(">f", x))[0]


def gy21_temp(raw: int) -> float:
    return -46.85 + 175.72 * raw / 65536.0  # pi/drivers/gy21.py


def gy21_rh(raw: int) -> float:
    return -6.0 + 125.0 * raw / 65536.0


def sensor_like_columns(seed: int) -> dict:
    """add_samples columns with the digits real readings have."""
    rng = random.Random(seed)
    pm = [float32(rng.uniform(0.3, 9.0)) for _ in range(997)]
    codes = [rng.randrange(24_000, 27_000, 4) for _ in range(991)]
    return {
        "pm1": lambda i: float32(pm[i % 997] * 0.86),
        "pm25": lambda i: pm[i % 997],
        "pm4": lambda i: float32(pm[i % 997] * 1.06),
        "pm10": lambda i: float32(pm[i % 997] * 1.11),
        "co2_ppm": lambda i: 420 + (i * 7919) % 900,
        "temp_c": lambda i: gy21_temp(codes[i % 991]),
        "rh_pct": lambda i: gy21_rh(codes[(i * 3) % 991] + 4000),
    }


# --- Both stores, same answer -----------------------------------------------------

@pytest.fixture
def six_hours(conn, add_samples):
    """Six hours from T0 with the awkward cases in: sensors that drop out
    for single readings and for a whole hour, and a CO2 warm-up. Raw rows
    remain for the last two hours; the first four are stored buckets only."""
    cols = sensor_like_columns(seed=1)
    pm25, co2, temp, rh = cols["pm25"], cols["co2_ppm"], cols["temp_c"], cols["rh_pct"]
    in_hour_2 = lambda i: 2 * 720 <= i < 3 * 720  # noqa: E731
    cols.update(
        pm25=lambda i: None if i % 97 == 0 else pm25(i),
        co2_ppm=lambda i: None if i % 53 == 0 else co2(i),
        # The MH-Z19B restarts at the start of hour 3 and warms up for 36
        # readings, which is that hour's first three minutes.
        co2_warming=lambda i: 1 if 3 * 720 <= i < 3 * 720 + 36 else 0,
        # The GY-21 is unplugged for hour 2.
        temp_c=lambda i: None if in_hour_2(i) else temp(i),
        rh_pct=lambda i: None if in_hour_2(i) else rh(i),
    )
    add_samples(T0, 6 * 720, **cols)
    rollup.backfill_all(conn, T0 + 6 * HOUR)
    assert rollup.prune_raw(conn, T0 + 4 * HOUR).deleted == 4 * 720


@pytest.mark.parametrize(
    "start_h,end_h,resolution,count",
    [
        (0, 6, "1m", 360),   # stored buckets, then ones aggregated on the fly
        (0, 6, "1h", 6),
        (0, 6, None, 360),   # the tier the server picks
        (1, 3, "1m", 120),   # stored only, with the hour that has no temp/RH
        (3, 4, "1m", 60),    # the CO2 warm-up
        (4, 6, "1m", 120),   # SQLite aggregates these from raw rows
        (2, 5, "1h", 3),
    ],
)
def test_both_stores_return_the_same_json(client, replica, six_hours,
                                          start_h, end_h, resolution, count):
    # Whole buckets, so the two can be compared exactly. (On a range that
    # cuts a bucket, SQLite aggregates the raw rows inside the range, and
    # the replica has only whole buckets: see the test after this one.)
    params = {"since": (T0 + start_h * HOUR).isoformat(),
              "until": (T0 + end_h * HOUR).isoformat()}
    if resolution:
        params["resolution"] = resolution
    from_sqlite = client.get("/api/readings", params=params)
    from_dynamodb = replica.get("/api/readings", params=params)
    assert from_sqlite.status_code == from_dynamodb.status_code == 200
    assert from_sqlite.json()["count"] == count
    # Same buckets, same keys in the same order, and every float identical.
    assert from_dynamodb.text == from_sqlite.text


def test_the_awkward_buckets_are_really_in_that_comparison(client, six_hours):
    """Guard for the test above: its data must hold the cases it claims."""
    body = client.get("/api/readings", params={
        "since": T0.isoformat(), "until": (T0 + 6 * HOUR).isoformat(), "resolution": "1m"}).json()
    rows = body["readings"]
    # A sensor missing for whole buckets while the others report.
    assert sum(r["temp_c"] is None and r["pm25"] is not None for r in rows) == 60
    # A minute that is all warm-up has no CO2 at all.
    assert sum(r["co2_ppm"] is None and r["co2_warming_n"] == 12 for r in rows) == 3
    # Floats with all their digits.
    assert any(len(repr(r["pm25"]).replace(".", "")) >= 17 for r in rows if r["pm25"])


def test_a_range_that_cuts_a_bucket_gets_the_buckets_that_start_in_it(replica, six_hours):
    r = replica.get("/api/readings", params={
        "since": (T0 + timedelta(minutes=10, seconds=30)).isoformat(),
        "until": (T0 + timedelta(minutes=13, milliseconds=1)).isoformat(),
        "resolution": "1m",
    })
    starts = [p["captured_at"] for p in r.json()["readings"]]
    # 00:10 started before the range. 00:13:00 is inside it by a millisecond.
    assert starts == [(T0 + m * MIN).isoformat() for m in (11, 12, 13)]
    # Whole buckets, not the part of each that falls in the range.
    assert [p["n"] for p in r.json()["readings"]] == [12, 12, 12]


# --- What the replica doesn't have --------------------------------------------------

def test_no_raw_tier_so_the_last_hour_is_per_minute(replica, add_samples):
    now = datetime.now(timezone.utc)
    add_samples(now - 2 * HOUR, 2 * 720)
    body = replica.get("/api/readings").json()  # the dashboard's default range
    assert body["resolution"] == "1m"
    assert body["bucket_seconds"] == 60
    assert 59 <= body["count"] <= 60


def test_asking_for_the_raw_tier_is_a_400(replica):
    r = replica.get("/api/readings", params={"resolution": "5s"})
    assert r.status_code == 400
    assert r.json()["detail"] == "resolution must be 1m or 1h"


def test_only_the_read_routes_exist(replica):
    assert replica.get("/api/health").json() == {"status": "ok"}
    reading = {"id": "6a3c5d9e-1c1f-4b7a-9d0e-2f6b8a4c1e77",
               "captured_at": "2026-11-20T12:00:00Z", "pm25": 1.0}
    assert replica.post("/api/readings", json={"readings": [reading]}).status_code == 405
    assert replica.get("/api/purifier/a/target").status_code == 404
    assert replica.post("/api/purifier/b/boost", json={"minutes": 5}).status_code == 404
    paths = replica.get("/openapi.json").json()["paths"]
    assert {path: sorted(methods) for path, methods in paths.items()} == {
        "/api/health": ["get"], "/api/readings": ["get"]}


def test_the_replica_says_it_is_one(replica, client):
    # The dashboard's notice depends on this header (web/src/api.ts).
    for path in ("/api/readings", "/api/health"):
        assert replica.get(path).headers["x-airmon-source"] == "replica"
        assert "x-airmon-source" not in client.get(path).headers
    # Errors too, so nothing a replica sends can be taken for the Pi's.
    assert replica.get("/api/readings", params={"resolution": "5s"}).headers[
        "x-airmon-source"] == "replica"
    assert replica.get("/no-such-page").headers["x-airmon-source"] == "replica"


def test_the_header_is_on_the_dashboard_too(tmp_path, monkeypatch):
    # Runs without DynamoDB: any store makes the server a replica.
    class Empty:
        tiers = (MINUTE, HOUR_TIER)

        def read(self, tier, since, until):
            return []

    (tmp_path / "index.html").write_text("<div id=root></div>")
    monkeypatch.setenv("AIRMON_STATIC_DIR", str(tmp_path))
    with TestClient(main.create_app(Empty())) as c:
        for path in ("/", "/api/readings", "/api/health"):
            r = c.get(path)
            assert r.status_code == 200
            assert r.headers["x-airmon-source"] == "replica"
        assert c.get("/api/readings").json()["count"] == 0


def test_the_replica_never_opens_sqlite(dynamodb, table, tmp_path, monkeypatch):
    # Where the replica runs there is no server.db and nowhere to create
    # one. Point SQLite at a path that can't be opened: starting up and
    # serving must not try.
    path = tmp_path / "nowhere" / "server.db"
    monkeypatch.setenv("AIRMON_DB_PATH", str(path))
    with TestClient(main.create_app(dynamo.DynamoStore(table, dynamodb))) as c:
        assert c.get("/api/health").status_code == 200
        assert c.get("/api/readings").status_code == 200
    assert not path.parent.exists()


# --- The table ----------------------------------------------------------------------

def point(start: datetime, **fields) -> AggregatePoint:
    """A bucket with every value set, then overridden by `fields`."""
    base = {"captured_at": start.isoformat(), "n": 12, "co2_warming_n": 0}
    for name in AggregatePoint.model_fields:
        if name not in base and name != "co2_warming":
            base[name] = 500 if name in ("co2_min", "co2_max") else 1.5
    return AggregatePoint(**{**base, **fields})


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"co2_warming_n": 12, "co2_ppm": None, "co2_min": None, "co2_max": None},
        {"temp_c": None, "temp_min": None, "temp_max": None,
         "rh_pct": None, "rh_min": None, "rh_max": None},
        # Not something the rollup writes, but nothing may be lost if it did.
        {"pm25": None, "pm25_min": 0.25, "pm25_max": 0.75},
        {"pm1": 0.1 + 0.2, "pm4": float32(3.3), "pm10": 2 / 3,
         "temp_c": -0.5, "temp_min": -12.25, "rh_pct": 1e-7, "rh_max": 1.5e16},
        {name: None for name in AggregatePoint.model_fields
         if name not in ("captured_at", "n", "co2_warming", "co2_warming_n")},
    ],
)
def test_a_bucket_survives_the_trip_through_dynamodb(dynamodb, table, put_items, fields):
    before = point(T0 + 7 * MIN, **fields)
    put_items([dynamo.to_item(MINUTE, before)])
    [after] = dynamo.DynamoStore(table, dynamodb).read(MINUTE, T0, T0 + HOUR)
    assert after == before
    assert after.model_dump_json() == before.model_dump_json()


def test_numbers_are_written_in_full_without_an_exponent():
    assert dynamo._number(0.1 + 0.2) == "0.30000000000000004"
    assert dynamo._number(1e-7) == "0.0000001"
    assert dynamo._number(1.5e16) == "15000000000000000"
    assert dynamo._number(500) == "500"
    for x in (float32(1.2345678), 2 / 3, 22.30712890625, 1e-7, 123456789.125):
        assert float(dynamo._number(x)) == x


def test_a_sensor_with_no_value_takes_no_space():
    item = dynamo.to_item(MINUTE, point(T0, temp_c=None, temp_min=None, temp_max=None))
    assert "temp" not in item and "warm" not in item
    assert sorted(item) == ["co2", "n", "pm1", "pm10", "pm25", "pm4", "rh", "t", "tier"]
    assert item["tier"] == {"S": "1m"}
    assert item["t"] == {"N": str(int(T0.timestamp()))}


def test_tiers_do_not_mix(dynamodb, table, put_items):
    put_items([dynamo.to_item(MINUTE, point(T0, n=12)),
               dynamo.to_item(HOUR_TIER, point(T0, n=720))])
    store = dynamo.DynamoStore(table, dynamodb)
    assert [p.n for p in store.read(MINUTE, T0, T0 + HOUR)] == [12]
    assert [p.n for p in store.read(HOUR_TIER, T0, T0 + HOUR)] == [720]


def test_attributes_the_reader_does_not_know_are_ignored(dynamodb, table, put_items):
    # Phase 3 puts an expiry time on minute items.
    item = dynamo.to_item(MINUTE, point(T0))
    put_items([{**item, "ttl": {"N": "1800000000"}}])
    assert dynamo.DynamoStore(table, dynamodb).read(MINUTE, T0, T0 + HOUR) == [point(T0)]


def test_a_read_follows_dynamodb_past_its_1_mb_page(dynamodb_client, table, put_items):
    # Real buckets never fill a page (2000 of them are about 0.6 MB), so
    # pad these: 300 items of 8 KB make at least three pages.
    put_items([{**dynamo.to_item(MINUTE, point(T0 + m * MIN, n=m + 1)), "pad": {"S": "x" * 8000}}
               for m in range(300)])
    client = dynamodb_client()
    pages = []
    client.meta.events.register("after-call.dynamodb.Query",
                                lambda parsed, **_: pages.append(parsed["Count"]))
    points = dynamo.DynamoStore(table, client).read(MINUTE, T0, T0 + 300 * MIN)
    assert len(pages) >= 3 and sum(pages) == 300
    assert [p.n for p in points] == list(range(1, 301))  # all of them, oldest first


# --- What a read costs --------------------------------------------------------------

def test_a_day_of_minutes_is_one_page_and_about_48_read_units(
        dynamodb_client, table, put_items, add_samples):
    """The dashboard's 24-hour view: 1,440 minute buckets in one Query.

    DynamoDB charges a Query by the bytes it reads, 4 KB to the unit, half
    of that for the eventually consistent read the store uses. The table's
    free allowance is 25 units a second. docs/cloud-replica.md has the
    measurement and what it means; this pins it, so a change to the item
    format shows its cost here. The number is DynamoDB Local's count, not
    a bill from AWS.
    """
    day_start = T0 + 5 * 24 * HOUR
    add_samples(day_start, 1440 * 12, **sensor_like_columns(seed=2))
    points = SqliteStore().read(MINUTE, day_start, day_start + 24 * HOUR)
    assert len(points) == 1440
    # Phase 3 gives minute items an expiry time; count its bytes too.
    expiry = {"N": str(int((day_start + timedelta(days=91)).timestamp()))}
    put_items([{**dynamo.to_item(MINUTE, p), "ttl": expiry} for p in points])

    client = dynamodb_client()
    client.meta.events.register(
        "provide-client-params.dynamodb.Query",
        lambda params, **_: params.update(ReturnConsumedCapacity="TOTAL"))
    queries = []
    client.meta.events.register("after-call.dynamodb.Query",
                                lambda parsed, **_: queries.append(parsed))
    read = dynamo.DynamoStore(table, client).read(MINUTE, day_start, day_start + 24 * HOUR)

    assert read == points
    assert len(queries) == 1
    units = queries[0]["ConsumedCapacity"]["CapacityUnits"]
    assert units == pytest.approx(48, abs=3)


# --- Choosing the store -------------------------------------------------------------

def test_the_store_is_sqlite_unless_told(monkeypatch):
    monkeypatch.delenv("AIRMON_STORE", raising=False)
    assert main._replica_store() is None
    monkeypatch.setenv("AIRMON_STORE", "sqlite")
    assert main._replica_store() is None


def test_an_unknown_store_stops_the_server(monkeypatch):
    monkeypatch.setenv("AIRMON_STORE", "dynamo")
    with pytest.raises(RuntimeError, match="sqlite or dynamodb"):
        main._replica_store()


def test_dynamodb_needs_a_table_name(monkeypatch):
    monkeypatch.setenv("AIRMON_STORE", "dynamodb")
    monkeypatch.delenv("AIRMON_DYNAMODB_TABLE", raising=False)
    with pytest.raises(RuntimeError, match="AIRMON_DYNAMODB_TABLE"):
        main._replica_store()


def test_the_replica_is_configured_from_the_environment(monkeypatch, dynamodb_endpoint,
                                                        table, put_items):
    put_items([dynamo.to_item(HOUR_TIER, point(T0, n=720))])
    monkeypatch.setenv("AIRMON_STORE", "dynamodb")
    monkeypatch.setenv("AIRMON_DYNAMODB_TABLE", table)
    monkeypatch.setenv("AIRMON_DYNAMODB_ENDPOINT", dynamodb_endpoint)
    with TestClient(main.create_app(main._replica_store())) as c:
        body = c.get("/api/readings", params={
            "since": T0.isoformat(), "until": (T0 + HOUR).isoformat(), "resolution": "1h"}).json()
    assert [(r["captured_at"], r["n"]) for r in body["readings"]] == [(T0.isoformat(), 720)]


def test_the_pi_server_runs_without_boto3(tmp_path):
    """The Pi's deploy copies the code and restarts the server; it installs
    nothing. boto3 is not on the Pi, so the SQLite server must never import
    it, or the replica's module."""
    code = textwrap.dedent("""
        import sys
        sys.modules["boto3"] = sys.modules["botocore"] = None  # importing either now fails
        from fastapi.testclient import TestClient
        from app.main import app
        with TestClient(app) as c:
            assert c.get("/api/health").json() == {"status": "ok"}
            assert c.get("/api/readings").status_code == 200
            assert c.get("/api/readings", params={"resolution": "1m"}).status_code == 200
        assert "app.dynamo" not in sys.modules
    """)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIRMON_")}
    env["AIRMON_DB_PATH"] = str(tmp_path / "server.db")
    server_dir = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, "-W", "ignore", "-c", code], cwd=server_dir,
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
