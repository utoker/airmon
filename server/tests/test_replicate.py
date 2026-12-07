"""The replicator: which buckets a pass and a backfill push, the watermark,
and the signed requests that carry them.

Most of this runs against a stand-in for the table, or a local HTTP server
playing DynamoDB. The last section writes to DynamoDB Local in the real
wire format and reads it back through the replica. Nothing here contacts
AWS (see conftest.no_real_aws).
"""
import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import dynamo, main, replicate
from app.replicate import ReplicationError
from app.store import HOUR as HOUR_TIER
from app.store import MINUTE, SqliteStore
from test_replica import six_hours  # noqa: F401  (a fixture)

HOUR = timedelta(hours=1)
MIN = timedelta(minutes=1)
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
EVERYTHING = (datetime(1970, 1, 1, tzinfo=timezone.utc), datetime(9999, 1, 1, tzinfo=timezone.utc))


def epoch(t: datetime) -> int:
    return int(t.timestamp())


class FakeTable:
    """Stands in for DynamoWriter, and keeps items by the same rule as its
    conditional write."""

    def __init__(self):
        self.items: dict[tuple[str, int], dict] = {}
        self.puts: list[tuple[str, int]] = []  # every attempt, in order
        self.fail_at: int | None = None  # the put (counting from 0) that fails

    def put(self, item: dict) -> bool:
        if self.fail_at is not None and len(self.puts) >= self.fail_at:
            raise ReplicationError("the network is down")
        key = (item["tier"]["S"], int(item["t"]["N"]))
        self.puts.append(key)
        held = self.items.get(key)
        if held is not None and int(held["n"]["N"]) > int(item["n"]["N"]):
            return False
        self.items[key] = item
        return True

    def n(self, tier: str, start: datetime) -> int | None:
        item = self.items.get((tier, epoch(start)))
        return int(item["n"]["N"]) if item else None

    def starts(self, tier: str) -> list[datetime]:
        return [datetime.fromtimestamp(t, timezone.utc)
                for label, t in sorted(self.items) if label == tier]


@pytest.fixture
def fake_table():
    return FakeTable()


@pytest.fixture
def state(db_file):
    return replicate.State(db_file.parent / "replicator.db")


def no_wait() -> replicate.Pacer:
    return replicate.Pacer(1e9, sleep=lambda s: None)


@pytest.fixture
def replicator(db_file, fake_table, state):
    return replicate.Replicator(SqliteStore(), fake_table, state, pacer=no_wait())


@pytest.fixture
def arrive(add_samples):
    """Raw readings every 5 s from `start`, each stored `delay` after it was
    taken: 0.2 s when all is well, hours when the agent replays a backlog."""

    def add(start: datetime, count: int, delay: timedelta = timedelta(milliseconds=200), **cols):
        add_samples(
            start, count,
            received_at=lambda i: replicate._received(start + timedelta(seconds=5 * i) + delay),
            **cols,
        )

    return add


def minutes(first: datetime, count: int) -> list[datetime]:
    return [first + i * MIN for i in range(count)]


# --- A pass ---------------------------------------------------------------------

def test_the_first_pass_pushes_the_last_hour_and_the_hour_in_progress(
        replicator, fake_table, state, arrive):
    # Readings from 00:00:00 to 02:30:15, and it is now 02:30:20.
    arrive(T0, 1804)
    pushed = replicator.run_pass(T0 + timedelta(hours=2, minutes=30, seconds=20))

    # Completed minutes only: 02:30 is still filling.
    assert fake_table.starts("1m") == minutes(T0 + timedelta(hours=1, minutes=30), 60)
    assert {fake_table.n("1m", m) for m in fake_table.starts("1m")} == {12}
    # Hours: the finished one those minutes touch, and the one in progress.
    assert fake_table.starts("1h") == [T0 + HOUR, T0 + 2 * HOUR]
    assert fake_table.n("1h", T0 + HOUR) == 720
    assert fake_table.n("1h", T0 + 2 * HOUR) == 30 * 12 + 4
    assert (pushed[MINUTE].written, pushed[HOUR_TIER].written) == (60, 2)
    # Everything received before the minute in progress is in the replica.
    assert state.get("received_through") == "2026-11-01T02:30:00.000Z"


