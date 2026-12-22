"""
Huginn API Models — Pydantic v2 schemas for all endpoints.

Firecrawl-compatible interface with Huginn extensions.
"""

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import (
    AliasChoices,
    AliasGenerator,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from .templates import list_templates

# ─── Enums ───────────────────────────────────────────────────────────────────

class ErrorCode(str, Enum):
    """Machine-readable error codes for all Huginn endpoints.

    Unlike error messages, these codes are stable across versions and
    can be used for programmatic error handling.
    """
    # Success variants
    SUCCESS = "success"

    # Client errors (4xx) — do not retry
    BAD_REQUEST = "bad_request"                   # 400
    INVALID_URL = "invalid_url"                  # 400
    MISSING_REQUIRED_FIELD = "missing_required"   # 400
    UNSUPPORTED_FORMAT = "unsupported_format"    # 400
    UNSUPPORTED_OPTION = "unsupported_option"    # 400
    VALIDATION_ERROR = "validation_error"         # 400
    UNAUTHORIZED = "unauthorized"                 # 401
    FORBIDDEN = "forbidden"                      # 403
    NOT_FOUND = "not_found"                      # 404
    RATE_LIMITED = "rate_limited"               # 429
    CONTENT_TOO_LARGE = "content_too_large"      # 413
    FILE_DOWNLOAD = "file_download"              # the address is a file to save, not a page

    # Server errors (5xx) — may retry
    TIMEOUT = "timeout"                           # 408 / 504
    CONNECTION_ERROR = "connection_error"         # 502 / 503
    UPSTREAM_ERROR = "upstream_error"            # 502
    CIRCUIT_OPEN = "circuit_open"                 # 503
    SERVICE_UNAVAILABLE = "service_unavailable"   # 503
    BROWSER_BUSY = "browser_busy"                 # Huginn's own browser is full, no site was asked
    INTERNAL_ERROR = "internal_error"            # 500

    # Scraping-specific errors
    NAVIGATION_FAILED = "navigation_failed"
    CAPTCHA_DETECTED = "captcha_detected"
    BLOCKED_BY_ROBOTS = "blocked_by_robots"
    SSL_ERROR = "ssl_error"
    INVALID_RESPONSE = "invalid_response"
    EMPTY_CONTENT = "empty_content"
    PAGE_CHANGED = "page_changed"                 # offsets belong to an older text
    PARTIAL_FAILURE = "partial_failure"           # some URLs failed
    ALL_URLS_FAILED = "all_urls_failed"

    # Job errors
    JOB_NOT_FOUND = "job_not_found"
    JOB_EXPIRED = "job_expired"

    @classmethod
    def from_http_status(cls, status: int) -> "ErrorCode":
        """Map an HTTP status code to the most appropriate ErrorCode."""
        mapping = {
            400: cls.BAD_REQUEST,
            401: cls.UNAUTHORIZED,
            403: cls.FORBIDDEN,
            404: cls.NOT_FOUND,
            408: cls.TIMEOUT,
            413: cls.CONTENT_TOO_LARGE,
            429: cls.RATE_LIMITED,
            500: cls.INTERNAL_ERROR,
            502: cls.UPSTREAM_ERROR,
            503: cls.SERVICE_UNAVAILABLE,
            504: cls.TIMEOUT,
        }
        return mapping.get(status, cls.INTERNAL_ERROR)


class OutputFormat(str, Enum):
    MARKDOWN = "markdown"
    HTML = "html"
    RAW_HTML = "raw_html"
    SCREENSHOT = "screenshot"
    LINKS = "links"
    METADATA = "metadata"
    PDF = "pdf"  # Extract text from PDF using OCR


class ActionType(str, Enum):
    CLICK = "click"
    WAIT = "wait"
    SCROLL = "scroll"
    SCREENSHOT = "screenshot"
    TYPE = "type"
    PRESS = "press"
    SELECT = "select"
    HOVER = "hover"
    WAIT_FOR_SELECTOR = "wait_for_selector"


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProxyMode(str, Enum):
    BASIC = "basic"
    STEALTH = "stealth"


# ─── Shared Models ─────────────────────────────────────────────────────────────

class RequestModel(BaseModel):
    """What a caller sends. A field Huginn does not know is an error that names it."""

    model_config = ConfigDict(extra="forbid")


class FirecrawlOptions(RequestModel):
    """Takes each field by its own name, or in camelCase as a client made for Firecrawl writes it."""

    model_config = ConfigDict(
        populate_by_name=True,
        alias_generator=AliasGenerator(
            validation_alias=lambda name: AliasChoices(name, to_camel(name))
        ),
    )


class FirecrawlRequest(FirecrawlOptions):
    """The body of a route that Firecrawl has too."""

    # Firecrawl's own clients put their name and version in every request.
    # Left out of dumps, so that it does not split the page cache.
    origin: Optional[str] = Field(
        None, exclude=True, description="The name a Firecrawl client gives itself. Has no effect."
    )


class Action(FirecrawlOptions):
    """Browser action to execute before extraction."""
    type: ActionType
    selector: Optional[str] = None
    text: Optional[str] = None
    key: Optional[str] = None  # for press, such as "Enter"
    direction: Optional[str] = "down"  # for scroll
    amount: Optional[int] = None  # pixels for scroll, ms for wait
    values: Optional[List[str]] = None  # for select (multiple options)
    timeout: Optional[int] = None  # ms for wait_for_selector


class Location(FirecrawlOptions):
    """Geographic location for proxy."""
    country: Optional[str] = None
    languages: Optional[List[str]] = None


class DistillOptions(FirecrawlOptions):
    """LLM extraction options."""

    prompt: Optional[str] = None
    schema_: Optional[Dict[str, Any]] = Field(None, validation_alias=AliasChoices("schema_", "schema"))
    system_prompt: Optional[str] = Field(None)
    examples: Optional[List[Dict[str, Any]]] = Field(
        None, max_length=3, description="Example extraction results to guide the LLM (max 3)"
    )


SKIP_TLS_VERIFICATION = (
    "Read a site whose certificate is not valid, such as a self-signed one. Only Playwright can do that, "
    'with render_mode "auto" or "full" on a server without StarSearch. StarSearch and render_mode "light" '
    "always check the certificate, and the page fails with ssl_error."
)


RENDER_MODE = (
    "What reads the page. auto and full: StarSearch when it is set up, otherwise Playwright. "
    "starsearch: StarSearch only. light: one plain HTTP request and no browser."
)


class ScrapeOptions(FirecrawlOptions):
    """Options passed to scrape during crawl."""

    formats: List[OutputFormat] = Field(default_factory=lambda: [OutputFormat.MARKDOWN])
    only_main_content: bool = Field(True)
    include_tags: Optional[List[str]] = Field(None)
    exclude_tags: Optional[List[str]] = Field(None)
    wait_for: Optional[Union[int, str]] = Field(None)
    timeout: int = 30000
    headers: Optional[Dict[str, str]] = None
    actions: Optional[List[Action]] = None
    max_retries: int = Field(2, ge=0, le=5)
    scroll: bool = Field(False, description="Auto-scroll page to load dynamic content")
    render_mode: str = Field(
        "auto",
        description=RENDER_MODE,
    )
    cookies: Optional[Dict[str, str]] = None
    location: Optional[Location] = None
    skip_tls_verification: bool = Field(False, alias="skipTlsVerification", description=SKIP_TLS_VERIFICATION)
    mobile: bool = False
    block_ads: bool = Field(False, alias="blockAds")
    remove_base64_images: bool = Field(False, alias="removeBase64Images")
    change_tracking: bool = Field(False, alias="changeTracking")


# ─── Scrape Endpoint ──────────────────────────────────────────────────────────

# A question of only spaces asks nothing, and would still start a search.
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000)]


