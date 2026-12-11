# airmon

An end-to-end air quality monitor for my apartment. A Raspberry Pi 4 samples
three environmental sensors every 5 seconds and streams the readings to a
FastAPI service on the same Pi, which stores them in SQLite and serves a
React + Recharts dashboard.

Live at [airmon.utoker.com](https://airmon.utoker.com) (Cloudflare-proxied,
Caddy-terminated, running on the Pi itself). A read-only copy on AWS, at
[cloud.airmon.utoker.com](https://cloud.airmon.utoker.com), keeps serving the
history when the Pi or my home internet is down, and the main address
switches to it by itself until the Pi is back.

![The airmon dashboard over 24 hours: a PM spike and its decay, CO2 rising overnight, temperature and humidity](docs/dashboard.png)

I built this partly to know what I'm breathing and partly to practice building
a system that has to keep working when I am not looking at it: unattended for
months, tolerant of network outages, and cheap to operate long-term.

## What it measures

| Sensor | Metric | Interface |
| --- | --- | --- |
| Sensirion SPS30 | PM1.0 / PM2.5 / PM4.0 / PM10 (ug/m3) | UART3 (SHDLC, 115200 baud) |
| Winsen MH-Z19B | CO2 (ppm) | UART0 (9600 baud, 9-byte frames) |
| Si7021 / SHT21 / HTU21D (GY-21) | Temperature, relative humidity | I2C bus 1, address 0x40 |

## Architecture

```
     Browser                                   One ESP32 at each purifier
         |                                                  |
         | HTTPS via Cloudflare                             | GET target duty,
         |                                                  | every 30 s, LAN
         |                                                  |
+--------|--------------------------------------------------|----------------+
|        v                    Raspberry Pi 4                v                |
|  +------------------------------------------------------------------+      |
|  | Caddy   :443   public site, GET and HEAD only                    |      |
|  |         :8081  LAN only, GET /api/purifier/* only                |      |
|  +----------------------------------------------+-------------------+      |
|                                                 |                          |
|  sensors        agent.py                        v                          |
|                +-----------+        +------------------------+             |
|  SPS30   UART  | reads     |        | FastAPI 127.0.0.1:8000 |             |
|  MH-Z19B UART->| every 5 s |--POST->|  POST /api/readings    |<-----+      |
|  GY-21   I2C   +-----+-----+        |  GET  /api/readings    |      |      |
|                      |              |  GET  /api/purifier/*  |      |      |
|                      v              |  the built dashboard   |      |      |
|                 buffer.db           +-----------+------------+      |      |
|                 every reading,                  |          Home Assistant  |
|                 kept until a 2xx                v          reads readings, |
|                                     server.db              boosts purifier |
|                                     raw 5 s   14 days      on Litter-Robot |
|                                     minute    90 days      visits          |
|                                     hour      forever                      |
|                                         ^                                  |
|                                         | rollup, then checked prune       |
|                                     daily maintenance                      |
|                                                                            |
+----------------------------------------------------------------------------+
```

The cloud replica, fed from the Pi's `server.db`:

```
  server.db on the Pi                                  Browser
        |                                                 |
        | replicator, every 5 min:                        | HTTPS
        | the minute and hour buckets                     | cloud.airmon.utoker.com
        | that changed                                    |
+-------|-------------------------------------------------|------------------+
|       v                         AWS                     v                  |
|  +-----------+          +------------------+      +-------------+          |
|  | DynamoDB  |          | Lambda           |      | CloudFront  |          |
|  | minute    |<--Query--| the same FastAPI |<-----| caches each |          |
|  |  90 days  |          | image, read-only |      | answer 60 s |          |
|  | hour      |          | GET /api/readings|      | GET and     |          |
|  |  forever  |          | the dashboard    |      | HEAD only   |          |
|  +-----------+          +------------------+      +-------------+          |
|                                                                            |
+----------------------------------------------------------------------------+
```

The Pi's job is deliberately narrow: **read, timestamp, buffer, send**. It
does no analysis and holds no storage-of-record. If the network drops, every
reading lands in a local SQLite queue and is replayed on reconnect with a
UUID idempotency key, so nothing is lost and nothing is double-inserted.

The FastAPI service owns storage, aggregation, the read API and the purifier
target, and serves the built SPA too. Caddy in front terminates TLS, lets only
GET and HEAD through on the public site (the agent writes to 127.0.0.1
directly), and exposes just the purifier endpoint to the LAN on :8081.
Home Assistant runs on the same Pi and talks to FastAPI over loopback.

The cloud replica is the same server image with a second storage backend.
Every 5 minutes the Pi pushes the minute and hour buckets that changed to a
DynamoDB table, and a Lambda function answers `GET /api/readings` from that
table behind CloudFront. The Pi stays the system of record and never reads
from AWS; the replica takes no writes from the internet. It has no raw 5 s
tier, so its newest point is up to about 7 minutes old. It marks every
answer with an `X-Airmon-Source: replica` header, and the dashboard shows a
notice with the age of the newest point whenever the data on screen came
from the replica. Nothing in it is
always on, and it fits AWS's always-free allowances apart from about a cent
a month of image storage. The plan, the measurements and the costs are in
[docs/cloud-replica.md](docs/cloud-replica.md).

A Cloudflare Worker on `airmon.utoker.com` ([worker/](worker/)) does the
switching. It passes each request to the Pi, and when the Pi does not
answer within 4 seconds, or Cloudflare or Caddy report it down, it returns
the replica's answer for the same path. Only GET and HEAD fail over. With
the Pi's server stopped, or with its port 443 blocked, the main address
kept answering from the replica without one failed request, and went back
to the Pi within a second or two of its return. It runs on Cloudflare's
free plan, 100,000 requests a day, and its route fails open: past that
limit requests go to the Pi as if the Worker were not there.

## Interesting engineering decisions

- **Hand-rolled drivers over Blinka / CircuitPython.** This box runs one job
  unattended for years. Blinka's value is portability I do not need, and its
  dependency tree tends to break on OS upgrades. The GY-21 and MH-Z19B
  protocols are trivial and the SPS30's SHDLC (byte-stuffed, checksummed
  frames) is spelled out in the datasheet. Three small files in
  [pi/drivers/](pi/drivers/), no wheels to babysit.

