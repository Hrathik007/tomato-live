import json

from redis import Redis

from app.config import settings

redis = Redis.from_url(settings.redis_url, decode_responses=True,
                       socket_connect_timeout=3, socket_timeout=5)
DISPATCH_STREAM = "tomato:dispatch"
TRACK_CHANNEL_PREFIX = "tomato:track:"
RIDER_GEO_KEY = "tomato:riders:geo"
RIDER_LAST_SEEN_KEY = "tomato:riders:last_seen"
DISPATCH_DEADLETTER_STREAM = "tomato:dispatch:dead-letter"
DISPATCH_RETRY_KEY_PREFIX = "tomato:dispatch:failures:"


def location_key(rider_id: str) -> str:
    return f"tomato:rider:{rider_id}:location"


def enqueue_dispatch(order_id: str, retry: bool = False) -> None:
    from app.config import settings
    if settings.dispatch_backend == "celery":
        from app.celery_app import dispatch_order
        dispatch_order.apply_async(args=[order_id], retry=True)
        return
    if settings.dispatch_backend != "streams":
        raise ValueError("Unsupported dispatch backend")
    redis.xadd(DISPATCH_STREAM, {"order_id": order_id, "retry": "1" if retry else "0"},
               maxlen=100000, approximate=True)


def publish_order_event(order_id: str, event: dict) -> None:
    redis.publish(TRACK_CHANNEL_PREFIX + order_id, json.dumps(event, default=str))

