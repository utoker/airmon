#!/usr/bin/env python3
"""Daily maintenance on the server's readings DB.

Order of operations matters here:

1. Roll up raw rows into the minute and hour tiers (needs raw rows).
2. Prune raw rows older than the raw-tier retention.
3. Prune minute rows older than the minute-tier retention.
4. Vacuum.

Each prune checks, inside the same write transaction as its DELETE, that
every bucket about to lose rows has an aggregate in the tier above that
already counts them. If any doesn't, that prune deletes nothing and the run
exits 1, so a rollup that silently did nothing can't take raw data with it.
Hour rows are never pruned.

Config (all optional, sensible defaults for a Raspberry Pi):
    AIRMON_TIER_RAW_DAYS         raw 5s rows kept, default 14
    AIRMON_TIER_MINUTE_DAYS      per-minute rows kept, default 90
    (hour rows are kept forever)
    AIRMON_LOG_LEVEL             default INFO

Invoked by airmon-maintenance.timer in the homelab repo, alongside the pi-side
buffer maintenance step.
"""
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from . import db, rollup

log = logging.getLogger("airmon.server.maintenance")

_MAX_LOGGED_SHORTFALLS = 10


def _report(tier: str, result: rollup.PruneResult, cutoff: datetime, remedy: str) -> bool:
    """Log a prune's outcome. Returns False if it was refused."""
    if not result.shortfalls:
        log.info("pruned %d %s rows before %s", result.deleted, tier, cutoff.isoformat())
        return True
    log.error("refusing to prune %s rows before %s: %d buckets don't count all the "
              "rows that would be deleted. %s", tier, cutoff.isoformat(),
              len(result.shortfalls), remedy)
    for s in result.shortfalls[:_MAX_LOGGED_SHORTFALLS]:
        log.error("  %s %s: would delete %d rows, aggregate counts %s",
                  s.table, s.bucket_start, s.deleting,
                  "nothing (missing)" if s.stored is None else s.stored)
    if len(result.shortfalls) > _MAX_LOGGED_SHORTFALLS:
        log.error("  ... and %d more", len(result.shortfalls) - _MAX_LOGGED_SHORTFALLS)
    return False


def run(now: datetime | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("AIRMON_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    raw_days = int(os.environ.get("AIRMON_TIER_RAW_DAYS", "14"))
    minute_days = int(os.environ.get("AIRMON_TIER_MINUTE_DAYS", "90"))
    if now is None:
        now = datetime.now(timezone.utc)

    db.init_db()

    size_before = db.size_bytes()
    with db.connect() as conn:
        raw_before = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
        min_before = conn.execute("SELECT COUNT(*) FROM readings_minute").fetchone()[0]
        hr_before = conn.execute("SELECT COUNT(*) FROM readings_hour").fetchone()[0]
    log.info("before: raw=%d minute=%d hour=%d bytes=%d",
             raw_before, min_before, hr_before, size_before)

    # 1. Rollup. backfill_all re-aggregates every complete bucket that still has
    #    raw rows, which is exactly the set that might have changed since
    #    yesterday. Cost is dominated by raw row count, which the tier keeps
    #    bounded.
    with db.connect() as conn:
        result = rollup.backfill_all(conn, now)
    log.info("rollup: %d minute and %d hour buckets written (range %s .. %s)",
             result.minute_written, result.hour_written,
             result.range_start, result.range_end_exclusive)
    if result.minute_kept or result.hour_kept:
        log.warning("rollup: kept %d minute and %d hour aggregates that counted "
                    "more rows than raw still holds", result.minute_kept, result.hour_kept)

    # 2-3. Prune. Cutoffs are hour boundaries, so every minute and hour bucket
    #    loses all of its rows or none of them.
    raw_cutoff = rollup.hour_floor(now - timedelta(days=raw_days))
    minute_cutoff = rollup.hour_floor(now - timedelta(days=minute_days))
    with db.connect() as conn:
        raw = rollup.prune_raw(conn, raw_cutoff)
        minutes = rollup.prune_minutes(conn, minute_cutoff)
    raw_ok = _report("raw", raw, raw_cutoff,
                     "The rollup didn't cover them; raw rows are kept for the next run.")
    minutes_ok = _report("minute", minutes, minute_cutoff,
                         "Those hours count fewer rows than their minutes; rebuild "
                         "them from the minute tier before the minutes go.")

    # 4. Vacuum. DELETE alone leaves the file the same size, so the size win is
    #    invisible until this reclaims the freelist pages.
    if raw.deleted > 0 or minutes.deleted > 0:
        db.vacuum()
        log.info("vacuumed")

    size_after = db.size_bytes()
    with db.connect() as conn:
        raw_after = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
        min_after = conn.execute("SELECT COUNT(*) FROM readings_minute").fetchone()[0]
        hr_after = conn.execute("SELECT COUNT(*) FROM readings_hour").fetchone()[0]
    log.info("after:  raw=%d minute=%d hour=%d bytes=%d (reclaimed %d bytes)",
             raw_after, min_after, hr_after, size_after,
             size_before - size_after)
    return 0 if raw_ok and minutes_ok else 1


if __name__ == "__main__":
    sys.exit(run())
