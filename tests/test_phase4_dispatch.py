"""Real PostgreSQL/Redis concurrency and recovery tests for dispatch Phase 4."""
import hashlib
import hmac
import json
import os
import random
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx

from app.config import settings

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")


def compose(*args):
    return subprocess.run([DOCKER, "compose", *map(str, args)], check=True, capture_output=True,
                          text=True).stdout.strip()


def sql(sql_text):
    return compose("exec", "-T", "postgres", "psql", "-U", "tomato", "-d", "tomato",
                   "-Atc", sql_text)


def api_python(code, *args, check=True):
    return subprocess.run([DOCKER, "compose", "exec", "-T", "api", "python", "-c", code,
                           *map(str, args)], check=check, capture_output=True, text=True)


def actors(client, riders=2, capacity=2, near=None):
    near = near or {"lat": random.uniform(-40, 40), "lng": random.uniform(-150, 150)}
    response = client.post("/api/eval/actors", json={"riders": riders, "restaurants": 1,
        "customers": 1, "near": near, "rider_capacity": capacity})
    assert response.status_code == 200, response.text
    return response.json(), near


def ready_order(client, group, near, key=None):
    customer, restaurant = group["customers"][0], group["restaurants"][0]
    key = key or "phase4-" + str(uuid4())
    response = client.post("/api/orders", headers={
        "Authorization": f"Bearer {customer['token']}", "Idempotency-Key": key},
        json={"restaurant_id": restaurant["id"], "total": 321, "currency": "INR",
              "delivery": near})
    assert response.status_code == 201, response.text
    order = response.json()
    timestamp = int(time.time())
    raw = json.dumps({"id": "pay-" + key, "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": 321}}, separators=(",", ":")).encode()
    signature = hmac.new(settings.webhook_secret.encode(), str(timestamp).encode() + b"." + raw,
                         hashlib.sha256).hexdigest()
    payment = client.post("/api/payments/webhook", content=raw, headers={
        "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}"})
    assert payment.status_code == 200, payment.text
    headers = {"Authorization": f"Bearer {restaurant['token']}"}
    for status in ("ACCEPTED", "READY"):
        response = client.post(f"/api/orders/{order['id']}/status", headers=headers,
                               json={"status": status})
        assert response.status_code == 200, response.text
    return order["id"]


def rider_headers(rider):
    return {"Authorization": f"Bearer {rider['token']}"}


def rider_ping(client, rider, near):
    result = client.post(f"/api/riders/{rider['id']}/location", headers=rider_headers(rider),
                         json=near)
    assert result.status_code == 200, result.text


def offers(client, rider):
    response = client.get(f"/api/riders/{rider['id']}/offers", headers=rider_headers(rider))
    assert response.status_code == 200, response.text
    return response.json()["offers"]


