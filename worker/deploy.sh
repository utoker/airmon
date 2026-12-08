#!/usr/bin/env bash
# Deploy the failover Worker, or take it out of the request path.
#
#   ./deploy.sh        upload src/index.js and make sure the route exists
#   ./deploy.sh off    remove the route: requests go straight to the Pi again
#   ./deploy.sh status show what Cloudflare has
#
# It runs from a workstation, but every call to Cloudflare's API is made on
# the Pi over SSH, with the token in /etc/homelab/cloudflare.env. The token
# never leaves the Pi, and nothing here prints it, the account ID or the
# zone ID. The name, the route and REPLICA_ORIGIN come from wrangler.jsonc,
# so `wrangler dev` and this script read the same file.
#
# README.md has what the token must be allowed to do.
set -euo pipefail

PI="${AIRMON_PI_SSH:-airmon}"
action="${1:-deploy}"
cd "$(dirname "$0")"

case "$action" in
  deploy|off|status) ;;
  *) echo "usage: $0 [deploy|off|status]" >&2; exit 2 ;;
esac

work="$(mktemp -d)"
remote=""
cleanup() {
  rm -rf "$work"
  if [ -n "$remote" ]; then ssh "$PI" "rm -rf '$remote'" || true; fi
}
trap cleanup EXIT

# wrangler.jsonc is JSON plus whole-line // comments.
node - "$work" <<'NODE'
const fs = require("node:fs");
const path = require("node:path");
const out = process.argv[2];
const text = fs.readFileSync("wrangler.jsonc", "utf8").replace(/^\s*\/\/.*$/gm, "");
const config = JSON.parse(text);
const [route] = config.routes;
if (config.routes.length !== 1) throw new Error("expected exactly one route");
fs.writeFileSync(path.join(out, "metadata.json"), JSON.stringify({
  main_module: "index.js",
  compatibility_date: config.compatibility_date,
  bindings: Object.entries(config.vars ?? {}).map(([name, text]) => ({ type: "plain_text", name, text })),
}));
fs.writeFileSync(path.join(out, "settings.json"), JSON.stringify({
  name: config.name,
  pattern: route.pattern,
}));
fs.copyFileSync(config.main, path.join(out, "index.js"));
NODE

if [ "$action" = deploy ]; then
  node --check src/index.js
  node --test > "$work/tests.log" 2>&1 || { cat "$work/tests.log"; echo "tests failed, nothing deployed" >&2; exit 1; }
  echo "tests pass"
fi

remote="$(ssh "$PI" 'mktemp -d /tmp/airmon-failover.XXXXXX')"
scp -q "$work/metadata.json" "$work/settings.json" "$work/index.js" "$PI:$remote/"

ssh "$PI" "sudo python3 - '$remote' '$action'" <<'PY'
import json, subprocess, sys

folder, action = sys.argv[1], sys.argv[2]
env = {}
for line in open("/etc/homelab/cloudflare.env"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        env[key.removeprefix("export ").strip()] = value.strip().strip("'\"")
token, zone = env["CF_API_TOKEN"], env["CF_ZONE_ID_UTOKER"]
settings = json.load(open(f"{folder}/settings.json"))
name, pattern = settings["name"], settings["pattern"]
API = "https://api.cloudflare.com/client/v4"


def call(method, path, *extra):
    # The token goes to curl on stdin, so it is never in a process list.
    done = subprocess.run(
        ["curl", "-sS", "-m", "30", "-X", method, "-H", "@-", *extra, API + path],
        input=f"Authorization: Bearer {token}\n", capture_output=True, text=True)
    try:
        body = json.loads(done.stdout)
    except ValueError:
        sys.exit(f"{method}: no JSON answer from Cloudflare ({done.stderr.strip()[:200]})")
    if not body.get("success"):
        errors = [(e.get("code"), e.get("message")) for e in body.get("errors") or []]
        sys.exit(f"{method} refused by Cloudflare: {errors}")
    return body.get("result")


def json_body(data):
    return ["-H", "Content-Type: application/json", "--data", json.dumps(data)]


account = call("GET", f"/zones/{zone}")["account"]["id"]
routes = [r for r in call("GET", f"/zones/{zone}/workers/routes") if r.get("pattern") == pattern]
wanted = {"pattern": pattern, "script": name, "request_limit_fail_open": True}

if action == "deploy":
    result = call(
        "PUT", f"/accounts/{account}/workers/scripts/{name}",
        "-F", f"metadata=@{folder}/metadata.json;type=application/json",
        "-F", f"index.js=@{folder}/index.js;type=application/javascript+module")
    print(f"uploaded {name}: handlers {result.get('handlers')}, "
          f"compatibility date {result.get('compatibility_date')}")
    # Not reachable at a workers.dev address, only at the route.
    call("POST", f"/accounts/{account}/workers/scripts/{name}/subdomain",
         *json_body({"enabled": False, "previews_enabled": False}))
    if not routes:
        call("POST", f"/zones/{zone}/workers/routes", *json_body(wanted))
        print(f"route created: {pattern}")
    for route in routes:
        if any(route.get(key) != value for key, value in wanted.items()):
            call("PUT", f"/zones/{zone}/workers/routes/{route['id']}", *json_body(wanted))
            print(f"route corrected: {pattern}")
elif action == "off":
    for route in routes:
        call("DELETE", f"/zones/{zone}/workers/routes/{route['id']}")
        print(f"route removed: {pattern}")
    if not routes:
        print("there was no route to remove")

for route in call("GET", f"/zones/{zone}/workers/routes"):
    print("route:", {key: value for key, value in route.items() if key != "id"})
scripts = [s.get("id") for s in call("GET", f"/accounts/{account}/workers/scripts")]
print("Workers on the account:", scripts)
if name in scripts:
    print("workers.dev address:", call("GET", f"/accounts/{account}/workers/scripts/{name}/subdomain"))
PY

# From here, as any visitor: the Pi must be the one answering.
host="$(node -e 'console.log(JSON.parse(require("fs").readFileSync(process.argv[1])).pattern.split("/")[0])' "$work/settings.json")"
url="https://$host/api/health"
sleep 3
for attempt in 1 2 3; do
  answer="$(curl -sS -m 20 -o /dev/null -D - -w 'status %{http_code} in %{time_total}s' "$url" | grep -iE '^x-airmon-source|^status' | tr -d '\r' | tr '\n' ' ')"
  echo "$url: $answer"
  case "$answer" in
    *x-airmon-source*|*"status 5"*|*"status 000"*) [ "$attempt" = 3 ] && { echo "the Pi is not the one answering" >&2; exit 1; } ;;
    *) break ;;
  esac
  sleep 3
done
