from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.infra import RIDER_GEO_KEY, enqueue_dispatch, publish_order_event, redis
from app.models import Actor, Offer, Order, OrderEvent, OrderStatus, RiderLocation, Role


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dlat, dlng = radians(lat2 - lat1), radians(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2
    return 6371 * 2 * asin(sqrt(a))


def active_load(db: Session, rider_id: str) -> int:
    active_orders = db.scalar(select(func.count()).select_from(Order).where(
        Order.rider_id == rider_id,
        Order.status.in_([OrderStatus.ACCEPTED, OrderStatus.READY, OrderStatus.PICKED_UP]))) or 0
    pending_offers = db.scalar(select(func.count()).select_from(Offer).where(
        Offer.rider_id == rider_id, Offer.state == "pending",
        Offer.expires_at > datetime.now(timezone.utc))) or 0
    return int(active_orders + pending_offers)


def make_offer(db: Session, order_id: str) -> str | None:
    now = datetime.now(timezone.utc)
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if not order or order.status != OrderStatus.READY or order.rider_id:
        return None
    pending = db.scalar(select(Offer).where(Offer.order_id == order_id, Offer.state == "pending")
                        .with_for_update())
    if pending:
        return pending.id
    tried = set(db.scalars(select(Offer.rider_id).where(Offer.order_id == order_id)))
    candidates = redis.geosearch(RIDER_GEO_KEY, longitude=float(order.delivery_lng),
                                 latitude=float(order.delivery_lat), radius=settings.dispatch_radius_km,
                                 unit="km", withdist=True, sort="ASC", count=500)
    for rider_id, _distance in candidates:
        if rider_id in tried:
            continue
        rider = db.scalar(select(Actor).where(Actor.id == rider_id, Actor.role == Role.rider)
                          .with_for_update(skip_locked=True))
        location = db.get(RiderLocation, rider_id)
        if not rider or not location:
            continue
        stamp = location.updated_at
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if (now - stamp).total_seconds() >= settings.location_offline_seconds:
            continue
        if active_load(db, rider_id) >= rider.capacity:
            continue
        offer = Offer(order_id=order_id, rider_id=rider_id, state="pending",
                      expires_at=now + timedelta(seconds=settings.offer_ttl_seconds))
        db.add(offer)
        db.flush()
        order.dispatch_state = "offered"
        db.add(OrderEvent(order_id=order.id, kind="offer.created", payload={
            "offer_id": offer.id, "rider_id": rider_id, "expires_at": offer.expires_at.isoformat()}))
        db.commit()
        publish_order_event(order.id, {"type": "offer", "offer_id": offer.id})
        return offer.id
    order.dispatch_state = "unassigned"
    order.dispatch_retry_at = now + timedelta(seconds=15)
    db.commit()
    return None


def expire_offers(db: Session) -> int:
    now = datetime.now(timezone.utc)
    rows = list(db.scalars(select(Offer).where(Offer.state == "pending", Offer.expires_at <= now)
                           .with_for_update(skip_locked=True).limit(200)))
    order_ids = set()
    for offer in rows:
        offer.state = "expired"
        offer.responded_at = now
        order_ids.add(offer.order_id)
    db.commit()
    for order_id in order_ids:
        enqueue_dispatch(order_id)
    return len(rows)


def eta_minutes(order: Order, location: RiderLocation | None) -> int | None:
    if not location_is_online(location):
        return None
    km = haversine_km(float(location.latitude), float(location.longitude),
                      float(order.delivery_lat), float(order.delivery_lng))
    return max(1, round(km / 0.35))


def location_is_online(location: RiderLocation | None) -> bool:
    if location is None:
        return False
    stamp = location.updated_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds() < settings.location_offline_seconds

