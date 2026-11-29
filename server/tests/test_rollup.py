"""Rollup and prune: the minute and hour tiers must stay faithful to the raw
rows they summarize, across nightly maintenance runs."""
from datetime import datetime, timedelta, timezone

import uuid

import pytest

from app import maintenance, rollup

H0 = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
STEP = timedelta(seconds=5)


def agg(conn, table, start):
    row = conn.execute(
        f"SELECT * FROM {table} WHERE bucket_start = ?", (start.isoformat(),)
    ).fetchone()
    return None if row is None else dict(row)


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
    result = rollup.backfill_all(conn, now=H0 + timedelta(days=1))

    assert agg(conn, "readings_hour", hour) == complete_hour
    assert agg(conn, "readings_minute", minute) == complete_minute
    assert (result.hour_kept, result.minute_kept) == (1, 1)


def test_equal_count_recompute_replaces(conn, add_samples):
    # Equal counts must still be rewritten, so a fix to the aggregation SQL
    # reaches every bucket that has raw rows.
    add_samples(H0, 720)
    now = H0 + HOUR + MINUTE
    rollup.backfill_all(conn, now)
    good = agg(conn, "readings_hour", H0)
    conn.execute("UPDATE readings_hour SET pm25_avg = -1")
    rollup.backfill_all(conn, now)
    assert agg(conn, "readings_hour", H0) == good


def test_late_row_grows_the_aggregate(conn, add_samples):
    # A Pi that was offline replays old readings; while the bucket's raw rows
    # are still here, the recompute counts the late one too.
    add_samples(H0, 719)
    now = H0 + HOUR + MINUTE
    rollup.backfill_all(conn, now)
    conn.execute(
        "INSERT INTO readings (id, captured_at, pm25) VALUES (?, ?, 719.0)",
        (str(uuid.uuid4()), (H0 + 719 * STEP).isoformat()),
    )
    rollup.backfill_all(conn, now)
    assert agg(conn, "readings_hour", H0)["n"] == 720
    assert agg(conn, "readings_hour", H0)["pm25_avg"] == pytest.approx(359.5)


@pytest.mark.parametrize(
    "t,expected",
    [
        (datetime(2026, 11, 1, 8, 59, 59, 999999, tzinfo=timezone.utc), "2026-11-01T08:00:00+00:00"),
        (datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc), "2026-11-01T08:00:00+00:00"),
        # Non-UTC input is floored in UTC.
        (datetime.fromisoformat("2026-11-01T03:30:00-05:00"), "2026-11-01T08:00:00+00:00"),
    ],
)
def test_hour_floor(t, expected):
    assert rollup.hour_floor(t).isoformat() == expected


class Feed:
    """5 s samples from H0 onward, pm25 = global sample index, so hour k
    holds indices 720k .. 720k+719 and averages 720k + 359.5."""

    def __init__(self, add_samples):
        self.add = add_samples
        self.sent = 0

    def until(self, t):
        count = int((t - H0) / STEP) - self.sent
        offset = self.sent
        self.add(H0 + offset * STEP, count, pm25=lambda i: float(offset + i))
        self.sent += count


def assert_hours_complete(conn, upto):
    rows = conn.execute(
        "SELECT bucket_start, n, pm25_avg FROM readings_hour ORDER BY bucket_start"
    ).fetchall()
    expected = int((upto - H0) / HOUR)
    assert len(rows) == expected
    for k, r in enumerate(rows):
        assert r["bucket_start"] == (H0 + k * HOUR).isoformat()
        assert r["n"] == 720, r["bucket_start"]
        assert r["pm25_avg"] == pytest.approx(720 * k + 359.5), r["bucket_start"]


def test_nightly_runs_keep_every_hour_complete(conn, add_samples, monkeypatch):
    monkeypatch.setenv("AIRMON_TIER_RAW_DAYS", "1")
    monkeypatch.setenv("AIRMON_TIER_MINUTE_DAYS", "2")
    feed = Feed(add_samples)
    first_raw = lambda: conn.execute("SELECT MIN(captured_at) FROM readings").fetchone()[0]

    night1 = H0 + timedelta(hours=25, minutes=47, seconds=13)
    feed.until(night1)
    assert maintenance.run(now=night1) == 0
    assert_hours_complete(conn, rollup.hour_floor(night1))
    # Raw now starts exactly on the hour a day back, not at 09:47:13.
    assert first_raw() == (H0 + HOUR).isoformat()

    night2 = night1 + timedelta(days=1)
    feed.until(night2)
    assert maintenance.run(now=night2) == 0
    assert_hours_complete(conn, rollup.hour_floor(night2))
    assert first_raw() == (H0 + 25 * HOUR).isoformat()


