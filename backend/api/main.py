from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.config import Settings


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = Settings()
    app = FastAPI(title=settings.app_name)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/")
    def root() -> dict[str, str]:
        return {
            "message": "Job Market Intelligence API",
            "status": "ok",
        }

    @app.get("/health")
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "job-market-intelligence-api",
            "message": "OK",
        }

    return app


app = create_app()
