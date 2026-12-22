"""Batch scrape endpoint — scrape multiple URLs concurrently."""

from fastapi import APIRouter, Depends, HTTPException, Request

from ..batch import scrape_batch
from ..config import HuginnConfig
from ..models import FlockRequest, FlockResponse
from ..state import get_state, limiter


async def _do_flock_scrape(req: FlockRequest, config: HuginnConfig) -> FlockResponse:
    """Scrape a batch and wait for it. /v1/batch/scrape does the same as a job."""
    browser = get_state().browser
    if not browser:
        raise HTTPException(status_code=503, detail="Browser not initialized")
    batch = await scrape_batch(req, browser, config)
    return FlockResponse(
        success=batch.succeeded > 0,
        partial=batch.partial,
        data=batch.items,
        warnings=batch.warnings or None,
    )


def create_batch_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/flock", response_model=FlockResponse, tags=["Batch"])
    @limiter.limit("10/minute")
    async def flock_scrape(request: Request, req: FlockRequest, auth=Depends(verify_api_key)):
        """Scrape multiple URLs concurrently with partial results support."""
        if req.webhook_url:
            raise HTTPException(
                status_code=422,
                detail="webhook_url: /v1/flock answers with the pages, so it calls no webhook. /v1/batch/scrape does",
            )
        return await _do_flock_scrape(req, config)

    return router
