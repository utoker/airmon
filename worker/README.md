# worker: failover at the main address

A Cloudflare Worker that sits in front of `airmon.utoker.com`. A Worker is a
small script Cloudflare runs at its own edge, before a request reaches the
Pi. This one answers from the cloud replica
([docs/cloud-replica.md](../docs/cloud-replica.md)) when the Pi can't be
reached, so the main address keeps showing the history through an outage.

```
                         the Pi answers
browser -> Cloudflare -> Worker ---------> the Pi (Caddy, FastAPI)
                           |
                           | the Pi does not answer
                           v
                         cloud.airmon.utoker.com (CloudFront, Lambda, DynamoDB)
```

The dashboard needs no change for it. The replica marks its answers with an
`X-Airmon-Source: replica` header, and the dashboard shows its notice when
it sees one. At the main address the notice reads "The monitor at home
can't be reached right now."

## What it does

All of it is [src/index.js](src/index.js), with no dependencies.

- **GET and HEAD** go to the Pi first. If the Pi answers, that answer is
  returned untouched.
- **"The Pi does not answer"** means one of:
  - no response started within 4 seconds, or the connection failed
  - Cloudflare's own "origin is down" answers: 520 to 526 and 530
  - Caddy's answers while the server behind it is down or restarting: 502,
    503, 504
- Then the same path and query are fetched from the replica and returned.
  Only `Accept` and the two cache-check headers travel with it. Cookies and
  the visitor's address do not.
- **A 404, 400 or 500 from the Pi is the Pi's answer** and is passed on. The
  replica is for outages, not for covering up errors.
- **Every other method** (POST and so on) goes to the Pi only. The replica
  is read-only, and Caddy refuses those on the public site anyway.
- **If the replica can't answer either**, the visitor gets the Pi's own
  failure, as before the Worker existed.
- **Skipping a dead Pi.** When the Pi was slow to fail (2 seconds or more,
  which means a timeout), requests go straight to the replica for the next
  30 seconds, then one request tries the Pi again. Without this, every
  request of an outage would wait 4 seconds. A fast failure, like the 502s
  during a deploy's restart, does not start the 30 seconds.
  - This is kept in the Worker's memory, and Cloudflare runs several copies
    of a Worker. Treat it as a shortcut: the worst case is one more request
    that waits 4 seconds.

What a visitor sees:

| Situation | At `airmon.utoker.com` |
|---|---|
| Pi up | Live data, as before |
| Pi's server restarting (a deploy) | The replica for a few seconds, with the notice, then live again |
| Pi or home internet down | The replica, with the notice and the age of its newest point |
| Pi down and AWS down | Cloudflare's error page, as before |

## Limits

- **100,000 requests a day** on Cloudflare's free Workers plan, counted
  across the account and reset at midnight UTC. Every request for the main
  address counts, and one open dashboard makes 17,280 a day (one poll every
  5 seconds). That is five to six dashboards open around the clock.