def test_the_next_pass_pushes_what_arrived_since(replicator, fake_table, state, arrive):
    arrive(T0, 1804)
    replicator.run_pass(T0 + timedelta(hours=2, minutes=30, seconds=20))
    first_pass = len(fake_table.puts)

    arrive(T0 + timedelta(hours=2, minutes=30, seconds=20), 60)  # five more minutes
    replicator.run_pass(T0 + timedelta(hours=2, minutes=35, seconds=20))

    assert fake_table.starts("1m") == minutes(T0 + timedelta(hours=1, minutes=30), 65)
    assert fake_table.n("1m", T0 + timedelta(hours=2, minutes=30)) == 12  # complete now
    assert fake_table.n("1h", T0 + 2 * HOUR) == 35 * 12 + 4  # the hour grew
    assert state.get("received_through") == "2026-11-01T02:35:00.000Z"
    # It looked back an hour from its watermark and no further.
    again = fake_table.puts[first_pass:]
    assert min(t for tier, t in again if tier == "1m") == epoch(T0 + timedelta(hours=1, minutes=30))


def test_readings_replayed_late_reach_their_old_buckets(replicator, fake_table, arrive):
    # Four hours of readings, but the server was down from 00:10 to 00:12
    # and the agent buffered those two minutes.
    arrive(T0, 120)
    arrive(T0 + 12 * MIN, 4 * 720 - 144)
    replicator.backfill(T0 + 4 * HOUR)
    assert fake_table.n("1m", T0 + 10 * MIN) is None
    assert fake_table.n("1h", T0) == 720 - 24
    before = len(fake_table.puts)

    # The agent replays them four hours after they were taken.
    arrive(T0 + 10 * MIN, 24, delay=timedelta(hours=4, seconds=30))
    replicator.run_pass(T0 + timedelta(hours=4, minutes=15))

    assert fake_table.n("1m", T0 + 10 * MIN) == 12
    assert fake_table.n("1m", T0 + 11 * MIN) == 12
    assert fake_table.n("1h", T0) == 720
    # Found by when they arrived: the buckets around them were left alone.
    again = fake_table.puts[before:]
    assert ("1m", epoch(T0 + 9 * MIN)) not in again
    assert ("1m", epoch(T0 + 12 * MIN)) not in again


def test_a_failed_pass_keeps_its_watermark_and_the_next_one_redoes_it(
        replicator, fake_table, state, arrive):
    arrive(T0, 720)
    replicator.run_pass(T0 + HOUR)
    watermark = state.get("received_through")

    arrive(T0 + HOUR, 120)
    fake_table.fail_at = len(fake_table.puts) + 5
    with pytest.raises(ReplicationError, match="network is down"):
        replicator.run_pass(T0 + HOUR + 10 * MIN)
    assert state.get("received_through") == watermark
    assert fake_table.n("1m", T0 + HOUR + 9 * MIN) is None

    fake_table.fail_at = None
    replicator.run_pass(T0 + HOUR + 10 * MIN)
    assert fake_table.starts("1m") == minutes(T0, 70)
    assert state.get("received_through") == "2026-11-01T01:09:55.200Z"  # the newest arrival


def test_a_pass_with_nothing_new_writes_nothing_and_succeeds(replicator, fake_table, state):
    pushed = replicator.run_pass(T0)
    assert fake_table.puts == []
    assert (pushed[MINUTE].written, pushed[HOUR_TIER].written) == (0, 0)
    # The first pass still records where it started.
    assert state.get("received_through") == "2026-11-01T00:00:00.000Z"


def test_a_clock_that_stepped_back_is_followed_and_the_watermark_stays(
        replicator, fake_table, state, arrive):
    arrive(T0 + 5 * HOUR, 720)
    replicator.run_pass(T0 + 6 * HOUR)
    watermark = state.get("received_through")
    assert watermark == "2026-11-01T06:00:00.000Z"

    # A power cut. The Pi comes back believing it is 02:00, and stores five
    # minutes of readings with that clock, long before the watermark.
    arrive(T0 + 2 * HOUR, 60)
    replicator.run_pass(T0 + timedelta(hours=2, minutes=5, seconds=30))
    assert fake_table.starts("1m")[:5] == minutes(T0 + 2 * HOUR, 5)
    assert fake_table.n("1h", T0 + 2 * HOUR) == 60
    assert state.get("received_through") == watermark  # never backward

    # The clock is corrected, and the watermark moves on from where it was.
    arrive(T0 + 6 * HOUR, 120)
    replicator.run_pass(T0 + 6 * HOUR + 10 * MIN)
    assert state.get("received_through") == "2026-11-01T06:09:55.200Z"
    assert fake_table.n("1m", T0 + 6 * HOUR + 9 * MIN) == 12


