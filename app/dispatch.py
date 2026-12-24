from datetime import timedelta
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.eta import eta_minutes_from_seconds, estimate_eta_seconds, haversine_km
from app.infra import RIDER_GEO_KEY, enqueue_dispatch, redis
from app.location import LocationSnapshot, fresh_candidate_ids, is_online
from app.models import (Actor, Offer, OfferState, Order, OrderAssignment, OrderEvent,
                        OrderStatus, OutboxEvent, Role)


def active_load(db: Session, rider_id: str) -> int:
    active_orders = db.scalar(select(func.count()).select_from(OrderAssignment).where(
        OrderAssignment.rider_id == rider_id, OrderAssignment.released_at.is_(None))) or 0
    pending_offers = db.scalar(select(func.count()).select_from(Offer).where(
        Offer.rider_id == rider_id, Offer.state == OfferState.PENDING.value,
        Offer.expires_at > func.clock_timestamp())) or 0
    return int(active_orders + pending_offers)


def candidate_availability(db: Session, order: Order, tried: set, now, radius: float):
    candidates = redis.geosearch(RIDER_GEO_KEY, longitude=float(order.delivery_lng),
                                 latitude=float(order.delivery_lat), radius=radius,
                                 unit="km", withdist=True, sort="ASC",
                                 count=settings.dispatch_candidate_limit)
    nearest = [rid for rid, _distance in candidates if rid not in tried]
    ids = fresh_candidate_ids(nearest)
    capacities = dict(db.execute(select(Actor.id, Actor.capacity).where(
        Actor.id.in_(ids), Actor.role == Role.rider)).all()) if ids else {}
    active_counts = dict(db.execute(select(OrderAssignment.rider_id, func.count()).where(
        OrderAssignment.rider_id.in_(ids), OrderAssignment.released_at.is_(None))
        .group_by(OrderAssignment.rider_id)).all()) if ids else {}
    pending_counts = dict(db.execute(select(Offer.rider_id, func.count()).where(
        Offer.rider_id.in_(ids), Offer.state == OfferState.PENDING.value,
        Offer.expires_at > now).group_by(Offer.rider_id)).all()) if ids else {}
    free = {rid: max(0, cap - active_counts.get(rid, 0) - pending_counts.get(rid, 0))
            for rid, cap in capacities.items()}
    return [rid for rid in ids if free.get(rid, 0) > 0], sum(free.values())


def make_offer(db: Session, order_id: str) -> str | None:
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if not order or order.status != OrderStatus.READY or order.rider_id:
        return None
    now = db.scalar(select(func.clock_timestamp()))
    pending = db.scalar(select(Offer).where(
        Offer.order_id == order_id, Offer.state == OfferState.PENDING.value).with_for_update())
    if pending:
        if pending.expires_at > now:
            return pending.id
        pending.state = OfferState.EXPIRED.value
        pending.resolution_reason = "timeout"
        pending.responded_at = now
        db.flush()
    tried = set(db.scalars(select(Offer.rider_id).where(Offer.order_id == order_id)))
    eligible, free_slots = candidate_availability(db, order, tried, now, settings.dispatch_radius_km)
    if (not eligible and settings.surge_dispatch_enabled
            and settings.surge_max_radius_km > settings.dispatch_radius_km):
        # Count actual unassigned READY orders in the expanded service area.
        # The latitude bound reduces the rows fetched and also works near the dateline.
        latitude = float(order.delivery_lat)
        latitude_delta = settings.surge_max_radius_km / 110.0
        nearby = db.execute(select(Order.delivery_lat, Order.delivery_lng).where(
            Order.status == OrderStatus.READY, Order.rider_id.is_(None),
            Order.delivery_lat.between(latitude - latitude_delta, latitude + latitude_delta)))
        demand = sum(haversine_km(latitude, float(order.delivery_lng), float(lat), float(lng))
                     <= settings.surge_max_radius_km for lat, lng in nearby)
        if demand / max(1, free_slots) >= settings.surge_demand_ratio:
            eligible, _ = candidate_availability(db, order, tried, now, settings.surge_max_radius_km)
    rider = db.scalar(select(Actor).where(Actor.id.in_(eligible), Actor.role == Role.rider)
        .order_by(case({rid: i for i, rid in enumerate(eligible)}, value=Actor.id))
        .limit(1).with_for_update(skip_locked=True)) if eligible else None
    # Capacity can change between the batch read and lock acquisition. Recheck
    # under the rider lock, shared with offer acceptance and other dispatchers.
    if rider and active_load(db, rider.id) < rider.capacity:
        rider_id = rider.id
        now = db.scalar(select(func.clock_timestamp()))
        offer = Offer(order_id=order_id, rider_id=rider_id, state=OfferState.PENDING.value,
                      created_at=now,
                      expires_at=now + timedelta(seconds=settings.offer_ttl_seconds))
        db.add(offer)
        db.flush()
        order.dispatch_state = "offered"
        order.dispatch_retry_at = None
        order.dispatch_attempts = 0
        db.add(OrderEvent(order_id=order.id, kind="offer.created", payload={
            "offer_id": offer.id, "rider_id": rider_id, "expires_at": offer.expires_at.isoformat()}))
        db.add(OutboxEvent(event_type="tracking.publish", aggregate_id=order.id,
            payload={"type": "offer", "offer_id": offer.id, "rider_id": rider_id,
                     "expires_at": offer.expires_at.isoformat()}))
        db.commit()
        return offer.id
    order.dispatch_state = "unassigned"
    order.dispatch_attempts = min(order.dispatch_attempts + 1, 1_000_000)
    retry_delay = min(settings.dispatch_retry_base_seconds * (2 ** min(order.dispatch_attempts - 1, 10)),
                      settings.dispatch_retry_max_seconds)
    order.dispatch_retry_at = now + timedelta(seconds=retry_delay)
    db.commit()
    return None


def expire_offers(db: Session) -> int:
    rows = list(db.scalars(select(Offer).where(
                           Offer.state == OfferState.PENDING.value,
                           Offer.expires_at <= func.clock_timestamp())
                           .with_for_update(skip_locked=True).limit(200)))
    now = db.scalar(select(func.clock_timestamp()))
    order_ids = set()
    for offer in rows:
        offer.state = OfferState.EXPIRED.value
        offer.resolution_reason = "timeout"
        offer.responded_at = now
        order_ids.add(offer.order_id)
    db.commit()
    for order_id in order_ids:
        enqueue_dispatch(order_id, retry=True)
    return len(rows)


def eta_minutes(order: Order, location: LocationSnapshot | None,
                restaurant: Actor | None = None) -> int | None:
    if not location_is_online(location):
        location = None
    return eta_minutes_from_seconds(estimate_eta_seconds(order, location, restaurant))


def location_is_online(location: LocationSnapshot | None) -> bool:
    return is_online(location)

