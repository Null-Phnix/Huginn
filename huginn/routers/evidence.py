"""Evidence endpoint: the passages of several pages that fit one question."""

from fastapi import APIRouter, Depends, Request

from ..config import HuginnConfig
from ..evidence import Candidate, gather, spread_over_sites
from ..models import (
    EvidenceRequest,
    EvidenceResponse,
    ScrapeRequest,
    ScrapeResponse,
    SearchOptions,
    SearchRequest,
)
from ..state import limiter
from .scrape import _do_scrape
from .search import _do_search

# Room to replace pages that cannot be read.
_SPARE_RESULTS = 3


def create_evidence_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/evidence", response_model=EvidenceResponse, tags=["Research"])
    @limiter.limit("30/minute")
    async def evidence(request: Request, req: EvidenceRequest, auth=Depends(verify_api_key)):
        """Search, read the best pages, and return only the passages that fit.

        With *urls*, each of those pages is read and nothing is searched or
        replaced, so ``max_sources`` applies to a search only.
        No model is used, so the text is always quoted from the page.
        """
        if req.urls is not None:
            wanted = len(req.urls)
            low_relevance = False
            candidates = [Candidate(url) for url in dict.fromkeys(req.urls)]
        else:
            wanted = req.max_sources
            found = await _do_search(
                SearchRequest(
                    query=req.query,
                    limit=wanted * _SPARE_RESULTS,
                    scrape_results=False,
                    search_options=SearchOptions(engine=req.engine),
                )
            )
            if not found.success:
                return EvidenceResponse(
                    success=False, query=req.query, error=found.error, error_code=found.error_code
                )
            low_relevance = bool(found.metadata and found.metadata.low_relevance)
            results = [item.metadata or {} for item in found.data or []]
            candidates = spread_over_sites(
                [Candidate(r["url"], r.get("title", "")) for r in results if r.get("url")]
            )

        async def fetch(url: str) -> ScrapeResponse:
            page = ScrapeRequest(
                url=url,
                query=req.query,
                max_chars=req.chars_per_source,
                timeout=req.timeout_per_page,
                max_retries=0,
            )
            return await _do_scrape(request, page, config)

        sources, skipped = await gather(candidates, fetch, wanted)
        if not sources:
            return EvidenceResponse(
                success=False,
                query=req.query,
                skipped=skipped,
                error="None of the pages gave evidence for this question",
                error_code="no_evidence",
                low_relevance=low_relevance,
            )
        return EvidenceResponse(
            success=True, query=req.query, sources=sources, skipped=skipped, low_relevance=low_relevance
        )

    return router
