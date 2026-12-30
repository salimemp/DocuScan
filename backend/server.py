"""DocScan Pro FastAPI entrypoint.

After the 2026-06-26 refactor, this module is just the application shell:
  • DB connection (delegated to `db.py`)
  • Resend API key
  • FastAPI app + CORS + RateLimit middleware
  • Health probes at root + `/api/health`
  • Per-domain routers (`routers/system`, `routers/scan`,
    `routers/ai`, `routers/documents`)
  • Third-party routers (`auth`, `subscriptions`, `document_security`)
  • Database-index creation on startup

Endpoint bodies live in:
  • backend/routers/system.py        — health, rate-limit, turnstile, beta,
                                       stats, feedback, account deletion,
                                       cloud
  • backend/routers/scan.py          — Gemini OCR, batch scan, image
                                       processing helpers
  • backend/routers/ai.py            — math solver, business cards,
                                       categorization, contacts
  • backend/routers/documents.py     — document CRUD, comments, signatures,
                                       password, share, export, search
  • backend/auth.py                  — auth + 2FA + passkeys + JWT
  • backend/subscriptions.py         — Stripe checkout + webhook
  • backend/document_security.py     — AES-256-GCM secure enclave

The export generators (PDF / DOCX / XLSX / etc.) live in `backend/exports.py`.
Models live in `backend/models.py`. Helpers / image-processing / email
templates live in `backend/helpers.py`. Storage abstraction in
`backend/storage.py`. Rate limiting + Turnstile in `backend/rate_limit.py`.
"""
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Depends
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware

from db import db
from rate_limit import RATE_LIMITS, rate_limiter
from routers import system_router, scan_router, ai_router, documents_router

# Third-party routers (auth, billing, security)
from auth import auth_router
from document_security import security_router
from subscriptions import subscription_router
from ownership import owner_scope
from privacy import privacy_router, deletion_worker
from external_images import retry_image_cleanup

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

# App URL — used for email action links (deep links to documents/signing)
APP_URL = __import__("os").environ.get("APP_URL", "https://docscanpro.app").rstrip("/")

# Initialize Resend (api key is read at send time by `helpers.send_email`)
import resend
resend.api_key = __import__("os").environ.get("RESEND_API_KEY", "")

app = FastAPI()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


# ── Middleware ──────────────────────────────────────────────────────────────

class RateLimitMiddleware(BaseHTTPMiddleware):
    """Per-IP rate limiting, dispatched by URL path prefix.

    Categories:
      • /auth/   → "auth"   (10/min)
      • /scan, /process, /ai- → "ai"  (30/min)
      • /upload  → "upload" (20/min)
      • /search  → "search" (60/min)
      • everything else → "api"  (100/min)
    """
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if "/auth/" in path:
            endpoint_type = "auth"
        elif "/scan" in path or "/process" in path or "/ai-" in path:
            endpoint_type = "ai"
        elif "/upload" in path:
            endpoint_type = "upload"
        elif "/search" in path:
            endpoint_type = "search"
        else:
            endpoint_type = "api"

        config = RATE_LIMITS.get(endpoint_type, RATE_LIMITS["api"])
        if path in {"/health", "/", "/api/health", "/api/healthz"}:
            return await call_next(request)
        try:
            allowed, info = await rate_limiter.check_shared(
                request,
                limit=config["limit"],
                window_seconds=config["window"],
                endpoint=endpoint_type,
            )
        except Exception:
            return JSONResponse(status_code=503, content={"detail": "Request protection is temporarily unavailable"})

        if not allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "Too many requests",
                    "detail": f"Rate limit exceeded. Try again in {info['reset']} seconds.",
                    "retry_after": info["reset"],
                },
                headers=rate_limiter.get_rate_limit_headers(info),
            )

        response = await call_next(request)
        for key, value in rate_limiter.get_rate_limit_headers(info).items():
            response.headers[key] = value
        return response


# Order matters: add_middleware adds to the front of the stack; the LAST
# added is the OUTERMOST. So:
#   • RateLimitMiddleware (last added = outermost = runs first)
#   • CORSMiddleware (first added = innermost = runs last on response)
app.add_middleware(CORSMiddleware,
                   allow_credentials=True,
                   allow_origins=[v.strip() for v in __import__("os").environ.get("ALLOWED_ORIGINS", APP_URL).split(",") if v.strip()],
                   allow_methods=["*"],
                   allow_headers=["*"])
app.add_middleware(RateLimitMiddleware)

