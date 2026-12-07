# Cloud replica plan

Status: approved 2026-12-04. All prerequisites and decisions done 2026-12-07.
Phases 1 (Docker) and 2 (storage interface) built 2026-12-07; phases 3 to 5
are not built yet. Update the status line and the phase table as phases land.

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
CloudFront caches each range response for about 5 minutes so reads stay inside
the free allowance.

**Same API, second storage backend.** `GET /api/readings` in
`server/app/main.py` moves behind a small read interface with two
implementations: SQLite (the Pi, behavior unchanged) and DynamoDB (the cloud,
minute and hour tiers only). The dashboard code does not change.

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
| 3. AWS infrastructure | Terraform: DynamoDB table (TTL on minute items to mirror the 90-day retention), ECR repository with a lifecycle rule, Lambda from the container image, CloudFront, scoped IAM (a deploy role assumed from GitHub Actions through OIDC, a write-only identity for the Pi's replicator), a Lambda error alarm | The cloud URL answers `/api/health` | Not started |
| 4. Replication | Replicator in this repo, systemd timer in homelab, throttled one-time backfill, healthchecks.io ping | Cloud data matches the Pi's for the same range | Not started |
| 5. Deploy and docs | GitHub Actions deploy to AWS, the `cloud.airmon.utoker.com` hostname, README architecture update | A push to `main` updates both the Pi and AWS | Not started |

Optional later: a Cloudflare Worker that fails over at the main URL.

Open question for Phase 3, from the Phase 2 measurement: a 24-hour minute query
(1,440 items) costs about 48 read units, and the dashboard's requests never
share a URL, so the 5-minute CloudFront cache in the design would not hit. See
"Read cost" under Phase 2 detail.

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
  Phase 3.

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
