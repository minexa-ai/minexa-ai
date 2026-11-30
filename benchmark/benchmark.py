import argparse
import json
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import settings
import sites
from report import (PageIndex, apply_column_map, column_map, console, expected_keys, norm_text, print_results, write_comparison,
                    normal_rows, render_results, requested_columns, score_run, summarize, tagged_rows)
from services import (ANSWERS, SCENARIO_LABELS, Case, MissingAnswer, Result, ServiceUnavailable, download, element_html,
                      extract_with_llm, extraction_prompt, fetch_page, extract_with_minexa, find_container,
                      minexa_body, parse_html, retry_count, time_minexa_columns, strip_html)
from settings import PARALLEL_RUNS, PRICES, PROVIDERS, RESULTS_DIR, SCENARIO_TIMES, SCENARIOS, SERVICES

LLM_ONLY_CONTAINER = ("llm-only-full-html-target-container", "llm-only-full-html-target-container-stripped-html")


@dataclass(frozen=True)
class WorkItem:
    """One service, one site, one run: all the site's test URLs, run PARALLEL_RUNS at a time."""
    index: int
    contender: str
    cases: tuple[Case, ...]
    run: int
    scenario: str
    job: str                      # minexa | llm


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Compare Minexa and LLM extraction services.")
    store = p.add_mutually_exclusive_group()
    store.add_argument("--replay", action="store_true",
                       help="reuse saved answers (LLM, Minexa, pages); call the API only for missing ones")
    store.add_argument("--offline", action="store_true",
                       help="use saved answers only; a missing answer fails that run instead of calling the API")
    p.add_argument("--answers", type=Path, help=f"answer store directory (default {settings.ANSWERS_DIR})")
    p.add_argument("--runs", type=int, help=f"runs per URL and service (default RUNS={settings.RUNS})")
    p.add_argument("--tiers", help=f"model classes to run, comma-separated (default {','.join(settings.TIERS)}; "
                                   f"valid: {','.join(settings.MODEL_TIERS['openai'])})")
    p.add_argument("--models", help="only these model ids, comma-separated (e.g. gpt-6-luna,claude-haiku-5-5)")
    p.add_argument("--services", help="only these services, comma-separated (default: SERVICES in settings.py / .env;"
                                         " all five: SCENARIO_TIMES)")
    p.add_argument("--sites", help="only these site ids, comma-separated")
    p.add_argument("--top500-timing", action="store_true",
                   help="minexa-only: skip the matched-columns timing call and keep the top_500 call's time "
                        "(same as MINEXA_COLUMN_TIMING=false)")
    return p.parse_args(argv)


