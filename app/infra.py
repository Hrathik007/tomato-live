import json

from redis import Redis

from app.config import settings

redis = Redis.from_url(settings.redis_url, decode_responses=True)
DISPATCH_STREAM = "tomato:dispatch"
TRACK_CHANNEL_PREFIX = "tomato:track:"
RIDER_GEO_KEY = "tomato:riders:geo"
RIDER_LAST_SEEN_KEY = "tomato:riders:last_seen"


def location_key(rider_id: str) -> str:
    return f"tomato:rider:{rider_id}:location"


def enqueue_dispatch(order_id: str) -> None:
    redis.xadd(DISPATCH_STREAM, {"order_id": order_id}, maxlen=100000, approximate=True)


def publish_order_event(order_id: str, event: dict) -> None:
    redis.publish(TRACK_CHANNEL_PREFIX + order_id, json.dumps(event, default=str))

