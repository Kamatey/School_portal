from collections.abc import Callable
from datetime import UTC

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.security import decode_access_token, utcnow
from app.models.core import RolePermission, User
from app.models.enums import MANAGEMENT_ROLES, STAFF_ROLES, Role

bearer_scheme = HTTPBearer(auto_error=False)


def _load_user(
    credentials: HTTPAuthorizationCredentials | None, db: Session, allow_password_change: bool
) -> User:
    if credentials is None:
        raise UnauthorizedError("Authentication required", code="not_authenticated")
    payload = decode_access_token(credentials.credentials)
    user = db.get(User, int(payload["sub"]))
    if user is None or not user.is_active:
        raise UnauthorizedError("Account is not active", code="inactive_account")
    if user.locked_until and user.locked_until.astimezone(UTC) > utcnow():
        raise UnauthorizedError("Account is locked", code="account_locked")
    if payload.get("tv") != user.token_version:
        raise UnauthorizedError("Please sign in again", code="token_revoked")
    if user.must_change_password and not allow_password_change:
        raise ForbiddenError("You must change your password first", code="password_change_required")
    return user


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    return _load_user(credentials, db, allow_password_change=False)


def current_user_any_state(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    return _load_user(credentials, db, allow_password_change=True)


def permissions_for(db: Session, role: Role) -> set[str]:
    rows = db.scalars(select(RolePermission.permission).where(RolePermission.role == role))
    return set(rows)


def has_permission(db: Session, user: User, permission: str) -> bool:
    if user.role == Role.director:
        return True
    return permission in permissions_for(db, user.role)


def require_permission(*permissions: str) -> Callable:
    def dependency(user: User = Depends(current_user), db: Session = Depends(get_db)) -> User:
        if user.role in (Role.parent, Role.student):
            raise ForbiddenError("You do not have access to this resource")
        granted = permissions_for(db, user.role) if user.role != Role.director else None
        for permission in permissions:
            if granted is not None and permission not in granted:
                raise ForbiddenError(f"Missing permission: {permission}")
        return user

    return dependency


def require_roles(*roles: Role) -> Callable:
    allowed = set(roles)

    def dependency(user: User = Depends(current_user)) -> User:
        if user.role not in allowed:
            raise ForbiddenError("Your role cannot do this")
        return user

    return dependency


require_management = require_roles(*MANAGEMENT_ROLES)
require_director = require_roles(Role.director)
require_staff = require_roles(*STAFF_ROLES)
require_portal_user = require_roles(Role.parent, Role.student)


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and get_settings().trust_proxy_headers:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"