# An empty version would read as "none given" and switch the check off.
PageVersion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class ScrapeRequest(FirecrawlRequest):
    """POST /v1/scrape request body."""

    url: str
    formats: List[OutputFormat] = Field(default_factory=lambda: [OutputFormat.MARKDOWN])
    headers: Optional[Dict[str, str]] = None
    cookies: Optional[Dict[str, str]] = Field(None, description="Cookies to set on requests")
    wait_for: Optional[Union[int, str]] = Field(None)
    actions: Optional[List[Action]] = None
    extract: Optional[DistillOptions] = None
    include_tags: Optional[List[str]] = Field(None)
    exclude_tags: Optional[List[str]] = Field(None)
    only_main_content: bool = Field(True)
    timeout: int = 30000
    proxy: Optional[ProxyMode] = None
    location: Optional[Location] = None
    # Huginn extensions
    stealth_mode: bool = Field(True)
    max_retries: int = Field(2, ge=0, le=5, description="Max retry attempts on transient errors")
    scroll: bool = Field(False, description="Auto-scroll page to load dynamic content before extraction")
    render_mode: str = Field(
        "auto",
        description=RENDER_MODE,
    )
    skip_tls_verification: bool = Field(False, alias="skipTlsVerification", description=SKIP_TLS_VERIFICATION)
    # Firecrawl parity: auto-generate a 1-2 sentence summary of the page
    summary: bool = Field(
        False,
        alias="summary",
        description="Generate a 1-2 sentence summary of the page using LLM.",
    )
    # Firecrawl parity: mobile device emulation. When True, the browser
    # is launched with a Playwright device descriptor (iPhone 13 by default)
    # so the page renders with mobile viewport, mobile UA, and touch support.
    mobile: bool = Field(
        False,
        alias="mobile",
        description="Emulate a mobile device (iPhone 13) for the scrape.",
    )
    # Firecrawl parity: block known ad network requests via Playwright
    # route interception. When True, requests to ad domains (doubleclick.net,
    # googlesyndication.com, etc.) are aborted before they reach the page.
    block_ads: bool = Field(
        False,
        alias="blockAds",
        description="Block requests to known ad network domains.",
    )
    # Firecrawl parity: strip inline base64 image data URIs from the
    # extracted markdown. Saves tokens + payload size for pages with
    # inlined SVG/data-URI images.
    remove_base64_images: bool = Field(
        False,
        alias="removeBase64Images",
        description="Strip data:image/...;base64,... URIs from extracted markdown.",
    )
    # Firecrawl parity: when True, the response includes a `change_tracking`
    # field with previous_hash, current_hash, diff, and changed flag.
    # The ChangeTracker module stores the last-seen content per URL so
    # subsequent scrapes can detect content drift.
    change_tracking: bool = Field(
        False,
        alias="changeTracking",
        description="Track content changes — response includes previous_hash, current_hash, diff.",
    )
    max_chars: Optional[int] = Field(
        None,
        ge=500,
        le=500_000,
        description="Return at most this much markdown. metadata.reading says where the next part starts.",
    )
    # Strict, because JSON true would otherwise count as 1.
    start_char: int = Field(
        0, ge=0, strict=True, description="Start of the part to return, in characters. Not with query."
    )
    page_version: Optional[PageVersion] = Field(
        None,
        description=(
            "metadata.reading.page_version of the part before this one. When the page has changed "
            "since, the answer is the error page_changed and no text."
        ),
    )
    query: Optional[Question] = Field(
        None,
        description=(
            "Return the introduction, the info table and the passages whose words fit this question. "
            "Uses max_chars, or 8000. When no word fits, the text is empty. "
            "Not with start_char."
        ),
    )
    link_text_only: bool = Field(
        False,
        description=(
            "Leave the address and the title of each link and image out of the markdown. The text of a link "
            "and the alt text of an image stay, and so do code and addresses written as <https://...>. "
            "max_chars, start_char and page_version then count that text. /v1/evidence reads pages this way."
        ),
    )

    @property
    def reads_a_part(self) -> bool:
        return (self._asks_for_a_part or self.max_chars is not None) and OutputFormat.MARKDOWN in self.formats

    @property
    def _asks_for_a_part(self) -> bool:
        return self.query is not None or self.page_version is not None or self.start_char > 0 or self.link_text_only

    @model_validator(mode="after")
    def _one_way_to_read(self) -> "ScrapeRequest":
        if self.query is not None and self.start_char:
            raise ValueError("Use start_char or query, not both")
        # max_chars alone is only a limit, and clients send it with every request.
        if self._asks_for_a_part and OutputFormat.MARKDOWN not in self.formats:
            raise ValueError("start_char, page_version, query and link_text_only need the markdown format")
        return self


