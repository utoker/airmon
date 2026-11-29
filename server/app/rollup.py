"""Tiered downsampling: aggregate raw readings into minute and hour buckets.

Storing raw 5s samples forever is unbounded; storing per-minute and per-hour
summaries keeps the DB near ~100 MB indefinitely. See CLAUDE.md task brief for
the design (raw 14d, minute 90d, hour forever; avg/min/max/count per sensor).

The rollup re-aggregates every complete bucket that still has raw rows and
upserts it keyed on bucket_start, but never replaces a stored aggregate with
one built from fewer rows (see _upsert). It is invoked once per day by
airmon-maintenance.timer, but running it more often is safe.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from .tx import transaction

# Columns that get avg/min/max/n; each raw column can independently be NULL
# (agent tolerates per-sensor read failures), so we track per-column counts.
_SENSOR_COLS = ("pm1", "pm25", "pm4", "pm10", "temp_c", "rh_pct")

# Field name aliases used in the aggregate tables (temp_c -> temp, rh_pct -> rh,
# so column prefixes are consistent and short).
_ALIAS = {"temp_c": "temp", "rh_pct": "rh"}


def _agg_col_defs() -> str:
    parts = []
    for c in _SENSOR_COLS:
        p = _ALIAS.get(c, c)
        parts.append(f"{p}_avg REAL, {p}_min REAL, {p}_max REAL, {p}_n INTEGER")
    # co2 is separate: aggregates exclude co2_warming rows.
    parts.append("co2_avg REAL, co2_min REAL, co2_max REAL, co2_n INTEGER")
    parts.append("co2_warming_n INTEGER NOT NULL DEFAULT 0")
    return ", ".join(parts)


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS readings_minute (
    bucket_start TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    {_agg_col_defs()}
);
CREATE TABLE IF NOT EXISTS readings_hour (
    bucket_start TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    {_agg_col_defs()}
);
"""


def _select_columns() -> str:
    """Build the AVG/MIN/MAX/n column list for a rollup query."""
    parts = []
    for c in _SENSOR_COLS:
        p = _ALIAS.get(c, c)
        parts.append(
            f"AVG({c}) AS {p}_avg, "
            f"MIN({c}) AS {p}_min, "
            f"MAX({c}) AS {p}_max, "
            f"SUM(CASE WHEN {c} IS NOT NULL THEN 1 ELSE 0 END) AS {p}_n"
        )
    # co2 stats are computed only on non-warming rows so a 3-minute warm-up
    # spike (which reads ~400 ppm falsely) doesn't corrupt the average.
    parts.append(
        "AVG(CASE WHEN co2_warming = 0 THEN co2_ppm END) AS co2_avg, "
        "MIN(CASE WHEN co2_warming = 0 THEN co2_ppm END) AS co2_min, "
        "MAX(CASE WHEN co2_warming = 0 THEN co2_ppm END) AS co2_max, "
        "SUM(CASE WHEN co2_warming = 0 AND co2_ppm IS NOT NULL THEN 1 ELSE 0 END) AS co2_n"
    )
    parts.append("SUM(co2_warming) AS co2_warming_n")
    return ", ".join(parts)


def _insert_columns() -> list[str]:
    cols = ["bucket_start", "n"]
    for c in _SENSOR_COLS:
        p = _ALIAS.get(c, c)
        cols.extend([f"{p}_avg", f"{p}_min", f"{p}_max", f"{p}_n"])
    cols.extend(["co2_avg", "co2_min", "co2_max", "co2_n", "co2_warming_n"])
    return cols


_MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"
_HOUR_FMT = "%Y-%m-%dT%H:00:00+00:00"


def init_rollup_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@dataclass
class RollupResult:
    # written: inserted or recomputed. kept: the stored aggregate counted more
    # rows than raw still holds for that bucket, so it was left alone.
    minute_written: int
    minute_kept: int
    hour_written: int
    hour_kept: int
    range_start: str
    range_end_exclusive: str


def hour_floor(t: datetime) -> datetime:
    """Start of the UTC hour containing t."""
    return t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _bucket_boundary(now: datetime, resolution: str) -> str:
    """Latest bucket boundary that is fully in the past. Anything with a
    bucket_start >= this is 'still in progress' and should not be rolled up."""
    if resolution == "minute":
        b = now.replace(second=0, microsecond=0)
    elif resolution == "hour":
        b = now.replace(minute=0, second=0, microsecond=0)
    else:
        raise ValueError(resolution)
    return b.isoformat()


