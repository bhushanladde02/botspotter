"""Bot pages that agents and crawlers can read without running JavaScript.

/bot/<slug> used to return the bare app shell, so GPTBot, ClaudeBot, PerplexityBot (which read HTML
and do not run scripts) saw the same empty page for every bot. Here the shell gets the bot's key
facts written into it on the server: title, description, a plain-HTML summary and JSON-LD. In browsers a
one-line script removes that summary at once and the app shows the same facts in its bot modal, so
people and crawlers get the same information (no cloaking).

Also: /bot/<slug>.json (a clean, agent-friendly record) and /llms.txt (a short guide for LLMs).

Legal care, on purpose:
  - Only aggregate facts. Never IP addresses, never which sites a bot visited (last_site / recent
    sightings / places stay out), country level at most.
  - A bot's purpose is the operator's own documentation, summarised (data/bot_profiles.json) and
    labelled as such; what we observed is labelled as ours, from our sensors only.
  - Identity-check wording is hedged: traffic from outside an operator's published IP ranges
    *usually* means someone else using the name, and the lists themselves can be incomplete.
  - Every page says BotSpotter is independent, names are their owners' trademarks, and where to
    ask for a correction (Terms section 13 + the contact link in the page footer).
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone

SITE = "https://botspotter.app"
DISCLAIMER = ("BotSpotter is an independent project, not affiliated with or endorsed by any bot operator. "
              "Bot and company names are trademarks of their owners and are used only to identify the bots. "
              "Operator descriptions summarise the operator's public documentation; observations come only "
              "from sites running a BotSpotter sensor and may be incomplete. "
              f"Corrections or removal requests: see {SITE}/terms (section 13).")
IDENTITY_NOTE = ("Requests from outside an operator's published IP ranges usually come from someone else using "
                 "the bot's name; published lists can also be incomplete.")


def _iso(ts) -> str | None:
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d") if ts > 0 else None


def _op(b: dict) -> str:
    op = (b.get("operator") or "").strip()
    return "" if op.lower() in ("", "unknown") else op


def display_name(b: dict) -> str:
    return b.get("display_name") or b.get("name") or b.get("slug") or "Unknown bot"


def public_record(b: dict) -> dict:
    """What any visitor (person or agent) may read about a bot. Deliberately excludes IPs,
    visited sites (last_site, recent sightings, places) and anything not shown on the page."""
    ab, bh = b.get("about"), b.get("behaviour") or {}
    slug = b.get("slug") or ""
    rec = {
        "name": display_name(b),
        "generated_name": b.get("name"),
        "url": f"{SITE}/bot/{slug}",
        "identified_as": b.get("label") if b.get("kind") == "known" else None,
        "kind": "publicly known crawler" if b.get("kind") == "known" else "unidentified automation",
        "operator": _op(b) or None,
        "category": b.get("category") or None,
        "claimed_by_operator": bool(b.get("claimed")),
        "operator_description": (b.get("description") or None) if b.get("claimed") else None,
        "first_seen": _iso(b.get("first_seen")),
        "last_seen": _iso(b.get("last_seen")),
        "hits": int(b.get("hits") or 0),
        "sites_seen_on": int(b.get("sites") or 0),
        "countries": [c["country"] for c in (b.get("countries") or []) if c.get("country")][:10],
        "about": None,
        "observed": {"summary": bh.get("summary") or None,
                     "facts": {f["k"]: f["v"] for f in bh.get("facts", [])}},
        "disclaimer": DISCLAIMER,
    }
    if ab:
        rec["about"] = {
            "source": "summary of the operator's public documentation",
            "purpose": ab["purpose"], "content_use": ab["uses_text"],
            "robots_txt": ab["robots_text"], "note": ab.get("note") or None,
            "robots_txt_token": ab["token"],
            "block_with": f"User-agent: {ab['token']}\nDisallow: /",
            "identity_checkable": bool(ab.get("verifiable")),
        }
        if ab.get("verifiable"):
            rec["observed"]["identity_note"] = IDENTITY_NOTE
    return rec


def _title(b: dict) -> str:
    name = display_name(b)
    if b.get("kind") == "known" and b.get("label"):
        op = _op(b)
        return f"{name}: {b['label']}{f' ({op})' if op else ''}, what it does and how to block it | BotSpotter"
    return f"{name}: unidentified bot, observed behaviour | BotSpotter"


def _description(b: dict) -> str:
    ab, bh = b.get("about"), b.get("behaviour") or {}
    if ab:
        d = f"{ab['purpose']} {ab['robots_text']}."
    elif bh.get("summary"):
        d = f"{bh['summary']} Seen {int(b.get('hits') or 0):,} times on {int(b.get('sites') or 0)} site(s)."
    else:
        d = f"An automated client BotSpotter has seen {int(b.get('hits') or 0):,} times."
    return d if len(d) <= 300 else d[:297].rstrip() + "..."


def _jsonld(b: dict, rec: dict) -> str:
    known = b.get("kind") == "known" and b.get("label")
    about = {"@type": "SoftwareApplication", "name": b["label"] if known else rec["name"],
             "applicationCategory": "Web crawler / bot"}
    if rec["about"]:
        about["description"] = rec["about"]["purpose"]
    data = {
        "@context": "https://schema.org", "@type": "WebPage",
        "name": _title(b), "url": rec["url"], "description": _description(b),
        "isPartOf": {"@type": "WebSite", "name": "BotSpotter", "url": SITE + "/"},
        "about": about,
        "dateModified": rec["last_seen"],
    }
    # '<' never appears raw inside the <script> element, whatever a claimed bot's fields contain.
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def _section(b: dict, rec: dict) -> str:
    e = html.escape
    ab = rec["about"]
    rows = []
    if rec["identified_as"]:
        rows.append(("Identified as", rec["identified_as"] + (f" ({rec['operator']})" if rec["operator"] else "")))
    else:
        rows.append(("Kind", "unidentified automation (it does not announce a known bot name)"))
    if rec["category"]:
        rows.append(("Category", rec["category"]))
    rows.append(("Seen", f"{rec['hits']:,} hits on {rec['sites_seen_on']} site(s)"
                 + (f", {rec['first_seen']} to {rec['last_seen']}" if rec["first_seen"] else "")))
    if rec["countries"]:
        rows.append(("Countries", ", ".join(rec["countries"])))
    out = [f'<section id="ssr" class="ssr"><h1>{e(rec["name"])}</h1>']
    if rec["generated_name"] and rec["generated_name"] != rec["name"]:
        out.append(f'<p>Also known as {e(rec["generated_name"])}.</p>')
    if rec["operator_description"]:
        out.append(f'<p><b>From the verified operator:</b> {e(rec["operator_description"])}</p>')
    out.append("<dl>" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>")
    if ab:
        out.append(f'<h2>What it is for (per {e(rec["operator"] or "the operator")})</h2><p>{e(ab["purpose"])}</p><dl>'
                   f'<dt>Your content</dt><dd>{e(ab["content_use"])}</dd>'
                   f'<dt>robots.txt</dt><dd>{e(ab["robots_txt"])}{(" — " + e(ab["note"])) if ab["note"] else ""}</dd>'
                   f'<dt>Block it</dt><dd><code>User-agent: {e(ab["robots_txt_token"])}</code> <code>Disallow: /</code></dd>'
                   f'<dt>Identity</dt><dd>{"checkable: the operator publishes its IP ranges" if ab["identity_checkable"] else "not checkable: no published IP ranges, so anyone can use this name"}</dd></dl>')
    obs = rec["observed"]
    if obs["summary"] or obs["facts"]:
        out.append("<h2>What BotSpotter observed</h2>")
        if obs["summary"]:
            out.append(f"<p>{e(obs['summary'])}</p>")
        out.append("<dl>" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in obs["facts"].items()) + "</dl>")
        if obs.get("identity_note"):
            out.append(f"<p>{e(obs['identity_note'])}</p>")
        out.append("<p>Only from this bot's visits to sites running a BotSpotter sensor.</p>")
    out.append(f'<p>Machine-readable: <a href="/bot/{e(b.get("slug") or "")}.json">JSON</a> · '
               f'<a href="/check">check what your robots.txt allows</a> · <a href="/llms.txt">llms.txt</a></p>')
    out.append(f'<p class="ssr-legal">{e(DISCLAIMER)}</p></section>')
    # Browsers that run the app remove this at once and show the same facts in the bot modal;
    # agents that read HTML without scripts keep it. Same information either way.
    out.append("<script>document.getElementById('ssr').remove()</script>")
    return "".join(out)


_STYLE = ('<style>.ssr{max-width:760px;margin:24px auto;padding:0 16px;line-height:1.5}.ssr dl{display:grid;'
          'grid-template-columns:max-content 1fr;gap:4px 14px}.ssr dt{color:var(--muted)}.ssr dd{margin:0}'
          '.ssr-legal{font-size:12px;color:var(--muted)}</style>')


def _sub(pattern: str, repl: str, text: str) -> str:
    return re.sub(pattern, lambda _m: repl, text, count=1, flags=re.S)


def render(shell: str, b: dict) -> str:
    """The app shell with this bot's facts written in. All values are HTML-escaped."""
    e = html.escape
    rec = public_record(b)
    title, desc, url = _title(b), _description(b), rec["url"]
    s = _sub(r"<title>.*?</title>", f"<title>{e(title)}</title>", shell)
    s = _sub(r'<meta name="description" content="[^"]*">', f'<meta name="description" content="{e(desc)}">', s)
    s = _sub(r'<link rel="canonical" href="[^"]*">', f'<link rel="canonical" href="{e(url)}">', s)
    s = _sub(r'<meta property="og:url" content="[^"]*">', f'<meta property="og:url" content="{e(url)}">', s)
    s = _sub(r'<meta property="og:title" content="[^"]*">', f'<meta property="og:title" content="{e(title)}">', s)
    s = _sub(r'<meta property="og:description" content="[^"]*">', f'<meta property="og:description" content="{e(desc)}">', s)
    s = _sub(r'<meta name="twitter:title" content="[^"]*">', f'<meta name="twitter:title" content="{e(title)}">', s)
    s = _sub(r'<meta name="twitter:description" content="[^"]*">', f'<meta name="twitter:description" content="{e(desc)}">', s)
    head = (f'<link rel="alternate" type="application/json" href="/bot/{e(b.get("slug") or "")}.json">'
            f'<script type="application/ld+json">{_jsonld(b, rec)}</script>{_STYLE}')
    s = s.replace("</head>", head + "</head>", 1)
    return s.replace("<body>", "<body>" + _section(b, rec), 1)


