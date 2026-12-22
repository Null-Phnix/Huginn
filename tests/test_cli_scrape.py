"""Regressions for `huginn scrape` bugs found by suitebench."""

import base64
import json
import logging
import os
import stat
import subprocess
import sys
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from click.testing import CliRunner

from huginn.cli import cli
from huginn.models import ScrapeData
from huginn.scrape_files import picture_name

runner = CliRunner()


def _invoke(args, data):
    """Run `huginn scrape` with the browser and scraper mocked to return `data`."""
    scraper = AsyncMock()
    scraper.scrape.return_value = data.model_copy(deep=True)  # The command changes it.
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
    said = "TimeoutError at example.com"
    if broken == "browser":
        said = "The browser did not start (RuntimeError). huginn doctor says more"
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


def _block(kind, body):
    return len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")


def _png(width=1, height=1):  # A real picture: one black point.
    head = _block(b"IHDR", width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 0, 0, 0, 0]))
    return b"\x89PNG\r\n\x1a\n" + head + _block(b"IDAT", zlib.compress(b"\x00\x00")) + _block(b"IEND", b"")


PNG = _png()


def _shot(body=PNG, **metadata):
    return ScrapeData(screenshot=base64.b64encode(body).decode(), metadata={"status_code": 200, **metadata})


@pytest.fixture
def old(tmp_path, monkeypatch):
    """A folder with an older picture under the given name and under the automatic one."""
    monkeypatch.chdir(tmp_path)
    for name in ("shot.png", "example.com.png"):
        (tmp_path / name).write_bytes(b"old picture")
    return tmp_path


def _pictures(folder):
    return {path.name: path.read_bytes() for path in folder.iterdir()}


OLD = {"shot.png": b"old picture", "example.com.png": b"old picture"}


@pytest.mark.parametrize(("name", "body"), [("shot.png", PNG), ("shot.PNG", PNG), ("shot.jpg", PNG)])
def test_picture_is_not_replaced_by_its_own_metadata(tmp_path, name, body):
    result, _ = _invoke(["-f", "screenshot", "-o", str(tmp_path / name)], _shot(body))
    assert result.exit_code == 0, result.output
    assert _pictures(tmp_path) == {name: body}
    assert json.loads(result.stdout)["metadata"] == {"status_code": 200}


@pytest.mark.parametrize("out", [["-o", "shot.png"], []])
@pytest.mark.parametrize(
    "data",
    [
        _shot(error="a bot check", status_code=403),
        _shot(status_code=403, blocked_by="cloudflare"),
        _shot(status_code=404),
        ScrapeData(metadata={"status_code": 200}),
        ScrapeData(screenshot="!!!!", metadata={"status_code": 200}),
        ScrapeData(screenshot="   ", metadata={"status_code": 200}),
        _shot(b"<html>no picture</html>"),
        _shot(PNG[:-4]),
        _shot(_png(width=0)),
        _shot(_png(height=0)),
        _shot(PNG[:8] + PNG[-12:]),
        _shot(PNG[:-12]),  # The end is missing.
        _shot(PNG[:8] + PNG[33:]),  # The size of the picture is missing.
    ],
)
def test_old_picture_stays_when_there_is_no_good_new_one(old, data, out):
    result, _ = _invoke(["-f", "screenshot", *out], data)
    assert (result.exit_code, _pictures(old)) == (1, OLD)
    assert json.loads(result.stdout)["metadata"]["error"]


@pytest.mark.parametrize("fmt", ["markdown", "markdown,links", "metadata"])
def test_text_is_never_written_into_a_picture(old, fmt):
    result, scraper = _invoke(["-f", fmt, "-o", "shot.png"], OK)
    assert (result.exit_code, _pictures(old)) == (1, OLD)
    assert "Add screenshot to -f" in " ".join(result.stderr.split())
    scraper.scrape.assert_not_called()


def test_result_that_cannot_be_written_leaves_the_picture_alone(old):
    with patch("huginn.cli._serialize", side_effect=ValueError("no")):
        result, _ = _invoke(["-f", "screenshot", "-o", "shot.png"], _shot())
    assert (result.exit_code, _pictures(old)) == (1, OLD)


def test_write_that_fails_halfway_leaves_the_picture_alone(old, monkeypatch):
    monkeypatch.setattr("huginn.scrape_files.os.replace", Mock(side_effect=OSError("disk full")))
    result, _ = _invoke(["-f", "screenshot", "-o", "shot.png"], _shot())
    assert (result.exit_code, _pictures(old)) == (1, OLD)


@pytest.mark.parametrize("mode", [0o640, 0o666])
def test_replaced_picture_keeps_its_rights_and_its_link(tmp_path, mode):
    (tmp_path / "real.png").write_bytes(b"old picture")
    (tmp_path / "real.png").chmod(mode)
    (tmp_path / "shot.png").symlink_to("real.png")
    assert _invoke(["-f", "screenshot", "-o", str(tmp_path / "shot.png")], _shot())[0].exit_code == 0
    assert (tmp_path / "shot.png").is_symlink()
    assert (tmp_path / "real.png").read_bytes() == PNG
    assert (tmp_path / "real.png").stat().st_mode & 0o777 == mode


