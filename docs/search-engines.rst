Search engines: Google and Bing
===============================

How botspotter.app was added to Google Search Console and Bing Webmaster Tools on 2026-12-19, what each
setting is for, what went wrong on the way, and what to check from now on. Short version in :doc:`runbook`
("Audience: independent sources"); the dated entries are in :doc:`operations-log`.

Why
---

Bot pages became readable without JavaScript in #24 (``/bot/<slug>`` with the facts in the HTML, plus
``/bot/<slug>.json`` and ``/llms.txt``), and #25 gave each page a ``<lastmod>`` date in the sitemap. Search engines
still had to find the pages. Submitting the sitemap tells them about every bot page at once, and the two consoles
show whether pages are indexed, which searches find the site and (Bing) when AI answers cite it.

- **Bing** feeds ChatGPT search and Microsoft Copilot.
- **Google** feeds Google Search, AI Overviews and Gemini.

Neither needs any code: both were verified with DNS records in Cloudflare.

Where things are
----------------

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Item
     - Value
   * - Bing Webmaster Tools
     - https://www.bing.com/webmasters → site ``https://botspotter.app/``
   * - Google Search Console
     - https://search.google.com/search-console → **Domain** property ``botspotter.app`` (same Google account that
       holds the Sharpen property ``sharpen-ai.duckdns.org``; pick the right one in the property box, top left)
   * - Sitemap
     - ``https://botspotter.app/sitemap.xml`` (every named bot, busiest first, with ``<lastmod>``; also the app
       pages ``/``, ``/about``, ``/check``, ``/sensors``, ``/claim``, ``/terms``. The ``/check?site=…`` result pages
       were listed until 2026-12-27, see below)
   * - Bing DNS record
     - Cloudflare → botspotter.app → DNS → Records: ``CNAME 57c77b8da1da65740fa9452ca5aba5a9 → verify.bing.com``,
       proxy **off** (grey cloud, "DNS only"), TTL Auto
   * - Google DNS record
     - Cloudflare → botspotter.app → DNS → Records: ``TXT @ "google-site-verification=NRrLggT6qu1Mt_FxushE1RvnlH…"``
       (full value is in Cloudflare), TTL 1 hr

.. warning::

   Never delete either record. Both services re-check them from time to time; without the record the site is
   unverified and the reports stop. The site's own records (``A @ → 129.213.153.181`` and ``CNAME www``, both
   proxied) were not touched.

Bing: step by step (what was done)
----------------------------------

1. bing.com/webmasters → sign in → **Add site** → ``https://botspotter.app/`` (https, trailing slash).
2. Verification method **XML File** failed with "Incorrect authentication key". It cannot work here: the file
   ``BingSiteAuth.xml`` would have to be served at the site root, and the app only serves its own routes. Do not
   use this method; it would need a code change and a deploy.
3. Switched to **Add CNAME record to DNS**. Bing showed the record to add: name
   ``57c77b8da1da65740fa9452ca5aba5a9``, value ``verify.bing.com``. The name is **not** the same as the key shown
   for the XML method.
4. Cloudflare → DNS → Records → **Add record**: Type ``CNAME``, Name ``57c77b8da1da65740fa9452ca5aba5a9``, Target
   ``verify.bing.com``, Proxy status turned **off** (Cloudflare first offered "Proxied"; the header line must read
   "… is an alias of verify.bing.com." with nothing about proxying), TTL Auto → Save.
5. Back in Bing → **Verify** under the CNAME option → success.
6. The page went blank, then reopened the verify box, because the address still had ``&state=verifySite`` in it.
   Clicking Verify again gave "Error: Unexpected error occurred": the site was already verified. Fix: close the box
   with **X** (not Cancel) and open bing.com/webmasters without the extra part of the address.
7. **Sitemaps** → **Submit sitemap** → ``https://botspotter.app/sitemap.xml`` → Submit. Result: known sitemaps 1,
   status **Processing** (normal for the first day).

Google: step by step (what was done)
------------------------------------

1. search.google.com/search-console → **Add property** → **Domain** (left box) → ``botspotter.app`` → Continue.
   (A Domain property covers http, https, www and every path, so no other variants need adding.)
2. Google gave a TXT record ``google-site-verification=…``. Added in Cloudflare → DNS → Records → **Add record**:
   Type ``TXT``, Name ``@``, Content = the copied value. TXT records have no proxy setting (they show "DNS only").
3. Google → **Verify** → "Ownership verified", method "Domain name provider".
4. The page behind the popup was still the **Sharpen** property. Clicked **GO TO PROPERTY** and checked the box top
   left said ``botspotter.app`` before going on.