def test_a_stored_bucket_with_more_readings_is_kept(replicator, fake_table, arrive):
    arrive(T0, 720)
    # The replica holds 00:59 from a time the Pi had more of it.
    bigger = {"tier": {"S": "1m"}, "t": {"N": str(epoch(T0 + 59 * MIN))}, "n": {"N": "13"}}
    fake_table.items[("1m", epoch(T0 + 59 * MIN))] = bigger
    pushed = replicator.run_pass(T0 + HOUR)
    assert fake_table.items[("1m", epoch(T0 + 59 * MIN))] is bigger
    assert (pushed[MINUTE].written, pushed[MINUTE].kept) == (59, 1)


def test_minute_items_expire_and_hour_items_do_not(db_file, fake_table, state, arrive):
    arrive(T0, 720)
    replicate.Replicator(SqliteStore(), fake_table, state, minute_days=90,
                         pacer=no_wait()).run_pass(T0 + HOUR)
    minute = fake_table.items[("1m", epoch(T0 + 7 * MIN))]
    assert minute["ttl"] == {"N": str(epoch(T0 + 7 * MIN + timedelta(days=90)))}
    assert "ttl" not in fake_table.items[("1h", epoch(T0))]
    # Apart from the expiry time, an item is exactly what the replica reads.
    [point] = SqliteStore().read(MINUTE, T0 + 7 * MIN, T0 + 8 * MIN)
    assert {k: v for k, v in minute.items() if k != "ttl"} == dynamo.to_item(MINUTE, point)


# --- The backfill -----------------------------------------------------------------

def test_a_backfill_pushes_every_bucket_sqlite_serves_newest_first(
        replicator, fake_table, six_hours):  # noqa: F811
    # six_hours: four hours of stored buckets, then two still raw.
    pushed = replicator.backfill(T0 + 6 * HOUR)

    for tier in (MINUTE, HOUR_TIER):
        expected = [dynamo.to_item(tier, p) for p in SqliteStore().read(tier, *EVERYTHING)]
        got = [{k: v for k, v in item.items() if k != "ttl"}
               for (label, _), item in sorted(fake_table.items.items()) if label == tier.label]
        assert got == expected
    assert (pushed[HOUR_TIER].written, pushed[MINUTE].written) == (6, 360)
    # Hours first, then minutes, each from the newest back.
    assert fake_table.puts[:6] == [("1h", epoch(T0 + h * HOUR)) for h in (5, 4, 3, 2, 1, 0)]
    assert fake_table.puts[6:9] == [("1m", epoch(T0 + 6 * HOUR - m * MIN)) for m in (1, 2, 3)]
    assert fake_table.puts[-1] == ("1m", epoch(T0))


def test_a_backfill_includes_the_hour_in_progress_but_not_the_minute(
        replicator, fake_table, arrive):
    arrive(T0, 726)  # the last reading is 01:00:25
    replicator.backfill(T0 + timedelta(hours=1, seconds=30))
    assert fake_table.n("1h", T0 + HOUR) == 6
    assert fake_table.n("1m", T0 + HOUR) is None
    assert len(fake_table.starts("1m")) == 60


def test_a_backfill_skips_minutes_already_past_their_expiry(db_file, fake_table, state, arrive):
    arrive(T0, 27 * 720)
    replicator = replicate.Replicator(SqliteStore(), fake_table, state, minute_days=1,
                                      pacer=no_wait())
    pushed = replicator.backfill(T0 + 27 * HOUR + timedelta(seconds=10))
    # 03:00 expired ten seconds ago. 03:01 has fifty seconds left.
    assert fake_table.starts("1m")[0] == T0 + 3 * HOUR + MIN
    assert (pushed[MINUTE].written, pushed[MINUTE].expired) == (24 * 60 - 1, 1)
    assert pushed[HOUR_TIER].written == 27  # hours are kept forever