def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def load_cases(args: argparse.Namespace) -> list[Case]:
    """One case per test URL. trained_urls are never loaded: they only matter to Minexa, which already knows them."""
    all_sites = dict(sites.SITES)
    wanted = _csv(args.sites)
    unknown = [s for s in wanted if s not in all_sites]
    if unknown:
        raise SystemExit(f"Unknown site(s): {sites.unknown_message(unknown)}")
    cases: list[Case] = []
    for site_id, site in all_sites.items():
        if (wanted and site_id not in wanted) or (not wanted and not site.get("enabled", True)):
            continue
        tests = site.get("test_urls") or []
        if not tests:
            console.print(f"[yellow]{site_id}: no test_urls, skipped[/yellow]")
            continue
        # Expected records come from expected/<site>.json (generate_expected.py), not from sites.json.
        expected_path = settings.EXPECTED_DIR / f"{site_id}.json"
        if not expected_path.exists():
            raise SystemExit(f"{site_id}: no {expected_path}. Generate it first: "
                             f"python generate_expected.py --sites {site_id}")
        generated = json.loads(expected_path.read_text(encoding="utf-8"))
        columns: list[str] = list(generated.get("keys") or [])
        if not columns:
            raise SystemExit(f"{site_id}: {expected_path} has no keys (regenerate it with --force)")
        shapes = generated.get("key_shapes") or {}
        if "trained_keys" not in generated:
            raise SystemExit(f"{site_id}: {expected_path} has no trained_keys (made by an older version): regenerate "
                             f"it with python generate_expected.py --sites {site_id} --force")
        # What every LLM is asked for: the keys found on the trained pages (falls back to the expected keys when the
        # site has no trained_urls).
        llm_shapes = generated["trained_keys"] or {c: shapes.get(c, "string") for c in columns}
        # Every service is scored on exactly the keys the LLMs are asked for (the meaningful keys of the trained
        # pages). Keys generate_expected.py added from the test pages stay in expected/<site>.json but are not scored.
        missing = [k for k in llm_shapes if k not in columns]
        if missing:
            raise SystemExit(f"{site_id}: requested keys without expected values in {expected_path}: {missing}")
        columns = [c for c in columns if c in llm_shapes]
        for number, test in enumerate(tests, start=1):
            name = f"test_{number}"
            entry = generated["variants"].get(name) or {}
            url = test["url"]
            expected = entry.get("expected") if entry.get("url") == url else None
            if expected is None:
                console.print(f"[yellow]{site_id}/{name}: not in {expected_path.name} (or its URL changed), run "
                              f"unscored; regenerate with python generate_expected.py --sites {site_id} --force"
                              f"[/yellow]")
            cases.append(Case(
                id=site_id, variant=name, kind=site["kind"], url=url,
                original_url=test.get("original_url") or url, is_snapshot="original_url" in test,
                test_type=test.get("type", "similar"), columns=tuple(columns),
                shapes=tuple(shapes.get(c, "string") for c in columns),
                llm_keys=tuple(llm_shapes), llm_shapes=tuple(llm_shapes.values()),
                container_xpath=site["container_xpath"], container_selector=site.get("container_selector"),
                minexa_scraper_id=site["minexa_scraper_id"], minexa_build_s=site.get("minexa_build_s"),
                expected=None if expected is None else (expected[0] if site["kind"] == "detail" else expected),
                unscored=expected is None))
        if site["kind"] == "detail":
            scored = sum(1 for c in cases if c.id == site_id and not c.unscored)
            if scored < 4:
                console.print(f"[yellow]{site_id}: detail site has {scored} scored test URL(s); Minexa column "
                              f"matching needs at least 4 to be reliable.[/yellow]")
    if not cases:
        raise SystemExit("No sites selected (check enabled flags or --sites).")
    return cases


def has_expected(case: Case) -> bool:
    """False for a test page without expected records: it is not part of any result."""
    return not case.unscored and bool(case.expected)


def load_contenders(args: argparse.Namespace) -> dict[str, str]:
    scenarios = list(SERVICES)
    if args.services:
        scenarios = _csv(args.services)
        unknown = [s for s in scenarios if s not in SCENARIOS]
        if unknown:
            raise SystemExit(f"Unknown service(s) {unknown}. Valid: {list(SCENARIOS)}")
    offline = args.offline

    def key(provider: str) -> str:
        cfg = PROVIDERS[provider]
        value = (cfg["api_key"] or "").strip()
        if not value and not offline:
            raise SystemExit(f"Provider {provider!r} is enabled but {cfg['env_key']} is not set in .env")
        return value

    tiers = _csv(args.tiers) or settings.TIERS
    for tier in tiers:
        if tier not in settings.MODEL_TIERS["openai"]:
            raise SystemExit(f"Unknown tier {tier!r}. Valid: {list(settings.MODEL_TIERS['openai'])}")
    model_filter = _csv(args.models)
    models: list[tuple[str, str, str]] = []
    for provider in ("openai", "anthropic", "google"):
        if provider not in settings.ENABLED:
            continue
        if model_filter:  # --models wins over tiers / *_MODELS; any model with a price entry is allowed
            candidates = [m for m in model_filter if m in PRICES.get(provider, {})]
        else:
            candidates = settings.provider_models(provider, tiers)
        for model in candidates:
            if model not in PRICES.get(provider, {}):
                raise SystemExit(f"{provider} model {model!r} has no price entry in settings.PRICES")
            models.append((provider, model, key(provider)))
    unknown_models = [m for m in model_filter if m not in {model for _, model, _ in models}]
    if unknown_models:
        raise SystemExit(f"--models {unknown_models}: not a known model of an enabled provider "
                         f"({', '.join(settings.ENABLED)})")
    contenders: dict[str, str] = {}
    for scenario in scenarios:
        if scenario == "minexa-only":
            if "minexa" in settings.ENABLED:
                contenders["minexa-only"] = key("minexa")
            continue
        for provider, model, api_key in models:
            contenders[f"{scenario}/{provider}/{model}"] = api_key
    if not contenders:
        raise SystemExit("Nothing to run: no enabled provider/model/service combination.")
    return contenders


