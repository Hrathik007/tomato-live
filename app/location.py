"""Redis-backed current rider locations and offline cleanup."""
from dataclasses import dataclass
from datetime import datetime, timezone

from app.config import settings
from app.infra import RIDER_GEO_KEY, RIDER_LAST_SEEN_KEY, location_key, redis

_UPSERT_LOCATION = redis.register_script("""
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local previous = redis.call('ZSCORE', KEYS[3], ARGV[3])
local was_offline = 1
if previous and (now - tonumber(previous)) < tonumber(ARGV[6]) then
  was_offline = 0
end
redis.call('GEOADD', KEYS[1], ARGV[2], ARGV[1], ARGV[3])
redis.call('HSET', KEYS[2], 'lat', ARGV[1], 'lng', ARGV[2], 'heading', ARGV[5], 'updated_at', now)
redis.call('ZADD', KEYS[3], now, ARGV[3])
return {now, was_offline}
""")

_CLEAN_STALE = redis.register_script("""
local removed = {}
for i = 2, #ARGV do
  local rider = ARGV[i]
  local score = redis.call('ZSCORE', KEYS[1], rider)
  if score and tonumber(score) <= tonumber(ARGV[1]) then
    redis.call('ZREM', KEYS[1], rider)
    redis.call('ZREM', KEYS[2], rider)
    redis.call('DEL', KEYS[3] .. rider .. ':location')
    table.insert(removed, rider)
  end
end
return removed
""")


@dataclass(frozen=True)
class LocationSnapshot:
    rider_id: str
    latitude: float
    longitude: float
    heading: float | None
    updated_at: datetime
    was_offline: bool = False


def update_location(rider_id: str, lat: float, lng: float,
                    heading: float | None = None) -> LocationSnapshot:
    """Atomically update GEO, metadata, and last-seen using server arrival time."""
    result = _UPSERT_LOCATION(
        keys=[RIDER_GEO_KEY, location_key(rider_id), RIDER_LAST_SEEN_KEY],
        args=[str(lat), str(lng), rider_id, "", "" if heading is None else str(heading),
              settings.location_offline_seconds * 1000])
    now_ms, was_offline = int(result[0]), bool(int(result[1]))
    return LocationSnapshot(rider_id, lat, lng, heading,
                            datetime.fromtimestamp(now_ms / 1000, timezone.utc), was_offline)


def get_location(rider_id: str | None) -> LocationSnapshot | None:
    if not rider_id:
        return None
    data = redis.hgetall(location_key(rider_id))
    if not data or "updated_at" not in data:
        return None
    stamp = datetime.fromtimestamp(int(data["updated_at"]) / 1000, timezone.utc)
    return LocationSnapshot(rider_id, float(data["lat"]), float(data["lng"]),
                            float(data["heading"]) if data.get("heading") else None, stamp)


def is_online(location: LocationSnapshot | None, now: datetime | None = None) -> bool:
    if location is None:
        return False
    now = now or datetime.now(timezone.utc)
    return (now - location.updated_at).total_seconds() < settings.location_offline_seconds


def fresh_candidate_ids(rider_ids: list[str], now_ms: int | None = None) -> list[str]:
    if not rider_ids:
        return []
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    scores = redis.zmscore(RIDER_LAST_SEEN_KEY, rider_ids)
    cutoff = now_ms - settings.location_offline_seconds * 1000
    return [rider_id for rider_id, score in zip(rider_ids, scores)
            if score is not None and float(score) > cutoff]


def remove_stale_locations(now_ms: int | None = None, batch_size: int = 500) -> list[str]:
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    cutoff = now_ms - settings.location_offline_seconds * 1000
    stale = redis.zrangebyscore(RIDER_LAST_SEEN_KEY, min="-inf", max=cutoff, start=0,
                                num=batch_size)
    if not stale:
        return []
    return list(_CLEAN_STALE(keys=[RIDER_LAST_SEEN_KEY, RIDER_GEO_KEY, "tomato:rider:"],
                              args=[str(cutoff), *stale]))


def cleanup_stale_locations(now_ms: int | None = None, batch_size: int = 500) -> int:
    return len(remove_stale_locations(now_ms=now_ms, batch_size=batch_size))
