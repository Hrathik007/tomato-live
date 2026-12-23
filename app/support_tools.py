from app.location import LocationSnapshot
from app.models import Order, OrderStatus


def fetch_order(db, order_id: str) -> dict | None:
    """Return persisted business facts for a support answer."""
    order = db.get(Order, order_id)
    if not order:
        return None
    return {"order_id": order.id, "status": order.status.value,
            "payment_succeeded": order.payment_succeeded, "rider_assigned": bool(order.rider_id)}


def classify_delay(order: Order, location: LocationSnapshot | None, eta_minutes: int | None) -> str:
    """Support tool: deterministic operational reason from current order signals."""
    if order.status in {OrderStatus.DELIVERED, OrderStatus.CANCELLED}:
        return "completed"
    if not order.payment_succeeded:
        return "payment_wait"
    if order.status == OrderStatus.READY and not order.rider_id:
        return "dispatch_wait"
    if order.rider_id and location is None:
        return "rider_location_missing"
    if eta_minutes is not None:
        return "route_eta"
    return "insufficient_data"

