from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.memory import InMemorySaver

from api.config import Settings
from api.ratelimit import ChatRateLimitMiddleware
from api.routes import router as api_router
from data.enrich import build_analysis_scheduler
from data.ingest import build_ingestion_scheduler
from db import build_chat_cleanup_scheduler, database_lifespan
from providers.llm import get_chat_model


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open database handles and background schedulers, then close on shutdown."""
    async with database_lifespan(app.state.settings) as db:
        app.state.db = db
        app.state.checkpointer = db.checkpointer
        analysis_scheduler = None
        if db.pool is not None and app.state.settings.analysis_enabled:
            analysis_scheduler = build_analysis_scheduler(db.pool, app.state.settings)
            analysis_scheduler.start()
        app.state.analysis_scheduler = analysis_scheduler

        scheduler = None
        if db.pool is not None and app.state.settings.ingest_enabled:
            on_upserted = analysis_scheduler.trigger_now if analysis_scheduler is not None else None
            scheduler = build_ingestion_scheduler(
                db.pool,
                app.state.settings,
                on_postings_upserted=on_upserted,
            )
            scheduler.start()
        app.state.ingestion_scheduler = scheduler

        cleanup_scheduler = None
        if db.pool is not None:
            cleanup_scheduler = build_chat_cleanup_scheduler(
                db.pool,
                app.state.settings.session_retention_days,
                app.state.settings.session_cleanup_interval_hours * 3600.0,
                checkpointer=db.checkpointer,
            )
            cleanup_scheduler.start()
        app.state.chat_cleanup_scheduler = cleanup_scheduler
        try:
            yield
        finally:
            if scheduler is not None:
                await scheduler.stop()
            app.state.ingestion_scheduler = None
            if analysis_scheduler is not None:
                await analysis_scheduler.stop()
            app.state.analysis_scheduler = None
            if cleanup_scheduler is not None:
                await cleanup_scheduler.stop()
            app.state.chat_cleanup_scheduler = None


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = Settings()
    app = FastAPI(title=settings.app_name, lifespan=lifespan)

    app.state.settings = settings
    # Default until lifespan runs: keeps TestClient use without a lifespan
    # context working, and stays active when no database is configured.
    app.state.checkpointer = InMemorySaver()
    app.state.llm_factory = get_chat_model
    app.state.general_graph = None
    app.state.ingestion_scheduler = None
    app.state.analysis_scheduler = None
    app.state.chat_cleanup_scheduler = None

    if settings.cors_origin_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origin_list,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_middleware(
        ChatRateLimitMiddleware,
        per_minute=settings.chat_rate_limit_per_minute,
        trust_proxy_headers=settings.trust_proxy_headers,
    )

    app.include_router(api_router)

    return app


app = create_app()