5. **Sitemaps** → "Add a new sitemap" → ``https://botspotter.app/sitemap.xml`` → **Submit** → "Sitemap submitted
   successfully". Read at once: status **Success**, **1,625 discovered pages**, 0 videos.
6. A message "Improve Google presence for botspotter.app" arrived: Google's standard welcome note for any new
   property, not a warning.

Results on day one
------------------

- Bing: verified; sitemap known, Processing.
- Google: verified; sitemap Success, 1,625 pages discovered. Overview and Indexing reports say "Processing data,
  please check again in a day or so" (normal for a new property).
- Searching "botspotter" on Google already shows botspotter.app first, with an AI Overview describing it as "a live
  map and registry of AI web crawlers" that checks GPTBot, Googlebot and PerplexityBot against published IP ranges.
  The same overview lists an unrelated Reddit game called "Bot Spotter" separately.
- The result showed a plain globe instead of the site icon. Cause: the only icon was the 🛰️ emoji inlined as a
  ``data:`` URL, which Google does not use. Fixed in #27 (real ``/favicon.ico``, ``/favicon.svg``,
  ``/apple-touch-icon.png``, publisher logo in the home page's JSON-LD).

What to check, and when
-----------------------

.. list-table::
   :header-rows: 1
   :widths: 18 82

   * - When
     - What
   * - After #27 is deployed
     - Google → **URL inspection** → ``https://botspotter.app/`` → **Request indexing**, so the new icon is picked up
       (Google updates icons within days to weeks).
   * - In 1–2 days
     - Bing → Sitemaps: "URLs discovered" should be about the sitemap size; status no longer Processing.
   * - Weekly, first weeks
     - Google → **Pages**: indexed count rising. Reasons listed under "Not indexed" (e.g. "Discovered – currently
       not indexed" is normal early on; "Duplicate" or "Blocked" would need a look).
       Google → **Performance**: queries, clicks, impressions.
       Bing → **AI Performance**: citations of botspotter.app in Copilot / Bing AI answers.
   * - Monthly
     - Record the numbers with the other audience evidence (runbook, "Audience: independent sources").

2026-12-27: "New reasons prevent pages from being indexed"
----------------------------------------------------------

Google emailed (Search Console, message type WNC-20237597) two new reasons some sitemap pages were not indexed:

- **Alternative page with proper canonical tag.** Cause: ``/about``, ``/check``, ``/sensors``, ``/terms``, ``/claim``
  and ``/stats`` were served as the unchanged app shell, whose ``<link rel="canonical">`` points at the home page.
  Each page told Google "I am a copy of ``/``" while the sitemap listed it as its own page, and Google believed the
  page. Fix: each now gets its own canonical, title, description and ``og:url`` on the server
  (``agentpage.page_shell``); ``/admin`` gets ``noindex``.
- **Duplicate, Google chose different canonical than user.** Cause: the 20 most-checked ``/check?site=…`` pages
  were in the sitemap, but their result is drawn by the app after loading, so their HTML is identical to ``/check``.
  Fix: they are no longer in the sitemap, and their canonical is ``/check``. A share link still works for people.
  Some bot pages may also show this reason: several fingerprints of one known bot (e.g. GPTBot from different
  networks) read almost the same, and Google picking one of them is harmless.

After the deploy: Search Console → **Pages** → open each of the two reasons → **Validate fix**. Validation takes
days to a few weeks; Google emails the result. Expect the first reason to clear; a few bot pages may keep the
second, which needs no action.

Troubleshooting
---------------

- **"Couldn't fetch" on a sitemap**: common on a first try; wait a few hours. If it stays, open
  ``https://botspotter.app/sitemap.xml`` in a browser and check the API is up (``/healthz``).
- **Lost verification**: check both DNS records still exist in Cloudflare and that the Bing CNAME is still
  "DNS only". Re-add the record from the console's Settings → Ownership verification if needed.
- **Wrong property**: Google Search Console opens the last-used property; always check the box top left.
- **Bing verify box keeps reopening**: the address carries ``state=verifySite``; go to bing.com/webmasters directly.

Not done yet (ideas)
--------------------

- **IndexNow** (Bing, Yandex, Seznam, Naver): tell search engines about each new bot page the moment it appears
  instead of waiting for a recrawl. Needs a key file at the site root and a small call from the aggregator; about
  40 lines. Bing Webmaster Tools has an IndexNow page for monitoring once it is on.
- Bing can also import the Google property in one click; not needed now that both are verified separately.
