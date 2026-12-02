import os
import tempfile
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
_env = dotenv_values(ROOT / ".env")
TEST_URL = os.environ.get("TEST_DATABASE_URL") or _env.get("TEST_DATABASE_URL")
if not TEST_URL:
    raise RuntimeError("Set TEST_DATABASE_URL to a throwaway Postgres database for tests")

_tmp = Path(tempfile.mkdtemp(prefix="school-portal-tests-"))
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DATABASE_URL": TEST_URL,
        "JWT_SECRET": "test-secret-test-secret-test-secret-1234",
        "UPLOAD_DIR": str(_tmp / "uploads"),
        "BACKUP_DIR": str(_tmp / "backups"),
        "PAYMENT_WEBHOOK_SECRET": "webhook-test-secret",
        "BIOMETRIC_DEVICE_KEYS": "device-key-1",
        "ENABLE_SCHEDULER": "false",
        "ARGON2_TIME_COST": "1",
        "ARGON2_MEMORY_KIB": "8192",
        "ARGON2_PARALLELISM": "1",
        "SCHOOL_CODE": "TST",
        "LOGIN_RATE_LIMIT": "1000",
        "PUBLIC_RATE_LIMIT": "1000",
        "MAX_UPLOAD_MB": "1",
        "GDRIVE_CREDENTIALS_FILE": "",
        "GDRIVE_FOLDER_ID": "",
    }
)