class ScrapeData(BaseModel):
    """Scrape result data."""

    markdown: Optional[str] = None
    html: Optional[str] = None
    raw_html: Optional[str] = Field(None)
    screenshot: Optional[str] = None  # base64
    links: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None
    extract: Optional[Dict[str, Any]] = None
    pdf_text: Optional[str] = None
    # Firecrawl parity: change tracking result (when changeTracking=True).
    # Contains {previous_hash, current_hash, diff, changed} when populated.
    change_tracking: Optional[Dict[str, Any]] = Field(
        None,
        description="Change tracking result: {previous_hash, current_hash, diff, changed}.",
    )


class ScrapeResponse(BaseModel):
    """POST /v1/scrape response."""
    success: bool
    data: Optional[ScrapeData] = None
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None, description="Machine-readable error code")
    retryable: Optional[bool] = Field(
        None, description="false when the actions may have been done, so that a repeat can do them twice. Otherwise not given"
    )
    cached: bool = Field(False, description="Whether result was served from cache")
    warnings: Optional[List[str]] = Field(default_factory=list)
    # Firecrawl parity: LLM-generated 1-2 sentence summary of the page
    summary: Optional[str] = Field(None, description="Auto-generated 1-2 sentence summary")
    # For Huginn alone. False when a timeout was spent in Huginn's own line for the site.
    _site_was_asked: bool = PrivateAttr(default=True)


# ─── Crawl Endpoint ───────────────────────────────────────────────────────────

class CrawlRequest(FirecrawlRequest):
    """POST /v1/crawl request body."""

    url: str
    max_depth: Optional[int] = Field(None, ge=0, description="How many links away from the start page. 0 is the start page alone.")
    limit: Optional[int] = Field(None, ge=1, description="The most pages to return.")
    allow_backward_crawling: bool = Field(False)
    allow_external_links: bool = Field(False)
    include_paths: Optional[List[str]] = Field(None)
    exclude_paths: Optional[List[str]] = Field(None)
    scrape_options: Optional[ScrapeOptions] = Field(None)
    ignore_robots: bool = Field(False, description="Skip robots.txt checks when True")
    stream: bool = Field(False)
    format: str = Field("json", description="Response format: json (default), jsonl (NDJSON stream), sse (Server-Sent Events)")
    webhook_url: Optional[str] = Field(None, description="URL to POST job completion/failure notifications")
    # Firecrawl parity: per-job maxConcurrency. When set, overrides the
    # global _config.crawl.concurrency for this specific crawl. Useful for
    # one-off fast scrapes (high concurrency) or slow / careful scrapes
    # (low concurrency).
    max_concurrency: Optional[int] = Field(
        None,
        alias="maxConcurrency",
        ge=1,
        le=100,
        description="Per-job override of crawl concurrency (1-100).",
    )


class CrawlStartResponse(BaseModel):
    """POST /v1/crawl response (async job started)."""
    success: bool
    id: str
    url: Optional[str] = None
    error: Optional[str] = None


class JobCancelResponse(BaseModel):
    """The answer to a cancel, of a crawl or of a batch."""
    success: bool
    id: str
    status: JobStatus = Field(description="How the job ended. A job that was over before the cancel keeps its state and result.")


class CrawlStatusResponse(BaseModel):
    """GET /v1/crawl/{id} response."""

    success: bool
    status: JobStatus
    completed: int = 0
    total: Optional[int] = None
    expires_at: Optional[datetime] = Field(None)
    data: Optional[List[ScrapeData]] = None
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None, description="Machine-readable error code")
    warnings: Optional[List[str]] = Field(default_factory=list,
        description="Non-fatal warnings (e.g. some URLs failed when partial=True)")
    partial: Optional[bool] = Field(False,
        description="True when some URLs failed but partial results are returned")


# ─── Map Endpoint ─────────────────────────────────────────────────────────────

class MapRequest(FirecrawlRequest):
    """POST /v1/map request body."""

    url: str
    search: Optional[str] = None
    include_subdomains: bool = Field(False, description='Include subdomains. "www." always belongs to the site')
    limit: int = 5000
    # Firecrawl parity: sitemap mode.
    #   "include" (default) — discover URLs from sitemap.xml + crawl from the page
    #   "skip"              — ignore sitemap.xml, only crawl from the page
    #   "only"              — return ONLY sitemap.xml URLs, no page crawling
    sitemap: Optional[str] = Field(
        "include",
        description='Sitemap mode: "include" (default), "skip", or "only".',
    )


class MapResponse(BaseModel):
    """POST /v1/map response."""
    success: bool
    links: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list, description="What could not be read, when the list is not whole")
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None)


class PageNode(BaseModel):
    """A single page in a crawl graph."""
    url: str
    title: Optional[str] = None
    status_code: Optional[int] = None
    content_type: Optional[str] = None
    depth: int = 0  # BFS distance from start_url


class PageEdge(BaseModel):
    """A directed link between two pages."""
    source: str
    target: str


class CrawlGraph(BaseModel):
    """Directed graph of discovered pages and their interconnections."""
    nodes: List[PageNode] = Field(default_factory=list)
    edges: List[PageEdge] = Field(default_factory=list)
    start_url: str
    total_discovered: int = 0
    total_crawled: int = 0


class GraphRequest(RequestModel):
    """POST /v1/graph request body — BFS site graph mapping."""
    url: str
    include_subdomains: bool = Field(False)
    limit: int = Field(500, ge=1, le=5000)
    max_depth: int = Field(3, ge=1, le=10, description="BFS depth limit")


class GraphResponse(BaseModel):
    """POST /v1/graph response."""
    success: bool
    data: Optional[CrawlGraph] = None
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None)


# ─── Distill Endpoint ─────────────────────────────────────────────────────────

