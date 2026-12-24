from fastapi import APIRouter

from app import __version__

router = APIRouter()


@router.get("/health")
async def health() -> dict:
    return {"ok": True, "service": "contentgun-publish", "version": __version__}
