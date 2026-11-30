# Minexa

Minexa extracts structured data from web pages:

1. **Train** a scraper using example pages from a site.
2. **Choose the columns** you need. Minexa returns named columns, and several can have the same data, so review them
   first. Some fields may need more than one column.
3. **Extract** data from other pages with the same structure. Some values may need an extra step, called parsing.

## Benchmark

We compared Minexa with three low-cost LLMs that read every page. The benchmark covers accuracy, speed, cost, and
whether the output is the same on every run. It also shows **where Minexa is stronger and where LLMs are stronger**.

- **[Read the report](benchmark/reports/2026-11-30/minexa_benchmark_report_20261130.md):** results, method and limits.
- **[See the code](benchmark/README.md):** check the main results, or run the benchmark on your own sites.

Minexa designed and ran this benchmark. It is not an independent study. It doesn't test scrapers written by an LLM or
other scraping tools.