- **SQLite as an offline queue.** [pi/buffer.py](pi/buffer.py) persists every
  reading with a `sent` flag. Readings are only marked sent after the server
  returns 2xx. On restart the queue is intact. A separate retention loop
  drops rows older than 7 days but only if `sent=1`, so unsent rows survive
  even long outages.

- **Tiered downsampling instead of a metrics database.** Storing raw 5-second
  samples forever would grow unbounded, but I wanted the full-resolution
  history for recent windows and something durable for long ranges. The
  server keeps three tables ([server/app/rollup.py](server/app/rollup.py)):
  - `readings`: raw 5s samples, kept 14 days
  - `readings_minute`: per-minute avg/min/max/count, kept 90 days
  - `readings_hour`: per-hour avg/min/max/count, kept forever

  Hour storage is ~2.3 MB/year, so the database settles near 100 MB
  indefinitely rather than growing without bound.

- **Check coverage before every prune.** The daily maintenance job
  ([server/app/maintenance.py](server/app/maintenance.py)) rolls raw rows up
  into minute and hour buckets, then prunes on hour boundaries so no bucket
  is ever split. Before deleting, and in the same transaction as the delete,
  it confirms that every bucket about to lose rows has an aggregate that
  already counts them. Otherwise that prune deletes nothing and the job
  exits non-zero. The rollup never replaces a stored aggregate with one
  built from fewer rows, so the permanent hour tier can't be shrunk by a
  recount over partly pruned data.

- **Fresh aggregates on the fly.** The daily rollup would leave the chart
  stale for up to 24 hours in aggregate tiers. The read API detects the gap
  between the last rolled-up bucket and now, aggregates raw rows on the fly
  for that portion, and stitches it onto the pre-rolled history so the 6h /
  24h / 7d views stay live-updating.

- **Auto tier selection.** The API picks the finest tier whose point count
  fits a 2000-point cap. The client just asks for a time range; the chosen
  resolution comes back in the response so the UI can label it. The cap is
  enforced, not just aimed for: an explicit `resolution` has to fit it too,
  and anything over it (say, three days of 5 s rows) is a 400.

