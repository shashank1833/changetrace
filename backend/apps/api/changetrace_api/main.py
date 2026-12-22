from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
from changetrace_schemas import (
    AnalysisResult,
    AnalysisStatus,
    ChangeCreate,
    FindingFeedbackCreate,
    JobView,
    RepositoryCreate,
)
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from services.feedback import FeedbackCalibrationEngine
from services.reporting import ReportExporter
from services.repository_analysis.sandbox import SandboxViolationError
from services.retention import RetentionService, sanitize_metadata
from workers.analysis import AnalysisPipeline

from .config import get_settings
from .database import SessionLocal, create_schema, get_session, set_tenant_context
from .models import (
    AnalysisJob,
    AnalysisRun,
    AuditLog,
    ChangeRequest,
    EvidenceRecord,
    FindingFeedback,
    Organization,
    Repository,
    RepositorySnapshot,
    User,
)
from .rate_limiter import get_rate_limiter
from .security import (
    Principal,
    create_session,
    current_principal,
    oauth_state,
    require_admin,
    require_write,
    revoke_session,
    validate_oauth_state,
)
from .telemetry import setup_telemetry

settings = get_settings()
logger = logging.getLogger("changetrace.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    create_schema()
    if settings.environment != "production" and settings.auth_mode == "development":
        with SessionLocal() as session:
            org_id = "00000000-0000-0000-0000-000000000001"
            if session.get(Organization, org_id) is None:
                session.add(Organization(id=org_id, name="Development Organization"))
                session.commit()
            user_id = "00000000-0000-0000-0000-000000000001"
            if session.get(User, user_id) is None:
                session.add(User(id=user_id, organization_id=org_id, email="dev@changetrace.local", role="OWNER"))
                session.commit()
    yield


app = FastAPI(title="ChangeTrace API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.allowed_origins.split(",") if origin.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Request-ID", "X-User-ID", "X-Organization-ID", "X-Role"],
)
setup_telemetry(app)
_rate_limiter = get_rate_limiter()
_rate_windows = _rate_limiter._local_windows


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for value in settings.trusted_proxy_cidrs.split(","):
        try:
            networks.append(ipaddress.ip_network(value.strip(), strict=False))
        except ValueError:
            logger.error("Ignoring invalid trusted proxy CIDR: %s", value)
    return networks


def _client_rate_limit_key(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    trusted_networks = _trusted_proxy_networks()
    if not any(peer_ip in network for network in trusted_networks):
        return peer

    forwarded = request.headers.get("x-forwarded-for", "")
    chain = [value.strip() for value in forwarded.split(",") if value.strip()] + [peer]
    for value in reversed(chain):
        try:
            candidate = ipaddress.ip_address(value)
        except ValueError:
            continue
        if any(candidate in network for network in trusted_networks):
            continue
        return str(candidate)
    return peer


@app.middleware("http")
async def secure_and_trace(request: Request, call_next):
    request_id = request.headers.get("x-request-id", str(uuid.uuid4()))
    started = time.perf_counter()
    client_key = _client_rate_limit_key(request)

    if not _rate_limiter.is_allowed(client_key, limit=settings.rate_limit_per_minute):
        response = JSONResponse(status_code=429, content={"detail": "Rate limit exceeded"})
        _set_security_headers(response, request_id)
        return response

    if request.url.path in {"/api/v1/auth/dev/login", "/api/v1/auth/github/login", "/api/v1/auth/github/callback"}:
        if not _rate_limiter.is_allowed(f"auth:{client_key}", limit=settings.auth_rate_limit_per_minute):
            response = JSONResponse(status_code=429, content={"detail": "Authentication rate limit exceeded"})
            _set_security_headers(response, request_id)
            return response

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > settings.max_request_body_bytes:
                response = JSONResponse(status_code=413, content={"detail": "Request body too large"})
                _set_security_headers(response, request_id)
                return response
        except ValueError:
            response = JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
            _set_security_headers(response, request_id)
            return response
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > settings.max_request_body_bytes:
            response = JSONResponse(status_code=413, content={"detail": "Request body too large"})
            _set_security_headers(response, request_id)
            return response
        body.extend(chunk)
    # BaseHTTPMiddleware replays this cached body to FastAPI after middleware processing.
    cast(Any, request)._body = bytes(body)

    try:
        response = await call_next(request)
    except Exception:
        logger.exception("request_failed", extra={"request_id": request_id, "path": request.url.path})
        response = JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": request_id},
        )
        _set_security_headers(response, request_id)
        return response
    _set_security_headers(response, request_id)
    logger.info(
        "request_complete",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        },
    )
    return response


def _set_security_headers(response, request_id: str) -> None:
    response.headers["x-request-id"] = request_id
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["x-frame-options"] = "DENY"
    response.headers["referrer-policy"] = "no-referrer"
    response.headers["content-security-policy"] = "default-src 'self'"
    response.headers["permissions-policy"] = "camera=(), microphone=(), geolocation=()"
    if settings.environment == "production" or settings.session_cookie_secure:
        response.headers["strict-transport-security"] = "max-age=31536000; includeSubDomains"