def wait_offer(client, riders, order_id, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for rider in riders:
            for item in offers(client, rider):
                if item["order_id"] == order_id:
                    return rider, item
        time.sleep(0.1)
    return None, None


def create_offer_fixture(order_id, rider_id, seconds=30):
    offer_id = str(uuid4())
    sql(f"INSERT INTO offers (id, order_id, rider_id, state, created_at, expires_at) "
        f"VALUES ('{offer_id}', '{order_id}', '{rider_id}', 'PENDING', clock_timestamp(), "
        f"clock_timestamp() + interval '{seconds} seconds')")
    return offer_id


def accept(client, rider, offer_id):
    return client.post(f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
                       headers=rider_headers(rider))


def test_offer_contract_auth_and_ten_concurrent_duplicate_accepts_are_idempotent():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=2, capacity=2)
        order_id = ready_order(client, group, near)
        rider = group["riders"][0]
        chosen, offer = wait_offer(client, group["riders"], order_id)
        assert chosen and offer
        assert set(offers(client, chosen)[0]) == {"offer_id", "order_id"}
        other = next(candidate for candidate in group["riders"]
                     if candidate["id"] != chosen["id"])
        forbidden = accept(client, other, offer["offer_id"])
        assert forbidden.status_code in {403, 404}
        wrong_path = client.post(f"/api/riders/{other['id']}/offers/{offer['offer_id']}/accept",
                                 headers=rider_headers(chosen))
        assert wrong_path.status_code == 403
        assert client.get(f"/api/riders/{chosen['id']}/offers").status_code == 401
        assert client.get(f"/api/riders/{chosen['id']}/offers",
                          headers={"Authorization": f"Bearer {group['customers'][0]['token']}"}).status_code == 403
        barrier = threading.Barrier(10)
        def replay(_):
            barrier.wait()
            with httpx.Client(base_url=BASE_URL, timeout=30) as one:
                return accept(one, chosen, offer["offer_id"])
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(replay, range(10)))
        assert all(item.status_code == 200 for item in results), [item.text for item in results]
        assert all(set(item.json()) == {"accepted", "order_id", "rider_id"} for item in results)
        assert all(item.json()["order_id"] == order_id for item in results)
        assert sql(f"SELECT rider_id FROM orders WHERE id='{order_id}'") == chosen["id"]
        assert sql(f"SELECT count(*) FROM offers WHERE order_id='{order_id}' AND state='ACCEPTED'") == "1"
        assert sql(f"SELECT count(*) FROM outbox_events WHERE aggregate_id='{order_id}' "
                   "AND event_type='tracking.publish'") == "4"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if sql(f"SELECT count(*) FROM outbox_events WHERE aggregate_id='{order_id}' "
                   "AND event_type='tracking.publish' AND published_at IS NOT NULL") == "4":
                break
            time.sleep(0.1)
        assert sql(f"SELECT count(*) FROM outbox_events WHERE aggregate_id='{order_id}' "
                   "AND event_type='tracking.publish' AND published_at IS NOT NULL") == "4"
        assert offers(client, chosen) == []


def test_capacity_two_handles_ten_simultaneous_acceptance_requests_and_releases_once():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=1, capacity=2)
        rider = group["riders"][0]
        order_ids = [ready_order(client, group, near, "cap-" + str(uuid4())) for _ in range(3)]
        found = {}
        for order_id in order_ids[:2]:
            _selected, offer = wait_offer(client, [rider], order_id)
            assert offer, {
                "rider": rider["id"], "order": order_id,
                "visible": offers(client, rider),
                "db_offers": sql("SELECT rider_id || ':' || state FROM offers WHERE order_id='" +
                                  order_id + "'"),
                "dispatch": sql("SELECT dispatch_state || ':' || dispatch_attempts FROM orders WHERE id='" +
                                order_id + "'"),
            }
            found[order_id] = offer["offer_id"]
        time.sleep(0.5)
        assert wait_offer(client, [rider], order_ids[2], timeout=1)[1] is None
        barrier = threading.Barrier(10)
        offer_pairs = [(order_ids[index % 2], found[order_ids[index % 2]]) for index in range(10)]
        def accept_one(pair):
            barrier.wait()
            oid, offer_id = pair
            with httpx.Client(base_url=BASE_URL, timeout=30) as one:
                return oid, accept(one, rider, offer_id)
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(accept_one, offer_pairs))
        assert all(response.status_code == 200 for _, response in results)
        assert sql(f"SELECT count(*) FROM orders WHERE rider_id='{rider['id']}' "
                   "AND status IN ('ACCEPTED','READY','PICKED_UP')") == "2"

        extra = create_offer_fixture(order_ids[2], rider["id"])
        rejected = accept(client, rider, extra)
        assert rejected.status_code == 409
        assert sql(f"SELECT state || ':' || resolution_reason FROM offers WHERE id='{extra}'") == \
            "CANCELLED:capacity_full"

        # Deliver one assignment; the state transition frees one derived slot exactly once.
        delivered_order = order_ids[0]
        for status in ("PICKED_UP", "DELIVERED"):
            response = client.post(f"/api/orders/{delivered_order}/status", headers=rider_headers(rider),
                                  json={"status": status})
            assert response.status_code == 200, response.text
        duplicate_delivery = client.post(f"/api/orders/{delivered_order}/status",
            headers=rider_headers(rider), json={"status": "DELIVERED"})
        assert duplicate_delivery.status_code == 409
        active = int(sql(f"SELECT count(*) FROM orders WHERE rider_id='{rider['id']}' "
                         "AND status IN ('ACCEPTED','READY','PICKED_UP')"))
        assert active == 1
        assert int(sql(f"SELECT count(*) FROM orders WHERE rider_id='{rider['id']}' "
                       "AND status IN ('ACCEPTED','READY','PICKED_UP')")) <= 2


