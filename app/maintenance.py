"""Scheduled outbox, expiry and location maintenance for Celery deployments."""
import logging
import signal
import threading
from datetime import timedelta
from sqlalchemy import exists, func, or_, select

from app.config import settings
from app.db import SessionLocal
from app.dispatch import expire_offers
from app.infra import enqueue_dispatch, redis
from app.location import remove_stale_locations
from app.models import Offer, Order, OrderStatus
from app.worker import enqueue_offline_tracking, relay_outbox

log = logging.getLogger('tomato.maintenance')


def tick():
    removed = remove_stale_locations()
    if removed:
        enqueue_offline_tracking(removed)
    relay_outbox()
    with SessionLocal() as db:
        expire_offers(db)
        waiting = list(db.scalars(select(Order).where(
            Order.status == OrderStatus.READY, Order.rider_id.is_(None),
            Order.dispatch_state.in_(['queued', 'unassigned', 'offered']),
            ~exists(select(Offer.id).where(Offer.order_id == Order.id,
                Offer.state == 'PENDING', Offer.expires_at > func.clock_timestamp())),
            or_(Order.dispatch_retry_at.is_(None), Order.dispatch_retry_at <= func.clock_timestamp()))
            .with_for_update(skip_locked=True).limit(100)))
        now = db.scalar(select(func.clock_timestamp()))
        ids = [order.id for order in waiting]
        for order in waiting:
            order.dispatch_retry_at = now + timedelta(seconds=15)
        if waiting:
            db.commit()
    for order_id in ids:
        enqueue_dispatch(order_id, retry=True)


def main():
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        try:
            tick()
            redis.set("tomato:maintenance:heartbeat", "ok", ex=20)
        except Exception:
            log.exception('maintenance tick failed')
        stop.wait(1)


if __name__ == '__main__':
    main()
