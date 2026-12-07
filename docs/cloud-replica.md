# Cloud replica plan

Status: approved 2026-12-04. All prerequisites and decisions done 2026-12-07.
Phase 1 (Docker) built 2026-12-07; phases 2 to 5 are not built yet. Update the
status line and the phase table as phases land.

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
| 2. Storage interface | Read interface, DynamoDB backend, the same API tests run against both backends (DynamoDB Local in CI) | Both backends pass the same tests | Not started |
| 3. AWS infrastructure | Terraform: DynamoDB table (TTL on minute items to mirror the 90-day retention), ECR repository with a lifecycle rule, Lambda from the container image, CloudFront, scoped IAM (a deploy role assumed from GitHub Actions through OIDC, a write-only identity for the Pi's replicator), a Lambda error alarm | The cloud URL answers `/api/health` | Not started |
| 4. Replication | Replicator in this repo, systemd timer in homelab, throttled one-time backfill, healthchecks.io ping | Cloud data matches the Pi's for the same range | Not started |
| 5. Deploy and docs | GitHub Actions deploy to AWS, the `cloud.airmon.utoker.com` hostname, README architecture update | A push to `main` updates both the Pi and AWS | Not started |

Optional later: a Cloudflare Worker that fails over at the main URL.

Open measurement for Phase 2: the DynamoDB read cost of a 24-hour minute query
(about 1,440 items) was estimated from item sizes, not measured. Measure it and
adjust the cache time or the key design if it does not fit 25 read units.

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
