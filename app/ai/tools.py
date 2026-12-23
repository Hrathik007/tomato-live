"""Authorized, database-backed functions exposed to the model through an allowlist."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.eta import estimate_eta_seconds, eta_minutes_from_seconds
from app.infra import redis
from app.location import LocationSnapshot, get_location, is_online
from app.models import (Actor, Offer, Order, OrderAssignment, OrderEvent, OrderStatus,
                        OutboxEvent, PaymentEvent, Role)


class ToolAccessError(Exception):
    """A tool request is outside the authenticated request's order scope."""


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    order_id: str


def authorized_order(actor_id: str, actor_role: str, order_id: str,
                    requested_order_id: str) -> tuple[Order, Actor | None]:
    if requested_order_id != order_id:
        raise ToolAccessError("Order is outside the authorized support scope")
    with SessionLocal() as db:
        actor = db.get(Actor, actor_id)
        order = db.get(Order, order_id)
        if not actor or actor.role.value != actor_role or not order:
            raise ToolAccessError("Order is outside the authorized support scope")
        allowed = (actor.role == Role.admin or
                   (actor.role == Role.customer and actor.id == order.customer_id) or
                   (actor.role == Role.restaurant and actor.id == order.restaurant_id) or
                   (actor.role == Role.rider and actor.id == order.rider_id))
        if not allowed:
            raise ToolAccessError("Order is outside the authorized support scope")
        db.expunge(order)
        restaurant = db.get(Actor, order.restaurant_id)
        if restaurant:
            db.expunge(restaurant)
        return order, restaurant


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _status_value(order: Order) -> str:
    return order.status.value if hasattr(order.status, "value") else str(order.status)


def _events(order_id: str) -> list[dict[str, Any]]:
    with SessionLocal() as db:
        rows = list(db.scalars(select(OrderEvent).where(OrderEvent.order_id == order_id)
                               .order_by(OrderEvent.created_at, OrderEvent.id)))
        return [{"kind": row.kind, "payload": row.payload, "created_at": _iso(row.created_at)}
                for row in rows]


def _timeline(order: Order) -> dict[str, Any]:
    history = _events(order.id)
    timestamps: dict[str, str] = {"created_at": _iso(order.created_at)}
    for event in history:
        if event["kind"] == "order.status":
            status = event["payload"].get("status")
            if status:
                timestamps[f"{str(status).lower()}_at"] = event["created_at"]
    with SessionLocal() as db:
        assignments = list(db.scalars(select(OrderAssignment).where(
            OrderAssignment.order_id == order.id).order_by(OrderAssignment.assigned_at)))
        offers = list(db.scalars(select(Offer).where(Offer.order_id == order.id)
                                 .order_by(Offer.created_at)))
        payment = db.scalar(select(PaymentEvent).where(PaymentEvent.order_id == order.id)
                            .order_by(PaymentEvent.received_at).limit(1))
        if payment:
            timestamps["payment_confirmed_at"] = _iso(payment.received_at)
    if assignments:
        timestamps["rider_assigned_at"] = _iso(assignments[0].assigned_at)
    return {
        "order_id": order.id,
        "timestamps": timestamps,
        "status_history": history,
        "assignments": [{"rider_id": row.rider_id, "assigned_at": _iso(row.assigned_at),
                         "released_at": _iso(row.released_at),
                         "release_reason": row.release_reason} for row in assignments],
        "offers": [{"state": row.state, "created_at": _iso(row.created_at),
                    "expires_at": _iso(row.expires_at), "responded_at": _iso(row.responded_at),
                    "resolution_reason": row.resolution_reason} for row in offers],
    }


def get_order_status(context: dict, arguments: dict) -> dict:
    order, _ = authorized_order(**context, requested_order_id=ToolArguments.model_validate(arguments).order_id)
    timeline = _timeline(order)
    return {"order_id": order.id, "status": _status_value(order),
            "payment_status": "PAID" if order.payment_succeeded else "PENDING",
            "rider_id": order.rider_id, "created_at": _iso(order.created_at),
            "updated_at": _iso(order.updated_at), "timestamps": timeline["timestamps"]}


def get_rider_location(context: dict, arguments: dict) -> dict:
    order, _ = authorized_order(**context, requested_order_id=ToolArguments.model_validate(arguments).order_id)
    if not order.rider_id:
        return {"order_id": order.id, "rider_id": None, "available": False,
                "latitude": None, "longitude": None, "last_seen_at": None,
                "online": False, "fresh": False, "reason": "no_rider_assigned"}
    try:
        location = get_location(order.rider_id)
    except Exception as exc:
        # Redis details are not exposed to the customer or sent to the model.
        from redis.exceptions import RedisError
        if not isinstance(exc, RedisError):
            raise
        location = None
    fresh = bool(location and is_online(location))
    offline_event_at = None
    with SessionLocal() as db:
        recent_tracking = db.scalars(select(OutboxEvent).where(
            OutboxEvent.aggregate_id == order.id,
            OutboxEvent.event_type == "tracking.publish")
            .order_by(OutboxEvent.created_at.desc()).limit(20))
        for event in recent_tracking:
            event_type = event.payload.get("event_type")
            if event_type in {"rider_offline", "rider_online"}:
                if event_type == "rider_offline":
                    offline_event_at = event.payload.get("server_timestamp") or _iso(event.created_at)
                break
    return {"order_id": order.id, "rider_id": order.rider_id, "available": fresh,
            "latitude": float(location.latitude) if location and fresh else None,
            "longitude": float(location.longitude) if location and fresh else None,
            "last_seen_at": _iso(location.updated_at) if location else None,
            "online": fresh, "fresh": fresh,
            "age_seconds": (round(max(0, (datetime.now(timezone.utc) - location.updated_at)
                                      .total_seconds()), 3) if location else None),
            "offline_event_at": offline_event_at,
            "reason": None if fresh else ("rider_offline_event" if offline_event_at else
                "stale_location" if location else "location_unavailable")}


