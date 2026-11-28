"""Daily job: refresh botspotter/data/known_bots.json from public registries.

Sources (all free, no auth):
  - ai.robots.txt (GitHub): community list of AI crawler user agents
  - Cloudflare Radar bots directory (optional; needs CF_API_TOKEN) — operator + category

Runs in GitHub Actions (.github/workflows/jobs.yml) and opens a PR when the
registry changes, so every new bot goes through a human eye once. When the
project grows this moves to an Airflow DAG unchanged (docs/growth.md).

Usage:  python jobs/registry_sync.py [--write]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "botspotter" / "data" / "known_bots.json"
AI_ROBOTS_TXT = "https://raw.githubusercontent.com/ai-robots-txt/ai.robots.txt/main/robots.json"
CF_RADAR_BOTS = "https://api.cloudflare.com/client/v4/radar/bots?limit=500&format=json"

CATEGORY_MAP = {  # ai.robots.txt "function" text -> our category
    "ai data scraper": "training", "ai training": "training", "llm training": "training",
    "ai search": "search", "search": "search", "ai assistant": "agent", "ai agent": "agent",
    "agent": "agent", "scraper": "scraper", "seo": "seo",
}


def fetch_json(url: str, headers: dict | None = None):
    req = urllib.request.Request(url, headers={"User-Agent": "botspotter-registry-sync/0.1", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_PLACEHOLDERS = {"", "unknown", "unclear at this time", "not applicable", "n/a", "na", "none", "tbd", "-"}


def clean_operator(raw) -> tuple[str, str]:
    """Upstream operator text -> (operator, homepage). ai.robots.txt writes Markdown links
    ("[OpenAI](https://openai.com)") and placeholders ("Unclear at this time."); neither may
    reach the bot pages as-is (2026-11-28: 85 links and 67 placeholders in one sync)."""
    text = str(raw or "").strip()
    m = _MD_LINK.search(text)
    homepage = m.group(2) if m else ""
    text = _MD_LINK.sub(lambda x: x.group(1), text).strip()
    if text.lower().rstrip(".").strip() in _PLACEHOLDERS:
        return "unknown", homepage
    return text, homepage


def guess_category(text: str) -> str:
    t = (text or "").lower()
    for k, v in CATEGORY_MAP.items():
        if k in t:
            return v
    return "other"


def from_ai_robots_txt() -> list[dict]:
    data = fetch_json(AI_ROBOTS_TXT)
    out = []
    for name, meta in data.items():
        if name.startswith("_") or not isinstance(meta, dict):   # metadata keys, e.g. "__usage_ai-training"
            continue
        operator, homepage = clean_operator(meta.get("operator"))
        out.append({
            "pattern": name, "operator": operator,
            "category": guess_category(meta.get("function", "")),
            "homepage": homepage, "source": "ai.robots.txt",
        })
    return out


def from_cloudflare_radar() -> list[dict]:
    token = os.environ.get("CF_API_TOKEN")
    if not token:
        return []
    data = fetch_json(CF_RADAR_BOTS, {"Authorization": f"Bearer {token}"})
    out = []
    for b in data.get("result", {}).get("bots", []):
        cat = (b.get("category") or "").lower()
        if "ai" not in cat and "crawler" not in cat and "search" not in cat:
            continue
        operator, _ = clean_operator(b.get("operator"))
        out.append({
            "pattern": b.get("name") or b.get("slug"), "operator": operator,
            "category": guess_category(cat), "homepage": b.get("url", "") or "", "source": "cloudflare-radar",
        })
    return out


# Patterns are case-insensitive substrings of the User-Agent: a short generic word ("Code", "Dot",
# "Muse") can match unrelated clients. Upstream patterns shorter than this need a human: add by hand.
MIN_PATTERN = 6


def merge(existing: list[dict], incoming: list[dict]) -> tuple[list[dict], list[str]]:
    by_pat = {b["pattern"].lower(): b for b in existing}
    added, too_short = [], []
    for b in incoming:
        key = (b.get("pattern") or "").strip().lower()
        if not key or key.startswith("_") or not re.search(r"[a-z]", key):
            continue
        if key not in by_pat and len(key) < MIN_PATTERN:
            too_short.append(b["pattern"])
            continue
        if key in by_pat:
            cur = by_pat[key]
            if cur.get("operator", "unknown") == "unknown" and b.get("operator", "unknown") != "unknown":
                cur["operator"] = b["operator"]
            if not cur.get("homepage") and b.get("homepage"):
                cur["homepage"] = b["homepage"]
            continue
        by_pat[key] = {k: b[k] for k in ("pattern", "operator", "category", "homepage")}
        added.append(b["pattern"])
    if too_short:
        print(f"skipped {len(too_short)} pattern(s) shorter than {MIN_PATTERN} chars (add by hand if real): "
              f"{', '.join(sorted(set(too_short)))}", file=sys.stderr)
    return sorted(by_pat.values(), key=lambda x: x["pattern"].lower()), added


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="write changes to known_bots.json")
    args = ap.parse_args()

    reg = json.loads(REGISTRY.read_text())
    incoming = []
    for src in (from_ai_robots_txt, from_cloudflare_radar):
        try:
            incoming += src()
        except Exception as exc:  # one source down must not block the other
            print(f"warn: {src.__name__} failed: {exc}", file=sys.stderr)
    merged, added = merge(reg["bots"], incoming)
    print(f"registry: {len(reg['bots'])} -> {len(merged)} bots; added {len(added)}: {', '.join(added[:20])}")
    if args.write and added:
        reg["bots"] = merged
        reg["version"] = date.today().isoformat()
        REGISTRY.write_text(dump(reg))
        print("written", REGISTRY)
    return 0


def dump(reg: dict) -> str:
    """Same layout as the committed file — one bot per line — so a sync PR's diff shows only
    the bots it adds (the json.dumps(indent=2) rewrite made a 1,460-line diff on 2026-11-28)."""
    head = {k: v for k, v in reg.items() if k != "bots"}
    lines = ["{"] + [f"    {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}," for k, v in head.items()]
    lines.append('    "bots": [')
    bots = reg["bots"]
    lines += [f"    {json.dumps(b, ensure_ascii=False)}{',' if i < len(bots) - 1 else ''}" for i, b in enumerate(bots)]
    return "\n".join(lines + ["    ]", "}"]) + "\n"


if __name__ == "__main__":
    sys.exit(main())
