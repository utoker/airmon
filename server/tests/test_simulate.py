"""app.simulate: made-up readings for local runs. They go through the real
ingest path, sit on the agent's 5 s grid, and a slot posted twice is stored
once, so reruns and retries are safe."""
from datetime import datetime, timezone

import pytest

from app import simulate
from app.schema import IngestResult

T = int(datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp())  # a grid slot


def iso(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).isoformat()


def accept(batch):
    """A post that stores everything, for tests that don't need the server."""
    n = len(batch.readings)
    return IngestResult(inserted=n, duplicates=0, total=n)


@pytest.fixture
def post_to_app(client):
    """Post through the app, the way http_post does over the network."""
    def post(batch):
        r = client.post("/api/readings", content=batch.model_dump_json(),
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        return IngestResult.model_validate(r.json())
    return post


def test_rerun_only_fills_the_gap(post_to_app, conn):
    assert simulate.post_slots(post_to_app, T - 3600, T, batch_size=100) == IngestResult(
        inserted=720, duplicates=0, total=720)
    # Overlaps the first run's last half hour and adds one new minute.
    assert simulate.post_slots(post_to_app, T - 1800, T + 60, batch_size=100) == IngestResult(
        inserted=12, duplicates=360, total=372)
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 732


def test_batches_go_newest_first_on_the_grid():
    batches = []

    def post(batch):
        batches.append([r.captured_at.timestamp() for r in batch.readings])
        return accept(batch)

    simulate.post_slots(post, T - 60, T, batch_size=5)
    assert [len(b) for b in batches] == [5, 5, 2]
    assert sum(batches, []) == list(range(T, T - 60, -5))


def test_a_slot_always_gets_the_same_reading():
    assert simulate.reading_at(T) == simulate.reading_at(T)
    assert simulate.reading_at(T).id != simulate.reading_at(T + 5).id


def test_values_stay_plausible():
    # Every 10 minutes for two weeks: evening spikes, nights and afternoons.
    readings = [simulate.reading_at(s) for s in range(T, T + 14 * 86400, 600)]
    for r in readings:
        assert 0 < r.pm1 <= r.pm25 <= r.pm4 <= r.pm10 < 40
        assert 400 <= r.co2_ppm <= 1200
        assert 20 < r.temp_c < 25
        assert 40 < r.rh_pct < 65
        assert not r.co2_warming
    pm25 = [r.pm25 for r in readings]
    assert min(pm25) < 2 and max(pm25) > 5  # the spikes stand out from the baseline


def test_dashboard_views_have_data(post_to_app, client):
    simulate.post_slots(post_to_app, T - 6 * 3600, T)
    hour = client.get("/api/readings", params={"since": iso(T - 3600), "until": iso(T)}).json()
    assert (hour["resolution"], hour["count"]) == ("5s", 720)
    six = client.get("/api/readings", params={"since": iso(T - 6 * 3600), "until": iso(T + 60)}).json()
    assert six["resolution"] == "1m"
    assert sum(p["n"] for p in six["readings"]) == 6 * 720


class Stop(Exception):
    pass


def test_follow_retries_from_the_last_stored_slot():
    now = [T + 1.0]
    calls = []
    stored = []

    def post(batch):
        calls.append(batch)
        if len(calls) == 2:
            raise ConnectionRefusedError("server restarting")
        stored.extend(int(r.captured_at.timestamp()) for r in batch.readings)
        return accept(batch)

    def sleep(seconds):
        if now[0] > T + 20:
            raise Stop
        now[0] += seconds

    with pytest.raises(Stop):
        simulate.run(post, days=1 / 1440, follow=True, clock=lambda: now[0], sleep=sleep)
    # A minute of history, then one slot per pass. The slot whose post failed
    # (T + 5) went out again with the next one, and nothing went twice.
    assert sorted(stored) == list(range(T - 55, T + 25, 5))


def test_one_shot_fails_loudly():
    def post(batch):
        raise ConnectionRefusedError("no server")

    assert simulate.run(post, days=1 / 1440, follow=False, clock=lambda: T) == 1
    assert simulate.run(accept, days=1 / 1440, follow=False, clock=lambda: T) == 0