def test_multiple_riders_accept_multiple_orders_concurrently_without_capacity_violations():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=5, capacity=2)
        riders = group["riders"]
        order_ids = [ready_order(client, group, near, "multi-" + str(uuid4())) for _ in range(10)]
        pending = []
        for order_id in order_ids:
            # The complete Phase 1–5 suite runs through Redis recovery and can
            # temporarily load both workers; keep this bounded but avoid making
            # dispatch latency under suite load a flaky failure.
            rider, item = wait_offer(client, riders, order_id, timeout=30)
            assert rider and item
            pending.append((rider, item, order_id))
        barrier = threading.Barrier(len(pending))
        def accept_pair(pair):
            rider, item, _oid = pair
            barrier.wait()
            with httpx.Client(base_url=BASE_URL, timeout=30) as one:
                return accept(one, rider, item["offer_id"])
        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            results = list(pool.map(accept_pair, pending))
        assert all(response.status_code == 200 for response in results), [r.text for r in results]
        violations = sql("SELECT count(*) FROM (SELECT a.id FROM actors a JOIN orders o "
            "ON o.rider_id=a.id AND o.status IN ('ACCEPTED','READY','PICKED_UP') "
            "WHERE a.role='rider' GROUP BY a.id,a.capacity HAVING count(*)>a.capacity) v")
        assert violations == "0"
        assert sql("SELECT count(*) FROM orders WHERE id IN (" + ",".join(
            f"'{oid}'" for oid in order_ids) + ") AND rider_id IS NOT NULL") == "10"


def test_expired_default_30_second_offer_falls_back_and_rejects_late_acceptance():
    assert settings.offer_ttl_seconds == 30
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=2, capacity=2)
        order_id = ready_order(client, group, near)
        first_rider, first_offer = wait_offer(client, group["riders"], order_id)
        assert first_rider and first_offer
        duration = float(sql(f"SELECT extract(epoch FROM expires_at-created_at) FROM offers "
                             f"WHERE id='{first_offer['offer_id']}'"))
        assert abs(duration - 30) < 0.01
        remaining = float(sql(f"SELECT greatest(0, extract(epoch FROM expires_at-clock_timestamp())) "
                              f"FROM offers WHERE id='{first_offer['offer_id']}'"))
        time.sleep(remaining + 0.25)
        second_rider, second_offer = wait_offer(client, group["riders"], order_id, timeout=8)
        assert second_rider and second_offer and second_rider["id"] != first_rider["id"]
        late = accept(client, first_rider, first_offer["offer_id"])
        assert late.status_code == 409
        accepted = accept(client, second_rider, second_offer["offer_id"])
        assert accepted.status_code == 200, accepted.text
        assert sql(f"SELECT state FROM offers WHERE id='{first_offer['offer_id']}'") == "EXPIRED"
        assert sql(f"SELECT count(*) FROM orders WHERE id='{order_id}' AND rider_id IS NOT NULL") == "1"