def test_new_picture_gets_the_rights_of_an_ordinary_file(tmp_path):
    (tmp_path / "plain").touch()
    _invoke(["-f", "screenshot", "-o", str(tmp_path / "new.png")], _shot())
    assert (tmp_path / "new.png").stat().st_mode == (tmp_path / "plain").stat().st_mode


def test_picture_beside_text_gets_the_automatic_name(old):
    data = _shot().model_copy(update={"markdown": "# Hello"})
    result, _ = _invoke(["-f", "markdown,screenshot", "-o", "result.json"], data)
    assert result.exit_code == 0, result.output
    assert (old / "example.com.png").read_bytes() == PNG
    assert json.loads((old / "result.json").read_text())["markdown"] == "# Hello"


def test_text_without_the_picture_beside_it_is_still_a_result(old):
    result, _ = _invoke(["-f", "markdown,screenshot"], OK)
    assert (result.exit_code, _pictures(old)) == (0, OLD)
    assert "gave no picture" in result.stderr


@pytest.mark.parametrize(
    ("fmt", "data", "code"),
    [
        ("markdown", ScrapeData(markdown="", metadata={"status_code": 200}), 1),
        ("markdown,html", ScrapeData(html="<p>x</p>", metadata={"status_code": 200}), 0),
        ("links", ScrapeData(links=[], metadata={"status_code": 200}), 0),
        ("links", ScrapeData(metadata={"status_code": 200}), 1),
        ("metadata", ScrapeData(metadata={"status_code": 200}), 0),
    ],
)
def test_result_must_hold_something_that_was_asked_for(fmt, data, code):
    assert _invoke(["-f", fmt], data)[0].exit_code == code


@pytest.mark.parametrize(("data", "code"), [(_shot(), 0), (_shot(status_code=403, blocked_by="cloudflare"), 1), (_shot(b"x"), 1)])
def test_screenshot_command_decides_the_same_way(old, data, code):
    scraper = AsyncMock()
    scraper.scrape.return_value = data
    with patch("huginn.cli._get_browser", AsyncMock()), patch("huginn.scraper.Scraper", return_value=scraper):
        result = runner.invoke(cli, ["screenshot", "https://example.com"])
    assert result.exit_code == code
    assert _pictures(old) == ({**OLD, "example.com.png": PNG} if code == 0 else OLD)


@pytest.mark.parametrize("data", [_shot(), ScrapeData(metadata={"status_code": 200})])
@pytest.mark.parametrize("out", ["missing/result.json", "folder"])
def test_text_that_cannot_be_written_leaves_the_picture_alone(old, data, out):
    """Both fail for root too."""
    (old / "folder").mkdir()
    result, _ = _invoke(["-f", "screenshot", "-o", out], data)
    assert result.exit_code == 1
    (old / "folder").rmdir()
    assert _pictures(old) == OLD


def test_picture_that_may_not_be_written_is_not_replaced(old, monkeypatch):
    """Root may write everything, so the answer of the system is given here."""
    monkeypatch.setattr("huginn.scrape_files.os.access", lambda path, right: right != os.W_OK)
    result, _ = _invoke(["-f", "screenshot", "-o", "shot.png"], _shot())
    assert (result.exit_code, _pictures(old)) == (1, OLD)


def test_folder_in_the_place_of_the_picture(tmp_path):
    (tmp_path / "shot.png").mkdir()
    result, _ = _invoke(["-f", "screenshot", "-o", str(tmp_path / "shot.png")], _shot())
    assert result.exit_code == 1
    assert [path.name for path in tmp_path.iterdir()] == ["shot.png"]


@pytest.mark.parametrize("link", ["symlink_to", "hardlink_to"])
def test_text_and_picture_in_one_file_are_refused_before_the_scrape(old, link):
    (old / "result.json").write_text("old text")
    (old / "example.com.png").unlink()
    getattr(old / "example.com.png", link)(old / "result.json")
    result, scraper = _invoke(["-f", "screenshot", "-o", "result.json"], _shot())
    assert result.exit_code == 1
    assert "the same file as result.json" in " ".join(result.stderr.split())
    assert (old / "result.json").read_text() == "old text"
    scraper.scrape.assert_not_called()


def test_link_to_a_result_that_is_not_there_yet_is_refused_too(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "example.com.png").symlink_to("result.json")
    assert _invoke(["-f", "screenshot", "-o", "result.json"], _shot())[0].exit_code == 1
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize("data", [_shot(), _shot(status_code=403)])
def test_link_made_during_the_scrape_is_not_followed(old, data):
    (old / "result.json").write_text("old text")

    async def scrape(**_):
        (old / "result.json").unlink()
        (old / "result.json").symlink_to("shot.png")
        return data.model_copy(deep=True)

    with patch("huginn.cli._get_browser", AsyncMock()), patch("huginn.scraper.Scraper", return_value=Mock(scrape=scrape)):
        result = runner.invoke(cli, ["scrape", "https://example.com", "-f", "screenshot", "-o", "result.json"])
    assert result.exit_code == 1
    assert (old / "shot.png").read_bytes() == (old / "example.com.png").read_bytes() == b"old picture"


