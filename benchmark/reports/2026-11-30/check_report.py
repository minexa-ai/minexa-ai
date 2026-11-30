"""Recalculate the report's main results from the summary file, and compare them with the report.

    python3 check_report.py

Needs Python 3.12+ and these files in the same folder: minexa_benchmark_report_20261130.md and
summary_20261130_095502.json.
No extra packages, API keys or network. It can't check how each extracted value was scored: the answers, expected data
and page copies are not published. Exit code: 0 = everything compared matches the report, 1 = something does not.
"""
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path
from statistics import fmean

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "minexa_benchmark_report_20261130.md"
SUMMARY = ROOT / "summary_20261130_095502.json"
LLMS = ("TC luna", "TC haiku", "TC gemini", "SH luna", "SH haiku", "SH gemini")
SETUPS = ("Minexa", *LLMS)
SERVICES = {"llm-only-full-html-target-container": "TC", "llm-only-stripped-html": "SH"}
MODELS = {"gpt-6-luna": "luna", "claude-haiku-5-5": "haiku", "gemini-3.1-flash-lite": "gemini"}
PAGES = {"detail": 75, "list": 72}
RUNS = 5
ROUNDING = 0.051  # the report's figures are rounded to 0.1
TIE = 0.05        # a smaller difference, in points, is a tie

failures = 0


def check(label: str, passed: bool, detail: str) -> None:
    global failures
    failures += not passed
    print(f"  {'OK  ' if passed else 'FAIL'}  {label}: {detail}")


def number(text: str) -> float:
    return float(re.sub(r"[*,%+]", "", text).replace("−", "-"))


def section(text: str, start: str) -> str:
    begin = text.index(f"\n{start}") + 1
    end = re.search(r"\n#{2,3} ", text[begin + 4:])
    return text[begin: begin + 4 + end.start()] if end else text[begin:]


def table_rows(text: str) -> list[list[str]]:
    return [[c.strip() for c in line.strip().strip("|").split("|")] for line in text.splitlines()
            if line.startswith("|") and not line.startswith("|---")]


def published_totals(text: str) -> dict:
    """{(view, setup): (ready to use, potential)} from sections 5.0, 5.1 and 5.2, and the failed page runs."""
    out, failed = {}, {}
    for kind, heading in (("detail", "### 5.1"), ("list", "### 5.2")):
        for row in table_rows(section(text, heading)):
            if row[0].strip("*") in SETUPS:
                out[kind, row[0].strip("*")] = number(row[1]), number(row[3])
    for row in table_rows(section(text, "### 5.0")):
        name = row[0].strip("*")
        if name in SETUPS and len(row) > 8:  # not the smaller table of how much scores vary
            out["equal", name] = number(row[1]), number(row[3])
            out["pooled", name] = number(row[4]), number(row[5])
            out["average", name] = number(row[6]), number(row[7])
            failed[name] = int(number(row[9]))
    return out, failed


def published_categories(text: str) -> dict:
    """{(kind, fields): (category, {setup: (ready to use, potential)})} from section 5.3."""
    out, kind = {}, None
    for line in section(text, "### 5.3").splitlines():
        if line in ("**Detail**", "**List**"):
            kind = line.strip("*").lower()
        elif kind and line.startswith("|") and not line.startswith(("|---", "| Category")):
            row = table_rows(line)[0]
            scores = {"Minexa": (number(row[2]), number(row[11]))}
            scores.update({name: (number(cell),) * 2 for name, cell in zip(LLMS, row[3:9])})
            out[kind, round(number(row[1]))] = row[0], scores
    return out


def setup_name(service: str) -> str:
    kind, *model = service.split("/")
    return "Minexa" if kind == "minexa-only" else f"{SERVICES[kind]} {MODELS[model[-1]]}"


def views(sites: dict) -> dict:
    out = {}
    for name in SETUPS:
        for view, kinds in (("detail", ("detail",)), ("list", ("list",)), ("pooled", ("detail", "list"))):
            chosen = [s for (kind, _), s in sites.items() if kind in kinds]
            total = sum(s["fields"] for s in chosen)
            out[view, name] = tuple(sum(s["fields"] * s[name][i] for s in chosen) / total for i in (0, 1))
        out["equal", name] = tuple((out["detail", name][i] + out["list", name][i]) / 2 for i in (0, 1))
        out["average", name] = tuple(fmean(s[name][i] for s in sites.values()) for i in (0, 1))
    return out