def _scenario_of(contender: str) -> str:
    return contender.split("/")[0]


def _provider_model(contender: str) -> tuple[str, str]:
    provider, model = contender.split("/")[1:3]
    return provider, model


def _training(scenario: str, case: Case) -> float | None:
    """Training seconds: fixed per scenario, or (None in SCENARIO_TIMES) the site's saved Minexa scraper build time."""
    value = SCENARIO_TIMES[scenario]["training_s"]
    return case.minexa_build_s if value is None else float(value)


def prepare_input(scenario: str, page_html: str, case: Case) -> tuple[str, tuple[str, int] | None]:
    """The LLM input of an llm-only service, built from a freshly downloaded page. Returns (content, (container XPath
    used, depth) or None). Parsing, container lookup and stripping all happen here, so they are timed."""
    if scenario == "llm-only-full-html":
        return page_html, None
    if scenario == "llm-only-stripped-html":
        return strip_html(page_html), None
    element, used, depth = find_container(parse_html(page_html), case.container_xpath, case.container_selector)
    content = element_html(element)
    if scenario == "llm-only-full-html-target-container-stripped-html":
        content = strip_html(content)
    return content, (used, depth)


def _run_llm_only(contender: str, scenario: str, case: Case, run: int, api_key: str) -> Result:
    """One URL of an llm-only service: its own download (like a Minexa call), input preparation, then the LLM."""
    begin = time.perf_counter()
    try:
        page_html, _, _ = fetch_page(case, f"{contender}__run{run}")
        content, container = prepare_input(scenario, page_html, case)
        provider, model = _provider_model(contender)
        result = extract_with_llm(provider, model, case, content, api_key, scenario, run,
                                  label=SCENARIO_LABELS[scenario])
    except ServiceUnavailable:
        raise
    except Exception as exc:
        result, container = Result(error=f"{type(exc).__name__}: {exc}", cost=0.0), None
    result.solo_ms = (time.perf_counter() - begin) * 1000
    if container is not None:
        result.container_used, result.container_depth = container
    return result


def _call_group(item: WorkItem, contenders: dict[str, str]) -> list[Result]:
    api_key = contenders[item.contender]
    if item.job == "minexa":
        return extract_with_minexa(list(item.cases), api_key, item.run)
    work = lambda case: _run_llm_only(item.contender, item.scenario, case, item.run, api_key)
    with ThreadPoolExecutor(max_workers=min(PARALLEL_RUNS, len(item.cases))) as pool:
        return list(pool.map(work, item.cases))


