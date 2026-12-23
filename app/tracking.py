"""Shared, privacy-scoped tracking event payloads."""
from datetime import datetime, timezone

from app.eta import estimate_eta_seconds, eta_minutes_from_seconds
from app.location import LocationSnapshot, is_online
from app.models import Actor, Order


LEGACY_EVENT_TYPES = {
    "snapshot": "snapshot",
    "order_status": "status",
    "rider_assigned": "assigned",
    "rider_location": "location",
    "rider_online": "location",
    "rider_offline": "location",
    "eta_update": "eta",
    "heartbeat": "heartbeat",
    "offer": "offer",
}


def tracking_event(order: Order, event_type: str, *, restaurant: Actor | None = None,
                   location: LocationSnapshot | None = None,
                   server_timestamp: datetime | None = None,
                   force_offline: bool = False) -> dict:
    """Build a complete event envelope without exposing coordinates when stale."""
    now = server_timestamp or datetime.now(timezone.utc)
    online = bool(location and is_online(location) and not force_offline)
    age = max(0.0, (now - location.updated_at).total_seconds()) if location else None
    stale = bool(force_offline or (location is not None and not online))
    coords = ({"lat": float(location.latitude), "lng": float(location.longitude)}
              if location and online else None)
    eta_seconds = estimate_eta_seconds(order, location if online else None, restaurant)
    stamp = now.isoformat()
    return {
        "type": LEGACY_EVENT_TYPES.get(event_type, event_type),
        "event_type": event_type,
        "order_id": order.id,
        "status": order.status.value,
        "rider_id": order.rider_id,
        "rider_online": online,
        "location": ({**coords, "heading": location.heading} if coords and location else None),
        "rider_location": coords,
        "lat": coords["lat"] if coords else None,
        "lng": coords["lng"] if coords else None,
        "location_freshness": {
            "online": online,
            "stale": stale,
            "age_seconds": round(age, 3) if age is not None else None,
            "updated_at": location.updated_at.isoformat() if location else None,
        },
        "eta_seconds": eta_seconds,
        "eta_minutes": eta_minutes_from_seconds(eta_seconds),
        "at": stamp,
        "server_timestamp": stamp,
    }


def normalize_legacy_event(payload: dict, snapshot: dict) -> dict:
    """Add the canonical event envelope to already-published Phase 4 messages."""
    result = dict(payload)
    old_type = result.get("type", "update")
    canonical = result.get("event_type") or {
        "status": "order_status", "assigned": "rider_assigned",
        "location": "rider_location", "offer": "offer", "eta": "eta_update",
    }.get(old_type, old_type)
    result.setdefault("type", LEGACY_EVENT_TYPES.get(canonical, old_type))
    result["event_type"] = canonical
    result.setdefault("order_id", snapshot.get("order_id"))
    result.setdefault("status", snapshot.get("status"))
    result.setdefault("rider_id", snapshot.get("rider_id"))
    loc = result.get("location") if isinstance(result.get("location"), dict) else None
    point = result.get("rider_location") or loc
    result.setdefault("rider_location", point)
    result.setdefault("lat", point.get("lat") if point else None)
    result.setdefault("lng", point.get("lng") if point else None)
    result.setdefault("rider_online", bool(point))
    result.setdefault("location_freshness", snapshot.get("location_freshness"))
    result.setdefault("eta_seconds", snapshot.get("eta_seconds"))
    result.setdefault("eta_minutes", snapshot.get("eta_minutes"))
    result.setdefault("server_timestamp", result.get("at") or datetime.now(timezone.utc).isoformat())
    result.setdefault("at", result["server_timestamp"])
    return result