def wins(sites: dict, i: int) -> tuple[int, int, int]:
    diffs = [s["Minexa"][i] - max(s[name][i] for name in LLMS) for s in sites.values()]
    won, lost = sum(d > TIE for d in diffs), sum(d < -TIE for d in diffs)
    return won, len(diffs) - won - lost, lost


def interval(sites: dict, kind: str, i: int) -> tuple[float, float, float]:
    """Minexa minus TC luna: the site average and its 95% interval (10,000 resamples of the sites of that kind)."""
    diffs = [s["Minexa"][i] - s["TC luna"][i] for (k, _), s in sites.items() if k == kind]
    rng = random.Random(1)
    means = sorted(fmean(rng.choices(diffs, k=len(diffs))) for _ in range(10_000))
    return fmean(diffs), means[250], means[9_749]


# Minexa's plans: price, credits included, price of an extra block, credits per block
PLANS = ((5, 7_500, 5, 2_500), (50, 150_000, 5, 7_500), (250, 1_000_000, 5, 10_000))
JOB_SIZES = (1_000, 5_000, 10_000, 100_000, 1_000_000, 10_000_000)
COLUMNS = ("both", "detail", "list")  # both = detail and list pages count equally, for every number

# Cost estimates only: these models were NOT run. (tested model whose token counts are used, model, input price,
# output price), in $ per 1M tokens: standard prices on the providers' pages on 30 November 2026.
NOT_TESTED = (
    ("luna", "gpt-5.6-luna", 0.2, 1.2), ("luna", "gpt-5.4-nano", 0.2, 1.25), ("luna", "gpt-5-mini", 0.25, 2),
    ("luna", "gpt-5.4-mini", 0.75, 4.5), ("luna", "gpt-5.1", 1.25, 10), ("luna", "gpt-6.1-sol", 2, 10),
    ("luna", "gpt-5.6-terra", 2, 12), ("luna", "gpt-5.4", 2.5, 15), ("luna", "gpt-5.5", 5, 30),
    ("luna", "gpt-5.5-pro", 30, 180),
    ("haiku", "claude-sonnet-5-5", 2, 10), ("haiku", "claude-opus-5-5", 4, 20), ("haiku", "claude-opus-4-8", 5, 25),
    ("haiku", "claude-fable-5-2", 8, 40), ("haiku", "claude-fable-5-1", 10, 50),
    ("gemini", "gemini-2.5-flash-lite", 0.1, 0.4), ("gemini", "gemini-3.5-flash-lite", 0.3, 2.5),
    ("gemini", "gemini-3-flash-preview", 0.5, 3), ("gemini", "gemini-3.8-flash", 0.75, 3.75),
    ("gemini", "gemini-3.1-pro-preview", 2, 12))
# The project's "mid" and "top" models (MODEL_TIERS in settings.py): the ones used for the ranges
LARGER = ("gpt-6.1-sol", "claude-sonnet-5-5", "claude-opus-5-5", "gemini-3.8-flash", "gemini-3.1-pro-preview")
TESTED = (("luna", "gpt-6-luna", 0.1, 0.5), ("haiku", "claude-haiku-5-5", 0.1, 0.5),
          ("gemini", "gemini-3.1-flash-lite", 0.25, 1.5))
# Estimated input tokens per page with the full HTML (the page copies needed to calculate them are not published)
FULL_HTML_INPUT = {("luna", "detail"): 47_125, ("luna", "list"): 189_642, ("haiku", "detail"): 72_198,
                   ("haiku", "list"): 277_015, ("gemini", "detail"): 58_121, ("gemini", "list"): 233_639}


