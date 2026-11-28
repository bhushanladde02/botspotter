"""jobs/registry_sync.py must not carry upstream junk into the classifier (2026-11-28: a metadata
key became a "bot", operators arrived as Markdown links and "Unclear at this time.")."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("registry_sync", ROOT / "jobs" / "registry_sync.py")
rs = importlib.util.module_from_spec(spec); spec.loader.exec_module(rs)

UPSTREAM = {
    "__usage_ai-training": {"operator": "Not applicable.", "function": "x"},
    "ExampleBot": {"operator": "[Example Inc](https://example.com/bot)", "function": "AI Search Crawlers"},
    "MysteryCrawler": {"operator": "Unclear at this time.", "function": "AI Data Scrapers"},
    "GPTBot": {"operator": "[OpenAI](https://openai.com)", "function": "Scrapes data to train"},
    "Code": {"operator": "Someone", "function": "agent"},
    "notadict": "oops",
}


def test_clean_operator():
    assert rs.clean_operator("[OpenAI](https://openai.com/gptbot)") == ("OpenAI", "https://openai.com/gptbot")
    assert rs.clean_operator("Unclear at this time.") == ("unknown", "")
    assert rs.clean_operator("Not applicable.") == ("unknown", "")
    assert rs.clean_operator(None) == ("unknown", "")
    assert rs.clean_operator("Acme Corp") == ("Acme Corp", "")


def test_sync_filters_junk_and_keeps_layout(monkeypatch, capsys):
    monkeypatch.setattr(rs, "fetch_json", lambda url, headers=None: UPSTREAM)
    reg = json.loads((ROOT / "botspotter" / "data" / "known_bots.json").read_text())
    merged, added = rs.merge(reg["bots"], rs.from_ai_robots_txt())
    assert sorted(added) == ["ExampleBot", "MysteryCrawler"]                 # no metadata key, no short "Code"
    new = {b["pattern"]: b for b in merged if b["pattern"] in added}
    assert new["ExampleBot"] == {"pattern": "ExampleBot", "operator": "Example Inc", "category": "search",
                                 "homepage": "https://example.com/bot"}
    assert new["MysteryCrawler"]["operator"] == "unknown"
    gpt = next(b for b in merged if b["pattern"] == "GPTBot")
    assert gpt["operator"] == "OpenAI"                                       # existing entry untouched
    assert "Code" in capsys.readouterr().err                                 # skipped, and said so
    assert not any("[" in b["operator"] for b in merged)


def test_dump_reproduces_committed_file():
    path = ROOT / "botspotter" / "data" / "known_bots.json"
    assert rs.dump(json.loads(path.read_text())) == path.read_text()
