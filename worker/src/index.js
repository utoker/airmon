// airmon failover: a Cloudflare Worker on airmon.utoker.com/*.
//
// It passes each request to the Pi, as Cloudflare did before it existed. If
// the Pi does not answer, it fetches the same path from the cloud replica
// (docs/cloud-replica.md) and returns that. The replica marks its answers
// with an X-Airmon-Source header, so the dashboard shows its "can't be
// reached" notice by itself.
//
// Rules it keeps:
//   - Only GET and HEAD fail over. Anything else goes to the Pi and nowhere
//     else: the replica is read-only.
//   - Only "nobody home" counts as down (DOWN_STATUSES, a timeout, a network
//     error). A 404, a 400 or a 500 is the Pi's own answer and is passed on.
//   - If the replica cannot answer either, the Pi's own failure is returned.
//
// README.md in this directory has the limits, the tests and the deploy.

// Cloudflare's own answers when it cannot get one from the Pi (52x, 530),
// and Caddy's when the server behind it is down or restarting (502 to 504).
export const DOWN_STATUSES = new Set([502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530]);

// How long the Pi gets to start answering. It normally takes well under a
// second. When the home connection is dead, Cloudflare itself would wait
// about 15 seconds before giving up.
const ORIGIN_TIMEOUT_MS = 4000;

// After the Pi was slow to fail, requests skip it for this long and go
// straight to the replica, so a viewer does not wait out the timeout on
// every request of an outage. Then one request tries the Pi again.
const SKIP_ORIGIN_MS = 30000;

// A failure that took at least this long opens the skip window. A fast
// failure (connection refused, a 502 during a restart) does not: trying the
// Pi again costs nothing, and it is back within seconds after a deploy.
const SLOW_FAILURE_MS = 2000;

// The replica's first answer after a deploy can take several seconds.
const REPLICA_TIMEOUT_MS = 15000;

// Request headers worth repeating to the replica. Cookies, credentials and
// the visitor's address stay behind. (Compression is the runtime's business
// on both legs.)
const REPLICA_REQUEST_HEADERS = ["accept", "if-none-match", "if-modified-since"];

export function createFailover({
  fetchImpl = (...args) => fetch(...args),
  now = () => Date.now(),
  originTimeoutMs = ORIGIN_TIMEOUT_MS,
  skipOriginMs = SKIP_ORIGIN_MS,
  slowFailureMs = SLOW_FAILURE_MS,
  replicaTimeoutMs = REPLICA_TIMEOUT_MS,
} = {}) {
  // Kept in this instance's memory only. Cloudflare runs several instances
  // and restarts them at will, so this is a shortcut, not a record: the
  // worst case is one more request that waits for the Pi.
  let skipOriginUntil = 0;

  // fetch() that gives up if no response has started within `ms`. Once the
  // headers are in, the body may take as long as it needs.
  async function fetchWithin(ms, input, init = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    try {
      return await fetchImpl(input, { ...init, signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }
  }

  async function fromReplica(request, env) {
    const here = new URL(request.url);
    let target;
    try {
      target = new URL(here.pathname + here.search, env.REPLICA_ORIGIN);
    } catch {
      return null; // REPLICA_ORIGIN missing or not a URL
    }
    // Asking this same host would come straight back here.
    if (target.host === here.host) return null;

    const headers = new Headers();
    for (const name of REPLICA_REQUEST_HEADERS) {
      const value = request.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    try {
      return await fetchWithin(replicaTimeoutMs, target, {
        method: request.method,
        headers,
        redirect: "manual",
      });
    } catch {
      return null;
    }
  }

  // Ask the Pi. Returns its answer when that settles the request, and
  // otherwise { down } with the "nobody home" answer, if there was one.
  async function askPi(request) {
    const started = now();
    let down = null;
    try {
      const response = await fetchWithin(originTimeoutMs, request);
      if (!DOWN_STATUSES.has(response.status)) return { answer: response };
      down = response;
    } catch {
      // No answer at all: timed out, refused, or the network failed.
    }
    if (now() - started >= slowFailureMs) skipOriginUntil = now() + skipOriginMs;
    return { down };
  }

  return async function handle(request, env) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return fetchImpl(request);
    }

    const skipped = now() < skipOriginUntil;
    let fromPi = null; // the Pi's answer, if it is one that means "down"
    if (!skipped) {
      const pi = await askPi(request);
      if (pi.answer) return pi.answer;
      fromPi = pi.down;
    }

    const replica = await fromReplica(request, env);
    if (replica !== null && replica.status < 500) {
      // The Pi's unread answer would otherwise hold its connection open.
      fromPi?.body?.cancel().catch(() => {});
      return replica;
    }

    // The replica is no help. If the Pi was skipped, it gets its turn now.
    if (skipped) {
      const pi = await askPi(request);
      if (pi.answer) return pi.answer;
      fromPi = pi.down;
    }

    // Say what the Pi said, or that nothing answered.
    if (fromPi !== null) return fromPi;
    if (replica !== null) return replica;
    return new Response("airmon: the monitor and its cloud copy are both unreachable.\n", {
      status: 504,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
    });
  };
}

const handle = createFailover();

export default {
  fetch(request, env) {
    return handle(request, env);
  },
};
