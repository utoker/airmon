"""The cloud replica's store: minute and hour buckets in one DynamoDB table.

One item per bucket:

    tier   S  partition key   "1m" or "1h"
    t      N  sort key        bucket start, epoch seconds
    n      N                  readings in the bucket
    pm1, pm25, pm4, pm10, co2, temp, rh
           L                  [avg, min, max]; left out when the bucket has
                              no value for that sensor
    warm   N                  CO2 warm-up readings; left out when 0

A range is one Query on a tier. DynamoDB charges a read by the bytes it
returns, attribute names included, on every item, which is why the names are
short and each sensor is one list. Numbers are written so they read back as
exactly the float SQLite holds, so both stores serve identical JSON.

This module is only loaded when AIRMON_STORE=dynamodb (see main.py), and it
imports boto3 only when it builds a client. The Pi's server needs neither.
"""
import os
from datetime import datetime, timezone
from decimal import Decimal

from .schema import AggregatePoint
from .store import HOUR, MINUTE, Tier

# The table's keys, as CreateTable takes them. The tests create their
# DynamoDB Local tables from these; the real table must match.
KEY_SCHEMA = [
    {"AttributeName": "tier", "KeyType": "HASH"},
    {"AttributeName": "t", "KeyType": "RANGE"},
]
ATTRIBUTE_DEFINITIONS = [
    {"AttributeName": "tier", "AttributeType": "S"},
    {"AttributeName": "t", "AttributeType": "N"},
]

# Item attribute -> the point's avg, min and max fields.
_SENSORS = {
    "pm1": ("pm1", "pm1_min", "pm1_max"),
    "pm25": ("pm25", "pm25_min", "pm25_max"),
    "pm4": ("pm4", "pm4_min", "pm4_max"),
    "pm10": ("pm10", "pm10_min", "pm10_max"),
    "co2": ("co2_ppm", "co2_min", "co2_max"),
    "temp": ("temp_c", "temp_min", "temp_max"),
    "rh": ("rh_pct", "rh_min", "rh_max"),
}
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _number(x: float | int) -> str:
    """A DynamoDB number that reads back as exactly x.

    repr() is the shortest text that round-trips a float, at most 17
    significant digits, well inside DynamoDB's 38. Going through Decimal
    spells out an exponent (1e-07 becomes 0.0000001).
    """
    return format(Decimal(repr(x)), "f")


def to_item(tier: Tier, point: AggregatePoint) -> dict:
    """The item for one bucket, in the low-level client's typed format."""
    start = datetime.fromisoformat(point.captured_at)
    item = {
        "tier": {"S": tier.label},
        "t": {"N": str(int((start - _EPOCH).total_seconds()))},
        "n": {"N": str(point.n)},
    }
    for attr, fields in _SENSORS.items():
        values = [getattr(point, f) for f in fields]
        if any(v is not None for v in values):
            item[attr] = {
                "L": [{"NULL": True} if v is None else {"N": _number(v)} for v in values]
            }
    if point.co2_warming_n:
        item["warm"] = {"N": str(point.co2_warming_n)}
    return item


def from_item(item: dict) -> AggregatePoint:
    """The bucket an item holds. Attributes it doesn't know are ignored."""
    start = datetime.fromtimestamp(int(item["t"]["N"]), timezone.utc)
    fields: dict = {
        # Same text as SQLite's bucket_start: UTC with a +00:00 suffix.
        "captured_at": start.isoformat(),
        "n": int(item["n"]["N"]),
        "co2_warming_n": int(item["warm"]["N"]) if "warm" in item else 0,
    }
    for attr, names in _SENSORS.items():
        values = item[attr]["L"] if attr in item else [{"NULL": True}] * len(names)
        for name, value in zip(names, values):
            fields[name] = None if "NULL" in value else float(value["N"])
    # The model makes co2_min and co2_max whole ppm, as it does for SQLite.
    return AggregatePoint(**fields)


def _ceil_seconds(t: datetime) -> int:
    """Epoch seconds, rounded up. Integer math, because a float timestamp
    near a whole second can round the wrong way."""
    d = t - _EPOCH
    return d.days * 86400 + d.seconds + (1 if d.microseconds else 0)


class DynamoStore:
    """Minute and hour buckets, read from the replica's table."""

    tiers = (MINUTE, HOUR)

    def __init__(self, table: str, client):
        """`client` is a boto3 low-level DynamoDB client."""
        self._table = table
        self._client = client

    @classmethod
    def from_env(cls) -> "DynamoStore":
        """The table named by AIRMON_DYNAMODB_TABLE. AIRMON_DYNAMODB_ENDPOINT
        points the client at DynamoDB Local; leave it unset on AWS. Region
        and credentials come from the environment the usual boto3 way."""
        table = os.environ.get("AIRMON_DYNAMODB_TABLE")
        if not table:
            raise RuntimeError("AIRMON_STORE=dynamodb needs AIRMON_DYNAMODB_TABLE")
        import boto3

        endpoint = os.environ.get("AIRMON_DYNAMODB_ENDPOINT") or None
        return cls(table, boto3.client("dynamodb", endpoint_url=endpoint))

    def read(self, tier: Tier, since: datetime, until: datetime) -> list[AggregatePoint]:
        # A stored bucket can't be cut, so a range gets the buckets that
        # start inside it, like SQLite's pre-rolled tables. Starts are whole
        # seconds, so [since, until) is a closed range of them.
        first, last = _ceil_seconds(since), _ceil_seconds(until) - 1
        if first > last:
            return []  # the range holds no whole second; BETWEEN would reject it
        # The default, eventually consistent read costs half the read units
        # of a consistent one, and the replica trails the Pi by minutes
        # anyway. The paginator follows LastEvaluatedKey past DynamoDB's
        # 1 MB page; items come back oldest first.
        pages = self._client.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression="#tier = :tier AND #t BETWEEN :first AND :last",
            ExpressionAttributeNames={"#tier": "tier", "#t": "t"},
            ExpressionAttributeValues={
                ":tier": {"S": tier.label},
                ":first": {"N": str(first)},
                ":last": {"N": str(last)},
            },
        )
        return [from_item(item) for page in pages for item in page["Items"]]
