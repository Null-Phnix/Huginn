"""
Simple in-memory metrics tracking for Huginn API.

Tracks per-endpoint:
  - endpoint_call_count
  - endpoint_latency_ms_sum
  - endpoint_success_count
  - endpoint_failure_count

All data is in-memory only — no external dependencies, no Redis.
"""

import logging
import threading
import time
from typing import Dict

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

# ─── In-memory metrics store ─────────────────────────────────────────────────

_metrics: Dict[str, Dict[str, float]] = {}
_metrics_lock = threading.Lock()


def _route(scope: Scope) -> str:
    """The route as Huginn declares it. The path of a request can hold an address or an id."""
    return getattr(scope.get("route"), "path", "(no route)")


def _get_or_create_metrics(key: str) -> Dict[str, float]:
    """Get or create metrics entry for an endpoint."""
    with _metrics_lock:
        if key not in _metrics:
            _metrics[key] = {
                "call_count": 0.0,
                "latency_ms_sum": 0.0,
                "success_count": 0.0,
                "failure_count": 0.0,
            }
        return _metrics[key]


# ─── Public API ───────────────────────────────────────────────────────────────

def record_call(method: str, endpoint: str, latency_ms: float, success: bool) -> None:
    """Record a completed request."""
    key = f"{method.upper()} {endpoint}"
    m = _get_or_create_metrics(key)
    with _metrics_lock:
        m["call_count"] += 1
        m["latency_ms_sum"] += latency_ms
        if success:
            m["success_count"] += 1
        else:
            m["failure_count"] += 1


def get_metrics() -> Dict[str, Dict[str, float]]:
    """Return a snapshot of all metrics (deep copy)."""
    with _metrics_lock:
        return {k: dict(v) for k, v in _metrics.items()}


def get_per_endpoint_stats() -> Dict[str, Dict]:
    """Return computed per-endpoint stats suitable for JSON serialization."""
    stats = {}
    with _metrics_lock:
        for key, m in _metrics.items():
            count = m["call_count"]
            if count == 0:
                avg_latency = 0.0
                success_rate = 0.0
            else:
                avg_latency = m["latency_ms_sum"] / count
                success_rate = m["success_count"] / count
            stats[key] = {
                "count": int(m["call_count"]),
                "avg_latency_ms": round(avg_latency, 3),
                "success_rate": round(success_rate, 4),
            }
    return stats


# ─── ASGI Middleware ──────────────────────────────────────────────────────────

class MetricsMiddleware:
    """
    ASGI middleware that tracks request latency and success/failure per endpoint.

    Logs one line for each request: the method, the route, the status and the time.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        start = time.perf_counter()
        status = 500  # Of a request that breaks before it answers.
        broke = False

        async def send_wrapper(message: dict) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = message.get("status", 500)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            broke = True  # Perhaps after a good status was sent.
            raise
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            route = _route(scope)  # Known once the request was routed.
            record_call(method, route, elapsed_ms, 200 <= status < 400 and not broke)
            logger.info("%s %s %d in %.0f ms", method, route, status, elapsed_ms)
