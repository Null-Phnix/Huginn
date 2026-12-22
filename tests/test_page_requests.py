"""What a caller of the HTTP API gets for pages of many shapes. Only the browser is replaced."""

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import cache, circuit_breaker, starsearch_scrape
from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.state import get_state, reset_state

PAGE = "https://pages.example/a"


@pytest.fixture
async def service(monkeypatch):
    """The API with a browser that shows ``service.html`` and notes each visit."""
    reset_state()
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    await cache.invalidate_cache()
    config = HuginnConfig()
    get_state().config = config
    get_state().browser = SimpleNamespace(
        backend="starsearch", allow_playwright_fallback=False, allow_private_network=True
    )
    visits = []

    async def fetch_page(addr, url, *, navigation, **_):
        visits.append(url)
        navigation.update(asked=True, final_url=url, status=200, blank=False)
        if isinstance(run.html, Exception):
            raise run.html
        return run.html, None, {}

    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch_page)
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://127.0.0.1") as client:

        async def run(path="/v1/scrape", **body):
            response = await client.post(path, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        run.html, run.visits, run.client = "", visits, client
        yield run
    reset_state()


FUJI = (
    "<title>富士山</title><main><h1>富士山</h1><p>日本の象徴として広く知られています。多くの芸術作品の題材とされてきた山です。</p>"
    "<h2>噴火</h2><p>江戸時代に大きく噴火しました。</p><h2>地形</h2><p>標高は3776メートルで、国内の最高地点です。</p></main>"
)
EVEREST = (
    "<title>珠穆朗玛峰</title><main><h1>珠穆朗玛峰</h1><p>位于中国与尼泊尔的边界。</p>"
    "<h2>历史</h2><p>1953年首次登顶。</p><h2>高度</h2><p>海拔8848米，是世界最高峰。</p></main>"
)


class TestPagesWithoutSpacesBetweenWords:
    @pytest.mark.parametrize(
        ("html", "question", "best"),
        [
            (FUJI, "富士山の標高は何メートルですか", "地形"),
            (EVEREST, "珠穆朗玛峰海拔多少米", "高度"),
            (FUJI, "山", "富士山"),
        ],
        ids=["japanese", "chinese", "one character"],
    )
    async def test_evidence_is_found(self, service, html, question, best):
        service.html = html
        answer = await service("/v1/evidence", query=question, urls=[PAGE])
        assert answer["success"], answer
        assert best in [passage["heading"] for passage in answer["sources"][0]["passages"]]

    async def test_query_leaves_out_what_does_not_fit(self, service):
        service.html = FUJI.replace("</main>", "<h2>交通</h2><p>" + "バスで行けます。" * 200 + "</p></main>")
        data = (await service(url=PAGE, query="標高は何メートル", max_chars=500))["data"]
        assert "3776" in data["markdown"]
        assert "バス" not in data["markdown"]

    async def test_question_about_something_else_finds_nothing(self, service):
        service.html = EVEREST
        answer = await service("/v1/evidence", query="猫喜欢吃鱼", urls=[PAGE])
        assert answer["error_code"] == "no_evidence"


SITE_HEADER = '<header><a href="/">Logo</a> <span>Free delivery</span><nav><a href="/shop">Shop</a></nav></header>'
RELATED = '<aside><h3>Related</h3><ul><li><a href="/x">First story</a><li><a href="/y">Second story</a></ul></aside>'
WARNING = "<aside><p>Warning: this deletes your data. See <a href='/help'>help</a>.</p></aside>"
BYLINE = "<header><h1>The title</h1><p>By <a href='/ann'>Ann</a>, 3 May</p></header>"
FOOT = "<footer>All rights reserved</footer>"
SHAPES = {
    "article in main": f"{SITE_HEADER}<main><article>{BYLINE}<p>Body.</p>{WARNING}</article>{RELATED}</main>{FOOT}",
    "main without article": f"{SITE_HEADER}{RELATED}<main>{BYLINE}<p>Body.</p><div>{WARNING}</div></main>{FOOT}",
    "article without main": f"{SITE_HEADER}<article>{BYLINE}<p>Body.</p>{WARNING}{RELATED}</article>{FOOT}",
    "main by its role": f"{SITE_HEADER}<div role=main>{BYLINE}<p>Body.</p>{WARNING}</div>{RELATED}{FOOT}",
    "site header inside main": f"<main>{SITE_HEADER}<article>{BYLINE}<p>Body.</p>{WARNING}</article>{RELATED}</main>",
    "box in a box": f"<main>{BYLINE}<p>Body.</p>{WARNING}<aside><ul><li><a href=/x>First story</a>{RELATED}</ul></aside></main>",
}
CHROME = ("Logo", "Free delivery", "Shop", "Related", "First story", "Second story", "All rights reserved")


class TestHeadersAndSideBoxes:
    @pytest.mark.parametrize("shape", SHAPES)
    async def test_warning_title_and_author_stay_and_menus_go(self, service, shape):
        service.html = f"<body>{SHAPES[shape]}</body>"
        text = (await service(url=PAGE))["data"]["markdown"]
        assert [part for part in ("The title", "Ann", "3 May", "Body.", "Warning: this") if part not in text] == []
        assert [part for part in CHROME if part in text] == []

    async def test_author_line_that_is_all_links_stays(self, service):
        service.html = "<article><header><a href=/a>Ann</a><a href=/b>Bob</a></header><p>Body.</p></article>"
        assert "Bob" in (await service(url=PAGE))["data"]["markdown"]

    async def test_page_that_marks_no_main_part_loses_its_header_and_side_box(self, service):
        service.html = f"<body>{SITE_HEADER}{RELATED}<div>Body.</div></body>"
        assert (await service(url=PAGE))["data"]["markdown"] == "Body."

    async def test_whole_page_keeps_them_all(self, service):
        service.html = f"<body>{SHAPES['article in main']}</body>"
        text = (await service(url=PAGE, only_main_content=False))["data"]["markdown"]
        assert [part for part in ("Free delivery", "The title", "Warning: this", "First story") if part not in text] == []

    @pytest.mark.parametrize(("picked", "text"), [("aside", "First story"), ("header", "Free delivery")])
    async def test_picked_element_is_given(self, service, picked, text):
        service.html = f"<body>{SITE_HEADER}{RELATED}<div>Body.</div></body>"
        assert text in (await service(url=PAGE, include_tags=[picked]))["data"]["markdown"]
