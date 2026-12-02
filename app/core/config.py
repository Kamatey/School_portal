import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "School Portal"
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    sql_echo: bool = False
    database_url: str = "postgresql+psycopg://school:school@localhost:5443/school_portal"
    db_pool_size: int = 10
    db_max_overflow: int = 20

    jwt_secret: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 30
    refresh_token_days: int = 14
    argon2_time_cost: int = 3
    argon2_memory_kib: int = 65536
    argon2_parallelism: int = 4
    max_failed_logins: int = 5
    lockout_minutes: int = 15
    password_min_length: int = 8
    login_rate_limit: int = 20
    login_rate_window_seconds: int = 300
    public_rate_limit: int = 10
    public_rate_window_seconds: int = 3600

    trust_proxy_headers: bool = False
    cors_origins: Annotated[list[str], NoDecode] = []
    upload_dir: Path = Path("storage/uploads")
    max_upload_mb: int = 10

    school_code: str = "SCH"
    default_country_code: str = "233"
    school_start_time: str = "08:00"
    staff_start_time: str = "07:30"
    attendance_threshold: float = 95.0

    sms_http_url: str = ""
    sms_http_api_key: str = ""
    sms_http_api_key_header: str = "api-key"
    sms_sender_id: str = "School"
    whatsapp_http_url: str = ""
    whatsapp_http_api_key: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    gateway_timeout_seconds: int = 15
    notification_max_attempts: int = 3
    payment_webhook_secret: str = ""
    biometric_device_keys: Annotated[list[str], NoDecode] = []
    reminder_cooldown_days: int = 7

    library_loan_days: int = 14
    library_fine_per_day: str = "0.50"
    annual_leave_days: int = 15
    ssnit_employee_rate: str = "0.055"
    ssnit_employer_rate: str = "0.13"

    enable_scheduler: bool = False
    backup_dir: Path = Path("backups")
    backup_time: str = "02:00"
    backup_retention_days: int = 14
    pg_dump_path: str = "pg_dump"
    gdrive_credentials_file: str = ""
    gdrive_folder_id: str = ""

    @field_validator("cors_origins", "biometric_device_keys", mode="before")
    @classmethod
    def split_csv(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def production_must_be_safe(self):
        if self.environment == "production":
            weak = ("change-me", "dev-only", "generate-a-random", "secret-secret")
            if any(marker in self.jwt_secret.lower() for marker in weak):
                raise ValueError("JWT_SECRET looks like a placeholder; set a real random secret")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
