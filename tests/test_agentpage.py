"""Bot pages readable by agents without JavaScript, /bot/<slug>.json and /llms.txt.
Also the legal guard rails: no IPs or visited sites, escaped user content, disclaimer on every page."""
import html
import json
import re

import httpx
import pytest

from botspotter.aggregator.run import Aggregator
from botspotter.agentpage import DISCLAIMER, IDENTITY_NOTE
from botspotter.api.app import create_app as create_api
from botspotter.ingest.app import create_app as create_ingest

from .conftest import BOT_HEADERS, GPTBOT_UA
from .test_pipeline import drain, hits

PY_UA = "python-requests/2.32.3"
PY_HEADERS = ["host", "user-agent", "accept-encoding", "accept", "connection"]
GPT_IP, PY_IP, SITE = "20.171.207.5", "203.0.113.7", "dev-site"


@pytest.fixture
async def world(stream, store, counters, enricher):
    ingest = create_ingest(stream=stream, enricher=enricher)
    api = create_api(counters=counters, stream=stream, enricher=enricher, self_sensor=False, store=store)
    agg = Aggregator(stream=stream, store=store, counters=counters)
    async with ingest.router.lifespan_context(ingest), api.router.lifespan_context(api):
        ic = httpx.AsyncClient(transport=httpx.ASGITransport(app=ingest), base_url="http://i")
        ac = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://a")
        batch = hits(GPTBOT_UA, BOT_HEADERS, GPT_IP, "US", n=3) + hits(PY_UA, PY_HEADERS, PY_IP, "DE", n=24)
        assert (await ic.post("/v1/ingest", json={"events": batch}, headers={"X-BS-Key": "devkey"})).status_code == 202
        await drain(agg)
        top = (await ac.get("/v1/snapshot")).json()["bots"]["top"]
        slugs = {b["kind"]: b["slug"] for b in top}
        yield ac, counters, slugs
        await ic.aclose(); await ac.aclose()


def ssr(html: str) -> str:
    m = re.search(r'<section id="ssr".*?</section>', html, re.S)
    assert m, "no server-written section"
    return m.group(0)


def jsonld(html: str) -> dict:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return [json.loads(b) for b in blocks if '"WebPage"' in b][0]


