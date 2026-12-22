"""What a client sends arrives in the API under the right name.

Each call goes to the real FastAPI app. Only the work behind a route is replaced, by a
function that keeps the request the route was given.
"""

import asyncio
import functools
import inspect
import os
import sys

import httpx
import pytest
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from huginn.api import create_app
from huginn.models import (
    CrawlStartResponse,
    CrawlStatusResponse,
    DistillStartResponse,
    DistillStatusResponse,
    FlockResponse,
    JobStatus,
    MapResponse,
    ScrapeData,
    ScrapeOptions,
    ScrapeResponse,
    SearchOptions,
    SearchResponse,
)
from huginn.routers import batch, crawl, extract, map, scrape, search
from huginn.state import reset_state
from huginn.utils import sse_event
from mcp_server import server as mcp_server

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sdk", "python"))
from huginn_client import HuginnClient, HuginnError, HuginnSync  # noqa: E402

PAGE = "https://example.com"

# A value for each argument of the SDK, never its default. A new argument needs one here.
VALUES = {
    "url": PAGE,
    "urls": [PAGE, "https://example.org"],
    "query": "how tall is it",
    "formats": ["html", "links"],
    "only_main_content": False,
    "include_tags": ["h1"],
    "exclude_tags": ["nav"],
    "headers": {"X-Test": "1"},
    "wait_for": 5,
    "actions": [{"type": "click", "selector": "#more"}],
    "timeout": 1234,
    "max_retries": 1,
    "scroll": True,
    "render_mode": "light",
    "max_depth": 4,
    "limit": 7,
    "allow_backward_crawling": True,
    "allow_external_links": True,
    "include_paths": ["/a"],
    "exclude_paths": ["/b"],
    "scrape_options": {"formats": ["html"], "only_main_content": False},
    "search": "docs",
    "include_subdomains": True,
    "search_options": {"limit": 9, "engine": "bing"},
    "fallback_chain": False,
    "prompt": "the title",
    "schema": {"type": "object"},
    "system_prompt": "be exact",
    "format": "json",
    "mental_model": False,
    "ignore_invalid_urls": True,
}
# These steer the client, and the API gets them in another way or not at all.
CLIENT_SIDE = {"stream", "poll_interval", "poll_timeout"}


def _sent_arguments(method):
    return set(inspect.signature(method).parameters) - {"self"} - CLIENT_SIDE


ASYNC_METHODS = [
    name
    for name, method in inspect.getmembers(HuginnClient, inspect.isfunction)
    if not name.startswith("_") and _sent_arguments(method) & {"url", "urls", "query"}
]
SYNC_METHODS = [name for name in ASYNC_METHODS if hasattr(HuginnSync, name)] + ["scrape"]


@pytest.fixture
def arrived(monkeypatch, tmp_path):
    """The requests that reached the API, as the caller's own fields. Every httpx client talks to it."""
    monkeypatch.delenv("HUGINN_API_KEY", raising=False)
    monkeypatch.delenv("HUGINN_API_KEY_FILE", raising=False)
    requests = []

    def keep(req):
        requests.append(req.model_dump(mode="json", exclude_unset=True))

    def events():
        yield sse_event("document", {"type": "document", "data": {"markdown": "text"}})
        yield sse_event("done", {"type": "done", "data": {"success": True}})

    def answer_with(answer):
        async def work(*args):
            req = next(arg for arg in args if isinstance(arg, BaseModel) and hasattr(arg, "origin"))
            keep(req)
            return StreamingResponse(events(), media_type="text/event-stream") if getattr(req, "stream", False) else answer

        return work

    async def crawl_status(job_id):
        return CrawlStatusResponse(success=True, status=JobStatus.COMPLETED, data=[ScrapeData(markdown="text")])

    async def distill_status(job_id):
        return DistillStatusResponse(success=True, status=JobStatus.COMPLETED, data={"data": {"title": "Widget"}})

    monkeypatch.setattr(scrape, "_do_scrape", answer_with(ScrapeResponse(success=True)))
    monkeypatch.setattr(crawl, "_do_start_sweep", answer_with(CrawlStartResponse(success=True, id="job")))
    monkeypatch.setattr(crawl, "_do_get_sweep_status", crawl_status)
    monkeypatch.setattr(map, "_do_chart_site", answer_with(MapResponse(success=True)))
    monkeypatch.setattr(extract, "_do_start_distill", answer_with(DistillStartResponse(success=True, id="job")))
    monkeypatch.setattr(extract, "_do_get_distill_status", distill_status)
    monkeypatch.setattr(search, "_do_search", answer_with(SearchResponse(success=True)))
    monkeypatch.setattr(batch, "_do_flock_scrape", answer_with(FlockResponse(success=True)))

    app = create_app()
    # The MCP server would read the key of the person who runs the tests.
    monkeypatch.setenv("HUGINN_API_KEY_FILE", str(tmp_path / "no-key"))
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app))
    )
    yield requests
    reset_state()


