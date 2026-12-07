#!/usr/bin/env python3
"""Push the Pi's minute and hour buckets to the cloud replica's DynamoDB table.

    python -m app.replicate               one pass; a systemd timer runs it every 5 minutes
    python -m app.replicate --backfill    push everything the Pi holds (run once, by hand)

A pass finds the buckets that gained readings since the last pass that
succeeded, and writes each one with a PutItem. It pushes completed minutes,
and hours including the one in progress, so the replica's 7-day view does not
trail by up to an hour. A pass that finds nothing new also exits 0.

Never lose a bucket, never shrink one:

- The watermark is the newest `received_at` whose buckets AWS has confirmed.
  It moves only after every write of a pass succeeded, so a failed pass is
  simply done again. It follows when a reading arrived, not when it was
  taken, so readings the agent replays hours late still mark their old
  buckets as changed.
- Each write is conditional: it only replaces a stored bucket that counts no
  more readings than the new one. That is rollup._upsert's rule, and it
  makes every write safe to repeat.

The Pi's server venv has no boto3 (its deploy installs nothing), so requests
are signed here with the standard library. This module reads server.db and
never writes to it; its own state is a small SQLite file next to it.

Config:
    AIRMON_DYNAMODB_TABLE        the replica's table (required)
    AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
                                 the replicator's own key: it may write items
                                 to that table and nothing else (required)
    AWS_REGION or AWS_DEFAULT_REGION   (required)
    AIRMON_DB_PATH               server.db
    AIRMON_REPLICA_STATE         state file, default replicator.db next to server.db
    AIRMON_TIER_MINUTE_DAYS      minute items expire after this, default 90;
                                 keep it equal to the maintenance job's
    AIRMON_DYNAMODB_ENDPOINT     DynamoDB Local, for tests; leave unset on the Pi
    AIRMON_LOG_LEVEL             default INFO

The unit and its timer live in the homelab repo (airmon-replicator.*).
"""
import argparse
import hashlib
import hmac
import http.client
import json
import logging
import os
import random
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Protocol
from urllib.parse import urlsplit

from . import db, rollup
from .dynamo import to_item
from .schema import AggregatePoint
from .store import HOUR, MINUTE, ReadingStore, SqliteStore, Tier

log = logging.getLogger("airmon.server.replicate")

# The table is provisioned for 25 writes a second (the always-free
# allowance) and a bucket costs one. 15 leaves room for a pass and a
# backfill to overlap.
WRITES_PER_SECOND = 15.0

# Every pass looks again at what arrived in the hour before its watermark,
# and pushes those buckets again. That covers three things a bare watermark
# would miss: a reading stored while the pass was running, the minute that
# was still in progress, and readings stored on a clock that ran behind (the
# Pi has no clock battery, so after a power cut its clock restarts from a
# saved time until the network corrects it).
OVERLAP = timedelta(hours=1)

# Buckets read from SQLite at a time: a day of minutes.
_WINDOW = 1440

_WATERMARK = "received_through"


class ReplicationError(Exception):
    """The replica could not be written, or the replicator is misconfigured."""


# --- DynamoDB over HTTPS, signed with the standard library ---------------------

_SERVICE = "dynamodb"
_CONTENT_TYPE = "application/x-amz-json-1.0"
_PUT_ITEM = "DynamoDB_20120810.PutItem"

# Tried again after a wait: these errors, any 5xx, and a failed connection.
_RETRYABLE = frozenset({
    "ProvisionedThroughputExceededException", "ThrottlingException", "RequestLimitExceeded",
})
_ATTEMPTS = 6
_FIRST_WAIT_S = 0.5  # doubles each time: about 15 seconds over all attempts
_TIMEOUT_S = 10


def signed_headers(host: str, target: str, body: bytes, when: datetime,
                   region: str, access_key: str, secret_key: str) -> dict[str, str]:
    """The headers for a DynamoDB request (a POST to /), with the
    Authorization header AWS Signature Version 4 asks for.

    The signature covers the body's hash and all four other headers, so
    the request must be sent with exactly these values.
    """
    amz_date = when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    headers = {
        "content-type": _CONTENT_TYPE,
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-target": target,
    }
    names = ";".join(sorted(headers))
    canonical_request = "\n".join([
        "POST",
        "/",
        "",  # no query string
        "".join(f"{name}:{headers[name]}\n" for name in sorted(headers)),
        names,
        hashlib.sha256(body).hexdigest(),
    ])
    scope = f"{date}/{region}/{_SERVICE}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    key = f"AWS4{secret_key}".encode()
    for part in (date, region, _SERVICE, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={names}, Signature={signature}"
    )
    return headers