# The other app pages share one HTML shell whose canonical is the home page. Served unchanged, every one of them told
# Google "I am a copy of the home page" while the sitemap listed it as its own page, so Google left them out of the
# index ("Alternative page with proper canonical tag", Search Console, 2026-12-27). Each now gets its own canonical,
# title and description. /check?site=… keeps /check as canonical: its result is drawn by the app, not in the HTML.
PAGES = {
    "/about": ("What is BotSpotter? How the live AI bot map works | BotSpotter",
               "How BotSpotter counts and names AI crawlers: small sensors on participating sites, no IPs or cookies "
               "stored, every bot checked against its operator's published IP ranges."),
    "/check": ("Check any site: what its robots.txt allows AI crawlers | BotSpotter",
               "Type any domain and see what its robots.txt asks 16 AI crawlers (GPTBot, ClaudeBot, PerplexityBot, "
               "Google-Extended and more) to do, with block lines to paste. Also: is this IP really that bot?"),
    "/sensors": ("Add your site as a sensor: see which AI bots visit it | BotSpotter",
                 "Add one line to your site and see which AI crawlers visit it, on a live map. Free, no cookies, "
                 "no IP addresses stored."),
    "/terms": ("Sensor terms and privacy | BotSpotter",
               "What BotSpotter collects, what it never stores, how bot pages are written, and how to ask for a correction."),
    "/claim": ("Claim your bot: operators verify and describe their crawler | BotSpotter",
               "Run a crawler? Prove it is yours and describe it on its BotSpotter page, in your own words."),
    "/stats": ("Audience: who visits BotSpotter | BotSpotter",
               "Public counts of the people who visit BotSpotter, without cookies."),
}