class DistillRequest(FirecrawlRequest):
    """POST /v1/distill request body — structured data extraction from URLs."""

    urls: List[str] = Field(default_factory=list)
    prompt: Optional[str] = None
    schema_: Optional[Dict[str, Any]] = Field(
        None,
        validation_alias=AliasChoices("schema_", "schema"),
        description="JSON schema for structured extraction. The name schema works too.",
    )
    system_prompt: Optional[str] = Field(None, description="Custom system prompt for LLM")
    examples: Optional[List[Dict[str, Any]]] = Field(
        None, max_length=3, description="Example extraction results to guide the LLM (max 3)"
    )
    format: str = Field("markdown", description="`text` without a schema gives `{\"text\": ...}`. Everything else gives a JSON object")
    # Huginn extensions
    mental_model: bool = Field(True, description="Use DOM mental model for better extraction")
    max_retries: int = Field(3, ge=0, le=5, description="Max extraction retry attempts")
    stream: bool = Field(False)
    webhook_url: Optional[str] = Field(None, description="URL to POST job completion/failure notifications")
    template: Optional[str] = Field(None, description="Use a built-in template: product, article, job_posting, real_estate, person, event, review, faq, recipe, research_paper")

    @field_validator("urls")
    @classmethod
    def validate_urls(cls, v):
        if not v:
            raise ValueError("urls must contain at least one URL")
        return v

    @field_validator("template")
    @classmethod
    def validate_template(cls, v):
        if v is not None and v not in list_templates():
            raise ValueError(f"Unknown template '{v}'. Available: {', '.join(list_templates())}")
        return v

    @field_validator("format")
    @classmethod
    def validate_format(cls, v):
        allowed = {"text", "markdown", "json"}
        if v.lower() not in allowed:
            raise ValueError(f"format must be one of {allowed}, got '{v}'")
        return v.lower()


class DistillStartResponse(BaseModel):
    """POST /v1/distill response (async job started)."""

    success: bool
    id: str
    error: Optional[str] = None


class DistillStatusResponse(BaseModel):
    """GET /v1/distill/{id} response."""

    success: bool
    status: JobStatus
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None)
    warnings: Optional[List[str]] = Field(default_factory=list)

# ─── SSE Streaming Responses ─────────────────────────────────────────────────

class StreamCrawlResponse(BaseModel):
    """SSE event payload for crawl document/done events."""
    type: str  # "document" or "done"
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class StreamDistillResponse(BaseModel):
    """SSE event payload for extract progress/done events."""
    type: str  # "progress" or "done"
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class SearchOptions(FirecrawlOptions):
    """Search-specific options."""

    limit: int = 5
    tbs: Optional[str] = Field(
        None,
        description=(
            "Time range: day, week, month, year, their Google forms such as qdr:w, or "
            "2026-01-01..2026-01-31. metadata.ignored_filters says when the engine cannot keep to it. "
            "When an automatic search finds nothing, that list is empty and each of "
            "metadata.attempts has its own."
        ),
    )
    country: Optional[str] = Field(
        None, description="Two-letter code of the country whose results come first, such as de."
    )
    language: Optional[str] = Field(
        None, description="Language code, such as fr. Works only with a country where the engine offers it."
    )
    engine: Literal["auto", "bing", "brave", "duckduckgo"] = Field(
        "auto",
        description=(
            "StarSearch-rendered engine. 'auto' selects bing or duckduckgo by live health score; "
            "an explicit engine fails closed without silently changing destinations."
        ),
    )


class SearchRequest(FirecrawlRequest):
    """POST /v1/search request body."""

    query: str
    limit: Optional[int] = Field(None, ge=1, le=100)
    search_options: Optional[SearchOptions] = Field(None)
    scrape_options: Optional[ScrapeOptions] = Field(None)
    # Huginn extension
    fallback_chain: bool = Field(
        True,
        description="In auto mode, try the next healthy StarSearch-rendered engine on failure.",
    )
    scrape_results: bool = Field(True)   # Whether to scrape result URLs (disable for fast search-only)


class SearchResultItem(BaseModel):
    """Single search result with scraped content."""
    markdown: Optional[str] = None
    html: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = Field(
        None,
        description="What the engine and the page say. When the page could not be read: error and error_code, "
        "and status_code and blocked_by when they are known. retryable is false when the actions of scrape_options may have been done.",
    )


class SearchEngineError(BaseModel):
    """Machine-readable failure from one rendered search-engine attempt."""

    code: str
    message: str
    retryable: bool = True
    retry_after_seconds: Optional[int] = Field(None, description="When to try again, if that is known.")


class IgnoredSearchFilter(BaseModel):
    """A filter the caller asked for that the results do not keep to, and why."""

    name: Literal["country", "language", "time_range"]
    value: str
    reason: str


class SearchEngineAttempt(BaseModel):
    """One engine decision or execution in the search fallback chain."""

    engine: Literal["bing", "brave", "duckduckgo"]
    status: Literal["success", "empty", "error", "circuit_open", "busy"] = Field(
        description="'circuit_open' and 'busy' mean that the engine was not asked."
    )
    latency_ms: int = Field(0, ge=0)
    result_count: int = Field(0, ge=0)
    cached: bool = Field(False, description="The engine gave this answer a moment ago and was not asked again.")
    ignored_filters: List[IgnoredSearchFilter] = Field(
        default_factory=list, description="Filters this engine was asked without, because it cannot keep to them."
    )
    error: Optional[SearchEngineError] = None


class SearchEngineHealth(BaseModel):
    """Process-local health used for automatic engine selection."""

    status: Literal["healthy", "degraded", "open", "untried"]
    score: float
    attempts: int = Field(0, ge=0)
    successes: int = Field(0, ge=0)
    consecutive_failures: int = Field(0, ge=0)
    latency_ema_ms: float = Field(ge=0)
    circuit_open_for_seconds: float = Field(0, ge=0)
    last_error_code: Optional[str] = None


class SearchMetadata(BaseModel):
    """Selection and health evidence for a StarSearch-rendered search."""

    selected_engine: Optional[Literal["bing", "brave", "duckduckgo"]] = None
    render_mode: Literal["starsearch"] = "starsearch"
    fallback_used: bool = False
    low_relevance: bool = Field(
        False, description="No engine gave results that fit the question. These are the best there were."
    )
    cached: bool = Field(False, description="The same search was just made, so its answer is served again.")
    cached_age_seconds: Optional[int] = Field(None, description="How old a cached answer is.")
    applied_filters: List[Literal["country", "language", "time_range"]] = Field(
        default_factory=list,
        description="Filters the selected engine was given, or the named one when it found nothing.",
    )
    ignored_filters: List[IgnoredSearchFilter] = Field(
        default_factory=list,
        description=(
            "Filters that engine cannot keep to. Empty when an automatic search found nothing: "
            "each attempt then lists its own."
        ),
    )
    attempts: List[SearchEngineAttempt] = Field(default_factory=list)
    engines: Dict[str, SearchEngineHealth] = Field(default_factory=dict)