- **Past the limit, the route must fail open.** A route can "fail open"
  (requests skip the Worker and go to the Pi, as if it were not there) or
  "fail closed" (visitors get Cloudflare's error 1027). This one is set to
  fail open, so a busy day costs the failover until midnight UTC and nothing
  else. Failing closed would let a busy day take the main site down.
  - The setting belongs to the route, not to the Worker's code, and
    `wrangler.jsonc` cannot set it. `deploy.sh` sets it when it creates the
    route. In Cloudflare's dashboard it is the route's failure mode, reached
    by editing the route.
  - Not tested: what happens past the limit. That would take 100,000
    requests in a day.
- **It does not help when Cloudflare itself is down**, or when DNS for
  `utoker.com` is.
- **It does not exist on the home LAN.** Devices that use the Pi's own DNS
  resolve the name to the Pi's LAN address and never pass through
  Cloudflare.
- **A 200 from the main address no longer proves the Pi is reachable.** A
  monitor that asks the public address must also check that the answer has
  no `X-Airmon-Source` header. The homelab repo's `scripts/healthcheck.sh`
  does.
- **The replica is behind.** It holds per-minute and per-hour averages, up to
  about 7 minutes old in normal times, and during an outage it ends where
  the Pi's last push ended.
- **Other paths.** The replica has only `/api/health`, `/api/readings` and
  the dashboard. During an outage `/api/purifier/...` at the main address
  answers 404. The purifiers themselves use the LAN address and never pass
  through Cloudflare.

## Tests

```bash
cd worker
node --test
```

Node 22 or later, nothing to install. The tests swap the Worker's `fetch`
and clock for stand-ins and cover each rule above. CI runs them on pull
requests.

## Running it locally

`wrangler` is Cloudflare's command-line tool. `wrangler dev` runs the Worker
on this machine in the same runtime Cloudflare uses, with a local server
standing in for the Pi and another for the replica:

```bash
cd worker
npx wrangler@4.166.0 dev --port 8787 \
  --local-upstream localhost:8000 --upstream-protocol http \
  --var REPLICA_ORIGIN:http://localhost:8002
```

- Port 8000: `docker compose up` from the repo root, or uvicorn on SQLite.
- Port 8002: a second server with `AIRMON_STORE=dynamodb` on DynamoDB Local.
- Then stop or freeze (`kill -STOP`) the server on 8000 and watch
  <http://localhost:8787> switch to the replica and back.

One difference from production: locally, a stopped server makes `fetch`
throw. At Cloudflare, per its documentation, the same thing arrives as a
521 or 522 response, and the Worker treats both as "does not answer". In
the live tests neither was seen: a stopped server showed as Caddy's 502,
and a Pi that dropped every packet showed as the Worker's own 4-second
timeout, which ends the wait before Cloudflare's.

## Deploying

By hand, with [deploy.sh](deploy.sh). It changes rarely, and a manual deploy
keeps a Cloudflare token out of GitHub.

```bash
cd worker
./deploy.sh          # run the tests, upload src/index.js, make sure the route exists
./deploy.sh status   # show what Cloudflare has, change nothing
```

From the first deploy on, every request for `airmon.utoker.com` passes
through the Worker.

- **Where it runs.** The script starts on a workstation, but every call to
  Cloudflare's API is made on the Pi over SSH (`ssh airmon`), with the token
  the Pi already holds for DDNS in `/etc/homelab/cloudflare.env`. The token
  never leaves the Pi, and the script prints neither it nor the account ID.
- **What the token must be allowed to do**, besides editing DNS: `Workers
  Scripts: Edit` on the account and `Workers Routes: Edit` on the zone
  `utoker.com`. Add them with the token's Edit in Cloudflare's dashboard,
  not with Roll: Edit keeps the token's value, Roll replaces it and stops
  DDNS until the Pi has the new one.
- **Why not `wrangler deploy`.** It would need the token on the workstation.
  The script sends the same thing with `curl`: one upload of the module with
  its settings, then the route. The name, the route and `REPLICA_ORIGIN` are
  read from `wrangler.jsonc`, the file `wrangler dev` uses.
- **The route is created failing open** (see Limits), and a later deploy
  corrects it if someone changed it. The API field for this,
  `request_limit_fail_open`, is not in Cloudflare's API reference. The API
  accepts it and returns it, and `./deploy.sh status` shows it.
- **It ends by asking the main address for `/api/health`** and fails if the
  answer is not the Pi's own.

Never commit the token or the account ID. Nothing in this directory holds
either.

## Turning it off

```bash
./deploy.sh off      # removes the route; the uploaded Worker stays, unused
./deploy.sh          # puts it back
```

Requests then go straight to the Pi again, as they did before. Nothing on
the Pi or in AWS depends on the Worker. If the Pi itself is down, which is
when SSH to it fails too, remove the route in Cloudflare's dashboard
instead: Workers & Pages, `airmon-failover`, Settings, Domains & Routes.
