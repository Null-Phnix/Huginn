"""huginn_cli.py and the demo page against the real app, which refuses unknown fields."""

import importlib
import json
import sys
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest

import huginn_cli
from huginn import starsearch_scrape
from tests.stand_in_model import model  # noqa: F401 - a fixture
from tests.stand_in_server import server  # noqa: F401 - a fixture
from tests.stand_in_site import article, like, site  # noqa: F401 - site is a fixture

HOME = "https://shop.example/"


@pytest.fixture
def run(server, capsys):  # noqa: F811
    server.site.pages[HOME] = article("Shop", "All that we sell is here.", f"<a href='{HOME}a'>Lamp</a>")
    server.site.pages[f"{HOME}a"] = article("Lamp", "A lamp of brass for forty euros.")
    server.state.config.crawl.delay_between_requests = 0

    def run(*argv, code=0):
        assert huginn_cli.main(["--base-url", server.url, *argv]) == code
        return json.loads(capsys.readouterr().out)

    return run


def test_probe(run):
    page = run("probe", f"{HOME}a", "--formats", "markdown", "html", "--include-tags", "main, h1", "--no-filter")
    assert "A lamp of brass" in page["data"]["markdown"] and page["data"]["html"]


def test_failed_probe_ends_with_an_error(run):
    assert run("probe", f"{HOME}gone", code=1)["success"] is False


def test_sweep(run):
    done = run("sweep", HOME, "--depth", "1", "--max-pages", "5", "--concurrency", "2", "--wait")
    assert (done["status"], len(done["data"])) == ("completed", 2)
    assert run("jobs", done["id"])["status"] == "completed"
    assert [job["id"] for job in run("jobs")["jobs"]] == [done["id"]]


def test_sweep_keeps_to_the_number_of_pages(run):
    assert len(run("sweep", HOME, "--max-pages", "1", "--wait")["data"]) == 1


def test_chart(run):
    assert run("chart", HOME, "--search", "/a")["links"] == [f"{HOME}a"]


def test_distill(run, server):  # noqa: F811
    server.model.answer = lambda prompt: {"name": "Lamp"}
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    done = run("distill", f"{HOME}a", "The name", "--schema", json.dumps(schema), "--format", "json", "--wait")
    assert done["data"]["data"] == {"name": "Lamp"}
    assert '"properties"' in server.model.prompts[0]


def test_seek(run, monkeypatch):
    asked = []

    async def search(query, params):
        asked.append((query, params))
        return [{"title": "Brass lamp", "link": f"{HOME}a", "snippet": "A brass lamp."}]

    monkeypatch.setattr(starsearch_scrape, "search_web", like(starsearch_scrape.search_web, search))
    found = run("seek", "brass lamp", "--recency-days", "7")
    assert found["data"][0]["metadata"]["url"] == f"{HOME}a"
    assert asked[0][0] == "brass lamp"
    assert str(date.today() - timedelta(days=7)) in str(asked[0][1])


def test_flock(run):
    done = run("flock", f"{HOME}a", HOME, "--formats", "markdown")
    assert [item["success"] for item in done["data"]] == [True, True]


@pytest.mark.parametrize(
    ("job_type", "request_body"),
    [("sweep", {"url": HOME, "limit": 5}), ("flock", {"urls": [HOME]}), ("distill", {"urls": [HOME], "prompt": "x"})],
)
def test_schedule(run, job_type, request_body):
    hook = "https://hook.example/"
    made = run("schedule", "create", "daily", job_type, json.dumps(request_body), "--cron", "0 9 * * *", "--webhook", hook)
    assert (made["name"], made["job_type"], json.loads(made["request_json"])) == ("daily", job_type, request_body)
    assert [(s["id"], s["status"]) for s in run("schedule", "list")] == [(made["id"], "active")]
    assert run("schedule", "delete", made["id"]) == {"success": True}
    assert run("schedule", "list") == []


def test_refused_request_says_why(run):
    with pytest.raises(SystemExit, match="HTTP 422"):
        run("distill", f"{HOME}a", "x", "--schema", "[1]")
    with pytest.raises(SystemExit, match="HTTP 422"):
        run("schedule", "create", "daily", "sweep", '{"address": "x"}', "--interval", "3600")


@pytest.fixture
def demo(run, server, monkeypatch):  # noqa: F811
    """The page's own calls. Streamlit draws nothing, and no button is pressed."""
    st = MagicMock()
    st.tabs.side_effect = lambda names: [MagicMock() for _ in names]
    st.columns.side_effect = lambda widths: [MagicMock() for _ in widths]
    st.button.return_value = False
    st.session_state = {}
    st.text_input.return_value = ""
    st.text_area.return_value = ""
    st.selectbox.return_value = "crawl"
    monkeypatch.setitem(sys.modules, "streamlit", st)
    monkeypatch.delitem(sys.modules, "demo.app", raising=False)
    page = importlib.import_module("demo.app")
    monkeypatch.setattr(page, "API_BASE", server.url)
    yield page
    sys.modules.pop("demo.app", None)


def test_demo(demo):
    assert "A lamp of brass" in demo.scrape_url("key", f"{HOME}a", ["markdown"])["data"]["markdown"]
    crawled = demo.crawl_url("key", HOME, 1, 5)
    assert (crawled["status"], len(crawled["data"])) == ("completed", 2)
    assert crawled["data"][0]["metadata"]["url"] == HOME
    assert len(demo.get_jobs("key")) == 1
    demo.CRAWL_SECONDS = -1  # A crawl that does not end is returned as it is.
    assert demo.crawl_url("key", HOME, 1, 5)["status"] in ("pending", "running")
    assert demo.get_schedules("key") == []
    made = demo.create_schedule("key", "daily", "flock", "0 9 * * *", {"urls": [HOME], "formats": ["links"]}, "https://hook.example/")
    assert [(s["id"], s["name"], s["status"]) for s in demo.get_schedules("key")] == [(made["id"], "daily", "active")]
