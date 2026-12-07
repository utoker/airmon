"""Shared fixtures: a fresh server.db per test, a way to fill it, and the
read API over each store."""
import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app import db, dynamo, purifier
from app.main import app, create_app
from app.store import HOUR, MINUTE, SqliteStore
from app.tx import transaction


@pytest.fixture(autouse=True)
def no_real_aws(monkeypatch):
    """This machine may hold a real AWS session. No test may use it: with
    made-up credentials in the environment, a client that somehow pointed at
    AWS would be refused."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    for var in ("AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_REGION"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "server.db"
    monkeypatch.setenv("AIRMON_DB_PATH", str(path))
    db.init_db()
    return path


@pytest.fixture
def conn(db_file):
    with db.connect() as c:
        yield c


@pytest.fixture
def client(db_file):
    # Boosts live in module state, so don't let one leak between tests.
    purifier._boost_until.clear()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def add_samples(conn):
    """Insert raw rows the way POST /api/readings stores them.

    `count` rows, `step_s` apart, starting at `start` (an aware UTC datetime).
    pm25 is the row's index unless overridden, so a bucket's average tells you
    exactly which rows went into it. Other columns take a constant, or a
    function of the index.
    """

    def add(start: datetime, count: int, step_s: float = 5.0, **cols) -> None:
        cols.setdefault("pm25", float)
        names = ["id", "captured_at", *cols]
        rows = []
        for i in range(count):
            t = start + timedelta(seconds=i * step_s)
            vals = [v(i) if callable(v) else v for v in cols.values()]
            rows.append((str(uuid.uuid4()), t.isoformat(), *vals))
        with transaction(conn):
            conn.executemany(
                f"INSERT INTO readings ({', '.join(names)}) "
                f"VALUES ({', '.join('?' * len(names))})",
                rows,
            )

    return add


# --- The cloud replica's store, on DynamoDB Local --------------------------------
#
# DynamoDB Local keeps a separate set of tables per access key and region, so
# every client here uses the same made-up key and us-east-1.

@pytest.fixture(scope="session")
def dynamodb_endpoint():
    """Where DynamoDB Local listens, from AIRMON_TEST_DYNAMODB_ENDPOINT.

    Without it, the tests that need DynamoDB are skipped. The CI job that
    exists to run them sets AIRMON_TEST_DYNAMODB_REQUIRED as well, so there
    a missing endpoint fails them: a skip would let a broken store through.
    """
    endpoint = os.environ.get("AIRMON_TEST_DYNAMODB_ENDPOINT")
    if not endpoint:
        if os.environ.get("AIRMON_TEST_DYNAMODB_REQUIRED"):
            pytest.fail("AIRMON_TEST_DYNAMODB_REQUIRED is set but AIRMON_TEST_DYNAMODB_ENDPOINT is not")
        pytest.skip("needs DynamoDB Local: set AIRMON_TEST_DYNAMODB_ENDPOINT (see README.md)")
    # Only ever a local emulator, never AWS.
    assert urlsplit(endpoint).hostname in ("localhost", "127.0.0.1"), endpoint
    return endpoint


@pytest.fixture(scope="session")
def dynamodb_client(dynamodb_endpoint):
    """Makes a client for DynamoDB Local."""
    import boto3

    def make():
        return boto3.client(
            "dynamodb",
            endpoint_url=dynamodb_endpoint,
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )

    return make


@pytest.fixture(scope="session")
def dynamodb(dynamodb_client):
    return dynamodb_client()


@pytest.fixture
def table(dynamodb):
    """A new, empty replica table."""
    name = f"airmon-test-{uuid.uuid4().hex[:12]}"
    dynamodb.create_table(
        TableName=name,
        KeySchema=dynamo.KEY_SCHEMA,
        AttributeDefinitions=dynamo.ATTRIBUTE_DEFINITIONS,
        BillingMode="PAY_PER_REQUEST",
    )
    yield name
    dynamodb.delete_table(TableName=name)


@pytest.fixture
def put_items(dynamodb, table):
    """Write items to the table, 25 to a request (BatchWriteItem's limit)."""

    def put(items: list[dict]) -> None:
        for i in range(0, len(items), 25):
            result = dynamodb.batch_write_item(
                RequestItems={table: [{"PutRequest": {"Item": item}} for item in items[i:i + 25]]}
            )
            assert not result["UnprocessedItems"]

    return put


@pytest.fixture
def copy_buckets(db_file, put_items):
    """Copy every minute and hour bucket SQLite serves into the table.

    This stands in for the replicator (app/replicate.py, tested in
    test_replicate.py), so the read tests don't depend on it. It copies the
    minute in progress too, which the replicator leaves for its next pass.
    """
    everything = (datetime(1970, 1, 1, tzinfo=timezone.utc),
                  datetime(9999, 1, 1, tzinfo=timezone.utc))

    def copy() -> None:
        for tier in (MINUTE, HOUR):
            put_items([dynamo.to_item(tier, p) for p in SqliteStore().read(tier, *everything)])

    return copy


class Replica:
    """A TestClient for the read-only replica. Every GET first copies
    SQLite's buckets to DynamoDB, so a test fills SQLite the usual way
    (add_samples, rollup) and reads the same data back from either store."""

    def __init__(self, client: TestClient, copy_buckets):
        self._client = client
        self._copy_buckets = copy_buckets

    def get(self, url, **kwargs):
        self._copy_buckets()
        return self._client.get(url, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


@pytest.fixture
def replica(dynamodb, table, copy_buckets):
    with TestClient(create_app(dynamo.DynamoStore(table, dynamodb))) as c:
        yield Replica(c, copy_buckets)


@pytest.fixture(params=["sqlite", "dynamodb"])
def api(request):
    """The read API over each store in turn: the Pi's server on SQLite, then
    the replica on DynamoDB. A test that takes this must pass on both."""
    return request.getfixturevalue("client" if request.param == "sqlite" else "replica")
