import os
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET = "dev-only-change-me"  # noqa: S105  refused in production
LOCAL_DATABASE_URL = "postgresql+psycopg://veyra:veyra@localhost:5432/veyra"


def _default_database_url() -> str:
    """VEYRA_DATABASE_URL wins. Otherwise use the DATABASE_URL a platform add-on sets (Heroku)."""
    return os.environ.get("DATABASE_URL") or LOCAL_DATABASE_URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VEYRA_", env_file=".env", extra="ignore")

    env: Literal["development", "test", "production"] = "development"
    database_url: str = Field(default_factory=_default_database_url, validate_default=True)
    secret_key: str = DEFAULT_SECRET
    max_upload_bytes: int = 10 * 1024 * 1024
    cors_origins: list[str] = ["http://localhost:3000"]
    session_max_age_seconds: int = 8 * 3600
    cookie_secure: bool = False
    log_level: str = "INFO"

    # Stage 1: Identity & Access
    enforce_mfa_for_admins: bool | None = None
    account_lockout_attempts: int = 5
    account_lockout_minutes: int = 15
    password_reset_ttl_minutes: int = 30
    invitation_ttl_days: int = 7
    app_base_url: str = "http://localhost:3000"
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "no-reply@veyra.local"
    smtp_use_tls: bool = True
    # Stage 2: Background jobs & worker
    worker_inline: bool | None = None
    worker_poll_interval_seconds: float = 1.0
    worker_lease_seconds: int = 120
    worker_sweep_interval_seconds: float = 30.0
    worker_retention_interval_seconds: float = 3600.0
    job_max_attempts: int = 5
    job_backoff_base_seconds: int = 5
    job_backoff_max_seconds: int = 300
    # Stage 2: Object storage (S3-compatible or local)
    storage_backend: str = "local"  # local | s3
    storage_local_dir: str = ""
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_force_path_style: bool = False
    signed_url_ttl_seconds: int = 300

    @property
    def run_jobs_inline(self) -> bool:
        if self.worker_inline is not None:
            return self.worker_inline
        # Separate web/worker dynos require shared object storage (S3-compatible).
        # Fall back to inline execution in production if local disk storage is still active.
        if self.env != "production":
            return True
        return self.storage_backend.lower() != "s3" and not self.s3_bucket

    @property
    def mfa_enforced_for_admins(self) -> bool:
        return bool(self.enforce_mfa_for_admins)

    @property
    def google_oidc_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_redirect_uri)

    @field_validator("database_url")
    @classmethod
    def _use_psycopg_driver(cls, v: str) -> str:
        """Platforms hand out postgres:// URLs. SQLAlchemy needs the psycopg 3 driver named."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix) :]
        return v

    def validate_for_runtime(self) -> None:
        """Refuse unsafe production configuration at startup (F-11)."""
        if self.env == "production":
            problems = []
            if self.secret_key == DEFAULT_SECRET or len(self.secret_key) < 32:
                problems.append("VEYRA_SECRET_KEY must be set to a random value of at least 32 characters")
            if not self.cookie_secure:
                problems.append("VEYRA_COOKIE_SECURE must be true in production")
            if problems:
                raise RuntimeError("Unsafe production configuration: " + "; ".join(problems))


settings = Settings()
