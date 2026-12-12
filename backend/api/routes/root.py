from fastapi import APIRouter

router = APIRouter()


@router.get("/")
def root() -> dict[str, str]:
    return {
        "message": "Job Market Intelligence API",
        "status": "ok",
    }
