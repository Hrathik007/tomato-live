import hashlib
import hmac
import json
import logging
import re
import time
import asyncio
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import current_actor, issue_token, require_roles
from app.config import settings
from app.db import Base, engine, get_db, SessionLocal
from app.dispatch import active_load, eta_minutes, location_is_online
from app.infra import TRACK_CHANNEL_PREFIX, enqueue_dispatch, publish_order_event, redis
from app.location import LocationSnapshot, get_location, is_online, update_location
from app.models import (Actor, IdempotencyKey, Offer, OfferState, Order, OrderAssignment,
                        OrderEvent, OrderStatus, OutboxEvent, PaymentEvent, Role, utcnow)
from app.tracking import normalize_legacy_event, tracking_event
from redis.asyncio import Redis as AsyncRedis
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
    if settings.app_env == "production":
        if (len(settings.jwt_secret) < 32 or settings.jwt_secret in {
                "dev-only-change-this-secret", "replace-with-a-long-random-secret"}):
            raise RuntimeError("Set a private JWT_SECRET before starting in production")
        if settings.webhook_secret.startswith(("replace-", "REDACTED_")):
            raise RuntimeError("Set WEBHOOK_SECRET before starting in production")
    try:
        yield
    finally:
        redis.close()
        engine.dispose()


app = FastAPI(title="Tomato Live API", version="1.0.0", description=(
    "Order lifecycle, capacity-safe dispatch, rider locations and real-time tracking."),
    docs_url="/docs", redoc_url="/redoc", lifespan=lifespan)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs", status_code=307)


