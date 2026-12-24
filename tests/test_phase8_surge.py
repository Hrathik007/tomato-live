"""Real PostgreSQL and Redis integration check for optional surge dispatch."""
from datetime import timedelta

from sqlalchemy import delete, select

from app.config import settings
from app.db import SessionLocal
from app.dispatch import make_offer
from app.infra import RIDER_GEO_KEY, RIDER_LAST_SEEN_KEY, location_key, redis
from app.location import update_location
from app.models import Actor, Offer, Order, OrderEvent, OrderStatus, OutboxEvent, Role


def test_surge_expands_only_when_real_demand_exceeds_local_supply(monkeypatch):
    monkeypatch.setattr(settings, 'dispatch_radius_km', .5)
    monkeypatch.setattr(settings, 'surge_max_radius_km', 2)
    monkeypatch.setattr(settings, 'surge_demand_ratio', 1.5)
    monkeypatch.setattr(settings, 'surge_dispatch_enabled', True)
    with SessionLocal() as db:
        customer, restaurant, rider = (Actor(role=role, capacity=2) for role in
                                       (Role.customer, Role.restaurant, Role.rider))
        db.add_all([customer, restaurant, rider])
        db.flush()
        cid, rid, rider_id = customer.id, restaurant.id, rider.id
        order = Order(customer_id=cid, restaurant_id=rid, total=100, currency='INR',
                      delivery_lat=0, delivery_lng=0, status=OrderStatus.READY)
        db.add(order)
        db.commit()
        oid = order.id
    update_location(rider_id, 0, .01)
    ids = [oid]
    try:
        with SessionLocal() as db:
            assert make_offer(db, oid) is None  # one order is below the ratio
            second = Order(customer_id=cid, restaurant_id=rid, total=100, currency='INR',
                           delivery_lat=0, delivery_lng=0, status=OrderStatus.READY)
            db.add(second)
            db.commit()
            ids.append(second.id)
            monkeypatch.setattr(settings, 'surge_dispatch_enabled', False)
            assert make_offer(db, oid) is None
            monkeypatch.setattr(settings, 'surge_dispatch_enabled', True)
            offer_id = make_offer(db, oid)
            assert offer_id
            offer = db.get(Offer, offer_id)
            assert offer.rider_id == rider_id
            assert offer.expires_at - offer.created_at == timedelta(seconds=30)
    finally:
        with SessionLocal() as db:
            db.execute(delete(OutboxEvent).where(OutboxEvent.aggregate_id.in_(ids)))
            db.execute(delete(OrderEvent).where(OrderEvent.order_id.in_(ids)))
            db.execute(delete(Offer).where(Offer.order_id.in_(ids)))
            db.execute(delete(Order).where(Order.id.in_(ids)))
            db.execute(delete(Actor).where(Actor.id.in_([cid, rid, rider_id])))
            db.commit()
        redis.zrem(RIDER_GEO_KEY, rider_id)
        redis.zrem(RIDER_LAST_SEEN_KEY, rider_id)
        redis.delete(location_key(rider_id))
