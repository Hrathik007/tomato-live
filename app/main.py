import hashlib
import hmac
import json
import logging
import re
import time
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import current_actor, issue_token, require_roles
from app.config import settings
from app.db import Base, engine, get_db, SessionLocal
from app.dispatch import active_load, eta_minutes, location_is_online
from app.infra import TRACK_CHANNEL_PREFIX, enqueue_dispatch, publish_order_event, redis
from app.location import get_location, is_online, update_location
from app.models import (Actor, IdempotencyKey, Offer, OfferState, Order, OrderAssignment,
                        OrderEvent, OrderStatus, OutboxEvent, PaymentEvent, Role, utcnow)
from redis.exceptions import RedisError
from app.schemas import EvalActors, LocationPing, OrderCreate, StatusChange, SupportAsk

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("tomato")
Transitions = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(), OrderStatus.CANCELLED: set(),
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.app_env == "production" and settings.jwt_secret == "dev-only-change-this-secret":
        raise RuntimeError("Set a private JWT_SECRET before starting in production")
    yield


app = FastAPI(title="Tomato Live API", version="1.0.0", description=(
    "Order lifecycle, capacity-safe dispatch, rider locations and real-time tracking."),
    docs_url="/docs", redoc_url="/redoc", lifespan=lifespan)


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=exc.status_code, content={"error": {
        "code": "http_error", "message": str(exc.detail), "details": None}})


@app.exception_handler(Exception)
async def unexpected_error(_request: Request, exc: Exception):
    from fastapi.responses import JSONResponse
    log.exception("unhandled request error", exc_info=exc)
    return JSONResponse(status_code=500, content={"error": {
        "code": "internal_error", "message": "An unexpected error occurred", "details": None}})


@app.exception_handler(RedisError)
async def redis_error(_request: Request, exc: RedisError):
    log.exception("Redis request failed", exc_info=exc)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=503, content={"error": {
        "code": "service_unavailable", "message": "Location service is temporarily unavailable",
        "details": None}})


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=422, content={"error": {
        "code": "validation_error", "message": "Request validation failed",
        "details": [{"field": ".".join(map(str, issue["loc"])), "message": issue["msg"]}
                    for issue in exc.errors()]}})


def event(db: Session, order: Order, kind: str, payload: dict | None = None,
          actor: Actor | None = None):
    row = OrderEvent(order_id=order.id, actor_id=actor.id if actor else None,
                     kind=kind, payload=payload or {})
    db.add(row)
    db.flush()
    return row


def order_json(order: Order) -> dict:
    return {"id": order.id, "status": order.status.value, "total": float(order.total),
            "currency": order.currency, "restaurant_id": order.restaurant_id,
            "customer_id": order.customer_id, "rider_id": order.rider_id,
            "delivery": {"lat": float(order.delivery_lat), "lng": float(order.delivery_lng)},
            "created_at": order.created_at.isoformat(), "updated_at": order.updated_at.isoformat()}


def can_read_order(actor: Actor, order: Order) -> bool:
    return actor.role == Role.admin or actor.id in {order.customer_id, order.restaurant_id, order.rider_id}


@app.get("/health")
def health():
    redis.ping()
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
    return {"status": "ok"}


@app.post("/api/eval/actors")
def eval_actors(body: EvalActors, db: Annotated[Session, Depends(get_db)]):
    if not settings.enable_eval_hooks:
        raise HTTPException(404, "Not found")
    output = {"riders": [], "restaurants": [], "customers": []}
    for role, count in ((Role.rider, body.riders), (Role.restaurant, body.restaurants),
                        (Role.customer, body.customers)):
        for _ in range(count):
            actor = Actor(role=role, capacity=body.rider_capacity if role == Role.rider else 0)
            db.add(actor)
            db.flush()
            item = {"id": actor.id, "token": issue_token(actor)}
            if role == Role.rider:
                item["capacity"] = actor.capacity
                update_location(actor.id, body.near.lat, body.near.lng)
            output[role.value + "s" if role != Role.restaurant else "restaurants"].append(item)
    db.commit()
    return output