def group_path(item: WorkItem) -> Path:
    """Where this group's measured time is saved. The name depends on everything that changes the calls or their
    time, so a time is never reused for other pages, fields, prompts or settings."""
    first = item.cases[0]
    if item.job == "minexa":
        key: Any = minexa_body(list(item.cases))
    else:
        key = [[c.url for c in item.cases], first.container_xpath, first.container_selector,
               extraction_prompt(first.kind, "", "", "", dict(zip(first.llm_keys, first.llm_shapes))),
               PARALLEL_RUNS, settings.CHUNK_WORKERS, settings.MAX_CHUNK_TOKENS, settings.MAX_OUTPUT_TOKENS]
    return ANSWERS.site_path(first.id, f"group__{item.contender}__run{item.run}", item.contender, item.run,
                             settings.TIMEOUT_S, settings.RETRY_WAITS, key)


def _set_times(results: list[Result], timing: dict | None) -> list[Result]:
    """Every URL of a group gets the same time: the group's start-to-finish time / its URLs, failed URLs included."""
    for i, r in enumerate(results):
        r.ms = r.ms_scored = timing["seconds"] * 1000 / len(results) if timing else None
        r.ms_clean = r.ms if timing and not timing["failed"] and not timing["retries"] else None
        r.solo_ms = timing["page_ms"][i] if timing else None
    return results


def _run_group(item: WorkItem, contenders: dict[str, str]) -> list[Result]:
    """One group, timed from start to finish: downloads, input preparation, parallel chunks, retries and failures.

    The group's time is saved only once the whole group has finished. With --replay, a finished group is read back
    with its time and its failures, and an unfinished one runs again from its start, ignoring its saved answers.
    So a time never mixes new calls and saved answers, and a failure can't be replaced by a better answer.
    --offline without a saved time still scores the answers, but their time is not known (None).
    Minexa's time is that of its API call, without saving its answer to disk. LLM times include saving their answers
    and download records."""
    path = group_path(item)
    timing = json.loads(path.read_text(encoding="utf-8")) if ANSWERS.mode != "live" and path.exists() else None
    if timing is not None or ANSWERS.mode == "offline":
        ANSWERS.group = "saved"
        try:
            results = _call_group(item, contenders)
        except MissingAnswer as exc:
            results = [Result(error=f"MissingAnswer: {exc}", cost=0.0) for _ in item.cases]
        finally:
            ANSWERS.group = None
        if ANSWERS.mode == "offline" or not any((r.error or "").startswith("MissingAnswer") for r in results):
            return _set_times(results, timing)
        console.print(f"  {item.contender} {item.cases[0].id} run {item.run}: a saved answer is missing, "
                      "the whole group runs again")

    path.unlink(missing_ok=True)  # until this attempt finishes, the group is unfinished
    started_at, retries = datetime.now().isoformat(timespec="seconds"), retry_count()
    ANSWERS.group = "fresh"
    start = time.perf_counter()
    try:
        results = _call_group(item, contenders)
        seconds = time.perf_counter() - start
    finally:
        ANSWERS.group = None
    if item.job == "minexa":
        seconds = results[0].ms * len(results) / 1000
    timing = {"type": "group", "service": item.contender, "site": item.cases[0].id, "run": item.run,
              "variants": [c.variant for c in item.cases], "started_at": started_at, "seconds": seconds,
              "failed": sum(1 for r in results if r.error), "retries": retry_count() - retries,
              "page_ms": [r.solo_ms for r in results]}
    ANSWERS.save(path, timing)
    return _set_times(results, timing)


def make_items(cases: list[Case], contenders: dict[str, str], runs: int) -> list[WorkItem]:
    """One group per service, site and run, with the same pages for every service. Each run covers all sites before
    the next one starts. Sites and services are in a mixed order (the same on every start), so no service always
    goes first or always runs at the same time of day."""
    items: list[WorkItem] = []
    for run in range(1, runs + 1):
        rng = random.Random(f"minexa-benchmark-run-{run}")
        site_ids = list(dict.fromkeys(c.id for c in cases))
        rng.shuffle(site_ids)
        for site_id in site_ids:
            group = tuple(c for c in cases if c.id == site_id)
            order = list(contenders)
            rng.shuffle(order)
            for contender in order:
                scenario = _scenario_of(contender)
                items.append(WorkItem(len(items), contender, group, run, scenario,
                                      "minexa" if scenario == "minexa-only" else "llm"))
    return items


