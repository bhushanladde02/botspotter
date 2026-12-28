HTTP API
========

Two services share one hostname. Caddy (production) or Nginx (standalone) routes ``/v1/ingest`` and ``/v1/beacon`` to **ingest** and everything else to **api**.

Ingest service
--------------

``POST /v1/ingest``
~~~~~~~~~~~~~~~~~~~

Header ``X-BS-Key: <sensor key>``. Body: ``{"events":[SensorHit, …]}``, a bare JSON array, or newline-delimited JSON. Max 1000 events per request.

``SensorHit``:

+------------------------+----------+---------------------------------------------------+
| field                  | type     | notes                                             |
+========================+==========+===================================================+
| ``ts``                 | float    | unix seconds; defaults to receive time            |
+------------------------+----------+---------------------------------------------------+
| ``ua``                 | str      | User-Agent                                        |
+------------------------+----------+---------------------------------------------------+
| ``headers``            | [str]    | header **names**, in order                        |
+------------------------+----------+---------------------------------------------------+
| ``ip``                 | str      | client IP — used once, never stored               |
+------------------------+----------+---------------------------------------------------+
| ``cf_country``         | str      | ``CF-IPCountry`` if the site is behind Cloudflare |
+------------------------+----------+---------------------------------------------------+
| ``ja4``                | str      | optional TLS fingerprint                          |
+------------------------+----------+---------------------------------------------------+
| ``method``, ``status`` | str, int |                                                   |
+------------------------+----------+---------------------------------------------------+
| ``path``               | str      | only used to detect ``robots.txt``; never stored  |
+------------------------+----------+---------------------------------------------------+

Responses: ``202 {"accepted": n, "bots": m, "site": "<site_id>"}`` · ``401`` invalid key · ``400`` malformed batch.

``POST /v1/beacon``
~~~~~~~~~~~~~~~~~~~

Called by the portal page with ``{"page", "ref"}`` (``ref`` = ``document.referrer``). Counts a human page view by country and referrer domain. ``204``.

.. _get-healthz--ok-true-service-ingest:

``GET /healthz`` → ``{"ok": true, "service": "ingest"}``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Read API (public, Redis-only, cache headers on everything)
----------------------------------------------------------

.. list-table::
   :header-rows: 1
   :widths: 30 58 12

   * - endpoint
     - returns
     - cache
   * - ``GET /v1/snapshot``
     - counters, top bots, categories, hourly series, feed, sightings, humans, network (incl. ``sites``), ``trust`` (verified/impostor), ``by_cloud``, ``bots.hourly_prev`` + ``hourly_start_utc`` (trend), rolling ``bots.hits_24h``/``hits_yesterday`` and ``humans.unique_24h``/``unique_yesterday``/``unique_7d`` (HLL unions; never reset at midnight); top bots and feed items carry ``places`` and sightings carry ``lat``/``lon`` so the page focuses the map on hover without a request
     - 2 s
   * - ``GET /v1/live``
     - server-sent events, one JSON per bot sighting: ts, name, slug, operator, category, verified, country, city, cloud, lat/lon (origin), site, dlat/dlon/dcity (sensor). Keepalive comment every 15 s
     - none
   * - ``GET /v1/sites``
     - sensor sites with city-level coordinates (arc destinations)
     - 5 min
   * - ``GET /v1/map?precision=2..4&limit=``
     - geohash buckets ``{gh, lat, lon, hits}``
     - 5 s
   * - ``GET /v1/bots/{slug}``
     - bot profile: name, operator, category, first/last seen, last country/site, hits, sites, countries, hourly, recent sightings, ``places`` (geohash-3 cells with hit counts, for the map focus; falls back to country centroids for bots recorded before cell tracking), evolved_from, ``about`` and ``behaviour`` (below)
     - 10 s
   * - ``GET /v1/search?q=&limit=``
     - prefix then substring match on names
     - 10 s
   * - ``GET /v1/feed?limit=``
     - newly discovered bots
     - 5 s
   * - ``GET /v1/sightings?limit=``
     - live ticker of recent hits
     - 2 s
   * - ``GET /v1/sensors?limit=``
     - leaderboard of sites by catches
     - 30 s
   * - ``GET /`` ``/about`` ``/check`` ``/sensors`` ``/terms`` ``/claim`` ``/stats``
     - the portal (one HTML file, client-routed); each page gets its own canonical, title and description
       (``agentpage.page_shell``), ``/admin`` gets ``noindex``
     - 60 s
   * - ``GET /bot/{slug}``
     - the portal with the bot's facts written in on the server (title, description, plain-HTML summary,
       JSON-LD) for agents that do not run JavaScript; unknown slug → ``404`` + ``noindex``. See below
     - 5 min
   * - ``GET /bot/{slug}.json``
     - the same facts as a clean record (CORS ``*``); unknown slug → ``404``
     - 5 min
   * - ``GET /healthz``
     - ``{"ok": true, "service": "api"}``
     - —


