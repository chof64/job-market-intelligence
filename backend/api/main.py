from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.memory import InMemorySaver

from api.config import Settings
from api.routes import router as api_router
from providers.llm import get_chat_model


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = Settings()
    app = FastAPI(title=settings.app_name)

    app.state.settings = settings
    # shortcut: single-process in-memory checkpointer grows unboundedly in RAM until PostgreSQL replaces it.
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
