"""Scoring tests, no API calls: python -m unittest discover tests"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import benchmark  # noqa: E402
from report import score_run  # noqa: E402


def make_case(expected: dict) -> SimpleNamespace:
    return SimpleNamespace(kind="detail", unscored=False, expected=expected, columns=tuple(expected),
                           original_url="https://example.com/p")


def has_site_data() -> bool:
    """True when there is at least one enabled, validated site, and all of them have expected data."""
    enabled = [name for name, site in benchmark.sites.SITES.items() if site.get("enabled", True)]
    return bool(enabled) and all((benchmark.settings.EXPECTED_DIR / f"{name}.json").exists() for name in enabled)


class RequestedFieldsOnly(unittest.TestCase):
    @unittest.skipUnless(has_site_data(), "needs your own validated sites and their expected data")
    def test_every_site_scores_exactly_the_fields_llms_are_asked_for(self):
        cases = benchmark.load_cases(benchmark.parse_args([]))
        self.assertTrue(cases)
        for case in cases:
            with self.subTest(site=case.id, page=case.variant):
                self.assertEqual(set(case.columns), set(case.llm_keys))
                self.assertEqual(len(case.columns), len(case.shapes))


class PagesWithoutExpectedRecords(unittest.TestCase):
    def test_only_pages_with_expected_records_count(self):
        page = lambda expected, unscored=False: SimpleNamespace(expected=expected, unscored=unscored)
        self.assertTrue(benchmark.has_expected(page([{"title": "Blue chair"}])))
        self.assertTrue(benchmark.has_expected(page({"title": "Blue chair"})))
        self.assertFalse(benchmark.has_expected(page([])))
        self.assertFalse(benchmark.has_expected(page(None, unscored=True)))


class ScoreCounts(unittest.TestCase):
    def test_empty_and_non_empty_fields_are_counted_apart(self):
        case = make_case({"title": "Blue chair", "price": "20", "note": "", "badge": ""})
        s = score_run(case, {"title": "Blue chair", "price": "25", "note": "", "badge": "New"}, False, None)
        self.assertEqual((s["ne_fields"], s["ne_correct"], s["ne_strict"]), (2, 1, 1))
        self.assertEqual((s["empty_fields"], s["empty_filled"]), (2, 1))
        self.assertEqual((s["expected_fields"], s["correct"]), (4, 2))

    def test_text_with_tags_counts_only_with_custom_parsing(self):
        case = make_case({"title": "Blue chair"})
        s = score_run(case, {"title": ""}, False, None, [{"block": frozenset({"blue chair"})}], {"title": "block"})
        self.assertEqual((s["ne_fields"], s["ne_correct"], s["ne_strict"], s["tagged"]), (1, 1, 0, 1))

    def test_errored_run_is_wrong_on_non_empty_fields(self):
        s = score_run(make_case({"title": "Blue chair"}), None, True, None)
        self.assertEqual((s["ne_fields"], s["ne_correct"], s["missing"]), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