Every request to the API service also passes through the **self-sensor** middleware: bots that visit the portal are counted under site ``botspotter-portal``.

Check any site (public, no sign-in)
-----------------------------------

The ``/check`` page. Grades what a site's ``robots.txt`` *asks* 16 AI crawler tokens to do (RFC 9309: a named group
beats ``*``, longest path match wins, ``Allow`` wins a tie), and verifies whether an IP really belongs to the bot it
claims to be. It describes requests, never actual traffic — only enrolled sensors give that.

.. list-table::
   :widths: 34 66

   * - ``GET /v1/check/robots?site=<domain or URL>``
     - ``{domain, url, http_status, has_robots, headline, rows:[{token, operator, purpose, note, status, via, rules}],
       blocked, partial, allowed, named, training_allowed, training_total, by_purpose, robots_excerpt,
       snippet_block_training, snippet_block_all, checked_at, cached}``. ``status`` ∈ ``allowed | partial | blocked``
       (for the home page; ``partial`` = kept out of some paths), ``via`` ∈ ``named | wildcard | none``. A 404/410 or
       any other 4xx robots.txt = no restrictions (said so in ``headline``); 429/5xx → ``502`` "temporarily
       unavailable" (RFC 9309 §2.3.1.4: crawlers must assume disallow, so we cannot grade it). ``400`` for a
       non-public name, ``429`` after 40 checks per visitor per hour. Cached 1 h per domain (``cached: true``).
   * - ``GET /v1/check/ip?ip=&bot=``
     - ``{ip, bot, operator, verdict: verified|impostor|unknown, ranges_known, ranges_updated, bots}`` using the same
       published ranges as the live map. ``unknown`` = no ranges loaded for that operator; never a false "impostor".
   * - ``GET /v1/check/crawlers``
     - The catalogue (token, operator, purpose, note), the verifiable bot names, the 8 most-checked domains, and
       ``totals: {checks, sites}`` (site-wide counters; errors are not counted).

Safety: the server fetches a URL the visitor chose. Every hostname is resolved first and all addresses must be
public (no loopback, private, link-local, multicast, reserved); redirects (max 3) are followed by hand with the
same check per hop; 8 s timeout; 512 KB cap; only ``/robots.txt`` is ever requested, with a User-Agent that
links back here.

Audience report
---------------

``GET /v1/stats/humans?days=N`` (JSON) and ``GET /v1/stats/humans.csv`` — daily unique humans, views, bot hits, top countries and referrer sources for the last N UTC days (up to 1100), plus all-time totals and the peak day. Public and cacheable (5 min). ``snapshot.humans.watching_now`` = distinct humans whose heartbeat arrived in the last 90 s (the page sends one every 30 s while visible).

Discoverability
---------------

``GET /robots.txt`` (welcomes all bots; points to ``/llms.txt``), ``GET /llms.txt`` (llmstxt.org guide for
LLMs and agents: what BotSpotter is, the check tools, one line per known bot — busiest fingerprint, operator,
purpose — and the disclaimer; 1 h), ``GET /sitemap.xml`` (the app pages plus every named bot, busiest first, with ``<lastmod>`` = the UTC day it was last seen, so
crawlers revisit active bots first; ``/check?site=…`` result pages are not listed: to Google they are copies of ``/check``), ``GET /feed.xml`` (RSS of discovered bots), ``GET /badge/{site}.svg`` (live sensor badge), ``GET /avatar/{slug}.svg?size=`` (deterministic robot avatar), ``GET /static/og.svg`` (social card), ``GET /favicon.ico`` ``/favicon.svg`` ``/apple-touch-icon.png`` (site icon as
real files, 1 day cache; Google does not show a ``data:`` favicon), ``GET /static/logo-512.png`` (publisher logo in the
home page's JSON-LD).

Claims (see :doc:`claims`)
--------------------------

- ``POST /v1/claims`` — start a claim ``{slug, email, method: fetch|wellknown}`` → ``201`` token + instructions
- ``GET /v1/claims/{token}`` — status; returns ``owner_key`` once verified (``Cache-Control: no-store``)
- ``POST /v1/claims/{token}/check`` — fetch the ``.well-known`` file and verify
- ``GET /verify/{token}`` — the claimed **bot** fetches this; its fingerprint must match
- ``PATCH /v1/bots/{slug}`` — header ``X-BS-Owner``; body any of ``display_name, description, homepage, operator, category, contact_url``

Bot profiles and search results carry ``display_name``, ``claimed``, ``description``, ``homepage``, ``ua_host``, ``registry_homepage``.

**Purpose and behaviour** (``botspotter/profile.py``), on every bot profile:

- ``about`` — known bots only, else ``null``: ``{purpose, uses, uses_text, robots, robots_text, token, note,
  verifiable}``. The operator's own account, from ``botspotter/data/bot_profiles.json``. ``robots`` ∈ ``honours |
  may ignore | not a crawler | not stated`` ("not stated" = we found no statement). ``verifiable`` = the operator
  publishes IP ranges, so impostors are flagged.
- ``behaviour`` — every bot: ``{rhythm, robots, facts: [{k, v}], summary}``. Observed on the map's sites only:
  rhythm over 14 days (``bursty | steady | occasional | quiet``), robots.txt fetches (``reads | never | unknown``;
  "never" only after ≥20 hits since tracking began 2026-11-22), hosting networks, reach, how it identifies itself,
  identity-check results. ``summary`` is a hedged "Looks like …" line for unidentified bots, ``""`` for known ones.

**Pages agents can read** (``botspotter/agentpage.py``). ``/bot/{slug}`` and ``/bot/{slug}.json`` publish only
``public_record()``: name, generated name, what it is identified as, operator, category, claimed + the verified
operator's description, first/last seen (dates), hits, number of sites, up to 10 countries, ``about`` (labelled
"summary of the operator's public documentation", with ``block_with``), ``observed`` (summary + facts, and a hedged
note on identity checks), and ``disclaimer``. Never: IPs, ``last_site``, recent sightings, places, fingerprint,
``ua_host``. Every value is HTML-escaped; JSON-LD escapes ``<``. A one-line script removes the server-written
section in browsers, where the bot modal shows the same facts (no cloaking).

