"""Generate, per site, the trained keys and the expected records of every test URL with an LLM, one JSON file per
site in expected/. All prompts follow the shared extraction rules (services.EXTRACTION_RULES).

1. Trained keys: the stripped containers of ALL trained_urls go in one prompt, which returns every unique key (with
   its value shape) needed for all their data points. These keys are what every llm-* service is asked
   to return ("trained_keys" in the file). If the pages don't fit in one prompt, they are sent one after the
   other, each prompt getting the keys found so far.
   Then a model (KEYS_MODEL / --keys-model, which can be the same one) keeps only the MEANINGFUL keys, from the key
   names and one sample value each (no HTML, so it costs little): page furniture such as section intros, UI text or
   layout counters is dropped. The full list and the dropped keys (with a reason) stay in the file
   ("trained_keys_all", "trained_keys_dropped").
2. Expected records: test_urls only. Each test URL's stripped container is sent with all the keys used so far,
   starting with the trained keys, and must reuse them; a key may be added only for data none of them covers, and
   that key is then passed on to every later prompt too. At the end every test URL gets the full key set (empty "" or
   [] when a value is not on that page). These records and keys ("keys") are what benchmark.py scores.

    python generate_expected.py                          # all enabled, validated sites in sites.json, EXPECTED_MODEL
    python generate_expected.py --model gpt-6.1-sol --sites gsmarena_detail
    python generate_expected.py --force                  # regenerate files that already exist
    python generate_expected.py --workers 8              # 8 sites at the same time (default EXPECTED_WORKERS)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import re
import sys
from urllib.parse import urlparse
from datetime import datetime
from typing import Any

import settings
import sites
from report import console
from services import (ANSWERS, ITEMS_KEY, MEANINGFUL_KEYS_SCHEMA, TRAINED_KEYS_SCHEMA, Case, count_tokens, download, element_html,
                      extraction_prompt, extraction_tool_schema, find_container, llm_answer, llm_cost, max_html_tokens,
                      meaningful_keys_prompt, parse_html, split_html, strip_html, trained_keys_prompt,
                      STRIPPED_CONTAINER_LABEL,
                      CONTAINER_LABEL)
from settings import PRICES, PROVIDERS


def _shape(value: Any) -> str:
    if isinstance(value, list) and any(isinstance(v, dict) for v in value):
        keys = list(dict.fromkeys(k for v in value if isinstance(v, dict) for k in v))
        return f"list of objects with keys {', '.join(keys)}"
    return "list of strings" if isinstance(value, list) else "string"


def _flat(value: Any) -> Any:
    """Coerce to the 3 allowed value types: string, list of strings, list of flat string-valued objects."""
    if value is None:
        return ""
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        items = [v for v in value if v not in (None, "")]
        if any(isinstance(v, dict) for v in items):
            return [{str(k): (" ".join(map(str, x)) if isinstance(x, list) else "" if x is None else str(x))
                     for k, x in (v.items() if isinstance(v, dict) else {"value": v}.items())} for v in items]
        return [json.dumps(v, ensure_ascii=False) if isinstance(v, list) else str(v) for v in items]
    return str(value)


def clean_key(key: Any) -> str:
    """KEYS rule: lowercase a-z, 0-9 and underscores only. Junk keys ("," or "detailed_description:[") become their
    cleaned form or "" (dropped)."""
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", str(key).lower())).strip("_")


def _records(kind: str, payload: Any) -> list[dict]:
    if kind == "list":
        rows = payload.get(ITEMS_KEY) if isinstance(payload, dict) else payload
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    else:
        if isinstance(payload, dict) and isinstance(payload.get(ITEMS_KEY), list) and payload[ITEMS_KEY]:
            payload = payload[ITEMS_KEY][0]
        rows = [payload] if isinstance(payload, dict) else []
    out = []
    for r in rows:
        clean: dict[str, Any] = {}
        for k, v in r.items():
            ck = clean_key(k)
            if ck and (ck not in clean or _empty(clean[ck])):
                clean[ck] = v
        out.append(clean)
    return out


def _empty(value: Any) -> bool:
    return value in ("", [], None)


def _empty_for(shape: str) -> Any:
    return [] if shape.startswith("list") else ""


def learn_keys(keys: dict[str, str], rows: list[dict]) -> list[str]:
    """Add the keys of rows to keys ({key: shape}, in first-seen order). A key first seen empty gets its shape from
    the first non-empty value. Returns the keys that were new."""
    new = []
    for r in rows:
        for k, v in r.items():
            if k not in keys:
                keys[k] = _shape(v)
                new.append(k)
            elif not _empty(v) and keys[k] == "string" and isinstance(v, list):
                keys[k] = _shape(v)
    return new


def page_section(case: Case, strip: bool) -> tuple[str, str, dict]:
    """(container HTML, label, info) of one URL: download, container lookup with walk-up, optional stripping."""
    page, _, _ = download(case)
    element, used, depth = find_container(parse_html(page), case.container_xpath, case.container_selector)
    section = element_html(element)
    if strip:
        section = strip_html(section)
    return section, STRIPPED_CONTAINER_LABEL if strip else CONTAINER_LABEL, {"container_xpath_used": used,
                                                                              "container_depth": depth}


def _norm_shape(shape: Any) -> str:
    """Model-written shapes ('list of objects with keys "a","b"', '... <a>, <b>', '... "name" and "url"') ->
    'list of objects with keys a, b' with cleaned key names."""
    s = " ".join(str(shape or "").lower().split())
    if s.startswith("list of object") or s.startswith("array of object"):
        rest = s.split("keys", 1)[1] if "keys" in s else ""
        subs = [k for k in (clean_key(x) for x in re.split(r",|\band\b", rest)) if k]
        return "list of objects with keys " + ", ".join(dict.fromkeys(subs)) if subs else "list of objects"
    return "list of strings" if s.startswith("list") or s.startswith("array") else "string"


def trained_keys(cases: list[Case], provider: str, model: str, api_key: str, strip: bool
                 ) -> tuple[dict[str, str], dict[str, Any], float, int]:
    """Every unique key (with its shape) for all data points of the trained pages.
    Returns (keys, {key: sample value}, cost, prompts)."""
    sections = []
    for case in cases:
        section, label, _ = page_section(case, strip)
        sections.append((case.original_url, section))
    budget = max_html_tokens(provider, model)
    whole = trained_keys_prompt(cases[0].kind, sections, label)
    if count_tokens(whole) <= budget:
        batches = [sections]
    else:  # too big for one prompt: one page (or one chunk of a page) per prompt, keys carried over
        batches = [[(url, chunk)] for url, section in sections for chunk in split_html(section, budget // 2)]
    keys: dict[str, str] = {}
    examples: dict[str, Any] = {}
    cost = 0.0
    for index, batch in enumerate(batches):
        prompt = whole if len(batches) == 1 else trained_keys_prompt(cases[0].kind, batch, label, dict(keys) or None)
        record = llm_answer(provider, model, prompt, TRAINED_KEYS_SCHEMA, api_key, case=cases[0],
                            service="trained-keys", run=1, chunk=index)
        cost += llm_cost(PRICES[provider][model], record["usage"])["total_cost"]
        if record["error"]:
            raise RuntimeError(f"{record['error']}: {str(record.get('raw_text'))[:300]}")
        answer = record["answer"]
        items = answer.get("keys") if isinstance(answer, dict) else answer
        for item in items if isinstance(items, list) else []:
            key = clean_key(item.get("key") if isinstance(item, dict) else item)
            if key and key not in keys:
                keys[key] = _norm_shape(item.get("shape") if isinstance(item, dict) else "")
                examples[key] = item.get("example", "") if isinstance(item, dict) else ""
    return keys, examples, cost, len(batches)


def model_provider(model: str) -> str | None:
    return next((prov for prov, models in PRICES.items() if model in models), None)


def meaningful_keys(kind: str, urls: list[str], keys: dict[str, str], examples: dict[str, Any], model: str,
                    case: Case) -> tuple[dict[str, str], list[dict], float]:
    """Keep only the meaningful trained keys, decided by `model` from the key names and one sample value each (no
    HTML). Returns (kept keys, [{"key", "reason"}] dropped, cost)."""
    provider = model_provider(model)
    api_key = (PROVIDERS[provider]["api_key"] or "").strip()
    site = ", ".join(dict.fromkeys(urlparse(u).netloc.removeprefix("www.") for u in urls)) or "this website"
    prompt = meaningful_keys_prompt(kind, site, [(k, shape, examples.get(k, "")) for k, shape in keys.items()])
    record = llm_answer(provider, model, prompt, MEANINGFUL_KEYS_SCHEMA, api_key, case=case,
                        service="meaningful-keys", run=1, chunk=0)
    cost = llm_cost(PRICES[provider][model], record["usage"])["total_cost"]
    if record["error"]:
        raise RuntimeError(f"{record['error']}: {str(record.get('raw_text'))[:300]}")
    answer = record["answer"] if isinstance(record["answer"], dict) else {}
    keep = {clean_key(k) for k in answer.get("keep") or [] if isinstance(k, str)}
    reasons = {clean_key(d.get("key")): d.get("reason", "") for d in answer.get("dropped") or [] if isinstance(d, dict)}
    kept = {k: v for k, v in keys.items() if k in keep}
    dropped = [{"key": k, "reason": reasons.get(k, "")} for k in keys if k not in keep]
    return kept, dropped, cost


def extract(case: Case, provider: str, model: str, api_key: str, keys: dict[str, str], strip: bool
            ) -> tuple[list[dict], dict, float]:
    """keys is updated in place: chunks and later URLs all see every key learned so far."""
    section, label, info = page_section(case, strip)
    chunks = split_html(section, max_html_tokens(provider, model))
    rows: list[dict] = []
    cost = 0.0

    def call(index: int, chunk: str, known: dict[str, str]) -> dict:
        prompt = extraction_prompt(case.kind, case.original_url, label, chunk, dict(known) or None, key_mode="extend")
        return llm_answer(provider, model, prompt, extraction_tool_schema(case.kind), api_key, case=case,
                          service="expected-generation", run=1, chunk=index)

    # Chunk 0 runs alone first so its new keys reach every other chunk; the rest then run CHUNK_WORKERS at a time
    # with the keys known after chunk 0. Answers are processed in page order.
    answers = [call(0, chunks[0], keys)]
    if len(chunks) > 1 and not answers[0]["error"]:
        known = dict(keys)
        learn_keys(known, [{k: _flat(v) for k, v in r.items()} for r in _records(case.kind, answers[0]["answer"])])
        with ThreadPoolExecutor(max_workers=min(settings.CHUNK_WORKERS, len(chunks) - 1)) as pool:
            answers += list(pool.map(lambda ic: call(ic[0], ic[1], known), list(enumerate(chunks))[1:]))
    for record in answers:
        cost += llm_cost(PRICES[provider][model], record["usage"])["total_cost"]
        if record["error"]:
            raise RuntimeError(f"{record['error']}: {str(record.get('raw_text'))[:300]}")
        got = [{k: _flat(v) for k, v in r.items()} for r in _records(case.kind, record["answer"])]
        learn_keys(keys, got)
        if case.kind == "list":
            rows.extend(got)
        elif got:
            if not rows:
                rows = [{}]
            for k, v in got[0].items():  # detail split in chunks: first non-empty value per key wins
                if k not in rows[0] or _empty(rows[0][k]):
                    rows[0][k] = v
    return rows, {**info, "chunks": len(chunks)}, cost


def conform(rows: list[dict], keys: dict[str, str]) -> list[dict]:
    """Every row gets every key, in key order; absent or empty values become "" or [] by the key's shape."""
    return [{k: _empty_for(shape) if _empty(r.get(k)) else r[k] for k, shape in keys.items()} for r in rows]


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Generate expected JSON per site with an LLM.")
    p.add_argument("--model", default=settings.EXPECTED_MODEL,
                   help=f"model id with a price entry (default EXPECTED_MODEL={settings.EXPECTED_MODEL})")
    p.add_argument("--sites", help="only these site ids, comma-separated")
    p.add_argument("--workers", type=int, default=settings.EXPECTED_WORKERS,
                   help=f"sites processed at the same time (default EXPECTED_WORKERS={settings.EXPECTED_WORKERS}); "
                        f"the test URLs of one site stay in order")
    p.add_argument("--force", action="store_true", help="regenerate sites whose JSON file already exists")
    p.add_argument("--replay", action="store_true", help="reuse saved LLM answers from the answer store")
    p.add_argument("--no-strip", action="store_true", help="send the raw container HTML instead of the stripped one")
    p.add_argument("--keys-model", default=settings.KEYS_MODEL,
                   help=f"model that keeps only the meaningful trained keys, from key names + one sample "
                        f"value (no HTML); 'none' keeps them all (default KEYS_MODEL={settings.KEYS_MODEL})")
    args = p.parse_args(argv)
    keys_model = None if args.keys_model.lower() in ("", "none") else args.keys_model
    if keys_model and model_provider(keys_model) is None:
        console.print(f"[red]Unknown keys model {keys_model!r}: it needs a price entry in settings.PRICES[/red]")
        return 2
    if keys_model and not (PROVIDERS[model_provider(keys_model)]["api_key"] or "").strip() and not args.replay:
        console.print(f"[red]{PROVIDERS[model_provider(keys_model)]['env_key']} is not set in .env (needed by the keys "
                      f"model {keys_model})[/red]")
        return 2

    provider = next((prov for prov, models in PRICES.items() if args.model in models), None)
    if provider is None:
        console.print(f"[red]Unknown model {args.model!r}: it needs a price entry in settings.PRICES[/red]")
        return 2
    api_key = (PROVIDERS[provider]["api_key"] or "").strip()
    if not api_key and not args.replay:
        console.print(f"[red]{PROVIDERS[provider]['env_key']} is not set in .env[/red]")
        return 2
    ANSWERS.configure("replay" if args.replay else "live")

    all_sites = dict(sites.SITES)
    wanted = [s.strip() for s in (args.sites or "").split(",") if s.strip()]
    unknown = [s for s in wanted if s not in all_sites]
    if unknown:
        console.print(f"[red]Unknown site(s): {sites.unknown_message(unknown)}[/red]")
        return 2
    settings.EXPECTED_DIR.mkdir(parents=True, exist_ok=True)
    todo = [(site_id, site) for site_id, site in all_sites.items()
            if not ((wanted and site_id not in wanted) or (not wanted and not site.get("enabled", True)))]

    def run_site(site_id: str, site: dict) -> float:
        """One site, start to end; returns its cost. Lines are prefixed with the site id (sites run in parallel)."""
        site_cost = 0.0

        def say(message: str) -> None:
            plain = re.sub(r"^\[[a-z ]+\]", "", message)  # starts after a [color] tag
            console.print(message if plain.startswith(site_id) else f"{site_id}: {message.strip()}")

        out_path = settings.EXPECTED_DIR / f"{site_id}.json"
        if out_path.exists() and not args.force:
            say(f"{site_id}: {out_path} exists, skipped (use --force to regenerate)")
            return site_cost
        tests = site.get("test_urls") or []
        if not tests:
            say(f"[yellow]{site_id}: no test_urls, skipped[/yellow]")
            return site_cost
        result = {"site": site_id, "kind": site["kind"], "model": f"{provider}/{args.model}",
                  "generated_at": datetime.now().isoformat(timespec="seconds"), "trained_urls": [],
                  "keys_model": None, "trained_keys": {}, "trained_keys_all": {}, "trained_keys_dropped": [],
                  "keys": [], "key_shapes": {}, "variants": {}}

        def make_case(variant: str, t: dict) -> Case:
            return Case(id=site_id, variant=variant, kind=site["kind"], url=t["url"],
                        original_url=t.get("original_url") or t["url"], is_snapshot="original_url" in t,
                        test_type=t.get("type", "trained"), columns=(), shapes=(), llm_keys=(), llm_shapes=(),
                        container_xpath=site["container_xpath"], container_selector=site.get("container_selector"),
                        minexa_scraper_id=site["minexa_scraper_id"], expected=None, unscored=True)

        # 1. trained keys, from all trained_urls in one prompt
        trained = [make_case(f"trained_{i}", t) for i, t in enumerate(site.get("trained_urls") or [], start=1)]
        keys: dict[str, str] = {}
        if not trained:
            say(f"[yellow]{site_id}: no trained_urls: no trained keys, the LLM services will get the "
                          f"expected keys instead[/yellow]")
        else:
            say(f"{site_id}: trained keys from {len(trained)} trained URL(s)")
            try:
                keys, examples, cost, prompts = trained_keys(trained, provider, args.model, api_key,
                                                             not args.no_strip)
            except Exception as exc:
                say(f"  [red]trained keys failed: {type(exc).__name__}: {exc}[/red]")
                return site_cost
            site_cost += cost
            say(f"  {len(keys)} keys, {prompts} prompt(s), ${cost:.4f}: {', '.join(keys)}")
            result["trained_keys_all"] = {k: {"shape": v, "example": examples.get(k, "")} for k, v in keys.items()}
            if keys_model and keys:
                try:
                    kept, dropped, cost = meaningful_keys(site["kind"], [c.original_url for c in trained], keys,
                                                          examples, keys_model, trained[0])
                except Exception as exc:
                    say(f"  [red]meaningful keys ({keys_model}) failed: {type(exc).__name__}: {exc}[/red]")
                    return site_cost
                site_cost += cost
                say(f"  meaningful keys ({keys_model}): kept {len(kept)} of {len(keys)}, ${cost:.4f}; "
                              f"dropped: {', '.join(d['key'] for d in dropped) or 'none'}")
                keys = kept
                result["keys_model"], result["trained_keys_dropped"] = keys_model, dropped
        result["trained_urls"] = [c.original_url for c in trained]
        result["trained_keys"] = dict(keys)

        # 2. expected records of the test URLs, starting from the trained keys
        raw: dict[str, tuple[Case, list[dict], dict]] = {}
        for number, t in enumerate(tests, start=1):
            case = make_case(f"test_{number}", {"type": "similar", **t})
            say(f"{site_id}/{case.variant}: {case.original_url}")
            before = set(keys)
            try:
                rows, info, cost = extract(case, provider, args.model, api_key, keys, not args.no_strip)
            except Exception as exc:
                say(f"  [red]failed: {type(exc).__name__}: {exc}[/red]")
                continue
            site_cost += cost
            added = [k for k in keys if k not in before]
            if added and (before or trained):
                say(f"  [yellow]new keys (passed on to the next URLs): {added}[/yellow]")
            say(f"  {len(rows)} record(s), {len(keys)} keys so far, container depth "
                f"{info['container_depth']}, {info['chunks']} chunk(s), ${cost:.4f}")
            raw[case.variant] = (case, rows, info)
        result["keys"], result["key_shapes"] = list(keys), dict(keys)
        for name, (case, rows, info) in raw.items():
            rows = conform(rows, keys)
            empty = [k for k in keys if all(_empty(r[k]) for r in rows)] if rows else list(keys)
            say(f"{site_id}/{name}: {len(rows)} record(s), {len(empty)} of {len(keys)} keys empty")
            result["variants"][name] = {"url": case.url, "original_url": case.original_url, "type": case.test_type,
                                        **info, "expected": rows}
        if not result["variants"]:
            return site_cost
        out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        say(f"  -> {out_path}")
        return site_cost

    def safe_run(item: tuple[str, dict]) -> float:
        try:
            return run_site(*item)
        except Exception as exc:  # one site failing must not stop the others
            console.print(f"[red]{item[0]}: failed: {type(exc).__name__}: {exc}[/red]")
            return 0.0

    workers = max(1, min(args.workers, len(todo) or 1))
    if workers > 1:
        console.print(f"{len(todo)} site(s), {workers} at a time")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        total_cost = sum(pool.map(safe_run, todo))
    console.print(f"total cost: ${total_cost:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
