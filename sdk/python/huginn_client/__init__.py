"""Huginn Python SDK - async client for autonomous web scraping."""
from __future__ import annotations
import json
import os
from typing import Any, AsyncIterator
import httpx
from pydantic import BaseModel, ValidationError
from huginn.models import (
    Action, CrawlStartResponse, CrawlStatusResponse, DistillStartResponse,
    DistillStatusResponse, FlockResponse, JobStatus, MapResponse, OutputFormat,
    ScrapeOptions, ScrapeResponse, SearchOptions, SearchResponse,
)

__version__ = "1.2.0"
__all__ = [
    "HuginnClient",
    "HuginnError",
    "HuginnSync",
    "CircuitOpenError",
    "RateLimitError",
    "JobNotFoundError",
    "JobCancelledError",
]


class HuginnError(Exception):
    def __init__(self, message: str, status_code: int | None = None,
                 detail: str | None = None, response: httpx.Response | None = None,
                 error_code: str | None = None) -> None:
        self.status_code = status_code
        self.detail = detail or message
        self.response = response
        self.error_code = error_code
        super().__init__(self.detail)


class JobNotFoundError(HuginnError): pass
class JobCancelledError(HuginnError): pass


class CircuitOpenError(HuginnError):
    """Raised when a domain's circuit breaker is open."""
    pass


class RateLimitError(HuginnError):
    """Raised when the configured rate limit is exceeded."""
    pass


def _plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _body(**fields: Any) -> dict[str, Any]:
    """A request body, by the API's own field names, without the fields that were not given."""
    return {name: _plain(value) for name, value in fields.items() if value is not None}


def _json_schema(schema: type[BaseModel] | dict[str, Any] | None) -> dict[str, Any] | None:
    return schema if schema is None or isinstance(schema, dict) else schema.model_json_schema()


class _SSEEvent:
    def __init__(self, event: str, data: dict) -> None:
        self.event = event
        self.data = data