class SearchEngineHealthResponse(BaseModel):
    """GET /v1/search/engines response."""

    success: bool = True
    render_mode: Literal["starsearch"] = "starsearch"
    engines: Dict[str, SearchEngineHealth] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    """POST /v1/search response."""
    success: bool
    data: List[SearchResultItem] = Field(default_factory=list)
    error: Optional[str] = None
    error_code: Optional[str] = Field(
        None, description="search_busy means that other searches are ahead in the queue, and browser_busy "
        "that Huginn's own browser is full: see retry_after_seconds."
    )
    retry_after_seconds: Optional[int] = Field(None, description="When to try again, if that is known.")
    metadata: Optional[SearchMetadata] = None



# ─── Batch Scrape Endpoint ─────────────────────────────────────────────────────

class FlockRequest(FirecrawlRequest):
    """POST /v1/batch/scrape request body."""

    urls: List[str] = Field(..., min_length=1, max_length=50)
    formats: List[OutputFormat] = Field(default_factory=lambda: [OutputFormat.MARKDOWN])
    only_main_content: bool = Field(True)
    include_tags: Optional[List[str]] = Field(None)
    exclude_tags: Optional[List[str]] = Field(None)
    timeout: int = 30000
    webhook_url: Optional[str] = Field(None, description="URL to POST job completion/failure notifications")
    # Firecrawl parity: when True, invalid URLs (bad scheme, missing host, etc.)
    # are skipped with a warning instead of failing the entire batch.
    ignore_invalid_urls: bool = Field(
        False,
        alias="ignoreInvalidURLs",
        description="Skip invalid URLs (bad scheme, missing host) with a warning instead of failing.",
    )




class FlockResultItem(BaseModel):
    """Single result in a batch scrape response."""

    url: str
    success: bool
    data: Optional[ScrapeData] = None
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None, description="Machine-readable error code")
    cached: bool = Field(False, description="Whether result was served from cache")


class FlockResponse(BaseModel):
    """POST /v1/batch/scrape response."""
    success: bool
    data: List[FlockResultItem] = Field(default_factory=list)
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = Field(None)
    partial: bool = Field(False,
        description="True when some URLs failed but partial results are returned")
    warnings: Optional[List[str]] = Field(default_factory=list)


class FlockStartResponse(BaseModel):
    """POST /v1/batch/scrape response (async job started)."""

    success: bool
    id: str
    url: str = Field(description="Where to read the job")


class FlockStatusResponse(BaseModel):
    """GET /v1/batch/scrape/{id} response."""

    success: bool
    id: str
    status: JobStatus
    completed: int = 0
    total: Optional[int] = None
    data: Optional[List[FlockResultItem]] = None
    partial: bool = Field(False, description="True when some URLs failed but partial results are returned")
    error: Optional[str] = None


# ─── Job Management ──────────────────────────────────────────────────────────

class JobInfo(BaseModel):
    """A stored job, as GET /v1/jobs lists it. The times are ISO 8601 text."""

    id: str
    type: str = Field(description="sweep, extract or flock")
    status: JobStatus
    request_json: str = Field(description="The request that started the job, as JSON text")
    result_json: Optional[str] = Field(None, description="What the job gave, as JSON text")
    error: Optional[str] = None
    created_at: str
    updated_at: str
    expires_at: Optional[str] = None
    completed: int = 0
    total: Optional[int] = None


class JobListResponse(BaseModel):
    """GET /v1/jobs response."""

    success: bool
    jobs: List[JobInfo]


class SuccessResponse(BaseModel):
    """The answer of a route that changes something and has nothing more to say."""

    success: bool


# ─── Schedule Model ─────────────────────────────────────────────────────────────

class ScheduleStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    RUNNING = "running"
    FAILED = "failed"


class Schedule(BaseModel):

    """ORM-style model for a persisted schedule (DB row)."""

    id: str
    name: str
    job_type: str
    request_json: str
    cron: Optional[str] = None
    interval_seconds: Optional[int] = None
    enabled: bool = True
    webhook_url: Optional[str] = None
    created_at: Optional[datetime] = None
    last_run: Optional[datetime] = None
    next_run: Optional[datetime] = None

    @property
    def status(self) -> str:
        if not self.enabled:
            return "paused"
        return "active"


class ScheduleRequest(RequestModel):
    """POST /v1/schedule request body."""

    name: str = Field(..., description="Human-readable name for this schedule")
    job_type: str = Field(..., description="Type of job: sweep (or crawl), distill, or flock")
    cron: Optional[str] = Field(None, description="Cron expression (e.g. '0 9 * * *' for daily at 9am)")
    interval_seconds: Optional[int] = Field(None, description="Run every N seconds (alternative to cron)")
    request: Dict[str, Any] = Field(..., description="The body of that job's own request. An unknown or wrong field is refused.")
    webhook_url: Optional[str] = Field(None, description="URL to POST when scheduled job fires")
    enabled: bool = Field(True)


class ScheduleResponse(BaseModel):
    """Schedule response model."""

    id: str
    name: str
    job_type: str
    cron: Optional[str] = None
    interval_seconds: Optional[int] = None
    request_json: str
    webhook_url: Optional[str] = None
    enabled: bool
    status: str = "active"
    created_at: Optional[datetime] = None
    last_run: Optional[datetime] = None
    next_run: Optional[datetime] = None
    last_job_id: Optional[str] = Field(None, description="The job that the last run started. Empty when it could not start one.")
    last_error: Optional[str] = Field(None, description="Why the last run failed. Empty when it did not, or has not ended.")


# ─── Research Endpoint ───────────────────────────────────────────────────────────

class EvidenceRequest(RequestModel):
    """POST /v1/evidence request body."""

    query: Question = Field(..., description="The question to find evidence for.")
    urls: Optional[List[str]] = Field(
        None,
        min_length=1,
        max_length=20,
        description="Read each of these pages, at most 20, and do not search. max_sources does not apply.",
    )
    # Strict, because JSON true would otherwise count as 1.
    max_sources: int = Field(
        5, ge=1, le=10, strict=True, description="How many readable pages to return from a search. Does not limit urls."
    )
    chars_per_source: int = Field(
        5_000, ge=500, le=20_000, description="The size of the text of one page. Link addresses are left out, so they take no room."
    )
    timeout_per_page: int = Field(20_000, ge=1_000, le=120_000, description="Milliseconds.")
    engine: Literal["auto", "bing", "brave", "duckduckgo"] = "auto"