def test_database_clock_is_checked_after_order_lock_wait():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=1)
        rider = group["riders"][0]
        order_id = ready_order(client, group, near)
        _rider, item = wait_offer(client, [rider], order_id)
        assert item
        sql(f"UPDATE offers SET expires_at=clock_timestamp()+interval '0.3 seconds' "
            f"WHERE id='{item['offer_id']}'")
        lock_code = ("from app.db import SessionLocal; from app.models import Order; "
            "from sqlalchemy import select; import sys,time; d=SessionLocal(); "
            "d.scalar(select(Order).where(Order.id==sys.argv[1]).with_for_update()); "
            "print('ORDER_LOCKED',flush=True); time.sleep(1); d.rollback(); d.close()")
        proc = subprocess.Popen([DOCKER, "compose", "exec", "-T", "api", "python", "-c",
                                lock_code, order_id], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
        try:
            assert proc.stdout.readline().strip() == "ORDER_LOCKED"
            with ThreadPoolExecutor(max_workers=1) as pool:
                request = pool.submit(accept, client, rider, item["offer_id"])
                time.sleep(0.6)
                response = request.result(timeout=20)
            assert response.status_code == 409
            assert sql(f"SELECT state FROM offers WHERE id='{item['offer_id']}'") == "EXPIRED"
            assert sql(f"SELECT rider_id FROM orders WHERE id='{order_id}'") == ""
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


def test_expiration_and_acceptance_race_has_one_terminal_result():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=2)
        order_id = ready_order(client, group, near)
        rider, item = wait_offer(client, group["riders"], order_id)
        assert rider and item
        sql(f"UPDATE offers SET expires_at=clock_timestamp()-interval '0.1 seconds' "
            f"WHERE id='{item['offer_id']}'")
        barrier = threading.Barrier(2)
        def expire():
            barrier.wait()
            return api_python("from app.db import SessionLocal; from app.dispatch import expire_offers; "
                "d=SessionLocal(); print(expire_offers(d)); d.close()")
        def try_accept():
            barrier.wait()
            with httpx.Client(base_url=BASE_URL, timeout=30) as one:
                return accept(one, rider, item["offer_id"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            expiration = pool.submit(expire)
            attempt = pool.submit(try_accept)
            expiration.result(timeout=20)
            response = attempt.result(timeout=20)
        assert response.status_code == 409
        assert sql(f"SELECT state FROM offers WHERE id='{item['offer_id']}'") == "EXPIRED"
        assert sql(f"SELECT rider_id FROM orders WHERE id='{order_id}'") == ""


def test_offline_acceptance_cancels_offer_and_redispatches():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=2)
        order_id = ready_order(client, group, near)
        rider, item = wait_offer(client, group["riders"], order_id)
        assert rider and item
        stale = int(time.time() * 1000) - 61000
        compose("exec", "-T", "redis", "redis-cli", "ZADD", "tomato:riders:last_seen",
                stale, rider["id"])
        compose("exec", "-T", "redis", "redis-cli", "HSET",
                f"tomato:rider:{rider['id']}:location", "updated_at", stale)
        response = accept(client, rider, item["offer_id"])
        assert response.status_code == 409
        assert sql(f"SELECT state || ':' || resolution_reason FROM offers "
                   f"WHERE id='{item['offer_id']}'") == "CANCELLED:rider_offline"
        next_rider, next_offer = wait_offer(client, group["riders"], order_id)
        assert next_rider and next_offer and next_rider["id"] != rider["id"]


def test_cancellation_with_pending_offer_rejects_acceptance():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=1)
        order_id = ready_order(client, group, near)
        rider, item = wait_offer(client, group["riders"], order_id)
        assert rider and item
        response = client.post(f"/api/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {group['restaurants'][0]['token']}"},
            json={"status": "CANCELLED"})
        assert response.status_code == 200
        assert offers(client, rider) == []
        late = accept(client, rider, item["offer_id"])
        assert late.status_code == 409
        assert sql(f"SELECT status FROM orders WHERE id='{order_id}'") == "CANCELLED"
        assert sql(f"SELECT state || ':' || resolution_reason FROM offers "
                   f"WHERE id='{item['offer_id']}'") == "CANCELLED:order_cancelled"