class BucketWriter(Protocol):
    def put(self, item: dict) -> bool:
        """Write one bucket's item (dynamo.to_item's format) unless the
        table already holds that bucket with more readings. True if it was
        written, False if the stored one was kept. Raises ReplicationError
        if the write could not be made."""
        ...


class DynamoWriter:
    """Conditional PutItems to the replica's table, over one kept-open
    connection."""

    def __init__(self, table: str, region: str, access_key: str, secret_key: str,
                 endpoint: str | None = None, sleep=time.sleep):
        self._table = table
        self._region = region
        self._access_key = access_key
        self._secret_key = secret_key
        url = urlsplit(endpoint or f"https://dynamodb.{region}.amazonaws.com")
        self._https = url.scheme == "https"
        self._host = url.netloc  # with the port, if the endpoint names one
        self._sleep = sleep
        self._conn: http.client.HTTPConnection | None = None

    @classmethod
    def from_env(cls) -> "DynamoWriter":
        table = os.environ.get("AIRMON_DYNAMODB_TABLE")
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        access_key = os.environ.get("AWS_ACCESS_KEY_ID")
        secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
        missing = [name for name, value in (
            ("AIRMON_DYNAMODB_TABLE", table),
            ("AWS_REGION", region),
            ("AWS_ACCESS_KEY_ID", access_key),
            ("AWS_SECRET_ACCESS_KEY", secret_key),
        ) if not value]
        if missing:
            raise ReplicationError(f"not set: {', '.join(missing)}")
        return cls(table, region, access_key, secret_key,
                   os.environ.get("AIRMON_DYNAMODB_ENDPOINT") or None)

    def put(self, item: dict) -> bool:
        request = {
            "TableName": self._table,
            "Item": item,
            # A new bucket, or one that counts at least as many readings as
            # the stored one. Equal counts replace, as in rollup._upsert.
            "ConditionExpression": "attribute_not_exists(#t) OR #n <= :n",
            "ExpressionAttributeNames": {"#t": "t", "#n": "n"},
            "ExpressionAttributeValues": {":n": item["n"]},
        }
        problem = ""
        for attempt in range(_ATTEMPTS):
            if attempt:
                # Up to 25% longer, so a pass and a backfill that were
                # throttled together don't come back together.
                wait = _FIRST_WAIT_S * 2 ** (attempt - 1) * (1 + random.random() / 4)
                log.warning("PutItem failed (%s); trying again in %.1f s", problem, wait)
                self._sleep(wait)
            try:
                status, answer = self._post(_PUT_ITEM, request)
            except (OSError, http.client.HTTPException) as e:
                problem = f"{type(e).__name__}: {e}"
                continue
            if status == 200:
                return True
            error = str(answer.get("__type", "")).rpartition("#")[2]
            if error == "ConditionalCheckFailedException":
                return False
            message = str(answer.get("message") or answer.get("Message") or "")
            problem = f"HTTP {status} {error} {message[:300]}".rstrip()
            if status < 500 and error not in _RETRYABLE:
                break  # bad key, no permission, wrong clock: waiting won't help
        raise ReplicationError(f"PutItem to {self._table} failed: {problem}")

    def _post(self, target: str, payload: dict) -> tuple[int, dict]:
        body = json.dumps(payload, separators=(",", ":")).encode()
        # Signed again on every attempt: a signature is only good for a few
        # minutes after its timestamp.
        headers = signed_headers(self._host, target, body, datetime.now(timezone.utc),
                                 self._region, self._access_key, self._secret_key)
        try:
            if self._conn is None:
                connection = (http.client.HTTPSConnection if self._https
                              else http.client.HTTPConnection)
                self._conn = connection(self._host, timeout=_TIMEOUT_S)
            self._conn.request("POST", "/", body=body, headers=headers)
            response = self._conn.getresponse()
            data = response.read()
        except (OSError, http.client.HTTPException):
            self.close()  # the next attempt opens a new connection
            raise
        try:
            answer = json.loads(data) if data else {}
        except ValueError:
            answer = {}
        return response.status, answer if isinstance(answer, dict) else {}

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class Pacer:
    """Spaces calls out so that no more than `per_second` start in a second."""

    def __init__(self, per_second: float, clock=time.monotonic, sleep=time.sleep):
        if per_second <= 0:
            raise ReplicationError("the write rate must be above zero")
        self._interval = 1.0 / per_second
        self._clock = clock
        self._sleep = sleep
        self._next = clock()

    def wait(self) -> None:
        delay = self._next - self._clock()
        if delay > 0:
            self._sleep(delay)
        # Time spent idle is not saved up for a burst later.
        self._next = max(self._next, self._clock()) + self._interval


# --- The replicator's own state --------------------------------------------------

