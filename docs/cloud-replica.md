# Cloud replica plan

Status: approved 2026-12-04. All prerequisites and decisions done 2026-12-07.
Phases 1 (Docker), 2 (storage interface) and 3 (AWS infrastructure) built
2026-12-07. The replica answers at <https://d3uh7rt73ve11j.cloudfront.net>
with an empty table: phases 4 (replication) and 5 (deploy, hostname) are not
built yet. Update the status line and the phase table as phases land.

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
live in the `utoker/homelab` repo). It pushes each completed minute bucket and
hour bucket to DynamoDB. It keeps a local watermark and advances it only after
AWS confirms the write, the same principle as the agent's `buffer.db` queue.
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
| 4. Replication | Replicator in this repo, systemd timer in homelab, throttled one-time backfill, healthchecks.io ping | Cloud data matches the Pi's for the same range | Not started |
| 5. Deploy and docs | GitHub Actions deploy to AWS, the `cloud.airmon.utoker.com` hostname, README architecture update | A push to `main` updates both the Pi and AWS | Not started |

Optional later: a Cloudflare Worker that fails over at the main URL.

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
  2026-12-07; it gets mail once the link in AWS's confirmation email is
  clicked.
- **The deploy role.** `airmon-deploy`, assumed by GitHub Actions through
  OIDC from this repo's `main` branch only. It may push the image, update
  the function and clear the cached page. The repo was created on
  2026-07-14, one day before GitHub's cutoff, so its tokens use the older
  subject format; the role also accepts the newer one with fixed IDs.
- **The replicator's user.** `airmon-replicator`: `PutItem` and `UpdateItem`
  on the table, nothing else, no key yet.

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
