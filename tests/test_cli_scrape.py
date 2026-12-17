"""Regressions for `huginn scrape` bugs found by suitebench."""

import base64
import json
import logging
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from huginn.cli import cli
from huginn.models import ScrapeData

runner = CliRunner()


def _invoke(args, data):
    """Run `huginn scrape` with the browser and scraper mocked to return `data`."""
    scraper = AsyncMock()
    scraper.scrape.return_value = data
    with patch("huginn.cli._get_browser", AsyncMock()), patch("huginn.scraper.Scraper", return_value=scraper):
        return runner.invoke(cli, ["scrape", "https://example.com", *args]), scraper


OK = ScrapeData(markdown="# Hello " + "word " * 40, metadata={"status_code": 200, "backend": "playwright"})
FAILED = ScrapeData(metadata={"url": "https://example.com", "status_code": 404, "error": "HTTP 404"})


def test_comma_separated_formats_are_accepted():
    result, scraper = _invoke(["-f", "markdown,metadata"], OK)
    assert result.exit_code == 0, result.output
    assert [f.value for f in scraper.scrape.call_args.kwargs["formats"]] == ["markdown", "metadata"]


def test_unknown_format_is_a_usage_error():
    result, _ = _invoke(["-f", "markdown,bogus"], OK)
    assert result.exit_code == 2
    assert "bogus" in result.output


def test_failed_scrape_exits_nonzero_and_still_writes_json(tmp_path):
    out = tmp_path / "out.json"
    result, _ = _invoke(["-o", str(out)], FAILED)
    assert result.exit_code == 1
    assert json.loads(out.read_text())["metadata"]["status_code"] == 404


def test_json_to_non_tty_stdout_is_plain_and_parseable():
    result, _ = _invoke(["-F", "json"], OK)
    assert result.exit_code == 0
    # CliRunner stdout is not a TTY: the whole output must be one JSON document, unwrapped.
    assert json.loads(result.stdout)["markdown"] == OK.markdown


def _mock_browser(navigate_ok, status):
    browser = AsyncMock()
    browser.last_status_code = status
    browser.new_context.return_value = AsyncMock()
    browser.new_page.return_value = AsyncMock()
    browser.navigate.return_value = navigate_ok
    browser.extract_content.return_value = {"url": "https://example.com", "title": "T", "description": "", "language": "en"}
    browser.to_markdown.return_value = "# Hello"
    return browser


@pytest.mark.asyncio
async def test_http_error_status_is_preserved():
    from huginn.scraper import Scraper
    result = await Scraper(_mock_browser(False, 404)).scrape("https://example.com")
    assert result.metadata["status_code"] == 404
    assert result.metadata["error"] == "HTTP 404"


@pytest.mark.asyncio
async def test_no_response_is_still_navigation_failed():
    from huginn.scraper import Scraper
    result = await Scraper(_mock_browser(False, 0)).scrape("https://example.com")
    assert result.metadata["status_code"] == 500
    assert result.metadata["error"] == "Navigation failed"


@pytest.mark.asyncio
async def test_backend_is_reported_and_missing_starsearch_warns(monkeypatch, caplog):
    from huginn.scraper import Scraper
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    with caplog.at_level(logging.WARNING):
        result = await Scraper(_mock_browser(True, 200)).scrape("https://example.com", render_mode="full")
    assert result.metadata["backend"] == "playwright"
    assert "StarSearch is not configured (set HUGINN_STARSEARCH_TCP)" in caplog.text


@pytest.mark.parametrize("broken", ["browser", "scraper"])
def test_exception_still_writes_json(tmp_path, broken):
    out = tmp_path / "out.json"
    out.write_text('{"markdown": "from an older run"}')
    start = AsyncMock(side_effect=RuntimeError("no browser") if broken == "browser" else None)
    scraper = AsyncMock()
    scraper.scrape.side_effect = TimeoutError()
    said = "no browser" if broken == "browser" else "TimeoutError"
    with patch("huginn.cli._get_browser", start), patch("huginn.scraper.Scraper", return_value=scraper):
        to_file = runner.invoke(cli, ["scrape", "https://example.com", "-o", str(out)])
        piped = runner.invoke(cli, ["scrape", "https://example.com", "-F", "json"])
    assert (to_file.exit_code, piped.exit_code) == (1, 1)
    for text in (out.read_text(), piped.stdout):
        assert json.loads(text)["metadata"] == {"url": "https://example.com", "error": said}


def test_password_of_an_address_is_not_written():
    with patch("huginn.cli._get_browser", AsyncMock(side_effect=RuntimeError("no browser"))):
        result = runner.invoke(cli, ["scrape", "https://alice:Secret@example.com/a@b", "-F", "json"])
    assert json.loads(result.stdout)["metadata"]["url"] == "https://example.com/a@b"
    assert "Secret" not in result.output


@pytest.mark.parametrize("name", ["shot.png", "shot.PNG", "shot.jpg", "shot.JPG", "shot.JPEG"])
@pytest.mark.parametrize("failure", [OSError("failed at https://alice:Secret@example.com/"), None])
def test_failed_picture_leaves_the_old_one_alone(tmp_path, failure, name):
    picture = tmp_path / name
    picture.write_bytes(b"old picture")
    scraper = AsyncMock()
    scraper.scrape.side_effect = failure
    scraper.scrape.return_value = FAILED
    with patch("huginn.cli._get_browser", AsyncMock()), patch("huginn.scraper.Scraper", return_value=scraper):
        result = runner.invoke(cli, ["scrape", "https://example.com", "-f", "screenshot", "-o", str(picture)])
        piped = runner.invoke(cli, ["scrape", "https://example.com", "-F", "json"])
    assert result.exit_code == 1
    assert picture.read_bytes() == b"old picture"
    assert "Secret" not in result.output + result.stderr + piped.output + piped.stderr


@pytest.mark.parametrize("name", ["shot.png", "shot.PNG"])
def test_picture_is_not_replaced_by_its_own_metadata(tmp_path, name):
    data = ScrapeData(screenshot=base64.b64encode(b"new picture").decode(), metadata={"status_code": 200})
    result, _ = _invoke(["-f", "screenshot", "-o", str(tmp_path / name)], data)
    assert result.exit_code == 0, result.output
    assert (tmp_path / name).read_bytes() == b"new picture"
    assert json.loads(result.stdout)["metadata"] == {"status_code": 200}


@pytest.mark.parametrize(
    "data",
    [
        ScrapeData(screenshot="bmV3", metadata={"status_code": 403, "error": "a bot check"}),
        ScrapeData(metadata={"status_code": 200}),
    ],
)
def test_old_picture_stays_when_there_is_no_good_new_one(tmp_path, data):
    picture = tmp_path / "shot.png"
    picture.write_bytes(b"old picture")
    result, _ = _invoke(["-f", "screenshot", "-o", str(picture)], data)
    assert (result.exit_code, picture.read_bytes()) == (1, b"old picture")
    assert json.loads(result.stdout)["metadata"] == data.metadata