def _with_async_client(name, **arguments):
    async def call():
        async with HuginnClient(base_url="http://api") as client:
            answer = getattr(client, name)(**arguments)
            return [event async for event in answer] if inspect.isasyncgen(answer) else await answer

    return asyncio.run(call())


def _expected(names):
    return {{"schema": "schema_"}.get(name, name): VALUES[name] for name in names}


def _without_stream(request):
    return {name: value for name, value in request.items() if name != "stream"}


@pytest.mark.parametrize("name", ASYNC_METHODS)
def test_every_argument_of_the_async_client_arrives(arrived, name):
    names = _sent_arguments(getattr(HuginnClient, name))

    _with_async_client(name, **{argument: VALUES[argument] for argument in names})

    assert _without_stream(arrived[0]) == _expected(names)


@pytest.mark.parametrize("name", SYNC_METHODS)
def test_every_argument_of_the_sync_client_arrives(arrived, name):
    names = _sent_arguments(getattr(HuginnClient, "probe" if name == "scrape" else name))

    getattr(HuginnSync(base_url="http://api"), name)(**{argument: VALUES[argument] for argument in names})

    assert _without_stream(arrived[0]) == _expected(names)


def test_the_sync_client_streams_a_crawl(arrived):
    events = HuginnSync(base_url="http://api").sweep_stream(PAGE)

    assert [event["type"] for event in events] == ["document", "done"]
    assert arrived[0]["stream"] is True


def test_options_can_be_models(arrived):
    _with_async_client(
        "seek", query="q", search_options=SearchOptions(engine="bing"), scrape_options=ScrapeOptions(mobile=True)
    )

    assert arrived[0]["search_options"]["engine"] == "bing"
    assert arrived[0]["scrape_options"]["mobile"] is True


def test_a_model_as_schema_gives_that_model_back(arrived):
    class Product(BaseModel):
        title: str

    answer = _with_async_client("distill", urls=[PAGE], schema=Product, poll_interval=0)

    assert arrived[0]["schema_"] == Product.model_json_schema()
    assert answer.data == Product(title="Widget")