@app.middleware("http")
async def request_safety(request: Request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"} and (request.cookies.get("access_token") or request.cookies.get("refresh_token")) and not request.headers.get("authorization"):
        if request.headers.get("origin") not in [v.strip() for v in __import__("os").environ.get("ALLOWED_ORIGINS", APP_URL).split(",")]:
            return JSONResponse(status_code=403, content={"detail": "Untrusted request origin"})
    if __import__('os').environ.get('MAINTENANCE_MODE') == 'true' and request.url.path not in {'/health', '/api/healthz'}:
        return JSONResponse(status_code=503, content={"detail": "Maintenance in progress"})
    if request.url.path.startswith('/api/subscriptions/') and request.method != 'GET' and not request.url.path.endswith('/webhook'):
        if __import__('os').environ.get('BILLING_ENABLED', 'false') != 'true':
            return JSONResponse(status_code=503, content={"detail": "Purchases are unavailable"})
    length = request.headers.get("content-length")
    if length and (not length.isdigit() or int(length) > 25 * 1024 * 1024):
        return JSONResponse(status_code=413, content={"detail": "Request exceeds 25 MB"})
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        # Bound chunked bodies too; do not trust Content-Length alone.
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > 25 * 1024 * 1024:
                return JSONResponse(status_code=413, content={"detail": "Request exceeds 25 MB"})
            chunks.append(chunk)
        request._body = b"".join(chunks)
    response = await call_next(request)
    if request.url.path.startswith('/api/auth/') and response.status_code == 200 and 'application/json' in response.headers.get('content-type', ''):
        import json
        body = b''.join([part async for part in response.body_iterator])
        replacement = Response(content=body, status_code=response.status_code)
        replacement.raw_headers = list(response.raw_headers)
        try:
            refresh = json.loads(body).get('refresh_token')
            if refresh:
                replacement.set_cookie('refresh_token', refresh, httponly=True, secure=True, samesite='none', path='/api/auth', max_age=28 * 86400)
        except (ValueError, AttributeError):
            pass
        return replacement
    return response


# ── Root health probes (intentionally NO DB calls) ──────────────────────────
# Load balancers / K8s probes hit these — must respond in <1ms and never
# block on the DB.

@app.get("/")
async def root_root():
    return {"status": "ok", "service": "DocScan Pro API", "health": "/health"}


@app.get("/health")
async def root_health_check():
    return {"status": "healthy"}


# ── Router registration ─────────────────────────────────────────────────────
# All per-domain routers expose a single `router` (APIRouter) and ship with
# their own tags. server.py just attaches them under the `/api` prefix.

app.include_router(system_router, prefix="/api")
app.include_router(privacy_router, prefix="/api")
app.include_router(scan_router, prefix="/api", dependencies=[Depends(owner_scope)])
app.include_router(ai_router, prefix="/api", dependencies=[Depends(owner_scope)])
app.include_router(documents_router, prefix="/api", dependencies=[Depends(owner_scope)])

# Third-party routers
app.include_router(auth_router, prefix="/api")
app.include_router(subscription_router, prefix="/api")
app.include_router(security_router, prefix="/api", dependencies=[Depends(owner_scope)])


# ── Database indexes (run as fire-and-forget background task) ──────────────

async def _create_database_indexes_task():
    """Create indexes for optimized query performance.

    Runs as a background task so it doesn't block app startup
    (important for cloud platforms with strict healthcheck timeouts).
    """
    try:
        await db.documents.create_index("id", unique=True)
        await db.documents.create_index([("created_at", -1)])
        await db.documents.create_index("document_type")
        await db.documents.create_index("tags")
        await db.documents.create_index([("title", "text")])
        await db.documents.create_index("is_locked")
        await db.documents.create_index([("document_type", 1), ("created_at", -1)])
        await db.documents.create_index([("tags", 1), ("created_at", -1)])
        await db.users.create_index("user_id", unique=True)
        await db.users.create_index("email", unique=True)
        await db.users.create_index([("created_at", -1)])
        await db.contacts.create_index("id", unique=True)
        await db.contacts.create_index([("created_at", -1)])
        await db.contacts.create_index([("contact_info.name", "text"), ("contact_info.company", "text")])
        await db.sessions.create_index("session_id", unique=True)
        await db.sessions.create_index("user_id")
        await db.sessions.create_index([("expires_at", 1)], expireAfterSeconds=0)
        await db.subscriptions.create_index("user_id")
        await db.subscriptions.create_index("stripe_subscription_id", sparse=True)
        await db.subscriptions.create_index("status")
        # Webhook idempotency — unique on event_id so concurrent retries from
        # Stripe can't double-process the same event (the handler also does
        # an in-memory check + catches DuplicateKeyError as belt-and-suspenders).
        await db.stripe_events.create_index("event_id", unique=True)
        logger.info("✅ Database indexes created successfully")
    except Exception as e:
        logger.error("Failed to create indexes: %s", e)


@app.on_event("startup")
async def _kickoff_index_creation():
    """Schedule index creation as a background task — doesn't block startup."""
    await db.deletion_jobs.create_index([("status", 1), ("lease_until", 1)])
    await db.deletion_jobs.create_index("completed_at", expireAfterSeconds=604800)
    await db.deletion_challenges.create_index("expires_at", expireAfterSeconds=0)
    await db.used_refresh_tokens.create_index("expires_at", expireAfterSeconds=0)
    await db.rate_limit_counters.create_index("expires_at", expireAfterSeconds=0)
    await db.daily_usage.create_index("expires_at", expireAfterSeconds=0)
    await db.stripe_events.create_index("event_id", unique=True)
    for name in ("documents", "contacts", "signatures"):
        await db[name].create_index([("owner_id", 1), ("created_at", -1)])
    await db.document_grants.create_index("expires_at", expireAfterSeconds=0)
    await db.image_cleanup_jobs.create_index("completed_at", expireAfterSeconds=604800)
    app.state.image_cleanup_worker = asyncio.create_task(retry_image_cleanup())
    app.state.deletion_worker = asyncio.create_task(deletion_worker())
    asyncio.create_task(_create_database_indexes_task())
    logger.info("⏳ Index creation scheduled in background; app is ready to serve traffic.")


# Rebuild Pydantic models so FastAPI can resolve all ForwardRef annotations.
# (The router annotation resolver in routers/__init__.py handles endpoint
# signatures — see that module for the matching fix.)
def _rebuild_models() -> None:
    import models
    from pydantic import BaseModel
    rebuilt = 0
    for name in dir(models):
        obj = getattr(models, name)
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel:
            try:
                obj.model_rebuild()
                rebuilt += 1
            except Exception as e:
                logger.warning("model_rebuild failed for %s: %s", name, e)
    logger.info("✓ %d Pydantic models rebuilt", rebuilt)


_rebuild_models()


@app.on_event("shutdown")
async def shutdown_db_client():
    app.state.image_cleanup_worker.cancel()
    app.state.deletion_worker.cancel()
    from db import client as db_client
    db_client.close()
