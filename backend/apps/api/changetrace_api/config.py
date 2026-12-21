from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CHANGETRACE_", env_file=".env", extra="ignore")
    environment: str = "development"
    database_url: str = "sqlite:///./changetrace.db"
    redis_url: str = "redis://localhost:6379/0"
    queue_mode: str = "inline"
    allowed_origins: str = "http://localhost:5173"
    local_repository_root: str = "."
    snapshot_storage_root: str = ".changetrace/snapshots"
    rate_limit_per_minute: int = 60
    auth_rate_limit_per_minute: int = 15
    max_request_body_bytes: int = 10_485_760
    auth_mode: str = "development"
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128"
    github_client_id: str = ""
    github_client_secret: str = ""
    github_callback_url: str = "http://localhost:8000/api/v1/auth/github/callback"
    web_url: str = "http://localhost:5173"
    session_secret: str = "change-me-in-production"
    session_ttl_seconds: int = 86400
    session_cookie_secure: bool = False
    github_app_id: str = ""
    github_app_private_key: str = ""
    github_webhook_secret: str = ""
    github_api_base_url: str = "https://api.github.com"
    github_web_base_url: str = "https://github.com"
    github_app_slug: str = ""
    github_app_verify_ssl: bool = True
    sandbox_max_file_size_bytes: int = 5_000_000
    sandbox_max_total_bytes: int = 100_000_000
    sandbox_max_files_count: int = 5_000
    sandbox_max_scan_seconds: float = 60.0
    sandbox_memory_limit_mb: int = 1024
    sandbox_max_open_files: int = 1024
    otel_exporter: str = "none"
    otel_endpoint: str = "http://localhost:4317"

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def validate_trusted_proxy_cidrs(cls, value: str) -> str:
        cidrs = [part.strip() for part in value.split(",") if part.strip()]
        if not cidrs:
            raise ValueError("CHANGETRACE_TRUSTED_PROXY_CIDRS must contain at least one CIDR")
        try:
            for cidr in cidrs:
                ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise ValueError("CHANGETRACE_TRUSTED_PROXY_CIDRS contains an invalid CIDR") from exc
        return ",".join(cidrs)

    @model_validator(mode="after")
    def validate_production_security(self) -> Settings:
        if self.environment == "production":
            if not re.fullmatch(r"[0-9a-fA-F]{64}", self.session_secret):
                raise ValueError("CHANGETRACE_SESSION_SECRET must be a unique 64-character hex key in production")
            if self.auth_mode != "oauth":
                raise ValueError("CHANGETRACE_AUTH_MODE must be 'oauth' in production")
            if not self.session_cookie_secure:
                raise ValueError("CHANGETRACE_SESSION_COOKIE_SECURE must be True in production")
            if self.database_url.startswith("sqlite"):
                raise ValueError("CHANGETRACE_DATABASE_URL must use PostgreSQL in production")
            database_url = urlsplit(self.database_url)
            if not database_url.scheme.startswith("postgresql"):
                raise ValueError("CHANGETRACE_DATABASE_URL must use PostgreSQL in production")
            database_password = database_url.password or ""
            if not re.fullmatch(r"[0-9a-fA-F]{64}", database_password):
                raise ValueError("CHANGETRACE_DATABASE_URL must include a unique 64-character hex PostgreSQL password")
            redis_url = urlsplit(self.redis_url)
            if redis_url.scheme not in {"redis", "rediss"} or not re.fullmatch(
                r"[0-9a-fA-F]{64}", redis_url.password or ""
            ):
                raise ValueError("CHANGETRACE_REDIS_URL must include a unique 64-character hex password in production")
            if not self.github_client_id or not self.github_client_secret:
                raise ValueError("GitHub OAuth client credentials must be configured in production")
            if not self.github_callback_url.startswith("https://") or not self.web_url.startswith("https://"):
                raise ValueError("GitHub callback and web URLs must use https:// in production")
            if any(not origin.strip().startswith("https://") for origin in self.allowed_origins.split(",")):
                raise ValueError("CHANGETRACE_ALLOWED_ORIGINS must contain only https:// origins in production")
            if not self.github_api_base_url.startswith("https://"):
                raise ValueError("CHANGETRACE_GITHUB_API_BASE_URL must use https:// in production")
            if not self.github_web_base_url.startswith("https://"):
                raise ValueError("CHANGETRACE_GITHUB_WEB_BASE_URL must use https:// in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
