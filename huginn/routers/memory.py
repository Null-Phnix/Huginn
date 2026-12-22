"""Research memory endpoints: search, list and delete what research has found."""

import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..config import HuginnConfig
from ..memory import ResearchMemory
from ..models import (
    MemoryDeleteResponse,
    MemoryQueryResponse,
    MemoryReportsResponse,
    RelatedTopicsResponse,
)
from ..web_address import own_words

logger = logging.getLogger(__name__)


def create_memory_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()
    memory = ResearchMemory(data_dir=config.data_dir)

    async def ask(question):
        try:
            return await question
        except Exception as exc:
            logger.error("Research memory failed: %s", own_words(exc))
            raise HTTPException(status_code=503, detail=f"Research memory is not available: {own_words(exc)}") from exc

    @router.get("/v1/memory/query", response_model=MemoryQueryResponse, tags=["Memory"])
    async def memory_query(
        q: str = Query(..., description="Query text"),
        n: int = Query(5, ge=1, le=50),
        min_relevance: float = Query(0.0, ge=0.0, le=1.0),
        type: Optional[Literal["finding", "citation", "report_summary"]] = Query(None, description="Only this type"),
        auth=Depends(verify_api_key),
    ):
        """Semantic search over accumulated research memory."""
        results = await ask(memory.query(q, n_results=n, min_relevance=min_relevance, filter_type=type))
        return {"success": True, "query": q, "count": len(results), "results": results}

    @router.get("/v1/memory/reports", response_model=MemoryReportsResponse, tags=["Memory"])
    async def memory_reports(n: int = Query(10, ge=1, le=100), auth=Depends(verify_api_key)):
        """List stored research reports, the newest first."""
        reports = (await ask(memory.get_all_reports()))[:n]
        return {"success": True, "reports": reports, "count": len(reports)}

    @router.delete("/v1/memory/reports/{report_id}", response_model=MemoryDeleteResponse, tags=["Memory"])
    async def delete_memory_report(report_id: str, auth=Depends(verify_api_key)):
        """Delete a report with its findings and citations. The id comes from the list of reports."""
        deleted = await ask(memory.delete_report(report_id))
        if not deleted:
            raise HTTPException(status_code=404, detail="Report not found")
        return {"success": True, "id": report_id, "deleted": deleted}

    @router.get("/v1/memory/related", response_model=RelatedTopicsResponse, tags=["Memory"])
    async def memory_related(
        topic: str = Query(..., description="Topic to find related concepts for"),
        n: int = Query(5, ge=1, le=20),
        auth=Depends(verify_api_key),
    ):
        """Find topics related to the given topic in research memory."""
        topics = await ask(memory.get_related_topics(topic, n_results=n))
        return {"success": True, "topic": topic, "related": topics, "count": len(topics)}

    return router
