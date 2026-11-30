"""The benchmark sites, loaded from sites.json (built with build_sites.py; see its docstring for the steps).

Each site: kind ("list" or "detail"), container_xpath (+ container_selector CSS fallback), the trained Minexa scraper
id, and two URL lists (url = page snapshot on CloudFront, original_url = the real URL):
- trained_urls: the URL(s) the Minexa scraper was trained on (1 for a list site, 4 for a detail site).
  Reference only: the benchmark never downloads, prompts with or scores them.
- test_urls: the URLs every service is run and scored on, type "similar" (same layout as the trained pages).
Expected records come from expected/<site>.json (generate_expected.py), built from test_urls only.

Only sites that passed `build_sites.py validate` ("validated": true) are in SITES; the others are in PENDING.
"""
import json
from pathlib import Path

_ALL: dict = json.loads((Path(__file__).resolve().parent / "sites.json").read_text())

SITES: dict = {name: site for name, site in _ALL.items() if site.get("validated")}
PENDING: dict = {name: site for name, site in _ALL.items() if not site.get("validated")}


def unknown_message(names: list[str]) -> str:
    pending = [n for n in names if n in PENDING]
    missing = [n for n in names if n not in PENDING]
    parts = []
    if pending:
        parts.append(f"not validated yet (run build_sites.py validate): {pending}")
    if missing:
        parts.append(f"not in sites.json: {missing}")
    return "; ".join(parts) + f". Validated sites: {list(SITES)}"
