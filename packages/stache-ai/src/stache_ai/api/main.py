"""FastAPI application entry point"""

import logging
import os
from importlib.metadata import entry_points
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from stache_ai.api.routes import (
    capture,
    client_config,
    documents,
    health,
    ingest,
    insights,
    models,
    namespaces,
    pending,
    query,
    trash,
    upload,
)
from stache_ai.config import settings

# Configure logging
logging.basicConfig(
    level=settings.log_level.upper(),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

logger = logging.getLogger(__name__)

# Create FastAPI app
app = FastAPI(
    title="Stache AI API",
    description="AI-powered knowledge base and RAG system",
    version="0.1.0"
)

# Identity middleware: extract the caller once per request (pluggable,
# fail-closed when a non-default extractor is configured) and expose it on
# request.state for routes and RequestContext.from_fastapi_request.
from fastapi.responses import JSONResponse as _JSONResponse

from stache_ai.identity import (
    AuthenticationError,
    ForbiddenError,
    LimitExceededError,
    build_extractor,
    get_authorizer,
)

_principal_extractor = build_extractor(settings)   # raises at import if misconfigured
_route_authorizer = get_authorizer()               # raises at import if misconfigured (fail-closed)
logger_boot = logging.getLogger(__name__)
logger_boot.info(f"Principal extractor: {type(_principal_extractor).__name__}")
logger_boot.info(f"Authorization provider: {type(_route_authorizer).__name__}")


@app.middleware("http")
async def _identity_middleware(request, call_next):
    try:
        principal = _principal_extractor.extract(request)
    except AuthenticationError as e:
        return _JSONResponse(status_code=401, content={"detail": str(e) or "Unauthorized"})
    request.state.principal = principal
    request.state.user_id = principal.user_id
    return await call_next(request)


@app.exception_handler(ForbiddenError)
async def _forbidden_handler(request, exc: ForbiddenError):
    # Authorizer denial (identity seam, S1) -> 403, same JSON shape as the 401.
    return _JSONResponse(status_code=403, content={"detail": str(exc) or "Forbidden"})


@app.exception_handler(LimitExceededError)
async def _limit_exceeded_handler(request, exc: LimitExceededError):
    # A configured rate/resource limit rejected the operation -> 429 with a
    # Retry-After header (the correct "try again later" semantics; SDKs and
    # proxies honor it). Mirrors the ForbiddenError -> 403 handler; OSS attaches
    # no meaning to which limit was hit and passes the detail through.
    return _JSONResponse(
        status_code=429,
        content={"detail": str(exc) or "Limit exceeded"},
        headers={"Retry-After": "60"},
    )


# CORS middleware - configure via environment for production
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:8000").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(health.router, tags=["health"])  # /health for local dev
app.include_router(health.router, prefix="/api", tags=["health"])  # /api/health for Lambda
app.include_router(client_config.router, prefix="/api", tags=["client-config"])
app.include_router(capture.router, prefix="/api", tags=["capture"])
app.include_router(ingest.router, prefix="/api", tags=["ingest"])
app.include_router(query.router, prefix="/api", tags=["query"])
app.include_router(upload.router, prefix="/api", tags=["upload"])
app.include_router(documents.router, prefix="/api", tags=["documents"])
app.include_router(pending.router, prefix="/api", tags=["pending"])
app.include_router(namespaces.router, prefix="/api", tags=["namespaces"])
app.include_router(models.router, prefix="/api", tags=["models"])
app.include_router(insights.router, prefix="/api", tags=["insights"])
app.include_router(trash.router, prefix="/api/trash", tags=["trash"])

# Discover and mount route plugins (e.g., enterprise concepts API)
for ep in entry_points(group="stache.routes"):
    try:
        router = ep.load()
        app.include_router(router, prefix="/api", tags=[ep.name])
        logger.info(f"Loaded route plugin: {ep.name}")
    except Exception as e:
        # FAIL-CLOSED: the plugin package is installed, so this is a broken
        # deployment — and a silently-dropped route plugin may be the layer
        # enforcing access control. Abort instead of serving without it.
        raise RuntimeError(f"Installed route plugin {ep.name} failed to load: {e}") from e

# Serve static frontend files
static_dir = Path("/app/static")
if static_dir.exists():
    # Mount static assets (JS, CSS, etc.)
    app.mount("/assets", StaticFiles(directory=str(static_dir / "assets")), name="assets")

    # Catch-all route for SPA - must be last
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """Serve the frontend SPA for all non-API routes"""
        # Don't interfere with API routes
        if full_path.startswith("api/") or full_path == "health":
            return {"error": "Not found"}, 404

        # Serve index.html for SPA routing
        return FileResponse(str(static_dir / "index.html"))


@app.on_event("startup")
async def startup_event():
    """Initialize services on startup"""
    logger.info("Starting Stache AI API...")
    logger.info(f"LLM Provider: {settings.llm_provider}")
    logger.info(f"Embedding Provider: {settings.embedding_provider}")
    logger.info(f"Vector DB: {settings.qdrant_url}")


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown"""
    logger.info("Shutting down Stache AI API...")