def page_shell(shell: str, path: str) -> str:
    """The shell for one app page: its own canonical, title and description; /admin is never indexed."""
    if path == "/admin":
        return shell.replace("</head>", '<meta name="robots" content="noindex"></head>', 1)
    if path not in PAGES:
        return shell
    e = html.escape
    title, desc = PAGES[path]
    url = SITE + path
    s = _sub(r"<title>.*?</title>", f"<title>{e(title)}</title>", shell)
    s = _sub(r'<meta name="description" content="[^"]*">', f'<meta name="description" content="{e(desc)}">', s)
    s = _sub(r'<link rel="canonical" href="[^"]*">', f'<link rel="canonical" href="{e(url)}">', s)
    s = _sub(r'<meta property="og:url" content="[^"]*">', f'<meta property="og:url" content="{e(url)}">', s)
    s = _sub(r'<meta property="og:title" content="[^"]*">', f'<meta property="og:title" content="{e(title)}">', s)
    s = _sub(r'<meta property="og:description" content="[^"]*">', f'<meta property="og:description" content="{e(desc)}">', s)
    s = _sub(r'<meta name="twitter:title" content="[^"]*">', f'<meta name="twitter:title" content="{e(title)}">', s)
    return _sub(r'<meta name="twitter:description" content="[^"]*">', f'<meta name="twitter:description" content="{e(desc)}">', s)