@app.get("/health")
def health():
    return {"status": "ok", "version": app.version}


@app.get("/ready")
def readiness(session: Session = Depends(get_session)):
    try:
        session.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ready", "database": "ok"}


@app.get("/api/v1/auth/dev/login")
def dev_login():
    """Issue a development session cookie when running in non-production development mode."""
    if settings.environment == "production" or settings.auth_mode != "development":
        raise HTTPException(404, "Not found")
    with SessionLocal() as session:
        user_id = "00000000-0000-0000-0000-000000000001"
        org_id = "00000000-0000-0000-0000-000000000001"
        user = session.get(User, user_id)
        if user is None:
            user = User(
                id=user_id,
                organization_id=org_id,
                email="dev@changetrace.local",
                role="OWNER",
            )
            session.add(user)
            session.commit()
        token, _ = create_session(user_id)
    response = RedirectResponse(settings.web_url, status_code=302)
    response.set_cookie(
        "changetrace_session",
        token,
        max_age=settings.session_ttl_seconds,
        path="/",
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
    )
    return response


@app.get("/api/v1/auth/github/login")
def github_login(request: Request):
    cb_url = httpx.URL(settings.github_callback_url)
    req_host = (request.headers.get("host") or "").split(":")[0].lower()
    cb_host = (cb_url.host or "").lower()
    if req_host in {"127.0.0.1", "localhost"} and cb_host in {"127.0.0.1", "localhost"} and req_host != cb_host:
        netloc = cb_url.netloc.decode("ascii") if isinstance(cb_url.netloc, bytes) else str(cb_url.netloc)
        return RedirectResponse(f"{cb_url.scheme}://{netloc}/api/v1/auth/github/login", status_code=302)
    if not settings.github_client_id or not settings.github_client_secret:
        if settings.auth_mode == "development":
            with SessionLocal() as session:
                user_id = "00000000-0000-0000-0000-000000000001"
                org_id = "00000000-0000-0000-0000-000000000001"
                user = session.get(User, user_id)
                if user is None:
                    user = User(
                        id=user_id,
                        organization_id=org_id,
                        email="dev@changetrace.local",
                        role="OWNER",
                    )
                    session.add(user)
                    session.commit()
                token, _ = create_session(user_id)
            response = RedirectResponse(settings.web_url, status_code=302)
            response.set_cookie(
                "changetrace_session",
                token,
                max_age=settings.session_ttl_seconds,
                path="/",
                httponly=True,
                secure=settings.session_cookie_secure,
                samesite="lax",
            )
            return response
        raise HTTPException(503, "GitHub OAuth is not configured")
    state = oauth_state()
    gh_web = settings.github_web_base_url.rstrip("/")
    url = httpx.URL(
        f"{gh_web}/login/oauth/authorize",
        params={
            "client_id": settings.github_client_id,
            "redirect_uri": settings.github_callback_url,
            "scope": "read:user user:email",
            "state": state,
        },
    )
    response = RedirectResponse(str(url), status_code=302)
    response.set_cookie(
        "github_oauth_state", state, max_age=600, httponly=True, secure=settings.session_cookie_secure, samesite="lax"
    )
    return response


@app.get("/api/v1/auth/github/callback")
def github_callback(code: str, state: str, request: Request):
    cookie_state = request.cookies.get("github_oauth_state")
    if not cookie_state or not hmac.compare_digest(cookie_state, state):
        raise HTTPException(400, "OAuth state mismatch")
    validate_oauth_state(state)
    gh_web = settings.github_web_base_url.rstrip("/")
    gh_api = settings.github_api_base_url.rstrip("/")
    with httpx.Client(timeout=10, verify=settings.github_app_verify_ssl) as client:
        token_response = client.post(
            f"{gh_web}/login/oauth/access_token",
            json={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": code,
                "redirect_uri": settings.github_callback_url,
            },
            headers={"Accept": "application/json"},
        )
        token_response.raise_for_status()
        token_data = token_response.json()
        access_token = token_data.get("access_token")
        if not access_token:
            logger.warning(
                "GitHub OAuth token exchange failed: error=%s description=%s",
                token_data.get("error"),
                token_data.get("error_description"),
            )
            raise HTTPException(401, "GitHub denied authentication")
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        profile_response = client.get(f"{gh_api}/user", headers=headers)
        profile_response.raise_for_status()
        profile = profile_response.json()
        email = profile.get("email")
        if not email:
            emails_response = client.get(f"{gh_api}/user/emails", headers=headers)
            emails_response.raise_for_status()
            emails = emails_response.json()
            email = next((item["email"] for item in emails if item.get("primary") and item.get("verified")), None)
        if not email:
            raise HTTPException(403, "A verified GitHub email is required")
    github_id = str(profile["id"])
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.github_user_id == github_id))
        if user is None:
            org = Organization(id=str(uuid.uuid4()), name=f"{profile.get('login', 'GitHub')} Organization")
            user = User(
                id=str(uuid.uuid4()), organization_id=org.id, github_user_id=github_id, email=email, role="OWNER"
            )
            session.add_all([org, user])
            session.commit()
        token, _ = create_session(user.id)
    response = RedirectResponse(settings.web_url, status_code=302)
    response.delete_cookie("github_oauth_state")
    response.set_cookie(
        "changetrace_session",
        token,
        max_age=settings.session_ttl_seconds,
        path="/",
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
    )
    return response


