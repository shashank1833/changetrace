import pytest

from apps.api.changetrace_api.config import Settings


def test_production_rejects_default_session_secret():
    with pytest.raises(ValueError) as exc_info:
        Settings(environment="production", session_secret="change-me-in-production")
    assert "CHANGETRACE_SESSION_SECRET" in str(exc_info.value)


def test_production_accepts_configured_session_secret():
    hex64 = "a" * 64
    secret = "f" * 64
    settings = Settings(
        environment="production",
        session_secret=secret,
        auth_mode="oauth",
        session_cookie_secure=True,
        database_url=f"postgresql+psycopg://changetrace:{hex64}@postgres:5432/changetrace",
        redis_url=f"redis://:{hex64}@redis:6379/0",
        github_client_id="client-id",
        github_client_secret="client-secret",
        github_callback_url="https://changetrace.example.com/api/v1/auth/github/callback",
        web_url="https://changetrace.example.com",
        allowed_origins="https://changetrace.example.com",
    )
    assert settings.environment == "production"
    assert settings.session_secret == secret
