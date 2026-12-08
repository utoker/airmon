# Cloud replica plan

Status: approved 2026-12-04. All five phases built 2026-12-07: Docker,
storage interface, AWS infrastructure, replication, and deploy with the
hostname. The replica answers at <https://cloud.airmon.utoker.com> with the
Pi's minute and hour buckets, a few minutes behind the Pi, and a push to
`main` deploys to it. Since 2026-12-08 the main address answers from it
when the Pi does not. Work done since Phase 5 is under "After Phase 5", and
what is left under "Still open".

## Problem

The public dashboard at `airmon.utoker.com` is served by the Raspberry Pi over a
residential connection. When the Pi or the home internet is down, the dashboard
is down too, and nobody can see the history that was already recorded.

## Goal

A read-only copy of the dashboard that runs on AWS and keeps serving data up to
the last few minutes before an outage. The Pi stays the system of record. The
whole thing must fit inside AWS always-free allowances, apart from about a cent
a month of storage (see Decisions).

## Design

**Pi side.** A replication job runs every 5 minutes (systemd timer; unit files
live in the `utoker/homelab` repo). It pushes each completed minute bucket,
and each hour bucket including the one in progress, to DynamoDB. It keeps a
local watermark and advances it only after AWS confirms the write, the same
principle as the agent's `buffer.db` queue.
Each write is conditional, so a replay can never replace a stored bucket with
one built from fewer readings. That is the cloud version of the rule in
`server/app/rollup.py::_upsert`.

**AWS side.** The existing FastAPI app and the built React dashboard go into one
Docker image. The server already serves the dashboard when `AIRMON_STATIC_DIR`
is set, so the image is the same app the Pi runs. The image runs on AWS Lambda
as a container image, reads from DynamoDB, and sits behind CloudFront.
CloudFront caches each range response for a minute so reads stay inside the
free allowance (the first plan said 5 minutes; Phase 3 detail has the
reason).

**Same API, second storage backend.** `GET /api/readings` in
`server/app/main.py` moves behind a small read interface with two
implementations: SQLite (the Pi, behavior unchanged) and DynamoDB (the cloud,
minute and hour tiers only). The same dashboard build runs in both places.
Phase 3 changed one thing in it: it rounds the `since` it asks for, so the
cloud can cache.

**What does not change.** The Pi's live services stay on systemd. The
production server on the Pi does not move into Docker: the Pi has 2 GB of RAM,
the current setup works, and containerizing it adds risk for no gain.

## Decisions

- **Terraform** for infrastructure.
- **A compatible API instead of static JSON files on S3.** Static files would be
  simpler, but the dashboard asks for arbitrary `since` and `until` ranges, and
  a compatible API lets the same dashboard build run in both places.
- **A separate hostname first** (`cloud.airmon.utoker.com`). Failover at the
  main URL is optional later work.
- **No always-on containers.** No Fargate, ECS, or EC2. Lambda, DynamoDB
  (25 GB, 25 provisioned read and write units), and CloudFront are always-free.
- **Region us-east-1.** CloudFront only uses certificates from us-east-1, so
  everything lives there.
- **No new budget.** The account already has a zero-spend budget that emails the
  owner when a month's spend passes 0.01 USD. Terraform does not create or
  manage a budget.
- **About a cent a month is expected.** Two pieces are not always-free on this
  account: ECR storage for the Lambda image (0.10 USD per GB-month) and the
  state bucket. Keep the image small and keep only the last two images. The
  zero-spend alert may still fire in some months.
- **Terraform state in S3** (bucket under Prerequisites), locked with
  `use_lockfile = true`. No DynamoDB lock table.
- **The Pi's replicator uses a scoped access key.** A dedicated IAM user with no
  console access that may only write items (`dynamodb:PutItem`,
  `dynamodb:UpdateItem`) to the replica table. Terraform creates the user and
  its policy but not the key, because `aws_iam_access_key` would put the secret
  in state. Create the key with the CLI and install it on the Pi in a root-only
  file (mode 0600) that the systemd unit reads. It never goes in git. No
  source-IP condition: the Pi's address changes and it reaches the internet
  over IPv6. Rotate the key once a year.

## Prerequisites (done 2026-12-07)

The operator's workstation is Windows with WSL2 (Ubuntu). Everything below is
installed and verified there.

- **Docker:** Docker Desktop with WSL integration. It does not start with
  Windows. If `docker info` fails, ask the operator to start it. The default
  Buildx builder builds both `linux/amd64` and `linux/arm64`. Ignore the
  `desktop-linux` builder that `docker buildx ls` lists with an error: it is
  Docker Desktop's Windows-side builder, which WSL cannot reach.
- **GitHub CLI:** signed in with the `repo` and `workflow` scopes.
- **AWS CLI 2.43 and Terraform 1.17,** both in `~/.local/bin`.
- **AWS access:** `aws login` on the default profile, region us-east-1, as the
  IAM user `claude-agent` (AdministratorAccess, MFA on). Terraform reads this
  session directly (AWS provider 6.23 or later; verified with 6.75), so pin the
  provider to `>= 6.23`.
- **Account:** created before the July 2025 split into Free and Paid plans, so
  it does not close after 6 months. Root has MFA and no access keys.
- **Terraform state bucket:** `airmon-tfstate-61b58b27` in us-east-1, created
  with the CLI and not managed by Terraform. Private, versioned, encrypted,
  HTTPS only. Old versions expire after 90 days (the newest 10 are kept). Use
  the key `cloud-replica/terraform.tfstate`. Tested: Terraform 1.17 reads,
  writes and locks state there through the `aws login` session.
- **Lambda:** the account's concurrency limit is 400, enough to reserve
  concurrency for the function.

AWS session rules:

- Run `aws sts get-caller-identity` before AWS work. It must show
  `user/claude-agent`.
- A session lasts at most 12 hours. When it expires, the CLI says the session
  has expired and Terraform says "failed to refresh cached credentials". Stop
  and ask the operator to run `aws login`. WSL cannot open a browser, so the
  operator pastes the printed link into a private browser window.
- Never create access keys for your own use, and never go looking for other
  credentials. The Pi's replicator identity is a separate decision (see Decisions).

## Access for Phases 4 and 5

- **Approval:** the operator's go-ahead to start Phase 4 is the approval to
  change the Pi and the `utoker/homelab` repo.
- **The Pi's AWS key** goes in `/etc/homelab/aws-replicator.env` (root-only,
  mode 0600), loaded with `EnvironmentFile=` like the other homelab secrets.
