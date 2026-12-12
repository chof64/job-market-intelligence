"""API route modules aggregated into a single router."""

from fastapi import APIRouter

from api.routes.health import router as health_router
from api.routes.root import router as root_router

router = APIRouter()
router.include_router(root_router)
router.include_router(health_router)