def get_order_eta(context: dict, arguments: dict) -> dict:
    order, restaurant = authorized_order(**context,
        requested_order_id=ToolArguments.model_validate(arguments).order_id)
    location = None
    fresh = False
    if order.rider_id:
        try:
            location = get_location(order.rider_id)
            fresh = bool(location and is_online(location))
        except Exception as exc:
            from redis.exceptions import RedisError
            if not isinstance(exc, RedisError):
                raise
    seconds = estimate_eta_seconds(order, location if fresh else None, restaurant)
    status = _status_value(order)
    return {"order_id": order.id, "eta_seconds": seconds,
            "eta_available": seconds is not None, "calculated_at": datetime.now(timezone.utc).isoformat(),
            "eta_minutes": eta_minutes_from_seconds(seconds),
            "assumptions": ["Haversine distance", "configured road-distance factor",
                            "configured average rider speed"] if seconds is not None else [],
            "rider_location_fresh": fresh,
            "reason": ("delivered" if status == OrderStatus.DELIVERED.value else
                       "cancelled" if status == OrderStatus.CANCELLED.value else
                       "missing_fresh_rider_location_or_route" if seconds is None else None)}


def get_order_timeline(context: dict, arguments: dict) -> dict:
    order, _ = authorized_order(**context, requested_order_id=ToolArguments.model_validate(arguments).order_id)
    return _timeline(order)


def classify_delay_reason(context: dict, arguments: dict) -> dict:
    order, restaurant = authorized_order(**context,
        requested_order_id=ToolArguments.model_validate(arguments).order_id)
    timeline = _timeline(order)
    location_result = get_rider_location(context, {"order_id": order.id})
    eta_result = get_order_eta(context, {"order_id": order.id})
    with SessionLocal() as db:
        offers = list(db.scalars(select(Offer).where(Offer.order_id == order.id)
                                 .order_by(Offer.created_at)))
        offer_facts = [{"state": row.state, "created_at": _iso(row.created_at),
                        "expires_at": _iso(row.expires_at), "responded_at": _iso(row.responded_at),
                        "resolution_reason": row.resolution_reason} for row in offers]
    from app.ai.delay_classifier import classify_delay_facts
    return classify_delay_facts(order={"id": order.id, "status": _status_value(order),
        "payment_succeeded": order.payment_succeeded, "created_at": _iso(order.created_at),
        "dispatch_state": order.dispatch_state, "dispatch_attempts": order.dispatch_attempts,
        "rider_id": order.rider_id}, timeline=timeline, offers=offer_facts,
        location=location_result, eta=eta_result)


TOOL_FUNCTIONS = {
    "get_order_status": get_order_status,
    "get_rider_location": get_rider_location,
    "get_order_eta": get_order_eta,
    "get_order_timeline": get_order_timeline,
    "classify_delay_reason": classify_delay_reason,
}

TOOL_DESCRIPTIONS = {
    "get_order_status": "Get the authorized order's current status, payment status, assigned rider ID, and timestamps.",
    "get_rider_location": "Get the assigned rider's fresh location, online state, and freshness; unavailable values are null.",
    "get_order_eta": "Get the existing service's ETA in seconds/minutes and its assumptions.",
    "get_order_timeline": "Get persisted order status history, assignment history, and offer outcomes.",
    "classify_delay_reason": "Classify delay from persisted order, timeline, offer, assignment, and rider-location evidence.",
}


def tool_schemas(order_id: str) -> list[dict]:
    return [{"type": "function", "function": {
        "name": name, "description": TOOL_DESCRIPTIONS[name], "strict": True,
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "string", "enum": [order_id]}},
            "required": ["order_id"], "additionalProperties": False},
    }} for name in TOOL_FUNCTIONS]


def execute_tool(name: str, arguments_json: str, *, actor_id: str, actor_role: str,
                 order_id: str) -> dict:
    if name not in TOOL_FUNCTIONS:
        raise ValueError("Unknown support tool")
    try:
        arguments = json.loads(arguments_json)
        parsed = ToolArguments.model_validate(arguments)
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        raise ValueError("Invalid support tool arguments") from exc
    if parsed.order_id != order_id:
        raise ToolAccessError("Order is outside the authorized support scope")
    context = {"actor_id": actor_id, "actor_role": actor_role, "order_id": order_id}
    return TOOL_FUNCTIONS[name](context, arguments)