@app.get("/api/v1/auth/me")
def auth_me(
    request: Request,
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
):
    session_token = request.cookies.get("changetrace_session")
    if not session_token and settings.auth_mode == "development":
        has_explicit_user_header = any(k.lower() == "x-user-id" for k in request.headers.keys())
        if not has_explicit_user_header:
            raise HTTPException(401, "Authentication required")

    user = session.get(User, str(principal.user_id))
    return {
        "user_id": str(principal.user_id),
        "organization_id": str(principal.organization_id),
        "role": principal.role,
        "email": user.email if user else None,
    }


@app.post("/api/v1/auth/logout", status_code=204)
def logout(request: Request):
    revoke_session(request.cookies.get("changetrace_session"))
    response = Response(status_code=204)
    response.delete_cookie(
        "changetrace_session",
        path="/",
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
    )
    return response


def _tenant_get(session: Session, model, resource_id: str, principal: Principal):
    set_tenant_context(session, principal.organization_id)
    item = session.scalar(
        select(model).where(model.id == resource_id, model.organization_id == str(principal.organization_id))
    )
    if item is None:
        raise HTTPException(404, "Resource not found")
    return item


def _audit(
    session: Session,
    principal: Principal,
    action: str,
    resource_type: str,
    resource_id: str,
    metadata: dict | None = None,
):
    set_tenant_context(session, principal.organization_id)
    sanitized = sanitize_metadata(metadata or {})
    session.add(
        AuditLog(
            organization_id=str(principal.organization_id),
            actor_id=str(principal.user_id),
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata_json=sanitized,
        )
    )


@app.post("/api/v1/repositories", status_code=201)
def create_repository(
    payload: RepositoryCreate,
    session: Session = Depends(get_session),
    principal: Principal = Depends(current_principal),
):
    require_write(principal)
    if not payload.source_path and not payload.github_url:
        raise HTTPException(422, "source_path or github_url is required")
    raw_source = payload.source_path.strip() if payload.source_path else None
    github_url = payload.github_url.strip() if payload.github_url else None
    if raw_source and raw_source.startswith(("https://", "http://", "git@")):
        github_url = raw_source
        raw_source = None
    repository = Repository(
        id=str(uuid.uuid4()),
        organization_id=str(principal.organization_id),
        name=payload.name,
        source_path=raw_source,
        github_url=github_url,
        default_branch=payload.default_branch,
    )
    session.add(repository)
    _audit(session, principal, "repository.create", "repository", repository.id)
    session.commit()
    return _repository_view(repository)


def get_tenant_session(
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
) -> Session:
    """Bind PostgreSQL RLS tenant context for the current request's organization."""
    set_tenant_context(session, principal.organization_id)
    return session


@app.get("/api/v1/repositories")
def list_repositories(
    session: Session = Depends(get_tenant_session), principal: Principal = Depends(current_principal)
):
    items = session.scalars(
        select(Repository).where(Repository.organization_id == str(principal.organization_id))
    ).all()
    return [_repository_view(item) for item in items]


