from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.common import ORMModel, audit
from app.core.database import get_db
from app.core.deps import client_ip, current_user, current_user_any_state
from app.core.ratelimit import login_rate_limit
from app.models.core import DeviceToken, User
from app.models.enums import DevicePlatform, Role
from app.services import auth as auth_service

router = APIRouter(prefix="/auth", tags=["Authentication"])


class LoginRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=255, description="Phone number or email")
    password: str = Field(min_length=1, max_length=200)


class RefreshRequest(BaseModel):
    refresh_token: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=1, max_length=200)


class DeviceRequest(BaseModel):
    token: str = Field(min_length=10, max_length=512)
    platform: DevicePlatform


class UserOut(ORMModel):
    id: int
    full_name: str
    phone: str | None
    email: str | None
    role: Role
    is_active: bool
    must_change_password: bool


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int
    must_change_password: bool
    user: UserOut


@router.post("/login", response_model=TokenOut, dependencies=[Depends(login_rate_limit)])
def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)):
    user = auth_service.authenticate(db, body.identifier, body.password)
    tokens = auth_service.issue_tokens(db, user)
    audit(db, user, "auth.login", "user", user.id, {"ip": client_ip(request)})
    db.commit()
    return {**tokens, "user": user}


@router.post("/refresh", response_model=TokenOut, dependencies=[Depends(login_rate_limit)])
def refresh(body: RefreshRequest, db: Session = Depends(get_db)):
    user, tokens = auth_service.rotate_refresh_token(db, body.refresh_token)
    db.commit()
    return {**tokens, "user": user}


@router.post("/logout", status_code=204)
def logout(body: RefreshRequest, db: Session = Depends(get_db)):
    auth_service.revoke_token(db, body.refresh_token)
    db.commit()


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(current_user_any_state)):
    return user


@router.post("/change-password", response_model=TokenOut)
def change_password(
    body: ChangePasswordRequest,
    user: User = Depends(current_user_any_state),
    db: Session = Depends(get_db),
):
    auth_service.change_password(db, user, body.current_password, body.new_password)
    tokens = auth_service.issue_tokens(db, user)
    audit(db, user, "auth.change_password", "user", user.id)
    db.commit()
    return {**tokens, "user": user}


@router.post("/devices", status_code=204)
def register_device(
    body: DeviceRequest, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    existing = db.query(DeviceToken).filter(DeviceToken.token == body.token).one_or_none()
    if existing:
        existing.user_id = user.id
        existing.platform = body.platform
    else:
        db.add(DeviceToken(user_id=user.id, token=body.token, platform=body.platform))
    db.commit()
