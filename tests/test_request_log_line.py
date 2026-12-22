"""What the log says about each request to Huginn."""

import logging
import re
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import metrics
from huginn.api import create_app
from huginn.config import HuginnConfig


@pytest.mark.parametrize(("method", "path", "line"), [
    ("GET", "/health/live?token=Secret", r"GET /health/live 200 in \d+ ms"),
    # This route holds the address of a page, with its query.
    ("GET", "/v1/watch/https%3A%2F%2Fa.example%2F%3Ftoken%3DSecret", r"GET /v1/watch/\{url:path\} \d+ in \d+ ms"),
    ("POST", "/v1/scrape", r"POST /v1/scrape 422 in \d+ ms"),
    ("GET", "/Secret", r"GET \(no route\) 404 in \d+ ms"),
])
async def test_a_request_is_logged_with_its_route_result_and_time(caplog, method, path, line):
    caplog.set_level(logging.INFO, logger="huginn")
    app = create_app(HuginnConfig())
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://127.0.0.1") as client:
        await client.request(method, path)
        counted = (await client.get("/v1/metrics")).text

    said = [record.getMessage() for record in caplog.records if record.name == "huginn.metrics"]
    assert re.fullmatch(line, said[0]), said
    assert '"GET /' in counted or '"POST /' in counted
    assert "Secret" not in "".join(said) + counted


async def test_answer_that_breaks_off_is_no_success(monkeypatch):
    async def breaks_off(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("broken")

    monkeypatch.setattr(metrics, "_metrics", {})
    with pytest.raises(RuntimeError):
        await metrics.MetricsMiddleware(breaks_off)({"type": "http", "method": "GET"}, None, AsyncMock())
    [counted] = metrics.get_per_endpoint_stats().values()
    assert (counted["count"], counted["success_rate"]) == (1, 0.0)