def run_groups(items: list[WorkItem], contenders: dict[str, str]) -> list[tuple[WorkItem, list[Result]]]:
    """One group at a time, for every service, so groups never slow each other down."""
    finished = []
    for item in items:
        outcome = _run_group(item, contenders)
        for r in outcome:
            r.mode = item.scenario
        failed = sum(1 for r in outcome if r.error)
        status = "ok" if not failed else f"{failed} failed: {next(r.error for r in outcome if r.error)}"
        saved = " (saved)" if all(r.replayed for r in outcome) else ""
        ms = "time unknown" if outcome[0].ms is None else f"{outcome[0].ms:>10,.0f} ms/URL"
        console.print(f"  [{item.index + 1}/{len(items)}] run {item.run}  {item.contender:<58} "
                      f"{item.cases[0].id} ({len(item.cases)} URLs) {ms}{saved}  {status}", markup=False)
        finished.append((item, outcome))
    return finished


@dataclass
class Page:
    """The page downloaded once per URL, used only for things that are NOT timed: the hallucination check, Minexa
    column matching and the container log. Every timed run downloads the page again (fetch_page)."""
    html: str | None
    error: str | None
    tree: Any = None
    container: tuple[Any, str, int] | None = None


def prepare_page(case: Case) -> Page:
    try:
        text, _, _ = download(case)
    except Exception as exc:
        return Page(None, f"could not download page: {type(exc).__name__}: {exc}")
    page = Page(text, None, tree=parse_html(text))
    page.container = find_container(page.tree, case.container_xpath, case.container_selector)
    _, used, depth = page.container
    console.print(f"  container: depth {depth}, XPath used {used}")
    return page


