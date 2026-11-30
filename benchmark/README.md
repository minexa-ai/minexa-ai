# Minexa web extraction benchmark

This benchmark compares **Minexa** with LLMs from **OpenAI**, **Anthropic** and **Google** that read every page. It
measures how accurately they extract data from web pages, how fast they are, what they cost, and whether they return
the same output on every run. It doesn't test scrapers written by an LLM or other scraping tools.

**Minexa designed and ran this benchmark. It is not an independent study.**

- **[Read the report](reports/2026-11-30/minexa_benchmark_report_20261130.md):** results, method and limits.
- **[Check the main results](#check-the-main-results):** one command, with no API keys or extra packages.
- **[Run it on your own sites](reports/2026-11-30/minexa_benchmark_report_20261130.md#appendix-run-the-benchmark-on-your-own-sites):**
  the full guide, step by step.

## What is included

**The code, report and summary are included.** The report's data is not: `sites.json`, the expected data (`expected/`),
the page copies and the saved answers. You can check the report's main results, but not how each value was scored.
To run the benchmark, you need your own sites, scrapers, expected data and API keys.

## Check the main results

You need Python 3.12 or later. From this folder, run:

```bash
cd reports/2026-11-30
python3 check_report.py
```

Section 10 of the report explains what this can and can't check.

## Files

| File | What it does |
|---|---|
| `benchmark.py` | Runs the benchmark and saves the results |
| `services.py` | Calls Minexa and the LLMs, saves their answers, and has the prompts, HTML stripping, page splitting and LLM cost calculation |
| `report.py` | Matches columns, scores the answers and creates the results files |
| `settings.py` | Settings, models and prices. Exported values and `.env` can change many of the settings, but not the prices |
| `build_sites.py` | Saves page copies (and repairs their HTML), finds containers, and builds and checks Minexa scrapers |
| `generate_expected.py` | Uses an LLM to create the expected data |
| `check_scores.py` | Checks your sites, expected data and results. It doesn't call Minexa or an LLM. Its options are at the top of the file |
| `sites.py` | Loads the validated sites from `sites.json` |
| `benchmark.env` | The settings used for the report, without API keys |
| `packages.txt` | The package versions used for the report |
| `tests/` | Tests that make no API calls |
| `reports/2026-11-30/` | The report, its summary and `check_report.py` |

You create these files and folders yourself, and Git ignores them: `.env`, `sites.json`, `expected/`, `answers/` (or
`answers_*/`) and `results/`.

## Setup

You need Python 3.12 or later. These commands are for Bash on Linux or macOS. Run them from this folder:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
test -e sites.json || echo '{}' > sites.json
test -e .env || cp .env.example .env
python -m unittest discover tests
```

Without your own sites and expected data, the tests must end with `OK (skipped=1)`.

Add your API keys to `.env`, and **never commit or share this file**:

```text
MINEXA_API_KEY=...
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
GEMINI_API_KEY=...
```

You only need keys for the services listed in `ENABLED_PROVIDERS`. To save page copies, you also need your own S3
storage. **Those copies are public,** so only use pages you are allowed to copy and share. The
[full guide](reports/2026-11-30/minexa_benchmark_report_20261130.md#appendix-run-the-benchmark-on-your-own-sites)
explains how to set it up.

**In every new terminal,** load the environment and the settings used for the report:

```bash
. .venv/bin/activate
set -a; . ./benchmark.env; set +a
```

## Run the benchmark

**Follow the [full guide](reports/2026-11-30/minexa_benchmark_report_20261130.md#appendix-run-the-benchmark-on-your-own-sites)
the first time.** It includes the checks, a small paid trial and what to share. Once your sites and expected data are
ready, run:

```bash
python benchmark.py --replay --answers answers_own --runs 5 \
  --models gpt-6-luna,claude-haiku-5-5,gemini-3.1-flash-lite \
  --services minexa-only,llm-only-full-html-target-container,llm-only-stripped-html
```

⚠️ **This makes paid API calls.** The report's run, with 30 sites, took about 9 hours. Start with a folder that doesn't
exist yet (`answers_own` in this example).

| Option | What it does |
|---|---|
| `--replay` | Reuses finished groups, including their times and failures, and runs the others from the start. **It makes paid calls for anything that isn't finished.** If a saved answer is missing, its whole group runs again. Changing the pages, prompts or some settings can also lead to new calls |
| `--offline` | Uses only saved answers, with **no API calls**. A missing answer counts as a failure |
| Neither option | **Makes every call again and replaces the saved answers for those runs** |

A group is one service, one site and one run. If the run stops, fix the problem, then use the same command and settings
again. Finished groups are kept. The interrupted group starts again, so some calls may be paid for twice.

**Calculate the results again without API calls:** use the same command, but replace `--replay` with `--offline`. Use
the same data, settings, models, services, number of runs and answers folder.

Other options include `--sites` (only some sites) and `--tiers` (groups of models). To see them all, run
`python benchmark.py --help`.

### How time is measured

- **Groups run one at a time,** in an order that is mixed but always the same. Up to `PARALLEL_RUNS` pages run at once
  (4 for the report). LLMs can also run up to `CHUNK_WORKERS` chunks of each page at once (also 4).
- **LLM time** is the real time from the start to the end of the group, divided by its number of pages. It includes
  downloading and preparing the pages, saving the answers and download records to disk, failures, retries and waits.
  Minexa's time doesn't include saving its answers.
- **Minexa's main time (`ms per URL`)** comes from extra calls for only the matched columns. They run after all the
  groups, and the data they return isn't saved or checked, so **say both when you compare speeds**. If one of these calls fails, or any Minexa page in that site and run
  failed, the `top_500` time is used instead.
- **`ms per URL (scored calls)`** is the time of the calls whose answers are scored. For Minexa, these are the `top_500`
  calls, which run in the same mixed order as the LLM calls.
- **Every service uses the same retry rule** (`RETRY_WAITS`). If a call is refused on every try, or there is a problem
  with the key, billing or model, the run stops without scoring. Other API errors count as failures.
- **Test pages without expected data** are left out before any call.

### Results

| File | What it has |
|---|---|
| `results/results_<date>_<time>.md` | Main tables, errors and column matching |
| `results/comparison_<date>_<time>.md` | The expected and returned value of every field. It can be very large |
| `results/results_<date>_<time>.json` | Detailed results for other programs. It can be very large |
| `results/summary_<date>_<time>.json` | Score totals, times and costs for each page. This is all `check_scores.py` needs to check a run |

To check your own run:

```bash
python check_scores.py --own "$(ls -t results/summary_*.json | head -1)"
```

## Adding a site

The [full guide](reports/2026-11-30/minexa_benchmark_report_20261130.md#appendix-run-the-benchmark-on-your-own-sites)
has more details, and a prompt you can give an AI assistant to help you add sites.

1. **Add the site to `sites.json`.** Use 4 training pages for a detail site or 1 for a list site, plus 5 test pages.
   Put each page's real address in `original_url`, and set its `url` to `""`. Give each test page `"type": "similar"`.
   Set `container_xpath`, `container_selector` and `minexa_scraper_id` to `null`. Use only public pages that load with
   a plain HTTP request, and that robots.txt allows.
2. **Save the pages and find the container:**

   ```bash
   python build_sites.py snapshot my_site
   python build_sites.py container my_site
   python check_scores.py --check-sites
   ```

   Check the container yourself. The script can't tell whether it is the right part of the page.
3. **Build and check the scraper:**

   ```bash
   python build_sites.py scraper my_site
   python build_sites.py validate my_site
   python build_sites.py status
   ```

   Building a scraper costs 100 Minexa credits, and validation uses more. The benchmark only runs sites that pass
   validation. **Validation doesn't check whether the values are correct.**
4. **Create the expected data:**

   ```bash
   MAX_CHUNK_TOKENS=300000 MAX_OUTPUT_TOKENS=64000 TIMEOUT_S=1800 python generate_expected.py \
     --model gpt-6.1-sol --keys-model gpt-6.1-sol --sites my_site
   python check_scores.py --check-expected
   ```

   ⚠️ **This makes paid API calls.** If a list page has too many rows for one answer, use `MAX_CHUNK_TOKENS=80000`.
   `--check-expected` doesn't check whether the values are correct, so **compare every value with its page before you
   run the benchmark**, and correct any mistakes.

**About the expected data:**
- **Fields:** an LLM chooses them from the training pages, then removes fields that aren't useful data. Every service is
  scored only on these fields (`trained_keys`). Fields that are added from the test pages are not scored.
- **Existing files are skipped.** ⚠️ **`--force` replaces a site's whole file, including your corrections.** Always use
  it with `--sites`, and make a copy of the file first.
- **If you change the expected data, score every service again.** If the requested fields change, the LLM prompts
  change too, so the LLM calls must be made again. Column choices can also change, so Minexa's timing calls may be
  needed again.

**Don't choose or replace sites, pages or containers based on benchmark scores or extracted values.** Publish any sites
you left out, and explain why.

### Assumptions when choosing a site and its pages

- **Each row must be one element.** Each direct child of a list's container must hold one full record. *Example: if a
  list puts a paper's ID in one element and its title in the next, Minexa returns two rows.*
- **Values that can differ must differ on the page.** *Example: if every product has the same badge, the badge carries
  no information, so choose pages where it changes.*
- **Choose the container's `xpath` carefully.** It decides what Minexa learns from. Don't use `look_for` to choose
  fields: treat it as deprecated. `build_sites.py` still sends it, with all the container's text from the first training
  page. Minexa says this doesn't change the results of these tests. This was not tested separately.
- **The training pages must have every kind of value you want to extract.** *Example: if some test pages have sizes,
  colours, badges or paid shipping, the training pages need them too.*
- **Each kind of value must appear at least twice in the training data:** in at least 2 rows for a list site, or on at
  least 2 training pages for a detail site. *Example: if paid shipping appears in only 1 row, Minexa may return it only
  in a `text_with_tags` block.*
- **Some values need parsing.** When Minexa can't find a selector that is stable enough, it returns the value in a
  `text_with_tags` block (page text with its tags). You then need a rule to get the value, such as "take the text after
  Shipping". Test your rule on pages you didn't use to write it.
- **Users need to choose the right columns.** Minexa can return several columns for the same data, and the right one can
  change between rows or pages. Some fields may need more than one column.
- **Test pages must have the same structure as the training pages,** but different items. Where possible, the test
  pages of a list site should have different numbers of rows.
- **Detail sites need at least 4 scored test pages** for column matching.

## Models

The report used `gpt-6-luna`, `claude-haiku-5-5` and `gemini-3.1-flash-lite`. To choose other models, use `--models`.
Each model needs a price in `PRICES` (`settings.py`). **Check that it is still correct before you use it.** With other
models, your results can't be compared directly with the report's.

If you don't use `--models`, the benchmark uses the model groups in `MODEL_TIERS` (`settings.py`), or the models in
`OPENAI_MODELS`, `ANTHROPIC_MODELS` and `GEMINI_MODELS`. **Some of them cost much more,** so check which models will run
before you start.
