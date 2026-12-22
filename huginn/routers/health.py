"""Health, readiness, and metrics endpoints."""

from typing import Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import __version__
from ..config import HuginnConfig
from ..keyless import refuse_other_sites
from ..metrics import get_per_endpoint_stats
from ..models import (
    CircuitBreakersResponse,
    CircuitResetResponse,
    DetailedHealthResponse,
    EndpointStats,
    HealthResponse,
    LivenessResponse,
    ReadinessResponse,
)
from ..state import get_state


class CircuitResetRequest(BaseModel):
    """An unknown or empty field is refused: read as "no domain", it would reset every host."""

    model_config = ConfigDict(extra="forbid")

    # None is the default and cannot be sent, so the schema says neither.
    domain: str = Field(
        None,
        min_length=1,
        description="Host to reset, e.g. www.example.com. Omit to reset every domain.",
        json_schema_extra=lambda schema: schema.pop("default", None),
    )

    @field_validator("domain")
    @classmethod
    def _named_domain(cls, value: str) -> str:
        domain = value.strip().lower()
        if not domain:
            raise ValueError("domain must not be empty; send {} to reset every domain")
        return domain


def create_health_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    async def no_other_sites(request: Request) -> None:
        """Open without the key where one is set, for the probes. Without one, no page of another site may read this."""
        if not config.server.api_key:
            refuse_other_sites(request, config.server.trusted_origins())

    def proxy_status(*, detailed: bool = False) -> dict:
        provider = get_state().proxy_provider
        if provider is None:
            return {
                "mode": "uninitialized",
                "configured": False,
                "direct_egress": True,
            }
        status = provider.status()
        if detailed or not isinstance(status.get("endpoints"), list):
            return status
        endpoints = status.pop("endpoints")
        status["endpoint_count"] = len(endpoints)
        status["healthy_endpoints"] = sum(1 for endpoint in endpoints if endpoint["healthy"])
        return status

    async def domain_circuit_summary() -> dict:
        # Counts only: /health is unauthenticated, so it must not list which
        # hosts this server has been scraping. Names are on the authed
        # GET /v1/circuit-breakers.
        from ..circuit_breaker import get_circuit_breaker

        stats = await get_circuit_breaker().get_stats()
        states = [entry["state"] for entry in stats.values()]
        return {
            "tracked": len(states),
            "open": states.count("open"),
            "half_open": states.count("half_open"),
        }

    @router.get("/health", response_model=HealthResponse, tags=["Health"], dependencies=[Depends(no_other_sites)])
    async def health():
        """Comprehensive health check endpoint."""
        from ..starsearch_scrape import daemon_status

        state = get_state()
        starsearch = await daemon_status(timeout=0.75)
        return {
            "status": "degraded" if starsearch["configured"] and not starsearch["reachable"] else "ok",
            "version": __version__,
            "browser": "running" if state.browser else "stopped",
            "scheduler": "running" if (state.scheduler and state.scheduler._running) else "stopped",
            "starsearch": starsearch,
            "egress": proxy_status(),
            "domain_circuits": await domain_circuit_summary(),
        }

    @router.get("/health/detailed", response_model=DetailedHealthResponse, tags=["Health"])
    async def health_detailed(auth=Depends(verify_api_key)):
        """Detailed health check with circuit breaker and cache statistics."""
        from ..cache import get_response_cache
        from ..circuit_breaker import get_circuit_breaker
        from ..starsearch_scrape import daemon_status

        state = get_state()
        cache = await get_response_cache()
        cb = get_circuit_breaker()

        return {
            "status": "ok",
            "version": __version__,
            "browser": "running" if state.browser else "stopped",
            "scheduler": "running" if (state.scheduler and state.scheduler._running) else "stopped",
            "circuit_breaker": await cb.get_stats(),
            "cache": await cache.stats(),
            "starsearch": await daemon_status(timeout=1.0),
            "egress": proxy_status(detailed=True),
        }

    @router.get("/health/ready", response_model=ReadinessResponse, tags=["Health"], dependencies=[Depends(no_other_sites)])
    async def readiness():
        """Kubernetes readiness probe — returns 503 if not ready."""
        state = get_state()
        if not state.browser:
            raise HTTPException(status_code=503, detail="Browser not initialized")
        from ..starsearch_scrape import daemon_status
        starsearch = await daemon_status(timeout=0.75)
        if starsearch["configured"] and not starsearch["reachable"]:
            raise HTTPException(status_code=503, detail={
                "message": "Configured StarSearch daemon is unavailable",
                "starsearch": starsearch,
            })
        egress = proxy_status()
        if egress.get("configured") and egress.get("healthy_endpoints", 1) == 0:
            raise HTTPException(status_code=503, detail={
                "message": "Configured proxy provider has no healthy endpoints",
                "egress": egress,
            })
        return {"ready": True, "starsearch": starsearch, "egress": egress}

    @router.get("/health/live", response_model=LivenessResponse, tags=["Health"])
    async def liveness():
        """Kubernetes liveness probe."""
        return {"alive": True}

    @router.get("/v1/circuit-breakers", response_model=CircuitBreakersResponse, tags=["Health"])
    async def list_circuit_breakers(auth=Depends(verify_api_key)):
        """Per-domain circuit breaker state.

        ``open`` lists the domains currently refusing requests, each with
        ``retry_after_seconds`` until the next probe is allowed. A half-open
        domain is in it only while its probe is in flight.
        """
        from ..circuit_breaker import get_circuit_breaker

        stats = await get_circuit_breaker().get_stats()
        blocked = [
            {"domain": domain, "state": entry["state"], "retry_after_seconds": entry["retry_after_seconds"]}
            for domain, entry in sorted(stats.items())
            if entry["refusing_requests"]
        ]
        return {"success": True, "open": blocked, "domains": stats}

    @router.post("/v1/circuit-breakers/reset", response_model=CircuitResetResponse, tags=["Health"])
    async def reset_circuit_breakers(
        req: CircuitResetRequest,
        auth=Depends(verify_api_key),
    ):
        """Close the circuit for one domain (or all), clearing its failure count."""
        from ..circuit_breaker import get_circuit_breaker

        cb = get_circuit_breaker()
        domain = req.domain
        before = await cb.get_stats()
        await cb.reset(domain)
        cleared = [domain] if domain is not None and domain in before else (sorted(before) if domain is None else [])
        return {"success": True, "reset": cleared}

    @router.get("/v1/metrics", response_model=Dict[str, EndpointStats], tags=["Health"])
    async def metrics(auth=Depends(verify_api_key)):
        """Return per-endpoint metrics: call count, avg latency, success rate."""
        return get_per_endpoint_stats()

    return router
