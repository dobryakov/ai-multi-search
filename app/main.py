from __future__ import annotations

import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app import __version__
from app.api.routes import router as api_router
from app.auth.api_keys import AuthError, authenticate_bearer
from app.cache.redis import Cache, get_cache, set_cache
from app.config import Settings, get_settings
from app.mcp_server import bind_search_service, create_mcp, mcp_asgi_app
from app.providers.cooldown import ProviderCooldownout, set_provider_cooldown
from app.providers.manager import build_default_manager
from app.services.search import SearchService
from app.usage.tracker import UsageTracker, set_usage_tracker

logger = logging.getLogger(__name__)
_FILE_LOGGING_READY = False


class RequireBearerMiddleware(BaseHTTPMiddleware):
    """Fail-closed Bearer check for every path, including /docs and /openapi.json."""

    async def dispatch(self, request: Request, call_next):
        try:
            authenticate_bearer(request.headers.get("authorization"))
        except AuthError as exc:
            headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
            return JSONResponse(
                {"detail": exc.detail},
                status_code=exc.status_code,
                headers=headers,
            )
        return await call_next(request)


def configure_logging(settings: Settings) -> None:
    """Log to stdout and to a rotating file under log_dir (host-mounted in Docker)."""
    global _FILE_LOGGING_READY
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    def _has_stream() -> bool:
        return any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            for h in root.handlers
        )

    if not _has_stream():
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)

    if _FILE_LOGGING_READY:
        return

    log_dir = Path(settings.log_dir)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = (log_dir / "app.log").resolve()
    except OSError as exc:
        logging.getLogger(__name__).warning("cannot create log_dir=%s: %s", log_dir, exc)
        return

    already = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")).resolve() == log_path
        for h in root.handlers
    )
    if not already:
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    try:
        os.chmod(log_path, 0o664)
    except OSError:
        pass
    _FILE_LOGGING_READY = True
    logging.getLogger(__name__).info("file logging enabled path=%s", log_path)


def create_app() -> FastAPI:
    settings = get_settings()
    mcp = create_mcp()
    mcp_mount = mcp_asgi_app(mcp)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # After uvicorn configures logging — attach rotating file under LOG_DIR.
        configure_logging(settings)

        cache = Cache(settings)
        await cache.connect()
        set_cache(cache)

        usage = UsageTracker(cache=cache, settings=settings)
        set_usage_tracker(usage)
        cooldown = ProviderCooldownout(cache=cache, settings=settings)
        set_provider_cooldown(cooldown)

        manager = build_default_manager(settings, usage=usage, cooldown=cooldown)
        service = SearchService(manager=manager, cache=cache, usage=usage, settings=settings)
        app.state.search_service = service
        bind_search_service(service)

        caps = await service.capabilities()
        logger.info(
            "ai-multi-search ready; public_base_url=%s available_caps=%s cooldown_seconds=%s",
            settings.public_base_url,
            [c.name for c in caps.capabilities if c.available],
            settings.provider_cooldown_seconds,
        )

        async with AsyncExitStack() as stack:
            await stack.enter_async_context(mcp.session_manager.run())
            try:
                yield
            finally:
                await cache.close()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
    )
    # Covers /health, /docs, /redoc, /openapi.json, /v1/*, /ready, and /mcp mount.
    app.add_middleware(RequireBearerMiddleware)
    app.include_router(api_router)
    app.mount("/mcp", mcp_mount)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/ready")
    async def ready(request: Request) -> JSONResponse:
        cache = get_cache()
        service = getattr(request.app.state, "search_service", None)
        payload = {
            "status": "ready" if service else "not_ready",
            "redis": cache._redis is not None,
            "llm_configured": settings.llm_configured(),
            "llm_model": settings.llm_model,
            "capabilities": (await service.capabilities()).model_dump() if service else None,
        }
        code = 200 if service else 503
        return JSONResponse(payload, status_code=code)

    return app


app = create_app()
