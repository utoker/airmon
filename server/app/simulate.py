"""Post made-up readings to an airmon server, for running it without sensors.

compose.yaml runs this next to the server so the dashboard has charts on
first start. It fills the last few days, newest first so the dashboard's
default one-hour view fills at once, then posts a reading every 5 seconds
like the Pi agent. Everything goes through POST /api/readings as a
schema.ReadingBatch, the same contract the agent uses.

Readings sit on a 5-second grid, and each id is a uuid5 of its timestamp, so
posting a slot again counts as a duplicate instead of storing a second row.
A rerun only fills the gap since the last one, and a failed post is simply
posted again. Values depend only on the timestamp too: a PM2.5 spike every
evening that a purifier clears, CO2 that builds overnight, and a daily swing
in temperature and humidity.

Never point it at a real server: its made-up readings would mix into real
data. That is why --url has no default.

    python -m app.simulate --url http://localhost:8000/api --days 7 --follow
"""
import argparse
import functools
import http.client
import logging
import math
import random
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from .schema import IngestResult, Reading, ReadingBatch

log = logging.getLogger("airmon.simulate")

STEP_S = 5  # the agent's sampling interval
BATCH_SIZE = 1000

_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/utoker/airmon/simulate")

# The evening PM2.5 spike (cooking) starts at 23:30 UTC, early evening in US
# Eastern time, rises for a few minutes, then decays as a purifier clears it.
_SPIKE_START_S = 23 * 3600 + 30 * 60
_SPIKE_RISE_S = 4 * 60
_SPIKE_DECAY_S = 18 * 60

Post = Callable[[ReadingBatch], IngestResult]


def _wave(s: int, period_h: float, peak_h: float = 0.0) -> float:
    """Cosine over period_h hours. With a 24-hour period it peaks daily at
    peak_h:00 UTC."""
    return math.cos(2 * math.pi * (s / 3600 - peak_h) / period_h)


@functools.lru_cache(maxsize=16)
def _spike_peak(day: int) -> float:
    """Different every day, the same on every run."""
    return random.Random(day).uniform(6.0, 28.0)


def _spike(s: int) -> float:
    day, t = divmod(s - _SPIKE_START_S, 86400)
    peak = _spike_peak(day)
    if t < _SPIKE_RISE_S:
        return peak * t / _SPIKE_RISE_S
    return peak * math.exp(-(t - _SPIKE_RISE_S) / _SPIKE_DECAY_S)


def reading_at(s: int) -> Reading:
    """The reading for the slot at epoch second s. The same s always gives
    the same reading, id included."""
    captured_at = datetime.fromtimestamp(s, timezone.utc)
    noise = random.Random(s)
    pm25 = max(
        0.1,
        1.3 + 0.4 * _wave(s, 6.7) + 0.2 * _wave(s, 1.9) + 0.1 * _wave(s, 0.45)
        + _spike(s) + noise.gauss(0, 0.08),
    )
    # Windows shut overnight: CO2 peaks around 11:00 UTC, early morning in
    # US Eastern time. Temperature peaks mid-afternoon there; RH moves the
    # other way.
    co2 = 760 + 320 * _wave(s, 24, 11) + 30 * _wave(s, 3.1) + noise.gauss(0, 2)
    temp_c = 22.3 + 1.1 * _wave(s, 24, 20) + 0.15 * _wave(s, 1.3) + noise.gauss(0, 0.02)
    rh_pct = 52 - 4 * _wave(s, 24, 20) + 1.0 * _wave(s, 5.3) + noise.gauss(0, 0.15)
    return Reading(
        id=uuid.uuid5(_ID_NAMESPACE, captured_at.isoformat()),
        captured_at=captured_at,
        # The SPS30's size bins are cumulative, so PM1 <= PM2.5 <= PM4 <= PM10.
        pm1=round(pm25 * 0.86, 2),
        pm25=round(pm25, 2),
        pm4=round(pm25 * 1.06, 2),
        pm10=round(pm25 * 1.11, 2),
        co2_ppm=max(400, round(co2)),
        temp_c=round(temp_c, 2),
        rh_pct=round(rh_pct, 2),
    )


def post_slots(post: Post, after: int, through: int, batch_size: int = BATCH_SIZE) -> IngestResult:
    """Post the reading for every grid slot in (after, through], newest first.

    Both bounds are multiples of STEP_S. Returns the server's counts, summed.
    """
    inserted = duplicates = 0
    for start in range(through, after, -STEP_S * batch_size):
        stop = max(start - STEP_S * batch_size, after)
        result = post(ReadingBatch(readings=[reading_at(s) for s in range(start, stop, -STEP_S)]))
        inserted += result.inserted
        duplicates += result.duplicates
    return IngestResult(inserted=inserted, duplicates=duplicates, total=inserted + duplicates)


def http_post(url: str) -> Post:
    """Post to the server's API base `url` (like the agent's
    AIRMON_SERVER_URL), the way the agent does."""
    endpoint = url.rstrip("/") + "/readings"

    def post(batch: ReadingBatch) -> IngestResult:
        req = urllib.request.Request(
            endpoint,
            data=batch.model_dump_json().encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return IngestResult.model_validate_json(resp.read())

    return post


def run(
    post: Post,
    days: float,
    follow: bool,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fill `days` of history, then, with `follow`, post each new slot.

    Returns 0 once everything is posted, or 1 if a post fails without
    `follow`. With `follow` it never returns; a failed post is retried on the
    next slot, starting again from the last slot known to be stored.
    """
    posted = int(clock()) // STEP_S * STEP_S - round(days * 86400) // STEP_S * STEP_S
    while True:
        now = int(clock()) // STEP_S * STEP_S
        started = clock()
        try:
            result = post_slots(post, posted, now)
        except (OSError, ValueError, http.client.HTTPException) as e:
            log.warning("posting failed: %s", e)
            if not follow:
                return 1
        else:
            if result.total > 1:
                log.info("posted %d readings in %.1f s: %d new, %d already stored",
                         result.total, clock() - started, result.inserted, result.duplicates)
            posted = now
            if not follow:
                return 0
        sleep(STEP_S - clock() % STEP_S + 0.1)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m app.simulate",
        description="Post made-up readings to an airmon server. Never a real one.",
    )
    p.add_argument("--url", required=True,
                   help="the server's API base, e.g. http://localhost:8000/api")
    p.add_argument("--days", type=float, default=7.0,
                   help="history to fill, in days before now (default 7)")
    p.add_argument("--follow", action="store_true",
                   help="then keep posting a reading every 5 seconds")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(http_post(args.url), args.days, args.follow)


if __name__ == "__main__":
    sys.exit(main())
