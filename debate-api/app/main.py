import asyncio
import re
import time
import uuid
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from prometheus_fastapi_instrumentator import Instrumentator
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

from app.analysis.analyzer import AnthropicAnalyzer
from app.analysis.runner import AnalysisRunner
from app.config import Settings, get_settings
from app.db import make_engine_and_sessionmaker
from app.error_reporting import UUID, init_sentry, tag_match
from app.identity import IdentityService
from app.livekit_rooms import make_livekit_api
from app.logging_config import configure_logging
from app.matchmaking import Matchmaker
from app.retention import purge_loop
from app.room_monitor import RoomMonitor
from app.routes import (
    account,
    auth_routes,
    health,
    history,
    internal_matches,
    matches,
    moderation,
    topics,
)
from app.ws import ConnectionManager
from app.ws import router as ws_router

logger = structlog.get_logger(__name__)

_MATCH_PATH = re.compile(rf"/(?:matches|debates)/({UUID})")


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    settings = settings or get_settings()
    # Fatal, before anything binds a port: never serve production traffic with
    # development credentials.
    settings.enforce_production_guards()
    init_sentry(
        settings.sentry_dsn,
        service="debate-api",
        environment=settings.env,
        release=settings.sentry_release,
        integrations=(StarletteIntegration(), FastApiIntegration()),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine, sessionmaker = make_engine_and_sessionmaker(settings.postgres_url)
        redis = aioredis.from_url(settings.redis_url, decode_responses=True)
        lkapi = make_livekit_api(settings)
        app.state.settings = settings
        app.state.engine = engine
        app.state.sessionmaker = sessionmaker
        app.state.redis = redis
        app.state.matchmaker = Matchmaker(redis)
        app.state.manager = ConnectionManager(redis)
        app.state.lkapi = lkapi
        app.state.identities = IdentityService(settings)
        app.state.analysis = (
            AnalysisRunner(
                sessionmaker,
                AnthropicAnalyzer(settings.anthropic_api_key, settings.analysis_model),
            )
            if settings.anthropic_api_key
            else None
        )
        purge_task = asyncio.create_task(
            purge_loop(sessionmaker, settings.transcript_retention_days)
        )
        room_task = asyncio.create_task(RoomMonitor(lkapi).run())
        logger.info("startup", analysis_enabled=app.state.analysis is not None)
        yield
        purge_task.cancel()
        room_task.cancel()
        await asyncio.gather(purge_task, room_task, return_exceptions=True)
        if app.state.analysis is not None:
            await app.state.analysis.aclose()
        await app.state.identities.aclose()
        await app.state.manager.aclose()
        await lkapi.aclose()
        await redis.aclose()
        await engine.dispose()
        logger.info("shutdown")

    app = FastAPI(title="debate-api", lifespan=lifespan)

    origins = settings.cors_origin_list
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials="*" not in origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        structlog.contextvars.clear_contextvars()
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        structlog.contextvars.bind_contextvars(request_id=request_id)
        if match := _MATCH_PATH.search(request.url.path):
            tag_match(match[1])
        start = time.perf_counter()
        response = await call_next(request)
        if request.url.path not in ("/metrics", "/healthz"):
            logger.info(
                "request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=round((time.perf_counter() - start) * 1000, 1),
            )
        response.headers["X-Request-ID"] = request_id
        return response

    Instrumentator().instrument(app).expose(app, include_in_schema=False)

    app.include_router(health.router)
    app.include_router(auth_routes.router)
    app.include_router(account.router)
    app.include_router(topics.router)
    app.include_router(matches.router)
    app.include_router(history.router)
    app.include_router(moderation.router)
    app.include_router(internal_matches.router)
    app.include_router(ws_router)
    return app


app = create_app()