class EvidenceSource(BaseModel):
    """A page that was read, with the text that fits the question."""

    url: str
    title: str = ""
    text: str = Field(
        description=(
            'Quoted passages in page order, with "[...]" where text was left out. A link is given as its text, '
            "and an image as its alt text, without the address and the title."
        )
    )
    passages: List[Dict[str, Any]] = Field(default_factory=list)
    page_version: Optional[str] = Field(
        None,
        description=(
            "Send it to /v1/scrape with a start_char from passages and link_text_only: true, "
            "to read on from the same text."
        ),
    )
    cached: bool = False


class SkippedSource(BaseModel):
    """A page that gave no evidence, and why."""

    url: str
    reason: str


class EvidenceResponse(BaseModel):
    """POST /v1/evidence response."""

    success: bool
    query: str
    sources: List[EvidenceSource] = Field(default_factory=list)
    skipped: List[SkippedSource] = Field(default_factory=list)
    searched: Optional[Literal["web", "official_sources"]] = Field(
        None, description="Where was searched last. Empty when the caller named the pages."
    )
    search_cached: bool = Field(False, description="The same search was just made, so its results were used again.")
    warnings: List[str] = Field(
        default_factory=list,
        description=(
            "What is missing although the call succeeded: that no web search was used and what was searched instead, "
            "or an official source that failed."
        ),
    )
    error: Optional[str] = None
    error_code: Optional[str] = None
    retry_after_seconds: Optional[int] = Field(
        None, description="When to try again, if that is known. Beside a success: when web search can be tried again."
    )


class ResearchRequest(RequestModel):
    """POST /v1/research request."""
    query: str = Field(..., description="The research question or topic")
    depth: int = Field(3, ge=1, le=5, description="Rounds of searching and reading")
    max_sources: int = Field(20, ge=1, le=100, description="Most pages to read, the given ones included")
    target_length: Literal["brief", "standard", "comprehensive"] = Field(
        "standard", description="About 500, 1500 or 4000 words"
    )
    background_questions: Optional[List[str]] = Field(
        None, description="Specific sub-questions to investigate"
    )
    urls: Optional[List[str]] = Field(
        default_factory=list,
        description="The pages to read. With these nothing is searched, and there is one round",
    )


class ResearchCitation(BaseModel):
    """A source citation in research response."""
    url: str
    title: str
    domain: str
    quote: str
    relevance_score: float
    timestamp: str
    accessed_at: datetime


class ResearchFinding(BaseModel):
    """A discrete finding from research."""
    topic: str
    claim: str
    supporting_citations: List[ResearchCitation]
    confidence: float
    contradicts: Optional[str] = None
    needs_verification: bool = False
    verified: bool = False


class ResearchResponse(BaseModel):
    """POST /v1/research response."""
    success: bool
    query: Optional[str] = None
    summary: Optional[str] = None
    report: Optional[str] = None
    findings: List[ResearchFinding] = Field(default_factory=list)
    citations: List[ResearchCitation] = Field(default_factory=list)
    confidence: float = 0.0
    sources_consulted: int = 0
    research_duration_seconds: float = 0.0
    depth_achieved: int = 0
    warnings: List[str] = Field(default_factory=list)
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = None


# ─── Browser Sessions ────────────────────────────────────────────────────────

# The keys that a browser session can press, by their names in a page's keyboard events.
NamedKey = Literal["Enter", "Tab", "Escape", "Backspace", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]


class BrowserCommand(str, Enum):
    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    PRESS = "press"
    SCROLL = "scroll"
    HOVER = "hover"
    WAIT_FOR = "wait_for"
    SCREENSHOT = "screenshot"
    GET_CONTENT = "get_content"
    EVALUATE = "evaluate"
    GET_COOKIES = "get_cookies"
    SET_COOKIES = "set_cookies"
    GO_BACK = "go_back"
    GO_FORWARD = "go_forward"


class BrowserContextMode(str, Enum):
    OPEN_EXISTING = "open_existing"
    CREATE_NEW = "create_new"
    OPEN_OR_CREATE = "open_or_create"


class BrowserSessionCreateRequest(RequestModel):
    locale: str = Field("en-US", min_length=2, max_length=32)
    human_level: int = Field(1, ge=0, le=3)
    max_idle_s: int = Field(900, ge=30, le=3600)
    allowed_domains: List[str] = Field(default_factory=list, max_length=100)
    allow_internal_network: bool = False
    allow_evaluate: bool = False
    allow_cookie_access: bool = False
    allow_downloads: bool = Field(
        False,
        description=(
            "Let the browser keep files a page downloads, for the downloads routes. "
            "Needs Huginn API authentication to be configured."
        ),
    )
    proxy: Optional[str] = Field(None, max_length=2048)
    context_id: Optional[str] = Field(
        None,
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$",
        description=(
            "Host-local persistent StarSearch context. Persistent context operations "
            "require Huginn API authentication to be configured."
        ),
    )
    context_mode: BrowserContextMode = BrowserContextMode.OPEN_OR_CREATE


class BrowserSessionCommandRequest(RequestModel):
    command: BrowserCommand
    url: Optional[str] = Field(None, max_length=8192)
    selector: Optional[str] = Field(None, max_length=4096)
    text: Optional[str] = Field(None, max_length=200_000)
    script: Optional[str] = Field(None, max_length=200_000)
    key: Optional[NamedKey] = Field(None, description="The key for the command press.")
    direction: str = Field("down", pattern="^(up|down|left|right)$")
    amount: int = Field(300, ge=0, le=100_000)
    timeout_s: int = Field(30, ge=1, le=300)
    human: bool = True
    cookies: Optional[List[Dict[str, Any]]] = Field(None, max_length=200)


class BrowserSessionContext(BaseModel):
    context_id: str
    id: str = Field(
        description="Deprecated compatibility alias for context_id",
        deprecated=True,
    )
    persistent: Literal[True] = True
    created: Optional[bool] = None
    scope: Literal["host"] = "host"
    profile_persistent: Literal[True] = True
    runtime_restart_survival: Literal[False] = False


