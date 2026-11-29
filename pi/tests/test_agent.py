"""Sending: a reading is marked sent only after the server answered 2xx, and
failed sends back off without losing anything. Runs against a real local
HTTP server so urllib's own behavior (errors, redirects, timeouts) is what
gets tested."""
import json
import threading
import time
import urllib.error
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agent
import config
from buffer import Buffer


class FakeServer:
    """Answers POST /api/readings with the next queued status (200 once the
    queue is empty) and records each request it saw."""

    def __init__(self):
        self.statuses: list[int] = []
        self.delay_s = 0.0
        self.requests: list[tuple[str, str, bytes]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.command, self.path, body))
                time.sleep(fake.delay_s)
                status = fake.statuses.pop(0) if fake.statuses else 200
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "/somewhere-else")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_POST = do_GET = _handle

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/api"
        threading.Thread(target=self.httpd.serve_forever, args=(0.05,), daemon=True).start()

    def posted_ids(self):
        return [r["id"] for m, _, b in self.requests if m == "POST"
                for r in json.loads(b)["readings"]]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


def make_cfg(url, **overrides):
    base = config.load()
    return config.Config(**{**base.__dict__, "server_url": url,
                            "post_batch_size": 50, "post_timeout_s": 2.0,
                            "backoff_initial_s": 2.0, "backoff_max_s": 120.0,
                            **overrides})


@pytest.fixture
def buf(tmp_path):
    return Buffer(str(tmp_path / "buffer.db"))


def fill(buf, n):
    ids = []
    for _ in range(n):
        r = {"id": str(uuid.uuid4()),
             "captured_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
             "pm25": 1.0, "co2_warming": False}
        buf.append(r)
        ids.append(r["id"])
    return ids


def test_2xx_marks_everything_sent(server, buf):
    ids = fill(buf, 5)
    assert agent.flush_all(make_cfg(server.url), buf) == 5
    assert buf.pending_count() == 0
    assert server.posted_ids() == ids
    method, path, _ = server.requests[0]
    assert (method, path) == ("POST", "/api/readings")


def test_server_error_leaves_rows_unsent(server, buf):
    fill(buf, 3)
    server.statuses = [500]
    with pytest.raises(urllib.error.HTTPError):
        agent.flush_all(make_cfg(server.url), buf)
    assert buf.pending_count() == 3


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_not_a_send(server, buf, status):
    # Before: urllib turned a 301/302/303 on the POST into a body-less GET,
    # and that GET's 200 got the batch marked sent.
    fill(buf, 2)
    server.statuses = [status]
    with pytest.raises(urllib.error.HTTPError):
        agent.flush_all(make_cfg(server.url), buf)
    assert buf.pending_count() == 2
    assert [m for m, _, _ in server.requests] == ["POST"]


def test_failure_midway_keeps_the_rest(server, buf):
    ids = fill(buf, 5)
    server.statuses = [200, 503]
    with pytest.raises(urllib.error.HTTPError):
        agent.flush_all(make_cfg(server.url, post_batch_size=2), buf)
    assert [r["id"] for r in buf.unsent(10)] == ids[2:]


def test_unreachable_server_leaves_rows_unsent(server, buf):
    fill(buf, 2)
    url = server.url
    server.close()
    with pytest.raises(urllib.error.URLError):
        agent.flush_all(make_cfg(url), buf)
    assert buf.pending_count() == 2


def test_timeout_leaves_rows_unsent(server, buf):
    # The server may still store this batch after we give up; the replay is
    # then counted as a duplicate by id (server tests cover that side).
    fill(buf, 2)
    server.delay_s = 1.0
    with pytest.raises(OSError):  # TimeoutError, or URLError wrapping it
        agent.flush_all(make_cfg(server.url, post_timeout_s=0.2), buf)
    assert buf.pending_count() == 2


def test_backoff_doubles_to_the_cap_and_resets():
    b = agent.Backoff(initial_s=2, max_s=120)
    assert b.ready(0)
    assert [b.failed(0) for _ in range(8)] == [2, 4, 8, 16, 32, 64, 120, 120]
    b.succeeded()
    assert b.ready(0)
    assert b.failed(0) == 2


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_try_flush_waits_out_the_backoff(server, buf):
    cfg = make_cfg(server.url)
    backoff = agent.Backoff(cfg.backoff_initial_s, cfg.backoff_max_s)
    clock = Clock()
    fill(buf, 1)
    server.statuses = [500, 500]

    agent.try_flush(cfg, buf, backoff, clock)  # fails, next try at +2 s
    assert len(server.requests) == 1
    clock.t += 1.9
    agent.try_flush(cfg, buf, backoff, clock)  # still backing off: no request
    assert len(server.requests) == 1
    clock.t += 0.1
    agent.try_flush(cfg, buf, backoff, clock)  # fails again, next try at +4 s
    assert len(server.requests) == 2
    assert backoff.delay_s == 4
    assert buf.pending_count() == 1

    clock.t += 4
    fill(buf, 1)
    agent.try_flush(cfg, buf, backoff, clock)  # succeeds, sends both
    assert buf.pending_count() == 0
    assert backoff.delay_s == 0 and backoff.ready(clock.t)
