#!/usr/bin/env python3
"""Rebuild hour aggregates from the minute tier where the minutes count more.

Before the fix in rollup._upsert, each nightly run rebuilt the hour (and
minute) that the previous night's prune had split, from the raw rows that
survived it, and overwrote the complete aggregate. In the hour tier, which
is kept forever, those hours count only part of their rows. Their minutes
are mostly intact (only the one split minute was damaged too), so summing
them gets each hour back to all but at most a few of its rows.

Only hours older than the raw tier are considered: hours that still have
raw rows belong to the nightly rollup. An hour is rewritten only when its
minutes count more rows than it does, through the same upsert that refuses
to shrink an aggregate. Minutes age out after AIRMON_TIER_MINUTE_DAYS, so
hours older than that can't be rebuilt.

    AIRMON_DB_PATH=/srv/data/airmon/server.db python -m app.repair            # dry run
    AIRMON_DB_PATH=/srv/data/airmon/server.db python -m app.repair --apply    # write
"""
import argparse
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime

from . import db, rollup
from .tx import transaction


@dataclass
class HourRepair:
    bucket_start: str
    stored: int | None  # the hour tier's n, or None if the hour is missing
    rebuilt: int  # the minutes' total n


def _boundary(conn: sqlite3.Connection) -> str | None:
    """Hours before this have no raw rows left, so only the minute tier can
    say what was in them."""
    first_raw = conn.execute("SELECT MIN(captured_at) FROM readings").fetchone()[0]
    if first_raw is not None:
        start = first_raw
    else:
        # No raw rows at all: leave out the newest hour in the minute tier,
        # which may not have all of its minutes rolled up yet.
        start = conn.execute("SELECT MAX(bucket_start) FROM readings_minute").fetchone()[0]
        if start is None:
            return None
    return rollup.hour_floor(datetime.fromisoformat(start)).isoformat()


def _plan(conn: sqlite3.Connection) -> tuple[str | None, list[HourRepair], list[tuple]]:
    boundary = _boundary(conn)
    if boundary is None:
        return None, [], []
    stored = dict(
        conn.execute("SELECT bucket_start, n FROM readings_hour WHERE bucket_start < ?",
                     (boundary,))
    )
    repairs, rows = [], []
    for row in rollup.hours_from_minutes(conn, boundary):
        hour, rebuilt = row[0], row[1]
        if stored.get(hour) is None or rebuilt > stored[hour]:
            repairs.append(HourRepair(hour, stored.get(hour), rebuilt))
            rows.append(row)
    return boundary, repairs, rows


def repair_hours(conn: sqlite3.Connection, apply: bool) -> tuple[str | None, list[HourRepair]]:
    """Returns (boundary, repairs): the hours before `boundary` that the
    minute tier can rebuild with more rows. Writes them only if `apply`."""
    if not apply:
        boundary, repairs, _ = _plan(conn)
        return boundary, repairs
    with transaction(conn):
        boundary, repairs, rows = _plan(conn)
        written = rollup._upsert(conn, "readings_hour", rows)
        if written != len(rows):  # rolls the whole repair back
            raise RuntimeError(f"wrote {written} of {len(rows)} rebuilt hours")
    return boundary, repairs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.repair",
        description="Rebuild hour aggregates from the minute tier where the minutes count more rows.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="write the rebuilt hours (default: dry run)")
    args = parser.parse_args(argv)

    path = db.db_path()
    if not path.exists():
        print(f"no database at {path}; set AIRMON_DB_PATH", file=sys.stderr)
        return 2
    print(f"database: {path}")

    with db.connect() as conn:
        boundary, repairs = repair_hours(conn, args.apply)
    if boundary is None:
        print("minute tier is empty; nothing to rebuild")
        return 0

    print(f"checking hours before {boundary} (where the raw tier starts)")
    for r in repairs:
        stored = "missing" if r.stored is None else f"{r.stored:4d} rows"
        print(f"  {r.bucket_start}  hour tier: {stored:>9}  minutes: {r.rebuilt:4d} rows")
    verb = "rebuilt" if args.apply else "would be rebuilt (dry run; pass --apply to write)"
    print(f"{len(repairs)} hours {verb}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