class State:
    """A few named values in a SQLite file of the replicator's own: the
    watermark, and how far a backfill has got. A pass and a backfill can run
    at the same time, and SQLite keeps their writes apart."""

    def __init__(self, path: Path):
        self._path = path
        with closing(self._connect()) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )

    @classmethod
    def from_env(cls) -> "State":
        path = os.environ.get("AIRMON_REPLICA_STATE")
        return cls(Path(path) if path else db.db_path().parent / "replicator.db")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def get(self, key: str) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete(self, key: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM state WHERE key = ?", (key,))


# --- What to push ------------------------------------------------------------------

def _received(t: datetime) -> str:
    """t in the text server.db writes for `received_at` (UTC, milliseconds,
    Z), so the two compare as strings."""
    t = t.astimezone(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _changed_minutes(since_received: str) -> tuple[list[datetime], str | None]:
    """The minutes holding a raw reading that arrived at or after
    `since_received`, oldest first, and the newest arrival among them."""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT strftime('{rollup._MINUTE_FMT}', captured_at) AS minute, "
            "       MAX(received_at) "
            "FROM readings WHERE received_at >= ? "
            "GROUP BY minute ORDER BY minute",
            (since_received,),
        ).fetchall()
    minutes = [datetime.fromisoformat(minute) for minute, _ in rows]
    return minutes, max((received for _, received in rows), default=None)


def _oldest_bucket(tier: Tier) -> datetime | None:
    """The hour holding the oldest bucket SQLite can serve for this tier,
    stored or still raw. None when there is nothing."""
    table = "readings_minute" if tier == MINUTE else "readings_hour"
    with db.connect() as conn:
        firsts = [
            conn.execute(f"SELECT MIN(bucket_start) FROM {table}").fetchone()[0],
            conn.execute("SELECT MIN(captured_at) FROM readings").fetchone()[0],
        ]
    firsts = [datetime.fromisoformat(first) for first in firsts if first is not None]
    return rollup.hour_floor(min(firsts)) if firsts else None


@dataclass
class Pushed:
    written: int = 0
    # The replica already held the bucket with more readings.
    kept: int = 0
    # Minute buckets past their expiry time, which DynamoDB would delete.
    expired: int = 0

    def __str__(self) -> str:
        text = f"{self.written} written"
        if self.kept:
            text += f", {self.kept} kept (the replica counts more readings)"
        if self.expired:
            text += f", {self.expired} skipped as expired"
        return text


class Replicator:
    def __init__(self, store: ReadingStore, writer: BucketWriter, state: State,
                 minute_days: int = 90, pacer: Pacer | None = None):
        self._store = store
        self._writer = writer
        self._state = state
        self._minute_ttl_s = minute_days * 86400
        self._pacer = pacer or Pacer(WRITES_PER_SECOND)

    @classmethod
    def from_env(cls, writes_per_second: float = WRITES_PER_SECOND) -> "Replicator":
        return cls(
            SqliteStore(),
            DynamoWriter.from_env(),
            State.from_env(),
            minute_days=int(os.environ.get("AIRMON_TIER_MINUTE_DAYS", "90")),
            pacer=Pacer(writes_per_second),
        )

    def run_pass(self, now: datetime | None = None) -> dict[Tier, Pushed]:
        """Push the buckets that changed since the last pass that succeeded.

        Raises if a write fails. The watermark then stays where it was, and
        the next pass pushes the same buckets again.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        # The start of the minute in progress, which is not pushed yet.
        cutoff = now.replace(second=0, microsecond=0)
        stored = self._state.get(_WATERMARK)
        # On the first pass ever there is nothing to resume from: start at
        # now. Everything older is the backfill's.
        watermark = stored or _received(cutoff)
        # If the clock is behind the watermark it has stepped back; readings
        # are being stored with that clock, so look back from it instead.
        since = datetime.fromisoformat(min(watermark, _received(cutoff))) - OVERLAP
        minutes, newest = _changed_minutes(_received(since))

        hours = sorted({rollup.hour_floor(minute) for minute in minutes})
        pushed = {
            MINUTE: self._push(MINUTE, self._read(MINUTE, [m for m in minutes if m < cutoff]), now),
            HOUR: self._push(HOUR, self._read(HOUR, hours), now),
        }

        # Every write is confirmed, so the watermark can move: forward only,
        # and never into the minute in progress, whose readings have not
        # been pushed as a minute bucket.
        if newest is not None:
            watermark = max(watermark, min(newest, _received(cutoff)))
        if watermark != stored:
            self._state.set(_WATERMARK, watermark)
        log.info("pass done. 1m: %s. 1h: %s. Readings received through %s are in the replica.",
                 pushed[MINUTE], pushed[HOUR], watermark)
        return pushed

    def backfill(self, now: datetime | None = None, restart: bool = False) -> dict[Tier, Pushed]:
        """Push every bucket SQLite holds, newest first: hours, then minutes.

        Progress is saved after each window, so a run that is interrupted
        carries on from there when started again. `restart` forgets that
        progress. Raises if a write fails.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        cutoff = now.replace(second=0, microsecond=0)
        # A pass picks up whatever arrives from here on, whether the timer
        # is already running or is enabled later.
        if self._state.get(_WATERMARK) is None:
            self._state.set(_WATERMARK, _received(cutoff))

        # Each tier's saved value is the start of the oldest window pushed so
        # far; what is left lies below it.
        keys = {tier: f"backfill_{tier.label}" for tier in (HOUR, MINUTE)}
        if restart:
            for key in keys.values():
                self._state.delete(key)

        pushed = {}
        for tier, newest_end in (
            (HOUR, rollup.hour_floor(now) + timedelta(hours=1)),  # the hour in progress too
            (MINUTE, cutoff),
        ):
            saved = self._state.get(keys[tier])
            upper = datetime.fromisoformat(saved) if saved else newest_end
            lower = _oldest_bucket(tier)
            if lower is not None and tier == MINUTE:
                # Older minutes are past their expiry time.
                lower = max(lower, rollup.hour_floor(now - timedelta(seconds=self._minute_ttl_s)))
            if lower is None:
                log.info("backfill %s: no buckets", tier.label)
            elif upper <= lower:
                log.info("backfill %s: already pushed by the run this one carries on", tier.label)
            else:
                log.info("backfill %s: %s %s, down to %s", tier.label,
                         "carrying on below" if saved else "from",
                         upper.isoformat(), lower.isoformat())

            total = Pushed()
            step = _WINDOW * timedelta(seconds=tier.bucket_seconds)
            while lower is not None and upper > lower:
                since = max(lower, upper - step)
                points = self._store.read(tier, since, upper)
                window = self._push(tier, reversed(points), now)
                upper = since
                self._state.set(keys[tier], upper.isoformat())
                total.written += window.written
                total.kept += window.kept
                total.expired += window.expired
                log.info("backfill %s: back to %s (%s so far)", tier.label, upper.isoformat(), total)
            pushed[tier] = total

        # Both tiers are through, so the next backfill starts from scratch.
        for key in keys.values():
            self._state.delete(key)
        log.info("backfill done. 1h: %s. 1m: %s.", pushed[HOUR], pushed[MINUTE])
        return pushed

    def _read(self, tier: Tier, starts: list[datetime]) -> Iterator[AggregatePoint]:
        """The store's buckets that start at `starts` (sorted), read a
        window at a time."""
        wanted = {start.isoformat() for start in starts}
        step = _WINDOW * timedelta(seconds=tier.bucket_seconds)
        i = 0
        while i < len(starts):
            until = starts[i] + step
            for point in self._store.read(tier, starts[i], until):
                if point.captured_at in wanted:
                    yield point
            while i < len(starts) and starts[i] < until:
                i += 1

    def _push(self, tier: Tier, points: Iterable[AggregatePoint], now: datetime) -> Pushed:
        pushed = Pushed()
        now_s = int(now.timestamp())
        for point in points:
            item = to_item(tier, point)
            if tier == MINUTE:
                # DynamoDB deletes a minute item after this time, mirroring
                # the Pi's minute retention. Hour items are kept.
                expires = int(item["t"]["N"]) + self._minute_ttl_s
                if expires <= now_s:
                    pushed.expired += 1
                    continue
                item["ttl"] = {"N": str(expires)}
            self._pacer.wait()
            if self._writer.put(item):
                pushed.written += 1
            else:
                pushed.kept += 1
        return pushed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Push minute and hour buckets to the cloud replica's DynamoDB table.")
    parser.add_argument("--backfill", action="store_true",
                        help="push every bucket the Pi holds, newest first, "
                             "carrying on from where an interrupted backfill stopped")
    parser.add_argument("--restart", action="store_true",
                        help="with --backfill: start again from now")
    parser.add_argument("--rate", type=float, default=WRITES_PER_SECOND, metavar="N",
                        help="writes a second at most (default %(default)g; "
                             "the table is provisioned for 25)")
    args = parser.parse_args(argv)
    if args.restart and not args.backfill:
        parser.error("--restart only applies to --backfill")

    logging.basicConfig(
        level=os.environ.get("AIRMON_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        replicator = Replicator.from_env(args.rate)
        if args.backfill:
            replicator.backfill(restart=args.restart)
        else:
            replicator.run_pass()
    except (ReplicationError, sqlite3.Error) as e:
        log.error("%s: %s", type(e).__name__, e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
