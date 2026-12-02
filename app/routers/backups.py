from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.common import ORMModel, audit
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_director
from app.models.core import User
from app.models.ops import BackupRecord
from app.services import backup as backup_service

router = APIRouter(prefix="/admin/backups", tags=["Backups"])


class BackupOut(ORMModel):
    id: int
    filename: str
    size_bytes: int | None
    sha256: str | None
    status: str
    drive_file_id: str | None
    error: str | None
    created_at: datetime
    uploaded_at: datetime | None


@router.post("/run", response_model=BackupOut, status_code=201)
def run_now(user: User = Depends(require_director), db: Session = Depends(get_db)):
    record = backup_service.run_backup(db)
    audit(db, user, "backup.run", "backup", record.id, {"status": record.status})
    db.commit()
    return record


@router.get("", response_model=list[BackupOut])
def list_backups(_: User = Depends(require_director), db: Session = Depends(get_db)):
    return db.scalars(select(BackupRecord).order_by(BackupRecord.id.desc()).limit(60)).all()


@router.get("/status")
def status(_: User = Depends(require_director), db: Session = Depends(get_db)):
    settings = get_settings()
    last = db.scalar(select(BackupRecord).order_by(BackupRecord.id.desc()).limit(1))
    last_ok = db.scalar(
        select(BackupRecord)
        .where(BackupRecord.status.in_(["uploaded", "local_only"]))
        .order_by(BackupRecord.id.desc())
        .limit(1)
    )
    return {
        "google_drive_configured": backup_service.drive_configured(),
        "scheduled_daily_at_utc": settings.backup_time if settings.enable_scheduler else None,
        "retention_days": settings.backup_retention_days,
        "last_attempt": {"status": last.status, "at": last.created_at, "error": last.error}
        if last
        else None,
        "last_success_at": last_ok.created_at if last_ok else None,
        "last_success_on_drive": bool(last_ok and last_ok.drive_file_id),
    }