class HuginnClient:
    def __init__(self, base_url: str = "http://localhost:7432",
                 api_key: str | None = None, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key or os.getenv("HUGINN_API_KEY", "")
        self.timeout = timeout
        self._timeout = timeout  # back-compat alias
        self._client: httpx.AsyncClient | None = None

    async def close(self) -> None:
        """Close the underlying HTTP client. Safe to call multiple times."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "HuginnClient":
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        self._client = httpx.AsyncClient(
            base_url=self.base_url, headers=headers, timeout=httpx.Timeout(self._timeout))
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    @property
    def _httpx(self) -> httpx.AsyncClient:
        if self._client is None:
            raise HuginnError("Client not initialized. Use 'async with HuginnClient()'.")
        return self._client

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = self._auth_headers()
        headers.setdefault("Content-Type", "application/json")
        try:
            response = await self._httpx.request(method, path, headers=headers, **kwargs)
        except httpx.ConnectError as e:
            raise HuginnError(f"Connection failed - is Huginn running at {self.base_url}?", detail=str(e)) from e
        except httpx.TimeoutException as e:
            raise HuginnError("Request timed out.", detail=str(e)) from e
        if response.status_code >= 400:
            try:
                error_body = response.json()
                detail = error_body.get("detail", response.text)
            except Exception:
                detail = response.text
            if response.status_code == 404:
                raise JobNotFoundError(detail, status_code=404, response=response)
            raise HuginnError(detail, status_code=response.status_code, response=response)
        return response

    async def _get(self, path: str, **kwargs: Any) -> dict[str, Any]:
        return (await self._request("GET", path, **kwargs)).json()

    async def _post(self, path: str, **kwargs: Any) -> dict[str, Any]:
        return (await self._request("POST", path, **kwargs)).json()

    async def _stream_sse(self, path: str, **kwargs: Any) -> AsyncIterator[_SSEEvent]:
        headers = self._auth_headers()
        headers["Accept"] = "text/event-stream"
        headers["Cache-Control"] = "no-cache"
        try:
            async with self._httpx.stream("POST", path, headers=headers, **kwargs) as response:
                if response.status_code >= 400:
                    await response.aread()
                    try: detail = response.json().get("detail", response.text)
                    except Exception: detail = response.text
                    raise HuginnError(detail, status_code=response.status_code, response=response)
                event_type = "message"
                async for line in response.aiter_lines():
                    if not line.strip(): continue
                    if line.startswith("event:"):
                        event_type = line[6:].strip()
                    elif line.startswith("data:"):
                        data_str = line[5:].strip()
                        data = json.loads(data_str) if data_str else {}
                        yield _SSEEvent(event=event_type, data=data)
                        event_type = "message"
        except httpx.ConnectError as e:
            raise HuginnError(f"Connection failed - is Huginn running at {self.base_url}?", detail=str(e)) from e

    async def health(self) -> dict[str, Any]:
        """Check API server health. Returns {"status": "ok", "version": "1.0.0", "browser": "running"}"""
        return await self._get("/health")

    async def probe(self, url: str, formats: list[OutputFormat | str] | None = None,
                    only_main_content: bool = True, include_tags: list[str] | None = None,
                    exclude_tags: list[str] | None = None, headers: dict[str, str] | None = None,
                    wait_for: int | str | None = None, actions: list[dict | Action] | None = None,
                    timeout: int = 30000, max_retries: int = 2, scroll: bool = False,
                    render_mode: str = "auto") -> ScrapeResponse:
        """Scrape a single URL and return structured content."""
        return ScrapeResponse(**(await self._post("/v1/probe", json=_body(
            url=url, formats=formats, only_main_content=only_main_content, include_tags=include_tags,
            exclude_tags=exclude_tags, headers=headers, wait_for=wait_for, actions=actions,
            timeout=timeout, max_retries=max_retries, scroll=scroll, render_mode=render_mode,
        ))))

    async def sweep_start(self, url: str, max_depth: int | None = None, limit: int | None = None,
                          allow_backward_crawling: bool = False, allow_external_links: bool = False,
                          include_paths: list[str] | None = None, exclude_paths: list[str] | None = None,
                          scrape_options: ScrapeOptions | dict[str, Any] | None = None, stream: bool = False) -> CrawlStartResponse:
        """Start an async crawl job. Returns CrawlStartResponse with .id for polling or SSE streaming."""
        return CrawlStartResponse(**(await self._post("/v1/sweep", json=_body(
            url=url, max_depth=max_depth, limit=limit, allow_backward_crawling=allow_backward_crawling,
            allow_external_links=allow_external_links, include_paths=include_paths,
            exclude_paths=exclude_paths, scrape_options=scrape_options, stream=stream,
        ))))

    async def sweep_status(self, job_id: str) -> CrawlStatusResponse:
        """Get crawl job status and results."""
        return CrawlStatusResponse(**(await self._get(f"/v1/sweep/{job_id}")))

    async def sweep_cancel(self, job_id: str) -> dict[str, Any]:
        """Cancel a running crawl job."""
        return (await self._request("DELETE", f"/v1/sweep/{job_id}")).json()

    async def sweep_stream(self, url: str, max_depth: int | None = None, limit: int | None = None,
                           allow_backward_crawling: bool = False, allow_external_links: bool = False,
                           include_paths: list[str] | None = None, exclude_paths: list[str] | None = None,
                           scrape_options: ScrapeOptions | dict[str, Any] | None = None) -> AsyncIterator[dict[str, Any]]:
        """Crawl a site with SSE streaming - yields documents as they are scraped."""
        async for e in self._stream_sse("/v1/sweep", json=_body(
            url=url, max_depth=max_depth, limit=limit, allow_backward_crawling=allow_backward_crawling,
            allow_external_links=allow_external_links, include_paths=include_paths,
            exclude_paths=exclude_paths, scrape_options=scrape_options, stream=True,
        )):
            if e.event == "document": yield {"type": "document", "data": e.data.get("data", {})}
            elif e.event == "done": yield {"type": "done", "data": e.data.get("data", {})}
            elif e.event == "error": yield {"type": "error", "data": e.data}

    async def chart(self, url: str, search: str | None = None, include_subdomains: bool = False,
                    limit: int = 5000) -> MapResponse:
        """Fast URL discovery - returns all links without full content extraction."""
        return MapResponse(**(await self._post("/v1/chart", json=_body(
            url=url, search=search, include_subdomains=include_subdomains, limit=limit,
        ))))

    async def seek(self, query: str, search_options: SearchOptions | dict[str, Any] | None = None,
                   scrape_options: ScrapeOptions | dict[str, Any] | None = None, fallback_chain: bool = True) -> SearchResponse:
        """Search the web and scrape results.

        The engine is health-scored (latency + success) and selected by score;
        with fallback_chain=True it tries bing/duckduckgo in that score
        order until one yields results.
        """
        return SearchResponse(**(await self._post("/v1/seek", json=_body(
            query=query, search_options=search_options, scrape_options=scrape_options,
            fallback_chain=fallback_chain,
        ))))

    async def distill_start(self, urls: list[str], prompt: str | None = None,
                            schema: type[BaseModel] | dict[str, Any] | None = None,
                            system_prompt: str | None = None, format: str = "markdown",
                            mental_model: bool = True, max_retries: int = 3,
                            stream: bool = False) -> DistillStartResponse:
        """Start an async structured extraction job."""
        return DistillStartResponse(**(await self._post("/v1/distill", json=_body(
            urls=urls, prompt=prompt, schema_=_json_schema(schema), system_prompt=system_prompt,
            format=format, mental_model=mental_model, max_retries=max_retries, stream=stream,
        ))))

    async def distill_status(self, job_id: str) -> DistillStatusResponse:
        """Get extraction job status and result."""
        return DistillStatusResponse(**(await self._get(f"/v1/distill/{job_id}")))

    async def distill(self, urls: list[str], prompt: str | None = None,
                      schema: type[BaseModel] | dict[str, Any] | None = None,
                      system_prompt: str | None = None, format: str = "markdown",
                      mental_model: bool = True, max_retries: int = 3,
                      poll_interval: float = 1.0, poll_timeout: float = 300.0) -> DistillStatusResponse:
        """Extract structured data from URLs - polls until completion.

        data holds the server's whole result, with the extracted fields in data["data"]. When schema
        is a Pydantic model and those fields fit it, data is an instance of that model instead.
        """
        import asyncio
        start_resp = await self.distill_start(urls=urls, prompt=prompt, schema=schema,
            system_prompt=system_prompt, format=format, mental_model=mental_model,
            max_retries=max_retries, stream=False)
        elapsed = 0.0
        while elapsed < poll_timeout:
            await asyncio.sleep(poll_interval); elapsed += poll_interval
            status_resp = await self.distill_status(start_resp.id)
            if status_resp.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
                if isinstance(schema, type) and status_resp.data is not None:
                    try: status_resp.data = schema.model_validate(status_resp.data.get("data"))
                    except ValidationError: pass
                return status_resp
        raise HuginnError(f"distill job timed out after {poll_timeout}s", detail="Polling timeout")

    async def distill_stream(self, urls: list[str], prompt: str | None = None,
                              schema: type[BaseModel] | dict[str, Any] | None = None,
                              system_prompt: str | None = None, format: str = "markdown",
                              mental_model: bool = True, max_retries: int = 3) -> AsyncIterator[dict[str, Any]]:
        """Extract structured data with SSE streaming - yields progress events and a final done event."""
        async for e in self._stream_sse("/v1/distill", json=_body(
            urls=urls, prompt=prompt, schema_=_json_schema(schema), system_prompt=system_prompt,
            format=format, mental_model=mental_model, max_retries=max_retries, stream=True,
        )):
            yield {"type": e.event, "data": e.data}

    async def flock(self, urls: list[str], formats: list[OutputFormat | str] | None = None,
                     only_main_content: bool = True, include_tags: list[str] | None = None,
                     exclude_tags: list[str] | None = None, timeout: int = 30000,
                     ignore_invalid_urls: bool = False) -> FlockResponse:
        """Scrape multiple URLs concurrently (max 50).

        With ignore_invalid_urls, an address that is not a web address is skipped with a warning.
        """
        return FlockResponse(**(await self._post("/v1/flock", json=_body(
            urls=urls, formats=formats, only_main_content=only_main_content, include_tags=include_tags,
            exclude_tags=exclude_tags, timeout=timeout, ignore_invalid_urls=ignore_invalid_urls,
        ))))

    async def jobs_list(self, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        """List all jobs, optionally filtered by status."""
        params: dict[str, Any] = {"limit": limit}
        if status: params["status"] = status
        return await self._get("/v1/jobs", params=params)

    async def job_delete(self, job_id: str) -> dict[str, Any]:
        """Delete a job."""
        return (await self._request("DELETE", f"/v1/jobs/{job_id}")).json()


# ─── Sync wrapper ────────────────────────────────────────────────────────────

import asyncio as _asyncio  # noqa: E402  (deferred to end to keep async import optional)


class HuginnSync:
    """Synchronous wrapper for the async :class:`HuginnClient`.

    Every method is a thin sync shim that runs ``asyncio.run()`` internally.
    Use this if you don't want to write ``async/await`` code.

    Usage:
        from huginn_client import HuginnSync

        client = HuginnSync("http://localhost:7432", api_key="your-key")
        result = client.scrape("https://example.com")
        print(result.data.markdown)

        with client:
            result = client.scrape("https://example.com")

    Parameters match :class:`HuginnClient` exactly.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:7432",
        api_key: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._async = HuginnClient(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        _asyncio.run(self._async.close())

    def __enter__(self) -> "HuginnSync":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    async def __aenter__(self) -> "HuginnClient":
        # Defer to the async client for use in async contexts too
        return await self._async.__aenter__()

    async def __aexit__(self, *exc_info) -> None:
        await self._async.__aexit__(*exc_info)

    # ─── internal ──────────────────────────────────────────────────────────

    def _run(self, coro):
        """Run an async coroutine in a fresh event loop, inside the async context.

        Without this, the underlying HuginnClient's _client is None
        (it's only created on __aenter__). HuginnSync's promise is
        "you don't have to write async/await" — that includes the
        `async with` boilerplate.
        """
        async def _wrapper():
            await self._async.__aenter__()
            try:
                return await coro
            finally:
                await self._async.__aexit__(None, None, None)
        return _asyncio.run(_wrapper())

    # ─── scrape ──────────────────────────────────────────────────────────────

    def scrape(self, url: str, formats=None, **kwargs):
        """Scrape a single URL (sync).

        Alias for probe() — kept for back-compat with code that expects
        a 'scrape' method. The public SDK calls this 'probe' internally
        (matching Huginn's /v1/probe endpoint), but downstream users
        are more familiar with 'scrape' as the Firecrawl-equivalent
        method name.
        """
        return self._run(self._async.probe(url, formats, **kwargs))

    def health(self) -> dict[str, Any]:
        """Check basic health (sync)."""
        return self._run(self._async.health())

    def probe(self, url: str, formats=None, **kwargs):
        """Lightweight probe of a URL (sync)."""
        return self._run(self._async.probe(url, formats, **kwargs))

    # ─── crawl ───────────────────────────────────────────────────────────────

    def sweep_start(self, url: str, max_depth=None, limit=None, **kwargs):
        """Start an async crawl (sync)."""
        return self._run(self._async.sweep_start(url, max_depth, limit, **kwargs))

    def sweep_status(self, job_id: str):
        """Poll a crawl job (sync)."""
        return self._run(self._async.sweep_status(job_id))

    def sweep_cancel(self, job_id: str):
        """Cancel a crawl (sync)."""
        return self._run(self._async.sweep_cancel(job_id))

    def sweep_stream(self, url: str, max_depth=None, limit=None, **kwargs):
        """Stream crawl events (sync, blocks until done)."""
        async def all_events():
            return [event async for event in self._async.sweep_stream(url, max_depth, limit, **kwargs)]
        return self._run(all_events())

    # ─── map / batch ────────────────────────────────────────────────────────

    def chart(self, url: str, search=None, include_subdomains: bool = False, limit: int = 5000, **kwargs):
        """Map a site (sync)."""
        return self._run(self._async.chart(url, search, include_subdomains, limit, **kwargs))

    def flock(self, urls, formats=None, ignore_invalid_urls: bool = False, **kwargs):
        """Scrape multiple URLs (sync)."""
        return self._run(self._async.flock(urls, formats, ignore_invalid_urls=ignore_invalid_urls, **kwargs))

    # ─── extract ────────────────────────────────────────────────────────────

    def distill_start(self, urls, prompt=None, schema=None, **kwargs):
        """Start an extraction job (sync)."""
        return self._run(self._async.distill_start(urls, prompt, schema, **kwargs))

    def distill_status(self, job_id: str):
        """Poll an extraction job (sync)."""
        return self._run(self._async.distill_status(job_id))