def test_concurrent_cancel_and_accept_never_double_assigns():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=1)
        rider = group["riders"][0]
        order_id = ready_order(client, group, near)
        _rider, item = wait_offer(client, [rider], order_id)
        assert item
        barrier = threading.Barrier(2)
        def cancel():
            barrier.wait()
            with httpx.Client(base_url=BASE_URL, timeout=30) as one:
                return one.post(f"/api/orders/{order_id}/status",
                    headers={"Authorization": f"Bearer {group['restaurants'][0]['token']}"},
                    json={"status": "CANCELLED"})
        def accept_at_same_time():
            barrier.wait()
            with httpx.Client(base_url=BASE_URL, timeout=30) as one:
                return accept(one, rider, item["offer_id"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancel_response, accept_response = pool.map(lambda f: f(), (cancel, accept_at_same_time))
        assert cancel_response.status_code == 200
        assert accept_response.status_code in {200, 409}
        assert sql(f"SELECT status FROM orders WHERE id='{order_id}'") == "CANCELLED"
        assert sql(f"SELECT count(*) FROM orders WHERE id='{order_id}' AND rider_id IS NOT NULL") <= "1"


def test_duplicate_dispatch_events_and_multiple_workers_create_one_active_offer():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=4, capacity=2)
        order_id = ready_order(client, group, near)
        for _ in range(10):
            compose("exec", "-T", "redis", "redis-cli", "XADD", "tomato:dispatch", "*",
                    "order_id", order_id, "retry", "0")
        rider, item = wait_offer(client, group["riders"], order_id, timeout=15)
        assert rider and item
        time.sleep(1)
        assert sql(f"SELECT count(*) FROM offers WHERE order_id='{order_id}' "
                   "AND state='PENDING'") == "1"
        assert sql(f"SELECT count(*) FROM offers WHERE order_id='{order_id}'") == "1"


def test_worker_crash_before_ack_xautoclaim_recovery_and_pending_offer_survives_restart():
    compose("stop", "dispatch-worker")
    try:
        with httpx.Client(base_url=BASE_URL, timeout=30) as client:
            group, near = actors(client, riders=1)
            order_id = ready_order(client, group, near)
            message_id = compose("exec", "-T", "redis", "redis-cli", "XADD",
                "tomato:dispatch", "*", "order_id", order_id, "retry", "0")
            consumer = "phase4-crashed-" + uuid4().hex
            read_and_process = """
from app.infra import redis, DISPATCH_STREAM
from app.db import SessionLocal
from app.dispatch import make_offer
import sys, time
consumer = sys.argv[1]
deadline = time.time() + 10
message = None
while time.time() < deadline and message is None:
    batches = redis.xreadgroup('dispatch-workers', consumer, {DISPATCH_STREAM: '>'},
                               count=100, block=1000)
    for _, entries in batches:
        for message_id, data in entries:
            if message_id == sys.argv[2]:
                message = (message_id, data)
                break
if message is None:
    raise SystemExit('test dispatch message not read')
session = SessionLocal()
make_offer(session, message[1]['order_id'])
session.close()
print(message[0])
"""
            processed = api_python(read_and_process, consumer, message_id)
            assert processed.stdout.strip() == message_id
            # The simulated process exited after the durable DB commit but before XACK.
            recover = ("from app.infra import redis,DISPATCH_STREAM; from app.worker import GROUP,handle_messages; "
                "import sys; cursor,msgs,_=redis.xautoclaim(DISPATCH_STREAM,GROUP,sys.argv[1],0,'0-0',count=100); "
                "print(len(msgs)); handle_messages(msgs)")
            recovered = api_python(recover, "phase4-recovery-" + uuid4().hex)
            assert int(recovered.stdout.splitlines()[0]) >= 1
            assert sql(f"SELECT count(*) FROM offers WHERE order_id='{order_id}' "
                       "AND state='PENDING'") == "1"
        compose("up", "-d", "--scale", "dispatch-worker=2", "dispatch-worker")
        with httpx.Client(base_url=BASE_URL, timeout=30) as client:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if offers(client, group["riders"][0]):
                    break
                time.sleep(0.2)
            active = offers(client, group["riders"][0])
            assert any(item["order_id"] == order_id for item in active)
            assert sql(f"SELECT count(*) FROM offers WHERE order_id='{order_id}' "
                       "AND state='PENDING'") == "1"
    finally:
        compose("up", "-d", "--scale", "dispatch-worker=2", "dispatch-worker")


def test_no_rider_backoff_is_bounded_and_online_rider_is_retried():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group, near = actors(client, riders=1)
        rider = group["riders"][0]
        stale = int(time.time() * 1000) - 61000
        compose("exec", "-T", "redis", "redis-cli", "ZADD", "tomato:riders:last_seen",
                stale, rider["id"])
        compose("exec", "-T", "redis", "redis-cli", "HSET",
                f"tomato:rider:{rider['id']}:location", "updated_at", stale)
        order_id = ready_order(client, group, near)
        deadline = time.monotonic() + 8
        attempts = 0
        while time.monotonic() < deadline:
            attempts = int(sql(f"SELECT dispatch_attempts FROM orders WHERE id='{order_id}'"))
            if attempts:
                break
            time.sleep(0.1)
        assert attempts >= 1
        retry = float(sql(f"SELECT extract(epoch FROM dispatch_retry_at-clock_timestamp()) "
                          f"FROM orders WHERE id='{order_id}'"))
        assert 0 < retry <= 4
        rider_ping(client, rider, near)
        selected, item = wait_offer(client, [rider], order_id, timeout=8)
        assert selected and item
        assert sql(f"SELECT dispatch_attempts FROM orders WHERE id='{order_id}'") == "0"


def test_poison_stream_message_dead_letters_after_bounded_attempts():
    compose("stop", "dispatch-worker")
    try:
        message_id = compose("exec", "-T", "redis", "redis-cli", "XADD", "tomato:dispatch", "*",
                             "malformed", "1")
        consumer = "phase4-poison-" + uuid4().hex
        code = ("from app.infra import redis,DISPATCH_STREAM,DISPATCH_DEADLETTER_STREAM; "
            "from app.worker import GROUP,handle_messages; import sys; "
            "before=redis.xlen(DISPATCH_DEADLETTER_STREAM); "
            "items=redis.xreadgroup(GROUP,sys.argv[1],{DISPATCH_STREAM:'>'},count=100,block=1000); "
            "msgs=[x for _,rows in items for x in rows if x[0]==sys.argv[2]]; "
            "assert msgs; [handle_messages(msgs) for _ in range(5)]; "
            "print(len(redis.xpending_range(DISPATCH_STREAM,GROUP,sys.argv[2],sys.argv[2],1))); "
            "print(redis.xlen(DISPATCH_DEADLETTER_STREAM)-before)")
        result = api_python(code, consumer, message_id)
        pending, deadletters = map(int, result.stdout.splitlines())
        assert pending == 0 and deadletters == 1
    finally:
        compose("up", "-d", "--scale", "dispatch-worker=2", "dispatch-worker")


def test_outbox_remains_unpublished_when_redis_is_down_then_recovers():
    compose("stop", "dispatch-worker")
    outbox_id = str(uuid4())
    order_id = str(uuid4())
    try:
        insert = ("from app.db import SessionLocal; from app.models import OutboxEvent; "
                  "import sys; d=SessionLocal(); d.add(OutboxEvent(id=sys.argv[1], "
                  "event_type='tracking.publish',aggregate_id=sys.argv[2],payload={'type':'probe'})); "
                  "d.commit(); d.close()")
        api_python(insert, outbox_id, order_id)
        compose("stop", "redis")
        relay = api_python("from app.worker import relay_outbox; relay_outbox()", check=False)
        assert relay.returncode != 0
        assert sql(f"SELECT published_at IS NULL FROM outbox_events WHERE id='{outbox_id}'") == "t"
    finally:
        compose("start", "redis")
        compose("up", "-d", "--scale", "dispatch-worker=2", "dispatch-worker")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if sql(f"SELECT published_at IS NOT NULL FROM outbox_events WHERE id='{outbox_id}'") == "t":
            break
        time.sleep(0.25)
    assert sql(f"SELECT published_at IS NOT NULL FROM outbox_events WHERE id='{outbox_id}'") == "t"