def _aggregate_raw(
    conn: sqlite3.Connection,
    bucket_fmt: str,
    range_start_iso: str,
    range_end_iso: str,
) -> list[tuple]:
    """Aggregate raw readings in [range_start_iso, range_end_iso) into buckets
    named by bucket_fmt (a strftime pattern), as rows for _upsert."""
    query = f"""
        SELECT
            strftime('{bucket_fmt}', captured_at) AS bucket_start,
            COUNT(*) AS n,
            {_select_columns()}
        FROM readings
        WHERE captured_at >= ? AND captured_at < ?
        GROUP BY bucket_start
    """
    return [tuple(r) for r in conn.execute(query, (range_start_iso, range_end_iso))]


def _upsert(conn: sqlite3.Connection, table: str, rows: list[tuple]) -> int:
    """Write aggregate rows (in _insert_columns order). Returns rows written.

    An existing aggregate is only replaced by one that counted at least as
    many raw rows. Raw rows are pruned, so an aggregate rebuilt later from
    whatever raw rows survive can only be missing data; the stored one is the
    better record. Equal counts do replace, so a fix to the aggregation SQL
    still reaches every bucket that has raw rows.
    """
    if not rows:
        return 0
    cols = _insert_columns()
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols[1:])
    cur = conn.executemany(
        f"INSERT INTO {table} ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' * len(cols))}) "
        f"ON CONFLICT(bucket_start) DO UPDATE SET {updates} "
        f"WHERE excluded.n >= {table}.n",
        rows,
    )
    return cur.rowcount


def _hour_from_minutes_columns() -> str:
    """SELECT list (in _insert_columns order) that rebuilds an hour from its
    minute rows. Each average is weighted by that column's own count, not by
    n, because a sensor can be NULL in some rows."""
    parts = []
    for p in [_ALIAS.get(c, c) for c in _SENSOR_COLS] + ["co2"]:
        parts.append(
            f"SUM({p}_avg * {p}_n) / SUM({p}_n), "
            f"MIN({p}_min), MAX({p}_max), SUM({p}_n)"
        )
    parts.append("SUM(co2_warming_n)")
    return ", ".join(parts)


def hours_from_minutes(conn: sqlite3.Connection, before_iso: str) -> list[tuple]:
    """Hour aggregates rebuilt from the minute tier for hours before
    `before_iso`, as rows for _upsert, oldest first. Exact up to float
    rounding, for whichever minutes the tier still holds."""
    return [
        tuple(r)
        for r in conn.execute(
            f"""
            SELECT strftime('{_HOUR_FMT}', bucket_start) AS hour, SUM(n),
                   {_hour_from_minutes_columns()}
            FROM readings_minute
            WHERE bucket_start < ?
            GROUP BY hour
            ORDER BY hour
            """,
            (before_iso,),
        )
    ]


def backfill_all(conn: sqlite3.Connection, now: datetime | None = None) -> RollupResult:
    """Aggregate every raw row into the minute and hour tables.

    Re-aggregating everything that still has raw rows picks up whatever
    changed since the last run, including late rows replayed by a Pi that was
    offline. Excludes the in-progress minute and hour so we don't create
    half-buckets. Safe to re-run (see _upsert).
    """
    if now is None:
        now = datetime.now(timezone.utc)
    minute_end = _bucket_boundary(now, "minute")
    hour_end = _bucket_boundary(now, "hour")
    first = conn.execute("SELECT MIN(captured_at) FROM readings").fetchone()[0]
    if first is None:
        return RollupResult(0, 0, 0, 0, "", minute_end)

    # Aggregating is the slow part, so do it before taking the write lock; the
    # API's inserts then only wait for the upserts. One transaction for both
    # tiers instead of one autocommit per row.
    minute_rows = _aggregate_raw(conn, _MINUTE_FMT, first, minute_end)
    hour_rows = _aggregate_raw(conn, _HOUR_FMT, first, hour_end)
    with transaction(conn):
        m = _upsert(conn, "readings_minute", minute_rows)
        h = _upsert(conn, "readings_hour", hour_rows)
    return RollupResult(
        minute_written=m,
        minute_kept=len(minute_rows) - m,
        hour_written=h,
        hour_kept=len(hour_rows) - h,
        range_start=first,
        range_end_exclusive=hour_end,
    )


def query_aggregated(
    conn: sqlite3.Connection,
    bucket_fmt: str,
    since_iso: str,
    until_iso: str,
) -> list[sqlite3.Row]:
    """Aggregate raw `readings` into buckets on the fly for [since, until).

    Same column shape as `SELECT * FROM readings_minute/hour`, so callers can
    hand rows to the same response mapper. Used at query time so the UI sees
    fresh data even before the daily maintenance rollup has run.
    """
    query = f"""
        SELECT
            strftime('{bucket_fmt}', captured_at) AS bucket_start,
            COUNT(*) AS n,
            {_select_columns()}
        FROM readings
        WHERE captured_at >= ? AND captured_at < ?
        GROUP BY bucket_start
        ORDER BY bucket_start ASC
    """
    return conn.execute(query, (since_iso, until_iso)).fetchall()