class BrowserEgressDescriptor(BaseModel):
    """StarSearch's authoritative per-session socket routing contract."""

    gateway_enforced: Literal[True] = True
    mode: Literal["direct", "upstream"]
    upstream_scheme: Optional[Literal["http", "https", "socks5"]] = None
    upstream_identity: Optional[str] = Field(
        None,
        pattern=r"^[0-9a-f]{64}$",
        description="Password-free opaque routing identity for configured upstream egress",
    )
    resolution: Literal["local_frozen"] = "local_frozen"


class BrowserSessionResponse(BaseModel):
    success: bool = True
    id: str
    status: Literal["active", "close_failed", "interrupted", "runtime_unreachable"]
    created_at: datetime
    last_active_at: datetime
    expires_at: datetime
    locale: str
    human_level: int
    allowed_domains: List[str] = Field(default_factory=list)
    allow_internal_network: bool = False
    allow_evaluate: bool = False
    allow_cookie_access: bool = False
    allow_downloads: bool = False
    proxy_configured: bool = False
    egress: BrowserEgressDescriptor
    context: Optional[BrowserSessionContext] = None
    warning: Optional[str] = None
    daemon_instance_id: Optional[str] = None


class BrowserSessionListResponse(BaseModel):
    success: bool = True
    sessions: List[BrowserSessionResponse] = Field(default_factory=list)
    daemon: Dict[str, Any] = Field(default_factory=dict)


class BrowserSessionCommandResponse(BaseModel):
    success: bool = True
    id: str
    command: BrowserCommand
    result: Any = Field(
        None,
        description=(
            "What StarSearch answered. A navigate to a file, in a session with downloads on, "
            "has download.began and no url: the downloads that began in the tab right after "
            "the visit, each with its id and suggested_filename. The list says what began, "
            "not which download the visit started: a script on the page can add to it. "
            "suggested_filename is text from a page."
        ),
    )
    security: Dict[str, Any] = Field(default_factory=dict)


class BrowserDownload(BaseModel):
    """One download in a session's folder, named by the id Chromium gave it."""

    id: str = Field(description="The download's id: pass it to the file route as download_id")
    size: int = Field(ge=0, description="The file's bytes, or what has arrived so far")
    complete: bool = Field(
        description="True once the file is finished and kept. Only then can it be fetched"
    )


class BrowserDownloadListResponse(BaseModel):
    success: bool = True
    id: str
    downloads: List[BrowserDownload] = Field(default_factory=list)


class BrowserSessionCloseResponse(BaseModel):
    success: bool = True
    id: str
    status: Literal["closed", "closed_with_warnings", "already_closed"]
    warnings: List[str] = Field(default_factory=list)


class BrowserContextResponse(BaseModel):
    context_id: str
    name: str = Field(
        description="Deprecated compatibility alias for context_id",
        deprecated=True,
    )
    created_at: datetime
    last_opened_at: datetime
    locale: str
    profile_persistent: Literal[True] = True
    runtime_restart_survival: Literal[False] = False
    scope: Literal["host"] = "host"
    active: bool = False
    active_session_id: Optional[str] = None
    quarantined: bool = Field(
        False,
        description=(
            "Fail-closed marker set when Chromium termination could not be confirmed; "
            "the context cannot be reopened or deleted automatically"
        ),
    )
    quarantine: Optional[Dict[str, Any]] = None
    idle_seconds: int = Field(0, ge=0)
    retention_expires_at: Optional[datetime] = None
    retention_expired: bool = False
    prune_eligible: bool = False


class BrowserContextListResponse(BaseModel):
    success: bool = True
    contexts: List[BrowserContextResponse] = Field(default_factory=list)


class BrowserContextDeleteResponse(BaseModel):
    success: bool = True
    context_id: str
    name: str = Field(
        description="Deprecated compatibility alias for context_id",
        deprecated=True,
    )
    status: Literal["deleted"] = "deleted"


class BrowserContextPruneRequest(RequestModel):
    dry_run: bool = Field(
        True,
        description="Safe default: report eligible inactive contexts without deleting them",
    )


class BrowserContextPruneCandidate(BaseModel):
    name: str
    last_opened_at: datetime
    reasons: List[str] = Field(default_factory=list)


class BrowserContextPruneResponse(BaseModel):
    success: bool = True
    dry_run: bool
    total_before: int = Field(ge=0)
    total_after: int = Field(ge=0)
    max_contexts: int = Field(ge=1)
    retention_seconds: int = Field(ge=0)
    candidates: List[BrowserContextPruneCandidate] = Field(default_factory=list)
    deleted: List[str] = Field(default_factory=list)
    protected_active: List[str] = Field(default_factory=list)
    protected_quarantined: List[str] = Field(default_factory=list)
    remaining_over_limit: int = Field(ge=0)


class BrowserContextRecoverRequest(RequestModel):
    confirm: bool = Field(
        False,
        description="Must be true; recovery performs daemon-side process and profile-lock checks",
    )


class BrowserContextRecoverResponse(BaseModel):
    success: bool = True
    context_id: str
    name: str
    recovered: Literal[True] = True
    stale_profile_locks_removed: List[str] = Field(default_factory=list)


# ─── Page Watch / Change Detection ─────────────────────────────────────────────

class WatchRequest(RequestModel):
    """POST /v1/watch request."""
    url: str = Field(..., description="URL to watch for changes")
    selectors: Optional[List[str]] = Field(
        None,
        description="CSS selectors of the parts to watch (default: the main content). "
                    "Left out for a page that is already watched, its selectors stay; [] ends them",
    )
    webhook_url: Optional[str] = Field(
        None, description="Webhook URL to fire when content changes"
    )
    check_interval_seconds: int = Field(
        3600, ge=60, le=604800,
        description="How often to check for changes (default: 1 hour)"
    )


class WatchSnapshot(BaseModel):
    """A point-in-time snapshot of a watched page."""
    content_hash: str
    detected_changes: Optional[List[str]] = None
    created_at: datetime


class WatchResponse(BaseModel):
    """POST /v1/watch response."""
    success: bool
    url: str
    domain: str
    content_hash: str
    change_count: int = 0
    last_check: Optional[datetime] = None
    last_change: Optional[datetime] = None
    changes: Optional[List[str]] = Field(None, description="What was added and removed, when the page changed")
    message: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[ErrorCode] = None