# --- Checked prune -----------------------------------------------------------

def raw_count(conn):
    return conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]


def test_prune_raw_deletes_whole_hours_once_covered(conn, add_samples):
    add_samples(H0, 2 * 720)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    result = rollup.prune_raw(conn, H0 + HOUR)
    assert result == rollup.PruneResult(deleted=720, shortfalls=[])
    first = conn.execute("SELECT MIN(captured_at) FROM readings").fetchone()[0]
    assert first == (H0 + HOUR).isoformat()


def test_prune_raw_refuses_buckets_with_no_aggregate(conn, add_samples):
    add_samples(H0, 720)  # never rolled up
    result = rollup.prune_raw(conn, H0 + HOUR)
    assert result.deleted == 0
    assert raw_count(conn) == 720
    by_table = {}
    for s in result.shortfalls:
        by_table.setdefault(s.table, []).append(s)
    assert len(by_table["readings_minute"]) == 60
    assert by_table["readings_hour"] == [
        rollup.Shortfall("readings_hour", H0.isoformat(), deleting=720, stored=None)
    ]


def test_prune_raw_refuses_a_row_that_arrived_after_the_rollup(conn, add_samples):
    add_samples(H0, 719)
    rollup.backfill_all(conn, H0 + HOUR + MINUTE)
    late = H0 + 719 * STEP
    conn.execute(
        "INSERT INTO readings (id, captured_at, pm25) VALUES (?, ?, 1.0)",
        (str(uuid.uuid4()), late.isoformat()),
    )
    result = rollup.prune_raw(conn, H0 + HOUR)
    assert result.deleted == 0
    assert [(s.table, s.bucket_start, s.deleting, s.stored) for s in result.shortfalls] == [
        ("readings_minute", rollup.hour_floor(late).replace(minute=59).isoformat(), 12, 11),
        ("readings_hour", H0.isoformat(), 720, 719),
    ]


def test_prune_raw_allows_an_aggregate_that_counts_more(conn, add_samples):
    # Left over from the old unaligned prune: part of the hour's raw rows are
    # already gone, but its aggregate still counts all 720.
    add_samples(H0, 2 * 720)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    conn.execute("DELETE FROM readings WHERE captured_at < ?",
                 ((H0 + 47 * MINUTE + timedelta(seconds=13)).isoformat(),))
    result = rollup.prune_raw(conn, H0 + HOUR)
    assert result.shortfalls == []
    assert raw_count(conn) == 720


def test_prune_cutoff_must_be_an_hour_boundary(conn):
    with pytest.raises(ValueError, match="not an hour boundary"):
        rollup.prune_raw(conn, H0 + 30 * MINUTE)
    with pytest.raises(ValueError, match="not an hour boundary"):
        rollup.prune_minutes(conn, H0 + timedelta(seconds=1))


def test_prune_cutoff_in_another_timezone_is_compared_as_utc(conn, add_samples):
    add_samples(H0, 2 * 720)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    eastern = (H0 + HOUR).astimezone(timezone(timedelta(hours=-5)))
    assert rollup.prune_raw(conn, eastern).deleted == 720


def test_prune_minutes_refuses_an_hour_that_counts_fewer(conn, add_samples):
    add_samples(H0, 2 * 720)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    # An hour damaged by the old bug: only its last 15 minutes survived.
    conn.execute("UPDATE readings_hour SET n = 180 WHERE bucket_start = ?", (H0.isoformat(),))
    result = rollup.prune_minutes(conn, H0 + HOUR)
    assert result.deleted == 0
    assert result.shortfalls == [
        rollup.Shortfall("readings_hour", H0.isoformat(), deleting=720, stored=180)
    ]
    minutes = conn.execute("SELECT COUNT(*) FROM readings_minute").fetchone()[0]
    assert minutes == 120


def test_prune_minutes_deletes_once_hours_cover_them(conn, add_samples):
    add_samples(H0, 2 * 720)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    assert rollup.prune_minutes(conn, H0 + HOUR) == rollup.PruneResult(60, [])


def test_maintenance_refuses_to_prune_when_the_rollup_did_nothing(
    conn, add_samples, monkeypatch
):
    # The old verify sampled aggregate rows; with none to sample it checked
    # nothing and pruned anyway.
    monkeypatch.setenv("AIRMON_TIER_RAW_DAYS", "1")
    add_samples(H0, 30 * 720)
    monkeypatch.setattr(
        rollup, "backfill_all",
        lambda conn, now=None: rollup.RollupResult(0, 0, 0, 0, "", ""),
    )
    assert maintenance.run(now=H0 + 30 * HOUR) == 1
    assert raw_count(conn) == 30 * 720