def test_picture_stays_private_while_it_is_replaced(old, monkeypatch):
    (old / "shot.png").chmod(0o600)
    seen = []
    real = os.fdopen

    def look(handle, mode):
        seen.append(os.fstat(handle).st_mode & 0o777)
        return real(handle, mode)

    monkeypatch.setattr("huginn.scrape_files.os.fdopen", look)
    assert _invoke(["-f", "screenshot", "-o", "shot.png"], _shot())[0].exit_code == 0
    assert seen == [0o600]
    assert (old / "shot.png").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("data", "code"), [(_shot(), 0), (_shot(status_code=403), 1)])
def test_link_to_a_picture_is_a_picture(old, data, code):
    (old / "result.json").symlink_to("example.com.png")
    result, _ = _invoke(["-f", "screenshot", "-o", "result.json"], data)
    assert result.exit_code == code
    assert (old / "example.com.png").read_bytes() == (PNG if code == 0 else b"old picture")
    assert json.loads(result.stdout)["metadata"]
    assert _invoke(["-f", "markdown", "-o", "result.json"], OK)[0].exit_code == 1


def test_device_is_written_and_not_replaced():
    result, _ = _invoke(["-f", "markdown", "-o", "/dev/null"], OK)
    assert result.exit_code == 0, result.output
    assert not Path("/dev/null").is_file()


def test_result_can_go_to_a_pipe_by_its_path():
    """The whole command with a real pipe, which click's runner does not have."""
    program = (
        "from unittest.mock import AsyncMock, Mock, patch\n"
        "from huginn.cli import cli\nfrom huginn.models import ScrapeData\n"
        "page = ScrapeData(markdown='Hello', metadata={'status_code': 200})\n"
        "scraper = Mock(scrape=AsyncMock(return_value=page))\n"
        "with patch('huginn.cli._get_browser', AsyncMock()), patch('huginn.scraper.Scraper', return_value=scraper):\n"
        "    cli(['scrape', 'https://example.com', '-o', '/dev/stdout'])\n"
    )
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=60)
    assert json.loads(done.stdout)["markdown"] == "Hello", done.stderr
    assert "Wrote /dev/stdout" in done.stderr


@pytest.mark.parametrize(
    ("args", "name"),
    [
        (["scrape", "https://example.com", "-f", "screenshot", "-o", "pipe.png"], "pipe.png"),
        (["scrape", "https://example.com", "-f", "screenshot"], "example.com.png"),
        (["screenshot", "https://example.com", "-o", "pipe.png"], "pipe.png"),
    ],
)
def test_named_pipe_gets_the_picture_and_stays_a_pipe(tmp_path, monkeypatch, args, name):
    monkeypatch.chdir(tmp_path)
    os.mkfifo(name)
    reader = os.open(name, os.O_RDONLY | os.O_NONBLOCK)  # Without one, the writer would wait.
    scraper = AsyncMock()
    scraper.scrape.return_value = _shot()
    try:
        with patch("huginn.cli._get_browser", AsyncMock()), patch("huginn.scraper.Scraper", return_value=scraper):
            result = runner.invoke(cli, args)
        assert os.read(reader, 10_000) == PNG
    finally:
        os.close(reader)
    assert result.exit_code == 0, result.output
    assert stat.S_ISFIFO(os.stat(name).st_mode)
    assert [path.name for path in tmp_path.iterdir()] == [name]


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://alice:Secret@example.com/", "example.com.png"),
        ("http://example.com:8080/x", "example.com_8080.png"),
        ("http://[::1]:8080/", "__1_8080.png"),
        ("https://[bad", "screenshot.png"),
    ],
)
def test_automatic_name_holds_only_the_site(url, name):
    assert picture_name(url) == name


def test_broken_address_still_gives_the_error_as_json(old):
    """The scraper is real here. It refuses the address, and the name of a picture is not made from it."""
    with patch("huginn.cli._get_browser", AsyncMock()):
        result = runner.invoke(cli, ["scrape", "https://[bad", "-f", "markdown"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["metadata"]["error"]


def test_metadata_is_no_answer_to_a_request_for_text():
    assert _invoke(["-f", "metadata,markdown"], ScrapeData(metadata={"status_code": 200}))[0].exit_code == 1


def test_new_file_never_loosens_the_rights_of_the_process(tmp_path, monkeypatch):
    monkeypatch.setattr("os.umask", Mock(side_effect=AssertionError("it is shared with every thread")))
    assert _invoke(["-f", "screenshot", "-o", str(tmp_path / "shot.png")], _shot())[0].exit_code == 0
