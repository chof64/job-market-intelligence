from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.memory import InMemorySaver

from api.config import Settings
from api.routes import router as api_router
from db import database_lifespan
from providers.llm import get_chat_model


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open database handles for the app lifetime, then close them on shutdown."""
    async with database_lifespan(app.state.settings) as db:
        app.state.db = db
        app.state.checkpointer = db.checkpointer
        yield


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = Settings()
    app = FastAPI(title=settings.app_name, lifespan=lifespan)

    app.state.settings = settings
    # Default until lifespan runs: keeps TestClient use without a lifespan
    # context working, and stays active when DATABASE_URL is unset.
    app.state.checkpointer = InMemorySaver()
    app.state.llm_factory = get_chat_model
    app.state.general_graph = None

    if settings.cors_origin_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origin_list,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(api_router)

    return app


app = create_app()