class RequestAdmission:
    """Bound DB-backed requests before they occupy worker threads or connections.

    Streaming connections have their own lifecycle and do not hold a DB session.
    Support has a separate limit because provider calls can take seconds.
    """
    def __init__(self, app):
        self.app = app
        self.regular = asyncio.Semaphore(20)
        self.support = asyncio.Semaphore(4)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or not path.startswith("/api/")
                or path.endswith("/track")):
            return await self.app(scope, receive, send)
        limit = self.support if path == "/api/support/ask" else self.regular
        try:
            await asyncio.wait_for(limit.acquire(), timeout=15)
        except TimeoutError:
            response = JSONResponse(status_code=503, content={"error": {
                "code": "service_busy", "message": "Please retry shortly", "details": None}})
            return await response(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            limit.release()


app.add_middleware(RequestAdmission)
from app.rate_limit import RateLimit
app.add_middleware(RateLimit)


class RequestCorrelation:
    """Log request metadata without headers, bodies, query strings or credentials."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            request_id = str(uuid.UUID(headers.get(b"x-request-id", b"").decode()))
        except (ValueError, UnicodeError):
            request_id = str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id
        started, status = time.perf_counter(), 500

        async def correlated_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []),
                                      (b"x-request-id", request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, correlated_send)
        finally:
            route = getattr(scope.get("route"), "path", "<unmatched>")
            raw_order_id = (scope.get("path_params", {}).get("order_id")
                            or scope.get("state", {}).get("order_id"))
            try:
                order_id = str(uuid.UUID(str(raw_order_id))) if raw_order_id else None
            except ValueError:
                order_id = None
            log.info(json.dumps({"event": "http_request", "request_id": request_id,
                "order_id": order_id, "method": scope["method"], "route": route, "status": status,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2)}))


app.add_middleware(RequestCorrelation)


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
    return readiness()


@app.get("/live")
def liveness():
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    try:
        redis.ping()
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
    except (RedisError, SQLAlchemyError):
        raise HTTPException(503, "A required service is unavailable")
    return {"status": "ok"}


@app.get("/tracking-demo", include_in_schema=False)
def tracking_demo():
    return FileResponse(Path(__file__).with_name("tracking-demo.html"),
                        media_type="text/html; charset=utf-8")


@app.post("/api/eval/actors")
def eval_actors(body: EvalActors, db: Annotated[Session, Depends(get_db)]):
    if not settings.enable_eval_hooks:
        raise HTTPException(404, "Not found")
    output = {"riders": [], "restaurants": [], "customers": []}
    for role, count in ((Role.rider, body.riders), (Role.restaurant, body.restaurants),
                        (Role.customer, body.customers)):
        for _ in range(count):
            actor = Actor(role=role, capacity=body.rider_capacity if role == Role.rider else 0)
            if role == Role.restaurant:
                actor.latitude = body.near.lat
                actor.longitude = body.near.lng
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
        request.state.order_id = existing.order_id
        return existing.response_payload or order_json(db.get(Order, existing.order_id))
    restaurant = db.get(Actor, body.restaurant_id)
    if not restaurant or restaurant.role != Role.restaurant:
        raise HTTPException(422, "restaurant_id must identify a restaurant")
    order = Order(customer_id=actor.id, restaurant_id=restaurant.id, total=Decimal(str(body.total)),
                  currency=body.currency.upper(), delivery_lat=body.delivery.lat,
                  delivery_lng=body.delivery.lng, status=OrderStatus.PLACED)
    try:
        db.add(order)
        db.flush()
        response_payload = order_json(order)
        db.add(IdempotencyKey(key=idempotency_key, customer_id=actor.id,
                              request_hash=digest, order_id=order.id,
                              response_payload=response_payload))
        event(db, order, "order.created", actor=actor)
        db.commit()
        request.state.order_id = order.id
    except IntegrityError:
        db.rollback()
        existing = db.get(IdempotencyKey, (actor.id, idempotency_key))
        if existing and existing.request_hash == digest:
            request.state.order_id = existing.order_id
            return existing.response_payload or order_json(db.get(Order, existing.order_id))
        raise HTTPException(409, "Idempotency-Key conflict")
    return response_payload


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
    try:
        live_location = get_location(order.rider_id) if order.rider_id else None
    except RedisError:
        live_location = None
    restaurant = db.get(Actor, order.restaurant_id)
    status_payload = tracking_event(order, "order_status", restaurant=restaurant,
                                    location=live_location)
    status_payload["status_updated_at"] = order.updated_at.isoformat()
    db.add(OutboxEvent(event_type="tracking.publish", aggregate_id=order.id,
                       payload=status_payload))
    db.commit()
    return order_json(order)


@app.post("/api/riders/{rider_id}/location")
def rider_location(rider_id: str, body: LocationPing,
                   actor: Annotated[Actor, Depends(require_roles(Role.rider))],
                   db: Annotated[Session, Depends(get_db)]):
    if actor.id != rider_id:
        raise HTTPException(403, "Rider can only update their own location")
    location = update_location(rider_id, body.lat, body.lng, body.heading)
    active_orders = db.execute(select(Order, Actor).join(
        OrderAssignment, OrderAssignment.order_id == Order.id).join(
        Actor, Actor.id == Order.restaurant_id).where(
        OrderAssignment.rider_id == rider_id, OrderAssignment.released_at.is_(None),
        Order.status.in_([OrderStatus.ACCEPTED, OrderStatus.READY, OrderStatus.PICKED_UP])))
    for order, restaurant in active_orders:
        event_type = "rider_online" if location.was_offline else "rider_location"
        payload = tracking_event(order, event_type, restaurant=restaurant, location=location,
                                 server_timestamp=location.updated_at)
        publish_order_event(order.id, payload)
        publish_order_event(order.id, tracking_event(
            order, "eta_update", restaurant=restaurant, location=location,
            server_timestamp=location.updated_at))
    return {"rider_id": rider_id, "updated_at": location.updated_at.isoformat()}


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
    restaurant = db.get(Actor, order.restaurant_id)
    db.add(OutboxEvent(event_type="tracking.publish", aggregate_id=order.id,
                       payload=tracking_event(order, "rider_assigned", restaurant=restaurant,
                                              location=location, server_timestamp=now)))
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
    async_redis = AsyncRedis.from_url(settings.redis_url, decode_responses=True)
    pubsub = async_redis.pubsub()
    try:
        # Subscribe before reading the snapshot so state changes during snapshot
        # construction remain buffered for delivery afterward.
        await pubsub.subscribe(TRACK_CHANNEL_PREFIX + order_id)
        await pubsub.get_message(ignore_subscribe_messages=False, timeout=1.0)
        db.refresh(order)
        restaurant = db.get(Actor, order.restaurant_id)
        trackable_status = order.status in {
            OrderStatus.ACCEPTED, OrderStatus.READY, OrderStatus.PICKED_UP}
        try:
            rider_location = (await asyncio.to_thread(get_location, order.rider_id)
                              if order.rider_id and trackable_status else None)
        except RedisError:
            raise HTTPException(503, "Tracking is temporarily unavailable")
        online_location = rider_location if location_is_online(rider_location) else None
        initial = tracking_event(
            order, "snapshot", restaurant=restaurant, location=rider_location,
            force_offline=bool(order.rider_id and trackable_status and
                               online_location is None))
        initial["order"] = order_json(order)
        initial["status_updated_at"] = order.updated_at.isoformat()
        initial["restaurant_location"] = (
            {"lat": float(restaurant.latitude), "lng": float(restaurant.longitude)}
            if restaurant and restaurant.latitude is not None and restaurant.longitude is not None
            else None)
        initial["delivery_location"] = {"lat": float(order.delivery_lat),
                                         "lng": float(order.delivery_lng)}
        initial["location_freshness"]["age_seconds"] = (
            round(max(0.0, (datetime.now(timezone.utc) - rider_location.updated_at).total_seconds()), 3)
            if rider_location else None)
        # The DB session may be closed by FastAPI after the response finishes; close
        # it explicitly now so a long-lived stream consumes no PostgreSQL connection.
        db.close()
    except HTTPException:
        with suppress(RedisError):
            await pubsub.aclose()
        with suppress(RedisError):
            await async_redis.aclose()
        raise
    except RedisError:
        with suppress(RedisError):
            await pubsub.aclose()
        with suppress(RedisError):
            await async_redis.aclose()
        db.close()
        raise HTTPException(503, "Tracking is temporarily unavailable")

    async def stream():
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=settings.sse_event_queue_size)

        async def enqueue(item: dict):
            if queue.full():
                while not queue.empty():
                    with suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                queue.put_nowait({"__resync__": True})
                return False
            queue.put_nowait(item)
            return True

        async def read_pubsub():
            try:
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    try:
                        item = json.loads(message["data"])
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if not await enqueue(item):
                        return
            except asyncio.CancelledError:
                raise
            except RedisError:
                await enqueue({"__unavailable__": True})

        async def detect_disconnect():
            while not await request.is_disconnected():
                await asyncio.sleep(1)

        reader_task = asyncio.create_task(read_pubsub())
        disconnect_task = asyncio.create_task(detect_disconnect())
        last_location = online_location
        try:
            # Keep the assessment's original snapshot frame and payload fields.
            yield "event: snapshot\ndata: " + json.dumps(initial, default=str) + "\n\n"
            if order.status in {OrderStatus.DELIVERED, OrderStatus.CANCELLED}:
                return
            while True:
                next_item = asyncio.create_task(queue.get())
                done, _pending = await asyncio.wait(
                    {next_item, disconnect_task},
                    timeout=settings.sse_heartbeat_seconds,
                    return_when=asyncio.FIRST_COMPLETED)
                if disconnect_task in done:
                    next_item.cancel()
                    with suppress(asyncio.CancelledError):
                        await next_item
                    break
                if next_item not in done:
                    next_item.cancel()
                    with suppress(asyncio.CancelledError):
                        await next_item
                    heartbeat = tracking_event(
                        order, "heartbeat", restaurant=restaurant,
                        location=last_location,
                        force_offline=bool(order.rider_id and last_location is None))
                    yield "event: update\ndata: " + json.dumps(heartbeat) + "\n\n"
                    continue
                item = next_item.result()
                if item.get("__resync__"):
                    yield "event: resync\ndata: " + json.dumps({
                        "event_type": "resync", "order_id": order_id,
                        "reason": "slow_consumer", "server_timestamp": utcnow().isoformat()}) + "\n\n"
                    break
                if item.get("__unavailable__"):
                    yield "event: tracking_unavailable\ndata: " + json.dumps({
                        "event_type": "tracking_unavailable", "order_id": order_id,
                        "server_timestamp": utcnow().isoformat()}) + "\n\n"
                    break
                item = normalize_legacy_event(item, initial)
                if item.get("event_type") == "order_status":
                    event_status_at = item.get("status_updated_at")
                    if event_status_at and event_status_at <= initial["status_updated_at"]:
                        continue
                if item.get("event_type") in {"rider_location", "rider_online"}:
                    lat, lng = item.get("lat"), item.get("lng")
                    if lat is not None and lng is not None:
                        stamp = datetime.fromisoformat(item["server_timestamp"].replace("Z", "+00:00"))
                        last_location = LocationSnapshot(order.rider_id, float(lat), float(lng),
                                                         None, stamp)
                elif item.get("event_type") == "rider_offline":
                    last_location = None
                yield "event: update\ndata: " + json.dumps(item, default=str) + "\n\n"
                if (item.get("event_type") == "order_status" and
                        item.get("status") in {OrderStatus.DELIVERED.value,
                                                OrderStatus.CANCELLED.value}):
                    break
        finally:
            disconnect_task.cancel()
            reader_task.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect_task
            with suppress(asyncio.CancelledError):
                await reader_task
            with suppress(RedisError):
                await pubsub.aclose()
            with suppress(RedisError):
                await async_redis.aclose()
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform",
                                      "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


@app.post("/api/support/ask")
def support_ask(body: SupportAsk, actor: Annotated[Actor, Depends(current_actor)],
                db: Annotated[Session, Depends(get_db)]):
    from app.ai.agent import answer_support
    order = db.get(Order, body.order_id)
    if not order or not can_read_order(actor, order):
        raise HTTPException(404, "Order not found")
    actor_context = {"actor_id": actor.id, "actor_role": actor.role.value}
    # Release the request's PostgreSQL connection before any provider network call.
    db.close()
    return answer_support(order_id=body.order_id, question=body.question, **actor_context)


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