def write_results_json(path: Path, runs: int, mode: str, summaries: dict, result_map: dict,
                       column_maps: dict) -> None:
    """The JSON report written one result at a time: building the whole results list first (asdict of every run)
    ran a 5-run, 7-contender benchmark out of memory (2026-11-20)."""
    def dump(value: Any, indent: str) -> str:
        return json.dumps(value, indent=2, ensure_ascii=False, default=str).replace("\n", "\n" + indent)

    def items(rows) -> None:
        first = True
        for row in rows:
            out.write(("\n" if first else ",\n") + "    " + dump(row, "    "))
            first = False
        out.write("\n  " if not first else "")

    with open(path, "w", encoding="utf-8") as out:
        out.write(f'{{\n  "runs": {json.dumps(runs)},\n  "mode": {json.dumps(mode)},\n  "summaries": [')
        items({"service": k[0], "site": k[1], "variant": k[2], **v} for k, v in summaries.items())
        out.write('],\n  "results": [')
        items({"service": k[0], "site": k[1], "variant": k[2], "run": i + 1, **asdict(r)}
              for k, rs in result_map.items() for i, r in enumerate(rs))
        out.write('],\n  "column_maps": ')
        out.write(dump({f"{svc} / {site}": {"mapping": m[0], "details": m[1], "excluded": m[2]}
                        for (svc, site), m in column_maps.items()}, "  "))
        out.write("\n}\n")


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    mode = "offline" if args.offline else "replay" if args.replay else "live"
    ANSWERS.configure(mode, args.answers)
    runs = args.runs or settings.RUNS
    try:
        contenders = load_contenders(args)
        cases = load_cases(args)
    except SystemExit as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    console.print(f"answers: {mode} ({ANSWERS.root})")
    console.print("services: " + ", ".join(contenders))
    console.print(f"parallel: one group at a time, {PARALLEL_RUNS} URLs at a time in it (ms per URL = the group's "
                  "start-to-finish time / its URLs)")

    # Test pages without expected records are left out before any call, for every service, so accuracy, time, cost
    # and credits all cover the same pages.
    left_out = [f"{c.id}/{c.variant}" for c in cases if not has_expected(c)]
    cases = [c for c in cases if has_expected(c)]
    if left_out:
        console.print("\nNo expected records, not called and left out of all results: " + ", ".join(left_out))
    if not cases:
        console.print("[red]No test page has expected records.[/red]")
        return 2

    scenarios_on = {_scenario_of(c) for c in contenders}
    failures: list[str] = []
    result_map: dict[tuple[str, str, str], list[Result]] = {}
    depth_log: dict[tuple[str, str, str], tuple[int, str]] = {}
    pages: dict[tuple[str, str], Page] = {}

    def add(contender: str, case: Case, run: int, result: Result) -> None:
        result_map.setdefault((contender, case.id, case.variant), []).append(result)
        if result.error:
            failures.append(f"{contender} / {case.id}/{case.variant} / run {run}: {result.error}")

    for case in cases:
        console.print(f"\n{case.id}/{case.variant}: {case.original_url}")
        page = pages[(case.id, case.variant)] = prepare_page(case)
        if page.container and scenarios_on & set(LLM_ONLY_CONTAINER):
            depth_log[("llm-only target-container", f"{case.id}/{case.variant}", case.container_xpath)] = \
                (page.container[2], page.container[1])
    bad_pages = [f"{site}/{variant}: {p.error}" for (site, variant), p in pages.items() if p.error]
    if bad_pages:  # otherwise some services would run on fewer pages than others
        console.print("\nStopped before any paid call, a page can't be read:\n" + "\n".join(bad_pages), markup=False)
        return 1

    def stopped(exc: Exception) -> int:
        console.print(f"\nStopped, nothing scored: {exc}\nFinished groups are saved. Fix the problem, then run the "
                      "same command with --replay: finished groups are reused, the interrupted one runs again from "
                      "its start.", markup=False)
        return 1

    report_minexa = "minexa-only" in contenders
    items = make_items(cases, contenders, runs)
    console.print(f"\nRunning {len(items)} groups, one at a time, {PARALLEL_RUNS} URLs at a time in each")
    try:
        finished = run_groups(items, contenders)
    except ServiceUnavailable as exc:
        return stopped(exc)
    for item, outcome in finished:
        for case, result in zip(item.cases, outcome):
            result.training_s = _training(item.scenario, case)
            add(item.contender, case, item.run, result)
    # Groups ran in a mixed order: back to site, service, page order (the runs of a page are already in order).
    result_map = {(contender, c.id, c.variant): result_map[(contender, c.id, c.variant)]
                  for site_id in dict.fromkeys(c.id for c in cases) for contender in contenders
                  for c in cases if c.id == site_id}
    no_time = sum(1 for _, outcome in finished if outcome[0].ms is None)
    if no_time:
        console.print(f"\n{no_time} of {len(finished)} groups have no saved time (unfinished, or run with other "
                      "settings or an older version): they are scored, but not in the times")

    # Scoring ------------------------------------------------------------------------------------------------------
    # Every service's returned columns are paired with the expected keys by report.column_map, over all scored pages
    # and successful runs of a site. Some rules are different for Minexa: a column must score better than leaving the
    # key empty, there is no same-name rule, and text_with_tags and home columns are used in score_run.
    console.print("\nScoring...")
    container_len = {k: len(norm_text(" ".join(p.container[0].itertext()))) if p.container else 0
                     for k, p in pages.items()}
    column_maps: dict[tuple[str, str], tuple[dict, dict, list]] = {}
    by_key = {(c.id, c.variant): c for c in cases}
    services_order = list(contenders)
    for contender in services_order:
        for site_id in dict.fromkeys(c.id for c in cases):
            site_cases = [c for c in cases if c.id == site_id and not c.unscored]
            samples = [(c.expected, r.data, c.original_url, container_len[(c.id, c.variant)])
                       for c in site_cases for r in result_map.get((contender, c.id, c.variant), []) if not r.error]
            if site_cases and samples:
                column_maps[(contender, site_id)] = column_map(samples, site_cases[0].columns, site_cases[0].kind,
                                                               pick_columns=contender == "minexa-only")
    tagged: dict[int, list] = {}
    normal: dict[int, list] = {}  # Minexa: per returned row, the values of the home columns (report.column_map)
    homes = {key: {k: d["home_columns"] for k, d in cmap[1].items() if d.get("home_columns")}
             for key, cmap in column_maps.items()}
    wanted_keys: dict[tuple[str, str], frozenset[str]] = {}  # expected value keys per page (tag_values keeps only these)
    for (contender, case_id, variant), runs_list in result_map.items():
        mapping = column_maps.get((contender, case_id))
        for r in runs_list:
            if r.error or mapping is None:
                continue
            if contender == "minexa-only":  # text_with_tags is Minexa's own output format
                case = by_key[(case_id, variant)]
                if (case_id, variant) not in wanted_keys:
                    rows = [] if case.unscored else [case.expected] if case.kind == "detail" else list(case.expected)
                    wanted_keys[(case_id, variant)] = expected_keys(rows, case.original_url)
                tagged[id(r)] = tagged_rows(r.data, case.original_url, wanted_keys[(case_id, variant)])
                home_cols = {c for cols in homes.get((contender, case_id), {}).values() for c in cols}
                normal[id(r)] = normal_rows(r.data, case.original_url, home_cols)
            if r.raw is None:
                r.raw = r.data  # keep what the service returned, before its columns are renamed
            r.data = apply_column_map(r.data, mapping[0])

    # minexa-only timing: the top_500 call is what is scored, but a client only asks for the columns it needs. So
    # after column matching, each run makes one more call with just the matched columns (2-3 s after the previous
    # call), and ms per URL / Time for 10k pages use that call's time. These calls come after all the groups, not
    # mixed with them, so ms_scored keeps the time of the scored call: that one ran in the same conditions as the LLMs.
    column_timing = settings.MINEXA_COLUMN_TIMING and not args.top500_timing
    if report_minexa and not column_timing:
        console.print("\nminexa-only timing: top_500 call time kept (matched-columns timing call disabled)")
    if report_minexa and column_timing:
        for site_id in dict.fromkeys(c.id for c in cases):
            cmap = column_maps.get(("minexa-only", site_id))
            if cmap is None:
                continue
            columns = requested_columns(cmap[0], cmap[3])
            site_cases = [c for c in cases if c.id == site_id]
            if not columns:
                continue
            console.print(f"\nminexa-only timing calls ({site_id}): {len(columns)} matched columns instead of top_500")
            for run in range(1, runs + 1):
                results = [r for c in site_cases for r in result_map.get(("minexa-only", c.id, c.variant), [])[run - 1:run]
                           if not r.error]
                if len(results) != len(site_cases):
                    continue
                try:
                    seconds, elapsed, error, replayed, retries = time_minexa_columns(
                        site_cases, contenders["minexa-only"], run, columns)
                except ServiceUnavailable as exc:
                    return stopped(exc)
                except MissingAnswer as exc:
                    seconds, elapsed, error, replayed, retries = 0.0, None, f"MissingAnswer: {exc}", False, 0
                if error:
                    failures.append(f"minexa-only timing call / {site_id} / run {run}: {error} (top_500 time kept)")
                    console.print(f"  run {run}: [yellow]failed, top_500 time kept: {error}[/yellow]")
                    continue
                n = len(site_cases)
                for r in results:
                    r.ms = seconds * 1000 / n
                    r.ms_clean = r.ms if r.ms_clean is not None and not retries else None
                    r.minexa_elapsed_s = elapsed / n if elapsed is not None else None
                scored = "unknown" if results[0].ms_scored is None else f"{results[0].ms_scored:,.0f}"
                console.print(f"  run {run}: {seconds * 1000 / n:,.0f} ms/URL (top_500: {scored})"
                              + (" (saved)" if replayed else ""))

    console.print(f"\nResults cover {len(cases)} test pages")

    # One page at a time: a PageIndex holds several copies of its page's text, so keeping all of them took
    # gigabytes (the OOM kills of --offline). Each is dropped once that page's runs are scored.
    score_map: dict[tuple[str, str, str], list[dict]] = {}
    summaries: dict[tuple[str, str, str], dict] = {}
    index_page: tuple[str, str] | None = None
    index: PageIndex | None = None
    for key in sorted(result_map, key=lambda k: (k[1], k[2])):
        runs_list = result_map[key]
        contender, case_id, variant = key
        case = by_key[(case_id, variant)]
        if index_page != (case_id, variant):
            index = None  # free the previous page's index before building the next
            page = pages[(case_id, variant)]
            index = PageIndex(page.html, case.original_url) if page.html else None
            index_page = (case_id, variant)
        tag_map = (column_maps.get((contender, case_id)) or ({}, {}, [], {}))[3]
        scores = [score_run(case, r.data, bool(r.error), index, tagged.get(id(r)), tag_map,
                            normal.get(id(r)), homes.get((contender, case_id)))
                  for r in runs_list]
        score_map[key] = scores
        summaries[key] = summarize(case, runs_list, scores, SCENARIO_TIMES[_scenario_of(contender)]["setup_min"])
    index = None
    score_map = {key: score_map[key] for key in result_map}  # back in run order
    summaries = {key: summaries[key] for key in result_map}

    print_results(summaries, services_order, cases)
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    replay_note = {"live": "All answers called live (saved for --replay).",
                   "replay": f"Replay: {ANSWERS.hits} saved answer(s) reused, {ANSWERS.saved} new call(s) saved.",
                   "offline": f"Offline: {ANSWERS.hits} saved answer(s) reused, no API calls."}[mode]
    repaired = {}  # contender -> (answers whose rows were read from a JSON string, all answers)
    for (contender, _, _), results in result_map.items():
        fixed, total = repaired.get(contender, (0, 0))
        repaired[contender] = (fixed + sum(1 for r in results if r.repaired_chunks), total + len(results))
    repaired = {c: v for c, v in repaired.items() if v[0]}
    if repaired:
        replay_note += (" Rows returned as a JSON string instead of a list (non-strict tool call) were read from that "
                        "string: " + "; ".join(f"{c}: {fixed} of {total} answers"
                                               for c, (fixed, total) in sorted(repaired.items())) + ".")
    results_path = RESULTS_DIR / f"results_{stamp}.md"
    results_path.write_text(render_results(summaries, services_order, cases, runs, failures, depth_log, column_maps,
                                           replay_note, score_map), encoding="utf-8")
    comparison_path = RESULTS_DIR / f"comparison_{stamp}.md"
    write_comparison(comparison_path, result_map, cases, score_map)  # streamed: the report is huge
    json_path = RESULTS_DIR / f"results_{stamp}.json"
    write_results_json(json_path, runs, mode, summaries, result_map, column_maps)
    # The small file to commit: all that check_scores.py reads, without the answers.
    summary_path = RESULTS_DIR / f"summary_{stamp}.json"
    summary_path.write_text(json.dumps(
        {"runs": runs, "mode": mode,
         "summaries": [{"service": k[0], "site": k[1], "variant": k[2], **v} for k, v in summaries.items()]},
        indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    console.print(f"\n{replay_note}")
    console.print(f"results:    {results_path}\ncomparison: {comparison_path}\njson:       {json_path}\n"
                  f"summary:    {summary_path}")
    console.print(f"answers:    {ANSWERS.root}  (rerun without API calls: python benchmark.py --replay)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
