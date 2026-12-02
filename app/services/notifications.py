import logging
import smtplib
import uuid
from datetime import datetime
from email.message import EmailMessage
from typing import Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ValidationFailed
from app.core.phone import normalize_phone
from app.core.security import utcnow
from app.models.comms import Notification
from app.models.core import DeviceToken, User
from app.models.enums import NotificationChannel, NotificationStatus

logger = logging.getLogger("app.notifications")


class NotificationProvider(Protocol):
    def send(self, notification: Notification) -> str: ...


class LogProvider:
    def send(self, notification: Notification) -> str:
        logger.info(
            "[%s] to=%s body=%s",
            notification.channel.value,
            notification.recipient,
            notification.body,
        )
        return f"log-{uuid.uuid4().hex[:12]}"


class HttpGatewayProvider:
    def __init__(self, url: str, api_key: str, header: str, sender: str):
        self.url = url
        self.api_key = api_key
        self.header = header
        self.sender = sender

    def send(self, notification: Notification) -> str:
        settings = get_settings()
        headers = {self.header: self.api_key} if self.api_key else {}
        payload = {
            "sender": self.sender,
            "message": notification.body,
            "recipients": [notification.recipient],
        }
        response = httpx.post(
            self.url, json=payload, headers=headers, timeout=settings.gateway_timeout_seconds
        )
        if response.status_code >= 400:
            raise RuntimeError(f"gateway returned {response.status_code}: {response.text[:200]}")
        try:
            body = response.json()
        except ValueError:
            return f"http-{uuid.uuid4().hex[:12]}"
        if isinstance(body, dict):
            reference = body.get("id") or body.get("message_id") or body.get("reference")
            if reference:
                return str(reference)[:120]
        return f"http-{uuid.uuid4().hex[:12]}"


class SmtpProvider:
    def send(self, notification: Notification) -> str:
        settings = get_settings()
        message = EmailMessage()
        message["From"] = settings.smtp_from
        message["To"] = notification.recipient
        message["Subject"] = notification.subject or "School notice"
        message.set_content(notification.body)
        with smtplib.SMTP(
            settings.smtp_host, settings.smtp_port, timeout=settings.gateway_timeout_seconds
        ) as server:
            if settings.smtp_starttls:
                server.starttls()
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password)
            server.send_message(message)
        return f"smtp-{uuid.uuid4().hex[:12]}"


class RoutingProvider:
    def __init__(self) -> None:
        self.log = LogProvider()

    def for_channel(self, channel: NotificationChannel) -> NotificationProvider:
        settings = get_settings()
        if channel == NotificationChannel.sms and settings.sms_http_url:
            return HttpGatewayProvider(
                settings.sms_http_url,
                settings.sms_http_api_key,
                settings.sms_http_api_key_header,
                settings.sms_sender_id,
            )
        if channel == NotificationChannel.whatsapp and settings.whatsapp_http_url:
            return HttpGatewayProvider(
                settings.whatsapp_http_url,
                settings.whatsapp_http_api_key,
                settings.sms_http_api_key_header,
                settings.sms_sender_id,
            )
        if channel == NotificationChannel.email and settings.smtp_host:
            return SmtpProvider()
        return self.log

    def send(self, notification: Notification) -> str:
        return self.for_channel(notification.channel).send(notification)


_router = RoutingProvider()
_override: NotificationProvider | None = None


def set_provider_override(provider: NotificationProvider | None) -> None:
    global _override
    _override = provider


def get_provider() -> NotificationProvider:
    return _override if _override is not None else _router


def queue_notification(
    db: Session,
    channel: NotificationChannel,
    recipient: str,
    body: str,
    *,
    subject: str | None = None,
    user_id: int | None = None,
    category: str = "general",
    bulk_message_id: int | None = None,
) -> Notification:
    if channel in (NotificationChannel.sms, NotificationChannel.whatsapp):
        recipient = normalize_phone(recipient)
    elif channel == NotificationChannel.email and "@" not in recipient:
        raise ValidationFailed("Email address is not valid")
    notification = Notification(
        channel=channel,
        recipient=recipient,
        body=body,
        subject=subject,
        user_id=user_id,
        category=category,
        bulk_message_id=bulk_message_id,
    )
    db.add(notification)
    db.flush()
    return notification


def queue_sms(db: Session, phone: str, body: str, **kwargs) -> Notification | None:
    try:
        return queue_notification(db, NotificationChannel.sms, phone, body, **kwargs)
    except ValidationFailed:
        logger.warning("skipped sms to invalid phone number")
        return None


def queue_push_for_user(db: Session, user_id: int, title: str, body: str, category: str) -> int:
    tokens = db.scalars(select(DeviceToken.token).where(DeviceToken.user_id == user_id)).all()
    for token in tokens:
        queue_notification(
            db,
            NotificationChannel.push,
            token,
            body,
            subject=title,
            user_id=user_id,
            category=category,
        )
    return len(tokens)


def dispatch_queued(db: Session, batch_size: int = 100) -> dict[str, int]:
    settings = get_settings()
    provider = get_provider()
    rows = db.scalars(
        select(Notification)
        .where(Notification.status == NotificationStatus.queued)
        .order_by(Notification.id)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    ).all()
    sent = failed = retried = 0
    for notification in rows:
        notification.attempts += 1
        try:
            reference = provider.send(notification)
        except Exception as exc:
            notification.error = str(exc)[:500]
            if notification.attempts >= settings.notification_max_attempts:
                notification.status = NotificationStatus.failed
                failed += 1
            else:
                retried += 1
            continue
        notification.status = NotificationStatus.sent
        notification.provider_reference = reference
        notification.sent_at = utcnow()
        notification.error = None
        sent += 1
    db.flush()
    return {"processed": len(rows), "sent": sent, "failed": failed, "retry_later": retried}


def phones_for_users(db: Session, user_ids: list[int]) -> dict[int, str]:
    rows = db.execute(
        select(User.id, User.phone).where(User.id.in_(user_ids), User.phone.is_not(None))
    )
    return {row.id: row.phone for row in rows}


def format_date(value: datetime) -> str:
    return value.strftime("%d %b %Y")
