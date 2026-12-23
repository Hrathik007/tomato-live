"""Grounded straight-line-to-road-adjusted ETA estimates."""
from math import asin, ceil, cos, radians, sin, sqrt

from app.config import settings
from app.location import LocationSnapshot
from app.models import Actor, Order, OrderStatus


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dlat = radians(lat2 - lat1)
    dlng = radians(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2
    return 6371.0 * 2 * asin(sqrt(a))


def estimate_eta_seconds(order: Order, location: LocationSnapshot | None,
                         restaurant: Actor | None) -> int | None:
    """Estimate current order arrival time; None means location/route is unavailable.

    The road factor adjusts Haversine distance but does not model live traffic or turns.
    No route sequencing data exists for multi-order riders, so this estimates only the
    direct legs for this order.
    """
    status = order.status.value if hasattr(order.status, "value") else str(order.status)
    if status == OrderStatus.DELIVERED.value:
        return 0
    if status == OrderStatus.CANCELLED.value:
        return None
    if not order.rider_id or location is None:
        return None

    rider_lat, rider_lng = float(location.latitude), float(location.longitude)
    delivery_lat, delivery_lng = float(order.delivery_lat), float(order.delivery_lng)
    distance_km = 0.0
    extra_seconds = 0
    if status in {OrderStatus.ACCEPTED.value, OrderStatus.READY.value}:
        if (restaurant is None or restaurant.latitude is None or restaurant.longitude is None):
            return None
        restaurant_lat, restaurant_lng = float(restaurant.latitude), float(restaurant.longitude)
        distance_km = haversine_km(rider_lat, rider_lng, restaurant_lat, restaurant_lng)
        distance_km += haversine_km(restaurant_lat, restaurant_lng, delivery_lat, delivery_lng)
        extra_seconds = settings.eta_pickup_handling_seconds
    elif status == OrderStatus.PICKED_UP.value:
        distance_km = haversine_km(rider_lat, rider_lng, delivery_lat, delivery_lng)
    else:
        return None

    adjusted_km = distance_km * settings.eta_road_distance_factor
    travel_seconds = adjusted_km / settings.eta_average_speed_kmh * 3600
    minimum = max(0, settings.eta_minimum_seconds)
    return max(minimum, ceil(travel_seconds + extra_seconds))


def eta_minutes_from_seconds(seconds: int | None) -> int | None:
    return None if seconds is None else ceil(max(0, seconds) / 60)