class WatchStatusResponse(BaseModel):
    """GET /v1/watch/{url} response."""
    success: bool
    url: str
    domain: str
    enabled: bool
    webhook_url: Optional[str] = None
    selectors: List[str]
    snapshot_count: int
    change_count: int
    last_check: Optional[datetime] = None
    last_change: Optional[datetime] = None
    last_error: Optional[str] = Field(
        None, description="Why the newest check could not read the page. Such a check is not a change"
    )
    last_error_at: Optional[datetime] = None
    latest_hash: Optional[str] = None
    history: List[WatchSnapshot] = Field(default_factory=list)
    error: Optional[str] = None


class UnwatchResponse(BaseModel):
    """DELETE /v1/watch/{url} response."""

    success: bool
    url: str


class WatchedPage(BaseModel):
    """One page in GET /v1/watches. The times are ISO 8601 text."""

    url: str
    domain: str
    snapshot_count: int
    webhook_url: Optional[str] = None
    selectors: List[str]
    last_check: Optional[str] = None
    last_change: Optional[str] = None
    last_error: Optional[str] = None
    last_error_at: Optional[str] = None
    change_count: int
    enabled: bool
    created_at: str
    latest_hash: Optional[str] = None


class WatchListResponse(BaseModel):
    """GET /v1/watches response."""

    success: bool
    count: int
    watches: List[WatchedPage]


# ─── Health ──────────────────────────────────────────────────────────────────

class DomainCircuitCounts(BaseModel):
    """How many hosts have a circuit, without their names."""

    tracked: int
    open: int
    half_open: int


class HealthResponse(BaseModel):
    """GET /health response."""

    status: Literal["ok", "degraded"]
    version: str
    browser: Literal["running", "stopped"]
    scheduler: Literal["running", "stopped"]
    starsearch: Dict[str, Any]
    egress: Dict[str, Any]
    domain_circuits: DomainCircuitCounts


class DomainCircuit(BaseModel):
    """The circuit of one host. Its two `_time` fields are seconds on the server's own clock, not dates."""

    state: Literal["closed", "open", "half_open"]
    refusing_requests: bool
    consecutive_failures: int
    total_failures: int
    total_successes: int
    last_failure_time: float
    last_success_time: float
    retry_after_seconds: float


class DetailedHealthResponse(BaseModel):
    """GET /health/detailed response."""

    status: Literal["ok"]
    version: str
    browser: Literal["running", "stopped"]
    scheduler: Literal["running", "stopped"]
    circuit_breaker: Dict[str, DomainCircuit]
    cache: Dict[str, Any]
    starsearch: Dict[str, Any]
    egress: Dict[str, Any]


class ReadinessResponse(BaseModel):
    """GET /health/ready response."""

    ready: Literal[True]
    starsearch: Dict[str, Any]
    egress: Dict[str, Any]


class LivenessResponse(BaseModel):
    """GET /health/live response."""

    alive: Literal[True]


class RefusingDomain(BaseModel):
    """A host Huginn does not ask for now."""

    domain: str
    state: Literal["open", "half_open"]
    retry_after_seconds: float


class CircuitBreakersResponse(BaseModel):
    """GET /v1/circuit-breakers response."""

    success: bool
    open: List[RefusingDomain]
    domains: Dict[str, DomainCircuit]


class CircuitResetResponse(BaseModel):
    """POST /v1/circuit-breakers/reset response."""

    success: bool
    reset: List[str] = Field(description="The hosts whose circuit was cleared")


class EndpointStats(BaseModel):
    """One endpoint in GET /v1/metrics."""

    count: int
    avg_latency_ms: float
    success_rate: float


# ─── Templates ───────────────────────────────────────────────────────────────

class TemplateInfo(BaseModel):
    """An extraction template."""

    # "schema" is a method of BaseModel, so the field needs another name here.
    schema_: Dict[str, Any] = Field(alias="schema")
    name: str
    description: str
    fields_guide: Dict[str, str]
    max_page_chars: int


class TemplateListResponse(BaseModel):
    """GET /v1/templates response."""

    success: bool
    templates: List[TemplateInfo]
    count: int


class TemplateResponse(TemplateInfo):
    """GET /v1/templates/{name} response."""

    success: bool
    system_prompt: str


# ─── Research Memory ─────────────────────────────────────────────────────────

class MemoryItem(BaseModel):
    """One remembered text that is near the question."""

    id: str
    text: str
    metadata: Optional[Dict[str, Any]] = None
    distance: float
    relevance: float


class MemoryQueryResponse(BaseModel):
    """GET /v1/memory/query response."""

    success: bool
    query: str
    count: int
    results: List[MemoryItem]


class MemoryReportsResponse(BaseModel):
    """GET /v1/memory/reports response."""

    success: bool
    reports: List[Dict[str, Any]]
    count: int


class MemoryDeleteResponse(BaseModel):
    """DELETE /v1/memory/reports/{id} response."""

    success: bool
    id: str
    deleted: int = Field(description="How many texts the report had in the memory")


class RelatedTopicsResponse(BaseModel):
    """GET /v1/memory/related response."""

    success: bool
    topic: str
    related: List[str]
    count: int


# ─── Replay Log ──────────────────────────────────────────────────────────────

class ReplayEntry(BaseModel):
    """One scrape in the replay log."""

    id: str
    url: str
    method: str
    status: str
    error: Optional[str] = None
    duration_ms: Optional[int] = None
    request_json: Optional[str] = Field(None, description="The request, as JSON text")
    response_summary: Optional[str] = None
    http_status: Optional[int] = None
    created_at: str = Field(description="ISO 8601")


class ReplayListResponse(BaseModel):
    """GET /v1/replay response."""

    success: bool
    count: int
    entries: List[ReplayEntry]


class ReplayEntryResponse(BaseModel):
    """GET /v1/replay/{id} response."""

    success: bool
    entry: ReplayEntry


class ReplayStatsResponse(BaseModel):
    """GET /v1/replay/stats response."""

    success: bool
    total: int
    by_status: Dict[str, int]
    by_method: Dict[str, int]


class ReplayCleanupResponse(BaseModel):
    """DELETE /v1/replay/cleanup response."""

    success: bool
    deleted: int


# ─── Backward Compatibility Aliases ──────────────────────────────────────────
# Firecrawl-compatible names (deprecated, use HUGINN names instead)

ExtractOptions = DistillOptions
ExtractRequest = DistillRequest
ExtractStartResponse = DistillStartResponse
ExtractStatusResponse = DistillStatusResponse
StreamExtractResponse = StreamDistillResponse
