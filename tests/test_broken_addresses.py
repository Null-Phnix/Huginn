"""An address that cannot be read costs only itself: on a page, in robots.txt, in a sitemap, in a stored row."""

import sqlite3

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import starsearch_scrape, tasks
from huginn.api import create_app
from huginn.crawler import Crawler
from huginn.job_store import JobStore
from huginn.models import ScrapeData
from huginn.replay_log import ReplayLog
from huginn.scheduler import Scheduler
from huginn.scraper import Scraper
from huginn.state import get_state, reset_state
from huginn.web_address import joined, parts_of, shown, without_credentials
from tests.stand_in_site import browser, links, site  # noqa: F401 - site is a fixture

HOME = "https://shop.example/"
BROKEN = ["http://[x", "http://[foo]/", "http://a:99999/", "http://a:b/", "", "http://a]@[::1/", "http://[" + "a" * 50_000]


@pytest.fixture
async def client(site):  # noqa: F811
    app = create_app()
    reset_state()
    get_state().browser = browser()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        yield client
    reset_state()


def _sitemap(*pages, kind="urlset", entry="url"):
    entries = "".join(f"<{entry}><loc>{page}</loc></{entry}>" for page in pages)
    return f'<?xml version="1.0"?><{kind}>{entries}</{kind}>'.encode()


@pytest.mark.parametrize("broken", [*BROKEN, None, 5, b"http://a/"])
def test_no_helper_raises_for_an_address_that_cannot_be_read(broken):
    assert parts_of(broken).port is None
    assert isinstance(joined(HOME, broken), str)
    assert "@" not in without_credentials(broken)
    assert "@" not in shown(broken)


