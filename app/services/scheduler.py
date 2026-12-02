import logging
from datetime import timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.security import utcnow
from app.models.academics import SyncReceipt
from app.models.core import RefreshToken
from app.models.ops import BackupRecord
from app.services import backup as backup_service
from app.services import fees as fee_service
from app.services.locks import (
    LOCK_CLEANUP,
    LOCK_DISPATCH,
    LOCK_REMINDERS,
    exclusive,
)
from app.services.notifications import dispatch_queued

logger = logging.getLogger("app.scheduler")


def job_dispatch() -> None:
    with exclusive(LOCK_DISPATCH) as acquired:
        if not acquired:
            return
        with session_scope() as db:
            result = dispatch_queued(db)
        if result["processed"]:
            logger.info("notifications dispatched: %s", result)


def job_reminders() -> None:
    with exclusive(LOCK_REMINDERS) as acquired:
        if not acquired:
            return
        with session_scope() as db:
            result = fee_service.send_reminders(db, overdue_only=True)
        logger.info("fee reminders: %s", result)


def job_backup() -> None:
    try:
        with session_scope() as db:
            recent = db.scalar(
                select(BackupRecord.id).where(
                    BackupRecord.created_at > utcnow() - timedelta(minutes=30),
                    BackupRecord.status != "failed",
                )
            )
            if recent:
                logger.info("a backup was made in the last 30 minutes, skipping")
                return
            record = backup_service.run_backup(db)
            retried = backup_service.retry_failed_uploads(db)
        logger.info(
            "backup %s finished as %s (retried uploads: %s)",
            record.filename,
            record.status,
            retried,
        )
    except Exception:
        logger.exception("scheduled backup failed")


def job_cleanup() -> None:
    with exclusive(LOCK_CLEANUP) as acquired:
        if not acquired:
            return
        now = utcnow()
        with session_scope() as db:
            db.execute(
                delete(RefreshToken).where(RefreshToken.expires_at < now - timedelta(days=7))
            )
            db.execute(delete(SyncReceipt).where(SyncReceipt.created_at < now - timedelta(days=90)))


def start_scheduler() -> BackgroundScheduler:
    settings = get_settings()
    hour, minute = (int(part) for part in settings.backup_time.split(":"))
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        job_dispatch, "interval", seconds=60, id="dispatch", max_instances=1, coalesce=True
    )
    scheduler.add_job(job_reminders, "cron", hour=8, minute=0, id="reminders", max_instances=1)
    scheduler.add_job(job_backup, "cron", hour=hour, minute=minute, id="backup", max_instances=1)
    scheduler.add_job(job_cleanup, "cron", hour=3, minute=30, id="cleanup", max_instances=1)
    scheduler.start()
    logger.info("scheduler started (backup at %s UTC)", settings.backup_time)
    return scheduler