def minexa_cost(pages: int) -> int:
    """The cheapest plan for 1 credit per page, plus 100 credits for one new scraper."""
    return min(price + extra * max(0, -(-(pages + 100 - credits) // block)) for price, credits, extra, block in PLANS)


def page_metrics(pages: list[dict]) -> dict:
    """The metrics of one setup on one kind of page."""
    def total(key: str) -> float:
        return sum(p[key] or 0 for p in pages)

    def mean(key: str) -> float:
        return fmean([p[key] for p in pages if p[key] is not None] or [0])
    return {"ready": total("ne_strict") / total("ne_fields"), "same": 1 - total("unstable") / total("slots"),
            "wrong_field": total("misattributed") / total("expected_fields"),
            "unusable": (total("missing") + total("tagged")) / total("expected_fields"),
            "not_exact": total("hall_hit_runs") / total("hall_runs"), "rows": total("rows_matched") / total("rows_expected"),
            "ms": mean("ms"), "top_500": mean("ms_scored"), "cost": mean("cost_nocache"),
            "tokens_in": mean("tokens_in"), "tokens_out": mean("tokens_out")}


def estimated_cost(groups: dict, model: tuple, style: str, kind: str) -> float:
    """Estimated $ per page: token counts x prices. style: TC, SH, or HTML (the full page, with SH output tokens)."""
    family, _, input_price, output_price = model
    if kind == "both":
        return fmean(estimated_cost(groups, model, style, k) for k in ("detail", "list"))
    tokens = page_metrics(groups[f"{'SH' if style == 'HTML' else style} {family}", kind])
    tokens_in = FULL_HTML_INPUT[family, kind] if style == "HTML" else tokens["tokens_in"]
    return (tokens_in * input_price + tokens["tokens_out"] * output_price) / 1_000_000


def job_ratios(page_cost: float) -> list[float]:
    """How many times as much as Minexa, for each job size."""
    return [page_cost * n / minexa_cost(n) for n in JOB_SIZES]


def times(value: float) -> str:
    return f"{value:,.0f}×" if value >= 100 else f"{value:.1f}×"


def estimate_rows(groups: dict) -> tuple[list[str], list[str], list[str]]:
    """The rows of the report's estimates: models not tested, full HTML, and the two rows in "Where Minexa wins"."""
    def end(page_cost: float) -> str:
        ratios = job_ratios(page_cost)
        return (f"${page_cost * 1_000_000:,.0f} | {times(ratios[JOB_SIZES.index(1_000_000)])} | "
                f"{times(fmean(ratios))} ({times(min(ratios))}–{times(max(ratios))}) |")

    models, full_html = [], []
    for model in NOT_TESTED:
        name = f"**{model[1]}**" if model[1] in LARGER else model[1]
        cells = " | ".join(f"${1000 * estimated_cost(groups, model, style, kind):,.2f}"
                           for kind in ("detail", "list") for style in ("TC", "SH"))
        models.append(f"| {name} | ${model[2]:g} / ${model[3]:g} | {cells} | "
                      + end(estimated_cost(groups, model, "TC", "both")))
    larger = [m for m in NOT_TESTED if m[1] in LARGER]
    for model in (*TESTED, *larger):
        note = "full HTML not tested" if model in TESTED else "model and full HTML not tested"
        cells = " | ".join(f"${1000 * estimated_cost(groups, model, 'HTML', kind):,.2f}" for kind in ("detail", "list"))
        full_html.append(f"| {model[1]} ({note}) | {cells} | " + end(estimated_cost(groups, model, "HTML", "both")))

    def summary(title: str, chosen, style: str) -> str:
        cells = []
        for kind in COLUMNS:
            ratios = [job_ratios(estimated_cost(groups, model, style, kind)) for model in chosen]
            averages = [fmean(r) for r in ratios]
            cells.append(f"Estimated **{times(min(averages))}–{times(max(averages))}** as much "
                         f"(range {times(min(map(min, ratios)))}–{times(max(map(max, ratios)))})")
        return f"| **{title}** | " + " | ".join(cells) + " |"
    return models, full_html, [
        summary("Estimate, not tested: average cost difference for 5 larger models with TC (6 job sizes)", larger, "TC"),
        summary("Estimate, not tested: average cost difference for full HTML with the 3 tested models (6 job sizes)",
                TESTED, "HTML")]


def comparison_rows(groups: dict) -> tuple[list[str], list[str]]:
    """The rows of "Where Minexa wins" and "Where LLMs win" in the report, calculated from the page summaries."""
    values = {key: page_metrics(pages) for key, pages in groups.items()}
    for name in SETUPS:
        values[name, "both"] = {k: (values[name, "detail"][k] + values[name, "list"][k]) / 2
                                for k in values[name, "detail"]}
    no_haiku = tuple(n for n in LLMS if "haiku" not in n)

    def get(names, kind: str, key: str) -> float:
        return fmean(values[n, kind][key] for n in names)

    def pct(value: float) -> str:
        return f"{100 * value:.1f}%"

    def row(title: str, cell) -> str:
        return f"| **{title}** | " + " | ".join(cell(kind) for kind in COLUMNS) + " |"

    def speed(names, key: str):
        def cell(kind: str) -> str:
            ours, theirs = get(["Minexa"], kind, key), get(names, kind, key)
            return f"**{theirs / ours:.1f}× faster** ({ours / 1000:.2f} s vs {theirs / 1000:.2f} s)"
        return cell

    def average_cost(names, subject: str):
        def cell(kind: str) -> str:
            ratios = [get(names, kind, "cost") * n / minexa_cost(n) for n in JOB_SIZES]
            return f"{subject} **{fmean(ratios):.1f}×** as much (range {min(ratios):.1f}–{max(ratios):.1f}×)"
        return cell

    def cost(pages: int):
        def cell(kind: str) -> str:
            ours, theirs = minexa_cost(pages), get(LLMS, kind, "cost") * pages
            return f"LLMs cost **{theirs / ours:.1f}×** as much (${ours:,} vs ${theirs:,.0f})"
        return cell

    def points(key: str):
        def cell(kind: str) -> str:
            ours = get(["Minexa"], kind, key)
            return (f"**{100 * (ours - get(LLMS, kind, key)):+.1f} points** "
                    f"(without haiku: {100 * (ours - get(no_haiku, kind, key)):+.1f})")
        return cell

    def wrong_field(kind: str) -> str:
        ours = get(["Minexa"], kind, "wrong_field")
        return (f"LLMs: **{get(LLMS, kind, 'wrong_field') / ours:.1f}×** as many "
                f"(without haiku: {get(no_haiku, kind, 'wrong_field') / ours:.1f}×)")

    def not_exact(kind: str) -> str:
        return (f"**{pct(get(['Minexa'], kind, 'not_exact'))}** vs {pct(get(LLMS, kind, 'not_exact'))} "
                f"(without haiku: {pct(get(no_haiku, kind, 'not_exact'))})")

    def ready(kind: str, theirs: float) -> str:
        ours = get(["Minexa"], kind, "ready")
        return f"**{100 * (theirs - ours):+.1f} points** ({pct(theirs)} vs {pct(ours)})"

    def unusable(kind: str) -> str:
        ours, theirs = get(["Minexa"], kind, "unusable"), get(no_haiku, kind, "unusable")
        return f"Minexa: **{ours / theirs:.1f}×** as many ({pct(ours)} vs {pct(theirs)})"

    luna = ["TC luna"]
    wins_ = [
        row("Speed (only the needed columns)", speed(LLMS, "ms")),
        row("Speed compared with TC luna (only the needed columns)", speed(luna, "ms")),
        row("Speed (`top_500`)", speed(LLMS, "top_500")),
        row("Average cost difference (6 job sizes)", average_cost(LLMS, "LLMs cost")),
        row("Average cost difference compared with TC luna (6 job sizes)", average_cost(luna, "TC luna costs")),
        row("Cost, 10k pages a month", cost(10_000)), row("Cost, 100k pages a month", cost(100_000)),
        row("Cost, 1M pages a month", cost(1_000_000)),
        row("Same output on every successful run", points("same")),
        row("List rows found", lambda kind: points("rows")(kind) if kind == "list" else "—"),
        row("Values in the wrong field", wrong_field),
        row("Page runs with a value not exactly as on the page", not_exact)]
    losses = [
        row("Ready-to-use data: best LLM setup",
            lambda kind: ready(kind, max(values[n, kind]["ready"] for n in LLMS))),
        row("Ready-to-use data: TC luna", lambda kind: ready(kind, get(luna, kind, "ready"))),
        row("Ready-to-use data: average without haiku", lambda kind: ready(kind, get(no_haiku, kind, "ready"))),
        row("Missing or needs parsing (average without haiku)", unusable)]
    return wins_, losses


def same(got: tuple, want: tuple) -> bool:
    return all(abs(a - b) <= ROUNDING for a, b in zip(got, want))


def main() -> int:
    text = REPORT.read_text(encoding="utf-8")
    pages = json.loads(SUMMARY.read_text(encoding="utf-8"))["summaries"]
    want, want_failed = published_totals(text)
    categories = published_categories(text)

    print("1. Setups, pages, runs and failed page runs")
    groups, totals = defaultdict(list), defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))
    for page in pages:
        name = setup_name(page["service"])
        groups[name, page["kind"]].append(page)
        for i, key in enumerate(("ne_fields", "ne_strict", "ne_correct")):
            totals[page["kind"], page["site"]][name][i] += page[key]
    for name in SETUPS:
        counts = {kind: len({(p["site"], p["variant"]) for p in groups[name, kind]}) for kind in PAGES}
        both = groups[name, "detail"] + groups[name, "list"]
        failed = sum(p["failed"] for p in both)
        check(name, counts == PAGES and len(both) == sum(PAGES.values()) and all(p["runs"] == RUNS for p in both)
              and failed == want_failed.get(name),
              f"{counts['detail']} detail and {counts['list']} list pages, {failed} failed page runs "
              f"(report: {want_failed.get(name)})")

    sites = {key: {"fields": t["Minexa"][0], **{n: (100 * v[1] / v[0], 100 * v[2] / v[0]) for n, v in t.items()}}
             for key, t in totals.items()}
    print("\n2. Ready-to-use / potential accuracy in % (potential assumes that parsing works perfectly: not tested)")
    for (view, name), got in views(sites).items():
        target = want.get((view, name))
        check(f"{view}, {name}", target is not None and same(got, target),
              f"computed {got[0]:.2f} / {got[1]:.2f}, report {target}")

    print("\n3. Each category (section 5.3)")
    check("number of categories", len(sites) == len(categories) == 30, f"{len(sites)}, report {len(categories)}")
    for (kind, site), s in sorted(sites.items()):
        category, scores = categories.get((kind, round(s["fields"])), ("not in the report", {}))
        wrong = [n for n in SETUPS if n not in scores or not same(s[n], scores[n])]
        check(f"{category} ({site})", not wrong, "all 7 setups match" if not wrong else f"different: {wrong}")

    print("\n4. Minexa's wins, ties and losses against the best LLM setup on each site")
    for label, i, pattern in (
            ("ready to use", 0, r"ready-to-use score wins on (\d+) of 30 sites, ties on (\d+) and loses on (\d+)"),
            ("potential", 1, r"it would win (\d+), tie (\d+) and lose (\d+)\.")):
        target = tuple(int(n) for n in re.search(pattern, text).groups())
        check(label, wins(sites, i) == target, f"computed {wins(sites, i)}, report {target}")

    print("\n5. The tables in \"Minexa compared with the LLM setups\"")
    for group in comparison_rows(groups):
        for line in group:
            check(line.split("**")[1], line in text.splitlines(), line.split(" | ", 1)[1].rstrip(" |"))
    print("\n   Cost estimates (NOT tested): models not tested, full HTML, and their rows in \"Where Minexa wins\"")
    for group in estimate_rows(groups):
        for line in group:
            name, cells = line.strip("| ").split(" | ", 1)
            check(name.strip("*"), line in text.splitlines(), cells)

    print("\n6. Minexa minus TC luna, site average in points (95% interval): compare with section 5.0")
    for kind in PAGES:
        for label, i in (("ready to use", 0), ("potential", 1)):
            print("  {:6} {:12} {:+.1f} ({:+.1f} to {:+.1f})".format(kind, label, *interval(sites, kind, i)))

    print("\n7. Average seconds per page and LLM cost per 1k pages: compare with sections 6 and 7")
    for (name, kind), group in groups.items():
        line = f"  {name:10} {kind:6} {fmean(p['ms'] for p in group) / 1000:6.2f} s"
        if name == "Minexa":
            line += f"   (top_500: {fmean(p['ms_scored'] for p in group) / 1000:.2f} s)"
        else:
            costs = [p["cost_nocache"] for p in group if p["cost_nocache"] is not None]
            line += f"   ${1000 * fmean(costs):.2f}"
        print(line)

    print("\nEverything compared matches the report." if not failures else f"\n{failures} check(s) FAILED.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
