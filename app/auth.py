from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import Actor, Role

bearer = HTTPBearer(auto_error=False)


def issue_token(actor: Actor) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": actor.id, "role": actor.role.value, "iat": now,
                       "exp": now + timedelta(minutes=settings.jwt_expire_minutes)},
                      settings.jwt_secret, algorithm="HS256")


def current_actor(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
                  db: Annotated[Session, Depends(get_db)]) -> Actor:
    if not credentials:
        raise HTTPException(401, "Bearer token required")
    try:
        claims = jwt.decode(credentials.credentials, settings.jwt_secret, algorithms=["HS256"])
        actor = db.get(Actor, claims.get("sub"))
    except jwt.PyJWTError:
        actor = None
    if actor is None:
        raise HTTPException(401, "Invalid or expired token")
    return actor


def require_roles(*roles: Role):
    def dependency(actor: Annotated[Actor, Depends(current_actor)]) -> Actor:
        if actor.role not in roles:
            raise HTTPException(403, "Role is not allowed for this operation")
        return actor
    return dependency

