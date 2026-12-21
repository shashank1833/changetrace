# ChangeTrace Production Deployment Guide

This guide covers advanced production deployment, environment variables, GitHub App integration, and SSL setup.

---

## 1. Environment Configuration

Copy the example file and customize your production values:

```bash
cp .env.example .env.production
```

### Production Keys

| Key | Description | Example |
| :--- | :--- | :--- |
| `CHANGETRACE_ENVIRONMENT` | Set to `production` to enforce security checks | `production` |
| `CHANGETRACE_AUTH_MODE` | Authentication mode (`oauth` or `development`) | `oauth` |
| `CHANGETRACE_SESSION_SECRET` | Unique 64-character random hex key | Generated via `python -c "import secrets; print(secrets.token_hex(32))"` |
| `CHANGETRACE_SESSION_COOKIE_SECURE` | Force secure HTTPS cookie transmission | `true` |
| `CHANGETRACE_ALLOWED_ORIGINS` | Web frontend domain(s) allowed by CORS | `https://changetrace.yourdomain.com` |
| `CHANGETRACE_WEB_URL` | Public web frontend URL | `https://changetrace.yourdomain.com` |
| `CHANGETRACE_GITHUB_CLIENT_ID` | GitHub OAuth App Client ID | From GitHub Developer Settings |
| `CHANGETRACE_GITHUB_CLIENT_SECRET` | GitHub OAuth App Client Secret | From GitHub Developer Settings |
| `CHANGETRACE_GITHUB_CALLBACK_URL` | OAuth redirect callback endpoint | `https://changetrace.yourdomain.com/api/v1/auth/github/callback` |
| `POSTGRES_PASSWORD` | PostgreSQL password; use a 64-character hex value to avoid URL escaping issues | Generated via `python -c "import secrets; print(secrets.token_hex(32))"` |
| `CHANGETRACE_REDIS_PASSWORD` | Redis password; use a 64-character hex value to avoid URL escaping issues | Generated via `python -c "import secrets; print(secrets.token_hex(32))"` |
| `CHANGETRACE_TRUSTED_PROXY_CIDRS` | CIDRs of trusted proxies that may supply `X-Forwarded-For` | `172.30.77.10/32,10.0.0.0/24` |

---

## 2. Launching with Production Docker Compose

```bash
docker compose --env-file .env.production up -d --build
```

The production environment file must set `CHANGETRACE_ENVIRONMENT=production`, `CHANGETRACE_AUTH_MODE=oauth`, and `CHANGETRACE_SESSION_COOKIE_SECURE=true`, along with the secrets above. The Compose file passes these settings into both the API and worker; startup rejects local placeholder database, Redis, and session secrets. The default Compose network reserves `172.30.77.10` for the web proxy. If that subnet conflicts with your network, change `CHANGETRACE_DOCKER_SUBNET` and `CHANGETRACE_WEB_CONTAINER_IP` together, and set `CHANGETRACE_TRUSTED_PROXY_CIDRS` to include the web proxy address and any upstream proxy CIDRs.

---

## 3. Free Domain & SSL Options (No Domain Required)

- **Public VPS (AWS, DigitalOcean, Hetzner):** Use **`sslip.io`** (e.g., `https://<your-ip>.sslip.io`) with Let's Encrypt Certbot.
- **Local / Home Server:** Use **Cloudflare Tunnel** (`cloudflared tunnel --url http://localhost:8080`) for instant free HTTPS.
- **Local Testing:** GitHub OAuth officially supports `http://localhost:8080` without requiring any domain.

---

## 4. Backup and Recovery

### PostgreSQL Database Backup
Schedule regular logical backups of the `changetrace` database:

```bash
mkdir -p backups
docker compose --env-file .env.production exec -T postgres pg_dump -U changetrace -Fc changetrace > backups/changetrace-$(date +%Y%m%d-%H%M%S).dump
```

### Snapshot Storage Backup
Back up the `snapshot_data` Docker volume (`/var/lib/changetrace/snapshots`) alongside database backups so stored repository snapshots remain consistent with `repository_snapshots` records.

### Recovery / Restore
1. Stop API and worker containers to prevent writes during restore:
   ```bash
   docker compose --env-file .env.production stop api worker
   ```
2. Restore the PostgreSQL dump:
   ```bash
   docker compose --env-file .env.production exec -T postgres pg_restore -U changetrace -d changetrace --clean --if-exists < backups/changetrace-YYYYMMDD-HHMMSS.dump
   ```
3. Restart services and verify `/health` and `/ready`:
   ```bash
   docker compose --env-file .env.production up -d api worker
   curl -fsS http://localhost:8000/ready
   ```

---

## 5. Rollback Strategy

1. **Application Rollback:** Deployments should pin immutable container image tags (or git commit SHAs). To roll back a bad release, revert the image tag / git commit and redeploy:
   ```bash
   git checkout <previous-known-good-sha>
   docker compose --env-file .env.production up -d --build
   ```
2. **Database Migration Rollback:** SQL migrations in `backend/infrastructure/migrations/versions/` are forward-only (`001_`..`007_`). Before applying new migrations in production, take a `pg_dump` snapshot. If a schema change causes issues, restore the pre-migration dump or apply a forward-fix migration script.
3. **Post-Rollback Verification:** Confirm `GET /health`, `GET /ready`, and smoke-test an analysis run before routing production traffic back.
