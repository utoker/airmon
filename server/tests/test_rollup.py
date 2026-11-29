"""Rollup and prune: the minute and hour tiers must stay faithful to the raw
rows they summarize, across nightly maintenance runs."""
from datetime import datetime, timedelta, timezone

import pytest

from app import rollup

H0 = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def agg(conn, table, start):
    row = conn.execute(
        f"SELECT * FROM {table} WHERE bucket_start = ?", (start.isoformat(),)
    ).fetchone()
    return None if row is None else dict(row)


@pytest.mark.xfail(
    strict=True,
    reason="bug: the next rollup rebuilds a partly pruned bucket from its leftover rows",
)
def test_partly_pruned_bucket_keeps_its_complete_aggregate(conn, add_samples):
    add_samples(H0, 3 * 720)  # three full hours of 5 s samples
    rollup.backfill_all(conn, now=H0 + 3 * HOUR + 5 * MINUTE)

    hour = H0 + HOUR
    minute = hour + 9 * MINUTE
    complete_hour = agg(conn, "readings_hour", hour)
    complete_minute = agg(conn, "readings_minute", minute)
    assert complete_hour["n"] == 720
    assert complete_minute["n"] == 12

    # The old nightly prune cut raw rows at exactly now - 14 days, which lands
    # mid-hour and mid-minute.
    cutoff = minute + timedelta(seconds=32)
    conn.execute("DELETE FROM readings WHERE captured_at < ?", (cutoff.isoformat(),))

    # The next night's rollup starts at MIN(captured_at), so for both buckets it
    # only sees the rows after the cutoff.
    rollup.backfill_all(conn, now=H0 + timedelta(days=1))

    assert agg(conn, "readings_hour", hour) == complete_hour
    assert agg(conn, "readings_minute", minute) == complete_minute
