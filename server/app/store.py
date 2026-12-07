"""Where GET /api/readings gets its data.

The endpoint validates the request and picks a tier; a store returns that
tier's points for a time range. SqliteStore (here) is the Pi's. DynamoStore
(dynamo.py) is the cloud replica's and holds the minute and hour tiers only.
"""
import sqlite3
from datetime import datetime
from typing import NamedTuple, Protocol

from . import rollup
from .db import connect
from .schema import AggregatePoint, RawPoint


class Tier(NamedTuple):
    label: str  # the API's `resolution`
    bucket_seconds: int


RAW = Tier("5s", 5)
MINUTE = Tier("1m", 60)
HOUR = Tier("1h", 3600)


class ReadingStore(Protocol):
    # The tiers this store can serve, finest first.
    tiers: tuple[Tier, ...]

    def read(
        self, tier: Tier, since: datetime, until: datetime
    ) -> list[RawPoint] | list[AggregatePoint]:
        """The tier's points in [since, until), oldest first: RawPoints for
        RAW, AggregatePoints for MINUTE and HOUR. Both bounds are aware UTC
        datetimes, and `tier` is one of `tiers`."""
        ...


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


# Each aggregate tier's pre-rolled table, and the strftime pattern that names
# its buckets.
_AGGREGATES = {
    MINUTE: ("readings_minute", rollup._MINUTE_FMT),
    HOUR: ("readings_hour", rollup._HOUR_FMT),
}


class SqliteStore:
    """The Pi's server.db: raw rows, plus the minute and hour tiers."""

    tiers = (RAW, MINUTE, HOUR)

    def read(
        self, tier: Tier, since: datetime, until: datetime
    ) -> list[RawPoint] | list[AggregatePoint]:
        # Stored timestamps are compared as strings, which only works because
        # they and these bounds are all UTC with a +00:00 suffix.
        since_iso, until_iso = since.isoformat(), until.isoformat()
        with connect() as conn:
            if tier == RAW:
                # Raw tier: pull directly. No LIMIT needed; tier selection bounds rows.
                rows = conn.execute(
                    "SELECT * FROM readings "
                    "WHERE captured_at >= ? AND captured_at < ? "
                    "ORDER BY captured_at ASC",
                    (since_iso, until_iso),
                ).fetchall()
                return [_raw_point(r) for r in rows]

            # Aggregate tier. `readings_{minute,hour}` is only rebuilt daily by
            # the maintenance job, so anything since the last rollup is missing
            # there. Aggregate raw on the fly for the fresh portion, and only
            # fall back to the pre-rolled table for the portion older than raw
            # retention.
            table, bucket_fmt = _AGGREGATES[tier]
            raw_first = conn.execute(
                "SELECT MIN(captured_at) FROM readings"
            ).fetchone()[0]
            if raw_first is not None and since_iso >= raw_first:
                rows = rollup.query_aggregated(conn, bucket_fmt, since_iso, until_iso)
            else:
                # Split: pre-rolled for old buckets, on-the-fly for buckets that
                # still have raw rows, at the bucket containing raw_first. Raw
                # is pruned on hour boundaries (maintenance.py), so that bucket
                # still has all of its raw rows and the fresh side doesn't
                # emit a partial bucket. With no raw rows left, everything
                # comes from the pre-rolled table.
                if raw_first is None:
                    split_iso = until_iso
                else:
                    split_iso = conn.execute(
                        f"SELECT strftime('{bucket_fmt}', ?)", (raw_first,)
                    ).fetchone()[0]
                # The pre-rolled part stops at `until` when the range ends
                # before the split; the on-the-fly part is then empty.
                old_rows = conn.execute(
                    f"SELECT * FROM {table} "
                    f"WHERE bucket_start >= ? AND bucket_start < ? "
                    f"ORDER BY bucket_start ASC",
                    (since_iso, min(split_iso, until_iso)),
                ).fetchall()
                new_rows = rollup.query_aggregated(conn, bucket_fmt, split_iso, until_iso)
                rows = list(old_rows) + list(new_rows)
            return [_aggregate_point(r) for r in rows]
