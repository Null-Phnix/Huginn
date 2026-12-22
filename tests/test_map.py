"""/v1/map and /v1/graph from the outside, over a small web of pages and sitemaps."""

import gzip

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import mapper
from huginn.api import create_app
from huginn.documents import DocumentFetchError
from huginn.state import get_state, reset_state
from tests.stand_in_site import BOT_CHECK, browser, links, site  # noqa: F401 - site is a fixture

HOME = "https://shop.example/"


@pytest.fixture
async def client(site):  # noqa: F811
    app = create_app()
    reset_state()
    get_state().browser = browser()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        yield client
    reset_state()


def _sitemap(*pages, kind="urlset", entry="url", space='xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'):
    entries = "".join(f"<{entry}><loc> {page} </loc></{entry}>" for page in pages)
    return f'<?xml version="1.0"?><{kind} {space}>{entries}</{kind}>'.encode()


def _index(*sitemaps):
    return _sitemap(*sitemaps, kind="sitemapindex", entry="sitemap")


async def _map(client, **more):
    return (await client.post("/v1/map", json={"url": HOME, **more})).json()


async def test_index_is_followed_and_no_sitemap_is_a_page(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    site.files["https://shop.example/robots.txt"] = b"User-agent: *\nSitemap: https://shop.example/index.xml\n"
    site.files["https://shop.example/index.xml"] = _index("https://shop.example/s1.xml", "https://shop.example/s2.xml.gz")
    site.files["https://shop.example/s1.xml"] = _sitemap(f"{HOME}b?x=1&amp;y=2")
    site.files["https://shop.example/s2.xml.gz"] = gzip.compress(_index("https://shop.example/s3.xml", "https://shop.example/index.xml"))
    site.files["https://shop.example/s3.xml"] = _sitemap(f"{HOME}c")
    answer = await _map(client)
    assert answer["links"] == [f"{HOME}a", f"{HOME}b?x=1&y=2", f"{HOME}c"]
    assert answer["warnings"] == []


async def test_index_is_followed_only_so_far(client, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mapper, "_MAX_SITEMAPS", 5)
    site.pages[HOME] = links("/a")
    names = [f"https://shop.example/s{n}.xml" for n in range(20)]
    site.files["https://shop.example/sitemap.xml"] = _index(*names)
    site.files.update({name: _sitemap(name.replace(".xml", "")) for name in names})
    answer = await _map(client)
    assert len(answer["links"]) == 5
    assert answer["warnings"] == ["Only 5 sitemaps were read. 16 more are named"]


async def test_sitemaps_are_read_until_there_are_enough_pages(client, site):  # noqa: F811
    names = [f"https://shop.example/s{n}.xml" for n in range(20)]
    site.files["https://shop.example/sitemap.xml"] = _index(*names)
    site.files.update({name: _sitemap(f"{name}/1", f"{name}/2") for name in names})
    answer = await _map(client, sitemap="only", limit=4)
    assert (len(answer["links"]), answer["warnings"], site.visits) == (4, [], [])
    assert sum(address in names for address in site.downloads) == 5


async def test_sitemap_that_fails_is_named(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    site.files["https://shop.example/sitemap.xml"] = _index("https://shop.example/s1.xml")
    site.files["https://shop.example/s1.xml"] = (500, b"")
    assert (await _map(client))["warnings"] == ["The sitemap https://shop.example/s1.xml could not be read: HTTP 500"]


@pytest.mark.parametrize("path", ["robots.txt", "sitemap.xml"])
async def test_document_in_the_place_of_a_sitemap_is_named(client, site, monkeypatch, path):  # noqa: F811
    monkeypatch.setattr(mapper, "_MAX_SITEMAP_BYTES", 10)
    site.pages[HOME] = links("/a")
    site.files[f"https://shop.example/{path}"] = b"%PDF-1.7 and more"
    done = await _map(client)
    assert done["links"] == ["https://shop.example/a"]
    assert any(f"/{path} could not be read: " in warning for warning in done["warnings"])


@pytest.mark.parametrize(
    "body",
    [
        b"<urlset><url><loc>https://shop.example/b?x=1&amp;y=2</loc></url><broken>",
        b'<!DOCTYPE x [<!ENTITY a "b">]><urlset><url><loc>https://shop.example/b?x=1&amp;y=2</loc></url></urlset>',
        _sitemap("https://shop.example/b?x=1&amp;y=2", space=""),
        b'<?xml version="1.0" encoding="none-such"?><urlset><url><loc>https://shop.example/b?x=1&amp;y=2</loc></url></urlset>',
    ],
)
async def test_sitemap_of_another_shape_still_gives_its_pages(client, site, body):  # noqa: F811
    site.files["https://shop.example/sitemap.xml"] = body
    assert (await _map(client, sitemap="only"))["links"] == ["https://shop.example/b?x=1&y=2"]


@pytest.mark.parametrize(("subdomains", "more"), [(False, []), (True, ["https://blog.shop.example/x"])])
async def test_only_the_site_and_its_subdomains_when_asked(client, site, subdomains, more):  # noqa: F811
    other = ["https://other.example/x", "https://notshop.example/x", "https://shop.example.evil.example/", "https://shop.example:8443/x"]
    site.pages[HOME] = links("https://www.shop.example/w", "https://blog.shop.example/x", *other)
    site.files["https://shop.example/sitemap.xml"] = _sitemap(*other)
    answer = await _map(client, include_subdomains=subdomains)
    assert answer["links"] == sorted(["https://www.shop.example/w", *more])
    graph = (await client.post("/v1/graph", json={"url": HOME, "include_subdomains": subdomains})).json()["data"]
    assert sorted(edge["target"] for edge in graph["edges"]) == answer["links"]


async def test_site_that_moved_is_mapped_where_it_is_now(client, site):  # noqa: F811
    site.moved[HOME] = "https://store.example/"
    site.pages["https://store.example/"] = links("/a", "https://other.example/")
    site.files["https://store.example/sitemap.xml"] = _sitemap("https://store.example/b")
    assert (await _map(client))["links"] == ["https://store.example/a", "https://store.example/b"]


async def test_parts_of_one_page_are_one_address_and_other_schemes_are_none(client, site):  # noqa: F811
    site.pages[HOME] = links("/a#top", "/a#end", "mailto:a@shop.example", "javascript:void(0)", "ftp://shop.example/f")
    assert (await _map(client))["links"] == [f"{HOME}a"]


async def test_search_comes_before_the_limit(client, site):  # noqa: F811
    site.files["https://shop.example/sitemap.xml"] = _sitemap(*(f"{HOME}{n}" for n in range(9)), f"{HOME}Lamp")
    assert (await _map(client, sitemap="only", search="lamp", limit=3))["links"] == [f"{HOME}Lamp"]


async def test_without_the_sitemap_only_the_page_is_asked(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    assert (await _map(client, sitemap="skip"))["links"] == [f"{HOME}a"]
    assert site.downloads == []


async def test_page_that_cannot_be_read_is_an_error_and_no_empty_site(client, site):  # noqa: F811
    site.pages[HOME] = BOT_CHECK
    answer = await _map(client)
    assert (answer["success"], answer["error_code"]) == (False, "captcha_detected")
    graph = (await client.post("/v1/graph", json={"url": HOME})).json()
    assert (graph["success"], graph["error_code"]) == (False, "captcha_detected")

    site.files["https://shop.example/sitemap.xml"] = _sitemap(f"{HOME}a")
    answer = await _map(client)
    assert (answer["success"], answer["links"]) == (True, [f"{HOME}a"])
    assert "The page itself could not be read" in answer["warnings"][0]


async def test_page_without_links_is_an_empty_list(client, site):  # noqa: F811
    site.pages[HOME] = links()
    answer = await _map(client)
    assert (answer["success"], answer["links"]) == (True, [])


async def test_refused_address_in_robots_does_not_end_the_map(client, site):  # noqa: F811
    site.pages[HOME] = links("/a")
    site.files["https://shop.example/robots.txt"] = b"Sitemap: http://10.0.0.1/s.xml"
    site.files["http://10.0.0.1/s.xml"] = _sitemap(f"{HOME}secret")
    get_state().browser = browser(allow_private_network=False)
    answer = await _map(client)
    assert answer["links"] == [f"{HOME}a"]
    assert answer["warnings"] == [
        "The sitemap http://10.0.0.1/s.xml could not be read: SSRF blocked non-public address: 10.0.0.1"
    ]
    get_state().browser = browser(allow_private_network=True)
    assert (await _map(client))["links"] == [f"{HOME}a", f"{HOME}secret"]


@pytest.mark.parametrize(
    ("robots", "guess", "said"),
    [
        ((404, b""), (500, b""), "HTTP 500"),
        (DocumentFetchError("Could not download"), DocumentFetchError("Could not download"), "Could not download"),
        (b"Sitemap: https://shop.example/gone.xml", (404, b""), "HTTP 404"),
        ((503, b""), (404, b""), "HTTP 503"),
    ],
)
async def test_sitemaps_alone_that_cannot_be_read_are_an_error(client, site, robots, guess, said):  # noqa: F811
    site.files["https://shop.example/robots.txt"] = robots
    site.files["https://shop.example/sitemap.xml"] = guess
    answer = await _map(client, sitemap="only")
    assert (answer["success"], answer["error"]) == (False, f"No sitemap could be read: {said}")

    site.pages[HOME] = links("/a")
    answer = await _map(client)
    assert (answer["success"], answer["links"]) == (True, [f"{HOME}a"])
    assert any(said in warning for warning in answer["warnings"])


@pytest.mark.parametrize("hop", ["robots moved", "robots names", "guess moved", "index names", "sitemap moved"])
async def test_no_way_leads_to_a_private_server(client, site, hop):  # noqa: F811
    robots, guess, private = f"{HOME}robots.txt", f"{HOME}sitemap.xml", "http://10.0.0.1/s.xml"
    site.pages[HOME] = links("/a")
    site.files[private] = b"Sitemap: https://shop.example/s1.xml" if hop == "robots moved" else _sitemap(f"{HOME}secret")
    site.files[f"{HOME}s1.xml"] = _sitemap(f"{HOME}secret")
    if hop == "robots moved":
        site.moved[robots] = private
    elif hop == "robots names":
        site.files[robots] = f"Sitemap: {private}".encode()
    elif hop == "guess moved":
        site.moved[guess] = private
    elif hop == "index names":
        site.files[guess] = _index(private)
    else:
        site.files[guess] = _index(f"{HOME}s1.xml")
        site.moved[f"{HOME}s1.xml"] = private
    get_state().browser = browser(allow_private_network=False)
    answer = await _map(client)
    assert answer["links"] == [f"{HOME}a"]
    assert private not in site.downloads and any("SSRF" in warning for warning in answer["warnings"])
    get_state().browser = browser(allow_private_network=True)
    assert f"{HOME}secret" in (await _map(client))["links"]  # The way is open otherwise.


async def test_log_names_no_query_of_an_address(client, site, caplog):  # noqa: F811
    caplog.set_level("DEBUG")
    page = f"{HOME}?token=Secret"
    site.pages[page] = OSError(f"refused {page}")
    site.files[f"{HOME}robots.txt"] = f"Sitemap: {HOME}s.xml?token=Secret".encode()
    for path in ("map", "graph"):
        answer = (await client.post(f"/v1/{path}", json={"url": page})).json()
        assert answer["success"] is False
    assert "Secret" not in caplog.text + str(answer)


async def test_mistake_in_our_own_code_leaves_its_traceback_in_the_log(client, site, monkeypatch, caplog):  # noqa: F811
    async def older(self, address, unknown):
        """Its caller gives too few arguments."""

    monkeypatch.setattr(mapper.Mapper, "_fetch", older)
    assert (await _map(client, sitemap="only"))["error"] == "TypeError"
    assert "missing 1 required positional argument: 'unknown'" in caplog.text and "Traceback" in caplog.text


async def test_private_site_is_an_error_for_its_sitemaps_too(client):
    get_state().browser = browser(allow_private_network=False)
    answer = (await client.post("/v1/map", json={"url": "http://10.0.0.1/", "sitemap": "only"})).json()
    assert answer["success"] is False and "SSRF" in answer["error"]


async def test_site_without_a_sitemap_is_no_error(client):
    answer = await _map(client, sitemap="only")
    assert (answer["success"], answer["links"], answer["warnings"] or []) == (True, [], [])


async def _graph(client, **more):
    data = (await client.post("/v1/graph", json={"url": HOME.rstrip("/"), **more})).json()["data"]
    nodes = {node["url"]: (node["title"], node["status_code"], node["depth"]) for node in data["nodes"]}
    return nodes, {(edge["source"], edge["target"]) for edge in data["edges"]}, data


async def test_graph_names_every_known_page_and_which_were_visited(client, site):  # noqa: F811
    start = HOME.rstrip("/")
    site.moved[start] = HOME
    site.pages[HOME] = links("/a", "/gone", title="Home")
    site.pages[f"{HOME}a"] = links("/", "/deep", title="A")
    nodes, edges, data = await _graph(client, max_depth=1)
    assert nodes == {
        start: ("Home", 200, 0),
        f"{HOME}a": ("A", 200, 1),
        f"{HOME}gone": (None, 404, 1),
        f"{HOME}deep": (None, None, 2),
    }
    assert edges == {(start, f"{HOME}a"), (start, f"{HOME}gone"), (f"{HOME}a", start), (f"{HOME}a", f"{HOME}deep")}
    assert (data["total_discovered"], data["total_crawled"]) == (4, 2)


async def test_graph_holds_no_more_pages_than_the_limit(client, site):  # noqa: F811
    site.pages[HOME] = links(*(f"/{n}" for n in range(9)))
    site.moved[HOME.rstrip("/")] = HOME
    nodes, edges, _ = await _graph(client, limit=4)
    assert (len(nodes), len(edges)) == (4, 3)
    assert {target for _, target in edges} <= set(nodes)
    assert len((await _graph(client, limit=1))[0]) == 1