def not_found(shell: str) -> str:
    s = _sub(r"<title>.*?</title>", "<title>No bot by that name yet | BotSpotter</title>", shell)
    return s.replace("</head>", '<meta name="robots" content="noindex"></head>', 1)


def llms_txt(bots: list[dict]) -> str:
    """The llms.txt convention: what BotSpotter is and where the useful, plain pages are.
    bots: [{slug, name, label, operator, kind, blurb}] busiest first."""
    lines = [
        "# BotSpotter",
        "",
        "> A live counter and world map of AI crawlers and other bots, as seen by sensors on participating "
        "websites. Every bot gets a page with what its operator says it is for, whether it follows "
        "robots.txt, how to block it, and what BotSpotter observed about its behaviour.",
        "",
        "Agents and crawlers are welcome: robots.txt allows everything except /admin. Pages under /bot/ are "
        "plain HTML; add .json for a structured record. No IP addresses or visited sites are ever published.",
        "",
        "## Tools",
        f"- [Check any site]({SITE}/check): which of 16 AI crawlers a site's robots.txt allows (RFC 9309)",
        f"- [robots.txt check API]({SITE}/v1/check/robots?site=example.com): the same as JSON",
        f"- [Is this IP really that bot?]({SITE}/v1/check/ip?ip=20.171.207.5&bot=GPTBot): checks an address against "
        "operators' published IP ranges",
        f"- [Known AI crawlers]({SITE}/v1/check/crawlers): the crawler list the check uses",
        "",
        "## Bots",
    ]
    seen: set[str] = set()
    for b in bots:
        if b.get("kind") != "known" or not b.get("slug"):
            continue
        key = b.get("label") or b.get("name") or ""
        if not key or key in seen:
            continue                                     # one line per known bot: its busiest fingerprint
        seen.add(key)
        op = b.get("operator") if b.get("operator") not in (None, "", "unknown") else ""
        lines.append(f"- [{key}{f' ({op})' if op else ''}]({SITE}/bot/{b['slug']}): {b.get('blurb') or 'bot profile'}")
        if len(seen) >= 60:
            break
    lines += [
        f"- [All bots]({SITE}/sitemap.xml): sitemap of every named bot, including unidentified automation",
        "",
        "## About",
        f"- [What is this?]({SITE}/about)",
        f"- [Live data]({SITE}/v1/snapshot): counters as JSON",
        f"- [New bots feed]({SITE}/feed.xml)",
        f"- [Operators: claim your bot's page]({SITE}/claim)",
        f"- [Terms and privacy]({SITE}/terms)",
        "- [Source code](https://github.com/bhushanladde02/botspotter)",
        "",
        "## Notes",
        f"- {DISCLAIMER}",
        "",
    ]
    return "\n".join(lines)
