"""Live state in Redis: counters, bot registry cache, map buckets,
human-visitor HyperLogLog, discovery feed and the snapshot.

Key layout (all prefixed ``bs:``)::

  bs:total                          total bot hits, all time
  bs:total:d:<YYYYMMDD>             bot hits per UTC day (expires 400d)
  bs:total:h:<YYYYMMDDHH>           bot hits per UTC hour (expires 14d)
  bs:bots                           ZSET fp -> hit count
  bs:bot:<fp>                       HASH name, slug, ua_family, kind, operator, category,
                                    label, first_seen, last_seen, sites(HLL key), fam
  bs:bot:<fp>:h:<YYYYMMDDHH>        per-bot hourly hits (sparkline, expires 14d)
  bs:bot:<fp>:countries             ZSET country -> hits
  bs:bot:<fp>:gh                    ZSET geohash(3) -> hits (where this bot comes from; map focus)
  bs:bot:<fp>:sites                 HLL of site ids (how many sites it crawled)
  bs:bot:<fp>:recent                LIST of last 25 sightings {ts,site,country,gh} (newest first)
  bs:sightings                      LIST of last 100 sightings across all bots (live ticker)
  bs:sensor:<site>                  HASH last_seen, last_bot (per-sensor status for owners)
  bs:live                           PUB/SUB channel: one message per sighting with origin + sensor location (/v1/live)
  bs:impostors / bs:verified        counters of known bots whose IP failed / passed the operator's published ranges
  bs:impostors:op                   ZSET operator -> impostor hits;  bs:cloud  ZSET hosting label -> hits
  bs:cat:h:<YYYYMMDDHH>             ZSET category -> hits per hour (category sparkline)
  bs:name:<slug>                    fp (exact-name lookup)
  bs:names                          ZSET slug -> 0 (prefix search via ZRANGEBYLEX)
  bs:fam:<fam>                      ZSET fp -> first_seen (lineage: "evolved from")
  bs:country                        ZSET country -> hits
  bs:cat                            ZSET category -> hits
  bs:op                             ZSET operator -> hits
  bs:gh:<p>                         ZSET geohash(precision p) -> hits   (p in 2,3,4)
  bs:discover:<fp>                  SET of site ids seen in window (expires)
  bs:feed                           LIST of discovered-bot JSON (newest first, capped)
  bs:humans:views                   total portal page views (all time)
  bs:humans:views:d:<YYYYMMDD>      views per day
  bs:humans:hll:d:<YYYYMMDD>        HLL unique humans per day
  bs:humans:hll:w:<YYYYWW>          HLL unique humans per ISO week
  bs:humans:hll:all                 HLL unique humans all time (fed with the stable
                                    hash `vs`, so a returning person counts once)
  bs:humans:hll:h:<YYYYMMDDHH>      HLL unique humans per hour (today's peak; expires 14d)
  bs:humans:country                 ZSET country -> human views
  bs:humans:source                  ZSET referrer source (domain / 'direct') -> human views
  bs:humans:source:d:<YYYYMMDD>     same, per day
  bs:sensors                        ZSET site -> hits
  bs:snapshot                       JSON string, rewritten every second by aggregator
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import orjson
import redis.asyncio as aioredis

from .config import settings
from .fingerprint import slugify_name
from .sensors import SensorSites
from .models import BotEvent, PortalVisit
from .profile import behaviour as profile_behaviour, about as profile_about, blurb as profile_blurb

log = logging.getLogger("botspotter.counters")

FEED_MAX = 200
TOP_N = 25
DAILY_TTL = 1100 * 86400  # keep daily human/bot aggregates ~3 years (reach evidence)
PRESENCE_WINDOW_S = 90   # a heartbeat every 30 s; 3 missed = gone
RECENT_MAX = 25
SIGHTINGS_MAX = 100
LIVE_CHANNEL = "bs:live"  # Redis pub/sub channel for the live map


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d")


def _hour(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H")


def _week(ts: float) -> str:
    d = datetime.fromtimestamp(ts, tz=timezone.utc).isocalendar()
    return f"{d[0]}{d[1]:02d}"


class Counters:
    def __init__(self, r: aioredis.Redis, sites: SensorSites | None = None, verifier=None):
        self.r = r
        self.sites = sites or SensorSites()
        from .verify import Verifier

        self.verifier = verifier or Verifier()   # only for status in the snapshot (which operators are checkable)
        self._site_loc: dict[str, dict] = {}
        self._site_loc_at = 0.0

    async def _refresh_site_locations(self, sites: set[str]) -> None:
        """Locations of self-serve enrolled sites (bs:site:<domain>), refreshed at most
        once a minute so a hot ingest path costs one pipeline per minute, not per batch."""
        now = time.time()
        missing = [x for x in sites if x not in self._site_loc and x not in self.sites.sites]
        if not missing and now - self._site_loc_at < 60:
            return
        self._site_loc_at = now
        p = self.r.pipeline(transaction=False)
        wanted = sorted(set(missing) | set(self._site_loc))
        for d in wanted:
            p.hmget(f"bs:site:{d}", "status", "lat", "lon", "city")
        for d, (st, la, lo, ci) in zip(wanted, await p.execute()):
            if st and st.decode() == "verified":
                self._site_loc[d] = {"lat": float(la or 0), "lon": float(lo or 0), "city": (ci or b"").decode()}

    @classmethod
    def from_url(cls, url: str | None = None) -> "Counters":
        return cls(aioredis.from_url(url or settings.redis_url, decode_responses=False))

    # ------------------------------------------------------------------ bots
    async def record_bot_events(self, events: list[BotEvent]) -> list[dict]:
        """Apply a batch of bot events. Returns newly discovered bots (for
        the feed and for the Postgres registry insert)."""
        if not events:
            return []
        new_fps: list[str] = []
        # First pass: which fingerprints are brand new? (one round trip)
        fps = list({e.fp for e in events})
        exists = await self.r.pipeline(transaction=False)
        for fp in fps:
            exists.exists(f"bs:bot:{fp}")
        flags = await exists.execute()
        unseen = {fp for fp, f in zip(fps, flags) if not f}

        # Arc destinations: packaged sensors.json, else sites enrolled self-serve (Redis), cached 60 s.
        await self._refresh_site_locations({e.site for e in events})
        p = self.r.pipeline(transaction=False)
        p.setnx("bs:profile:since", time.time())   # when per-bot behaviour counting started
        live: list[bytes] = []
        for e in events:
            ts = e.ts
            d, h = _day(ts), _hour(ts)
            p.incr("bs:total")
            p.incr(f"bs:total:d:{d}")
            p.expire(f"bs:total:d:{d}", DAILY_TTL)
            p.incr(f"bs:total:h:{h}")
            p.expire(f"bs:total:h:{h}", 14 * 86400)
            p.zincrby("bs:bots", 1, e.fp)
            p.zincrby("bs:country", 1, e.country)
            p.zincrby("bs:cat", 1, e.category)
            p.zincrby("bs:op", 1, e.operator)
            p.zincrby("bs:sensors", 1, e.site)
            p.hset(f"bs:sensor:{e.site}", mapping={"last_seen": ts, "last_bot": e.name})
            for prec in (2, 3, 4):
                p.zincrby(f"bs:gh:{prec}", 1, e.gh[:prec])
            p.incr(f"bs:bot:{e.fp}:h:{h}")
            p.expire(f"bs:bot:{e.fp}:h:{h}", 14 * 86400)
            p.zincrby(f"bs:bot:{e.fp}:countries", 1, e.country)
            p.zincrby(f"bs:bot:{e.fp}:gh", 1, e.gh[:3])
            p.pfadd(f"bs:bot:{e.fp}:sites", e.site)
            p.hset(f"bs:bot:{e.fp}", mapping={"last_seen": ts, "last_country": e.country, "last_site": e.site})
            # Observed behaviour for the bot page (profile.py). Counted from 2026-11-22 on.
            if e.hit_robots:
                p.incr(f"bs:bot:{e.fp}:robots")
            if e.cloud or e.org:
                p.zincrby(f"bs:bot:{e.fp}:net", 1, e.cloud or e.org)
            if e.verified:
                p.zincrby(f"bs:bot:{e.fp}:verdict", 1, e.verified)
            sighting = orjson.dumps({"ts": ts, "site": e.site, "country": e.country, "gh": e.gh,
                                     "fp": e.fp, "name": e.name, "category": e.category,
                                     "city": e.city, "cloud": e.cloud, "verified": e.verified})
            p.lpush(f"bs:bot:{e.fp}:recent", sighting)
            # Live map: every sighting is also published for /v1/live (SSE). Fire-and-forget;
            # nobody listening costs nothing. Includes exact origin + the sensor's location.
            dst = self._site_loc.get(e.site) or self.sites.location(e.site)
            live.append(orjson.dumps({
                "ts": ts, "name": e.name, "slug": slugify_name(e.name), "fp": e.fp, "operator": e.operator,
                "category": e.category, "verified": e.verified, "country": e.country, "city": e.city,
                "cloud": e.cloud, "lat": e.lat, "lon": e.lon, "site": e.site,
                "dlat": dst["lat"], "dlon": dst["lon"], "dcity": dst["city"]}))
            if e.verified == "impostor":
                p.incr("bs:impostors")
                p.zincrby("bs:impostors:op", 1, e.operator)
            elif e.verified == "verified":
                p.incr("bs:verified")
            if e.cloud:
                p.zincrby("bs:cloud", 1, e.cloud)
            p.ltrim(f"bs:bot:{e.fp}:recent", 0, RECENT_MAX - 1)
            p.lpush("bs:sightings", sighting)
            p.zincrby(f"bs:cat:h:{h}", 1, e.category)
            p.expire(f"bs:cat:h:{h}", 14 * 86400)
            if e.fp in unseen:
                slug = slugify_name(e.name)
                p.hsetnx(f"bs:bot:{e.fp}", "name", e.name)
                p.hsetnx(f"bs:bot:{e.fp}", "slug", slug)
                p.hsetnx(f"bs:bot:{e.fp}", "ua_family", e.ua_family)
                p.hsetnx(f"bs:bot:{e.fp}", "kind", e.kind)
                p.hsetnx(f"bs:bot:{e.fp}", "operator", e.operator)
                p.hsetnx(f"bs:bot:{e.fp}", "category", e.category)
                p.hsetnx(f"bs:bot:{e.fp}", "label", e.label)
                p.hsetnx(f"bs:bot:{e.fp}", "fam", e.fam)
                p.hsetnx(f"bs:bot:{e.fp}", "first_seen", ts)
                p.hsetnx(f"bs:bot:{e.fp}", "first_country", e.country)
                if e.ua_host:
                    p.hsetnx(f"bs:bot:{e.fp}", "ua_host", e.ua_host)
                if e.homepage:
                    p.hsetnx(f"bs:bot:{e.fp}", "registry_homepage", e.homepage)
                p.set(f"bs:name:{slug}", e.fp)
                p.zadd("bs:names", {slug: 0})
                p.zadd(f"bs:fam:{e.fam}", {e.fp: ts}, nx=True)
                if e.fp not in new_fps:
                    new_fps.append(e.fp)
            # Discovery window: distinct sites that saw this fp recently.
            p.sadd(f"bs:discover:{e.fp}", e.site)
            p.expire(f"bs:discover:{e.fp}", settings.discovery_window_s)
        p.ltrim("bs:sightings", 0, SIGHTINGS_MAX - 1)
        await p.execute()
        # Live map fan-out, AFTER the counters are applied — so it must never raise: an
        # exception here used to crash the aggregator before the batch was committed, and
        # the restart re-applied the same batch (2026-11-12: one batch replayed 2,509 times,
        # bs:total 12k -> 300k). It also must not open a connection per message: the old
        # asyncio.gather() did, and a batch > 100 events exhausted redis-py 8's pool
        # (MaxConnectionsError instead of waiting). One connection, sequential, best-effort.
        # (Outside the pipeline because fakeredis drops PUBLISH inside one.)
        if live:
            try:
                for m in live:
                    await self.r.publish(LIVE_CHANNEL, m)
            except Exception:  # noqa: BLE001 - live map is decoration; counts are already in
                log.exception("live publish failed for %d sightings (counts unaffected)", len(live))
                try:
                    await self.r.incr("bs:errors:live_publish")
                except Exception:  # pragma: no cover
                    pass

        # A bot first seen as unidentified keeps its stored identity (hsetnx above). When the registry
        # later recognises its User-Agent (e.g. link previewers added 2026-11-22), upgrade the stored
        # kind/operator/category once — unless its operator has claimed it (claims own those fields).
        known_now = {e.fp: e for e in events if e.kind == "known" and e.fp not in unseen}
        if known_now:
            try:
                p = self.r.pipeline(transaction=False)
                for fp in known_now:
                    p.hmget(f"bs:bot:{fp}", "kind", "claimed_at")
                metas = await p.execute()
                p = self.r.pipeline(transaction=False)
                n_up = 0
                for (fp, e), (kind, claimed) in zip(known_now.items(), metas):
                    if kind == b"heuristic" and not claimed:
                        p.hset(f"bs:bot:{fp}", mapping={"kind": "known", "operator": e.operator, "category": e.category,
                                                        "label": e.label, "registry_homepage": e.homepage or ""})
                        n_up += 1
                if n_up:
                    await p.execute()
            except Exception:  # noqa: BLE001 - cosmetic; counts are already applied
                log.exception("identity upgrade failed (counts unaffected)")

        # Discovery check for anything that is a heuristic (unknown) bot.
        discovered: list[dict] = []
        candidates = {e.fp: e for e in events if e.kind != "known"}
        if candidates:
            p = self.r.pipeline(transaction=False)
            for fp in candidates:
                p.scard(f"bs:discover:{fp}")
                p.hget(f"bs:bot:{fp}", "discovered")
            res = await p.execute()
            p = self.r.pipeline(transaction=False)
            for (fp, e), i in zip(candidates.items(), range(0, len(res), 2)):
                n_sites, already = res[i], res[i + 1]
                if n_sites >= settings.discovery_min_sites and not already:
                    item = {
                        "fp": fp, "name": e.name, "slug": slugify_name(e.name),
                        "ua_family": e.ua_family, "sites": int(n_sites), "ts": e.ts,
                        "country": e.country, "blurb": profile_blurb(e.kind, e.label, e.operator),
                    }
                    discovered.append(item)
                    p.hset(f"bs:bot:{fp}", "discovered", e.ts)
                    p.lpush("bs:feed", orjson.dumps(item))
            if discovered:
                p.ltrim("bs:feed", 0, FEED_MAX - 1)
                await p.execute()
        # Known bots are "discovered" on first sight — they already have a public identity.
        for fp in new_fps:
            e = next(x for x in events if x.fp == fp)
            if e.kind == "known":
                item = {
                    "fp": fp, "name": e.name, "slug": slugify_name(e.name), "ua_family": e.ua_family,
                    "sites": 1, "ts": e.ts, "country": e.country, "operator": e.operator,
                    "blurb": profile_blurb(e.kind, e.label, e.operator),
                }
                discovered.append(item)
                await self.r.hset(f"bs:bot:{fp}", "discovered", e.ts)
                await self.r.lpush("bs:feed", orjson.dumps(item))
                await self.r.ltrim("bs:feed", 0, FEED_MAX - 1)
        return discovered

    # ---------------------------------------------------------------- humans
    async def record_visits(self, visits: list[PortalVisit]) -> None:
        if not visits:
            return
        p = self.r.pipeline(transaction=False)
        for v in visits:
            d, w = _day(v.ts), _week(v.ts)
            if v.page == "__heartbeat__":
                # presence only: who is on the page right now
                p.zadd("bs:humans:active", {v.visitor: v.ts})
                continue
            p.zadd("bs:humans:active", {v.visitor: v.ts})
            p.incr("bs:humans:views")
            p.incr(f"bs:humans:views:d:{d}")
            p.expire(f"bs:humans:views:d:{d}", DAILY_TTL)
            p.pfadd(f"bs:humans:hll:d:{d}", v.visitor)
            p.expire(f"bs:humans:hll:d:{d}", DAILY_TTL)
            p.pfadd(f"bs:humans:hll:w:{w}", v.visitor)
            p.expire(f"bs:humans:hll:w:{w}", DAILY_TTL)
            p.zincrby(f"bs:humans:country:d:{d}", 1, v.country)
            p.expire(f"bs:humans:country:d:{d}", DAILY_TTL)
            p.pfadd("bs:humans:hll:all", v.vs or v.visitor)
            p.pfadd(f"bs:humans:hll:h:{_hour(v.ts)}", v.visitor)
            p.expire(f"bs:humans:hll:h:{_hour(v.ts)}", 14 * 86400)
            p.zincrby("bs:humans:country", 1, v.country)
            if v.ref and v.ref != "internal":
                p.zincrby("bs:humans:source", 1, v.ref)
                p.zincrby(f"bs:humans:source:d:{d}", 1, v.ref)
                p.expire(f"bs:humans:source:d:{d}", DAILY_TTL)
        p.zremrangebyscore("bs:humans:active", 0, time.time() - 3600)
        await p.execute()

    # -------------------------------------------------------------- snapshot
    async def build_snapshot(self, ts: float | None = None) -> dict:
        ts = ts or time.time()
        d, h, w = _day(ts), _hour(ts), _week(ts)
        p = self.r.pipeline(transaction=False)
        p.get("bs:total")
        p.get(f"bs:total:d:{d}")
        p.get(f"bs:total:h:{h}")
        p.zcard("bs:bots")
        p.zrevrange("bs:bots", 0, TOP_N - 1, withscores=True)
        p.zrevrange("bs:country", 0, TOP_N - 1, withscores=True)
        p.zrevrange("bs:cat", 0, 10, withscores=True)
        p.zrevrange("bs:op", 0, TOP_N - 1, withscores=True)
        p.zcard("bs:sensors")
        p.zcard("bs:country")
        p.get("bs:humans:views")
        p.get(f"bs:humans:views:d:{d}")
        p.pfcount(f"bs:humans:hll:d:{d}")
        p.pfcount(f"bs:humans:hll:w:{w}")
        p.pfcount("bs:humans:hll:all")
        p.lrange("bs:feed", 0, 9)
        p.llen("bs:feed")
        p.lrange("bs:sightings", 0, 19)
        p.zrevrange("bs:humans:country", 0, 7, withscores=True)
        p.zrevrange("bs:humans:source", 0, 7, withscores=True)
        p.zrevrange(f"bs:humans:source:d:{d}", 0, 7, withscores=True)
        p.zcount("bs:humans:active", ts - PRESENCE_WINDOW_S, "+inf")
        (total, today, hour, n_bots, top, countries, cats, ops, n_sensors, n_countries,
         views, views_today, uniq_today, uniq_week, uniq_all, feed, feed_len, sightings,
         h_countries, h_sources, h_sources_today, watching) = await p.execute()

        # Trust (impostor verification) and hosting breakdown.
        p = self.r.pipeline(transaction=False)
        p.get("bs:impostors"); p.get("bs:verified")
        p.zrevrange("bs:impostors:op", 0, 9, withscores=True)
        p.zrevrange("bs:cloud", 0, 11, withscores=True)
        n_imp, n_ver, imp_ops, clouds = await p.execute()

        # Resolve names for the top bots in one round trip.
        p = self.r.pipeline(transaction=False)
        for fp, _ in top:
            p.hmget(f"bs:bot:{fp.decode()}", "name", "slug", "operator", "category", "kind", "display_name", "claimed_at", "label", "desc")
        metas = await p.execute()
        feed_items = [orjson.loads(x) for x in feed]
        # Origin cells ride along in the snapshot so hovering a bot never waits on a request.
        places = await self.places_for(sorted({fp.decode() for fp, _ in top} | {f["fp"] for f in feed_items if f.get("fp")}))
        for f in feed_items:
            f["places"] = places.get(f.get("fp", ""), [])
        top_bots = []
        for (fp, score), meta in zip(top, metas):
            name, slug, op, cat, kind, dname, claimed, label, desc = [m.decode() if m else "" for m in meta]
            top_bots.append({"fp": fp.decode(), "name": name, "slug": slug, "operator": op,
                             "category": cat, "kind": kind, "hits": int(score),
                             "blurb": desc or profile_blurb(kind, label, op),
                             "display_name": dname or None, "claimed": bool(claimed),
                             "places": places.get(fp.decode(), [])})

        # last 24 hourly totals for the sparkline
        hours = []
        base = int(ts // 3600) * 3600
        p = self.r.pipeline(transaction=False)
        for i in range(47, -1, -1):
            p.get(f"bs:total:h:{_hour(base - i * 3600)}")
        hours48 = [int(x or 0) for x in await p.execute()]
        hours, hours_prev = hours48[24:], hours48[:24]   # last 24 h and the 24 h before (for the trend)

        # Rolling windows (never reset at midnight): last 24 h and last 7 days, plus yesterday for context.
        # Humans: PFCOUNT over several HLL keys = cardinality of their union, so hourly sketches
        # give an exact-enough rolling unique count without storing anyone.
        yday = _day(ts - 86400)
        p = self.r.pipeline(transaction=False)
        p.get(f"bs:total:d:{yday}")
        p.pfcount(*[f"bs:humans:hll:h:{_hour(base - i * 3600)}" for i in range(24)])
        p.pfcount(f"bs:humans:hll:d:{yday}")
        p.pfcount(*[f"bs:humans:hll:d:{_day(ts - i * 86400)}" for i in range(7)])
        hits_yday, uniq_24h, uniq_yday, uniq_7d = await p.execute()


        # today's peaks (UTC day): busiest hour for bot hits and for unique humans
        day_start = int(datetime.fromtimestamp(ts, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        hours_today = list(range(day_start, int(ts) + 1, 3600))
        p = self.r.pipeline(transaction=False)
        for h0 in hours_today:
            p.get(f"bs:total:h:{_hour(h0)}")
        for h0 in hours_today:
            p.pfcount(f"bs:humans:hll:h:{_hour(h0)}")
        res = await p.execute()
        n = len(hours_today)
        bot_hours = [int(x or 0) for x in res[:n]]
        human_hours = [int(x or 0) for x in res[n:]]
        peak_bots_i = max(range(n), key=lambda i: bot_hours[i]) if n else 0
        peak_humans_i = max(range(n), key=lambda i: human_hours[i]) if n else 0
        peak = {
            "bots": {"hits": bot_hours[peak_bots_i] if n else 0, "hour_utc": datetime.fromtimestamp(hours_today[peak_bots_i], tz=timezone.utc).hour if n else 0},
            "humans": {"unique": human_hours[peak_humans_i] if n else 0, "hour_utc": datetime.fromtimestamp(hours_today[peak_humans_i], tz=timezone.utc).hour if n else 0},
            "humans_now": human_hours[-1] if n else 0,  # unique humans in the current hour
        }

        # category x hour for the last 24h (stacked sparkline)
        p = self.r.pipeline(transaction=False)
        for i in range(23, -1, -1):
            p.zrange(f"bs:cat:h:{_hour(base - i * 3600)}", 0, -1, withscores=True)
        cat_hours_raw = await p.execute()
        cat_names = ["training", "search", "agent", "scraper", "seo", "other", "unknown"]
        cat_hours = {c: [0] * 24 for c in cat_names}
        for i, row in enumerate(cat_hours_raw):
            for c, v in row:
                cat_hours.setdefault(c.decode(), [0] * 24)[i] = int(v)

        return {
            "ts": ts,
            "bots": {
                "total_hits": int(total or 0),
                "hits_today": int(today or 0),
                "hits_24h": sum(hours),
                "hits_yesterday": int(hits_yday or 0),
                "hits_this_hour": int(hour or 0),
                "distinct": int(n_bots),
                "discovered": int(feed_len),
                "hourly": hours,
                "hourly_prev": hours_prev,
                "hourly_start_utc": base - 23 * 3600,
                "top": top_bots,
                "by_country": [{"country": c.decode(), "hits": int(s)} for c, s in countries],
                "by_category": [{"category": c.decode(), "hits": int(s)} for c, s in cats],
                "category_hourly": cat_hours,
                "by_operator": [{"operator": c.decode(), "hits": int(s)} for c, s in ops],
            },
            "humans": {
                "views": int(views or 0),
                "views_today": int(views_today or 0),
                "unique_today": int(uniq_today),
                "unique_24h": int(uniq_24h),
                "unique_yesterday": int(uniq_yday),
                "unique_week": int(uniq_week),
                "unique_7d": int(uniq_7d),
                "unique_all": int(uniq_all),
                "by_country": [{"country": c.decode(), "views": int(n)} for c, n in h_countries],
                "by_source": [{"source": c.decode(), "views": int(n)} for c, n in h_sources],
                "by_source_today": [{"source": c.decode(), "views": int(n)} for c, n in h_sources_today],
                "watching_now": int(watching),
            },
            "peak": peak,
            "trust": {"verified": int(n_ver or 0), "impostors": int(n_imp or 0),
                      "impostors_by_operator": [{"operator": c.decode(), "hits": int(n)} for c, n in imp_ops],
                      "operators": self.verifier.operators, "ranges_updated": self.verifier.updated},
            "by_cloud": [{"cloud": c.decode(), "hits": int(n)} for c, n in clouds],
            "network": {"sensors": int(n_sensors), "countries": int(n_countries),
                        "sites": self.sites.public() + await self._enrolled_public()},
            "feed": feed_items,
            "sightings": [self._with_latlon(orjson.loads(x)) for x in sightings],
        }

    @staticmethod
    def _with_latlon(sighting: dict) -> dict:
        """Ticker items carry the sighting's cell as lat/lon so the page can focus
        the map on hover without a lookup."""
        gh = sighting.get("gh")
        if gh:
            from .geohash import decode as _dec

            la, lo = _dec(gh)
            sighting["lat"], sighting["lon"] = round(la, 3), round(lo, 3)
        return sighting

    async def places_for(self, fps: list[str], limit: int = 6) -> dict[str, list[dict]]:
        """Origin cells per bot, biggest first, for the map focus-on-hover. Bots
        that predate per-bot cell tracking fall back to the centroids of the
        countries they were seen from, so hover always has something to show."""
        if not fps:
            return {}
        from .geo import centroid
        from .geohash import decode as _dec

        p = self.r.pipeline(transaction=False)
        for fp in fps:
            p.zrevrange(f"bs:bot:{fp}:gh", 0, limit - 1, withscores=True)
            p.zrevrange(f"bs:bot:{fp}:countries", 0, limit - 1, withscores=True)
        res = await p.execute()
        out: dict[str, list[dict]] = {}
        for fp, i in zip(fps, range(0, len(res), 2)):
            cells, countries = res[i], res[i + 1]
            places = []
            for gh, n in cells:
                la, lo = _dec(gh.decode())
                places.append({"lat": round(la, 3), "lon": round(lo, 3), "hits": int(n)})
            if not places:
                for c, n in countries:
                    cc = c.decode()
                    if cc == "XX":
                        continue
                    la, lo = centroid(cc)
                    places.append({"lat": round(la, 3), "lon": round(lo, 3), "hits": int(n)})
            out[fp] = places
        return out

    async def _enrolled_public(self) -> list[dict]:
        from .enroll import Enrollment

        return await Enrollment(self.r, None).public_sites()

    async def write_snapshot(self) -> dict:
        snap = await self.build_snapshot()
        await self.r.set("bs:snapshot", orjson.dumps(snap))
        return snap

    async def read_snapshot(self) -> dict | None:
        raw = await self.r.get("bs:snapshot")
        return orjson.loads(raw) if raw else None

    # ------------------------------------------------------------------- map
    async def map_buckets(self, precision: int, limit: int = 5000) -> list[dict]:
        precision = max(2, min(4, precision))
        rows = await self.r.zrevrange(f"bs:gh:{precision}", 0, limit - 1, withscores=True)
        from .geohash import decode

        out = []
        for gh, score in rows:
            lat, lon = decode(gh.decode())
            out.append({"gh": gh.decode(), "lat": round(lat, 4), "lon": round(lon, 4), "hits": int(score)})
        return out

    # ------------------------------------------------------------ bot lookup
    async def bot_by_slug(self, slug: str) -> dict | None:
        fp = await self.r.get(f"bs:name:{slug}")
        if not fp:
            return None
        return await self.bot_by_fp(fp.decode())

    async def bot_by_fp(self, fp: str) -> dict | None:
        meta = await self.r.hgetall(f"bs:bot:{fp}")
        if not meta:
            return None
        m = {k.decode(): v.decode() for k, v in meta.items()}
        p = self.r.pipeline(transaction=False)
        p.zscore("bs:bots", fp)
        p.zrevrange(f"bs:bot:{fp}:countries", 0, 9, withscores=True)
        p.pfcount(f"bs:bot:{fp}:sites")
        p.zrange(f"bs:fam:{m.get('fam', '')}", 0, -1, withscores=True)
        hits, countries, n_sites, lineage = await p.execute()
        places = (await self.places_for([fp], limit=30)).get(fp, [])
        base = int(time.time() // 3600) * 3600
        p = self.r.pipeline(transaction=False)
        for i in range(14 * 24 - 1, -1, -1):           # 14 days of hourly counts (the key TTL), oldest first
            p.get(f"bs:bot:{fp}:h:{_hour(base - i * 3600)}")
        p.lrange(f"bs:bot:{fp}:recent", 0, RECENT_MAX - 1)
        p.get(f"bs:bot:{fp}:robots")
        p.zrevrange(f"bs:bot:{fp}:net", 0, 4, withscores=True)
        p.zrange(f"bs:bot:{fp}:verdict", 0, -1, withscores=True)
        p.zcard(f"bs:bot:{fp}:countries")
        p.get("bs:profile:since")
        res = await p.execute()
        hourly14 = [int(x or 0) for x in res[:336]]
        hourly = hourly14[-24:]
        recent = [orjson.loads(x) for x in res[336]]
        robots_hits, nets, verdicts, n_countries, since = res[337:342]
        networks = [(n.decode(), int(c)) for n, c in nets]
        if not networks:                                # bots last seen before 2026-11-22: use recent sightings
            seen: dict[str, int] = {}
            for r in recent:
                if r.get("cloud"):
                    seen[r["cloud"]] = seen.get(r["cloud"], 0) + 1
            networks = sorted(seen.items(), key=lambda x: -x[1])
        about = profile_about(m.get("kind", ""), m.get("label", ""), m.get("operator", ""))
        since_h = float(since or time.time())
        hits_tracked = sum(n for i, n in enumerate(hourly14) if base - (335 - i) * 3600 >= since_h - 3600)
        behaviour = profile_behaviour(
            kind=m.get("kind", ""), label=m.get("label", ""), ua_family=m.get("ua_family", ""),
            robots_hits=int(robots_hits or 0), hits_tracked=hits_tracked, networks=networks,
            verdicts={v.decode(): int(c) for v, c in verdicts}, n_sites=int(n_sites),
            n_countries=int(n_countries), hourly14=hourly14)
        evolved_from = None
        for other, first in lineage:
            o = other.decode()
            if o != fp and float(first) < float(m.get("first_seen", 0)):
                evolved_from = o  # the most recent earlier sibling wins (list is sorted asc)
        ev_meta = None
        if evolved_from:
            ev = await self.r.hmget(f"bs:bot:{evolved_from}", "name", "slug")
            ev_meta = {"fp": evolved_from, "name": ev[0].decode() if ev[0] else "", "slug": ev[1].decode() if ev[1] else ""}
        return {
            "fp": fp,
            "name": m.get("name"), "slug": m.get("slug"), "ua_family": m.get("ua_family"),
            "kind": m.get("kind"), "operator": m.get("operator"), "category": m.get("category"),
            "label": m.get("label"),
            "first_seen": float(m.get("first_seen", 0)), "last_seen": float(m.get("last_seen", 0)),
            "first_country": m.get("first_country"),
            "discovered": float(m["discovered"]) if m.get("discovered") else None,
            "hits": int(hits or 0), "sites": int(n_sites),
            "countries": [{"country": c.decode(), "hits": int(s)} for c, s in countries],
            "places": places,
            "hourly": hourly,
            "last_country": m.get("last_country"), "last_site": m.get("last_site"),
            "recent": [{k: v for k, v in r.items() if k not in ("fp", "name", "category")} for r in recent],
            "evolved_from": ev_meta,
            "about": about,            # operator's own description (known bots), see profile.py
            "behaviour": behaviour,    # what we observed, + a hedged summary
            # claim / identity management (see claims.py)
            "claimed": bool(m.get("claimed_at")),
            "claimed_at": float(m["claimed_at"]) if m.get("claimed_at") else None,
            "claim_method": m.get("claim_method"),
            "display_name": m.get("display_name"),
            "display_slug": m.get("display_slug"),
            "description": m.get("desc"),
            "homepage": m.get("homepage"),
            "contact_url": m.get("contact_url"),
            "ua_host": m.get("ua_host"),
            "registry_homepage": m.get("registry_homepage"),
        }

    async def search(self, q: str, limit: int = 20) -> list[dict]:
        q = slugify_name(q)
        if not q:
            return []
        slugs = await self.r.zrangebylex("bs:names", f"[{q}", f"[{q}\xff", start=0, num=limit)
        if not slugs:
            # substring fallback over the (bounded) name index
            all_slugs = await self.r.zrange("bs:names", 0, 5000)
            slugs = [s for s in all_slugs if q in s.decode()][:limit]
        p = self.r.pipeline(transaction=False)
        for s in slugs:
            p.get(f"bs:name:{s.decode()}")
        fps = await p.execute()
        p = self.r.pipeline(transaction=False)
        seen: set[bytes] = set()
        uniq = [fp for fp in fps if fp and not (fp in seen or seen.add(fp))]
        for fp in uniq:
            p.hmget(f"bs:bot:{fp.decode()}", "name", "slug", "operator", "category", "display_name", "claimed_at")
            p.zscore("bs:bots", fp.decode())
        res = await p.execute()
        out = []
        for i in range(0, len(res), 2):
            name, slug, op, cat, dname, claimed = [x.decode() if x else "" for x in res[i]]
            out.append({"name": name, "slug": slug, "operator": op, "category": cat, "hits": int(res[i + 1] or 0),
                        "display_name": dname or None, "claimed": bool(claimed)})
        return out

    async def human_report(self, days: int = 90) -> dict:
        """Daily audience report (humans + bot hits) for the last N UTC days.
        Built from the daily aggregates, which are kept ~3 years."""
        now = time.time()
        day0 = int(now // 86400) * 86400
        days_list = [day0 - i * 86400 for i in range(days - 1, -1, -1)]
        p = self.r.pipeline(transaction=False)
        for d0 in days_list:
            d = _day(d0)
            p.get(f"bs:humans:views:d:{d}")
            p.pfcount(f"bs:humans:hll:d:{d}")
            p.get(f"bs:total:d:{d}")
            p.zrevrange(f"bs:humans:country:d:{d}", 0, 4, withscores=True)
            p.zrevrange(f"bs:humans:source:d:{d}", 0, 4, withscores=True)
        res = await p.execute()
        rows = []
        for i, d0 in enumerate(days_list):
            v, u, b, cc, src = res[i * 5: i * 5 + 5]
            rows.append({
                "date": datetime.fromtimestamp(d0, tz=timezone.utc).strftime("%Y-%m-%d"),
                "views": int(v or 0), "unique_humans": int(u), "bot_hits": int(b or 0),
                "top_countries": [[c.decode(), int(n)] for c, n in cc],
                "top_sources": [[c.decode(), int(n)] for c, n in src],
            })
        p = self.r.pipeline(transaction=False)
        p.pfcount("bs:humans:hll:all"); p.get("bs:humans:views"); p.zcard("bs:humans:country")
        p.zrevrange("bs:humans:country", 0, 19, withscores=True); p.zrevrange("bs:humans:source", 0, 19, withscores=True)
        uniq_all, views_all, n_countries, countries, sources = await p.execute()
        active_days = [r for r in rows if r["views"]]
        return {
            "generated_at": now, "days": days,
            "totals": {"unique_humans_all_time": int(uniq_all), "views_all_time": int(views_all or 0),
                       "countries_all_time": int(n_countries),
                       "unique_humans_in_window": sum(r["unique_humans"] for r in rows),
                       "views_in_window": sum(r["views"] for r in rows),
                       "peak_day": max(rows, key=lambda r: r["unique_humans"])["date"] if active_days else None,
                       "peak_day_unique_humans": max(r["unique_humans"] for r in rows) if rows else 0},
            "by_country": [{"country": c.decode(), "views": int(n)} for c, n in countries],
            "by_source": [{"source": c.decode(), "views": int(n)} for c, n in sources],
            "daily": rows,
        }

    async def sightings(self, limit: int = 100) -> list[dict]:
        rows = await self.r.lrange("bs:sightings", 0, limit - 1)
        return [orjson.loads(x) for x in rows]

    async def bot_slugs(self, limit: int = 5000) -> list[str]:
        """Slugs of every named bot, busiest first (the feed list is capped at FEED_MAX; this is not)."""
        fps = await self.r.zrevrange("bs:bots", 0, limit - 1)
        if not fps:
            return []
        p = self.r.pipeline(transaction=False)
        for fp in fps:
            p.hget(f"bs:bot:{fp.decode() if isinstance(fp, bytes) else fp}", "slug")
        return [x.decode() if isinstance(x, bytes) else x for x in await p.execute() if x]

    async def bot_sitemap(self, limit: int = 5000) -> list[tuple[str, str]]:
        """(slug, last-seen UTC date) for every named bot, busiest first — the sitemap's <lastmod>,
        so crawlers revisit active bots first instead of rechecking every page at random."""
        fps = await self.r.zrevrange("bs:bots", 0, limit - 1)
        if not fps:
            return []
        p = self.r.pipeline(transaction=False)
        for fp in fps:
            p.hmget(f"bs:bot:{fp.decode() if isinstance(fp, bytes) else fp}", "slug", "last_seen")
        out = []
        for slug, last in await p.execute():
            if slug:
                day = datetime.fromtimestamp(float(last), tz=timezone.utc).strftime("%Y-%m-%d") if last else ""
                out.append((slug.decode(), day))
        return out

    async def bot_index(self, limit: int = 2000) -> list[dict]:
        """Busiest bots first, with just enough to list them (llms.txt). No sites, no IPs."""
        fps = await self.r.zrevrange("bs:bots", 0, limit - 1)
        if not fps:
            return []
        p = self.r.pipeline(transaction=False)
        for fp in fps:
            p.hmget(f"bs:bot:{fp.decode() if isinstance(fp, bytes) else fp}", "slug", "name", "label", "operator", "kind")
        out = []
        for row in await p.execute():
            slug, name, label, op, kind = [x.decode() if x else "" for x in row]
            if slug:
                out.append({"slug": slug, "name": name, "label": label, "operator": op, "kind": kind,
                            "blurb": profile_blurb(kind, label, op)})
        return out

    async def feed(self, limit: int = 50) -> list[dict]:
        rows = await self.r.lrange("bs:feed", 0, limit - 1)
        return [orjson.loads(x) for x in rows]

    async def top_sensors(self, limit: int = 20) -> list[dict]:
        rows = await self.r.zrevrange("bs:sensors", 0, limit - 1, withscores=True)
        return [{"site": s.decode(), "hits": int(h)} for s, h in rows]

    async def lineage(self, fam: str) -> list[dict]:
        rows = await self.r.zrange(f"bs:fam:{fam}", 0, -1, withscores=True)
        p = self.r.pipeline(transaction=False)
        for fp, _ in rows:
            p.hmget(f"bs:bot:{fp.decode()}", "name", "slug")
        metas = await p.execute()
        return [{"fp": fp.decode(), "first_seen": float(fs), "name": m[0].decode() if m[0] else "",
                 "slug": m[1].decode() if m[1] else ""} for (fp, fs), m in zip(rows, metas)]
