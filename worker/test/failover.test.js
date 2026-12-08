// node --test, no dependencies. The Worker's fetch() and clock are swapped
// for stand-ins, so nothing here touches the network.
import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { DOWN_STATUSES, createFailover } from "../src/index.js";

const MAIN = "https://airmon.utoker.com";
const REPLICA = "https://cloud.airmon.utoker.com";
const env = { REPLICA_ORIGIN: REPLICA };

// A stand-in for the two servers. `pi` and `replica` say how each behaves:
// a status number, "refuse" (a network error), "hang" (never answers), or a
// function that returns a Response.
function world({ pi = 200, replica = 200, ...options } = {}) {
  const calls = [];
  const clock = { ms: 1_000_000 };
  const state = { pi, replica };

  function answer(how, who, signal) {
    if (typeof how === "function") return how();
    if (how === "refuse") return Promise.reject(new TypeError("connection refused"));
    if (how === "hang") {
      return new Promise((_, reject) => {
        signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    }
    const headers = who === "replica" ? { "x-airmon-source": "replica" } : {};
    return Promise.resolve(new Response(`${who} ${how}`, { status: how, headers }));
  }

  async function fetchImpl(input, init = {}) {
    const request = input instanceof Request ? input : new Request(input, init);
    const who = new URL(request.url).origin === REPLICA ? "replica" : "pi";
    calls.push({ who, method: request.method, url: request.url, headers: request.headers });
    return answer(state[who], who, init.signal);
  }

  const handle = createFailover({
    fetchImpl,
    now: () => clock.ms,
    originTimeoutMs: 20,
    replicaTimeoutMs: 20,
    slowFailureMs: 10,
    skipOriginMs: 30_000,
    ...options,
  });
  const get = (path = "/api/readings?since=2026-12-07T19%3A40%3A00.000Z", init) =>
    handle(new Request(MAIN + path, init), env);
  return { calls, clock, state, get, handle, who: () => calls.map((c) => c.who) };
}

test("the Pi answers: its answer is passed on and the replica is never asked", async () => {
  const w = world();
  const response = await w.get();
  assert.equal(await response.text(), "pi 200");
  assert.equal(response.headers.get("x-airmon-source"), null);
  assert.deepEqual(w.who(), ["pi"]);
});

test("the Pi's own errors are its answer, not an outage", async () => {
  for (const status of [301, 400, 404, 405, 422, 429, 500]) {
    const w = world({ pi: status });
    assert.equal((await w.get()).status, status);
    assert.deepEqual(w.who(), ["pi"], `status ${status}`);
  }
});

test("every 'nobody home' status fails over to the replica", async () => {
  for (const status of DOWN_STATUSES) {
    const w = world({ pi: status });
    const response = await w.get();
    assert.equal(response.status, 200, `status ${status}`);
    assert.equal(await response.text(), "replica 200");
    assert.equal(response.headers.get("x-airmon-source"), "replica");
    assert.deepEqual(w.who(), ["pi", "replica"]);
  }
});

test("a refused connection fails over", async () => {
  const w = world({ pi: "refuse" });
  assert.equal(await (await w.get()).text(), "replica 200");
});

test("the replica is asked for the same path and query, and for nothing personal", async () => {
  const w = world({ pi: 521 });
  await w.get("/api/readings?since=2026-12-07T19%3A40%3A00.000Z&until=x", {
    headers: {
      accept: "application/json",
      cookie: "session=secret",
      authorization: "Bearer secret",
      "cf-connecting-ip": "203.0.113.7",
      "if-none-match": '"abc"',
    },
  });
  const sent = w.calls[1];
  assert.equal(sent.url, `${REPLICA}/api/readings?since=2026-12-07T19%3A40%3A00.000Z&until=x`);
  assert.equal(sent.headers.get("accept"), "application/json");
  assert.equal(sent.headers.get("if-none-match"), '"abc"');
  for (const name of ["cookie", "authorization", "cf-connecting-ip"]) {
    assert.equal(sent.headers.get(name), null, name);
  }
});

test("HEAD fails over as HEAD", async () => {
  const w = world({ pi: 522 });
  const response = await w.get("/", { method: "HEAD" });
  assert.equal(response.status, 200);
  assert.deepEqual(w.calls.map((c) => c.method), ["HEAD", "HEAD"]);
});

test("anything but GET and HEAD goes to the Pi only, whatever it answers", async () => {
  for (const method of ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"]) {
    const w = world({ pi: 521 });
    const response = await w.handle(new Request(`${MAIN}/api/readings`, { method }), env);
    assert.equal(response.status, 521, method);
    assert.deepEqual(w.who(), ["pi"], method);
  }
});

test("the replica's own 4xx is a fair answer during an outage", async () => {
  // The replica has no purifier routes and no 5 s tier.
  const w = world({ pi: 521, replica: 404 });
  assert.equal(await (await w.get("/api/purifier/a/target")).text(), "replica 404");
});

test("a Pi that hangs is given up on, and then skipped for a while", async () => {
  const w = world({ pi: "hang", originTimeoutMs: 20, slowFailureMs: 0 });
  assert.equal(await (await w.get()).text(), "replica 200");
  assert.deepEqual(w.who(), ["pi", "replica"]);

  // Inside the window: straight to the replica, no waiting on the Pi.
  w.clock.ms += 29_000;
  assert.equal(await (await w.get()).text(), "replica 200");
  assert.deepEqual(w.who(), ["pi", "replica", "replica"]);

  // After it, the Pi is tried again, and it is back.
  w.clock.ms += 2_000;
  w.state.pi = 200;
  assert.equal(await (await w.get()).text(), "pi 200");
  assert.deepEqual(w.who(), ["pi", "replica", "replica", "pi"]);

  // And it stays in use.
  assert.equal(await (await w.get()).text(), "pi 200");
});

test("a fast failure does not start the skip window", async () => {
  // A restart after a deploy: 502 for a few seconds, each one instant.
  const w = world({ pi: 502, slowFailureMs: 2000 });
  assert.equal(await (await w.get()).text(), "replica 200");
  w.state.pi = 200;
  assert.equal(await (await w.get()).text(), "pi 200");
  assert.deepEqual(w.who(), ["pi", "replica", "pi"]);
});

test("both down: the Pi's own failure is returned", async () => {
  for (const replica of ["refuse", "hang", 500, 503]) {
    const w = world({ pi: 521, replica });
    const response = await w.get();
    assert.equal(response.status, 521, String(replica));
    assert.equal(await response.text(), "pi 521");
  }
});

test("nothing answers at all: a plain 504", async () => {
  const w = world({ pi: "refuse", replica: "refuse" });
  const response = await w.get();
  assert.equal(response.status, 504);
  assert.match(await response.text(), /both unreachable/);
  assert.equal(response.headers.get("cache-control"), "no-store");
});

test("a skipped Pi still gets its turn when the replica fails", async () => {
  const w = world({ pi: "hang", slowFailureMs: 0 });
  await w.get(); // opens the skip window
  w.state.pi = 200;
  w.state.replica = 503;
  assert.equal(await (await w.get()).text(), "pi 200");
  assert.deepEqual(w.who(), ["pi", "replica", "replica", "pi"]);
});

test("the timeout covers the wait for a response, not a slow body", async () => {
  // Headers at once, the body 60 ms later: three times the timeout.
  const slowBody = () =>
    new Response(
      new ReadableStream({
        async start(controller) {
          await new Promise((resolve) => setTimeout(resolve, 60));
          controller.enqueue(new TextEncoder().encode("a large answer"));
          controller.close();
        },
      }),
    );
  const w = world({ pi: slowBody, originTimeoutMs: 20 });
  assert.equal(await (await w.get()).text(), "a large answer");
  assert.deepEqual(w.who(), ["pi"]);
});

test("a wrong REPLICA_ORIGIN can't make the Worker call itself", async () => {
  // The route covers http and https alike, so the scheme makes no difference.
  for (const origin of [MAIN, MAIN.replace("https:", "http:"), undefined, "not a url"]) {
    const w = world({ pi: 521 });
    const response = await w.handle(new Request(`${MAIN}/`), { REPLICA_ORIGIN: origin });
    assert.equal(response.status, 521, String(origin));
    assert.deepEqual(w.who(), ["pi"]);
  }
});

test("the same hostname on another port is a different server", async () => {
  // A local run: the Worker, the Pi and the replica are all localhost.
  const calls = [];
  const handle = createFailover({
    fetchImpl: async (input, init = {}) => {
      const request = input instanceof Request ? input : new Request(input, init);
      calls.push(request.url);
      if (new URL(request.url).port === "8002") return new Response("replica");
      throw new TypeError("connection refused");
    },
  });
  const response = await handle(new Request("http://localhost:8000/api/health"),
    { REPLICA_ORIGIN: "http://localhost:8002" });
  assert.equal(await response.text(), "replica");
  assert.deepEqual(calls, ["http://localhost:8000/api/health", "http://localhost:8002/api/health"]);
});

test("the module exports what Cloudflare calls", () => {
  assert.equal(typeof worker.fetch, "function");
});