- **A second storage backend instead of a second app.** The cloud replica
  runs the same Docker image as a local run, with `AIRMON_STORE=dynamodb`.
  `GET /api/readings` sits on a small read interface
  ([server/app/store.py](server/app/store.py)) with a SQLite and a DynamoDB
  implementation, and the same API tests run against both, so the same
  dashboard build works in both places. The replicator
  ([server/app/replicate.py](server/app/replicate.py)) signs its own
  DynamoDB requests with the standard library, so the Pi installs nothing
  new. Its writes are conditional: a replay can't replace a stored bucket
  with one built from fewer readings, the same rule the Pi's rollup follows.

- **App code vs. ops split into two repos.** This repo is app code. The
  systemd units, Caddy config, DNS, DDNS, and R2 backup wiring live in a
  separate homelab repo. Every commit here can be reasoned about without
  worrying about deployment concerns, and vice versa.

## Repo layout

```
pi/
  drivers/{sps30,mhz19b,gy21}.py   hand-rolled sensor drivers
  agent.py                         read loop + POST + retry + backoff
  buffer.py                        SQLite offline queue
  maintenance.py                   buffer prune (sent + aged)
  verify.py                        one-shot bring-up sanity check
  config.py                        env-driven config
  tests/                           pytest, no hardware needed (requirements-dev.txt)
server/
  app/main.py                      FastAPI: readings in and out, purifier target
  app/schema.py                    Pydantic request and response models
  app/db.py                        SQLite connection, schema, batch insert
  app/store.py                     read interface behind GET /api/readings, SQLite store
  app/dynamo.py                    DynamoDB store for the same interface (the cloud replica)
  app/replicate.py                 pushes minute and hour buckets to the cloud replica's table
  app/tx.py                        explicit transactions on autocommit connections
  app/rollup.py                    tiered aggregation, checked prune
  app/maintenance.py               daily rollup + checked prune + vacuum
  app/repair.py                    rebuild short hours from the minute tier
  app/purifier.py                  PM2.5 curve + boost -> purifier fan duty
  app/simulate.py                  made-up readings for local runs
  tests/                           pytest (requirements-dev.txt)
web/
  src/{App,api}.tsx                React 19 + Recharts SPA
purifier/                          ESPHome firmware for the purifiers' ESP32s
docs/                              README images, cloud replica plan
infra/                             Terraform for the cloud replica's AWS side
worker/                            Cloudflare Worker: the main address answers from the replica when the Pi does not
.github/workflows/                 CI (tests, type check, image smoke test), deploy to the Pi and to AWS
Dockerfile                         server + built dashboard in one image
compose.yaml                       local run: that image plus the simulator
CLAUDE.md                          project brief, phases, gotchas
```

## Run it locally with Docker

No sensors needed:

```bash
docker compose up --build
```

Then open <http://localhost:8000>. [compose.yaml](compose.yaml) runs the
server and the dashboard from one image ([Dockerfile](Dockerfile)), next to a
simulator ([server/app/simulate.py](server/app/simulate.py)) that posts
made-up readings to `POST /api/readings` the way the agent does: in batches,
one UUID per reading. It first fills the last 7 days, newest readings first
so the default one-hour view has data within seconds, then posts a reading
every 5 seconds. Each UUID comes from the reading's timestamp, so a restart
only fills the gap. The database lives in a named volume, and
`docker compose down -v` deletes it.

The image builds for amd64 and arm64, runs as a non-root user, and reads the
same environment variables as the server on the Pi (it sets `AIRMON_DB_PATH`
and `AIRMON_STATIC_DIR` itself). The Pi doesn't use it: its server still runs
under systemd. It also carries boto3 and the
[Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter), which
let the same image run on AWS Lambda for the cloud replica; a local run uses
neither. For dashboard work, `npm run dev` in `web/` proxies `/api` to
port 8000, so it runs against this stack with hot reload.

## Running locally

The three sensors are the interesting part; without them the agent has
nothing to read. But the server and SPA run fine against any SQLite file
that follows the schema.

Server:
```bash
cd server
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Server tests:
```bash
cd server
pip install -r requirements-dev.txt
pytest
```

`GET /api/readings` reads through a small store interface with two
implementations: SQLite, which the Pi runs, and DynamoDB, which the cloud
replica runs ([docs/cloud-replica.md](docs/cloud-replica.md); its AWS side
is in [infra/](infra/)). The read tests run against both stores, and the
replicator's tests write through the real wire format.
The DynamoDB half needs DynamoDB Local, an emulator that runs on your
machine and never contacts AWS; without it those tests are skipped:
```bash
docker run --rm -d -p 127.0.0.1:8001:8000 amazon/dynamodb-local:3.3.2
AIRMON_TEST_DYNAMODB_ENDPOINT=http://localhost:8001 pytest
```

Pi tests (fake serial and I2C, a local HTTP server; no sensors needed):
```bash
cd pi
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

