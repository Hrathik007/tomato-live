import logging
import os
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
import json

from redis.exceptions import ResponseError
from sqlalchemy import exists, func, or_, select

from app.db import SessionLocal
from app.dispatch import expire_offers, make_offer
from app.infra import (DISPATCH_DEADLETTER_STREAM, DISPATCH_RETRY_KEY_PREFIX,
                       DISPATCH_STREAM, TRACK_CHANNEL_PREFIX, redis)
from app.config import settings
from app.location import remove_stale_locations
from app.models import Actor, Offer, Order, OrderAssignment, OrderStatus, OutboxEvent, utcnow
from app.tracking import tracking_event

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
GROUP = "dispatch-workers"
CONSUMER = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def ensure_group():
    try:
        redis.xgroup_create(DISPATCH_STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def handle_messages(messages):
    acknowledged = 0
    for message_id, data in messages:
        try:
            with SessionLocal() as db:
                make_offer(db, data["order_id"])
            redis.xack(DISPATCH_STREAM, GROUP, message_id)
            redis.delete(DISPATCH_RETRY_KEY_PREFIX + message_id)
            acknowledged += 1
        except Exception as exc:
            logging.exception("dispatch message failed id=%s", message_id)
            attempts = redis.incr(DISPATCH_RETRY_KEY_PREFIX + message_id)
            redis.expire(DISPATCH_RETRY_KEY_PREFIX + message_id, 7 * 24 * 60 * 60)
            if attempts >= settings.dispatch_message_max_attempts:
                # Dead-letter publication succeeds before acknowledgement. If Redis
                # fails here, the original remains pending for later reclamation.
                redis.xadd(DISPATCH_DEADLETTER_STREAM, {
                    "original_id": message_id, "data": json.dumps(data),
                    "error": str(exc)[:500], "attempts": str(attempts)},
                    maxlen=10000, approximate=True)
                redis.xack(DISPATCH_STREAM, GROUP, message_id)
                redis.delete(DISPATCH_RETRY_KEY_PREFIX + message_id)
                acknowledged += 1
    return acknowledged


def relay_outbox(limit=100):
    """Publish committed outbox rows at least once; DB locks coordinate workers."""
    with SessionLocal() as db:
        rows = list(db.scalars(select(OutboxEvent).where(
            OutboxEvent.published_at.is_(None)).order_by(OutboxEvent.created_at)
            .with_for_update(skip_locked=True).limit(limit)))
        for row in rows:
            if row.event_type == "dispatch.ready":
                redis.xadd(DISPATCH_STREAM, {"order_id": row.aggregate_id,
                           "outbox_id": row.id, "retry": "0"},
                           maxlen=100000, approximate=True)
            elif row.event_type == "tracking.publish":
                payload = {**row.payload, "event_id": row.id}
                redis.publish(TRACK_CHANNEL_PREFIX + row.aggregate_id,
                              json.dumps(payload, default=str))
            else:
                raise ValueError(f"Unsupported outbox event type: {row.event_type}")
            row.published_at = datetime.now(timezone.utc)
        if rows:
            db.commit()
        return len(rows)


def enqueue_offline_tracking(rider_ids):
    """Durably enqueue one offline transition per active order after Redis prunes a rider."""
    if not rider_ids:
        return 0
    with SessionLocal() as db:
        active = db.execute(select(Order, Actor).join(
            OrderAssignment, OrderAssignment.order_id == Order.id).join(
            Actor, Actor.id == Order.restaurant_id).where(
            OrderAssignment.rider_id.in_(rider_ids),
            OrderAssignment.released_at.is_(None),
            Order.status.in_([OrderStatus.ACCEPTED, OrderStatus.READY, OrderStatus.PICKED_UP])))
        rows = list(active)
        transition_at = utcnow()
        for order, restaurant in rows:
            db.add(OutboxEvent(event_type="tracking.publish", aggregate_id=order.id,
                payload=tracking_event(order, "rider_offline", restaurant=restaurant,
                                       server_timestamp=transition_at, force_offline=True)))
        if rows:
            db.commit()
        return len(rows)


def run():
    logging.info("dispatch worker started")
    last_location_cleanup = 0.0
    last_reclaim = 0.0
    retry_sleep = 1.0
    while True:
        try:
            ensure_group()
            now_monotonic = time.monotonic()
            if now_monotonic - last_location_cleanup >= settings.location_cleanup_interval_seconds:
                removed = remove_stale_locations()
                if removed:
                    notified = enqueue_offline_tracking(removed)
                    logging.info("removed %d stale rider locations; queued %d offline events",
                                 len(removed), notified)
                last_location_cleanup = now_monotonic
            relay_outbox()
            with SessionLocal() as db:
                expire_offers(db)
                # Repair the DB-commit/Redis-enqueue crash window and retry orders
                # that were waiting for a rider to come online.
                waiting = db.scalars(
                    select(Order.id)
                    .where(
                        Order.status == OrderStatus.READY,
                        Order.rider_id.is_(None),
                        Order.dispatch_state.in_(["queued", "unassigned", "offered"]),
                        ~exists(select(Offer.id).where(
                            Offer.order_id == Order.id,
                            Offer.state == "PENDING",
                            Offer.expires_at > func.clock_timestamp(),
                        )),
                        or_(
                            Order.dispatch_retry_at.is_(None),
                            Order.dispatch_retry_at <= func.clock_timestamp(),
                        ),
                    )
                    .with_for_update(skip_locked=True)
                    .limit(100)
                )
                waiting_ids = list(waiting)
                for order_id in waiting_ids:
                    order = db.get(Order, order_id)
                    order.dispatch_retry_at = (db.scalar(select(func.clock_timestamp())) +
                        timedelta(seconds=max(5, settings.dispatch_reclaim_idle_ms / 1000)))
                if waiting_ids:
                    db.commit()
                for order_id in waiting_ids:
                    redis.xadd(DISPATCH_STREAM, {"order_id": order_id, "retry": "1"}, maxlen=100000,
                               approximate=True)
            batch = redis.xreadgroup(GROUP, CONSUMER, {DISPATCH_STREAM: ">"}, count=20, block=1000)
            for _stream, messages in batch:
                handle_messages(messages)
            if time.monotonic() - last_reclaim >= max(1, settings.dispatch_reclaim_idle_ms / 2000):
                _cursor, reclaimed, _deleted = redis.xautoclaim(
                    DISPATCH_STREAM, GROUP, CONSUMER, settings.dispatch_reclaim_idle_ms,
                    start_id="0-0", count=50)
                handle_messages(reclaimed)
                last_reclaim = time.monotonic()
            retry_sleep = 1.0
        except Exception:
            logging.exception("worker loop error")
            time.sleep(retry_sleep)
            retry_sleep = min(retry_sleep * 2, 30.0)


if __name__ == "__main__":
    run()