def test_an_interrupted_backfill_carries_on_where_it_stopped(
        replicator, fake_table, state, arrive, monkeypatch):
    monkeypatch.setattr(replicate, "_WINDOW", 60)  # an hour of minutes at a time
    arrive(T0, 6 * 720)
    # The 6 hours go through, then 2 windows of minutes and half of a third.
    fake_table.fail_at = 6 + 150
    with pytest.raises(ReplicationError):
        replicator.backfill(T0 + 6 * HOUR)
    assert state.get("backfill_1m") == (T0 + 4 * HOUR).isoformat()

    fake_table.fail_at = None
    fake_table.puts.clear()
    replicator.backfill(T0 + 6 * HOUR + 20 * MIN)
    # Only what was left: the minutes before 04:00. The hours are not redone.
    assert sorted(fake_table.puts) == [("1m", epoch(m)) for m in minutes(T0, 240)]
    assert fake_table.starts("1m") == minutes(T0, 360)
    # Finished, so nothing is left to carry on from.
    assert state.get("backfill_1m") is None and state.get("backfill_1h") is None


def test_restart_forgets_an_interrupted_backfill(replicator, fake_table, state, arrive, monkeypatch):
    monkeypatch.setattr(replicate, "_WINDOW", 60)
    arrive(T0, 3 * 720)
    fake_table.fail_at = 3 + 90
    with pytest.raises(ReplicationError):
        replicator.backfill(T0 + 3 * HOUR)

    fake_table.fail_at = None
    fake_table.puts.clear()
    replicator.backfill(T0 + 3 * HOUR, restart=True)
    assert len(fake_table.puts) == 3 + 180


def test_a_backfill_leaves_what_arrives_afterwards_to_the_passes(
        replicator, fake_table, state, arrive):
    arrive(T0, 720)
    # No pass has run yet. The backfill records where the passes start.
    replicator.backfill(T0 + HOUR)
    assert state.get("received_through") == "2026-11-01T01:00:00.000Z"

    # The timer is enabled much later. Its first pass still reaches back to
    # everything that arrived after the backfill began.
    arrive(T0 + HOUR, 5 * 720)
    replicator.run_pass(T0 + 6 * HOUR)
    assert fake_table.starts("1m") == minutes(T0, 360)

    # A second backfill does not move the watermark.
    replicator.backfill(T0 + 6 * HOUR)
    assert state.get("received_through") == "2026-11-01T05:59:55.200Z"


def test_a_backfill_of_an_empty_database_does_nothing(replicator, fake_table):
    pushed = replicator.backfill(T0)
    assert fake_table.puts == []
    assert (pushed[HOUR_TIER].written, pushed[MINUTE].written) == (0, 0)


# --- Pacing -----------------------------------------------------------------------

def test_the_pacer_spaces_writes_out_and_does_not_save_up_idle_time():
    clock = [100.0]
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    pacer = replicate.Pacer(10, clock=lambda: clock[0], sleep=sleep)
    for _ in range(5):
        pacer.wait()
    assert slept == pytest.approx([0.1] * 4)  # the first goes at once

    clock[0] += 60  # a minute of nothing
    slept.clear()
    for _ in range(3):
        pacer.wait()
    assert slept == pytest.approx([0.1] * 2)  # not three at once


def test_a_rate_of_zero_is_refused():
    with pytest.raises(ReplicationError):
        replicate.Pacer(0)


# --- Signing ----------------------------------------------------------------------

