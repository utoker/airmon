import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime

from . import purifier
from .db import connect, init_db, insert_readings
from .schema import (
    AggregateReadings,
    BoostResult,
    Health,
    IngestResult,
    PurifierBoost,
    PurifierTarget,
    RawReadings,
    ReadingBatch,
    ReadingsResponse,
)
from .store import RAW, ReadingStore, SqliteStore, Tier

# The API picks the finest tier whose point count fits POINT_TARGET_MAX.
# Prefer more detail; upper bound loose so Recharts stays responsive. Bands
# roughly: 1h->raw (720), 6h->minute (360), 24h->minute (1440), 7d->hour (168).
_POINT_TARGET_MAX = 2000

# `api` routes are served everywhere. `pi_api` routes need the Pi's own
# database, so a read-only replica leaves them out (see create_app).
api = APIRouter(prefix="/api")
pi_api = APIRouter(prefix="/api")


def _store(request: Request) -> ReadingStore:
    return request.app.state.store


@api.get("/health")
def health() -> Health:
    return Health(status="ok")


@pi_api.post("/readings")
def post_readings(batch: ReadingBatch) -> IngestResult:
    """Store a batch, all or nothing. A reading whose id is already stored
    counts as a duplicate instead of being stored twice."""
    with connect() as conn:
        inserted = insert_readings(conn, batch.readings)
    total = len(batch.readings)
    return IngestResult(inserted=inserted, duplicates=total - inserted, total=total)


def _pick_tier(range_seconds: float, tiers: tuple[Tier, ...] = SqliteStore.tiers) -> Tier:
    """Pick the finest tier whose point count fits in POINT_TARGET_MAX."""
    for tier in tiers:
        if range_seconds / tier.bucket_seconds <= _POINT_TARGET_MAX:
            return tier
    return tiers[-1]


def _one_of(labels: list[str]) -> str:
    """'5s, 1m, or 1h', or '1m or 1h'."""
    if len(labels) < 3:
        return " or ".join(labels)
    return ", ".join(labels[:-1]) + ", or " + labels[-1]


@api.get("/readings")
def get_readings(
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    resolution: str | None = None,
    *,
    store: Annotated[ReadingStore, Depends(_store)],
) -> ReadingsResponse:
    """Return readings for [since, until), automatically downsampling large ranges.

    Tier is chosen so the returned series is ~200-2000 points. Callers can
    override with `resolution=5s|1m|1h`, if the store has that tier (a
    read-only replica has no 5s). The chosen tier is echoed in the
    response so the UI can label the chart. `since` and `until` need a UTC
    offset (a naive time is a 422); `until` defaults to now and `since` to an
    hour before `until`, the SPA's shortest range.
    """
    # Stores compare against UTC timestamps, so bring the bounds to UTC too.
    until = datetime.now(timezone.utc) if until is None else until.astimezone(timezone.utc)
    since = until - timedelta(hours=1) if since is None else since.astimezone(timezone.utc)
    if since >= until:
        raise HTTPException(status_code=400, detail="since must be before until")

    range_seconds = (until - since).total_seconds()

    tiers = {t.label: t for t in store.tiers}
    if resolution is not None:
        if resolution not in tiers:
            raise HTTPException(status_code=400,
                                detail=f"resolution must be {_one_of(list(tiers))}")
        tier = tiers[resolution]
    else:
        tier = _pick_tier(range_seconds, store.tiers)
    # The budget holds for an explicit resolution too; without this, one
    # request for weeks of 5s rows could return hundreds of thousands.
    max_range_s = _POINT_TARGET_MAX * tier.bucket_seconds
    if range_seconds > max_range_s:
        raise HTTPException(
            status_code=400,
            detail=f"{tier.label} resolution allows at most {max_range_s} seconds per request "
                   f"({_POINT_TARGET_MAX} points); shorten the range"
                   + (" or use a coarser resolution" if tier != store.tiers[-1] else ""),
        )

    points = store.read(tier, since, until)
    model = RawReadings if tier == RAW else AggregateReadings
    return model(resolution=tier.label, bucket_seconds=tier.bucket_seconds,
                 count=len(points), readings=points)


@pi_api.get("/purifier/{name}/target")
def get_purifier_target(name: str) -> PurifierTarget:
    """Fan duty the purifier's ESP32 should run.

    Averages pm25 over the trailing window. No PM2.5 in the window means the
    sensor or agent is down, so return the fixed fallback and say so. A
    purifier in purifier.FIXED_PCT ignores PM but still reports the average.
    A running boost can raise the duty (purifier.target).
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
    duty, reason = purifier.target(name, pm25_avg, boost_until is not None, now)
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


@pi_api.post("/purifier/{name}/boost")
def post_purifier_boost(name: str, boost: PurifierBoost) -> BoostResult:
    """Boost the purifier for the next `minutes`, replacing any current boost.

    Home Assistant calls this on a Litter-Robot visit, over loopback only:
    Caddy rejects POST on the public site and on the ESP32s' :8081 listener.
    """
    if name not in purifier.PURIFIERS:
        raise HTTPException(status_code=404, detail="unknown purifier")
    until = purifier.set_boost(name, boost.minutes, datetime.now(timezone.utc))
    return BoostResult(purifier=name, boost_until=until.isoformat() if until else None)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


def create_app(store: ReadingStore | None = None) -> FastAPI:
    """Build the server.

    With no store it is the Pi's: SQLite, every route. Given a store it is a
    read-only replica of the Pi: /api/health and GET /api/readings from that
    store, and none of the routes that need the Pi's own database.
    """
    if store is None:
        app = FastAPI(title="airmon server", lifespan=lifespan)
        app.state.store = SqliteStore()
        app.include_router(api)
        app.include_router(pi_api)
    else:
        app = FastAPI(title="airmon server")
        app.state.store = store
        app.include_router(api)

    static_dir = os.environ.get("AIRMON_STATIC_DIR")
    if static_dir and os.path.isdir(static_dir):
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


def _replica_store() -> ReadingStore | None:
    """The store AIRMON_STORE names: None for sqlite (the default: the Pi and
    its own database), or the cloud replica's DynamoDB table."""
    kind = os.environ.get("AIRMON_STORE", "sqlite")
    if kind == "sqlite":
        return None
    if kind == "dynamodb":
        # Imported here, not at the top: the Pi's deploy copies code and
        # installs nothing, so its server must never need boto3.
        from .dynamo import DynamoStore

        return DynamoStore.from_env()
    raise RuntimeError(f"AIRMON_STORE must be sqlite or dynamodb, not {kind!r}")


app = create_app(_replica_store())