@app.get("/api/v1/repositories/{repository_id}")
def get_repository(
    repository_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    return _repository_view(_tenant_get(session, Repository, str(repository_id), principal))


@app.post("/api/v1/repositories/{repository_id}/sync", status_code=202)
def sync_repository(
    repository_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    require_write(principal)
    repo = _tenant_get(session, Repository, str(repository_id), principal)
    from services.repository_analysis import SnapshotService

    is_remote_source = bool(repo.source_path and repo.source_path.startswith(("https://", "http://", "git@")))
    try:
        if repo.source_path and not is_remote_source:
            safe_path = _safe_local_path(repo.source_path)
            snapshot = SnapshotService().from_local(safe_path)
        elif repo.github_url or is_remote_source:
            url = repo.github_url or repo.source_path
            snapshot = SnapshotService().clone_github(url, workspace_root=_snapshot_storage_root())
            repo.source_path = str(snapshot.path)
        else:
            raise HTTPException(422, "Repository has no source")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except SandboxViolationError as exc:
        raise HTTPException(413, "Repository exceeds configured snapshot limits") from exc
    existing_snap = session.get(RepositorySnapshot, snapshot.id)
    final_snapshot_id = snapshot.id
    if existing_snap is None:
        session.add(
            RepositorySnapshot(
                id=snapshot.id,
                repository_id=repo.id,
                commit_sha=snapshot.commit_sha,
                version="0.1.0",
                status="VALID",
            )
        )
    elif existing_snap.repository_id != repo.id:
        scoped_id = f"snap-{repo.id[:8]}-{snapshot.id[5:]}"
        final_snapshot_id = scoped_id
        if session.get(RepositorySnapshot, scoped_id) is None:
            session.add(
                RepositorySnapshot(
                    id=scoped_id,
                    repository_id=repo.id,
                    commit_sha=snapshot.commit_sha,
                    version="0.1.0",
                    status="VALID",
                )
            )
    _audit(session, principal, "repository.sync", "repository", repo.id)
    session.commit()
    return {"snapshot_id": final_snapshot_id, "commit_sha": snapshot.commit_sha, "status": "INDEXABLE"}


@app.delete("/api/v1/repositories/{repository_id}", status_code=200)
def delete_repository(
    repository_id: uuid.UUID,
    session: Session = Depends(get_session),
    principal: Principal = Depends(current_principal),
):
    require_admin(principal)
    repo = _tenant_get(session, Repository, str(repository_id), principal)
    retention = RetentionService(storage_root=_snapshot_storage_root())
    counts = retention.purge_repository(session, repo.id)
    _audit(session, principal, "repository.delete", "repository", str(repository_id), {"purged_counts": counts})
    return {"status": "DELETED", "purged": counts}


@app.post("/api/v1/retention/prune-sessions", status_code=200)
def prune_sessions(
    session: Session = Depends(get_session),
    principal: Principal = Depends(current_principal),
):
    require_admin(principal)
    retention = RetentionService()
    count = retention.prune_expired_sessions(session)
    _audit(session, principal, "retention.prune_sessions", "web_sessions", "all", {"pruned_count": count})
    return {"status": "SUCCESS", "pruned_sessions": count}


@app.post("/api/v1/changes", status_code=201)
def create_change(
    payload: ChangeCreate, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    require_write(principal)
    _tenant_get(session, Repository, str(payload.repository_id), principal)
    change = ChangeRequest(
        id=str(uuid.uuid4()),
        organization_id=str(principal.organization_id),
        repository_id=str(payload.repository_id),
        description=payload.description,
        proposed_diff=payload.proposed_diff,
        base_ref=payload.base_ref,
        target_ref=payload.target_ref,
    )
    session.add(change)
    _audit(session, principal, "change.create", "change_request", change.id)
    session.commit()
    return _change_view(change)


@app.get("/api/v1/changes")
def list_changes(
    session: Session = Depends(get_tenant_session), principal: Principal = Depends(current_principal)
):
    items = session.scalars(
        select(ChangeRequest).where(ChangeRequest.organization_id == str(principal.organization_id))
    ).all()
    return [_change_view(item) for item in items]


@app.get("/api/v1/changes/{change_id}")
def get_change(
    change_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    return _change_view(_tenant_get(session, ChangeRequest, str(change_id), principal))


@app.post("/api/v1/changes/{change_id}/analyze", response_model=JobView, status_code=202)
def analyze_change(
    change_id: uuid.UUID,
    background: BackgroundTasks,
    session: Session = Depends(get_session),
    principal: Principal = Depends(current_principal),
):
    require_write(principal)
    change = _tenant_get(session, ChangeRequest, str(change_id), principal)
    job = AnalysisJob(
        id=str(uuid.uuid4()),
        organization_id=str(principal.organization_id),
        change_request_id=change.id,
        status=AnalysisStatus.QUEUED.value,
        progress="0",
    )
    session.add(job)
    _audit(session, principal, "analysis.queue", "analysis_job", job.id)
    session.commit()
    org_id = str(principal.organization_id)
    if settings.queue_mode == "redis":
        try:
            from redis import Redis
            from rq import Queue, Retry

            queue = Queue("changetrace", connection=Redis.from_url(settings.redis_url))
            queue.enqueue(_run_analysis_job, job.id, org_id, retry=Retry(max=2, interval=[10, 30]))
        except Exception as exc:
            logger.warning("Redis queue unavailable (%s); falling back to inline background execution", exc)
            background.add_task(_run_analysis_job, job.id, org_id)
    else:
        # Inline background execution keeps contributor setup credential-free.
        background.add_task(_run_analysis_job, job.id, org_id)
    return _job_view(job)


def _run_analysis_job(job_id: str, organization_id: str | None = None) -> None:
    with SessionLocal() as session:
        if organization_id:
            set_tenant_context(session, organization_id)
        job = session.get(AnalysisJob, job_id)
        if not job:
            return
        set_tenant_context(session, job.organization_id)
        try:
            job.status, job.progress = AnalysisStatus.INGESTING.value, "10"
            session.commit()
            change = session.get(ChangeRequest, job.change_request_id)
            repository = session.get(Repository, change.repository_id) if change else None
            if not change or not repository:
                raise ValueError("Analysis repository was not found")
            if not repository.source_path and repository.github_url:
                from services.repository_analysis import SnapshotService

                cloned = SnapshotService().clone_github(repository.github_url, workspace_root=_snapshot_storage_root())
                repository.source_path = str(cloned.path)
                session.commit()
            if not repository.source_path:
                raise ValueError("Analysis requires an accessible repository snapshot")
            try:
                repo_path = _safe_local_path(repository.source_path)
            except ValueError as exc:
                job.status = AnalysisStatus.FAILED.value
                job.error = str(exc)
                session.commit()
                return
            job.status, job.progress = AnalysisStatus.PARSING.value, "25"
            session.commit()
            result = AnalysisPipeline().run(
                repo_path,
                change.description,
                proposed_diff=change.proposed_diff,
                base_ref=change.base_ref,
                target_ref=change.target_ref,
                repository_id=repository.id,
            )
            job.status, job.progress = AnalysisStatus.VERIFICATION.value, "90"
            session.commit()
            existing_snap = session.get(RepositorySnapshot, result.snapshot_id)
            final_snap_id = result.snapshot_id
            if existing_snap is None:
                session.add(
                    RepositorySnapshot(
                        id=result.snapshot_id,
                        repository_id=repository.id,
                        commit_sha=result.commit_sha,
                        version=result.analyzer_version,
                        status="VALID",
                    )
                )
            elif existing_snap.repository_id != repository.id:
                scoped_id = f"snap-{repository.id[:8]}-{result.snapshot_id[5:]}"
                final_snap_id = scoped_id
                if session.get(RepositorySnapshot, scoped_id) is None:
                    session.add(
                        RepositorySnapshot(
                            id=scoped_id,
                            repository_id=repository.id,
                            commit_sha=result.commit_sha,
                            version=result.analyzer_version,
                            status="VALID",
                        )
                    )
            run = AnalysisRun(
                id=str(result.analysis_id),
                organization_id=job.organization_id,
                change_request_id=change.id,
                snapshot_id=final_snap_id,
                commit_sha=result.commit_sha,
                analyzer_version=result.analyzer_version,
                model_version=result.model_version,
                result=result.model_dump(mode="json"),
            )
            session.add(run)
            for evidence in result.evidence:
                scoped_ev_id = f"{final_snap_id}:{evidence.id}"
                existing_unscoped = session.get(EvidenceRecord, evidence.id)
                if existing_unscoped is None:
                    target_id = evidence.id
                elif existing_unscoped.repository_snapshot_id == final_snap_id:
                    continue
                elif session.get(EvidenceRecord, scoped_ev_id) is not None:
                    continue
                else:
                    target_id = scoped_ev_id

                session.add(
                    EvidenceRecord(
                        id=target_id,
                        repository_snapshot_id=final_snap_id,
                        type=evidence.type.value,
                        file=evidence.location.file,
                        line_start=str(evidence.location.line_start),
                        line_end=str(evidence.location.line_end),
                        content_hash=evidence.content_hash,
                        payload=evidence.model_dump(mode="json"),
                    )
                )
            job.analysis_id, job.status, job.progress = run.id, AnalysisStatus.COMPLETED.value, "100"
            change.status = "ANALYZED"
            session.commit()

            # Connect analysis results to GitHub Checks & PR comments if triggered via GitHub PR
            gh_meta = getattr(change, "github_metadata", None) or {}
            if gh_meta.get("repo_full_name") and gh_meta.get("head_sha"):
                try:
                    from services.github.app import GitHubAppService
                    from services.github.checks import GitHubChecksService

                    app_svc = GitHubAppService()
                    token = None
                    if gh_meta.get("installation_id"):
                        try:
                            token = app_svc.get_installation_token(gh_meta["installation_id"])
                        except Exception as token_exc:
                            logger.debug("Could not obtain GitHub installation token: %s", token_exc)

                    checks_svc = GitHubChecksService(token=token)
                    checks_svc.create_or_update_check_run(
                        repo_full_name=gh_meta["repo_full_name"],
                        head_sha=gh_meta["head_sha"],
                        result=result,
                        token=token,
                    )
                    if gh_meta.get("pr_number"):
                        checks_svc.post_pr_comment(
                            repo_full_name=gh_meta["repo_full_name"],
                            pr_number=gh_meta["pr_number"],
                            result=result,
                            token=token,
                        )
                except Exception as gh_exc:
                    logger.warning("Failed to publish GitHub checks/comment: %s", gh_exc)
        except Exception:
            session.rollback()
            job = session.get(AnalysisJob, job_id)
            if job:
                job.status, job.error = (
                    AnalysisStatus.FAILED.value,
                    "Analysis failed; consult server logs with the job ID",
                )
                session.commit()
            logger.exception("analysis_failed", extra={"job_id": job_id})


@app.get("/api/v1/analyses/{analysis_id}")
def get_analysis(
    analysis_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    run = _tenant_get(session, AnalysisRun, str(analysis_id), principal)
    return run.result


@app.get("/api/v1/analyses/{analysis_id}/status")
def analysis_status(
    analysis_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    run = _tenant_get(session, AnalysisRun, str(analysis_id), principal)
    return {"analysis_id": run.id, "status": "COMPLETED", "progress": 100}


@app.get("/api/v1/jobs/{job_id}", response_model=JobView)
def job_status(
    job_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    return _job_view(_tenant_get(session, AnalysisJob, str(job_id), principal))


@app.websocket("/api/v1/jobs/{job_id}/events")
async def job_events(websocket: WebSocket, job_id: str):
    from .security import authenticate_websocket

    try:
        principal = authenticate_websocket(websocket)
        organization_id = principal.organization_id
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    for _ in range(120):
        with SessionLocal() as session:
            set_tenant_context(session, organization_id)
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.organization_id == str(organization_id),
                )
            )
            if not job:
                await websocket.send_json({"error": "not found"})
                break
            await websocket.send_json(_job_view(job).model_dump(mode="json"))
            if job.status in {AnalysisStatus.COMPLETED.value, AnalysisStatus.FAILED.value}:
                break
        await asyncio.sleep(1)
    await websocket.close()


@app.post("/api/v1/github/webhooks", status_code=200)
async def github_webhook(request: Request):
    body_bytes = await request.body()
    signature_header = request.headers.get("x-hub-signature-256")
    delivery_id = request.headers.get("x-github-delivery")
    event_type = request.headers.get("x-github-event", "ping")

    from services.github.webhooks import verify_signature

    if settings.environment == "production" and not settings.github_webhook_secret:
        logger.error("GitHub webhook secret is unconfigured in production environment")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GitHub webhook secret must be configured in production",
        )

    if settings.github_webhook_secret:
        if not signature_header or not verify_signature(body_bytes, signature_header, settings.github_webhook_secret):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing webhook signature (x-hub-signature-256)",
            )
    elif settings.environment == "production":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook signature verification required",
        )
    else:
        logger.warning(
            "GitHub webhook received without signature verification in %s mode",
            settings.environment,
        )

    if not delivery_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required X-GitHub-Delivery header",
        )

    import json

    try:
        payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    from services.github.webhooks import GitHubWebhookHandler

    handler = GitHubWebhookHandler()
    return handler.process(event_type, payload, delivery_id=delivery_id)


def _result_for_change(change_id: str, session: Session, principal: Principal) -> AnalysisResult:
    _tenant_get(session, ChangeRequest, change_id, principal)
    run = session.scalar(
        select(AnalysisRun)
        .where(
            AnalysisRun.change_request_id == change_id, AnalysisRun.organization_id == str(principal.organization_id)
        )
        .order_by(AnalysisRun.created_at.desc())
    )
    if not run:
        raise HTTPException(404, "No completed analysis for this change")
    return AnalysisResult.model_validate(run.result)


@app.get("/api/v1/changes/{change_id}/impact")
def impact(
    change_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    result = _result_for_change(str(change_id), session, principal)
    return {
        "summary": result.impact_summary,
        "components": result.components,
        "edges": result.graph_edges,
        "business_rules": result.business_rules,
    }


@app.get("/api/v1/changes/{change_id}/risks")
def risks(
    change_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    return _result_for_change(str(change_id), session, principal).risks


@app.get("/api/v1/risks/{risk_id}")
def risk(
    risk_id: str, session: Session = Depends(get_tenant_session), principal: Principal = Depends(current_principal)
):
    runs = session.scalars(
        select(AnalysisRun)
        .where(AnalysisRun.organization_id == str(principal.organization_id))
        .order_by(AnalysisRun.created_at.desc())
        .limit(20)
    ).all()
    for run in runs:
        for item in run.result.get("risks", []):
            if item.get("risk_id") == risk_id:
                return item
    raise HTTPException(404, "Risk not found")


@app.get("/api/v1/evidence/{evidence_id}")
def evidence(
    evidence_id: str, session: Session = Depends(get_tenant_session), principal: Principal = Depends(current_principal)
):
    # Resolve through indexed tenant-owned repository snapshots to prevent O(N*M) memory exhaustion
    record = session.scalar(
        select(EvidenceRecord)
        .join(RepositorySnapshot, EvidenceRecord.repository_snapshot_id == RepositorySnapshot.id)
        .join(Repository, RepositorySnapshot.repository_id == Repository.id)
        .where(
            (EvidenceRecord.id == evidence_id) | (EvidenceRecord.id.endswith(f":{evidence_id}")),
            Repository.organization_id == str(principal.organization_id),
        )
    )
    if record is not None:
        return record.payload

    # Bounded fallback for transient in-memory runs
    runs = session.scalars(
        select(AnalysisRun)
        .where(AnalysisRun.organization_id == str(principal.organization_id))
        .order_by(AnalysisRun.created_at.desc())
        .limit(20)
    ).all()
    for run in runs:
        for item in run.result.get("evidence", []):
            if item.get("id") == evidence_id:
                return item
    raise HTTPException(404, "Evidence not found")


@app.get("/api/v1/changes/{change_id}/test-gaps")
def test_gaps(
    change_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    return _result_for_change(str(change_id), session, principal).test_gaps


@app.get("/api/v1/analyses/{analysis_id}/report")
def export_report(
    analysis_id: uuid.UUID,
    format: str = "json",
    session: Session = Depends(get_session),
    principal: Principal = Depends(current_principal),
):
    run = _tenant_get(session, AnalysisRun, str(analysis_id), principal)
    result = AnalysisResult.model_validate(run.result)
    if format == "json":
        return result.model_dump(mode="json")
    if format != "markdown":
        raise HTTPException(422, "format must be json or markdown")
    return {"format": "markdown", "content": ReportExporter.markdown(result)}


@app.post("/api/v1/analyses/{analysis_id}/findings/{finding_id}/feedback", status_code=201)
def create_finding_feedback(
    analysis_id: uuid.UUID,
    finding_id: str,
    payload: FindingFeedbackCreate,
    session: Session = Depends(get_session),
    principal: Principal = Depends(current_principal),
):
    require_write(principal)
    run = _tenant_get(session, AnalysisRun, str(analysis_id), principal)
    finding_ids = {item["risk_id"] for item in run.result.get("risks", [])}
    finding_ids.update(item["scenario_id"] for item in run.result.get("test_gaps", []))
    if finding_id not in finding_ids:
        raise HTTPException(404, "Finding not found")
    upper_decision = payload.decision.upper()
    normalized_decision = "ACCEPTED" if upper_decision in {"CONFIRM", "ACCEPTED"} else upper_decision
    existing_feedback = session.scalar(
        select(FindingFeedback).where(
            FindingFeedback.analysis_id == run.id,
            FindingFeedback.finding_id == finding_id,
            FindingFeedback.user_id == str(principal.user_id),
        )
    )
    if existing_feedback:
        existing_feedback.decision = normalized_decision
        existing_feedback.reason = payload.reason
        session.commit()
        return {
            "id": existing_feedback.id,
            "decision": existing_feedback.decision,
            "created_at": existing_feedback.created_at,
        }

    feedback = FindingFeedback(
        organization_id=str(principal.organization_id),
        analysis_id=run.id,
        finding_id=finding_id,
        user_id=str(principal.user_id),
        decision=normalized_decision,
        reason=payload.reason,
        analyzer_version=run.analyzer_version,
    )
    session.add(feedback)
    _audit(session, principal, "finding.feedback", "finding", finding_id)
    session.commit()
    return {"id": feedback.id, "decision": feedback.decision, "created_at": feedback.created_at}


def _finding_kind(finding_id: str) -> str:
    fid = finding_id.lower()
    return "TEST_GAP" if "gap" in fid or "scenario" in fid else "RISK"


def _feedback_records_and_profile(session: Session, principal: Principal):
    feedbacks = session.scalars(
        select(FindingFeedback).where(FindingFeedback.organization_id == str(principal.organization_id))
    ).all()
    records = [
        {
            "finding_id": f.finding_id,
            "decision": f.decision,
            "reason": f.reason,
            "analyzer_version": f.analyzer_version,
            "finding_kind": _finding_kind(f.finding_id),
        }
        for f in feedbacks
    ]
    return feedbacks, FeedbackCalibrationEngine().calibrate(records)


@app.get("/api/v1/feedback/metrics")
def get_feedback_metrics(
    session: Session = Depends(get_tenant_session),
    principal: Principal = Depends(current_principal),
):
    feedbacks, profile = _feedback_records_and_profile(session, principal)

    by_version: dict[str, dict[str, int]] = {}
    for f in feedbacks:
        entry = by_version.setdefault(f.analyzer_version or "unknown", {"total": 0, "accepted": 0})
        entry["total"] += 1
        entry["accepted"] += f.decision in {"ACCEPTED", "CONFIRM"}

    precision_by_version = {
        ver: {
            "total": d["total"],
            "accepted": d["accepted"],
            "precision": round(d["accepted"] / d["total"], 4) if d["total"] > 0 else 1.0,
        }
        for ver, d in by_version.items()
    }

    precision_by_kind = {
        cat: {
            "precision": cal.precision,
            "total": cal.sample_count,
            "accepted": cal.accepted_count,
            "multiplier": cal.confidence_multiplier,
            "penalty": cal.threshold_penalty,
        }
        for cat, cal in profile.categories.items()
    }

    return {
        "total_feedback_count": len(feedbacks),
        "accepted_count": sum(1 for f in feedbacks if f.decision in {"ACCEPTED", "CONFIRM"}),
        "rejected_count": sum(1 for f in feedbacks if f.decision == "REJECTED"),
        "overall_precision": profile.overall_precision,
        "precision_by_kind": precision_by_kind,
        "precision_by_version": precision_by_version,
        "calibrations_active": len([c for c in profile.categories.values() if c.confidence_multiplier < 1.0]),
    }


@app.get("/api/v1/feedback/summary")
def get_feedback_summary(
    session: Session = Depends(get_tenant_session),
    principal: Principal = Depends(current_principal),
):
    _, profile = _feedback_records_and_profile(session, principal)
    return {
        "rejection_reasons": profile.rejection_reasons,
        "calibrated_penalties": {cat: cal.threshold_penalty for cat, cal in profile.categories.items()},
        "calibrated_multipliers": {cat: cal.confidence_multiplier for cat, cal in profile.categories.items()},
        "rules": {cat: cal.rule_explanation for cat, cal in profile.categories.items()},
    }


@app.get("/api/v1/changes/{change_id}/plan")
def plan(
    change_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(current_principal)
):
    return {"steps": _result_for_change(str(change_id), session, principal).change_plan}


def _snapshot_storage_root(*, create: bool = True) -> Path:
    root = Path(settings.snapshot_storage_root).expanduser().resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_local_path(source_path: str) -> Path:
    normalized = source_path.strip().replace("\\", "/")
    workspace_root = Path(settings.local_repository_root).expanduser().resolve()
    # Check if this refers to the demo repository mounted in container (/workspace/demo)
    if (workspace_root / "demo").exists():
        if (
            normalized in {
                "tests/evaluation/demo_repository",
                "./tests/evaluation/demo_repository",
                "demo",
                "/workspace/demo",
                "/demo",
            }
            or normalized.endswith("tests/evaluation/demo_repository")
            or normalized.endswith("/demo_repository")
        ):
            return (workspace_root / "demo").resolve()

    # If it is a relative path or subfolder within workspace_root
    for c in (workspace_root / source_path, workspace_root / "backend" / source_path):
        candidate = c.resolve()
        if candidate.exists() and (candidate == workspace_root or workspace_root in candidate.parents):
            return candidate

    path = Path(source_path).expanduser().resolve()
    allowed_roots = (
        workspace_root,
        _snapshot_storage_root(create=False),
    )
    if any(path == root or root in path.parents for root in allowed_roots) and path.exists():
        return path

    if settings.environment != "production":
        api_dir = Path(__file__).resolve()
        for repo_root in (api_dir.parent.parent.parent.parent, api_dir.parent.parent.parent.parent.parent):
            for candidate_root in (repo_root, repo_root / "backend"):
                repo_candidate = (candidate_root / source_path).resolve()
                sensitive_parts = {".env", ".git", "credentials", "secrets"}
                if any(part in sensitive_parts or part.startswith(".env") for part in repo_candidate.parts):
                    raise ValueError("Access to server configuration files is restricted")
                in_root = repo_candidate == candidate_root or candidate_root in repo_candidate.parents
                if repo_candidate.exists() and in_root:
                    return repo_candidate
    raise ValueError("Repository path is outside configured repository roots")


@app.get("/api/v1/github/app/manifest")
def get_github_app_manifest(principal: Principal = Depends(current_principal)):
    """Return a GitHub App Manifest for self-hosted / GitHub Enterprise Server registration."""
    settings = get_settings()
    web_base = settings.web_url.rstrip("/")
    gh_web = settings.github_web_base_url.rstrip("/")
    return {
        "name": "ChangeTrace",
        "url": web_base,
        "hook_attributes": {"url": f"{web_base}/api/v1/github/webhooks", "active": True},
        "redirect_url": f"{web_base}/github/setup",
        "callback_urls": [settings.github_callback_url],
        "setup_url": f"{web_base}/github/install",
        "public": False,
        "default_permissions": {
            "checks": "write",
            "contents": "read",
            "metadata": "read",
            "pull_requests": "write",
        },
        "default_events": ["pull_request", "push", "installation"],
        "registration_url": f"{gh_web}/settings/apps/new",
    }


def _repository_view(item: Repository) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "github_url": item.github_url,
        "source_path": item.source_path,
        "default_branch": item.default_branch,
        "created_at": item.created_at,
    }


def _change_view(item: ChangeRequest) -> dict:
    return {
        "id": item.id,
        "repository_id": item.repository_id,
        "description": item.description,
        "has_proposed_diff": bool(item.proposed_diff),
        "base_ref": item.base_ref,
        "target_ref": item.target_ref,
        "status": item.status,
        "created_at": item.created_at,
    }


def _job_view(job: AnalysisJob) -> JobView:
    return JobView(
        id=uuid.UUID(job.id),
        status=AnalysisStatus(job.status),
        progress=int(job.progress),
        analysis_id=uuid.UUID(job.analysis_id) if job.analysis_id else None,
        error=job.error,
    )
