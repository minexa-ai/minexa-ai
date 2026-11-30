"""Check the report's scores, or the sites and scores of a new run. Never calls Minexa or an LLM.

The report's 30 sites:
    python check_scores.py                               check the field counts and the published totals
    python check_scores.py results/results_<stamp>.json  compute the main scores of a run, next to the published ones
Your own sites:
    python check_scores.py --check-sites                 check URLs, snapshots and containers (before the scrapers)
    python check_scores.py --check-expected              check the expected data (before the benchmark)
    python check_scores.py --own results/results_<stamp>.json   compute the main scores of your run

--check-sites and --check-expected read sites.json (and EXPECTED_DIR). They only check the structure: they can't tell
whether a site is a good choice or the expected values are right. --own doesn't compare with the report, because
other sites give other scores. Exit code of these three: 0 = all checks pass / the run is complete, 1 = not.

Without a file, it checks that (1) expected/ gives the page and field counts in the report, and (2) the totals in the
report agree with its per-category tables (5.3). This checks the arithmetic, not the answers, which are not published.
Exit code: 0 = all checks pass, 1 = at least one does not.

With a file only, it computes the ready-to-use and potential accuracy (pooled, counted equally, and site average), the
wins / ties / losses and the 95% intervals, the same way as the report. A new run can give different scores, so the
differences are shown but are not errors. Exit code: 0 = the run is complete, 1 = it does not cover the same setups,
pages and number of runs as the report.
"""
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path
from statistics import fmean

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "reports/2026-11-30/minexa_benchmark_report_20261130.md"
LLMS = ("TC luna", "TC haiku", "TC gemini", "SH luna", "SH haiku", "SH gemini")
SETUPS = ("Minexa", *LLMS)
SERVICES = {"llm-only-full-html-target-container": "TC", "llm-only-stripped-html": "SH"}
MODELS = {"gpt-6-luna": "luna", "claude-haiku-5-5": "haiku", "gemini-3.1-flash-lite": "gemini"}
PAGES = {"detail": 75, "list": 72}
RUNS = 5
TOLERANCE = 0.11  # the published figures are rounded to 0.1
TIE = 0.05        # a smaller difference, in points, is a tie


def number(text: str) -> float:
    return float(re.sub(r"[*,%+]", "", text).replace("−", "-"))


def section(text: str, start: str) -> str:
    """The text from the heading that starts with `start` to the next heading."""
    begin = text.index(f"\n{start}") + 1
    end = re.search(r"\n#{2,3} ", text[begin + 4:])
    return text[begin: begin + 4 + end.start()] if end else text[begin:]


def rows(text: str) -> list[list[str]]:
    return [[c.strip() for c in line.strip().strip("|").split("|")] for line in text.splitlines()
            if line.startswith("|") and not line.startswith("|---")]


def published(text: str) -> dict:
    """{(kind or "average", setup): (ready to use, potential)} from 5.0, 5.1 and 5.2, as percentages."""
    out = {}
    for kind, heading in (("detail", "### 5.1"), ("list", "### 5.2")):
        for row in rows(section(text, heading)):
            name = row[0].strip("*")
            if name in SETUPS:
                out[kind, name] = number(row[1]), number(row[3])
    for row in rows(section(text, "### 5.0")):
        name = row[0].strip("*")
        if name in SETUPS and len(row) > 7:  # not the smaller table of how much scores vary
            out["equal", name] = number(row[1]), number(row[3])
            out["pooled", name] = number(row[4]), number(row[5])
            out["average", name] = number(row[6]), number(row[7])
    return out


def categories(text: str) -> dict:
    """{(kind, category): {"fields": n, setup: (ready to use, potential)}} from 5.3, as percentages."""
    out, kind = {}, None
    for line in section(text, "### 5.3").splitlines():
        if line in ("**Detail**", "**List**"):
            kind = line.strip("*").lower()
        elif kind and line.startswith("|") and not line.startswith(("|---", "| Category")):
            row = rows(line)[0]
            site = {"fields": number(row[1]), "Minexa": (number(row[2]), number(row[11]))}
            for name, cell in zip(LLMS, row[3:9]):
                site[name] = (number(cell), number(cell))
            out[kind, row[0]] = site
    return out