@app.post("/api/orders", status_code=201)
def create_order(body: OrderCreate, request: Request,
                 actor: Annotated[Actor, Depends(require_roles(Role.customer))],
                 db: Annotated[Session, Depends(get_db)],
                 idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    if not idempotency_key or not 1 <= len(idempotency_key) <= 200:
        raise HTTPException(400, "Idempotency-Key header is required (1-200 characters)")
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    existing = db.get(IdempotencyKey, (actor.id, idempotency_key))
    if existing:
        if existing.request_hash != digest:
            raise HTTPException(409, "Idempotency-Key was already used for a different request")
        return order_json(db.get(Order, existing.order_id))
    restaurant = db.get(Actor, body.restaurant_id)
    if not restaurant or restaurant.role != Role.restaurant:
        raise HTTPException(422, "restaurant_id must identify a restaurant")
    order = Order(customer_id=actor.id, restaurant_id=restaurant.id, total=Decimal(str(body.total)),
                  currency=body.currency.upper(), delivery_lat=body.delivery.lat,
                  delivery_lng=body.delivery.lng, status=OrderStatus.PLACED)
    try:
        db.add(order)
        db.flush()
        db.add(IdempotencyKey(key=idempotency_key, customer_id=actor.id,
                              request_hash=digest, order_id=order.id))
        event(db, order, "order.created", actor=actor)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(IdempotencyKey, (actor.id, idempotency_key))
        if existing and existing.request_hash == digest:
            return order_json(db.get(Order, existing.order_id))
        raise HTTPException(409, "Idempotency-Key conflict")
    return order_json(order)


@app.post("/api/payments/webhook")
async def payment_webhook(request: Request, x_signature: Annotated[str | None, Header(alias="X-Signature")] = None,
                          ):
    raw = await request.body()
    return await asyncio.to_thread(process_payment_webhook, raw, x_signature)


def process_payment_webhook(raw: bytes, x_signature: str | None):
    match = re.fullmatch(r"t=(\d+),v1=([0-9a-fA-F]{64})", x_signature or "")
    if not match:
        raise HTTPException(401, "Invalid webhook signature")
    timestamp, supplied = int(match.group(1)), match.group(2).lower()
    if abs(time.time() - timestamp) > settings.webhook_timestamp_tolerance_seconds:
        raise HTTPException(401, "Webhook signature timestamp expired")
    signed = f"{timestamp}.".encode() + raw
    expected = hmac.new(settings.webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(401, "Invalid webhook signature")
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("event must be an object")
        if payload.get("type") != "payment.succeeded":
            raise HTTPException(400, "Unsupported payment event")
        data = payload["data"]
        if not isinstance(data, dict) or not isinstance(payload.get("id"), str):
            raise ValueError("invalid event fields")
        order_id = data["order_id"]
        if not isinstance(order_id, str) or not order_id:
            raise ValueError("invalid order ID")
        amount = Decimal(str(data["amount"]))
        event_id = payload["id"]
        if not amount.is_finite() or amount <= 0 or not 1 <= len(event_id) <= 200:
            raise ValueError("invalid amount or event ID")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError, InvalidOperation):
        raise HTTPException(422, "Invalid payment event body")
    payload_hash = hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with SessionLocal() as db:
        order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if not order:
            raise HTTPException(404, "Order not found")
        prior_event = db.get(PaymentEvent, event_id)
        if prior_event:
            if prior_event.payload_hash != payload_hash or prior_event.order_id != order.id:
                raise HTTPException(409, "Webhook event ID was reused with different content")
            return {"received": True, "duplicate": True}
        if amount != Decimal(order.total):
            raise HTTPException(409, "Payment amount does not match order total")
        if order.status != OrderStatus.PLACED or order.payment_succeeded:
            raise HTTPException(409, "Order is not awaiting payment")
        order.payment_succeeded = True
        db.add(PaymentEvent(id=event_id, order_id=order.id, payload_hash=payload_hash))
        event(db, order, "payment.succeeded", {"event_id": event_id})
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            prior_event = db.get(PaymentEvent, event_id)
            if prior_event and prior_event.payload_hash == payload_hash and prior_event.order_id == order.id:
                return {"received": True, "duplicate": True}
            raise HTTPException(409, "Webhook event ID was reused with different content")
        return {"received": True, "duplicate": False}


@app.post("/api/orders/{order_id}/status")
def change_order_status(order_id: str, body: StatusChange,
                        actor: Annotated[Actor, Depends(current_actor)],
                        db: Annotated[Session, Depends(get_db)]):
    try:
        next_status = OrderStatus(body.status.upper())
    except ValueError:
        raise HTTPException(422, "Unknown order status")
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if not order or not can_read_order(actor, order):
        raise HTTPException(404, "Order not found")
    if next_status not in Transitions[order.status]:
        raise HTTPException(409, f"Illegal transition {order.status.value} -> {next_status.value}")
    if next_status == OrderStatus.CANCELLED:
        allowed = actor.role == Role.admin or (
            actor.role == Role.customer and actor.id == order.customer_id and
            order.status == OrderStatus.PLACED) or (
            actor.role == Role.restaurant and actor.id == order.restaurant_id and
            order.status in {OrderStatus.ACCEPTED, OrderStatus.READY})
        if not allowed:
            raise HTTPException(403, "Cancellation is not allowed for this actor or order stage")
        for offer in db.scalars(select(Offer).where(Offer.order_id == order.id,
                                              Offer.state == OfferState.PENDING.value)):
            offer.state, offer.responded_at = OfferState.CANCELLED.value, utcnow()
            offer.resolution_reason = "order_cancelled"
    elif next_status in {OrderStatus.ACCEPTED, OrderStatus.READY}:
        if actor.role != Role.restaurant or actor.id != order.restaurant_id:
            raise HTTPException(403, "Only the order restaurant can update this status")
        if not order.payment_succeeded:
            raise HTTPException(409, "Order cannot advance before payment succeeds")
    elif next_status == OrderStatus.PICKED_UP:
        if actor.role != Role.rider or actor.id != order.rider_id:
            raise HTTPException(403, "Only the assigned rider can pick up this order")
    elif next_status == OrderStatus.DELIVERED:
        if actor.role != Role.rider or actor.id != order.rider_id:
            raise HTTPException(403, "Only the assigned rider can deliver this order")
    order.status = next_status
    order.updated_at = utcnow()
    if next_status in {OrderStatus.DELIVERED, OrderStatus.CANCELLED}:
        assignment = db.scalar(select(OrderAssignment).where(
            OrderAssignment.order_id == order.id,
            OrderAssignment.released_at.is_(None)).with_for_update())
        if assignment:
            assignment.released_at = db.scalar(select(func.clock_timestamp()))
            assignment.release_reason = next_status.value.lower()
    if next_status == OrderStatus.READY:
        order.dispatch_state = "queued"
        order.dispatch_retry_at = None
    event(db, order, "order.status", {"status": next_status.value}, actor=actor)
    if next_status == OrderStatus.READY:
        db.add(OutboxEvent(event_type="dispatch.ready", aggregate_id=order.id,
                           payload={"order_id": order.id}))
    db.commit()
    publish_order_event(order.id, {"type": "status", "status": next_status.value})
    return order_json(order)


@app.post("/api/riders/{rider_id}/location")
def rider_location(rider_id: str, body: LocationPing,
                   actor: Annotated[Actor, Depends(require_roles(Role.rider))],
                   db: Annotated[Session, Depends(get_db)]):
    if actor.id != rider_id:
        raise HTTPException(403, "Rider can only update their own location")
    location = update_location(rider_id, body.lat, body.lng, body.heading)
    now = location.updated_at
    orders = db.scalars(select(Order).where(Order.rider_id == rider_id,
                         Order.status.in_([OrderStatus.ACCEPTED, OrderStatus.READY,
                                           OrderStatus.PICKED_UP])))
    for order in orders:
        publish_order_event(order.id, {"type": "location", "rider_id": rider_id,
            "location": {"lat": body.lat, "lng": body.lng, "heading": body.heading},
            "eta_minutes": eta_minutes(order, location), "at": now.isoformat()})
    return {"rider_id": rider_id, "updated_at": now.isoformat()}


@app.get("/api/riders/{rider_id}/offers")
def list_offers(rider_id: str, actor: Annotated[Actor, Depends(require_roles(Role.rider))],
                db: Annotated[Session, Depends(get_db)]):
    if actor.id != rider_id:
        raise HTTPException(403, "Rider can only view their own offers")
    offers = db.scalars(select(Offer).join(Order, Order.id == Offer.order_id).where(
        Offer.rider_id == rider_id, Offer.state == OfferState.PENDING.value,
        Offer.expires_at > func.clock_timestamp(), Order.status == OrderStatus.READY,
        Order.rider_id.is_(None)).order_by(Offer.created_at))
    return {"offers": [{"offer_id": offer.id, "order_id": offer.order_id} for offer in offers]}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
def accept_offer(rider_id: str, offer_id: str,
                 actor: Annotated[Actor, Depends(require_roles(Role.rider))],
                 db: Annotated[Session, Depends(get_db)]):
    if actor.id != rider_id:
        raise HTTPException(403, "Rider can only accept their own offers")
    offer_ref = db.get(Offer, offer_id)
    if not offer_ref or offer_ref.rider_id != rider_id:
        raise HTTPException(404, "Offer not found")
    # All dispatch paths lock order -> offer -> rider, avoiding a lock-order cycle
    # between offer acceptance and a worker creating the next offer.
    order = db.scalar(select(Order).where(Order.id == offer_ref.order_id).with_for_update()
                      .execution_options(populate_existing=True))
    offer = db.scalar(select(Offer).where(Offer.id == offer_id).with_for_update()
                      .execution_options(populate_existing=True))
    rider = db.scalar(select(Actor).where(Actor.id == rider_id).with_for_update()
                      .execution_options(populate_existing=True))
    now = db.scalar(select(func.clock_timestamp()))
    if offer.state == OfferState.ACCEPTED.value and order and order.rider_id == rider_id:
        # Idempotent replay: assignment and capacity are already committed.
        return {"accepted": True, "order_id": order.id, "rider_id": rider_id}
    if offer.state != OfferState.PENDING.value or offer.expires_at <= now:
        if offer.state == OfferState.PENDING.value:
            offer.state, offer.responded_at = OfferState.EXPIRED.value, now
            offer.resolution_reason = "timeout"
            db.commit()
            enqueue_dispatch(offer.order_id, retry=True)
        raise HTTPException(409, "Offer expired or already answered")
    if not order or order.status != OrderStatus.READY or order.rider_id:
        offer.state, offer.responded_at = OfferState.CANCELLED.value, now
        offer.resolution_reason = "order_unavailable"
        db.commit()
        raise HTTPException(409, "Order is no longer available")
    try:
        location = get_location(rider_id)
    except RedisError:
        db.rollback()
        raise HTTPException(503, "Location service is temporarily unavailable")
    if not is_online(location):
        offer.state, offer.responded_at = OfferState.CANCELLED.value, now
        offer.resolution_reason = "rider_offline"
        db.commit()
        enqueue_dispatch(order.id, retry=True)
        raise HTTPException(409, "Rider location is stale")
    if active_load(db, rider_id) > rider.capacity:
        offer.state, offer.responded_at = OfferState.CANCELLED.value, now
        offer.resolution_reason = "capacity_full"
        db.commit()
        enqueue_dispatch(order.id, retry=True)
        raise HTTPException(409, "Rider capacity is full")
    order.rider_id = rider_id
    order.dispatch_state = "assigned"
    offer.state, offer.responded_at = OfferState.ACCEPTED.value, now
    # Mark other outstanding offers for this order stale under the order lock.
    for other in db.scalars(select(Offer).where(Offer.order_id == order.id,
                               Offer.state == OfferState.PENDING.value, Offer.id != offer.id)):
        other.state, other.responded_at = OfferState.CANCELLED.value, now
        other.resolution_reason = "order_assigned"
    event(db, order, "dispatch.assigned", {"rider_id": rider_id, "offer_id": offer_id}, actor=actor)
    db.add(OrderAssignment(order_id=order.id, rider_id=rider_id, assigned_at=now))
    db.add(OutboxEvent(event_type="tracking.publish", aggregate_id=order.id,
                       payload={"type": "assigned", "rider_id": rider_id}))
    db.commit()
    return {"accepted": True, "order_id": order.id, "rider_id": rider_id}


@app.get("/api/orders/{order_id}")
def get_order(order_id: str, actor: Annotated[Actor, Depends(current_actor)],
              db: Annotated[Session, Depends(get_db)]):
    order = db.get(Order, order_id)
    if not order or not can_read_order(actor, order):
        raise HTTPException(404, "Order not found")
    return order_json(order)


@app.get("/api/orders/{order_id}/track")
async def track_order(order_id: str, request: Request,
                      actor: Annotated[Actor, Depends(current_actor)],
                      db: Annotated[Session, Depends(get_db)]):
    order = db.get(Order, order_id)
    if not order or not can_read_order(actor, order):
        raise HTTPException(404, "Order not found")
    rider_location = get_location(order.rider_id)
    if not location_is_online(rider_location):
        rider_location = None
    initial = {"type": "snapshot", "order": order_json(order),
               "rider_online": rider_location is not None,
               "rider_location": ({"lat": float(rider_location.latitude),
                                   "lng": float(rider_location.longitude)} if rider_location else None),
               "eta_minutes": eta_minutes(order, rider_location)}

    async def stream():
        pubsub = redis.pubsub()
        pubsub.subscribe(TRACK_CHANNEL_PREFIX + order_id)
        try:
            yield "event: snapshot\ndata: " + json.dumps(initial) + "\n\n"
            while not await request.is_disconnected():
                message = await asyncio.to_thread(
                    pubsub.get_message, ignore_subscribe_messages=True, timeout=5)
                if message and message.get("type") == "message":
                    yield "event: update\ndata: " + message["data"] + "\n\n"
                else:
                    yield ": keepalive\n\n"
        finally:
            pubsub.close()
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/support/ask")
def support_ask(body: SupportAsk, actor: Annotated[Actor, Depends(current_actor)],
                db: Annotated[Session, Depends(get_db)]):
    # Tool calls return persisted facts; response wording cannot create a status.
    from app.support_tools import fetch_order, classify_delay
    snapshot = fetch_order(db, body.order_id)
    order = db.get(Order, body.order_id) if snapshot else None
    if not order or not can_read_order(actor, order):
        return {"answer": "I could not find an order I can access. Please check the order ID.",
                "order_id": body.order_id, "grounded": True}
    location = get_location(order.rider_id)
    if not location_is_online(location):
        location = None
    eta = eta_minutes(order, location)
    question = body.question.lower()
    if "late" in question or "delay" in question:
        reason = classify_delay(order, location, eta)
        answer = {
            "completed": f"The order is {order.status.value.lower()}; the live system has no active delay to explain.",
            "payment_wait": "The order is waiting for payment confirmation. I do not have evidence of another delay reason.",
            "dispatch_wait": "The food is ready and dispatch is looking for an available nearby rider.",
            "rider_location_missing": "A rider is assigned, but their location has not arrived yet, so I cannot estimate the delay.",
            "route_eta": f"The rider is assigned and the current route estimate is about {eta} minutes.",
            "insufficient_data": f"The latest recorded status is {order.status.value}; there is not enough live data to identify a delay reason.",
        }[reason]
    elif "where" in question or "status" in question or "order" in question:
        answer = f"Your order is {order.status.value.lower().replace('_', ' ')}."
        if order.rider_id and location:
            answer += f" The rider's last location was {float(location.latitude):.5f}, {float(location.longitude):.5f}; ETA is about {eta} minutes."
        elif order.rider_id:
            answer += " A rider is assigned, but no recent location is available."
        elif order.status == OrderStatus.READY:
            answer += " Dispatch is finding an available rider."
    else:
        answer = "I can answer where an order is or explain a delay. Ask about this order's status or timing."
    return {"answer": answer, "order_id": order.id, "status": order.status.value,
            "eta_minutes": eta, "grounded": True}


@app.get("/api/admin/delays/classify")
def delay_classification(actor: Annotated[Actor, Depends(require_roles(Role.admin))],
                         db: Annotated[Session, Depends(get_db)]):
    # Ops classification is derived from current persisted signals, not generated order state.
    orders = db.scalars(select(Order).where(Order.status.in_([OrderStatus.PLACED, OrderStatus.ACCEPTED,
                                                               OrderStatus.READY, OrderStatus.PICKED_UP])))
    counts = {"payment_wait": 0, "dispatch_wait": 0, "rider_location_missing": 0,
              "in_progress": 0, "no_signal": 0}
    for order in orders:
        if not order.payment_succeeded:
            counts["payment_wait"] += 1
        elif order.status == OrderStatus.READY and not order.rider_id:
            counts["dispatch_wait"] += 1
        elif order.rider_id and not location_is_online(get_location(order.rider_id)):
            counts["rider_location_missing"] += 1
        elif order.status in {OrderStatus.PICKED_UP, OrderStatus.ACCEPTED, OrderStatus.READY}:
            counts["in_progress"] += 1
        else:
            counts["no_signal"] += 1
    return {"classified_at": utcnow().isoformat(), "counts": counts}

