"""What holds for every route: it names a field it does not know, and it describes its answer."""

import httpx
import pytest

from huginn.api import create_app
from huginn.state import reset_state

PAGE = "https://example.com"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("HUGINN_API_KEY", raising=False)
    monkeypatch.delenv("HUGINN_API_KEY_FILE", raising=False)
    yield create_app()
    reset_state()


async def _refused_fields(app, path, body):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        answer = await client.post(path, json=body)
    assert answer.status_code == 422, f"{path} took {body}"
    return [error["loc"] for error in answer.json()["detail"] if error["type"] == "extra_forbidden"]


async def test_every_route_names_a_field_it_does_not_know(app):
    described = app.openapi()["paths"]
    paths = [path for path, operations in described.items() if "requestBody" in operations.get("post", {})]
    assert paths

    for path in paths:
        assert await _refused_fields(app, path, {"nonsense": 1}) == [["body", "nonsense"]], path


@pytest.mark.parametrize(
    ("path", "body", "where"),
    [
        ("/v1/scrape", {"url": PAGE, "actions": [{"type": "wait", "milliseconds": 5}]}, ["actions", 0, "milliseconds"]),
        ("/v1/scrape", {"url": PAGE, "location": {"city": "Oslo"}}, ["location", "city"]),
        ("/v1/scrape", {"url": PAGE, "extract": {"mode": "llm"}}, ["extract", "mode"]),
        ("/v1/crawl", {"url": PAGE, "scrape_options": {"max_age": 5}}, ["scrape_options", "max_age"]),
        ("/v1/search", {"query": "q", "search_options": {"lang": "de"}}, ["search_options", "lang"]),
    ],
)
async def test_an_unknown_field_inside_an_option_is_named_too(app, path, body, where):
    assert await _refused_fields(app, path, body) == [["body", *where]]


def test_every_answer_is_described(app):
    undescribed = [
        f"{method} {path}"
        for path, operations in app.openapi()["paths"].items()
        for method, operation in operations.items()
        if not all(content.get("schema") for content in operation["responses"]["200"]["content"].values())
    ]

    assert undescribed == []
