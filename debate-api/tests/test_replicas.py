"""Two app instances against one Redis and one Postgres, like two replicas."""

import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import auth_device
from tests.test_ws import connect, ws_join


@pytest.fixture
def replicas(settings, topic_ids):
    from app.main import create_app

    with TestClient(create_app(settings)) as one, TestClient(create_app(settings)) as two:
        yield one, two


def wait_until(condition):
    deadline = time.time() + 5
    while not condition():
        assert time.time() < deadline, "timed out"
        time.sleep(0.02)


def assert_matched(wa, wb):
    ma, mb = wa.receive_json(), wb.receive_json()
    assert ma["type"] == mb["type"] == "match_found"
    assert ma["match_id"] == mb["match_id"]
    assert (ma["your_stance"], mb["your_stance"]) == ("pro", "con")
    assert ma["livekit_token"] != mb["livekit_token"]


def queue(ws, topic_id, stance):
    ws_join(ws, topic_id, stance)
    assert ws.receive_json() == {"type": "queued"}


def closed_with(ws) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_json()
    return closed.value.code


def in_queue(redis, topic_id, stance, user_id):
    return user_id in redis.lrange(f"q:{topic_id}:{stance}", 0, -1)


def test_match_across_replicas(replicas, topic_ids, sync_redis_client):
    one, two = replicas
    tid = topic_ids[0]
    a, b = auth_device(one), auth_device(two)
    with connect(one, a) as wa, connect(two, b) as wb:
        queue(wa, tid, "pro")
        wait_until(lambda: in_queue(sync_redis_client, tid, "pro", a["user_id"]))
        queue(wb, tid, "con")
        assert_matched(wa, wb)


def test_reconnect_to_another_replica(replicas, topic_ids, sync_redis_client):
    """The old socket closes, and its teardown leaves the new queue entry alone."""
    one, two = replicas
    tid = topic_ids[0]
    a, b = auth_device(one), auth_device(two)
    with connect(one, a) as old:
        queue(old, tid, "con")
        wait_until(lambda: in_queue(sync_redis_client, tid, "con", a["user_id"]))
        with connect(two, a) as new:
            assert closed_with(old) == 4000
            wait_until(lambda: not in_queue(sync_redis_client, tid, "con", a["user_id"]))
            queue(new, tid, "pro")
            old.close()
            with connect(one, b) as wb:
                queue(wb, tid, "con")
                assert_matched(new, wb)


def test_peer_gone_from_every_replica_is_skipped(replicas, topic_ids, sync_redis_client):
    one, two = replicas
    tid = topic_ids[0]
    ghost, a, b = auth_device(one), auth_device(one), auth_device(two)
    # What a replica that crashed leaves behind.
    sync_redis_client.rpush(f"q:{tid}:pro", ghost["user_id"])
    sync_redis_client.set(f"inq:{ghost['user_id']}", f"q:{tid}:pro|on_demand", ex=300)
    with connect(two, b) as wb, connect(one, a) as wa:
        queue(wb, tid, "con")
        wait_until(lambda: in_queue(sync_redis_client, tid, "con", b["user_id"]))
        queue(wa, tid, "pro")
        assert_matched(wa, wb)


def test_delete_account_closes_socket_on_another_replica(replicas):
    one, two = replicas
    a = auth_device(one, "device-a")
    with connect(one, a) as ws:
        ws_join(ws, 999999, "pro")  # the answer shows that the connection is set up
        assert ws.receive_json()["type"] == "error"
        assert two.post("/auth/delete-account", json={"device_id": "device-a"}).status_code == 204
        assert closed_with(ws) == 4401


def test_match_after_redis_dropped_the_subscriptions(replicas, topic_ids, sync_redis_client):
    one, two = replicas
    tid = topic_ids[0]
    a, b = auth_device(one), auth_device(two)
    channels = [f"ws:{a['user_id']}", f"ws:{b['user_id']}"]
    with connect(one, a) as wa, connect(two, b) as wb:
        queue(wa, tid, "pro")
        wait_until(lambda: in_queue(sync_redis_client, tid, "pro", a["user_id"]))
        assert sync_redis_client.client_kill_filter(_type="pubsub") >= 2
        wait_until(
            lambda: all(n == 1 for _, n in sync_redis_client.pubsub_numsub(*channels))
        )
        queue(wb, tid, "con")
        assert_matched(wa, wb)


def test_idle_subscription_is_kept_alive(replicas, topic_ids, monkeypatch, sync_redis_client):
    monkeypatch.setattr("app.ws.PING_INTERVAL_SECONDS", 0.1)
    one, two = replicas
    a, b = auth_device(one), auth_device(two)
    with connect(one, a) as wa, connect(two, b) as wb:
        time.sleep(0.6)
        ids = {c["id"] for c in sync_redis_client.client_list(_type="pubsub")}
        time.sleep(0.6)
        # Still the same connections: the pings were answered.
        assert {c["id"] for c in sync_redis_client.client_list(_type="pubsub")} == ids
        queue(wa, topic_ids[0], "pro")
        wait_until(lambda: in_queue(sync_redis_client, topic_ids[0], "pro", a["user_id"]))
        queue(wb, topic_ids[0], "con")
        assert_matched(wa, wb)


def test_closed_sockets_leave_no_subscription(replicas, sync_redis_client):
    one, _ = replicas
    a = auth_device(one)
    with connect(one, a) as ws:
        ws_join(ws, 999999, "pro")
        ws.receive_json()
        assert sync_redis_client.pubsub_channels("ws:*") == [f"ws:{a['user_id']}"]
    wait_until(lambda: sync_redis_client.pubsub_channels("ws:*") == [])
