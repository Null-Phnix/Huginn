"""Deep research endpoint — autonomous multi-source research with memory."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from ..config import HuginnConfig
from ..models import (
    ResearchCitation,
    ResearchFinding,
    ResearchRequest,
    ResearchResponse,
)
from ..state import get_state
from ..utils import _map_exception_to_error_code
from ..web_address import own_words
from .caller import CallerLeftError, while_caller_waits

logger = logging.getLogger(__name__)


def create_research_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/research", response_model=ResearchResponse, tags=["Research"])
    async def deep_research(request: Request, req: ResearchRequest, auth=Depends(verify_api_key)):
        """
        Search, read and report on a question, over several rounds.

        Each finding carries the words of the page behind it. `verified` says that
        those words do stand on the page, and `contradicts` names a claim that
        cannot be true as well. `warnings` says what could not be read. It needs a
        model, and is an error when no page or no answer came back.
        """
        state = get_state()
        if not state.browser:
            raise HTTPException(status_code=503, detail="Browser not initialized")

        from ..memory import ResearchMemory
        from ..researcher import DeepResearcher

        try:
            memory = ResearchMemory(data_dir=config.data_dir) if config.data_dir else None
            researcher = DeepResearcher(
                browser=state.browser,
                llm_provider=state.config.extract.llm_provider,
                llm_model=state.config.extract.llm_model,
                memory=memory,
            )

            research = researcher.research(
                query=req.query,
                depth=req.depth,
                max_sources=req.max_sources,
                target_length=req.target_length,
                background_questions=req.background_questions,
                urls=req.urls,
            )
            result = await while_caller_waits(request, research)

            return ResearchResponse(
                success=True,
                query=result.query,
                summary=result.summary,
                report=result.report,
                findings=[
                    ResearchFinding(
                        topic=f.topic,
                        claim=f.claim,
                        supporting_citations=[
                            ResearchCitation(**c.to_dict()) for c in f.supporting_citations
                        ],
                        confidence=f.confidence,
                        contradicts=f.contradicts,
                        needs_verification=f.needs_verification,
                        verified=f.verified,
                    )
                    for f in result.findings
                ],
                citations=[ResearchCitation(**c.to_dict()) for c in result.citations],
                confidence=result.confidence,
                sources_consulted=result.sources_consulted,
                research_duration_seconds=result.research_duration_seconds,
                depth_achieved=result.depth_achieved,
                warnings=result.warnings,
            )

        except CallerLeftError:
            raise
        except Exception as e:
            logger.error(f"Deep research failed: {own_words(e)}")
            return ResearchResponse(
                success=False,
                error=own_words(e),
                error_code=_map_exception_to_error_code(e),
            )

    return router
