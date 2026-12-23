import logging
import os
import time
from datetime import datetime, timedelta, timezone

from redis.exceptions import ResponseError
from sqlalchemy import exists, or_, select

from app.db import SessionLocal
from app.dispatch import expire_offers, make_offer
from app.infra import DISPATCH_STREAM, redis
from app.location import cleanup_stale_locations
from app.config import settings
from app.models import Offer, Order, OrderStatus, OutboxEvent

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
GROUP = "dispatch-workers"
CONSUMER = "worker-" + str(os.getpid())


def ensure_group():
    try:
        redis.xgroup_create(DISPATCH_STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def handle_messages(messages):
    for message_id, data in messages:
        try:
            with SessionLocal() as db:
                make_offer(db, data["order_id"])
            redis.xack(DISPATCH_STREAM, GROUP, message_id)
        except Exception:
            logging.exception("dispatch message failed id=%s", message_id)


def relay_outbox(limit=100):
    """Publish committed outbox rows at least once; DB locks coordinate workers."""
    with SessionLocal() as db:
        rows = list(db.scalars(select(OutboxEvent).where(
            OutboxEvent.published_at.is_(None)).order_by(OutboxEvent.created_at)
            .with_for_update(skip_locked=True).limit(limit)))
        for row in rows:
            redis.xadd(DISPATCH_STREAM, {"order_id": row.aggregate_id, "outbox_id": row.id},
                       maxlen=100000, approximate=True)
            row.published_at = datetime.now(timezone.utc)
        if rows:
            db.commit()
        return len(rows)


def run():
    ensure_group()
    logging.info("dispatch worker started")
    last_location_cleanup = 0.0
    while True:
        try:
            now_monotonic = time.monotonic()
            if now_monotonic - last_location_cleanup >= settings.location_cleanup_interval_seconds:
                removed = cleanup_stale_locations()
                if removed:
                    logging.info("removed %d stale rider locations", removed)
                last_location_cleanup = now_monotonic
            relay_outbox()
            with SessionLocal() as db:
                expire_offers(db)
                # Repair the DB-commit/Redis-enqueue crash window and retry orders
                # that were waiting for a rider to come online.
                waiting = db.scalars(select(Order.id).where(
                    Order.status == OrderStatus.READY, Order.rider_id.is_(None),
                    Order.dispatch_state.in_(["queued", "unassigned", "offered"]),
                    ~exists(select(Offer.id).where(Offer.order_id == Order.id,
                        Offer.state == "pending", Offer.expires_at > datetime.now(timezone.utc))),
                    or_(Order.dispatch_retry_at.is_(None),
                        Order.dispatch_retry_at <= datetime.now(timezone.utc))).limit(100))
                waiting_ids = list(waiting)
                for order_id in waiting_ids:
                    order = db.get(Order, order_id)
                    order.dispatch_retry_at = datetime.now(timezone.utc) + timedelta(seconds=15)
                if waiting_ids:
                    db.commit()
                for order_id in waiting_ids:
                    redis.xadd(DISPATCH_STREAM, {"order_id": order_id}, maxlen=100000,
                               approximate=True)
            batch = redis.xreadgroup(GROUP, CONSUMER, {DISPATCH_STREAM: ">"}, count=20, block=1000)
            for _stream, messages in batch:
                handle_messages(messages)
            if int(time.time()) % 15 == 0:
                _cursor, reclaimed, _deleted = redis.xautoclaim(
                    DISPATCH_STREAM, GROUP, CONSUMER, 15000, start_id="0-0", count=50)
                handle_messages(reclaimed)
        except Exception:
            logging.exception("worker loop error")
            time.sleep(1)


if __name__ == "__main__":
    run()

