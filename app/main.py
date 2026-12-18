from __future__ import annotations

import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import (
    accounts,
    admin,
    auth,
    catalog,
    drafts,
    me,
    media,
    publishing,
    sources,
    stories,
    x_discovery,
)
from app.config import settings
from app.core.errors import install_error_handlers
from app.core.logging import configure_logging, get_logger, request_id_var, trace_id_var

configure_logging(settings.log_level, settings.log_json)
log = get_logger("app.access")


def create_app() -> FastAPI:
    if settings.env in ("staging", "prod") and settings.secret_key.startswith("dev-"):
        raise RuntimeError("SECRET_KEY must be set for staging/prod")
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        description="Newsroom backend: authorised ingestion, evidence-backed claims, AI-assisted drafts, "
                    "branded graphics and approval-gated publishing to X, Instagram and Facebook.",
        openapi_url=f"{settings.api_prefix}/openapi.json",
        docs_url=f"{settings.api_prefix}/docs",
        redoc_url=None,
    )
    install_error_handlers(app)
    if settings.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=False,
                           allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
                           allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
                           expose_headers=["X-Request-ID"])

    @app.middleware("http")
    async def context(request: Request, call_next):
        rid = request.headers.get("x-request-id")
        rid = rid if rid and len(rid) <= 64 and rid.replace("-", "").replace("_", "").isalnum() \
            else "req_" + uuid.uuid4().hex[:12]
        t1, t2 = request_id_var.set(rid), trace_id_var.set(rid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001 - keep request_id in the envelope for unexpected errors
            log.exception("unhandled_error", extra={"path": request.url.path})
            response = JSONResponse(status_code=500, content={"error": {
                "code": "INTERNAL", "message": "Internal error. Quote the request_id when reporting.",
                "request_id": rid, "details": []}})
        finally:
            request_id_var.reset(t1)
            trace_id_var.reset(t2)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        log.info("request", extra={"method": request.method, "path": request.url.path,
                                   "status": response.status_code, "request_id": rid,
                                   "duration_ms": round((time.perf_counter() - start) * 1000, 1)})
        return response

    for r in (auth.router, me.router, sources.router, stories.router, drafts.router, publishing.router,
              accounts.router, media.router, admin.router, catalog.router, x_discovery.router):
        app.include_router(r, prefix=settings.api_prefix)
    app.include_router(admin.health_router)
    return app


app = create_app()
