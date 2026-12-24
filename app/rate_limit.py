"""Atomic Redis fixed window limits for API traffic."""
import asyncio
import hashlib

import jwt
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from app.config import settings
from app.infra import redis

_WINDOW = redis.register_script('''
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end
return {count, redis.call('PTTL', KEYS[1])}
''')


def consume(key: str, limit: int, window_ms: int = 60000) -> tuple[bool, int]:
    count, remaining = _WINDOW(keys=[key], args=[window_ms])
    return int(count) <= limit, max(1, (int(remaining) + 999) // 1000)


class RateLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        if not settings.rate_limit_enabled or scope['type'] != 'http' or not path.startswith('/api/'):
            return await self.app(scope, receive, send)
        headers = dict(scope.get('headers', []))
        auth = headers.get(b'authorization', b'').decode('latin1')
        identity = 'ip:' + str((scope.get('client') or ('unknown',))[0])
        if auth.startswith('Bearer '):
            try:
                claims = jwt.decode(auth[7:], settings.jwt_secret, algorithms=['HS256'],
                                    options={'require': ['sub', 'exp']})
                identity = 'user:' + str(claims['sub'])
            except jwt.PyJWTError:
                pass
        group, limit = 'api', settings.rate_limit_per_minute
        if path == '/api/eval/actors':
            group, limit = 'eval', settings.rate_limit_eval_per_minute
        elif path.startswith('/api/riders/') and path.endswith('/location'):
            group, limit = 'location', settings.rate_limit_location_per_minute
        elif path == '/api/support/ask':
            group, limit = 'support', settings.rate_limit_support_per_minute
        digest = hashlib.sha256((group + ':' + identity).encode()).hexdigest()
        try:
            allowed, retry = await asyncio.to_thread(consume, 'tomato:limit:' + digest, limit,
                                                    settings.rate_limit_window_seconds * 1000)
        except RedisError:
            response = JSONResponse(status_code=503, content={'error': {'code': 'service_unavailable',
                'message': 'Rate limit service unavailable', 'details': None}})
            return await response(scope, receive, send)
        if not allowed:
            response = JSONResponse(status_code=429, headers={'Retry-After': str(retry)},
                content={'error': {'code': 'rate_limited', 'message': 'Request limit exceeded',
                                   'details': None}})
            return await response(scope, receive, send)
        await self.app(scope, receive, send)