@pytest.mark.parametrize("url,host", [
    ("https://dynamodb.us-east-1.amazonaws.com/", "dynamodb.us-east-1.amazonaws.com"),
    ("http://localhost:8001/", "localhost:8001"),
])
def test_the_signature_is_the_one_botocore_makes(url, host):
    """botocore is AWS's own signer. It is only installed for tests; the Pi
    signs with replicate.signed_headers alone."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    body = json.dumps({"TableName": "airmon-replica", "Item": {"n": {"N": "12"}}}).encode()
    target = "DynamoDB_20120810.PutItem"
    key_id, secret = "made-up-key-id", "made-up/secret+key"
    request = AWSRequest(method="POST", url=url, data=body, headers={
        "Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": target})
    SigV4Auth(Credentials(key_id, secret), "dynamodb", "us-east-1").add_auth(request)

    when = datetime.strptime(request.headers["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(
        tzinfo=timezone.utc)
    ours = replicate.signed_headers(host, target, body, when, "us-east-1", key_id, secret)
    assert ours["authorization"] == request.headers["Authorization"]
    assert ours["x-amz-date"] == request.headers["X-Amz-Date"]


def test_the_signature_covers_the_body_and_the_time():
    args = ("localhost:8001", "DynamoDB_20120810.PutItem")
    key = ("us-east-1", "test", "secret")
    one = replicate.signed_headers(*args, b"{}", T0, *key)["authorization"]
    assert replicate.signed_headers(*args, b"{}", T0, *key)["authorization"] == one
    assert replicate.signed_headers(*args, b"{ }", T0, *key)["authorization"] != one
    assert replicate.signed_headers(*args, b"{}", T0 + MIN, *key)["authorization"] != one
    assert "secret" not in one


# --- The writer, against a local server playing DynamoDB ---------------------------

OK = (200, {})
THROTTLED = (400, {"__type": "com.amazonaws.dynamodb.v20120810#ProvisionedThroughputExceededException",
                   "message": "The level of configured provisioned throughput for the table was exceeded."})
KEPT = (400, {"__type": "com.amazonaws.dynamodb.v20120810#ConditionalCheckFailedException",
              "message": "The conditional request failed"})
DENIED = (400, {"__type": "com.amazon.coral.service#AccessDeniedException",
                "Message": "User is not authorized to perform: dynamodb:PutItem"})
BROKEN = (500, {"__type": "com.amazonaws.dynamodb.v20120810#InternalServerError", "message": "oops"})
DROP = "hang up without answering"
SECRET = "not-a-real-secret-key"
ITEM = {"tier": {"S": "1m"}, "t": {"N": "1793491200"}, "n": {"N": "12"},
        "pm25": {"L": [{"N": "1.5"}, {"N": "1"}, {"N": "2"}]}}


class FakeDynamoDB:
    """Answers each POST with the next scripted answer, and keeps what it
    was sent."""

    def __init__(self):
        self.answers: list = []
        self.requests: list[tuple[dict, dict]] = []  # (headers, body)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # keep the connection open, as AWS does

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append(({k.lower(): v for k, v in self.headers.items()},
                                       json.loads(body)))
                answer = outer.answers.pop(0)
                if answer == DROP:
                    self.close_connection = True
                    return
                status, payload = answer
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/x-amz-json-1.0")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def aws():
    server = FakeDynamoDB()
    yield server
    server.stop()


@pytest.fixture
def waits():
    return []


@pytest.fixture
def writer(aws, waits):
    w = replicate.DynamoWriter("airmon-test", "us-east-1", "test", SECRET,
                               endpoint=aws.endpoint, sleep=waits.append)
    yield w
    w.close()


def test_a_put_is_a_signed_conditional_putitem(aws, writer):
    aws.answers = [OK]
    assert writer.put(ITEM) is True

    [(headers, body)] = aws.requests
    assert headers["x-amz-target"] == "DynamoDB_20120810.PutItem"
    assert headers["content-type"] == "application/x-amz-json-1.0"
    assert headers["host"] == aws.endpoint.removeprefix("http://")
    date = headers["x-amz-date"][:8]
    assert headers["authorization"].startswith(
        f"AWS4-HMAC-SHA256 Credential=test/{date}/us-east-1/dynamodb/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-date;x-amz-target, Signature=")
    assert body == {
        "TableName": "airmon-test",
        "Item": ITEM,
        "ConditionExpression": "attribute_not_exists(#t) OR #n <= :n",
        "ExpressionAttributeNames": {"#t": "t", "#n": "n"},
        "ExpressionAttributeValues": {":n": {"N": "12"}},
    }
    # The secret key signs the request and is never sent.
    assert SECRET not in json.dumps([headers, body])


def test_a_refused_condition_means_the_stored_bucket_was_kept(aws, writer, waits):
    aws.answers = [KEPT]
    assert writer.put(ITEM) is False
    assert len(aws.requests) == 1 and waits == []


def test_a_throttled_write_is_tried_again_after_a_growing_wait(aws, writer, waits, caplog):
    aws.answers = [THROTTLED, THROTTLED, OK]
    with caplog.at_level(logging.WARNING, logger="airmon.server.replicate"):
        assert writer.put(ITEM) is True
    assert len(aws.requests) == 3
    assert 0.5 <= waits[0] <= 0.625 and 1.0 <= waits[1] <= 1.25
    # Each retry leaves a line in the journal.
    assert caplog.text.count("ProvisionedThroughputExceededException") == 2


def test_a_server_error_and_a_dropped_connection_are_tried_again(aws, writer, waits):
    aws.answers = [BROKEN, DROP, OK, OK]
    assert writer.put(ITEM) is True
    assert len(aws.requests) == 3 and len(waits) == 2
    # The connection that replaced the dropped one is good for the next write.
    assert writer.put(ITEM) is True


def test_a_write_that_stays_throttled_gives_up(aws, writer, waits):
    aws.answers = [THROTTLED] * 6
    with pytest.raises(ReplicationError, match="ProvisionedThroughputExceededException"):
        writer.put(ITEM)
    assert len(aws.requests) == 6 and len(waits) == 5
    assert sum(waits) >= 15  # about 15 seconds of patience


def test_a_refused_key_fails_at_once_and_says_why(aws, writer, waits):
    aws.answers = [DENIED]
    with pytest.raises(ReplicationError) as failure:
        writer.put(ITEM)
    assert len(aws.requests) == 1 and waits == []
    assert "AccessDeniedException" in str(failure.value)
    assert "not authorized to perform: dynamodb:PutItem" in str(failure.value)
    assert SECRET not in str(failure.value)


def test_nothing_listening_fails_after_the_retries(aws, waits):
    aws.stop()  # the port is closed now
    writer = replicate.DynamoWriter("airmon-test", "us-east-1", "test", SECRET,
                                    endpoint=aws.endpoint, sleep=waits.append)
    with pytest.raises(ReplicationError, match="ConnectionRefusedError"):
        writer.put(ITEM)
    assert len(waits) == 5


# --- Configuration and the command line --------------------------------------------

@pytest.fixture
def replicator_env(monkeypatch, db_file, aws):
    """The environment the unit gives the replicator, pointed at the local
    server."""
    monkeypatch.setenv("AIRMON_DYNAMODB_TABLE", "airmon-test")
    monkeypatch.setenv("AIRMON_DYNAMODB_ENDPOINT", aws.endpoint)
    monkeypatch.delenv("AIRMON_REPLICA_STATE", raising=False)
    monkeypatch.delenv("AIRMON_TIER_MINUTE_DAYS", raising=False)
    return aws


def test_a_pass_from_the_command_line(replicator_env, db_file, arrive):
    now = datetime.now(timezone.utc)
    arrive(now - 10 * MIN, 120)
    replicator_env.answers = [OK] * 20
    assert replicate.main(["--rate", "1000"]) == 0

    tiers = [body["Item"]["tier"]["S"] for _, body in replicator_env.requests]
    # Ten minutes of readings: ten completed minutes, or eleven if the
    # clock crossed a minute on the way here.
    assert 10 <= tiers.count("1m") <= 11 and 1 <= tiers.count("1h") <= 2
    # The state file sits next to server.db unless told otherwise.
    assert replicate.State(db_file.parent / "replicator.db").get("received_through")


def test_a_backfill_from_the_command_line(replicator_env, arrive, monkeypatch):
    monkeypatch.setenv("AIRMON_TIER_MINUTE_DAYS", "30")
    now = datetime.now(timezone.utc)
    arrive(now - 10 * MIN, 120)
    replicator_env.answers = [OK] * 20
    assert replicate.main(["--backfill", "--rate", "1000"]) == 0

    minute_items = [body["Item"] for _, body in replicator_env.requests
                    if body["Item"]["tier"]["S"] == "1m"]
    assert 10 <= len(minute_items) <= 11
    assert all(int(i["ttl"]["N"]) == int(i["t"]["N"]) + 30 * 86400 for i in minute_items)


def test_a_failed_pass_exits_1_and_logs_the_reason(replicator_env, db_file, arrive, caplog):
    arrive(datetime.now(timezone.utc) - 10 * MIN, 120)
    replicator_env.answers = [DENIED]
    with caplog.at_level(logging.ERROR, logger="airmon.server.replicate"):
        assert replicate.main(["--rate", "1000"]) == 1
    assert "AccessDeniedException" in caplog.text
    assert replicate.State(db_file.parent / "replicator.db").get("received_through") is None


@pytest.mark.parametrize("missing", ["AIRMON_DYNAMODB_TABLE", "AWS_SECRET_ACCESS_KEY"])
def test_a_missing_setting_is_named(replicator_env, monkeypatch, caplog, missing):
    monkeypatch.delenv(missing)
    with caplog.at_level(logging.ERROR, logger="airmon.server.replicate"):
        assert replicate.main([]) == 1
    assert f"not set: {missing}" in caplog.text
    assert replicator_env.requests == []


def test_restart_needs_backfill(capsys):
    with pytest.raises(SystemExit):
        replicate.main(["--restart"])
    assert "--restart only applies to --backfill" in capsys.readouterr().err


def test_the_replicator_runs_without_boto3(tmp_path):
    """The Pi's server venv has FastAPI and pydantic and no AWS library, and
    its deploy installs nothing."""
    code = textwrap.dedent("""
        import sys
        sys.modules["boto3"] = sys.modules["botocore"] = None  # importing either now fails
        from app import db, replicate
        db.init_db()
        assert replicate.main([]) == 1  # no table or key configured: refuses, cleanly
        writer = replicate.DynamoWriter("t", "us-east-1", "id", "secret")
        assert writer._host == "dynamodb.us-east-1.amazonaws.com" and writer._https
    """)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIRMON_", "AWS_"))}
    env["AIRMON_DB_PATH"] = str(tmp_path / "server.db")
    server_dir = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, "-W", "ignore", "-c", code], cwd=server_dir,
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "not set: AIRMON_DYNAMODB_TABLE, AWS_REGION, AWS_ACCESS_KEY_ID" in result.stderr


# --- The real wire format, on DynamoDB Local ----------------------------------------

@pytest.fixture
def local_writer(dynamodb_endpoint, table):
    # The key and region the other fixtures use: DynamoDB Local keeps a
    # separate set of tables for each.
    w = replicate.DynamoWriter(table, "us-east-1", "test", "test", endpoint=dynamodb_endpoint)
    yield w
    w.close()


@pytest.fixture
def stored(dynamodb, table):
    """The item the table holds for a bucket."""

    def get(tier: str, start: datetime) -> dict | None:
        return dynamodb.get_item(
            TableName=table, ConsistentRead=True,
            Key={"tier": {"S": tier}, "t": {"N": str(epoch(start))}},
        ).get("Item")

    return get


def test_dynamodb_only_replaces_a_bucket_that_counts_no_more_readings(local_writer, stored):
    def item(n: int, pm25: str) -> dict:
        return {"tier": {"S": "1m"}, "t": {"N": str(epoch(T0))}, "n": {"N": str(n)},
                "pm25": {"L": [{"N": pm25}, {"N": pm25}, {"N": pm25}]}}

    assert local_writer.put(item(10, "1")) is True     # new
    assert local_writer.put(item(12, "2")) is True     # more readings
    assert local_writer.put(item(11, "3")) is False    # fewer: the stored one stays
    assert stored("1m", T0) == item(12, "2")
    assert local_writer.put(item(12, "4")) is True     # as many: replaced
    assert stored("1m", T0) == item(12, "4")
    # Another bucket is not in the way.
    assert local_writer.put({**item(1, "5"), "t": {"N": str(epoch(T0 + MIN))}}) is True


def test_a_backfill_and_a_pass_give_the_replica_what_the_pi_serves(
        client, dynamodb, table, local_writer, state, stored, six_hours, arrive):  # noqa: F811
    replicator = replicate.Replicator(SqliteStore(), local_writer, state, pacer=no_wait())
    replicator.backfill(T0 + 6 * HOUR)
    # Then the agent replays a minute it had buffered, and an hour goes by.
    arrive(T0 + 5 * HOUR + 30 * MIN, 12, delay=timedelta(minutes=45), pm25=40.5)
    arrive(T0 + 6 * HOUR, 720)
    replicator.run_pass(T0 + 7 * HOUR + timedelta(seconds=20))

    with TestClient(main.create_app(dynamo.DynamoStore(table, dynamodb))) as replica:
        for resolution in ("1m", "1h"):
            params = {"since": T0.isoformat(), "until": (T0 + 7 * HOUR).isoformat(),
                      "resolution": resolution}
            from_pi = client.get("/api/readings", params=params)
            from_replica = replica.get("/api/readings", params=params)
            assert from_pi.status_code == from_replica.status_code == 200
            assert from_pi.json()["count"] == (420 if resolution == "1m" else 7)
            # Same buckets, same keys in the same order, every float identical.
            assert from_replica.text == from_pi.text
    # The replayed minute arrived on top of the one the backfill pushed.
    assert stored("1m", T0 + 5 * HOUR + 30 * MIN)["n"] == {"N": "24"}
    assert stored("1m", T0)["ttl"] == {"N": str(epoch(T0 + timedelta(days=90)))}
    assert "ttl" not in stored("1h", T0)
