"""Public read API + the portal page.

GET /                      the portal (static, from web/)
GET /v1/snapshot           live counters (Cache-Control: max-age=2 -> CDN absorbs the crowd)
GET /v1/map?precision=2|3|4  geohash buckets for the map
GET /v1/bots/{slug}        one bot's profile
GET /v1/search?q=          name search (prefix, then substring)
GET /v1/feed               newly discovered bots
GET /v1/sightings          live ticker of recent hits (bot, site, country)
POST /v1/claims            start a claim (slug, email, method)  → token + instructions
GET  /v1/claims/{token}    claim status; returns owner_key once verified
POST /v1/claims/{token}/check   verify via /.well-known file
GET  /verify/{token}       the claimed BOT fetches this; fingerprint must match
PATCH /v1/bots/{slug}      X-BS-Owner: <owner_key> — rename / describe / homepage / operator / category
GET /v1/sensors            leaderboard of sites that caught the most bots
GET /healthz

Reads Redis only. Every request to this service is ALSO run through the
classifier: the portal is its own sensor, so bots that come to look at
themselves get counted under site "botspotter-portal".
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import hashlib
import hmac
import secrets
import time
import urllib.parse

import orjson
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import agentpage
from ..config import settings
from ..avatar import avatar_svg
from ..audience import build_ledger, ledger_csv, visits_csv
from ..check import Checker, crawler_catalog
from ..claims import Claims
from ..counters import Counters
from ..enroll import Enrollment, Sessions, github_exchange, normalize_domain
from ..enrich import Enricher
from ..models import SensorHit
from ..store import make_store
from ..stream import make_stream

WEB_DIR = Path(__file__).resolve().parents[2] / "web"
PORTAL_SITE = "botspotter-portal"


def create_app(counters: Counters | None = None, stream=None, enricher: Enricher | None = None,
               self_sensor: bool = True, store=None, admin_key: str | None = None,
               enrollment: Enrollment | None = None, exchange=None, checker: Checker | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.counters = counters or Counters.from_url()
        app.state.stream = stream or make_stream()
        app.state.store = store or make_store()
        app.state.enricher = enricher or Enricher()
        app.state.claims = Claims(app.state.counters)
        app.state.admin_key = settings.admin_key if admin_key is None else admin_key
        app.state.sessions = Sessions(settings.session_secret or secrets.token_hex(32))   # unset secret: sessions die with the process
        app.state.enroll = enrollment or Enrollment(app.state.counters.r, app.state.enricher.geo)
        app.state.exchange = exchange or github_exchange
        app.state.checker = checker or Checker(app.state.counters.r, app.state.enricher.verifier)
        app.state.oauth_enabled = bool(settings.github_client_id and settings.github_client_secret) or exchange is not None
        await app.state.stream.start()
        await app.state.store.start()
        yield
        await app.state.store.stop()
        await app.state.stream.stop()

    app = FastAPI(title="BotSpotter API", lifespan=lifespan)
    ttl = settings.api_cache_ttl

    def cached(payload, max_age: int = ttl) -> Response:
        return Response(orjson.dumps(payload), media_type="application/json",
                        headers={"Cache-Control": f"public, max-age={max_age}, s-maxage={max_age}"})

    if self_sensor:
        @app.middleware("http")
        async def portal_sensor(request: Request, call_next):
            response = await call_next(request)
            try:
                h = request.headers
                ip = h.get("cf-connecting-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip() \
                    or (request.client.host if request.client else "")
                hit = SensorHit(ua=h.get("user-agent", ""), headers=list(h.keys()), ip=ip,
                                cf_country=h.get("cf-ipcountry", ""), ja4=h.get("x-bs-ja4", ""),
                                method=request.method, status=response.status_code, path=request.url.path)
                ev = request.app.state.enricher.bot_event(hit, PORTAL_SITE)
                if ev is not None:
                    await request.app.state.stream.publish(settings.topic_bot_events, ev.fp.encode(), ev.to_bytes())
            except Exception:  # never let the sensor break a page view
                pass
            return response

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "service": "api"}

    @app.get("/v1/snapshot")
    async def snapshot(request: Request):
        snap = await request.app.state.counters.read_snapshot()
        if snap is None:  # aggregator hasn't written one yet
            snap = await request.app.state.counters.build_snapshot()
        return cached(snap)

    @app.get("/v1/map")
    async def map_buckets(request: Request, precision: int = Query(3, ge=2, le=4), limit: int = Query(3000, le=10000)):
        return cached({"precision": precision, "buckets": await request.app.state.counters.map_buckets(precision, limit)}, 5)

    @app.get("/v1/bots/{slug}")
    async def bot(request: Request, slug: str):
        b = await request.app.state.counters.bot_by_slug(slug.lower())
        if b is None:
            raise HTTPException(404, "no bot by that name — yet")
        return cached(b, 10)

    @app.get("/v1/search")
    async def search(request: Request, q: str = Query(min_length=1, max_length=64), limit: int = Query(20, le=50)):
        return cached({"q": q, "results": await request.app.state.counters.search(q, limit)}, 10)

    @app.get("/v1/feed")
    async def feed(request: Request, limit: int = Query(50, le=200)):
        return cached({"feed": await request.app.state.counters.feed(limit)}, 5)

    @app.get("/v1/sightings")
    async def sightings(request: Request, limit: int = Query(50, le=100)):
        """Live ticker: the most recent bot hits across every sensor."""
        return cached({"sightings": await request.app.state.counters.sightings(limit)}, 2)

    # ------------------------------------------------------------ claims
    def _ip(request: Request) -> str:
        h = request.headers
        return (h.get("cf-connecting-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip()
                or (request.client.host if request.client else ""))

    @app.post("/v1/claims", status_code=201)
    async def create_claim(request: Request):
        try:
            body = orjson.loads(await request.body() or b"{}")
        except Exception:
            raise HTTPException(400, "bad json")
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "botspotter.app"
        scheme = "http" if host.startswith(("localhost", "127.")) else "https"
        res = await request.app.state.claims.create(str(body.get("slug", "")), str(body.get("email", "")),
                                                    str(body.get("method", "fetch")), _ip(request), f"{scheme}://{host}")
        return Response(orjson.dumps(res.body), status_code=res.status, media_type="application/json")

    @app.get("/v1/claims/{token}")
    async def claim_status(request: Request, token: str):
        res = await request.app.state.claims.status(token)
        return Response(orjson.dumps(res.body), status_code=res.status, media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    @app.post("/v1/claims/{token}/check")
    async def claim_check_wellknown(request: Request, token: str):
        res = await request.app.state.claims.check_wellknown(token)
        return Response(orjson.dumps(res.body), status_code=res.status, media_type="application/json")

    @app.get("/verify/{token}")
    async def verify_fetch(request: Request, token: str):
        """The bot being claimed must fetch this. We fingerprint THIS request."""
        h = request.headers
        hit = SensorHit(ua=h.get("user-agent", ""), headers=list(h.keys()), ip=_ip(request),
                        cf_country=h.get("cf-ipcountry", ""), ja4=h.get("x-bs-ja4", ""), path=request.url.path)
        ev = request.app.state.enricher.bot_event(hit, PORTAL_SITE)
        res = await request.app.state.claims.verify_fetch(token, ev.fp if ev else None)
        return Response(orjson.dumps(res.body), status_code=res.status, media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    @app.patch("/v1/bots/{slug}")
    async def update_bot(request: Request, slug: str):
        owner_key = request.headers.get("x-bs-owner", "")
        bot = await request.app.state.claims.authorize(slug, owner_key)
        if bot is None:
            raise HTTPException(403, "invalid owner key for this bot")
        try:
            patch = orjson.loads(await request.body() or b"{}")
        except Exception:
            raise HTTPException(400, "bad json")
        res = await request.app.state.claims.update(bot, patch)
        return Response(orjson.dumps(res.body), status_code=res.status, media_type="application/json")

    # ------------------------------------------------------------ discoverability
    @app.get("/robots.txt")
    async def robots():
        # We WANT bots here: that is the product. Everyone is welcome; please come often.
        body = "User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /v1/admin/\nSitemap: https://botspotter.app/sitemap.xml\n\n# Hello, bot. You are being counted — and named. See /claim to claim your name. Guide for LLMs and agents: https://botspotter.app/llms.txt\n"
        return Response(body, media_type="text/plain", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/llms.txt")
    async def llms(request: Request):
        """Plain-text guide for LLMs and agents (llmstxt.org): what this is and where the plain pages are."""
        body = agentpage.llms_txt(await request.app.state.counters.bot_index(2000))
        return Response(body, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/sitemap.xml")
    async def sitemap(request: Request):
        # Every named bot (not just the capped discovery feed), so crawlers can find all of them. Sitemap limit is
        # 50k URLs; we cap at 5,000 bots. /check?site=… pages are left out since 2026-12-27: their result is drawn by
        # the app, so to Google they are copies of /check (Search Console: "Duplicate, Google chose different canonical").
        from urllib.parse import quote
        urls = ["https://botspotter.app/", "https://botspotter.app/about", "https://botspotter.app/check",
                "https://botspotter.app/sensors", "https://botspotter.app/claim", "https://botspotter.app/terms"]
        # Bot pages carry <lastmod> = the day the bot was last seen, so crawlers revisit active bots first.
        entries = [(u, "") for u in urls]
        entries += [(f"https://botspotter.app/bot/{quote(slug)}", day) for slug, day in await request.app.state.counters.bot_sitemap(5000)]
        xml = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + \
              "".join(f"<url><loc>{u.replace('&', '&amp;')}</loc>{f'<lastmod>{d}</lastmod>' if d else ''}</url>" for u, d in entries) + "</urlset>"
        return Response(xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=600"})

    @app.get("/feed.xml")
    async def rss(request: Request):
        """RSS of newly discovered bots — subscribe, embed, or let aggregators pick it up."""
        from datetime import datetime, timezone
        from xml.sax.saxutils import escape as x

        items = await request.app.state.counters.feed(50)
        def rfc822(ts): return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
        body = "".join(
            f"<item><title>{x(i['name'])} discovered ({x(i.get('operator') or 'unidentified')})</title>"
            f"<link>https://botspotter.app/bot/{x(i['slug'])}</link><guid>https://botspotter.app/bot/{x(i['slug'])}</guid>"
            f"<pubDate>{rfc822(i['ts'])}</pubDate><description>{x(i['ua_family'])} · first seen in {x(i.get('country',''))} on {i.get('sites',1)} site(s)</description></item>"
            for i in items)
        xml = ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>BotSpotter — newly discovered AI bots</title>'
               '<link>https://botspotter.app/</link><description>Every AI bot on the internet, counted and named.</description>'
               f'{body}</channel></rss>')
        return Response(xml, media_type="application/rss+xml", headers={"Cache-Control": "public, max-age=300"})

    @app.get("/avatar/{slug}.svg")
    async def avatar(request: Request, slug: str, size: int = Query(160, ge=24, le=512)):
        """Deterministic robot avatar for a bot (drawn from its fingerprint; no third-party images)."""
        b = await request.app.state.counters.bot_by_slug(slug.lower())
        if b is None:
            raise HTTPException(404, "no bot by that name")
        return Response(avatar_svg(b["fp"], b["name"], size), media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400, immutable"})

    @app.get("/badge/{site}.svg")
    async def badge(request: Request, site: str):
        """Live shields-style badge for a sensor site: 'AI bots spotted here · 1,234'."""
        from xml.sax.saxutils import escape as x

        site = site[:40]
        hits = await request.app.state.counters.r.zscore("bs:sensors", site)
        n = f"{int(hits):,}" if hits else "0"
        left, right = "AI bots spotted here", n
        lw, rw = 7 * len(left) + 12, 7 * len(right) + 14
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{lw+rw}" height="20" role="img" aria-label="{x(left)}: {x(right)}">'
               f'<rect width="{lw}" height="20" rx="3" fill="#0e1220"/><rect x="{lw}" width="{rw}" height="20" rx="3" fill="#c6ff4d"/>'
               f'<rect x="{lw-3}" width="6" height="20" fill="#c6ff4d"/>'
               f'<g font-family="Verdana,DejaVu Sans,sans-serif" font-size="11"><text x="6" y="14" fill="#e8ecf5">{x(left)}</text>'
               f'<text x="{lw+7}" y="14" fill="#07090f" font-weight="bold">{x(right)}</text></g></svg>')
        return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=300"})

    @app.get("/v1/stats/humans")
    async def stats_humans(request: Request, days: int = Query(90, ge=1, le=1100)):
        """Audience report: daily uniques, views, bot hits, countries, sources. Public, cacheable."""
        return cached(await request.app.state.counters.human_report(days), 300)

    @app.get("/v1/stats/humans.csv")
    async def stats_humans_csv(request: Request, days: int = Query(365, ge=1, le=1100)):
        rep = await request.app.state.counters.human_report(days)
        lines = ["date,views,unique_humans,bot_hits,top_countries,top_sources"]
        for r in rep["daily"]:
            cc = " ".join(f"{c}:{n}" for c, n in r["top_countries"]); src = " ".join(f"{c}:{n}" for c, n in r["top_sources"])
            lines.append(f'{r["date"]},{r["views"]},{r["unique_humans"]},{r["bot_hits"]},"{cc}","{src}"')
        return Response("\n".join(lines) + "\n", media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=botspotter-audience.csv", "Cache-Control": "public, max-age=300"})

    # ---- accounts + self-serve sensor enrollment ----------------------------------
    # Keys are issued only to an authenticated GitHub user who proved control of the
    # domain (DNS TXT or /.well-known file). See botspotter/enroll.py and docs/sensors.rst.
    COOKIE = "bs_session"

    def _user_id(request: Request) -> int:
        uid = request.app.state.sessions.read(request.cookies.get(COOKIE))
        if uid is None:
            raise HTTPException(401, "sign in first")
        return uid

    def _secure(request: Request) -> bool:
        return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"

    @app.get("/auth/github")
    async def auth_github(request: Request):
        if not request.app.state.oauth_enabled:
            raise HTTPException(503, "sign-in is not enabled on this server (BS_GITHUB_CLIENT_ID unset)")
        state = secrets.token_urlsafe(16)
        q = urllib.parse.urlencode({"client_id": settings.github_client_id, "state": state,
                                    "redirect_uri": settings.public_url.rstrip("/") + "/auth/github/callback"})
        resp = RedirectResponse("https://github.com/login/oauth/authorize?" + q, status_code=302)
        resp.set_cookie("bs_oauth_state", state, max_age=600, httponly=True, secure=_secure(request), samesite="lax")
        return resp

    @app.get("/auth/github/callback")
    async def auth_github_callback(request: Request, code: str = "", state: str = ""):
        if not request.app.state.oauth_enabled:
            raise HTTPException(503, "sign-in is not enabled")
        if not code or not state or not hmac.compare_digest(state, request.cookies.get("bs_oauth_state", "")):
            raise HTTPException(400, "bad OAuth state — start again from /sensors")
        try:
            u = await request.app.state.exchange(code)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"GitHub sign-in failed: {exc}")
        await request.app.state.enroll.upsert_user(u)
        resp = RedirectResponse("/sensors", status_code=302)
        resp.set_cookie(COOKIE, request.app.state.sessions.issue(u.id), max_age=30 * 86400, httponly=True,
                        secure=_secure(request), samesite="lax")
        resp.delete_cookie("bs_oauth_state")
        return resp

    @app.get("/auth/logout")
    async def auth_logout():
        resp = RedirectResponse("/sensors", status_code=302)
        resp.delete_cookie(COOKIE)
        return resp

    @app.get("/v1/me")
    async def me(request: Request):
        uid = request.app.state.sessions.read(request.cookies.get(COOKIE))
        u = await request.app.state.enroll.user(uid) if uid else None
        return Response(orjson.dumps({"user": u, "oauth_enabled": request.app.state.oauth_enabled}),
                        media_type="application/json", headers={"Cache-Control": "private, no-store"})

    def _r(res) -> Response:
        return Response(orjson.dumps(res.body), status_code=res.status, media_type="application/json",
                        headers={"Cache-Control": "private, no-store"})

    @app.get("/v1/sites/mine")
    async def sites_mine(request: Request):
        uid = _user_id(request)
        return Response(orjson.dumps({"sites": await request.app.state.enroll.my_sites(uid)}), media_type="application/json",
                        headers={"Cache-Control": "private, no-store"})

    @app.post("/v1/sites")
    async def sites_add(request: Request):
        uid = _user_id(request)
        body = orjson.loads(await request.body() or b"{}")
        return _r(await request.app.state.enroll.add_site(uid, str(body.get("domain", ""))))

    @app.post("/v1/sites/{domain}/verify")
    async def sites_verify(request: Request, domain: str):
        uid = _user_id(request)
        d = normalize_domain(domain)
        if not d:
            raise HTTPException(400, "bad domain")
        return _r(await request.app.state.enroll.verify(uid, d))

    @app.post("/v1/sites/{domain}/rotate")
    async def sites_rotate(request: Request, domain: str):
        uid = _user_id(request)
        return _r(await request.app.state.enroll.rotate_key(uid, normalize_domain(domain) or ""))

    @app.delete("/v1/sites/{domain}")
    async def sites_remove(request: Request, domain: str):
        uid = _user_id(request)
        return _r(await request.app.state.enroll.remove_site(uid, normalize_domain(domain) or ""))

    # ---- owner-only audience ledger -------------------------------------------------
    def _admin(request: Request, key: str = "") -> None:
        """404 (not 401) when no key is configured or it doesn't match: the route's
        existence is not advertised. Header for the page, ?key= for CSV downloads."""
        want = request.app.state.admin_key
        got = request.headers.get("x-bs-admin") or key
        if not want or not got or not hmac.compare_digest(got, want):
            raise HTTPException(404, "not found")

    async def _visits(request: Request, days: int):
        return await request.app.state.store.visits_since(time.time() - days * 86400)

    # ---- client-side error reports (so a phone failure is visible in /admin) -------------
    @app.post("/v1/client-error", status_code=204)
    async def client_error(request: Request):
        r = request.app.state.counters.r
        ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
        rl = f"bs:cerr:rl:{hashlib.sha256(ip.encode()).hexdigest()[:16]}"
        n = await r.incr(rl)
        if n == 1:
            await r.expire(rl, 3600)
        if n > 20:
            return Response(status_code=204)
        try:
            body = orjson.loads((await request.body())[:2000] or b"{}")
        except Exception:
            return Response(status_code=204)
        item = {"ts": time.time(), "m": str(body.get("m", ""))[:300], "s": str(body.get("s", ""))[:120],
                "p": str(body.get("p", "/"))[:64], "ua": request.headers.get("user-agent", "")[:200]}
        p = r.pipeline(transaction=False)
        p.lpush("bs:client_errors", orjson.dumps(item)); p.ltrim("bs:client_errors", 0, 199)
        await p.execute()
        return Response(status_code=204)

    @app.get("/v1/admin/client-errors")
    async def admin_client_errors(request: Request, key: str = ""):
        _admin(request, key)
        rows = [orjson.loads(x) for x in await request.app.state.counters.r.lrange("bs:client_errors", 0, 199)]
        return Response(orjson.dumps({"errors": rows}), media_type="application/json", headers={"Cache-Control": "private, no-store"})

    @app.get("/v1/admin/visitors")
    async def admin_visitors(request: Request, days: int = Query(90, ge=1, le=1100), key: str = ""):
        _admin(request, key)
        return Response(orjson.dumps(build_ledger(await _visits(request, days), days)), media_type="application/json",
                        headers={"Cache-Control": "private, no-store"})

    @app.get("/v1/admin/visitors.csv")
    async def admin_visitors_csv(request: Request, days: int = Query(1100, ge=1, le=1100), key: str = ""):
        _admin(request, key)
        body = ledger_csv(build_ledger(await _visits(request, days), days))
        return Response(body, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=botspotter-visitors.csv",
                                                              "Cache-Control": "private, no-store"})

    @app.get("/v1/admin/visits.csv")
    async def admin_visits_csv(request: Request, days: int = Query(1100, ge=1, le=1100), key: str = ""):
        _admin(request, key)
        return Response(visits_csv(await _visits(request, days)), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=botspotter-visits.csv", "Cache-Control": "private, no-store"})

    # ---- live map stream ------------------------------------------------------------
    @app.get("/v1/live")
    async def live(request: Request):
        """Server-sent events: one JSON line per bot sighting, within a second of the
        hit (aggregator -> Redis pub/sub -> here). A comment line every 15 s keeps
        proxies from timing out. Not cached, not compressed (Caddy config)."""
        from ..counters import LIVE_CHANNEL

        async def gen():
            r = request.app.state.counters.r
            pubsub = r.pubsub()
            await pubsub.subscribe(LIVE_CHANNEL)
            yield b"retry: 3000\n\n"
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                    if msg is None:
                        yield b": keepalive\n\n"
                        continue
                    yield b"data: " + msg["data"] + b"\n\n"
            finally:
                try:
                    await pubsub.unsubscribe(LIVE_CHANNEL)
                    await pubsub.aclose()
                except Exception:  # pragma: no cover
                    pass

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
                                          "Connection": "keep-alive"})


    # ---- check any site: robots.txt vs AI crawlers, and "is this IP really that bot?" ----
    # Public, no sign-in. See botspotter/check.py for the SSRF guard, cache and rate limit.
    def _visitor_ip(request: Request) -> str:
        return request.headers.get("cf-connecting-ip") or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() \
            or (request.client.host if request.client else "")

    @app.get("/v1/check/robots")
    async def check_robots(request: Request, site: str = Query(..., min_length=1, max_length=253)):
        chk = request.app.state.checker
        if not await chk.allowed(_visitor_ip(request)):
            raise HTTPException(429, "too many checks from this network; try again in an hour")
        out = await chk.robots(site)
        if "error" in out:
            return Response(orjson.dumps(out), status_code=out.get("status", 400), media_type="application/json",
                            headers={"Cache-Control": "no-store"})
        return Response(orjson.dumps(out), media_type="application/json", headers={"Cache-Control": "public, max-age=300"})

    @app.get("/v1/check/ip")
    async def check_ip(request: Request, ip: str = Query(..., max_length=64), bot: str = Query(..., max_length=40)):
        out = request.app.state.checker.ip(ip, bot)
        code = out.pop("status", 200) if "error" in out else 200
        return Response(orjson.dumps(out), status_code=code, media_type="application/json", headers={"Cache-Control": "no-store"})

    @app.get("/v1/check/crawlers")
    async def check_crawlers(request: Request):
        chk = request.app.state.checker
        return cached({**crawler_catalog(), "popular": await chk.popular(8), "totals": await chk.totals()}, 60)

    @app.get("/v1/sites")
    async def sites(request: Request):
        """Sensor sites and their (city-level) locations, for the map."""
        return cached({"sites": request.app.state.counters.sites.public() + await request.app.state.enroll.public_sites()}, 300)

    @app.get("/v1/sensors")
    async def sensors(request: Request, limit: int = Query(20, le=100)):
        return cached({"sensors": await request.app.state.counters.top_sensors(limit)}, 30)

    if WEB_DIR.exists():
        @app.get("/")
        async def index():
            return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "public, max-age=60"})

        @app.get("/about")
        @app.get("/check")
        @app.get("/sensors")
        @app.get("/terms")
        @app.get("/claim")
        @app.get("/stats")
        @app.get("/admin")
        async def static_page(request: Request):
            # Own canonical/title/description per page (agentpage.page_shell); the shell's default points at "/".
            shell = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            return HTMLResponse(agentpage.page_shell(shell, request.url.path), headers={"Cache-Control": "public, max-age=60"})

        @app.get("/bot/{slug}")
        async def bot_page(request: Request, slug: str):
            # Facts written into the HTML on the server, so agents that do not run JavaScript can read
            # (and cite) the page; /bot/<slug>.json is the same record as JSON. See agentpage.py.
            want_json = slug.endswith(".json")
            key = (slug[:-5] if want_json else slug).lower()
            b = await request.app.state.counters.bot_by_slug(key)
            if want_json:
                if b is None:
                    raise HTTPException(404, "no bot by that name — yet")
                return Response(orjson.dumps(agentpage.public_record(b)), media_type="application/json",
                                headers={"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"})
            shell = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            if b is None:
                return HTMLResponse(agentpage.not_found(shell), status_code=404, headers={"Cache-Control": "public, max-age=60"})
            return HTMLResponse(agentpage.render(shell, b), headers={"Cache-Control": "public, max-age=300"})

        # Site icon at fixed root paths: Google only shows a favicon it can fetch as a file (not a data: URL).
        icon_types = {"favicon.ico": "image/x-icon", "favicon.svg": "image/svg+xml", "apple-touch-icon.png": "image/png"}

        @app.get("/favicon.ico")
        @app.get("/favicon.svg")
        @app.get("/apple-touch-icon.png")
        async def site_icon(request: Request):
            name = request.url.path.lstrip("/")
            return FileResponse(WEB_DIR / name, media_type=icon_types[name], headers={"Cache-Control": "public, max-age=86400"})

        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    return app


app = create_app()


def main() -> None:  # `botspotter-api`
    import uvicorn

    uvicorn.run("botspotter.api.app:app", host="0.0.0.0", port=8000, loop="uvloop", http="httptools")
