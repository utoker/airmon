# The replica's data: one item per minute or hour bucket. The keys must match
# KEY_SCHEMA in server/app/dynamo.py, which reads this table.

resource "aws_dynamodb_table" "replica" {
  name = "airmon-replica"

  # Provisioned at the always-free allowance: 25 read and 25 write units a
  # second. Going over means throttled requests, never a charge. On-demand
  # billing has no free allowance and no ceiling.
  billing_mode   = "PROVISIONED"
  read_capacity  = 25
  write_capacity = 25

  hash_key  = "tier" # "1m" or "1h"
  range_key = "t"    # bucket start, epoch seconds

  attribute {
    name = "tier"
    type = "S"
  }

  attribute {
    name = "t"
    type = "N"
  }

  # DynamoDB deletes an item some time after the epoch second in its `ttl`
  # attribute. The replicator (Phase 4) sets it on minute items, to mirror
  # the Pi's 90-day minute retention. Hour items have none and are kept.
  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}
