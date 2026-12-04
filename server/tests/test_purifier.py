from datetime import datetime, timezone

import pytest

from app.purifier import (
    BOOST_PCT,
    CURVE,
    FALLBACK_PCT,
    FIXED_PCT,
    LOCAL_TZ,
    NIGHT_BOOST_PCT,
    boost_pct,
    target,
    target_pct,
)


def local(hour, minute=0):
    return datetime(2026, 11, 10, hour, minute, tzinfo=LOCAL_TZ)


@pytest.mark.parametrize("pm25", [0.0, 0.2, 0.5])
def test_floor_at_or_below_first_point(pm25):
    assert target_pct(pm25) == 25


@pytest.mark.parametrize("pm25,expected", CURVE)
def test_each_curve_point(pm25, expected):
    assert target_pct(pm25) == expected


@pytest.mark.parametrize(
    "pm25,expected",
    [
        (0.75, 33),  # 32.5 rounds half up
        (1.5, 50),
        (3.5, 73),  # 72.5
        (7.5, 93),  # 92.5
    ],
)
def test_segment_midpoints(pm25, expected):
    assert target_pct(pm25) == expected


@pytest.mark.parametrize("pm25", [10.0, 12.0, 500.0])
def test_clamps_at_100(pm25):
    assert target_pct(pm25) == 100


def test_none_returns_fallback():
    assert FALLBACK_PCT == 40
    assert target_pct(None) == FALLBACK_PCT


def test_returns_int():
    assert isinstance(target_pct(0.8), int)


@pytest.mark.parametrize("hour,minute", [(8, 0), (12, 0), (21, 59)])
def test_day_boost(hour, minute):
    assert BOOST_PCT == 100
    assert boost_pct(local(hour, minute)) == BOOST_PCT


@pytest.mark.parametrize("hour,minute", [(22, 0), (2, 0), (7, 59)])
def test_night_boost(hour, minute):
    assert NIGHT_BOOST_PCT == 60
    assert boost_pct(local(hour, minute)) == NIGHT_BOOST_PCT


def test_boost_pct_uses_local_time():
    # 03:00 UTC is 22:00 EST.
    assert boost_pct(datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)) == NIGHT_BOOST_PCT


def test_target_without_boost():
    assert target("a", 2.0, False, local(12)) == (60, "curve")
    assert target("a", None, False, local(12)) == (FALLBACK_PCT, "stale")


def test_boost_raises_duty():
    assert target("a", 0.3, True, local(12)) == (100, "boost")
    assert target("a", None, True, local(2)) == (60, "boost")


def test_boost_never_lowers_duty():
    # The curve's 100% beats the 60% night boost.
    assert target("a", 10.0, True, local(2)) == (100, "curve")


@pytest.mark.parametrize("pm25", [None, 0.3, 10.0, 500.0])
def test_fixed_purifier_ignores_pm(pm25):
    assert FIXED_PCT["b"] == 40
    assert target("b", pm25, False, local(12)) == (40, "fixed")


def test_fixed_purifier_boost():
    assert target("b", 500.0, True, local(12)) == (100, "boost")
    assert target("b", 500.0, True, local(2)) == (60, "boost")