@dataclass
class Shortfall:
    """A bucket whose aggregate doesn't count all the rows a prune would
    delete from the tier below it."""

    table: str  # the aggregate's table
    bucket_start: str
    deleting: int  # rows the prune would delete that fall in this bucket
    stored: int | None  # the aggregate's n, or None if there is no aggregate


@dataclass
class PruneResult:
    deleted: int
    # Non-empty means the prune was refused and deleted nothing.
    shortfalls: list[Shortfall]


def _cutoff_iso(cutoff: datetime) -> str:
    """Validate a prune cutoff and format it like the stored timestamps.

    It must be an hour boundary, so no minute or hour bucket is split: a
    split bucket would leave the next rollup with only part of its rows.
    """
    if cutoff != hour_floor(cutoff):
        raise ValueError(f"prune cutoff {cutoff.isoformat()} is not an hour boundary")
    return cutoff.astimezone(timezone.utc).isoformat()


def raw_shortfalls(conn: sqlite3.Connection, cutoff_iso: str) -> list[Shortfall]:
    """Minute and hour buckets that would lose raw rows they don't count.

    For every bucket with raw rows before the cutoff, the aggregate must exist
    and count at least as many rows as raw holds for it. Counting more is
    fine: an older version of this job pruned part of that bucket, and the
    aggregate is the more complete record. A count can't say which rows were
    counted, but every way an aggregate goes stale (a rollup that didn't run,
    a row that arrived after it, a bucket it never wrote) shows up here.
    """
    out = []
    for table, fmt in (("readings_minute", _MINUTE_FMT), ("readings_hour", _HOUR_FMT)):
        rows = conn.execute(
            f"""
            SELECT raw.bucket_start, raw.n, agg.n
            FROM (SELECT strftime('{fmt}', captured_at) AS bucket_start, COUNT(*) AS n
                  FROM readings WHERE captured_at < ?
                  GROUP BY bucket_start) AS raw
            LEFT JOIN {table} AS agg USING (bucket_start)
            WHERE agg.n IS NULL OR agg.n < raw.n
            ORDER BY raw.bucket_start
            """,
            (cutoff_iso,),
        ).fetchall()
        out += [Shortfall(table, b, deleting, stored) for b, deleting, stored in rows]
    return out


def minute_shortfalls(conn: sqlite3.Connection, cutoff_iso: str) -> list[Shortfall]:
    """Hours that would lose minute rows they don't count.

    The hour tier is kept forever and the minute tier is the last copy of
    those rows, so an hour counting fewer rows than its minutes must be
    rebuilt from them (python -m app.repair) before they go.
    """
    rows = conn.execute(
        f"""
        SELECT m.bucket_start, m.n, h.n
        FROM (SELECT strftime('{_HOUR_FMT}', bucket_start) AS bucket_start, SUM(n) AS n
              FROM readings_minute WHERE bucket_start < ?
              GROUP BY 1) AS m
        LEFT JOIN readings_hour AS h USING (bucket_start)
        WHERE h.n IS NULL OR h.n < m.n
        ORDER BY m.bucket_start
        """,
        (cutoff_iso,),
    ).fetchall()
    return [Shortfall("readings_hour", b, deleting, stored) for b, deleting, stored in rows]


def prune_raw(conn: sqlite3.Connection, cutoff: datetime) -> PruneResult:
    """Delete raw rows before `cutoff`, unless raw_shortfalls finds any.

    The check and the delete share one write transaction, so no row can
    arrive between them.
    """
    cutoff_iso = _cutoff_iso(cutoff)
    with transaction(conn):
        shortfalls = raw_shortfalls(conn, cutoff_iso)
        if shortfalls:
            return PruneResult(0, shortfalls)
        cur = conn.execute("DELETE FROM readings WHERE captured_at < ?", (cutoff_iso,))
    return PruneResult(cur.rowcount, [])


def prune_minutes(conn: sqlite3.Connection, cutoff: datetime) -> PruneResult:
    """Delete minute rows before `cutoff`, unless minute_shortfalls finds any."""
    cutoff_iso = _cutoff_iso(cutoff)
    with transaction(conn):
        shortfalls = minute_shortfalls(conn, cutoff_iso)
        if shortfalls:
            return PruneResult(0, shortfalls)
        cur = conn.execute(
            "DELETE FROM readings_minute WHERE bucket_start < ?", (cutoff_iso,)
        )
    return PruneResult(cur.rowcount, [])