def scores(sites: dict) -> dict:
    """The same views as published(), from per-site scores: {(kind, site): {"fields": n, setup: (ready, potential)}}."""
    out = {}
    for name in SETUPS:
        for i_kind, group in (("detail", "detail"), ("list", "list"), ("pooled", None)):
            chosen = [s for (kind, _), s in sites.items() if group in (None, kind)]
            if not chosen:
                continue
            total = sum(s["fields"] for s in chosen)
            out[i_kind, name] = tuple(sum(s["fields"] * s[name][i] for s in chosen) / total for i in (0, 1))
        if ("detail", name) in out and ("list", name) in out:
            out["equal", name] = tuple((out["detail", name][i] + out["list", name][i]) / 2 for i in (0, 1))
        out["average", name] = tuple(fmean(s[name][i] for s in sites.values()) for i in (0, 1))
    return out


def wins(sites: dict, i: int) -> tuple[int, int, int]:
    """Minexa's wins, ties and losses against the best LLM setup of each site."""
    diffs = [s["Minexa"][i] - max(s[name][i] for name in LLMS) for s in sites.values()]
    won, lost = sum(d > TIE for d in diffs), sum(d < -TIE for d in diffs)
    return won, len(diffs) - won - lost, lost


def interval(sites: dict, kind: str, i: int) -> tuple[float, float, float]:
    """Minexa minus TC luna: the site average and its 95% interval (10,000 resamples of the sites of that kind)."""
    diffs = [s["Minexa"][i] - s["TC luna"][i] for (k, _), s in sites.items() if k == kind]
    rng = random.Random(1)
    means = sorted(fmean(rng.choices(diffs, k=len(diffs))) for _ in range(10_000))
    return fmean(diffs), means[250], means[9_749]


def check_report(text: str) -> bool:
    ok = True

    def check(label: str, got, want, passed: bool) -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  {'OK  ' if passed else 'FAIL'}  {label}: computed {got}, report {want}")

    print("1. Page and field counts, from expected/ and sites.json")
    import benchmark  # needs the packages in requirements.txt, but no API key
    from report import values_of
    pages, fields, filled = defaultdict(int), defaultdict(int), defaultdict(int)
    for case in benchmark.load_cases(benchmark.parse_args([])):
        if not benchmark.has_expected(case):
            continue
        pages[case.kind] += 1
        for record in [case.expected] if case.kind == "detail" else case.expected:
            for key in case.columns:
                fields[case.kind] += 1
                filled[case.kind] += bool(values_of(record.get(key), case.original_url))
    for kind, heading in (("detail", "### 5.1"), ("list", "### 5.2")):
        title = section(text, heading).splitlines()[0]
        want = tuple(int(n.replace(",", "")) for n in
                     re.search(r"\(([\d,]+) requested fields per run, ([\d,]+) non-empty\)", title).groups())
        check(f"{kind} pages", pages[kind], PAGES[kind], pages[kind] == PAGES[kind])
        got = (fields[kind], filled[kind])
        check(f"{kind} fields per run (requested, with a value)", got, want, got == want)

    print("\n2. Published totals, from the per-category tables (5.3), in %")
    sites, want = categories(text), published(text)
    check("sites", len(sites), 30, len(sites) == 30)
    got = scores(sites)
    for key in sorted(got):
        pair = tuple(round(v, 2) for v in got[key])
        check(f"{key[0]}, {key[1]} (ready to use, potential)", pair, want[key],
              all(abs(a - b) <= TOLERANCE for a, b in zip(got[key], want[key])))
    for label, i, pattern in (
            ("ready to use", 0, r"ready-to-use score wins on (\d+) of 30 sites, ties on (\d+) and loses on (\d+)"),
            ("potential", 1, r"it would win (\d+), tie (\d+) and lose (\d+)\.")):
        want_wins = tuple(int(n) for n in re.search(pattern, text).groups())
        check(f"wins, ties, losses ({label})", wins(sites, i), want_wins, wins(sites, i) == want_wins)
    print("\nAll checks passed." if ok else "\nAt least one check FAILED.")
    return ok


