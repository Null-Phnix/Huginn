"""A watch from the outside: what the API says and what the webhook gets."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import starsearch_scrape, webhook
from huginn import watcher as watcher_module
from huginn.api import create_app
from huginn.state import get_state, reset_state
from huginn.watcher import PageWatcher, WatchStore, compute_diff
from tests.stand_in_site import BOT_CHECK, article, browser, site  # noqa: F401 - site is a fixture

PAGE = "https://shop.example/lamp?token=Secret"
AT = f"/v1/watch/{quote(PAGE, safe='')}"
HOOK = "https://hooks.example/changed"
TEN, TWELVE = article("Lamp", "Price: 10.50 euros"), article("Lamp", "Price: 12.50 euros")


@pytest.fixture
def sent(monkeypatch):
    bodies = []

    async def deliver(*, url, body, **_):
        bodies.append(json.loads(body))

    monkeypatch.setattr(webhook, "_deliver_webhook", deliver)
    return bodies


@pytest.fixture
async def client(site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(watcher_module, "_watch_store", WatchStore())
    app = create_app()
    reset_state()
    get_state().browser = browser()
    watcher = get_state().watcher = PageWatcher(browser())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        yield client
    for url in list(watcher._monitor_tasks):
        await watcher.stop_monitoring(url)
    reset_state()


async def _watch(client, **more):
    answer = (await client.post("/v1/watch", json={"url": PAGE, "webhook_url": HOOK, **more})).json()
    await get_state().background.end()
    return answer


async def _check(client):
    answer = (await client.post(f"{AT}/check")).json()
    await get_state().background.end()  # The webhook has a task of its own.
    return answer


async def test_change_is_reported_with_the_words_of_the_page(client, site, sent):  # noqa: F811
    site.pages[PAGE] = TEN
    assert (await _watch(client))["success"]
    assert (await _check(client))["message"] == "No changes detected"
    site.pages[PAGE] = TWELVE
    answer = await _check(client)
    assert answer["changes"] == ["+ Added: Price: 12.50 euros", "- Removed: Price: 10.50 euros"]
    assert (answer["change_count"], sent[0]["changes"]) == (1, answer["changes"])


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (BOT_CHECK, "captcha_detected"),
        ((503, article("Down", "Back soon")), "service_unavailable"),
        ("<html><body></body></html>", "empty_content"),
    ],
)
async def test_failed_read_is_no_change_and_the_last_version_stays(client, site, sent, answer, code):  # noqa: F811
    site.pages[PAGE] = TEN
    good = (await _watch(client))["content_hash"]

    site.pages[PAGE] = answer
    failed = await _check(client)
    assert (failed["success"], failed["error_code"], failed["content_hash"]) == (False, code, good)
    status = (await client.get(AT)).json()
    assert status["last_error"] == failed["error"] and status["last_error_at"]
    assert (await client.get("/v1/watches")).json()["watches"][0]["last_error"] == failed["error"]

    site.pages[PAGE] = TEN
    assert (await _check(client))["message"] == "No changes detected"
    status = (await client.get(AT)).json()
    assert (status["change_count"], status["last_error"], status["snapshot_count"], sent) == (0, None, 2, [])


async def test_mistake_in_our_own_code_leaves_its_traceback_in_the_log(client, site, monkeypatch, caplog):  # noqa: F811
    async def older(url):
        """It takes less than the scraper gives."""

    monkeypatch.setattr(starsearch_scrape, "_fetch_page", older)
    assert (await _watch(client))["success"] is False
    assert "Traceback" in caplog.text and "unexpected keyword argument" in caplog.text
    assert "Secret" not in caplog.text


async def test_text_of_an_official_source_is_not_compared_with_the_page(client, site, sent, monkeypatch):  # noqa: F811
    from huginn import official

    page = "https://stackoverflow.com/questions/1/x"

    async def read():
        return official.OfficialPage(title="X", markdown="Other words", source="Stack Exchange API")

    monkeypatch.setattr(official, "reader_for", lambda url: read)
    site.pages[page] = BOT_CHECK
    answer = (await client.post("/v1/watch", json={"url": page})).json()
    assert (answer["success"], answer["error_code"]) == (False, "captcha_detected")


async def test_only_the_selected_part_is_watched(client, site, sent):  # noqa: F811
    def shop(price, visitors):
        return f"<html><body><main><p>{visitors} people look at this lamp now</p></main><b id='price'>{price}</b></body></html>"

    site.pages[PAGE] = shop("$9", 3)
    await _watch(client, selectors=["#price"])
    site.pages[PAGE] = shop("$9", 4)
    assert (await _check(client))["message"] == "No changes detected"
    site.pages[PAGE] = shop("$8", 4)
    assert (await _check(client))["changes"] == ["+ Added: **$8**", "- Removed: **$9**"]
    site.pages[PAGE] = article("Lamp", "A new design without a price tag")
    assert "None of the selectors" in (await _check(client))["error"]
    assert len(sent) == 1


async def test_selectors_that_match_nothing_are_refused(client, site):  # noqa: F811
    site.pages[PAGE] = TEN
    answer = await _watch(client, selectors=["#cost"])
    assert (answer["success"], answer["error_code"]) == (False, "empty_content")
    assert (await client.get(AT)).status_code == 404


async def test_watching_again_keeps_the_selectors_unless_they_are_given(client, site):  # noqa: F811
    site.pages[PAGE] = "<html><body><main><p>Lamp</p></main><b id='price'>$9</b></body></html>"
    first = await _watch(client, selectors=["#price"])
    assert (await _watch(client))["content_hash"] == first["content_hash"]
    assert (await _watch(client, selectors=[]))["content_hash"] != first["content_hash"]
    assert (await _check(client))["message"] == "No changes detected"


async def test_change_between_two_requests_to_watch_is_reported(client, site, sent):  # noqa: F811
    site.pages[PAGE] = TEN
    await _watch(client)
    site.pages[PAGE] = TWELVE
    again = await _watch(client, check_interval_seconds=600)
    assert again["changes"] == ["+ Added: Price: 12.50 euros", "- Removed: Price: 10.50 euros"]
    assert (again["change_count"], [body["changes"] for body in sent]) == (1, [again["changes"]])
    assert (await _check(client))["message"] == "No changes detected"

    site.pages[PAGE] = BOT_CHECK
    failed = await _watch(client)
    assert (failed["success"], failed["change_count"], failed["content_hash"]) == (False, 1, again["content_hash"])


async def test_slow_receiver_is_told_and_nobody_waits_for_it(client, site, monkeypatch):  # noqa: F811
    """The change is found by the background check, and the page is watched again while the webhook is on its way."""
    arrived, gate, told = asyncio.Event(), asyncio.Event(), []

    async def deliver(*, body, **_):
        arrived.set()
        await gate.wait()
        told.append(json.loads(body)["change_count"])

    async def at_once(seconds):
        await asyncio.sleep(0)

    monkeypatch.setattr(webhook, "_deliver_webhook", deliver)
    site.pages[PAGE] = TEN
    await _watch(client)
    site.pages[PAGE] = TWELVE
    with monkeypatch.context() as patch:
        patch.setattr(watcher_module, "asyncio", MagicMock(wraps=asyncio, sleep=at_once, CancelledError=asyncio.CancelledError))
        await get_state().watcher.start_monitoring(PAGE, 60)
        await asyncio.wait_for(arrived.wait(), 5)
    site.pages[PAGE] = TEN
    again = client.post("/v1/watch", json={"url": PAGE, "webhook_url": HOOK, "check_interval_seconds": 600})
    assert (await asyncio.wait_for(again, 5)).json()["change_count"] == 2
    gate.set()
    await get_state().background.end()
    assert sorted(told) == [1, 2]


async def test_change_is_seen_with_playwright_too(site, monkeypatch):  # noqa: F811
    """That path gives only the formats it was asked for."""
    pages = MagicMock(backend="playwright", allow_private_network=True, last_status_code=200)
    for name in ("new_context", "new_page", "navigate"):
        setattr(pages, name, AsyncMock())
    pages.extract_content = AsyncMock(return_value={"title": "Lamp", "url": PAGE})
    pages.to_markdown = AsyncMock(side_effect=["Price: 10 euros", "Price: 12 euros"])
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    store = WatchStore()
    watcher = PageWatcher(pages, store)
    await store.watch(PAGE)
    await watcher.check_and_notify(PAGE)
    assert (await watcher.check_and_notify(PAGE)).detected_changes == ["+ Added: Price: 12 euros", "- Removed: Price: 10 euros"]


async def test_background_check_goes_on_after_a_failed_read(client, site, sent, monkeypatch, caplog):  # noqa: F811
    """The clock is replaced: each turn of the loop is let through by hand."""
    turns, asleep = asyncio.Semaphore(0), asyncio.Queue()

    async def sleep(seconds):
        asleep.put_nowait(seconds)
        await turns.acquire()

    async def next_check():
        turns.release()
        return await asleep.get()

    site.pages[PAGE] = TEN
    await _watch(client, check_interval_seconds=60)
    await get_state().watcher.stop_monitoring(PAGE)
    monkeypatch.setattr(watcher_module, "asyncio", MagicMock(wraps=asyncio, sleep=sleep, CancelledError=asyncio.CancelledError))
    await get_state().watcher.start_monitoring(PAGE, 60)
    assert await asleep.get() == 60
    site.pages[PAGE] = BOT_CHECK
    await next_check()
    assert (await client.get(AT)).json()["last_error"]
    assert "Monitor check failed for" in caplog.text and "Secret" not in caplog.text
    site.pages[PAGE] = TWELVE
    await next_check()
    await get_state().background.end()
    assert [body["event"] for body in sent] == ["page_changed"]
    assert "Secret" not in json.dumps(sent)
    assert (await client.delete(AT)).json()["success"]


async def test_address_that_shows_two_watches_ends_neither(client, site):  # noqa: F811
    masked = PAGE.replace("Secret", "***")
    for url in (masked, PAGE):
        site.pages[url] = TEN
        assert (await client.post("/v1/watch", json={"url": url})).json()["success"]
    assert (await client.delete(f"/v1/watch/{quote(masked, safe='')}")).status_code == 409
    assert (await client.get("/v1/watches")).json()["count"] == 2
    assert (await client.delete(AT)).json()["success"]
    assert (await client.delete(f"/v1/watch/{quote(masked, safe='')}")).json()["success"]


async def test_exact_address_finds_one_of_two_watches_that_look_the_same(client, site):  # noqa: F811
    masked = PAGE.replace("Secret", "***")
    at = f"/v1/watch/{quote(masked, safe='')}"
    for url, text in ((masked, TEN), (PAGE, TWELVE)):
        site.pages[url] = text
        made = await client.post("/v1/watch", json={"url": url})
        assert made.json()["success"]
    unclear = [await client.get(at), await client.post(f"{at}/check"), await client.delete(at)]
    assert [answer.status_code for answer in unclear] == [409] * 3 and "exact=true" in unclear[0].text
    first, second = [(await client.get(f"{path}?exact=true")).json()["latest_hash"] for path in (at, AT)]
    assert first != second == made.json()["content_hash"]
    assert (await client.post(f"{at}/check?exact=true")).json()["content_hash"] == first
    assert (await client.delete(f"{at}?exact=true")).json()["success"]
    # Now the shown address stands for the other one, but it is not its whole address.
    assert (await client.get(f"{at}?exact=true")).status_code == 404
    assert (await client.delete(f"{at}?exact=true")).json()["success"] is False
    assert (await client.get(at)).json()["latest_hash"] == second


def test_diff_names_a_change_of_order():
    assert compute_diff("Cats purr.\nDogs bark.", "Dogs bark.\nCats purr.") == [
        "The same lines are there, in another order or another number of times"
    ]