- **Healthchecks.io:** check `airmon-replicator` (Simple, period 5 minutes,
  grace 20 minutes, email alerts), created 2026-12-07. Its ping URL is on the
  Pi as `HC_PING_URL_REPLICATOR` in `/etc/homelab/healthchecks.env`. Ping it
  only after a successful push. A check that has never been pinged stays "new"
  and cannot alert, so do not test-ping it before the replicator runs for real.
- **DNS (Phase 5):** create the two records for `cloud.airmon.utoker.com` (the
  certificate validation record and the record that points at CloudFront)
  with the Pi's existing Cloudflare token. Run `curl` on the Pi over SSH after
  sourcing `/etc/homelab/cloudflare.env` (`CF_API_TOKEN`, `CF_ZONE_ID_UTOKER`),
  so the token never leaves the Pi. Checked 2026-12-07: the token is active,
  can read the zone, and is scoped `Zone.DNS:Edit` (see
  `scripts/update-ddns.sh` in homelab). Both records must be DNS-only
  (`"proxied": false`): Cloudflare's free certificate does not cover a
  second-level name like `cloud.airmon.utoker.com`, and CloudFront serves its
  own ACM certificate. Never add IP filtering to that token: the Pi reaches the
  internet over IPv6, and DDNS would break silently.
- **GitHub (Phase 5):** store the deploy role ARN as an Actions secret, not a
  variable. Workflow logs in a public repo are public, and the ARN contains the
  account ID. `gh` is already signed in with the scopes to set it.

## Phases

One phase at a time. Stop at the end of each phase and wait for confirmation,
per the working agreement in `CLAUDE.md`.