def load_run(path: Path) -> tuple[dict, dict, list[str]]:
    """({(kind, site): {"fields": n, setup: (ready, potential)}}, {(setup, kind): pages}, problems) of a results file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    totals: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))  # site -> setup -> fields, ready, potential
    pages, problems, failed = defaultdict(set), [], defaultdict(int)
    for s in data["summaries"]:
        service, *model = s["service"].split("/")
        name = "Minexa" if service == "minexa-only" else \
            f"{SERVICES.get(service, '?')} {MODELS.get(model[-1], '?') if model else '?'}"
        if name not in SETUPS:
            problems.append(f"setup not in the report, ignored: {s['service']}")
            continue
        pages[name, s["kind"]].add((s["site"], s["variant"]))
        failed[name] += s["failed"]
        if s["runs"] != RUNS:
            problems.append(f"{name}: {s['runs']} run(s) on some pages, not {RUNS}")
        total = totals[s["kind"], s["site"]][name]
        for i, key in enumerate(("ne_fields", "ne_strict", "ne_correct")):
            total[i] += s[key]
    print(f"Run: {path} (mode: {data['mode']})")
    print("Failed page runs (these don't compare reliability, see section 4): "
          + (", ".join(f"{n} {failed[n]}" for n in SETUPS if failed[n]) or "none"))
    sites = {}
    for key, by_setup in totals.items():
        if all(name in by_setup and by_setup[name][0] for name in SETUPS):
            sites[key] = {"fields": by_setup["Minexa"][0],
                          **{n: (100 * t[1] / t[0], 100 * t[2] / t[0]) for n, t in by_setup.items()}}
        else:
            problems.append(f"{key[1]}: not every setup has scores, or no field has a value, so it is not in the totals")
    return sites, pages, problems


def print_problems(problems: list[str], title: str) -> None:
    if problems:
        print(f"\n{title}")
        for p in dict.fromkeys(problems):
            print(f"  - {p}")


def print_comparison(sites: dict) -> None:
    print("\nMinexa against the best LLM setup on each site (wins, ties, losses)")
    print(f"  ready to use {wins(sites, 0)}   potential {wins(sites, 1)}")
    print("\nMinexa minus TC luna, site average in points (95% interval)")
    for kind in PAGES:
        if sum(k == kind for k, _ in sites) < 2:
            print(f"  {kind:6} needs at least 2 sites")
            continue
        for label, i in (("ready to use", 0), ("potential", 1)):
            mean, low, high = interval(sites, kind, i)
            print(f"  {kind:6} {label:12} {mean:+5.1f} ({low:+.1f} to {high:+.1f})")


VIEWS = (("detail", "Detail pages"), ("list", "List pages"), ("equal", "Detail and list counted equally"),
         ("pooled", "Pooled"), ("average", "Site average"))


def check_results(text: str, path: Path) -> bool:
    sites, pages, problems = load_run(path)
    for name in SETUPS:
        for kind, count in PAGES.items():
            if len(pages[name, kind]) != count:
                problems.append(f"{name}: {len(pages[name, kind])} {kind} pages, not {count}")
    print_problems(problems, "NOT COMPLETE, so don't compare this run with the report:")
    if {kind for kind, _ in sites} != set(PAGES):
        print("\nNo scores: they need all 7 setups on at least one detail site and one list site.")
        return False
    got, want = scores(sites), published(text)
    print(f"\nReady-to-use / potential accuracy in %, over {len(sites)} site(s). "
          "Difference = this run minus the report, in points.")
    for view, label in VIEWS:
        print(f"\n{label}")
        for name in SETUPS:
            a, r = got[view, name], want[view, name]
            print(f"  {name:10} this run {a[0]:5.1f} / {a[1]:5.1f}   report {r[0]:5.1f} / {r[1]:5.1f}   "
                  f"difference {a[0] - r[0]:+5.1f} / {a[1] - r[1]:+5.1f}")
    print_comparison(sites)
    return not problems


def check_own(path: Path) -> bool:
    import benchmark
    sites, pages, problems = load_run(path)
    expected = defaultdict(set)
    for case in benchmark.load_cases(benchmark.parse_args([])):
        if benchmark.has_expected(case):
            expected[case.kind].add((case.id, case.variant))
        else:
            problems.append(f"{case.id}/{case.variant}: no expected data, so it is not scored")
    for name in SETUPS:
        for kind in PAGES:
            if pages[name, kind] != expected[kind]:
                problems.append(f"{name}: {len(pages[name, kind])} {kind} pages in the run, "
                                f"{len(expected[kind])} with expected data, or not the same pages")
    print_problems(problems, "NOT COMPLETE, so don't publish these scores as a full run:")
    kinds = {kind for kind, _ in sites}
    if not kinds:
        print("\nNo scores: no site has scores for all 7 setups.")
        return False
    got = scores(sites)
    print(f"\nReady-to-use / potential accuracy in %, over {len(sites)} site(s). Potential accuracy assumes that "
          "parsing works perfectly, which is not tested.")
    for view, label in VIEWS:
        if (view in PAGES and view not in kinds) or (view == "equal" and len(kinds) < 2):
            continue
        print(f"\n{label}")
        for name in SETUPS:
            print(f"  {name:10} {got[view, name][0]:5.1f} / {got[view, name][1]:5.1f}")
    print_comparison(sites)
    return not problems


def check_sites(with_expected: bool) -> bool:
    """Structural checks of every enabled site in sites.json. They read the saved snapshots, not the live sites."""
    import httpx
    import build_sites as b
    import settings
    failures = 0
    all_sites = {k: v for k, v in b.load_sites().items() if v.get("enabled", True)}
    print(f"{len(all_sites)} enabled site(s) in sites.json")
    with httpx.Client(follow_redirects=True, timeout=60) as client:
        for name, site in all_sites.items():
            problems = []
            kind, trained, tests = site.get("kind"), site.get("trained_urls") or [], site.get("test_urls") or []
            if kind not in PAGES:
                problems.append(f"kind must be 'detail' or 'list', not {kind!r}")
            if len(trained) != {"detail": 4, "list": 1}.get(kind) or len(tests) != 5:
                problems.append(f"{len(trained)} training and {len(tests)} test pages (needed: 4 and 5 for a detail "
                                "site, 1 and 5 for a list site)")
            urls = [e["original_url"] for e in trained + tests]
            if len(set(urls)) != len(urls):
                problems.append("the same URL is used more than once")
            if any(not e.get("url") for e in trained + tests):
                problems.append("at least one page has no snapshot: run snapshot again and read its output")
            elif not site.get("container_xpath"):
                problems.append("no container: run container")
            else:
                for i, entry in enumerate(trained + tests):
                    label = f"trained_{i + 1}" if i < len(trained) else f"test_{i - len(trained) + 1}"
                    try:
                        response = client.get(entry["url"])
                        response.raise_for_status()
                    except httpx.HTTPError as exc:
                        problems.append(f"{label}: the snapshot can't be read at its public link ({type(exc).__name__})")
                        continue
                    found = b.parse(response.text).xpath(site["container_xpath"])
                    if len(found) != 1:
                        problems.append(f"{label}: the container XPath matches {len(found)} elements, not exactly 1")
                    elif not b.text_of(found[0]).strip():
                        problems.append(f"{label}: the container has no text")
            if with_expected:
                path = settings.EXPECTED_DIR / f"{name}.json"
                if not site.get("validated"):
                    problems.append("not validated, so the benchmark doesn't run it")
                if not path.exists():
                    problems.append(f"{path} doesn't exist")
                else:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not data.get("trained_keys"):
                        problems.append("the expected data has no fields to score (trained_keys)")
                    for i, test in enumerate(tests, start=1):
                        page = (data.get("variants") or {}).get(f"test_{i}") or {}
                        if page.get("url") != test.get("url"):
                            problems.append(f"test_{i}: expected data is missing, or was made from another snapshot")
                        elif not any(row.get(k) for row in page.get("expected") or [] for k in data["trained_keys"]):
                            problems.append(f"test_{i}: expected data is empty")
                        elif page.get("container_depth") != 0:
                            problems.append(f"test_{i}: expected data was made from the wrong container "
                                            f"(depth {page.get('container_depth')}, not 0)")
            failures += bool(problems)
            print(f"  {'FAIL' if problems else 'OK  '}  {name}")
            for p in problems:
                print(f"          - {p}")
    ok = bool(all_sites) and not failures
    print("\nAll checks passed." if ok else f"\n{failures} site(s) FAILED." if all_sites else "\nNo sites to check.")
    return ok


def main() -> int:
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if args in (["--check-sites"], ["--check-expected"]):
        return 0 if check_sites(args[0] == "--check-expected") else 1
    if len(args) == 2 and args[0] == "--own":
        return 0 if check_own(Path(args[1])) else 1
    if len(args) > 1 or (args and args[0].startswith("-")):
        print(__doc__)
        return 2
    text = REPORT.read_text(encoding="utf-8")
    return 0 if (check_results(text, Path(args[0])) if args else check_report(text)) else 1


if __name__ == "__main__":
    sys.exit(main())