async def test_known_bot_page_is_readable_without_javascript(world):
    ac, _, slugs = world
    r = await ac.get(f"/bot/{slugs['known']}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    h = r.text
    assert re.search(r"<title>[^<]*GPTBot \(OpenAI\), what it does and how to block it \| BotSpotter</title>", h)
    assert '<meta name="description" content="Collects public pages that may be used to train OpenAI' in h
    assert f'<link rel="canonical" href="https://botspotter.app/bot/{slugs["known"]}">' in h
    s = ssr(h)
    assert "What it is for (per OpenAI)" in s and "<code>User-agent: GPTBot</code>" in s
    assert "Honours robots.txt (per the operator)" in s and "What BotSpotter observed" in s
    assert html.escape(IDENTITY_NOTE) in s                                           # hedged identity wording
    assert html.escape(DISCLAIMER) in s
    ld = jsonld(h)
    assert ld["@type"] == "WebPage" and ld["about"]["name"] == "GPTBot"
    assert "author" not in ld and "publisher" not in ld["about"]       # we never claim to speak for the operator
    assert "document.getElementById('ssr').remove()" in h              # browsers see the app, not two copies
    assert h.count('<div id="m_about"') == 1                            # the app shell is still all there


async def test_pages_and_json_never_expose_ips_or_sites(world):
    ac, _, slugs = world
    for slug in slugs.values():
        page = ssr((await ac.get(f"/bot/{slug}")).text)
        rec = (await ac.get(f"/bot/{slug}.json")).text
        for secret in (GPT_IP, PY_IP, SITE, "203.0.113", "20.171.207"):
            assert secret not in page and secret not in rec, (slug, secret)
        j = json.loads(rec)
        assert not {"last_site", "recent", "places", "fp", "ua_host"} & set(j)


async def test_unidentified_bot_and_json_record(world):
    ac, _, slugs = world
    h = (await ac.get(f"/bot/{slugs['heuristic']}")).text
    assert "unidentified bot, observed behaviour | BotSpotter</title>" in h
    assert "Looks like a Python script (requests library)" in ssr(h)
    r = await ac.get(f"/bot/{slugs['known'].upper()}.json")             # slugs are case-insensitive
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    j = r.json()
    assert j["identified_as"] == "GPTBot" and j["operator"] == "OpenAI" and j["hits"] == 3
    assert j["about"]["block_with"] == "User-agent: GPTBot\nDisallow: /" and j["about"]["identity_checkable"] is True
    assert j["about"]["source"] == "summary of the operator's public documentation"
    assert j["disclaimer"] == DISCLAIMER and j["countries"] == ["US"]


async def test_unknown_bot_is_404_and_noindex(world):
    ac, _, _ = world
    r = await ac.get("/bot/no-such-bot-0000")
    assert r.status_code == 404 and '<meta name="robots" content="noindex">' in r.text and 'id="ssr"' not in r.text
    assert (await ac.get("/bot/no-such-bot-0000.json")).status_code == 404


async def test_claimed_fields_are_escaped_everywhere(world):
    ac, counters, slugs = world
    fp = (await counters.r.get(f"bs:name:{slugs['heuristic']}")).decode()
    evil = '</script><script>alert(1)</script><img src=x onerror=alert(2)>'
    await counters.r.hset(f"bs:bot:{fp}", mapping={"claimed_at": 1.8e9, "desc": evil, "display_name": evil})
    h = (await ac.get(f"/bot/{slugs['heuristic']}")).text
    assert evil not in h and "<img src=x" not in h
    assert "&lt;/script&gt;&lt;script&gt;alert(1)" in ssr(h)
    ld_raw = re.search(r'<script type="application/ld\+json">(\{"@context": "https://schema.org", "@type": "WebPage".*?)</script>', h, re.S).group(1)
    assert "<" not in ld_raw and json.loads(ld_raw)["about"]["name"] == evil


async def test_llms_txt_and_robots_pointer(world):
    ac, _, slugs = world
    r = await ac.get("/llms.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    t = r.text
    assert t.startswith("# BotSpotter\n\n> ")
    assert f"- [GPTBot (OpenAI)](https://botspotter.app/bot/{slugs['known']}): Collects public pages" in t
    assert slugs["heuristic"] not in t                                  # only known bots are listed by name
    assert "/v1/check/robots?site=" in t and DISCLAIMER in t
    assert "https://botspotter.app/llms.txt" in (await ac.get("/robots.txt")).text


async def test_app_pages_have_their_own_canonical(world):
    """Search Console 2026-12-27: the app pages all carried the home page's canonical, so Google treated them as
    copies of "/" ("Alternative page with proper canonical tag")."""
    ac, _, _ = world
    canon = lambda h: re.search(r'<link rel="canonical" href="([^"]*)">', h).group(1)
    assert canon((await ac.get("/")).text) == "https://botspotter.app/"
    for path in ("/about", "/check", "/sensors", "/terms", "/claim", "/stats"):
        h = (await ac.get(path)).text
        assert canon(h) == f"https://botspotter.app{path}", path
        assert h.count('<link rel="canonical"') == 1 and "| BotSpotter</title>" in h, path
        assert f'<meta property="og:url" content="https://botspotter.app{path}">' in h, path
    assert canon((await ac.get("/check", params={"site": "nytimes.com"})).text) == "https://botspotter.app/check"
    admin = (await ac.get("/admin")).text
    assert '<meta name="robots" content="noindex">' in admin
    titles = {re.search(r"<title>(.*?)</title>", (await ac.get(p)).text).group(1) for p in ("/about", "/check", "/sensors", "/terms", "/claim")}
    assert len(titles) == 5                                              # no two pages share a title
