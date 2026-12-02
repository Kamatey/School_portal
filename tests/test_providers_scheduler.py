import smtplib
from datetime import timedelta

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.security import utcnow
from app.models.comms import Notification
from app.models.core import RefreshToken, User
from app.models.enums import NotificationChannel, NotificationStatus
from app.models.ops import BackupRecord
from app.services import notifications, scheduler
from app.services.locks import LOCK_CLEANUP, exclusive
from tests.helpers import make_student


def queue(db, channel, recipient, body="Hello parent", subject=None):
    note = notifications.queue_notification(db, channel, recipient, body, subject=subject)
    db.commit()
    return note.id


def test_http_gateway_sends_sms_and_stores_reference(monkeypatch):
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured.update(url=url, json=json, headers=headers)
        return httpx.Response(200, json={"id": "MSG-77"})

    monkeypatch.setattr(httpx, "post", fake_post)
    settings = get_settings()
    monkeypatch.setattr(settings, "sms_http_url", "https://sms.example.test/send")
    monkeypatch.setattr(settings, "sms_http_api_key", "secret-key")
    with SessionLocal() as db:
        note_id = queue(db, NotificationChannel.sms, "0244123456")
        result = notifications.dispatch_queued(db)
        db.commit()
        note = db.get(Notification, note_id)
        assert result["sent"] == 1 and note.status == NotificationStatus.sent
        assert note.provider_reference == "MSG-77"
    assert captured["url"] == "https://sms.example.test/send"
    assert captured["json"]["recipients"] == ["+233244123456"]
    assert captured["json"]["message"] == "Hello parent"
    assert captured["headers"] == {"api-key": "secret-key"}


def test_http_gateway_error_is_retried_not_lost(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(503, text="try later"))
    monkeypatch.setattr(get_settings(), "sms_http_url", "https://sms.example.test/send")
    with SessionLocal() as db:
        note_id = queue(db, NotificationChannel.sms, "0244123456")
        first = notifications.dispatch_queued(db)
        db.commit()
        assert first["retry_later"] == 1
        note = db.get(Notification, note_id)
        assert note.status == NotificationStatus.queued and "503" in note.error
        notifications.dispatch_queued(db)
        notifications.dispatch_queued(db)
        db.commit()
        assert db.get(Notification, note_id).status == NotificationStatus.failed


def test_gateway_timeout_marks_attempt_failed(monkeypatch):
    def timeout(*args, **kwargs):
        raise httpx.ConnectTimeout("no route")

    monkeypatch.setattr(httpx, "post", timeout)
    monkeypatch.setattr(get_settings(), "sms_http_url", "https://sms.example.test/send")
    with SessionLocal() as db:
        queue(db, NotificationChannel.sms, "0244123456")
        result = notifications.dispatch_queued(db)
        assert result["retry_later"] == 1


def test_email_goes_through_smtp_when_configured(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["host"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, message):
            sent["to"] = message["To"]
            sent["subject"] = message["Subject"]
            sent["body"] = message.get_content().strip()

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "smtp_username", "mailer")
    monkeypatch.setattr(settings, "smtp_password", "pw")
    monkeypatch.setattr(settings, "smtp_from", "school@example.test")
    with SessionLocal() as db:
        queue(db, NotificationChannel.email, "parent@example.com", "Fees due", subject="Fees")
        assert notifications.dispatch_queued(db)["sent"] == 1
    assert sent["to"] == "parent@example.com" and sent["subject"] == "Fees"
    assert sent["tls"] and sent["login"] == ("mailer", "pw") and sent["body"] == "Fees due"


def test_unconfigured_channels_fall_back_to_the_log_provider():
    with SessionLocal() as db:
        ids = [
            queue(db, NotificationChannel.sms, "0244123456"),
            queue(db, NotificationChannel.whatsapp, "0244123456"),
            queue(db, NotificationChannel.email, "a@b.co"),
        ]
        assert notifications.dispatch_queued(db)["sent"] == 3
        db.commit()
        assert all(db.get(Notification, i).provider_reference.startswith("log-") for i in ids)


def test_queueing_rejects_bad_addresses():
    with SessionLocal() as db:
        with pytest.raises(Exception, match="not valid"):
            notifications.queue_notification(db, NotificationChannel.email, "no-at-sign", "x")
        assert notifications.queue_sms(db, "12", "x") is None


def test_scheduler_registers_all_daily_jobs():
    running = scheduler.start_scheduler()
    try:
        jobs = {job.id for job in running.get_jobs()}
        assert jobs == {"dispatch", "reminders", "backup", "cleanup"}
    finally:
        running.shutdown(wait=False)


def test_scheduled_jobs_run_cleanly(world):
    make_student(world["sections"]["Basic 1"], guardian_phone="0244000123")
    with SessionLocal() as db:
        queue(db, NotificationChannel.sms, "0244000123")
    scheduler.job_dispatch()
    with SessionLocal() as db:
        assert (
            db.query(Notification).filter(Notification.status == NotificationStatus.sent).count()
            == 1
        )
    scheduler.job_reminders()
    scheduler.job_backup()
    scheduler.job_backup()
    with SessionLocal() as db:
        assert db.query(BackupRecord).count() == 1
        user = db.query(User).first()
        db.add(
            RefreshToken(
                user_id=user.id, token_hash="x" * 64, expires_at=utcnow() - timedelta(days=30)
            )
        )
        db.commit()
    scheduler.job_cleanup()
    with SessionLocal() as db:
        assert db.query(RefreshToken).filter(RefreshToken.token_hash == "x" * 64).count() == 0


def test_advisory_lock_lets_only_one_worker_run_a_job():
    with exclusive(LOCK_CLEANUP) as first:
        assert first is True
        with exclusive(LOCK_CLEANUP) as second:
            assert second is False
    with exclusive(LOCK_CLEANUP) as again:
        assert again is True


def test_parallel_startups_seed_without_clashing():
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import delete, func, select

    from app.models.academics import GradeBoundary
    from app.models.core import RolePermission
    from app.services import seed

    with SessionLocal() as db:
        db.execute(delete(RolePermission))
        db.execute(delete(GradeBoundary))
        db.commit()

    def start(_):
        with SessionLocal() as db:
            seed.seed_essentials(db)
            db.commit()
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(start, range(4)))
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(GradeBoundary)) == 18
        assert db.scalar(select(func.count()).select_from(RolePermission)) > 50