async def test_map_reads_the_good_entries_of_a_sitemap_with_broken_ones(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    broken = [address for address in BROKEN if address]
    site.files["https://shop.example/sitemap.xml"] = _sitemap(*broken, "http://[x/page#top", f"{HOME}b")
    answer = (await client.post("/v1/map", json={"url": HOME})).json()
    assert (answer["links"], answer["warnings"]) == ([f"{HOME}a", f"{HOME}b"], [])


async def test_map_reads_the_good_sitemaps_that_robots_and_an_index_name_next_to_broken_ones(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    lines = [*BROKEN, "https://shop.example/index.xml"]
    site.files["https://shop.example/robots.txt"] = "".join(f"Sitemap: {line}\n" for line in lines).encode()
    site.files["https://shop.example/index.xml"] = _sitemap(
        "http://[x", "http://a:99999/s.xml", "https://shop.example/s1.xml", kind="sitemapindex", entry="sitemap"
    )
    site.files["https://shop.example/s1.xml"] = _sitemap(f"{HOME}b")
    answer = (await client.post("/v1/map", json={"url": HOME})).json()
    assert answer["links"] == [f"{HOME}a", f"{HOME}b"]
    assert "https://shop.example/robots.txt names a sitemap at an address that cannot be read" in answer["warnings"]


async def test_map_goes_on_when_a_sitemap_redirects_to_a_broken_address(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    site.moved["https://shop.example/sitemap.xml"] = "http://[x"
    answer = (await client.post("/v1/map", json={"url": HOME})).json()
    assert answer["links"] == [f"{HOME}a"]
    assert answer["warnings"] == [
        "The sitemap https://shop.example/sitemap.xml could not be read: "
        "The site redirects to an address that cannot be read"
    ]


async def test_scrape_gives_the_good_links_of_a_page_with_broken_ones(client, site):  # noqa: F811
    site.pages[HOME] = links(*BROKEN, "/a")
    asked = {"url": HOME, "formats": ["links"], "only_main_content": False}
    answer = (await client.post("/v1/scrape", json=asked)).json()
    assert answer["data"]["links"] == [f"{HOME}a"]


@pytest.mark.parametrize("path", ["/v1/map", "/v1/graph"])
async def test_map_and_graph_read_the_good_links_that_a_browser_gives_after_broken_ones(client, monkeypatch, path):
    """The links as a browser gives them: what stands in the page, not yet checked."""

    async def scrape(self, url, **_):
        return ScrapeData(raw_html="<html></html>", links=[*BROKEN, "http://[x/#top", f"{HOME}a"], metadata={"url": url})

    monkeypatch.setattr(Scraper, "scrape", scrape)
    answer = (await client.post(path, json={"url": HOME})).json()
    found = answer["links"] if path == "/v1/map" else [node["url"] for node in answer["data"]["nodes"]]
    assert f"{HOME}a" in found and not set(found) & set(BROKEN)


async def test_crawl_follows_the_good_links_after_broken_ones():
    """The links as a browser gives them: what stands in the page, not yet checked."""
    pages = {HOME: [*BROKEN, f"{HOME}a"], f"{HOME}a": []}
    crawler = Crawler(browser(), delay=0, ignore_robots=True)

    async def scrape(url, **_):
        return ScrapeData(markdown=f"Text of {url}", links=pages[url], metadata={"url": url, "status_code": 200})

    crawler.scraper.scrape = scrape
    result = await crawler.crawl(HOME)
    assert ([page.metadata["url"] for page in result.pages], result.errors) == ([HOME, f"{HOME}a"], [])


async def test_crawl_names_a_redirect_to_a_broken_address_and_reads_on():
    crawler = Crawler(browser(), delay=0, ignore_robots=True)

    async def scrape(url, **_):
        landed = "http://[x" if url.endswith("/a") else url
        return ScrapeData(
            markdown=f"Text of {url}",
            links=[f"{HOME}a", f"{HOME}b"] if url == HOME else [],
            metadata={"url": landed, "status_code": 200, "redirected": landed != url},
        )

    crawler.scraper.scrape = scrape
    result = await crawler.crawl(HOME)
    assert [page.metadata["url"] for page in result.pages] == [HOME, f"{HOME}b"]
    assert len(result.errors) == 1 and "redirected out of the crawl" in result.errors[0]


def test_search_results_after_a_broken_one_are_read():
    wrapped = ["http%3A%2F%2F%5Bx", "http%3A%2F%2F%5Bfoo%5D%2F", "http%3A%2F%2Fa%3A99999%2F", "", "https%3A%2F%2Fgood.example%2F"]
    results = "".join(
        f'<div class="result results_links web-result"><a class="result__a" href="//duckduckgo.com/l/?uddg={to}">T</a></div>'
        for to in wrapped
    )
    assert [found["link"] for found in starsearch_scrape._parse_ddg_serp(results, 5)] == ["https://good.example/"]


async def test_start_reads_past_old_rows_with_broken_addresses_and_does_so_once(temp_db, monkeypatch):
    log = ReplayLog(temp_db)
    await log.init()
    await log.close()
    with sqlite3.connect(temp_db) as old:
        old.executemany(
            "INSERT INTO scrape_replay_log (id, url, request_json, created_at) VALUES (?, ?, ?, '9999')",
            [(str(n), url, '{"url": "https://site.example/"}') for n, url in enumerate([*BROKEN, "https://ann:hush@site.example/a"])],
        )
    for _ in range(2):
        log = ReplayLog(temp_db)
        await log.init()
        stored = {entry["url"] for entry in await log.list_replay_logs()}
        await log.close()
    assert "https://site.example/a" in stored and not any("@" in url for url in stored)
    with sqlite3.connect(temp_db) as old:
        assert old.execute("SELECT COUNT(*) FROM scrape_replay_log WHERE masked = 0").fetchone() == (0,)


async def test_start_ends_an_interrupted_job_whose_stored_request_cannot_be_read(temp_db, caplog):
    reset_state()
    store = get_state().job_store = JobStore(temp_db)
    await store.init()
    try:
        job_id = await store.create_job("crawl", {"url": HOME})
        await store.update_job(job_id, status="running")
        with sqlite3.connect(temp_db) as old:
            old.execute("UPDATE jobs SET request_json = ?, masked = 0 WHERE id = ?", ('{"url": "http://[x', job_id))
        await store.convert_old_jobs()
        await tasks.end_interrupted_jobs()
        assert (await store.get_job(job_id))["status"] == "failed"
        assert [record.getMessage() for record in caplog.records if "cannot be read" in record.getMessage()] == [
            f"The request of job {job_id} cannot be read, so it is not kept and no webhook in it is told"
        ]
    finally:
        await store.close()
        reset_state()


@pytest.mark.parametrize("stored", ['{"request": {"url": "http://[x', "null", "[1]", "{}"])
async def test_stored_schedule_that_cannot_be_read_costs_only_itself(temp_db, caplog, stored):
    store = JobStore(temp_db)
    await store.init()
    try:
        scheduler = Scheduler(store)
        good = (await scheduler.add_schedule("good", "scrape", {"url": HOME}, interval_seconds=60))["id"]
        broken = (await scheduler.add_schedule("broken", "scrape", {"url": HOME}, interval_seconds=60))["id"]
        with sqlite3.connect(temp_db) as old:
            old.execute("UPDATE schedules SET request_json = ? WHERE id = ?", (stored, broken))
            old.execute("UPDATE schedules SET next_run = '2000-01-01T00:00:00+00:00'")
        fired = []

        async def fire(schedule, turn):
            fired.append(schedule["id"])
            return True

        scheduler._fire_schedule = fire
        assert [schedule["id"] for schedule in await scheduler.list_schedules()] == [good]
        assert await scheduler.get_schedule(broken) is None
        assert (await scheduler.tick(), await scheduler.tick(), fired) == ([good], [good], [good, good])
        said = [record.getMessage() for record in caplog.records if broken in record.getMessage()]
        assert said == [f"Schedule {broken} is stored with a request that cannot be read. It never runs. Delete it"]
        assert stored not in caplog.text
        assert await scheduler.delete_schedule(broken) and await store.get_schedule(broken) is None
    finally:
        await store.close()