| Phase | What gets built | Done when | Status |
|---|---|---|---|
| 1. Docker | Multi-stage Dockerfile, compose file with sample data, image build and smoke test in CI | `docker compose up` serves airmon locally with charts | Done 2026-12-07 |
| 2. Storage interface | Read interface, DynamoDB backend, the same API tests run against both backends (DynamoDB Local in CI) | Both backends pass the same tests | Done 2026-12-07 |
| 3. AWS infrastructure | Terraform: DynamoDB table (TTL on minute items to mirror the 90-day retention), ECR repository with a lifecycle rule, Lambda from the container image, CloudFront, scoped IAM (a deploy role assumed from GitHub Actions through OIDC, a write-only identity for the Pi's replicator), a Lambda error alarm | The cloud URL answers `/api/health` | Done 2026-12-07 |
| 4. Replication | Replicator in this repo, systemd timer in homelab, throttled one-time backfill, healthchecks.io ping | Cloud data matches the Pi's for the same range | Done 2026-12-07 |
| 5. Deploy and docs | GitHub Actions deploy to AWS, the `cloud.airmon.utoker.com` hostname, README architecture update | A push to `main` updates both the Pi and AWS | Done 2026-12-07 |

Added later: a Cloudflare Worker that fails over at the main URL (see
"After Phase 5").

The open question from the Phase 2 measurement (the dashboard's requests never
shared a URL, so a CloudFront cache would not hit) is settled: see "The cache
gap" under Phase 3 detail.

## Phase 1 detail

- `Dockerfile` at the repo root. Stage one builds `web/` with Node 22. Stage two
  is a Python 3.13 slim runtime that runs uvicorn with the server and the built
  dashboard. Keep it architecture-neutral (the Pi is arm64, CI runners are x86,
  Lambda can be either). Run as a non-root user. Configure through the existing
  environment variables (`AIRMON_DB_PATH`, `AIRMON_STATIC_DIR`, and any others
  `server/app/` reads).
- `.dockerignore`. `purifier/.esphome/` is large and must be excluded, along
  with `node_modules`, virtual environments, caches, and `*.db`.
- `compose.yaml` that starts the server with a named volume for the database,
  plus a way to load sample readings so the dashboard shows charts on first run.
  A small seed script or simulator that POSTs to `/api/readings` is fine. Reuse
  the Pydantic models and the UUID-per-reading contract.
- A CI job in `.github/workflows/ci.yml` that builds the image and smoke-tests
  `/api/health` and one `/api/readings` call inside the container, on
  GitHub-hosted runners only.
- A short "Run it locally with Docker" section in `README.md`.
- Commit this document (`docs/cloud-replica.md`) in the Phase 1 pull request.
  Until then it exists only in the operator's working tree.
- Verify for real before reporting: build the image, run compose, confirm
  `/api/health` returns ok and the dashboard loads with sample data, and run
  both existing pytest suites (`server/` and `pi/`).

As built (2026-12-07):

- **Image.** `node:22-trixie-slim` builds the dashboard on the build machine's
  own platform, then `python:3.13-slim-trixie` runs uvicorn on port 8000 as
  uid 10001, with `AIRMON_DB_PATH=/data/server.db`,
  `AIRMON_STATIC_DIR=/app/static` and a Docker health check on `/api/health`.
  Built and run on amd64, and on arm64 under emulation. About 59 MB
  compressed; 16 MB of the unpacked size is uvloop, from `uvicorn[standard]`,
  which the image shares with the Pi's requirements.
- **Build context.** `.dockerignore` is an allowlist (`server/app/`,
  `server/requirements.txt`, `web/`), so `purifier/.esphome/` and
  `purifier/secrets.yaml` never reach the build.
- **Sample data.** `server/app/simulate.py` fills 7 days newest first, then
  posts a reading every 5 s. Each reading's id is a uuid5 of its timestamp,
  so a rerun stores only the gap. `compose.yaml` runs it as the `simulator`
  service.
- **CI.** The `docker` job runs `docker compose up --build --wait`, then
  checks `/api/health`, that `/api/readings` returns the simulator's last
  hour, that the dashboard and its script bundle load, and that the server
  runs as uid 10001. It runs on pull requests only: when Deploy calls CI on a
  push to `main`, the event is `push`, so the job is skipped and the Pi
  deploy doesn't wait on it.

## Phase 2 detail

As built (2026-12-07):

- **Read interface.** `server/app/store.py` defines `ReadingStore`: the tiers
  a store has, and one method that returns a tier's points for a time range.
  `GET /api/readings` keeps request validation, tier selection and the
  2000-point budget, and asks the store for the points. `SqliteStore` is the
  Pi's existing code, moved. Replayed against `main` on the same database, 25
  requests returned byte-identical responses.
- **DynamoDB store.** `server/app/dynamo.py`. One table, one item per bucket:
  partition key `tier` (string, `1m` or `1h`), sort key `t` (number, the
  bucket's start in epoch seconds), `n`, one list `[avg, min, max]` per sensor
  (`pm1`, `pm25`, `pm4`, `pm10`, `co2`, `temp`, `rh`), and `warm` for CO2
  warm-up readings. A sensor with no value in a bucket has no attribute. A
  range is one eventually consistent Query on a tier. Numbers are written so
  they read back as the exact float SQLite holds. The Terraform table must use
  the same two keys (`KEY_SCHEMA` in `dynamo.py`). The reader ignores
  attributes it doesn't know, so Phase 3 can add an expiry attribute (`ttl`)
  with no code change, and the replicator's conditional write can compare `n`.
- **Replica mode.** `AIRMON_STORE=dynamodb` with `AIRMON_DYNAMODB_TABLE` makes
  the server a read-only replica: `/api/health`, `GET /api/readings` and the
  dashboard. The ingest and purifier routes are not registered, and SQLite is
  never opened. `AIRMON_DYNAMODB_ENDPOINT` points it at DynamoDB Local. The
  default, `sqlite`, is the Pi's server.
- **No raw tier in the cloud.** The replica holds minute and hour buckets
  only, so the dashboard's one-hour view comes back as 60 per-minute points,
  and `resolution=5s` is a 400. A range gets the buckets that start inside it.
- **boto3 stays off the Pi.** The Pi's deploy copies code and installs
  nothing, so the SQLite server must never import boto3. Only the replica
  imports it, when it builds its client. It is listed in
  `server/requirements-cloud.txt`, and a test runs the SQLite server with
  boto3 blocked. The Docker image does not install it yet: Phase 3 has to add
  `requirements-cloud.txt` to the image and to the `.dockerignore` allowlist.
- **Tests.** The read tests in `server/tests/test_readings_api.py` run twice,
  on SQLite and on DynamoDB Local. For the DynamoDB run a fixture copies
  SQLite's buckets into the table, standing in for the replicator.
  `server/tests/test_replica.py` checks that both stores return the same JSON,
  byte for byte, for the same whole-bucket range, and covers what only the
  replica does. The tests use a local endpoint and made-up credentials, never
  AWS. CI runs them in their own job, with DynamoDB Local 3.3.2 as a service
  container, and there a missing DynamoDB fails the tests instead of skipping
  them. Like the Docker job, it runs on pull requests only, so the deploy to
  the Pi does not wait on a container. The server job that Deploy calls skips
  the DynamoDB half.
- **A fix on the SQLite side.** `until` was only applied to buckets aggregated
  on the fly. A range that ended before the oldest raw row returned every
  stored bucket up to that row (8 hours for a 2-hour request, with no cap),
  and with no raw rows left the stored tiers were not read at all. The
  dashboard always asks up to now, so it never showed. The replica answers
  such a request correctly, so the two would have disagreed. Fixed in its own
  commit.
- **Read cost (the open measurement).** Measured on DynamoDB Local with the
  store's own query, on buckets whose values have the digits real readings
  have: the agent doesn't round, so most floats carry 16 or 17 significant
  digits. An item is about 264 bytes with an expiry attribute.

  | Request | Items | Read units |
  |---|---|---|
  | 24 hours at 1m | 1,440 | 48 |
  | 6 hours at 1m | 360 | 12 |
  | 1 hour at 1m | 60 | 2 |
  | 7 days at 1h | 168 | 5.5 |
  | Largest 1m request | 2,000 | 66.5 |

  These are eventually consistent reads, which is what the store uses;
  consistent reads cost double. Each request is one page. AWS's published size
  formula gives 46.5 for the 24-hour query, 3% under DynamoDB Local's count.
  Neither is AWS's own meter, so read `ConsumedCapacity` on the real table in
  Phase 3. (Done: 48.5 for the 24-hour query. Phase 3 detail has all four.)

  A 24-hour query does not fit in one second's 25 units. It costs about two
  seconds' worth, and relies on DynamoDB letting a table spend up to 5 minutes
  of unused capacity in a burst, which AWS describes as best effort. The
  table can sustain one such query every 2 seconds. With the table
  provisioned at the 25 free units, going over means throttled requests, not
  charges. Writing the SQLite row as it is, one attribute per column, would
  have cost 80 units; short names and one list per sensor bring it to 48.

  What decides whether this fits is how many requests reach DynamoDB. The
  dashboard asks for `since = now - range` to the millisecond and polls every
  5 seconds, so every request has a new URL and a CloudFront cache keyed on
  the URL never hits. Uncached, one open dashboard on the 24-hour view uses
  48 units every 5 seconds, about 10 a second. Two fit in 25 and a third does
  not. Phase 3 has to make requests in the same time window share a cache
  key, for example by rounding `since` and `until` before the cache lookup or
  by having the dashboard send rounded times. With that, the 24-hour view
  costs 48 units per cache window however many people watch, and the key
  design can stay as it is.
- **Notes for Phase 4.** `dynamo.to_item` is the item format to write. The
  replicator pushes completed buckets, so the replica's newest hour bucket can
  trail the Pi by up to an hour on the 7-day view. Pushing the hour in
  progress as well would close that gap, and a conditional write on `n`
  already lets a bucket grow. DynamoDB deletes expired items some time after
  they expire (typically within a few days, by its documentation), so the
  replica can briefly serve minute buckets the Pi has already pruned.

## Phase 3 detail

As built (2026-12-07). Applied the same day: 22 resources, and
<https://d3uh7rt73ve11j.cloudfront.net/api/health> answers
`{"status":"ok"}`. The table is empty until Phase 4 fills it, so the
dashboard there shows "no data".

- **Layout.** `infra/` holds the Terraform, one file per piece, and
  `infra/README.md` has the commands, including the three-step first build
  (Lambda can't create a function before its image is in the repository).
  After the apply, `terraform plan` reports no changes.
- **The cache gap.** Closed in the dashboard. It rounds the `since` it asks
  for down to a 5-minute boundary, then drops the points before the window it
  wanted, so the Pi shows exactly what it did before. Every poll in the same
  5 minutes now has the same URL (checked in a browser: three polls, one
  URL, 720 points for the hour). CloudFront caches `/api/*` by `since`,
  `until` and `resolution` and nothing else, for 60 seconds
  (`api_cache_seconds`).
  - Why not a CloudFront Function that rounds at the edge: it would run on
    every request (2 million a month are free, and one open dashboard polls
    518,000 times a month), it would not stop a client that varies `since`
    on purpose, and it is one more piece of code to test and deploy.
  - Why 60 seconds and not 5 minutes: the replicator will push every 5
    minutes. A cache entry filled just before a push would hide that push for
    its whole life, so a 5-minute cache puts the replica up to 10 minutes
    behind the Pi. At 60 seconds the 24-hour view costs 48 read units a
    minute, under 1 a second of the 25.
  - A client that sends unrounded times still gets an answer; it just misses
    the cache.
- **One image.** The Dockerfile now installs `requirements-cloud.txt` and
  copies in the Lambda Web Adapter 1.1.0, which turns Lambda's requests into
  plain HTTP for uvicorn. The function's environment sets
  `AIRMON_STORE=dynamodb`. Local runs and CI use the same image and neither
  addition. The image is 310 MB unpacked and 80 MB in ECR, which is under
  a cent a month of storage.
- **The function.** x86_64 (what GitHub's runners build without emulation),
  1024 MB (measured below), 15-second timeout, at most 5 copies at once
  (`lambda_reserved_concurrency`). Its function URL only accepts requests
  signed by this project's CloudFront distribution (origin access control,
  `AWS_IAM`), so the URL itself answers 403. Lambda now wants two
  permissions for that: `lambda:InvokeFunctionUrl` and `lambda:InvokeFunction`.
- **Failing fast.** Three settings on the function, each for a failure seen
  or expected:
  - boto3 tries a DynamoDB call twice, not its default of up to 10 times
    with long waits, so a throttled read fails in under a second.
  - The adapter reports a 5xx answer as a failed invocation
    (`AWS_LWA_ERROR_STATUS_CODES`). Otherwise Lambda counts it as a success
    and the alarm never sees it.
  - The adapter opens a new connection to uvicorn for each request
    (`AWS_LWA_POOL_IDLE_TIMEOUT_SECONDS=0`). Under the Lambda emulator, the
    request after a failed one failed too: uvicorn closes the connection
    after an unhandled error, and the adapter reused the dead one.
- **CloudFront.** Pay-as-you-go with the always-free tier, CloudFront's own
  `cloudfront.net` name and certificate for now, GET and HEAD only. Three
  cache rules: `/api/*` as above, `/assets/*` for a day (Vite names those
  files by content hash), everything else (the page) for a minute.
- **The alarm.** `airmon-replica-lambda-errors`: one or more failed or
  refused requests in 5 minutes (Lambda's `Errors` plus `Throttles`). It
  notifies an SNS topic. The email address is subscribed to the topic with
  one CLI command (`infra/README.md`), not in Terraform, because the address
  must not be in this repo. The operator's address was subscribed on
  2026-12-07 and confirmed the same day, so it gets the alarm's mail.
- **The deploy role.** `airmon-deploy`, assumed by GitHub Actions through
  OIDC from this repo's `main` branch only. It may push the image, update
  the function and clear the cached page. The repo was created on
  2026-07-14, one day before GitHub's cutoff, so its tokens use the older
  subject format; the role also accepts the newer one with fixed IDs.
- **The replicator's user.** `airmon-replicator`: `PutItem` and `UpdateItem`
  on the table, nothing else. Its key was made in Phase 4.

Checked and not used:

- **CloudFront's flat-rate Free plan.** It has no overage charges at all and
  includes a firewall, which would suit this project. It does not allow
  custom cache rules below the Business plan (200 USD a month), and no
  AWS-managed rule fits: the one that caches by query string also forwards
  the viewer's `Host` header, which a function URL rejects. Its allowance is
  also 1 million requests a month, about two open dashboards.
- **Lambda Web Functions** (announced October 2026: Lambda serves HTTP
  without an adapter). Not evaluated further. The plan is built around the
  Phase 1 image behind a function URL, and both are still current and
  documented.

What can cost money: nothing in normal use. Pay-as-you-go means a flood of
requests is billed past the free tier (CloudFront: 10 million requests a
month, then about 1 USD per million; Lambda: 1 million requests and 400,000
GB-seconds a month). The concurrency cap bounds the Lambda side, DynamoDB
throttles and never charges, and the account's zero-spend budget emails at
0.01 USD.

Measured on AWS (2026-12-07), with 1,440 made-up minute buckets and 168 hour
buckets written to the real table and deleted afterwards (the table was
checked empty):

- **Read units, on AWS's own meter.** The Phase 2 numbers hold.

  | Request | Items | Read units |
  |---|---|---|
  | 24 hours at 1m | 1,440 | 48.5 |
  | 6 hours at 1m | 360 | 12.5 |
  | 1 hour at 1m | 60 | 2.5 |
  | 7 days at 1h | 168 | 5.5 |

- **Memory.** The server uses about 150 MB. Lambda gives CPU in proportion
  to memory and bills memory times time, and the 24-hour read is all CPU
  (parsing 1,440 items, writing 0.9 MB of JSON), so every size costs the
  same per request and a bigger one is just faster:

  | Memory | 24-hour read, uncached |
  |---|---|
  | 256 MB | 2.9 s |
  | 512 MB | 1.4 s |
  | 1024 MB | 0.7 s |
  | 1769 MB | 0.45 s |

  1024 MB it is. At about 0.7 GB-seconds a read, the free 400,000 a month
  cover over 500,000 uncached 24-hour reads.
- **Cold start.** 1.1 to 1.5 seconds at any memory size. The very first
  start, on the newly pushed image, took 7.7 seconds, close to Lambda's
  10-second limit for starting up: Lambda fetches a new image piece by
  piece as it is first read.
- **What a viewer waits.** From the cache: 0.15 to 0.25 s. An uncached
  24-hour view: about 0.9 s, or 2.5 s on a cold start. The 0.9 MB answer
  travels as 277 KB (CloudFront compresses it).
- **In a browser, on the cloud URL.** All four views drew their charts from
  the test buckets (45, 345, 1,425 and 167 points; the buckets had ended 15
  minutes earlier). Each view polled one URL. The median poll took 143 ms.
- **Locked down as intended.** The function URL opened directly answers 403.
  POST through CloudFront answers 403. HTTP redirects to HTTPS.
  `resolution=5s` answers 400. IAM's policy simulator allows the
  replicator's user `PutItem` and `UpdateItem` on the table and denies
  `Query`, `GetItem`, `DeleteItem`, `Scan` and `DeleteTable`; it has no
  access key.
- **The alarm** stayed in the OK state through all of the above: no errors
  and no throttles.
- **ECR's scan of the image** reports 13 high-severity findings, all in the
  base image's Debian packages (9 in OpenSSL, 4 in util-linux). The free
  scan only looks at operating system packages, not Python ones.
  `python:3.13-slim-trixie` was at its newest published build, so there was
  nothing newer to rebuild on. They clear when Debian's fixes reach the
  official image and the image is rebuilt.

Tested locally, before anything was applied:

- The image under AWS's Lambda Runtime Interface Emulator 1.38, the way
  Lambda runs it: read-only file system, a user the image doesn't know, the
  function's environment, DynamoDB Local as the table.
  - All four dashboard views, the page and its script bundle answer through
    the adapter.
  - The 24-hour answer is 0.9 MB of JSON; Lambda's limit is 6 MB.
  - A failed table read comes back as a failed invocation in 0.2 seconds.
- `terraform validate`, and a plan against the real account.
- Both pytest suites, the web build, and the compose smoke test.

CI gained a pull-request-only job that checks Terraform formatting and
validates `infra/`, and the Docker job now checks the image has boto3, the
adapter, and files any user can read.

Notes for Phase 4:

- The table is `airmon-replica`. Put `ttl` (epoch seconds) on minute items
  only; DynamoDB deletes on that attribute.
- The replicator's key: `aws iam create-access-key --user-name
  airmon-replicator`, straight into `/etc/homelab/aws-replicator.env` on the
  Pi.

Notes for Phase 5:

- `terraform output deploy_role_arn` is the secret to store.
- This repo's Actions settings allow only GitHub's own actions, so
  `aws-actions/configure-aws-credentials` will not start (a workflow that
  uses a blocked action fails at startup, with no log). Either allow that
  one action in the repo settings, or have the workflow ask GitHub for its
  OIDC token and call `aws sts assume-role-with-web-identity` itself; the
  AWS CLI is already on the runners. The Terraform check in CI installs
  Terraform by hand for the same reason.
- A deploy is: push the image, `aws lambda update-function-code`, then
  invalidate `/*`. Without the invalidation, a cached page can point at
  script files the new image no longer has, for up to a minute.
- Terraform ignores the function's image after creating it, so a deploy and
  an `apply` don't fight.
- Build with `docker buildx build --pull`, so each deploy picks up the base
  image's security fixes, and with `--provenance=false --sbom=false`, or
  Lambda refuses the image.
- After `update-function-code`, request `/api/health` once through the
  function before the invalidation, so the slow first start of a new image
  (7.7 s) is not a viewer's.
- The hostname needs a certificate and an alias on the distribution
  (`viewer_certificate` and `aliases` in `infra/cloudfront.tf`).

## Phase 4 detail

As built (2026-12-07), and running on the Pi since the same day.

- **The replicator.** `server/app/replicate.py`, run as
  `python -m app.replicate` from the server's directory with the server's
  venv. It arrives with the normal deploy, which copies `server/` and
  installs nothing. It reads buckets through `SqliteStore.read`, the code
  behind the Pi's own API, so a bucket in the cloud is the bucket the Pi
  serves, whether it is stored or still aggregated from raw rows. It never
  writes to `server.db`.
- **What a pass pushes.** The buckets that gained a reading since the last
  pass that succeeded. It finds them by `received_at`, the time the server
  stored a raw row, not by the time the reading was taken.
  - Why: the agent replays buffered readings after any outage, and every
    deploy restarts the server for a few seconds. Those readings land in
    minutes that are already over. A watermark on bucket time would push
    such a minute short and never look at it again.
  - Completed minutes are pushed. The minute in progress waits for the next
    pass.
  - Hours are pushed including the one in progress, so the 7-day view does
    not trail by up to an hour. The conditional write lets that bucket grow.
  - Finding the changed buckets is one scan of the raw table: 0.13 s on the
    Pi for 248,000 rows.
- **The watermark** is the newest `received_at` whose buckets AWS has
  confirmed. It is kept in `/srv/data/airmon/replicator.db`
  (`AIRMON_REPLICA_STATE`), a small SQLite file of the replicator's own.
  - It moves only when every write of a pass succeeded. A failed pass is
    repeated whole by the next one.
  - It never moves backward.
  - Each pass also looks again at the hour before the watermark and pushes
    those buckets again (`OVERLAP`). That covers a reading stored while a
    pass ran, and readings stored on a clock that restarted behind after a
    power cut (the Pi has no clock battery). It costs about 60 writes per
    pass that change nothing.
- **The write.** One `PutItem` per bucket, with the condition
  `attribute_not_exists(t) OR n <= :n`: a new bucket, or one that counts at
  least as many readings as the stored one. Equal counts replace, as in
  `rollup._upsert`. A refused condition is counted as "kept", not as an
  error. `BatchWriteItem` would be fewer requests, but it cannot carry a
  condition and the replicator's key is not allowed to call it.
- **Expiry.** A minute item's `ttl` is its bucket start plus
  `AIRMON_TIER_MINUTE_DAYS` (90 days). Hour items have none. A minute
  already past its expiry is not written. The Pi prunes minutes once a day,
  at an hour boundary, so at the 90-day edge the two can differ by up to a
  day, plus however long DynamoDB takes to delete.
- **Signing.** AWS Signature Version 4 with `hashlib` and `hmac`, sent with
  `http.client` over one kept-open connection: no boto3 on the Pi. A test
  checks the signature against botocore's for the same request.
- **Errors.** A throttled write, a 5xx answer and a network error are tried
  again up to 5 times with a doubling wait, about 15 seconds in all, and
  each retry is logged. Any other error (a refused key, a clock too far
  off) fails the pass at once.
- **Pace.** At most 15 writes a second, for a pass and for the backfill
  alike. The table is provisioned for 25.
- **The backfill.** `python -m app.replicate --backfill` pushes every
  bucket the Pi holds: hours first, then minutes, each from the newest
  back, so the dashboard's views fill in the order people look at them.
  - Progress is saved after each window (a day of minutes). An interrupted
    run carries on from there; `--restart` forgets the progress.
  - It can run while the timer runs, and in either order: whichever starts
    first records where the passes begin.
  - It is also the repair tool. After `app.repair` or a restore of
    `server.db`, run it again.
- **The units** (homelab repo, `systemd/airmon-replicator.service` and
  `.timer`). A oneshot every 5 minutes, as the `umut` user. The key comes
  from `/etc/homelab/aws-replicator.env` through `EnvironmentFile=`.
- **Healthchecks.** The unit pings the `airmon-replicator` check from
  `ExecStartPost`, which runs only when the pass exited 0. A pass that found
  nothing new also exits 0 and pings: readings that stop arriving are the
  `airmon` check's alarm, and one cause should not send two. If pushes fail,
  the check alerts after 25 minutes (period 5, grace 20).
- **The key.** Made with `aws iam create-access-key` and piped over SSH
  into the root-only file on the Pi. It was never shown, logged or stored
  anywhere else. The user has one active key, created 2026-12-07; rotate it
  by 2027-12-07 (homelab `docs/recovery.md`, section 12, has the commands).
  It is not in the Pi's nightly secrets backup, so the secret exists in one
  place. After a rebuild of the Pi, make a new key.

How far behind the replica is: a pass runs every 5 minutes and leaves out
the minute in progress, and CloudFront caches an answer for a minute. So the
newest minute on the cloud dashboard is at most about 7 minutes old.

Measured on the Pi and on AWS (2026-12-07):

- **The first pass**, on the real table with the real key: 60 minute
  buckets and 2 hour buckets written in 5 seconds. The healthchecks.io check
  went from "new" to "up" on that ping.
- **A pass** takes about 5 seconds, 1.2 seconds of it CPU, for about 62
  writes. The process uses about 48 MB while it runs.
- **The backfill** ran from 12:14 to 14:32 EST, 2 hours 18 minutes, while
  the timer kept running. It wrote 3,302 hour buckets in under 4 minutes,
  then 120,097 minute buckets. It skipped 15 minutes at the 90-day edge as
  already expired. No write was retried and none failed. It used 6.5
  minutes of CPU.
- **The same data.** After the backfill, the Pi's API and the replica's
  were asked for the same ranges, 2,000 buckets at a time, and the answers
  compared byte for byte.
  - Hours, from the first one (2026-07-16 18:00 UTC) to the last completed
    one: 3,303 buckets on each side, every answer identical.
  - Minutes, from 2026-09-08 17:15 UTC to the last pass: 120,238 buckets
    on each side, every answer identical.
  - The only difference is the 15 skipped minutes (17:00 to 17:14 on
    2026-09-08). The Pi serves them, and the minutes back to 08:00 that
    day, until its next nightly prune.
- **Throttling.** None. CloudWatch shows 125,403 write units for those
  hours (the backfill's 123,399 plus the timer's passes), about 15 a second
  and 16 in a minute that held a pass, with no throttled write. The
  comparison's reads were not throttled either, and the function had no
  errors.

Tests (`server/tests/test_replicate.py`):

- The signature against botocore's, for AWS's host and for a local one with
  a port.
- The writer against a local HTTP server playing DynamoDB: the request it
  sends, a refused condition, throttling, a 5xx answer, a dropped
  connection, a refused key, nothing listening.
- A pass and a backfill on SQLite with a stand-in for the table: the first
  pass, the hour in progress, late replays, a failed pass, a clock that
  stepped back, expiry, an interrupted backfill.
- The wire format on DynamoDB Local: the condition as DynamoDB applies it,
  and a backfill plus a pass read back through the replica, byte for byte
  what the Pi's API returns.
- The replicator imports and refuses to run unconfigured with boto3
  blocked.

No new CI job. These run in the existing server jobs, and the two that need
DynamoDB Local run in the pull-request-only job with the others.

How the Pi got the code before the merge: the deploy only runs on a push to
`main`, and this phase had to be verified first. `replicate.py` was copied
by hand into the Pi's server directory, the place the deploy puts it. It is
a new file that the server does not import. The merge's deploy overwrites it
with the same file.

Notes for Phase 5 and later:

- The replica has no raw tier, so its one-hour view is per-minute points
  that end up to 7 minutes ago. The dashboard has no notice that says it is
  looking at the replica.
- After a deploy that changes `replicate.py`, nothing needs restarting: the
  timer starts a new process every 5 minutes.
- If the minute retention changes, change `AIRMON_TIER_MINUTE_DAYS` in both
  units (`airmon-maintenance.service` and `airmon-replicator.service`).
  Items already written keep the `ttl` they have.

## Phase 5 detail

As built (2026-12-07). The hostname was applied and checked before the
merge, as Phase 3's infrastructure was. The deploy job could not run before
the merge, because AWS gives the deploy role to a run on `main` only; what
was tested instead is listed below.

- **The hostname.** <https://cloud.airmon.utoker.com> serves the dashboard.
  - `infra/certificate.tf` requests a certificate from AWS Certificate
    Manager (free, renewed by AWS) and waits until it is issued. The
    distribution then gets the hostname as an alias and serves that
    certificate. TLS 1.2 is the oldest version accepted
    (`TLSv1.2_2021`), and the certificate is served by SNI, the free way.
  - The distribution's own name, `d3uh7rt73ve11j.cloudfront.net`, still
    answers.
  - Two DNS records at Cloudflare, both CNAME and both DNS-only: the
    certificate's validation record, and the hostname pointing at the
    distribution. They were created through Cloudflare's API with `curl` on
    the Pi, so the token stayed there. Terraform does not manage them.
  - The validation record must stay. AWS checks it at every renewal. The
    homelab repo's `docs/dns.md` lists both records and says so.
  - The certificate was issued a few minutes after its record was created,
    and expires 2027-06-23 unless renewed, which AWS does on its own.
- **The deploy job.** `deploy-aws` in `.github/workflows/deploy.yml`, on a
  GitHub-hosted runner, on pushes to `main` only, after the tests. Its
  steps: build the image, sign in to AWS, push the image, point the function
  at it, warm it, clear CloudFront's cache, check the dashboard loads.
- **Independent of the Pi.** The Pi's job and the AWS job both need only the
  tests. Neither names the other, so a failed AWS deploy leaves the Pi's
  deploy green, and the run as a whole red.
  - The workflow used to have one concurrency group for the whole run. With
    a second deploy in the run, the next push's Pi deploy would have queued
    behind this push's AWS deploy. Each deploy job now has its own group.
  - The price: two pushes close together can finish their tests out of
    order, and then the older commit's image is deployed last. The Pi is
    immune, because its script deploys whatever `main` holds. The next push
    corrects AWS. Accepted for a repo with one committer.
- **Signing in.** No stored AWS key and no third-party action. The job asks
  GitHub for its OIDC token (`ACTIONS_ID_TOKEN_REQUEST_URL`, audience
  `sts.amazonaws.com`) and calls `aws sts assume-role-with-web-identity`
  itself. The credentials last an hour. The repo's Actions policy is
  unchanged.
- **Nothing identifying in the log.** Workflow logs are public.
  - The role's ARN is the Actions secret `AWS_DEPLOY_ROLE_ARN`, the only
    setting stored in GitHub. The job takes the account ID from it, so there
    is no second secret to keep in step.
  - The job never asks AWS who it is, and sends the answers that hold an
    ARN to `/dev/null`.
  - Docker's push output names the registry, whose name starts with the
    account ID (8 lines in a test run). So the image is built under a local
    name, with its full build log, and pushed quietly.
  - As a backstop the job masks the account ID, the token and the
    credentials, so GitHub prints `***` for any of them in an error message.
- **Tags.** Each image is pushed as the commit's short hash and as `latest`.
  The function is pointed at the hash. `latest` is only what Terraform would
  create the function from after a rebuild.
- **Warming.** One request for `/api/health` through CloudFront, with a
  `since` value no one has sent before. `since` is part of the cache key and
  the health check ignores it, so the request always reaches the function.
  Invoking the function directly would have needed a new permission on the
  deploy role. If the function does not answer `{"status":"ok"}` in three
  tries, the job fails before the cache is cleared.
- **No automatic rollback.** A function that fails on the new image fails
  the job, and the Lambda error alarm fires on real traffic. The image from
  the deploy before stays in the repository (it keeps two), and
  `infra/README.md` has the command to go back to it.
- **The distribution's ID** is written in the workflow file. It is not a
  secret and holds no account ID. It changes only if the distribution is
  rebuilt.
- **The deploy role's policy is unchanged.** Every call the job makes was
  already allowed.

Tested before the merge:

- **The hostname.** A certificate issued by Amazon for
  `cloud.airmon.utoker.com` that `curl` accepts with its own CA list;
  `/api/health`; the page and its script bundle; the last hour's readings,
  with the newest minute 80 seconds old; HTTP redirects to HTTPS; POST
  answers 403; a TLS 1.1 connection is refused. `terraform plan` reports no
  changes after the apply.
- **The role's policy,** with IAM's policy simulator: the 13 actions the job
  can call are allowed on the repository, the function and the
  distribution. 17 others are denied, among them deleting or reconfiguring
  any of the three, invoking the function, reading or writing the table,
  and anything in IAM.
- **The job's steps, run by hand** from the workflow file's own text, with
  the operator's session standing in for the role: build, push, update,
  warm, clear the cache, check the dashboard. The function has run that
  image since. The update took 13 seconds, the warm request 2.5 seconds
  and the invalidation 22 seconds. No step printed the account ID.
  CloudTrail's record of that run shows the calls it made: the seven ECR
  push and pull actions, `UpdateFunctionCode`, `GetFunctionConfiguration`,
  `CreateInvalidation` and `GetInvalidation`. All are in the role's policy.
- **The sign-in step, on a GitHub runner,** from a temporary workflow in the
  pull request (removed before the merge). It ran the job's real step. The
  token came back, parsed, and said `aud = sts.amazonaws.com` and
  `sub = repo:utoker/airmon:pull_request`. AWS refused it, as it must
  refuse a pull request, and the public log did not contain the account ID.
- Both pytest suites, the web build, the Terraform check and the Docker
  smoke test, in the pull request's CI.

Only a run on `main` can show: that AWS accepts the token of a run on
`main` (the trust policy lists `repo:utoker/airmon:ref:refs/heads/main`,
the same format as the pull request's subject above), and that the role's
credentials are enough for the real push and update, which the simulator
and CloudTrail support but do not replace.

## After Phase 5

### The replica notice (2026-12-07)

The dashboard now says when it is showing the replica's data.

- **How the dashboard knows.** The replica's server adds the header
  `X-Airmon-Source: replica` to every response: the API, the page, errors.
  The Pi's server never sends it. `web/src/api.ts` reads it from each
  readings answer.
  - Why a header and not a field in the JSON: the two servers return the
    same body, byte for byte, for the same buckets, and tests and the
    Phase 4 comparison rely on that. A header leaves the body alone.
  - Why not the hostname: with a failover in front of the main address, the
    replica's data can arrive at `airmon.utoker.com` too. The answer itself
    has to say where it came from.
  - CloudFront passes the header on and keeps it with each cached answer.
- **What it shows.** A banner under the range buttons, in one of two
  wordings, with the time of the newest point and, once that point is more
  than two buckets old, how long ago it was.
  - At the replica's own address: this is the cloud copy, it holds averages
    and runs a few minutes behind, and live readings are at the main
    address (a link).
  - At the main address (`LIVE_URL` in `web/src/App.tsx`): the monitor at
    home can't be reached and this is its cloud copy. That wording can only
    appear once something answers for the Pi at its own address.
- **The age matters most in an outage.** The replica stops receiving when
  the Pi stops sending, so hours into an outage its newest point is hours
  old. The banner says so ("3:31 PM (4 h ago)").
- **Tests.** The replica marks the API, an error and an unknown path, and
  the Pi's server marks nothing (DynamoDB Local). One more test runs
  without DynamoDB and covers the page. The comparison of the two servers'
  bodies is unchanged.
- **Checked in a browser** on a local pair: a server on SQLite fed by the
  simulator, the real replicator pushing to DynamoDB Local, and a replica
  server on that table. The replica's page shows the banner and per-minute
  points. The other server's page shows no banner and 5-second points.
- **Checked live after the merge (2026-12-08).** Both deploys passed.
  `cloud.airmon.utoker.com` sends the header on the page, on `/api/health`
  and on `/api/readings`, also when CloudFront answers from its cache, and
  its page shows the banner with the newest point's age. `airmon.utoker.com`
  sends no header and shows no banner.

### The failover at the main address (live since 2026-12-08)

A Cloudflare Worker for the route `airmon.utoker.com/*`, in `worker/`. It
passes each request to the Pi and, when the Pi does not answer, returns the
replica's answer for the same path. `worker/README.md` has the rules, the
limits and the deploy. It was deployed on 2026-12-08 and the live tests
below passed.

- **Why a Worker.** The plan named it. The alternatives were checked again:
  - Cloudflare's load balancer does this job and costs 5 USD a month.
  - Switching the DNS record to CloudFront during an outage needs something
    outside the Pi to notice the outage and hold a Cloudflare token, plus a
    second certificate and alias on the distribution.
  - A fallback inside the dashboard covers a page that is already open, but
    not a visitor who arrives during the outage, and that is the main case.
- **What counts as down:** no response started within 4 seconds, a failed
  connection, Cloudflare's 520 to 526 and 530, and Caddy's 502, 503 and 504.
  A 404, 400 or 500 is the Pi's own answer and is passed on.
- **Read-only.** Only GET and HEAD fail over. Every other method goes to the
  Pi and nowhere else.
- **No change to the Pi, to AWS or to the dashboard.** The replica already
  marks its answers (the notice above), so the dashboard shows "The monitor
  at home can't be reached right now" at the main address by itself. The
  page and its script bundle have the same file names on both sides for the
  same commit (checked on the deployed pair), so a page from one and a
  bundle from the other still fit.
- **A deploy now shows the notice for a few seconds.** The Pi's server
  restarts on every deploy and Caddy answers 502 meanwhile. Those requests
  are now answered by the replica. That is the truth at that moment, and
  better than the error it replaces.
- **Skipping a dead Pi.** After a failure that took 2 seconds or more,
  requests go straight to the replica for 30 seconds. Kept in the Worker's
  memory only, so it is a shortcut and not a guarantee. The live test
  showed what that means: a browser, which keeps one connection, pays the
  4 seconds once. A client that opens a new connection per request lands
  on a different copy of the Worker most times and pays them most times.
- **The free plan's limit is the weak point.** 100,000 Worker requests a day
  for the account, and one open dashboard makes 17,280. The route must be
  set to fail open, so that past the limit requests go to the Pi as if the
  Worker were not there. Failing closed would turn a busy day into an
  outage of the main site, which is the opposite of the point.
- **Deployed by hand** with `worker/deploy.sh`, not from GitHub Actions: it
  changes rarely, and this keeps a Cloudflare token out of GitHub.
- **The token is the Pi's own.** The first plan was a second token for
  `wrangler` on the workstation. The operator chose to widen the token the
  Pi already holds for DDNS instead: `Workers Scripts: Edit` on the account
  and `Workers Routes: Edit` on the zone were added to it. So the script
  makes every API call on the Pi over SSH, with `curl`, and the token never
  leaves the Pi. The cost: someone who gets into the Pi could replace the
  Worker. That token could already repoint the site's DNS record, which is
  about the same power.

Tested before any deploy:

- **17 unit tests** (`node --test`, no dependencies), with the Worker's
  `fetch` and clock replaced: pass-through, each status that means down, a
  refused connection, a hang, the 30-second skip and its end, a fast failure
  not starting it, POST and the other methods never reaching the replica,
  both sides down, a slow body not being cut off by the timeout, no cookies
  or credentials sent to the replica, and a wrong replica address not making
  the Worker call itself. CI runs them on pull requests.
- **In Cloudflare's runtime on this machine** (`wrangler dev` 4.166.0), in
  front of a local pair: a SQLite server fed by the simulator, and a replica
  server on DynamoDB Local filled by the real replicator.

  | The local "Pi" | Who answered | Time |
  |---|---|---|
  | up | the Pi, 5-second points | 0.05 s |
  | frozen (accepts, never answers) | the replica, per-minute points | 4.0 s |
  | frozen, next request | the replica | 0.02 s |
  | answering again, inside the 30 seconds | the replica | 0.02 s |
  | answering again, after the 30 seconds | the Pi | 0.02 s |
  | stopped (refuses at once) | the replica | 0.02 s |
  | restarted | the Pi, on the next request | 0.01 s |

  In a browser on that setup, an open dashboard switched to the replica's
  data and showed the notice within one poll of the server stopping, and
  went back to live data and no notice 9 seconds after it restarted.
- **The rehearsal found one bug.** The check that stops the Worker from
  calling itself compared hostnames only, and locally everything is
  `localhost`, so it blocked the replica. It now compares host and port.
- **The notice's wording at the main address,** in a browser whose requests
  for `airmon.utoker.com` were answered by the local replica.
- `wrangler deploy --dry-run` builds it: 3.4 KiB.

Live, on 2026-12-08, polling `/api/readings` at the main address once a
second from outside:

| What was done on the Pi | At the main address | Failed requests |
|---|---|---|
| Nothing (Worker just deployed) | The Pi's answers, no replica header | 0 |
| `airmon-server` stopped for 40 s | The replica from the same second, 0.25 to 0.9 s per answer. The Pi again 1 s after the start | 0 |
| All traffic to port 443 dropped for 60 s | The replica. 4.2 to 5.3 s for an answer that waited out the timeout, 0.2 to 0.3 s for one that skipped the Pi. The Pi again in the second the block ended | 0 |

- **In a browser during a second block of port 443:** the page appeared
  after 4.5 seconds with the notice "The monitor at home can't be reached
  right now", with per-minute points and the newest point's age. Every poll
  after the first took 0.1 to 0.3 seconds. When the block ended, the open
  page went back to 5-second points and no notice without a reload.
- **One answer came from the replica 11 seconds after the block ended.**
  That is the 30-second skip in a copy of the Worker that had not tried the
  Pi again yet. Expected, and the same as in the rehearsal.
- **The block was two `iptables` rules, not the `ufw` rule first planned.**
  `ufw` lets packets of connections that are already open pass before its
  own rules, and Cloudflare keeps its connections to the Pi open, so a
  `ufw` rule would not have looked like a dead connection.
- **Nothing was lost on the Pi.** The buffer held no unsent reading after
  the server's stop, and the purifiers missed at most two polls.
- **Response times** for `/api/health` on one open connection, 24 requests
  per run: medians of 80 to 145 ms with the Worker (six runs) and 76 and 91
  ms without it (two runs). The difference is inside the noise between
  runs.
- **The route fails open.** The API accepted `request_limit_fail_open` when
  the route was created and returns it as `true`.
- **`deploy.sh` itself:** `status`, `off` (the Pi answered directly, as
  before the Worker) and a new deploy were each run against the live site.

Found while deploying: the Pi's dead-man's-switch script in the homelab repo
(`scripts/healthcheck.sh`) pinged healthchecks.io whenever the main address
returned 200. With the Worker in place the replica returns that 200 when
the path to the Pi is broken, so a dead Caddy or a lost port-forward would
have stopped raising the alarm. The script now fails the check when the
answer carries the replica's header (homelab pull request 23).

Not tested:

- What happens past the daily limit. That would take 100,000 requests in a
  day. The setting is in place; its effect has not been seen.
- A real outage. Both tests lasted about a minute. In a long one the
  replica's newest point gets older, and the notice says by how much.
- An outage of the replica while the Pi is also down, outside the unit
  tests.

## Still open

- **Not seen yet:** DynamoDB deleting an expired minute item, a real outage
  and replay through the replicator, and a certificate renewal.

## Rules for every phase

- **Work on a branch and open a pull request. Never push to `main` directly.**
  A push to `main` triggers `.github/workflows/deploy.yml`, which deploys to the
  live Pi through a self-hosted runner. Pull request code must never reach that
  runner.
- This is a public repo. Never commit IP addresses, MAC addresses, the tailnet
  name, email addresses, AWS account IDs, Terraform state, `*.tfvars` files, or
  secrets. Use placeholders or variables.
- Phases 1 and 2 do not touch the Pi, the homelab repo, or any AWS resource.
- The README describes only what exists. Do not describe AWS, Lambda, or
  DynamoDB as built until the phase that builds them has landed.
- No em dashes in any file. Rewrite the sentence instead.
- Commit messages and pull request text carry no AI attribution lines.
- For base image tags, GitHub Actions versions, the Lambda container setup, and
  CloudFront in front of a Lambda function URL, check current documentation
  instead of relying on memory.