Snapshot ``bots.top[]`` and feed items carry ``blurb``: the operator's purpose, the claimed description, or
"Unidentified — looks like <tool>." (used as the hover text in the lists).

Snapshot shape
--------------

.. code:: text

   {
     "ts": 1792984000.1,
     "bots": {"total_hits": 0, "hits_today": 0, "hits_this_hour": 0, "distinct": 0, "discovered": 0,
              "hourly": [24 ints], "top": [...], "by_country": [...], "by_category": [...],
              "by_operator": [...], "category_hourly": {"training": [24 ints], ...}},
     "humans": {"views": 0, "views_today": 0, "unique_today": 0, "unique_week": 0, "unique_all": 0,
             "by_country": [{"country": "US", "views": 0}], "by_source": [{"source": "linkedin.com", "views": 0}], "by_source_today": [...]},
  "peak": {"bots": {"hits": 0, "hour_utc": 0}, "humans": {"unique": 0, "hour_utc": 0}, "humans_now": 0},
     "network": {"sensors": 0, "countries": 0},
     "feed": [...], "sightings": [...]
   }

Redis key layout
----------------

Documented in the module docstring of :mod:`botspotter.counters`.

Owner-only endpoints
--------------------

Require ``BS_ADMIN_KEY`` (``X-BS-Admin`` header, or ``?key=`` for downloads); 404 when unset or wrong. Never cached.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Endpoint
     - Returns
   * - ``GET /v1/admin/visitors?days=N``
     - audience ledger: ``summary`` (visitors, returning, sessions, views, cities, sources, browsers, OS, devices, languages, pages, daily) and ``visitors[]`` — one row per pseudonymous visitor (id, first/last seen, days active, sessions, views, country, city, browser, OS, device, language, first referrer, pages)
   * - ``GET /v1/admin/visitors.csv?days=N``
     - the ``visitors[]`` rows as CSV
   * - ``POST /v1/client-error`` (public, 204)
     - the page reports uncaught JavaScript errors here (message, file:line, path; UA from the request); 20/IP/hour, last 200 kept
   * - ``GET /v1/admin/client-errors``
     - those reports, newest first
   * - ``GET /v1/admin/visits.csv?days=N``
     - every page view (newest first) as CSV: ts, visitor id, country, region, city, page, referrer, browser, os, device, lang

A session is a run of views by one visitor with gaps under 30 minutes (Google Analytics' definition). No IP appears in any of these.

Enrollment (signed-in site owners)
----------------------------------

Session cookie ``bs_session`` from ``GET /auth/github`` → GitHub → ``GET /auth/github/callback``; ``GET /auth/logout``.
``GET /v1/me`` → ``{user|null, oauth_enabled}``. All of the following answer 401 without a session:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Endpoint
     - Returns
   * - ``GET /v1/sites/mine``
     - the caller's sites: domain, status (pending|verified), hits, last_seen, city, token (while pending)
   * - ``POST /v1/sites`` ``{"domain"}``
     - 201 pending site with the two proofs (``dns``: name/type/value, ``wellknown``: url/content); 409 if another account owns it; 429 at 5 sites
   * - ``POST /v1/sites/{domain}/verify``
     - 200 ``{key, via, location}`` — key shown once; 403 while the proof is not found; 429 after 10 attempts/hour
   * - ``POST /v1/sites/{domain}/rotate``
     - new key; old one revoked (ingest cache ≤ 60 s)
   * - ``DELETE /v1/sites/{domain}``
     - revokes the key and deletes the enrolment