def test_a_refused_stream_says_which_field_is_wrong(arrived):
    with pytest.raises(HuginnError, match="max_dept") as refused:
        _with_async_client("sweep_stream", url=PAGE, scrape_options={"max_dept": 1})

    assert refused.value.status_code == 422


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        (
            mcp_server.probe,
            {"url": PAGE, "formats": ["html"], "only_main_content": False, "include_tags": ["h1"], "exclude_tags": ["nav"]},
            {"url": PAGE, "formats": ["html"], "only_main_content": False, "include_tags": ["h1"], "exclude_tags": ["nav"]},
        ),
        (
            mcp_server.sweep,
            {"url": PAGE, "max_depth": 4, "max_pages": 7, "formats": ["html"], "webhook_url": PAGE},
            {"url": PAGE, "max_depth": 4, "limit": 7, "scrape_options": {"formats": ["html"]}, "webhook_url": PAGE},
        ),
        (
            mcp_server.chart,
            {"url": PAGE, "search": "docs", "include_subdomains": True, "limit": 7},
            {"url": PAGE, "search": "docs", "include_subdomains": True, "limit": 7},
        ),
        (mcp_server.seek, {"query": "q", "limit": 7}, {"query": "q", "search_options": {"limit": 7}}),
        (
            mcp_server.distill,
            {"urls": [PAGE], "prompt": "p", "schema": {"type": "object"}, "format": "json", "webhook_url": PAGE},
            {"urls": [PAGE], "prompt": "p", "schema_": {"type": "object"}, "format": "json", "webhook_url": PAGE},
        ),
        (
            mcp_server.flock,
            {"urls": [PAGE], "formats": ["html"], "only_main_content": False, "webhook_url": PAGE},
            {"urls": [PAGE], "formats": ["html"], "only_main_content": False, "webhook_url": PAGE},
        ),
    ],
)
async def test_every_argument_of_an_mcp_tool_arrives(arrived, tool, arguments, expected):
    await tool(**arguments)

    assert arrived == [expected]


FIRECRAWL_REQUESTS = [
    (
        "/v1/scrape",
        {"url": PAGE, "onlyMainContent": False, "includeTags": ["h1"], "waitFor": 5, "maxRetries": 0,
         "skipTlsVerification": False, "blockAds": True, "extract": {"systemPrompt": "s", "schema": {}}},
        {"url": PAGE, "only_main_content": False, "include_tags": ["h1"], "wait_for": 5, "max_retries": 0,
         "skip_tls_verification": False, "block_ads": True, "extract": {"system_prompt": "s", "schema_": {}}},
    ),
    (
        "/v1/crawl",
        {"url": PAGE, "maxDepth": 1, "includePaths": ["/a"], "allowExternalLinks": True, "maxConcurrency": 3,
         "scrapeOptions": {"onlyMainContent": False, "removeBase64Images": True}},
        {"url": PAGE, "max_depth": 1, "include_paths": ["/a"], "allow_external_links": True, "max_concurrency": 3,
         "scrape_options": {"only_main_content": False, "remove_base64_images": True}},
    ),
    ("/v1/map", {"url": PAGE, "includeSubdomains": True}, {"url": PAGE, "include_subdomains": True}),
    (
        "/v1/extract",
        {"urls": [PAGE], "schema": {"type": "object"}, "systemPrompt": "s"},
        {"urls": [PAGE], "schema_": {"type": "object"}, "system_prompt": "s"},
    ),
    (
        "/v1/search",
        {"query": "q", "scrapeOptions": {"onlyMainContent": False}},
        {"query": "q", "scrape_options": {"only_main_content": False}},
    ),
    (
        "/v1/flock",
        {"urls": [PAGE], "onlyMainContent": False, "ignoreInvalidURLs": True},
        {"urls": [PAGE], "only_main_content": False, "ignore_invalid_urls": True},
    ),
]


@pytest.mark.parametrize(("path", "body", "expected"), FIRECRAWL_REQUESTS)
async def test_a_firecrawl_client_can_write_camel_case(arrived, path, body, expected):
    async with httpx.AsyncClient(base_url="http://api") as client:
        # Firecrawl's own clients add their name to each request.
        answer = await client.post(path, json={**body, "origin": "python-sdk@1"})

    assert answer.status_code == 200, answer.text
    assert arrived == [expected]


async def test_one_field_under_two_names_is_refused(arrived):
    async with httpx.AsyncClient(base_url="http://api") as client:
        answer = await client.post("/v1/crawl", json={"url": PAGE, "max_depth": 1, "maxDepth": 2})

    assert answer.status_code == 422
    assert answer.json()["detail"][0]["loc"] == ["body", "maxDepth"]
    assert arrived == []
