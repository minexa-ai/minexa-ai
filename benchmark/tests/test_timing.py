"""Timing, replay and retry tests, no API calls: python -m unittest discover tests"""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import benchmark  # noqa: E402
import services  # noqa: E402
from report import score_run, summarize  # noqa: E402

LLM = "llm-only-stripped-html/openai/gpt-6-luna"
USAGE = {"provider": "openai", "uncached_input": 10, "cached_input": 0, "cache_write_5m": 0, "cache_write_1h": 0,
         "output": 5, "thinking": 0}


def make_case(number: int) -> services.Case:
    return services.Case(
        id="site", variant=f"test_{number}", kind="detail", url=f"https://example.com/{number}",
        original_url=f"https://example.com/{number}", is_snapshot=False, test_type="similar", columns=("title",),
        shapes=("string",), llm_keys=("title",), llm_shapes=("string",), container_xpath="/html/body",
        container_selector=None, minexa_scraper_id=1, expected={"title": "Chair"}, unscored=False)


class ApiError(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status_code = status


class StoreTest(unittest.TestCase):
    """Every test gets an empty answers folder, page downloads without a network, and a fake LLM."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = services.ANSWERS
        old = (store.mode, store.root)
        self.addCleanup(lambda: (store.configure(*old), setattr(store, "group", None), services._STOP.clear()))
        store.configure("live", Path(folder.name))
        services._STOP.clear()
        self.calls = 0
        self.request = lambda: None  # what the fake API does before it answers
        self.pages = {}

        def fake_request(*_):
            self.calls += 1
            self.request()
            return SimpleNamespace(output_text='{"title": "Chair"}', usage=None)

        page = "<html><body><p>Chair</p></body></html>"
        for target, name, value in (
                (services, "_request", fake_request),
                (services, "_openai_usage", lambda _: dict(USAGE)),
                (benchmark, "fetch_page", lambda case, tag: (page, 0.0, False)),
                (services.settings, "RETRY_WAITS", [0.0, 0.0])):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.item = benchmark.make_items([make_case(i) for i in range(1, 6)], {LLM: ""}, 1)[0]

    def run_group(self, mode: str = "live"):
        services.ANSWERS.configure(mode)
        return benchmark._run_group(self.item, {LLM: ""})


class GroupTime(StoreTest):
    def test_parallel_pages_are_not_added_together(self):
        self.request = lambda: time.sleep(0.1)
        results = self.run_group()
        seconds = results[0].ms * 5 / 1000
        self.assertGreaterEqual(seconds, 0.19)  # 5 pages, 4 at a time = 2 rounds
        self.assertLess(seconds, 0.45)          # one after the other would take 0.5 s

    def test_parallel_chunks_are_not_added_together(self):
        self.request = lambda: time.sleep(0.15)
        with mock.patch.object(services, "split_html", lambda *_: ["a", "b", "c", "d"]):
            result = benchmark._run_llm_only(LLM, "llm-only-stripped-html", make_case(1), 1, "")
        self.assertIsNone(result.error)
        self.assertEqual(self.calls, 4)
        self.assertLess(result.solo_ms, 450)  # added together: 600 ms

    def test_failed_pages_count_in_the_main_time_but_not_in_the_clean_time(self):
        def fail():
            raise ApiError(400)
        self.request = fail
        results = self.run_group()
        self.assertTrue(all(r.error for r in results))
        self.assertTrue(all(r.ms is not None and r.ms_clean is None for r in results))
        case = make_case(1)
        runs = [results[0]]
        summary = summarize(case, runs, [score_run(case, None, True, None)], 0)
        self.assertEqual(summary["ms"], results[0].ms)
        self.assertEqual(summary["failed"], 1)


class ReplayAndOffline(StoreTest):
    def test_a_finished_group_keeps_its_time_and_makes_no_call(self):
        first = self.run_group()
        calls = self.calls
        for mode in ("replay", "offline"):
            with self.subTest(mode=mode):
                again = self.run_group(mode)
                self.assertEqual([r.ms for r in again], [r.ms for r in first])
                self.assertEqual([r.solo_ms for r in again], [r.solo_ms for r in first])
                self.assertEqual([r.data for r in again], [r.data for r in first])
                self.assertEqual(self.calls, calls)

    def test_a_failure_is_kept_and_not_called_again(self):
        def fail():
            raise ApiError(400)
        self.request = fail
        first = self.run_group()
        self.request = lambda: None
        calls = self.calls
        self.assertEqual([r.error for r in self.run_group("replay")], [r.error for r in first])
        self.assertEqual(self.calls, calls)

    def test_an_interrupted_group_runs_again_from_its_start(self):
        self.run_group()
        benchmark.group_path(self.item).unlink()  # as if it stopped before its end: answers, but no group time
        calls = self.calls
        self.assertIsNotNone(self.run_group("replay")[0].ms)
        self.assertEqual(self.calls, calls + 5)

    def test_offline_without_a_group_time_scores_but_has_no_time(self):
        self.run_group()
        benchmark.group_path(self.item).unlink()
        calls = self.calls
        results = self.run_group("offline")
        self.assertTrue(all(r.error is None and r.ms is None for r in results))
        self.assertEqual(self.calls, calls)


class Retries(StoreTest):
    def test_a_refused_call_is_sent_again_and_is_not_clean(self):
        state = {"refused": False}

        def refuse_once():
            if not state["refused"]:
                state["refused"] = True
                raise ApiError(429)
        self.request = refuse_once
        results = self.run_group()
        self.assertTrue(all(r.error is None and r.ms_clean is None for r in results))
        self.assertEqual(self.calls, 6)

    def test_a_key_error_or_too_many_refusals_stop_the_run_and_save_no_time(self):
        for status in (401, 429):
            with self.subTest(status=status):
                services._STOP.clear()

                def fail():
                    raise ApiError(status)
                self.request = fail
                with self.assertRaises(services.ServiceUnavailable):
                    self.run_group()
                self.assertFalse(benchmark.group_path(self.item).exists())

    def test_minexa_time_includes_the_refused_tries_and_the_waits(self):
        answers = [SimpleNamespace(status_code=503, text=""),
                   SimpleNamespace(status_code=200, text="", json=lambda: {"response": [], "meta": {}})]
        client = SimpleNamespace(post=lambda *_, **__: answers.pop(0))
        with mock.patch.object(services, "_http", lambda: client), \
                mock.patch.object(services, "_save_error_page", lambda *_: Path("error.html")), \
                mock.patch.object(services.settings, "RETRY_WAITS", [0.1]):
            before = services.retry_count()
            seconds, error, _ = services._minexa_post({"batches": []}, "")
        self.assertIsNone(error)
        self.assertGreaterEqual(seconds, 0.09)
        self.assertEqual(services.retry_count() - before, 1)


class Order(unittest.TestCase):
    def test_every_service_gets_the_same_pages_and_the_order_is_mixed_but_fixed(self):
        contenders = {name: "" for name in ("minexa-only", LLM, "llm-only-stripped-html/google/g")}
        cases = [make_case(i) for i in range(1, 4)]
        items = benchmark.make_items(cases, contenders, 10)
        self.assertEqual(len(items), 30)
        self.assertTrue(all(i.cases == tuple(cases) for i in items))
        self.assertEqual([i.run for i in items], sorted(i.run for i in items))
        self.assertGreater(len({i.contender for i in items[::3]}), 1)  # not always the same service first
        self.assertEqual(items, benchmark.make_items(cases, contenders, 10))


class UnscoredPages(StoreTest):
    def test_unscored_pages_are_left_out_before_any_call(self):
        import dataclasses
        cases = [make_case(1), dataclasses.replace(make_case(2), expected=None, unscored=True),
                 dataclasses.replace(make_case(3), kind="list", expected=[])]
        seen = []

        def stop(items, _):
            seen.extend(c.variant for item in items for c in item.cases)
            raise services.ServiceUnavailable("test")
        with mock.patch.object(benchmark, "load_cases", lambda _: cases), \
                mock.patch.object(benchmark, "load_contenders", lambda _: {LLM: ""}), \
                mock.patch.object(benchmark, "prepare_page", lambda _: benchmark.Page("<p>", None)), \
                mock.patch.object(benchmark, "run_groups", stop):
            self.assertEqual(benchmark.main(["--runs", "1", "--answers", str(services.ANSWERS.root)]), 1)
        self.assertEqual(seen, ["test_1"])


class NoLabelRule(unittest.TestCase):
    def test_a_value_in_another_field_or_without_its_label_is_not_correct(self):
        case = SimpleNamespace(kind="detail", unscored=False, original_url="https://example.com/p",
                               expected={"total": "Total downloads: 100", "downloads": "100"},
                               columns=("total", "downloads"))
        s = score_run(case, {"total": "", "downloads": "100"}, False, None)
        self.assertEqual((s["correct"], s["missing"]), (1, 1))
        s = score_run(case, {"total": "100", "downloads": "100"}, False, None)
        self.assertEqual((s["correct"], s["wrong"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
