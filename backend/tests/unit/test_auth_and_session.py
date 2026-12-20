import time
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.changetrace_api.config import get_settings
from apps.api.changetrace_api.database import SessionLocal, create_schema
from apps.api.changetrace_api.models import Organization, User, WebSession
from apps.api.changetrace_api.security import (
    authenticate_websocket,
    create_session,
    current_principal,
    revoke_session,
)


@pytest.fixture(autouse=True)
def setup_db():
    create_schema()
    with SessionLocal() as session:
        # Create test org and user
        org_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        org = Organization(id=org_id, name="Test Auth Org")
        user = User(id=user_id, organization_id=org_id, email="auth_test@example.com", role="OWNER")
        session.add_all([org, user])
        session.commit()
        yield user_id, org_id


def test_create_and_revoke_session(setup_db):
    user_id, org_id = setup_db
    token, expires_at = create_session(user_id)
    assert token is not None
    assert expires_at > int(time.time())

    with SessionLocal() as session:
        ws = session.scalar(select(WebSession).where(WebSession.user_id == user_id))
        assert ws is not None
        assert ws.expires_at == expires_at

    revoke_session(token)

    with SessionLocal() as session:
        ws = session.scalar(select(WebSession).where(WebSession.user_id == user_id))
        assert ws is None


def test_current_principal_with_session(setup_db):
    user_id, org_id = setup_db
    token, _ = create_session(user_id)

    # In production auth mode
    settings = get_settings()
    orig_mode = settings.auth_mode
    try:
        settings.auth_mode = "github"
        principal = current_principal(changetrace_session=token)
        assert str(principal.user_id) == user_id
        assert str(principal.organization_id) == org_id
        assert principal.role == "OWNER"

        # Missing token raises 401
        with pytest.raises(HTTPException) as exc_info:
            current_principal(changetrace_session=None)
        assert exc_info.value.status_code == 401
    finally:
        settings.auth_mode = orig_mode


def test_authenticate_websocket(setup_db):
    user_id, org_id = setup_db
    token, _ = create_session(user_id)

    mock_ws = MagicMock()
    mock_ws.cookies = {"changetrace_session": token}
    mock_ws.query_params = {}
    mock_ws.headers = {}

    settings = get_settings()
    orig_mode = settings.auth_mode
    try:
        settings.auth_mode = "github"
        principal = authenticate_websocket(mock_ws)
        assert str(principal.user_id) == user_id
        assert str(principal.organization_id) == org_id

        # Unauthorized websocket
        unauth_ws = MagicMock()
        unauth_ws.cookies = {}
        unauth_ws.query_params = {}
        unauth_ws.headers = {}
        with pytest.raises(HTTPException) as exc_info:
            authenticate_websocket(unauth_ws)
        assert exc_info.value.status_code == 401
    finally:
        settings.auth_mode = orig_mode


def test_request_body_size_limit_returns_413():
    from fastapi.testclient import TestClient

    from apps.api.changetrace_api.main import _rate_limiter, app

    _rate_limiter.reset()
    client = TestClient(app)
    settings = get_settings()
    orig_max = settings.max_request_body_bytes
    try:
        settings.max_request_body_bytes = 32
        resp = client.post(
            "/api/v1/repositories",
            content=b'{"name": "too-large-payload-for-limit", "source_path": "."}',
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 413
        assert resp.json()["detail"] == "Request body too large"
        assert resp.headers.get("x-content-type-options") == "nosniff"
    finally:
        settings.max_request_body_bytes = orig_max
        _rate_limiter.reset()


def test_auth_login_rate_limit_returns_429():
    from fastapi.testclient import TestClient

    from apps.api.changetrace_api.main import _rate_limiter, app

    _rate_limiter.reset()
    client = TestClient(app)
    settings = get_settings()
    orig_limit = settings.auth_rate_limit_per_minute
    try:
        settings.auth_rate_limit_per_minute = 2
        for _ in range(2):
            r = client.get("/api/v1/auth/dev/login", follow_redirects=False)
            assert r.status_code == 302
        blocked = client.get("/api/v1/auth/dev/login", follow_redirects=False)
        assert blocked.status_code == 429
        assert blocked.json()["detail"] == "Authentication rate limit exceeded"
    finally:
        settings.auth_rate_limit_per_minute = orig_limit
        _rate_limiter.reset()


def test_unhandled_exception_returns_clean_500_without_stack_trace():
    from fastapi.testclient import TestClient

    from apps.api.changetrace_api.main import _rate_limiter, app

    _rate_limiter.reset()

    @app.get("/api/v1/_test_boom")
    def _boom():
        raise RuntimeError("sensitive internal trace details")

    client = TestClient(app, raise_server_exceptions=False)
    try:
        resp = client.get("/api/v1/_test_boom", headers={"x-request-id": "req-500-test"})
        assert resp.status_code == 500
        body = resp.json()
        assert body == {"detail": "Internal server error", "request_id": "req-500-test"}
        assert "RuntimeError" not in resp.text
        assert "sensitive internal trace" not in resp.text
        assert resp.headers.get("x-frame-options") == "DENY"
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != "/api/v1/_test_boom"]
        _rate_limiter.reset()