Web:
```bash
cd web
npm install
npm run dev
npm run typecheck
```

CI runs both pytest suites, the web type check and build, the server tests
again with DynamoDB Local, the Docker image build and smoke test, a
Terraform format and validate check, and the failover Worker's tests on
every pull request.

A push to `main` deploys twice once the two pytest suites and the web build
pass ([.github/workflows/deploy.yml](.github/workflows/deploy.yml)); the
other four CI jobs run on pull requests alone. One job deploys to the Pi on
its self-hosted runner. The other builds the image on a GitHub-hosted
runner, pushes it to AWS, points the Lambda function at it and clears
CloudFront's cache. It signs in with a short-lived token from GitHub (OIDC),
so the repo holds no AWS key. The two jobs don't depend on each other: the
Pi's deploy never waits for the AWS one and never fails because of it.

Pi agent (only useful on real hardware with the wiring in
[CLAUDE.md](CLAUDE.md)):
```bash
cd pi
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
AIRMON_SERVER_URL=http://127.0.0.1:8000/api python3 agent.py
```

## Configuration

All runtime config is environment variables. The interesting ones:

| Variable | Default | What it controls |
| --- | --- | --- |
| `AIRMON_SAMPLE_INTERVAL_S` | `5` | Sensor sampling cadence |
| `AIRMON_MHZ19B_WARMUP_S` | `180` | Tag CO2 as unstable for this long after boot |
| `AIRMON_MHZ19B_DEVICE` | `/dev/ttyAMA0` | Serial device for CO2 sensor |
| `AIRMON_SPS30_DEVICE` | `/dev/ttyAMA3` | Serial device for PM sensor |
| `AIRMON_BUFFER_DB` | `~/.local/state/airmon/buffer.db` | Pi-side offline queue |
| `AIRMON_DB_PATH` | (server side) | Server storage-of-record |
| `AIRMON_STATIC_DIR` | (none) | Built dashboard for the server to serve |
| `AIRMON_STORE` | `sqlite` | Where `GET /api/readings` reads from. `dynamodb` makes the server a read-only replica (see [server/app/dynamo.py](server/app/dynamo.py)) |
| `AIRMON_TIER_RAW_DAYS` | `14` | Retention for 5s samples |
| `AIRMON_TIER_MINUTE_DAYS` | `90` | Retention for per-minute aggregates, on the Pi and in the cloud replica |
| `AIRMON_REPLICA_STATE` | `replicator.db` next to the server's database | Where the replicator keeps its place (see [server/app/replicate.py](server/app/replicate.py) for the rest of its settings) |
| `AIRMON_BUFFER_RETENTION_DAYS` | `7` | Retention for sent rows in buffer.db |
| `AIRMON_PURIFIER_FALLBACK_PCT` | `40` | Purifier fan duty when there is no recent PM2.5 |

## Purifier control

The server also runs two DIY air purifiers (PC fans plus a MERV-13 filter).
An ESP32 at each purifier drives its fans over Wi-Fi and polls
`GET /api/purifier/{name}/target` every 30 seconds for the duty to run. The
curve stays server-side, so the policy can change without a firmware push. If
the ESP32 can't reach the server, it runs a fixed 40% duty, not a cached
curve: the server and the PM sensor share the Pi, so no server means no PM
data for a curve to act on. The Pi's own GPIO isn't used for fan control.

<table>
  <tr>
    <td width="33%"><img src="docs/purifier-a.jpg" alt="Purifier A: a plywood box with a MERV-13 filter on its front, mounted high on the living-room wall"></td>
    <td width="33%"><img src="docs/purifier-a-inside.jpg" alt="Inside purifier A: three 140 mm PC fans along the top, the 12V barrel jack and the controller board at the bottom left"></td>
    <td width="33%"><img src="docs/purifier-a-controller.jpg" alt="Purifier A's controller: an ESP32 DevKit on a perfboard, an EY9 buck converter and Wago lever connectors"></td>
  </tr>
  <tr>
    <td>Purifier A, in the living room with the sensors.</td>
    <td>Inside: three ARCTIC P14 fans on one PWM wire, fed by one 12V adapter.</td>
    <td>Its controller: an ESP32 on a perfboard, powered from the same 12V through a small buck converter.</td>
  </tr>
