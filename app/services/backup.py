import hashlib
import json
import logging
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import utcnow
from app.models.ops import BackupRecord
from app.services.locks import LOCK_BACKUP, exclusive

logger = logging.getLogger("app.backup")

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]


class BackupUploader(Protocol):
    def upload(self, path: Path) -> str: ...

    def delete(self, file_id: str) -> None: ...


class GoogleDriveUploader:
    def __init__(self, credentials_file: str, folder_id: str):
        self.credentials_file = credentials_file
        self.folder_id = folder_id
        self._service = None

    def _drive(self):
        if self._service is not None:
            return self._service
        from google.oauth2 import credentials as user_credentials
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        info = json.loads(Path(self.credentials_file).read_text(encoding="utf-8"))
        if info.get("type") == "service_account":
            creds = service_account.Credentials.from_service_account_info(info, scopes=DRIVE_SCOPES)
        else:
            creds = user_credentials.Credentials.from_authorized_user_info(
                info, scopes=DRIVE_SCOPES
            )
        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def upload(self, path: Path) -> str:
        from googleapiclient.http import MediaFileUpload

        media = MediaFileUpload(str(path), mimetype="application/octet-stream", resumable=True)
        metadata = {"name": path.name, "parents": [self.folder_id]}
        created = (
            self._drive()
            .files()
            .create(body=metadata, media_body=media, fields="id", supportsAllDrives=True)
            .execute()
        )
        return created["id"]

    def delete(self, file_id: str) -> None:
        self._drive().files().delete(fileId=file_id, supportsAllDrives=True).execute()


_uploader_override: BackupUploader | None = None


def set_uploader_override(uploader: BackupUploader | None) -> None:
    global _uploader_override
    _uploader_override = uploader


def get_uploader() -> BackupUploader | None:
    if _uploader_override is not None:
        return _uploader_override
    settings = get_settings()
    if settings.gdrive_credentials_file and settings.gdrive_folder_id:
        return GoogleDriveUploader(settings.gdrive_credentials_file, settings.gdrive_folder_id)
    return None


def drive_configured() -> bool:
    return get_uploader() is not None


def dump_database(target: Path) -> None:
    settings = get_settings()
    url = make_url(settings.database_url)
    command = [
        settings.pg_dump_path,
        "--format=custom",
        "--no-owner",
        f"--host={url.host or 'localhost'}",
        f"--port={url.port or 5432}",
        f"--username={url.username}",
        f"--dbname={url.database}",
        f"--file={target}",
    ]
    env = {**os.environ, "PGPASSWORD": url.password or ""}
    try:
        completed = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=1800, check=False
        )
    except FileNotFoundError as exc:
        raise AppError(
            "pg_dump was not found. Install PostgreSQL client tools or set PG_DUMP_PATH",
            "pg_dump_missing",
            500,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError("pg_dump took too long", "backup_timeout", 500) from exc
    if completed.returncode != 0:
        raise AppError(f"pg_dump failed: {completed.stderr.strip()[:500]}", "backup_failed", 500)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prune(db: Session, uploader: BackupUploader | None) -> int:
    settings = get_settings()
    cutoff = utcnow() - timedelta(days=settings.backup_retention_days)
    old = db.scalars(select(BackupRecord).where(BackupRecord.created_at < cutoff)).all()
    removed = 0
    for record in old:
        path = settings.backup_dir / record.filename
        path.unlink(missing_ok=True)
        if record.drive_file_id and uploader is not None:
            try:
                uploader.delete(record.drive_file_id)
            except Exception:
                logger.exception("could not delete old backup %s from Drive", record.filename)
                continue
        db.delete(record)
        removed += 1
    db.flush()
    return removed


def run_backup(db: Session) -> BackupRecord:
    settings = get_settings()
    with exclusive(LOCK_BACKUP) as acquired:
        if not acquired:
            raise AppError("A backup is already running", "backup_running", 409)
        settings.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = utcnow().strftime("%Y%m%d-%H%M%S")
        filename = f"school-portal-{stamp}.dump"
        target = settings.backup_dir / filename
        record = BackupRecord(filename=filename, status="running")
        db.add(record)
        db.commit()
        try:
            dump_database(target)
        except AppError as exc:
            target.unlink(missing_ok=True)
            record.status = "failed"
            record.error = exc.message[:1000]
            db.commit()
            raise
        record.size_bytes = target.stat().st_size
        record.sha256 = sha256_of(target)
        uploader = get_uploader()
        if uploader is None:
            record.status = "local_only"
        else:
            try:
                record.drive_file_id = uploader.upload(target)
                record.uploaded_at = utcnow()
                record.status = "uploaded"
            except Exception as exc:
                logger.exception("backup upload to Google Drive failed")
                record.status = "upload_failed"
                record.error = f"Upload failed: {exc}"[:1000]
        db.commit()
        prune(db, uploader)
        db.commit()
        return record


def retry_failed_uploads(db: Session) -> int:
    uploader = get_uploader()
    if uploader is None:
        return 0
    settings = get_settings()
    pending = db.scalars(
        select(BackupRecord).where(BackupRecord.status == "upload_failed").order_by(BackupRecord.id)
    ).all()
    done = 0
    for record in pending:
        path = settings.backup_dir / record.filename
        if not path.is_file():
            continue
        try:
            record.drive_file_id = uploader.upload(path)
        except Exception as exc:
            record.error = f"Upload failed: {exc}"[:1000]
            continue
        record.status = "uploaded"
        record.uploaded_at = utcnow()
        record.error = None
        done += 1
    db.flush()
    return done
