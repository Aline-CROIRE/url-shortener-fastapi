"""Liveness check for Docker (and later Consul)."""

from fastapi import APIRouter

router = APIRouter(tags=["Health"])


@router.get("/health", summary="Is the service running?")
async def health() -> dict[str, str]:
    """Answer without checking anything else: the service has no database or cache."""
    return {"status": "ok", "service": "preview"}
