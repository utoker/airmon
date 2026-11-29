import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime

from . import purifier, rollup
from .db import connect, init_db
from .schema import (
    AggregatePoint,
    AggregateReadings,
    BoostResult,
    Health,
    IngestResult,
    PurifierBoost,
    PurifierTarget,
    RawPoint,
    RawReadings,
    ReadingBatch,
    ReadingsResponse,
)

# Tier definitions (resolution label, seconds per bucket, source table).
# API picks the finest tier whose point count fits POINT_TARGET_MAX.
_TIER_RAW = ("5s", 5, "readings")
_TIER_MINUTE = ("1m", 60, "readings_minute")
_TIER_HOUR = ("1h", 3600, "readings_hour")
# Prefer more detail; upper bound loose so Recharts stays responsive. Bands
# roughly: 1h->raw (720), 6h->minute (360), 24h->minute (1440), 7d->hour (168).
_POINT_TARGET_MAX = 2000

_TIER_BUCKET_FMT = {"1m": rollup._MINUTE_FMT, "1h": rollup._HOUR_FMT}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="airmon server", lifespan=lifespan)
api = APIRouter(prefix="/api")


@api.get("/health")
def health() -> Health:
    return Health(status="ok")


@api.post("/readings")
def post_readings(batch: ReadingBatch) -> IngestResult:
    inserted = 0
    duplicates = 0
    with connect() as conn:
        for r in batch.readings:
            try:
                conn.execute(
                    """
                    INSERT INTO readings
                        (id, captured_at, pm1, pm25, pm4, pm10,
                         co2_ppm, co2_warming, temp_c, rh_pct)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(r.id),
                        r.captured_at.isoformat(),
                        r.pm1, r.pm25, r.pm4, r.pm10,
                        r.co2_ppm, int(r.co2_warming),
                        r.temp_c, r.rh_pct,
                    ),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                duplicates += 1
    return IngestResult(inserted=inserted, duplicates=duplicates, total=len(batch.readings))


def _pick_tier(range_seconds: float) -> tuple[str, int, str]:
    """Pick the finest tier whose point count fits in POINT_TARGET_MAX."""
    for label, bucket_s, table in (_TIER_RAW, _TIER_MINUTE, _TIER_HOUR):
        if range_seconds / bucket_s <= _POINT_TARGET_MAX:
            return label, bucket_s, table
    return _TIER_HOUR


def _raw_point(row: sqlite3.Row) -> RawPoint:
    return RawPoint(
        captured_at=row["captured_at"],
        pm1=row["pm1"],
        pm25=row["pm25"],
        pm4=row["pm4"],
        pm10=row["pm10"],
        co2_ppm=row["co2_ppm"],
        co2_warming=row["co2_warming"],
        temp_c=row["temp_c"],
        rh_pct=row["rh_pct"],
    )


def _aggregate_point(row: sqlite3.Row) -> AggregatePoint:
    """A minute or hour row, stored or aggregated on the fly. The base field
    is the average so chart code works on any tier; min/max sit alongside
    for callers that want spike detection."""
    return AggregatePoint.model_validate({
        "captured_at": row["bucket_start"],
        "pm1": row["pm1_avg"], "pm1_min": row["pm1_min"], "pm1_max": row["pm1_max"],
        "pm25": row["pm25_avg"], "pm25_min": row["pm25_min"], "pm25_max": row["pm25_max"],
        "pm4": row["pm4_avg"], "pm4_min": row["pm4_min"], "pm4_max": row["pm4_max"],
        "pm10": row["pm10_avg"], "pm10_min": row["pm10_min"], "pm10_max": row["pm10_max"],
        "co2_ppm": row["co2_avg"], "co2_min": row["co2_min"], "co2_max": row["co2_max"],
        "co2_warming": 0,
        "co2_warming_n": row["co2_warming_n"],
        "temp_c": row["temp_avg"], "temp_min": row["temp_min"], "temp_max": row["temp_max"],
        "rh_pct": row["rh_avg"], "rh_min": row["rh_min"], "rh_max": row["rh_max"],
        "n": row["n"],
    })


@api.get("/readings")
def get_readings(
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    resolution: str | None = None,
) -> ReadingsResponse:
    """Return readings for [since, until), automatically downsampling large ranges.

    Tier is chosen so the returned series is ~200-2000 points. Callers can
    override with `resolution=5s|1m|1h`. The chosen tier is echoed in the
    response so the UI can label the chart. `since` and `until` need a UTC
    offset (a naive time is a 422); `until` defaults to now and `since` to an
    hour before `until`, the SPA's shortest range.
    """
    # Stored timestamps are compared as strings, which only works because
    # they're all UTC with a +00:00 suffix, so bring the bounds to UTC too.
    until = datetime.now(timezone.utc) if until is None else until.astimezone(timezone.utc)
    since = until - timedelta(hours=1) if since is None else since.astimezone(timezone.utc)
    if since >= until:
        raise HTTPException(status_code=400, detail="since must be before until")

    range_seconds = (until - since).total_seconds()

    tiers = {"5s": _TIER_RAW, "1m": _TIER_MINUTE, "1h": _TIER_HOUR}
    if resolution is not None:
        if resolution not in tiers:
            raise HTTPException(status_code=400, detail="resolution must be 5s, 1m, or 1h")
        label, bucket_s, table = tiers[resolution]
    else:
        label, bucket_s, table = _pick_tier(range_seconds)
    # The budget holds for an explicit resolution too; without this, one
    # request for weeks of 5s rows could return hundreds of thousands.
    max_range_s = _POINT_TARGET_MAX * bucket_s
    if range_seconds > max_range_s:
        raise HTTPException(
            status_code=400,
            detail=f"{label} resolution allows at most {max_range_s} seconds per request "
                   f"({_POINT_TARGET_MAX} points); shorten the range"
                   + (" or use a coarser resolution" if label != "1h" else ""),
        )

    since_iso, until_iso = since.isoformat(), until.isoformat()
    with connect() as conn:
        if table == "readings":
            # Raw tier: pull directly. No LIMIT needed; tier selection bounds rows.
            rows = conn.execute(
                "SELECT * FROM readings "
                "WHERE captured_at >= ? AND captured_at < ? "
                "ORDER BY captured_at ASC",
                (since_iso, until_iso),
            ).fetchall()
        else:
            # Aggregate tier. `readings_{minute,hour}` is only rebuilt daily by
            # the maintenance job, so anything since the last rollup is missing
            # there. Aggregate raw on the fly for the fresh portion, and only
            # fall back to the pre-rolled table for the portion older than raw
            # retention.
            bucket_fmt = _TIER_BUCKET_FMT[label]
            raw_first = conn.execute(
                "SELECT MIN(captured_at) FROM readings"
            ).fetchone()[0]
            rows: list = []
            if raw_first is None or since_iso >= raw_first:
                rows = rollup.query_aggregated(conn, bucket_fmt, since_iso, until_iso)
            else:
                # Split: pre-rolled for old buckets, on-the-fly for buckets that
                # still have raw rows, at the bucket containing raw_first. Raw
                # is pruned on hour boundaries (maintenance.py), so that bucket
                # still has all of its raw rows and the fresh side doesn't
                # emit a partial bucket.
                split_iso = conn.execute(
                    f"SELECT strftime('{bucket_fmt}', ?)", (raw_first,)
                ).fetchone()[0]
                old_rows = conn.execute(
                    f"SELECT * FROM {table} "
                    f"WHERE bucket_start >= ? AND bucket_start < ? "
                    f"ORDER BY bucket_start ASC",
                    (since_iso, split_iso),
                ).fetchall()
                new_rows = rollup.query_aggregated(conn, bucket_fmt, split_iso, until_iso)
                rows = list(old_rows) + list(new_rows)
    if table == "readings":
        return RawReadings(resolution=label, bucket_seconds=bucket_s, count=len(rows),
                           readings=[_raw_point(r) for r in rows])
    return AggregateReadings(resolution=label, bucket_seconds=bucket_s, count=len(rows),
                             readings=[_aggregate_point(r) for r in rows])


@api.get("/purifier/{name}/target")
def get_purifier_target(name: str) -> PurifierTarget:
    """Fan duty the purifier's ESP32 should run, from recent PM2.5.

    Averages pm25 over the trailing window. No PM2.5 in the window means the
    sensor or agent is down, so return the fixed fallback and say so. A
    running boost can raise the duty (purifier.target).
    """
    if name not in purifier.PURIFIERS:
        raise HTTPException(status_code=404, detail="unknown purifier")
    now = datetime.now(timezone.utc)
    # Lexicographic comparison is safe because every stored captured_at is
    # UTC with the same +00:00 suffix.
    cutoff = (now - timedelta(minutes=purifier.WINDOW_MINUTES)).isoformat()
    with connect() as conn:
        pm25_avg, n = conn.execute(
            "SELECT AVG(pm25), COUNT(pm25) FROM readings WHERE captured_at >= ?",
            (cutoff,),
        ).fetchone()
    boost_until = purifier.boost_until(name, now)
    duty, reason = purifier.target(pm25_avg, boost_until is not None, now)
    return PurifierTarget(
        purifier=name,
        duty_pct=duty,
        pm25_avg=pm25_avg,
        n=n,
        window_minutes=purifier.WINDOW_MINUTES,
        reason=reason,
        boost_until=boost_until.isoformat() if boost_until else None,
        computed_at=now.isoformat(),
    )


@api.post("/purifier/{name}/boost")
def post_purifier_boost(name: str, boost: PurifierBoost) -> BoostResult:
    """Boost the purifier for the next `minutes`, replacing any current boost.

    Home Assistant calls this on a Litter-Robot visit, over loopback only:
    Caddy rejects POST on the public site and on the ESP32s' :8081 listener.
    """
    if name not in purifier.PURIFIERS:
        raise HTTPException(status_code=404, detail="unknown purifier")
    until = purifier.set_boost(name, boost.minutes, datetime.now(timezone.utc))
    return BoostResult(purifier=name, boost_until=until.isoformat() if until else None)


app.include_router(api)


_STATIC_DIR = os.environ.get("AIRMON_STATIC_DIR")
if _STATIC_DIR and os.path.isdir(_STATIC_DIR):
    app.mount("/", StaticFiles(directory=_STATIC_DIR, html=True), name="static")