</table>

Purifier B runs this way. Its ESP32 follows the server's target, falls back
to 40%, reports fan RPM, and gets a boost from Home Assistant during
Litter-Robot visits. B is in the bedroom, away from the PM sensor, so it runs
a fixed 40% instead of the curve. Purifier A has run the same way since
2026-12-06, on a copy of B's controller board, and follows the PM curve. Both
build from one shared ESPHome config ([purifier/](purifier/)); only the name,
target URL, hotspot name and API key differ.

`GET /api/purifier/{a|b}/target` returns the fan duty a purifier's ESP32
should run. For purifier A it averages PM2.5 over the last 5 minutes and maps
it through a piecewise-linear curve aimed at keeping PM2.5 under 1 ug/m3: 25%
at or below 0.5 ug/m3 (a quiet floor; "off" is manual), then 40% at 1, 60% at
2, 85% at 5, and 100% from 10 up. With no PM2.5 in the window it returns the
fallback duty and `"reason": "stale"`. Purifier B gets a fixed 40% with
`"reason": "fixed"`; its response still reports the PM2.5 average.

```json
{"purifier": "a", "duty_pct": 60, "pm25_avg": 2.0, "n": 58,
 "window_minutes": 5, "reason": "curve", "boost_until": null,
 "computed_at": "2026-10-31T17:00:00.000000+00:00"}
```

Unauthenticated, like `GET /api/readings`.

`POST /api/purifier/{a|b}/boost` with `{"minutes": N}` (0 to 60) sets the
target to 100%, or 60% from 22:00 to 08:00 local time, for the next N minutes,
with `"reason": "boost"`. If the normal duty is higher, it wins. It replaces
any running boost, and 0 clears it. Home Assistant calls it when a cat uses the Litter-Robot, because
the PM sensor can't see litter smell. Only loopback reaches it: Caddy rejects
POST from outside.

## Hardware notes

<p align="center">
  <img src="docs/hardware.jpg" width="420" alt="The Pi 4 on its PiPower UPS with the screw-terminal HAT, wired to the SPS30, MH-Z19B and GY-21">
</p>

The Pi 4 on its PiPower UPS, under the screw-terminal HAT. On the plywood in
front: the SPS30 (green), the MH-Z19B (gold) and, under the 4-pin plug, the
GY-21.

The full wiring diagram, gotchas, and bring-up runbook live in
[CLAUDE.md](CLAUDE.md). Highlights worth calling out:

- The SPS30's `SEL` pin must stay floating for UART mode. Wiring it to 5V
  destroys the sensor. Its wire is folded back and taped off.
- The MH-Z19B needs `dtoverlay=disable-bt` so it lands on the real PL011
  UART, not the mini-UART whose clock drifts with CPU load and silently
  corrupts readings under load.
- The Pi has built-in I2C pull-ups; do not add external ones.
- The GY-21 is on a lead away from the Pi body. The Pi runs warm and would
  bias the temperature reading, which corrupts RH, which corrupts any future
  PM humidity compensation.

## Future work

### Real-time clock

The Pi 4 has no battery-backed clock. After a power loss it boots with the last
time systemd-timesyncd saved, and only corrects it when NTP answers. Readings
taken before then get a wrong `captured_at`. After the power losses on
2026-11-05 and 2026-11-06, the first readings were stamped about 2 and 15
minutes early. After a long outage, or with the internet still down when power
returns, the error could be hours.

The planned fix is an Adafruit DS3231 RTC on the I2C bus at 0x68, which doesn't
clash with the GY-21 at 0x40. It gets wired through the screw-terminal HAT,
plus `dtoverlay=i2c-rtc,ds3231` in `/boot/firmware/config.txt`. (Avoid the
cheap ZS-042 boards: they try to charge a non-rechargeable coin cell.) Making
the agent wait for NTP is not the fix. With the internet down it would stop
recording, which breaks "never drop a reading".

### Low-battery shutdown

The Pi runs through a PiPower UPS (see CLAUDE.md), but it can't see a low
battery yet. A long outage still ends in a hard power cut. The plan is to wire
the PiPower's low-battery signal to GPIO27 and add `dtoverlay=gpio-shutdown`.
