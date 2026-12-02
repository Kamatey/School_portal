from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError, UnauthorizedError, ValidationFailed
from app.core.phone import looks_like_phone, normalize_phone
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    new_refresh_token,
    password_needs_rehash,
    utcnow,
    validate_password_strength,
    verify_password,
)
from app.models.core import RefreshToken, User


class AccountLocked(AppError):
    status_code = 423
    code = "account_locked"


def find_user_by_identifier(db: Session, identifier: str) -> User | None:
    identifier = identifier.strip()
    if looks_like_phone(identifier):
        try:
            phone = normalize_phone(identifier)
        except ValidationFailed:
            return None
        return db.scalar(select(User).where(User.phone == phone))
    return db.scalar(select(User).where(User.email == identifier.lower()))


def authenticate(db: Session, identifier: str, password: str) -> User:
    settings = get_settings()
    user = find_user_by_identifier(db, identifier)
    now = utcnow()
    if user and user.locked_until and user.locked_until > now:
        raise AccountLocked("Too many failed attempts. Try again later")
    valid = verify_password(password, user.password_hash if user else None)
    if user is None or not valid:
        if user is not None:
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= settings.max_failed_logins:
                user.locked_until = now + timedelta(minutes=settings.lockout_minutes)
                user.failed_login_attempts = 0
            db.commit()
        raise UnauthorizedError("Invalid phone/email or password", code="invalid_credentials")
    if not user.is_active:
        raise UnauthorizedError("This account has been deactivated", code="inactive_account")
    user.failed_login_attempts = 0
    user.locked_until = None
    user.last_login_at = now
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    return user


def issue_tokens(db: Session, user: User) -> dict:
    settings = get_settings()
    access, expires_in = create_access_token(user.id, user.role.value, user.token_version)
    raw, hashed = new_refresh_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hashed,
            expires_at=utcnow() + timedelta(days=settings.refresh_token_days),
        )
    )
    db.flush()
    return {
        "access_token": access,
        "refresh_token": raw,
        "token_type": "bearer",
        "expires_in": expires_in,
        "must_change_password": user.must_change_password,
    }


def rotate_refresh_token(db: Session, raw: str) -> tuple[User, dict]:
    record = db.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)).with_for_update()
    )
    if record is None:
        raise UnauthorizedError("Refresh token is not valid", code="invalid_token")
    now = utcnow()
    if record.revoked_at is not None:
        revoke_all_tokens(db, record.user_id)
        db.commit()
        raise UnauthorizedError("Refresh token was already used", code="token_reuse")
    if record.expires_at <= now:
        raise UnauthorizedError("Refresh token has expired", code="token_expired")
    user = db.get(User, record.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("Account is not active", code="inactive_account")
    record.revoked_at = now
    return user, issue_tokens(db, user)


def revoke_token(db: Session, raw: str) -> None:
    record = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
    if record and record.revoked_at is None:
        record.revoked_at = utcnow()


def revoke_all_tokens(db: Session, user_id: int) -> None:
    db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    user = db.get(User, user_id)
    if user is not None:
        user.token_version += 1


def change_password(db: Session, user: User, current: str, new: str) -> None:
    if not verify_password(current, user.password_hash):
        raise UnauthorizedError("Current password is incorrect", code="invalid_credentials")
    if current == new:
        raise ValidationFailed("New password must be different from the current one")
    validate_password_strength(new)
    user.password_hash = hash_password(new)
    user.must_change_password = False
    revoke_all_tokens(db, user.id)


def create_user(
    db: Session,
    *,
    full_name: str,
    role,
    password: str,
    phone: str | None = None,
    email: str | None = None,
    must_change_password: bool = False,
    validate_strength: bool = True,
) -> User:
    if not phone and not email:
        raise ValidationFailed("A phone number or an email is required")
    phone = normalize_phone(phone) if phone else None
    email = email.strip().lower() if email else None
    clauses = []
    if phone:
        clauses.append(User.phone == phone)
    if email:
        clauses.append(User.email == email)
    if db.scalar(select(User.id).where(or_(*clauses))):
        raise AppError("A user with this phone or email already exists", "duplicate_user", 409)
    if validate_strength:
        validate_password_strength(password)
    user = User(
        full_name=full_name.strip(),
        role=role,
        phone=phone,
        email=email,
        password_hash=hash_password(password),
        must_change_password=must_change_password,
    )
    db.add(user)
    db.flush()
    return user
