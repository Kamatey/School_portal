import hashlib
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from app.cli import main as cli_main
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.security import utcnow
from app.models.core import User
from app.models.ops import BackupRecord
from app.services import backup as backup_service


class FakeDrive:
    def __init__(self, fail=False):
        self.fail = fail
        self.files = {}
        self.deleted = []

    def upload(self, path):
        if self.fail:
            raise RuntimeError("quota exceeded")
        file_id = f"drive-{len(self.files) + 1}"
        self.files[file_id] = Path(path).read_bytes()
        return file_id

    def delete(self, file_id):
        self.deleted.append(file_id)
        self.files.pop(file_id, None)


@pytest.fixture(autouse=True)
def reset_uploader():
    backup_service.set_uploader_override(None)
    yield
    backup_service.set_uploader_override(None)


def test_backup_creates_a_valid_dump_file(client, director, world):
    response = client.post("/admin/backups/run", headers=director["h"])
    assert response.status_code == 201, response.text
    record = response.json()
    assert record["status"] == "local_only" and record["size_bytes"] > 1000
    path = get_settings().backup_dir / record["filename"]
    assert path.is_file()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"]
    pg_restore = Path(get_settings().pg_dump_path).with_name(
        "pg_restore.exe" if get_settings().pg_dump_path.endswith(".exe") else "pg_restore"
    )
    listing = subprocess.run([str(pg_restore), "--list", str(path)], capture_output=True, text=True)
    assert (
        listing.returncode == 0 and "TABLE DATA" in listing.stdout and "students" in listing.stdout
    )


def test_backup_uploads_to_google_drive_when_configured(client, director):
    drive = FakeDrive()
    backup_service.set_uploader_override(drive)
    record = client.post("/admin/backups/run", headers=director["h"]).json()
    assert record["status"] == "uploaded" and record["drive_file_id"] == "drive-1"
    path = get_settings().backup_dir / record["filename"]
    assert drive.files["drive-1"] == path.read_bytes()
    status = client.get("/admin/backups/status", headers=director["h"]).json()
    assert status["google_drive_configured"] is True and status["last_success_on_drive"] is True


def test_failed_upload_keeps_local_copy_and_retries_later(client, director):
    drive = FakeDrive(fail=True)
    backup_service.set_uploader_override(drive)
    record = client.post("/admin/backups/run", headers=director["h"]).json()
    assert record["status"] == "upload_failed" and "quota exceeded" in record["error"]
    assert (get_settings().backup_dir / record["filename"]).is_file()
    status = client.get("/admin/backups/status", headers=director["h"]).json()
    assert status["last_attempt"]["status"] == "upload_failed" and status["last_success_at"] is None
    drive.fail = False
    with SessionLocal() as db:
        assert backup_service.retry_failed_uploads(db) == 1
        db.commit()
    listing = client.get("/admin/backups", headers=director["h"]).json()
    assert listing[0]["status"] == "uploaded" and listing[0]["error"] is None


def test_old_backups_are_pruned_from_disk_and_drive(client, director):
    drive = FakeDrive()
    backup_service.set_uploader_override(drive)
    first = client.post("/admin/backups/run", headers=director["h"]).json()
    with SessionLocal() as db:
        record = db.get(BackupRecord, first["id"])
        record.created_at = utcnow() - timedelta(days=get_settings().backup_retention_days + 3)
        db.commit()
    second = client.post("/admin/backups/run", headers=director["h"]).json()
    assert drive.deleted == ["drive-1"]
    assert not (get_settings().backup_dir / first["filename"]).exists()
    assert (get_settings().backup_dir / second["filename"]).exists()
    ids = [b["id"] for b in client.get("/admin/backups", headers=director["h"]).json()]
    assert ids == [second["id"]]


def test_missing_pg_dump_is_reported_and_recorded(client, director, monkeypatch):
    monkeypatch.setattr(get_settings(), "pg_dump_path", "definitely-not-installed")
    response = client.post("/admin/backups/run", headers=director["h"])
    assert response.status_code == 500 and response.json()["error"]["code"] == "pg_dump_missing"
    listing = client.get("/admin/backups", headers=director["h"]).json()
    assert listing[0]["status"] == "failed" and "pg_dump" in listing[0]["error"]
    assert not (get_settings().backup_dir / listing[0]["filename"]).exists()


def test_backup_is_for_the_director_only(client, headmaster, teacher, director):
    assert client.post("/admin/backups/run", headers=headmaster["h"]).status_code == 403
    assert client.get("/admin/backups", headers=teacher["h"]).status_code == 403
    assert client.get("/admin/backups/status").status_code == 401
    assert client.get("/admin/backups/status", headers=director["h"]).json()["last_attempt"] is None


def test_google_drive_uploader_uses_folder_and_shared_drive_flag(tmp_path, monkeypatch):
    calls = {}

    class Files:
        def create(self, **kwargs):
            calls["create"] = kwargs
            return self

        def delete(self, **kwargs):
            calls["delete"] = kwargs
            return self

        def execute(self):
            return {"id": "abc123"}

    class Service:
        def files(self):
            return Files()

    dump = tmp_path / "x.dump"
    dump.write_bytes(b"data")
    uploader = backup_service.GoogleDriveUploader("unused.json", "folder-1")
    uploader._service = Service()
    monkeypatch.setattr("googleapiclient.http.MediaFileUpload", lambda *a, **k: "media")
    assert uploader.upload(dump) == "abc123"
    assert calls["create"]["body"] == {"name": "x.dump", "parents": ["folder-1"]}
    assert calls["create"]["supportsAllDrives"] is True
    uploader.delete("abc123")
    assert calls["delete"] == {"fileId": "abc123", "supportsAllDrives": True}


def test_cli_creates_first_director(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cli",
            "create-user",
            "--name",
            "First Director",
            "--role",
            "director",
            "--phone",
            "0244000777",
            "--password",
            "Strong1234",
        ],
    )
    assert cli_main() == 0
    with SessionLocal() as db:
        assert db.query(User).filter(User.phone == "+233244000777").one().role.value == "director"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cli",
            "create-user",
            "--name",
            "Weak",
            "--role",
            "director",
            "--phone",
            "0244000778",
            "--password",
            "short",
        ],
    )
    assert cli_main() == 1
