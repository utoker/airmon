"""python -m app.repair: rebuild short hours from the minute tier."""
from datetime import datetime, timedelta, timezone

import pytest

from app import repair, rollup
from app.repair import HourRepair

H0 = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def varied(add_samples, hours):
    """Samples where every aggregate column has something to get wrong:
    RH missing from every 10th row, CO2 warming for the first 3 minutes."""
    add_samples(
        H0, hours * 720,
        pm25=lambda i: float(i % 97),
        temp_c=lambda i: 20 + (i % 7) * 0.1,
        rh_pct=lambda i: None if i % 10 == 0 else 40 + i % 13,
        co2_ppm=lambda i: 400 + i % 50,
        co2_warming=lambda i: int(i < 36),
    )


def hour_row(conn, start):
    row = conn.execute(
        "SELECT * FROM readings_hour WHERE bucket_start = ?", (start.isoformat(),)
    ).fetchone()
    return None if row is None else tuple(row)


def assert_rows_match(got, want):
    assert len(got) == len(want)
    for g, w in zip(got, want):
        if isinstance(w, float):
            assert g == pytest.approx(w, rel=1e-12), (got[0], g, w)
        else:
            assert g == w, (got[0], g, w)


def old_nightly_rollup(conn, now):
    """What backfill_all did before the fix: start at MIN(captured_at) and
    INSERT OR REPLACE, whatever the counts."""
    first = conn.execute("SELECT MIN(captured_at) FROM readings").fetchone()[0]
    cols = rollup._insert_columns()
    for table, fmt, resolution in (("readings_minute", rollup._MINUTE_FMT, "minute"),
                                   ("readings_hour", rollup._HOUR_FMT, "hour")):
        end = rollup._bucket_boundary(now, resolution)
        conn.executemany(
            f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            rollup._aggregate_raw(conn, fmt, first, end),
        )


def test_hours_from_minutes_matches_the_raw_aggregate(conn, add_samples):
    varied(add_samples, 3)
    rollup.backfill_all(conn, H0 + 3 * HOUR + MINUTE)
    from_raw = conn.execute("SELECT * FROM readings_hour ORDER BY bucket_start").fetchall()
    from_minutes = rollup.hours_from_minutes(conn, (H0 + 3 * HOUR).isoformat())
    assert len(from_minutes) == 3
    for got, want in zip(from_minutes, from_raw):
        assert_rows_match(got, tuple(want))


def test_repair_rebuilds_an_hour_split_by_the_old_prune(conn, add_samples):
    varied(add_samples, 3)
    hour = H0 + HOUR
    # Night 1: complete rollup, then the old unaligned prune at 09:47:13.
    old_nightly_rollup(conn, H0 + 3 * HOUR + MINUTE)
    conn.execute("DELETE FROM readings WHERE captured_at < ?",
                 ((hour + 47 * MINUTE + timedelta(seconds=13)).isoformat(),))
    # Night 2: the rebuild from leftovers, then the next prune takes the rest.
    old_nightly_rollup(conn, H0 + 3 * HOUR + MINUTE)
    conn.execute("DELETE FROM readings WHERE captured_at < ?", ((H0 + 2 * HOUR).isoformat(),))
    # 09:47:15 .. 09:59:55 survived: 153 rows.
    assert hour_row(conn, hour)[1] == 153

    boundary, plan = repair.repair_hours(conn, apply=False)
    assert boundary == (H0 + 2 * HOUR).isoformat()
    # The split minute 09:47 lost 3 of its 12 rows for good; the other 59
    # minutes are intact.
    assert plan == [HourRepair(hour.isoformat(), stored=153, rebuilt=717)]
    assert hour_row(conn, hour)[1] == 153  # dry run wrote nothing

    repair.repair_hours(conn, apply=True)
    expected = rollup.hours_from_minutes(conn, boundary)[1]
    assert hour_row(conn, hour) == expected
    assert expected[1] == 717
    # Done: a second run finds nothing to do.
    assert repair.repair_hours(conn, apply=True)[1] == []


def test_repair_leaves_hours_that_still_have_raw_rows(conn, add_samples):
    varied(add_samples, 2)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    conn.execute("UPDATE readings_hour SET n = 100")
    boundary, plan = repair.repair_hours(conn, apply=True)
    assert boundary == H0.isoformat()
    assert plan == []
    assert hour_row(conn, H0)[1] == 100


def test_repair_never_shrinks_an_hour(conn, add_samples):
    # At the minute tier's retention edge an intact hour has only some of its
    # minutes left; they count fewer rows than it does.
    varied(add_samples, 2)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    rollup.prune_raw(conn, H0 + 2 * HOUR)
    conn.execute("DELETE FROM readings_minute WHERE bucket_start < ?",
                 ((H0 + 30 * MINUTE).isoformat(),))
    before = hour_row(conn, H0)
    assert repair.repair_hours(conn, apply=True)[1] == []
    assert hour_row(conn, H0) == before


def test_repair_inserts_a_missing_hour(conn, add_samples):
    varied(add_samples, 1)
    rollup.backfill_all(conn, H0 + HOUR + MINUTE)
    rollup.prune_raw(conn, H0 + HOUR)
    want = hour_row(conn, H0)
    conn.execute("DELETE FROM readings_hour")
    # With raw empty, the newest hour in the minute tier counts as possibly
    # incomplete, so add one more minute after it.
    conn.execute("INSERT INTO readings_minute (bucket_start, n) VALUES (?, 1)",
                 ((H0 + HOUR).isoformat(),))
    boundary, plan = repair.repair_hours(conn, apply=True)
    assert boundary == (H0 + HOUR).isoformat()
    assert plan == [HourRepair(H0.isoformat(), stored=None, rebuilt=720)]
    assert_rows_match(hour_row(conn, H0), want)


def test_cli_dry_run_then_apply(conn, add_samples, capsys):
    varied(add_samples, 2)
    rollup.backfill_all(conn, H0 + 2 * HOUR + MINUTE)
    rollup.prune_raw(conn, H0 + HOUR)
    conn.execute("UPDATE readings_hour SET n = 180 WHERE bucket_start = ?", (H0.isoformat(),))

    assert repair.main([]) == 0
    out = capsys.readouterr().out
    assert "1 hours would be rebuilt (dry run" in out
    assert hour_row(conn, H0)[1] == 180

    assert repair.main(["--apply"]) == 0
    assert "1 hours rebuilt" in capsys.readouterr().out
    assert hour_row(conn, H0)[1] == 720


def test_cli_refuses_a_missing_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AIRMON_DB_PATH", str(tmp_path / "nope.db"))
    assert repair.main([]) == 2
    assert "set AIRMON_DB_PATH" in capsys.readouterr().err
    assert not (tmp_path / "nope.db").exists()
