import io
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch
from zlib import crc32

import update_stats as stats

NOW = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
DAY_START = NOW.replace(hour=20)


def catalog(size):
    return [f"author.plugin{i:02}" for i in range(size)]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def plugin(plugin_id, repository="https://github.com/owner/plugins"):
    return {"id": plugin_id, "repository": repository}


def release(published_at, *assets, draft=False, prerelease=False):
    return {
        "draft": draft,
        "prerelease": prerelease,
        "published_at": published_at,
        "assets": [
            {"id": crc32(name.encode()), "name": name, "download_count": count, "created_at": published_at}
            for name, count in assets
        ],
    }


class FakeGitHub:
    def __init__(self, repositories, releases=None):
        self.repositories = repositories
        self.releases = releases or {}
        self.calls = []

    def __call__(self, path, token):
        self.calls.append(path)
        if "/releases?" in path:
            key = path.split("/repos/")[1].split("/releases?")[0]
            page = int(path.rsplit("page=", 1)[1])
            pages = self.releases.get(key, [])
            return pages[page - 1] if page - 1 < len(pages) else []
        key = path.removeprefix("/repos/")
        return self.repositories.get(key)


class ParseIsoTest(unittest.TestCase):
    def test_parses_utc_and_offset(self):
        self.assertEqual(
            stats.parse_iso("2026-12-11T08:30:00Z"),
            datetime(2026, 12, 11, 8, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            stats.parse_iso("2026-12-11T16:30:00+08:00"),
            datetime(2026, 12, 11, 8, 30, tzinfo=timezone.utc),
        )

    def test_rejects_invalid_values(self):
        self.assertIsNone(stats.parse_iso(None))
        self.assertIsNone(stats.parse_iso(""))
        self.assertIsNone(stats.parse_iso("not-a-date"))

    def test_formats_as_utc_z(self):
        self.assertEqual(
            stats.format_iso(datetime(2026, 12, 11, 16, 30, tzinfo=timezone(timedelta(hours=8)))),
            "2026-12-11T08:30:00Z",
        )


class ScoreTest(unittest.TestCase):
    def samples(self, *series):
        return {
            str(i): {"daily_downloads": {
                (NOW.date() - timedelta(days=offset)).isoformat(): value
                for offset, value in enumerate(values) if value is not None
            }} for i, values in enumerate(series)
        }

    def test_recent_demand_and_sustained_downloads_outrank_a_spike(self):
        scores = stats.trend_scores(self.samples(
            [12] * 7, [8] * 28, [1] * 28, [200] + [0] * 27, [5] * 28, [],
        ), NOW.date())
        self.assertGreater(scores["0"], scores["1"])
        self.assertGreater(scores["1"], scores["2"])
        self.assertGreater(scores["2"], scores["3"])
        self.assertIsNone(scores["5"])

    def test_missing_days_are_not_zero_downloads(self):
        scores = stats.trend_scores(self.samples([5], [5] * 28, [0] * 28), NOW.date())
        self.assertGreater(scores["0"], scores["2"])
        self.assertEqual(scores["2"], 0.0)

    def test_short_window_carries_more_weight(self):
        scores = stats.trend_scores(self.samples([8] * 7 + [0] * 21, [0] * 7 + [8] * 7 + [0] * 14), NOW.date())
        self.assertGreater(scores["0"], scores["1"])

    def test_no_observed_download_intervals_gives_no_scores(self):
        self.assertEqual(stats.trend_scores(self.samples([], []), NOW.date()), {"0": None, "1": None})


class RankingTest(unittest.TestCase):
    def test_score_ties_and_unscored_entries_are_sorted_by_id(self):
        scores = {"z": None, "b": 5, "zero": 0, "m": None, "a": 5}
        self.assertEqual(stats.rank_plugins(scores), ["a", "b", "zero", "m", "z"])

    def test_weights_use_full_scored_catalog_and_average_tied_ranks(self):
        scores = {"unknown": None, "top": 9, "tie-b": 6, "bottom": 0, "next": 3, "tie-a": 6}
        self.assertEqual(stats.recommendation_weights(scores, stats.rank_plugins(scores)), {
            "unknown": Fraction(6, 5), "top": 2, "tie-a": Fraction(17, 10),
            "tie-b": Fraction(17, 10), "next": Fraction(7, 5), "bottom": Fraction(6, 5),
        })

    def test_weights_use_base_when_fewer_than_two_entries_have_scores(self):
        unscored = {"unknown-a": None, "unknown-b": None}
        for scores in (unscored, {**unscored, "only": 0}):
            with self.subTest(scores=scores):
                self.assertEqual(stats.recommendation_weights(scores, stats.rank_plugins(scores)),
                                 dict.fromkeys(scores, Fraction(6, 5)))

    def test_weighted_shares_redistribute_overflow_at_one(self):
        weights = {"a": 2, "b": Fraction(3, 2), "c": Fraction(3, 2), "d": Fraction(3, 2), "e": 1}
        shares = stats.recommendation_shares(weights, 4)
        self.assertEqual(shares, {"a": 1, "b": Fraction(9, 11), "c": Fraction(9, 11),
                                  "d": Fraction(9, 11), "e": Fraction(6, 11)})
        self.assertEqual(sum(shares.values()), 4)

    def test_recommendation_uses_rounded_priority_then_weight_then_id(self):
        ranked = ["a", "b", "c", "d", "e", "trend"]
        weights = {"a": 1, "b": 2, "c": 2, "d": 1, "e": 1}
        shares = {**dict.fromkeys(ranked[:4], Fraction(3, 4)), "e": Fraction(1)}
        debt = {"a": Fraction(1, 2_000_000), "e": Fraction(-3, 4), "trend": Fraction(-3, 2_000_000)}
        recommended, priorities, balances = stats.settle_period(ranked, weights, shares, debt, set())

        self.assertEqual(recommended, ["b", "c", "a", "d"])
        self.assertEqual(priorities["a"], 750_000)
        self.assertEqual(priorities["trend"], -2)
        self.assertEqual(balances["a"], debt["a"] - Fraction(1, 4))
        self.assertEqual(balances["e"], Fraction(1, 4))

    def test_positioning_fills_empty_trend_slots_without_covering_first_two(self):
        ranked = catalog(15)
        recommended = ranked[10:14]
        front = stats.period_front(ranked, ranked[:2], recommended)
        self.assertEqual(front, [ranked[i] for i in (0, 1, 10, 2, 11, 3, 12, 4, 13, 5)])


class RecommendationTest(unittest.TestCase):
    def test_lowest_scored_and_unscored_get_comparable_exposure_over_28_days(self):
        ids = catalog(34)
        scores = {plugin_id: 23 - i if i < 24 else None for i, plugin_id in enumerate(ids)}
        appearances, previous = Counter(), {}
        for day in range(28):
            periods, priorities, previous = stats.plan_recommendations(scores, previous, DAY_START + timedelta(days=day))
            for period in periods:
                recommended = period["recommendations"]
                self.assertEqual(len(set(recommended)), 4)
                self.assertTrue(set(recommended).isdisjoint(ids[:6]))
                appearances.update(recommended)
            self.assertTrue(all(priorities[plugin_id] == [0] * 4 for plugin_id in ids[:6]))
        self.assertEqual(set(appearances), set(ids[6:]))
        self.assertEqual(sum(appearances.values()), 448)
        lowest_count = appearances[ids[23]]
        self.assertTrue(all(abs(appearances[plugin_id] - lowest_count) <= 1 for plugin_id in ids[24:]), appearances)
        self.assertGreater(appearances[ids[6]], lowest_count)

    def test_first_exposure_adds_one_only_until_first_recommendation(self):
        scores = dict.fromkeys(catalog(10))
        _, _, previous = stats.plan_recommendations(scores, {}, DAY_START)
        new_id = "author.zz"
        scores[new_id] = None
        starts_at = DAY_START + timedelta(days=1)
        periods, priorities, state = stats.plan_recommendations(scores, previous, starts_at)

        self.assertEqual(state["seen"][new_id], stats.format_iso(starts_at))
        self.assertEqual(periods[0]["recommendations"][0], new_id)
        self.assertEqual(priorities[new_id][:2], [1_363_636, -272_727])
        self.assertNotIn(new_id, state["checkpoints"][periods[1]["starts_at"]]["pending"])

    def test_ordinary_fill_consumes_first_exposure_without_charging_a_recommendation(self):
        scores = dict.fromkeys(f"author.z{i}" for i in range(6))
        _, _, previous = stats.plan_recommendations(scores, {}, DAY_START)
        new = [f"author.a{i}" for i in range(5)]
        scores.update(dict.fromkeys(new))
        periods, priorities, state = stats.plan_recommendations(scores, previous, DAY_START + timedelta(days=1))
        self.assertEqual(periods[0]["recommendations"], new[:4])
        self.assertEqual(priorities[new[4]][:2], [1_363_636, 727_273])
        self.assertNotIn(new[4], state["checkpoints"][periods[1]["starts_at"]]["pending"])

    def test_small_catalog_consumes_first_exposure_without_recommendations(self):
        scores = {"author.a": 1}
        _, _, previous = stats.plan_recommendations(scores, {}, DAY_START)
        scores["author.b"] = None
        periods, priorities, state = stats.plan_recommendations(scores, previous, DAY_START + timedelta(days=1))
        self.assertTrue(all(period["recommendations"] == [] for period in periods))
        self.assertEqual(priorities["author.b"], [0, 0, 0, 0])
        self.assertIn("author.b", state["checkpoints"][periods[0]["starts_at"]]["pending"])
        self.assertEqual(state["checkpoints"][periods[1]["starts_at"]]["pending"], [])

    def test_first_exposure_expires_on_the_seven_day_boundary(self):
        scores = dict.fromkeys(catalog(11))
        _, _, previous = stats.plan_recommendations(scores, {}, DAY_START)
        starts_at = DAY_START + timedelta(days=1)
        start = stats.format_iso(starts_at)
        target = catalog(11)[-1]
        previous["checkpoints"][start]["pending"] = [target]
        seen_at = starts_at - timedelta(days=7)

        previous["seen"][target] = stats.format_iso(seen_at)
        _, expired, state = stats.plan_recommendations(scores, previous, starts_at)
        self.assertNotIn(target, state["checkpoints"][start]["pending"])
        previous["seen"][target] = stats.format_iso(seen_at + timedelta(hours=6))
        _, active, _ = stats.plan_recommendations(scores, previous, starts_at)
        self.assertEqual(active[target][0] - expired[target][0], stats.PRIORITY_SCALE)

    def test_missing_id_loses_its_debt_but_not_its_seen_history(self):
        scores = dict.fromkeys(catalog(12))
        target = catalog(12)[-1]
        _, _, previous = stats.plan_recommendations(scores, {}, DAY_START)
        self.assertIn(target, previous["checkpoints"][max(previous["checkpoints"])]["debt"])
        del scores[target]
        _, _, previous = stats.plan_recommendations(scores, previous, DAY_START + timedelta(days=1))
        self.assertTrue(all(target not in checkpoint["debt"] for checkpoint in previous["checkpoints"].values()))
        scores[target] = None
        periods, priorities, state = stats.plan_recommendations(scores, previous, DAY_START + timedelta(days=2))
        self.assertEqual(state["seen"][target], stats.format_iso(DAY_START))
        self.assertNotIn(target, state["checkpoints"][periods[0]["starts_at"]]["pending"])
        self.assertEqual(priorities[target][0], 333_333)

    def test_trend_priority_keeps_starting_debt_without_new_shares(self):
        ids = catalog(11)
        scores = dict.fromkeys(ids)
        _, _, previous = stats.plan_recommendations(scores, {}, DAY_START)
        start = DAY_START + timedelta(days=1)
        target = ids[-1]
        initial = previous["checkpoints"][stats.format_iso(start)]["debt"][target]
        scores[target] = 5
        periods, priorities, _ = stats.plan_recommendations(scores, previous, start)

        self.assertTrue(all(target not in period["recommendations"] for period in periods))
        self.assertEqual(priorities[target], [round(Fraction(initial) * stats.PRIORITY_SCALE)] * 4)


class DownloadsTest(unittest.TestCase):
    def test_sums_only_matching_assets_and_uses_latest_release(self):
        releases = [
            release("2026-12-01T00:00:00Z", ("author.a_1.0.0.zip", 10), ("author.b_1.0.0.zip", 20)),
            release("2026-10-01T00:00:00Z", ("author.a_0.9.0.zip", 5)),
            release("2026-09-01T00:00:00Z", ("author.a_v0.8.0.zip", 99), ("author.ab_1.0.0.zip", 77)),
        ]
        assets, released_at = stats.plugin_assets("author.a", releases)
        self.assertEqual(sum(count for count, _ in assets.values()), 15)
        self.assertEqual(released_at, stats.parse_iso("2026-12-01T00:00:00Z"))

    def test_skips_draft_releases(self):
        releases = [
            release("2026-12-01T00:00:00Z", ("author.a_1.0.0.zip", 10), draft=True),
            release("2026-11-01T00:00:00Z", ("author.a_0.9.0.zip", 5)),
        ]
        assets, released_at = stats.plugin_assets("author.a", releases)
        self.assertEqual(sum(count for count, _ in assets.values()), 5)
        self.assertEqual(released_at, stats.parse_iso("2026-11-01T00:00:00Z"))

    def test_without_matching_assets_returns_zero_and_none(self):
        releases = [release("2026-12-01T00:00:00Z", ("author.b_1.0.0.zip", 10))]
        self.assertEqual(stats.plugin_assets("author.a", releases), ({}, None))

    def test_delta_uses_asset_identity_and_creation_without_counting_old_assets(self):
        previous = {"same": 100, "deleted": 50, "reset": 30}
        current = {
            "same": (105, NOW - timedelta(days=7)),
            "reset": (2, NOW - timedelta(days=7)),
            "replacement": (7, NOW - timedelta(hours=2)),
            "previously_published": (1200, NOW - timedelta(days=7)),
        }
        self.assertEqual(stats.download_delta(previous, current, NOW - timedelta(days=1), NOW), 12)

    def test_empty_or_reset_only_counters_do_not_become_zero_downloads(self):
        self.assertIsNone(stats.download_delta({"a": 10}, {"a": (2, None)}, NOW - timedelta(days=1), NOW))


class CollectMetricsTest(unittest.TestCase):
    def test_requests_shared_repository_once_and_splits_downloads(self):
        fetch = FakeGitHub(
            {"owner/plugins": {"stargazers_count": 12, "pushed_at": "2026-12-01T00:00:00Z"}},
            {
                "owner/plugins": [
                    [release("2026-12-01T00:00:00Z", ("author.a_1.0.0.zip", 30), ("author.b_1.0.0.zip", 70))]
                ]
            },
        )
        plugins = [plugin("author.a"), plugin("author.b")]
        fresh, attempted, succeeded = stats.collect_metrics(plugins, None, fetch)

        self.assertEqual((attempted, succeeded), (1, 1))
        self.assertEqual(fetch.calls, [
            "/repos/owner/plugins",
            "/repos/owner/plugins/releases?per_page=100&page=1",
        ])
        self.assertEqual(fresh["author.a"]["metrics"]["downloads"], 30)
        self.assertEqual(fresh["author.b"]["metrics"]["downloads"], 70)
        self.assertEqual(fresh["author.a"]["metrics"]["stars"], 12)
        self.assertEqual(fresh["author.a"]["metrics"]["released_at"], "2026-12-01T00:00:00Z")

    def test_paginates_until_short_page(self):
        first = [release("2026-12-01T00:00:00Z", (f"author.a_1.0.{i}.zip", 1)) for i in range(100)]
        second = [release("2026-11-01T00:00:00Z", ("author.a_0.9.0.zip", 2))]
        fetch = FakeGitHub(
            {"owner/plugins": {"stargazers_count": 0, "pushed_at": None}},
            {"owner/plugins": [first, second]},
        )
        fresh, _, _ = stats.collect_metrics([plugin("author.a")], None, fetch)
        self.assertEqual(fresh["author.a"]["metrics"]["downloads"], 102)
        self.assertEqual(len(fetch.calls), 3)

    def test_failed_repository_does_not_stop_others(self):
        def fetch(path, token):
            if path.startswith("/repos/broken/"):
                raise RuntimeError("boom")
            if "/releases?" in path:
                return [release("2026-12-01T00:00:00Z", ("author.a_1.0.0.zip", 3))]
            return {"stargazers_count": 1, "pushed_at": None}

        plugins = [plugin("author.a"), plugin("author.b", "https://github.com/broken/repo")]
        fresh, attempted, succeeded = stats.collect_metrics(plugins, None, fetch)
        self.assertEqual((attempted, succeeded), (2, 1))
        self.assertIn("author.a", fresh)
        self.assertNotIn("author.b", fresh)

    def test_rate_limit_propagates(self):
        def fetch(path, token):
            raise stats.RateLimitError("limited")

        with self.assertRaises(stats.RateLimitError):
            stats.collect_metrics([plugin("author.a")], None, fetch)


class RunTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.index = self.root / "index.json"
        self.output = self.root / "stats.json"
        self.state = self.root / "stats-state.json"
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.write_index([plugin("author.a"), plugin("author.b")])

    def write_index(self, plugins):
        self.index.write_text(
            json.dumps({"schema_version": 1, "plugins": plugins}), encoding="utf-8"
        )

    def fetch(self, a_downloads=40, b_downloads=60):
        return FakeGitHub(
            {"owner/plugins": {"stargazers_count": 5, "pushed_at": "2026-12-01T00:00:00Z"}},
            {
                "owner/plugins": [
                    [release("2026-12-01T00:00:00Z", ("author.a_1.0.0.zip", a_downloads), ("author.b_1.0.0.zip", b_downloads))]
                ]
            },
        )

    def test_writes_rankings_and_collection_state_to_separate_files(self):
        code = stats.run(self.index, self.output, None, DAY_START, fetch=self.fetch())
        self.assertEqual(code, 0)
        document, state = read_json(self.output), read_json(self.state)
        self.assertEqual(set(document), {"schema_version", "generated_at", "periods", "plugins"})
        self.assertEqual(set(state), {"schema_version", "generated_at", "state"})
        self.assertEqual(document["schema_version"], 3)
        self.assertEqual(state["schema_version"], 3)
        self.assertEqual(document["generated_at"], "2026-12-11T20:00:00Z")
        self.assertEqual(state["generated_at"], document["generated_at"])
        self.assertEqual(set(document["plugins"]), {"author.a", "author.b"})
        self.assertEqual(document["plugins"]["author.a"], {
            "repository": "owner/plugins", "score": None, "recommendation": [0, 0, 0, 0],
        })
        self.assertEqual(state["state"]["metrics"]["author.a"], {
            "downloads": 40, "stars": 5, "released_at": "2026-12-01T00:00:00Z",
        })
        self.assertEqual(document["periods"], [
            {"starts_at": f"2026-12-{day}T{hour}:00:00Z", "recommendations": []}
            for day, hour in ((11, "20"), (12, "02"), (12, "08"), (12, "14"))
        ])

    def test_same_utc_date_does_not_advance_plan_or_move_sampling_baseline(self):
        fetch = self.fetch()
        stats.run(self.index, self.output, None, NOW, fetch=fetch)
        before = [path.read_bytes() for path in (self.output, self.state)]
        calls = fetch.calls.copy()
        stats.run(self.index, self.output, None, DAY_START, fetch=fetch)
        self.assertEqual([path.read_bytes() for path in (self.output, self.state)], before)
        self.assertEqual(fetch.calls, calls)

    def test_late_first_run_only_settles_remaining_periods_and_uses_actual_sampling_time(self):
        ids = catalog(11)
        self.write_index([plugin(plugin_id) for plugin_id in ids])
        now = DAY_START + timedelta(hours=19, minutes=15)
        stats.run(self.index, self.output, None, now, fetch=self.fetch())
        document, state = read_json(self.output), read_json(self.state)["state"]
        first = "2026-12-12T14:00:00Z"
        self.assertEqual(document["generated_at"], "2026-12-12T15:15:00Z")
        self.assertEqual(document["periods"], [{"starts_at": first, "recommendations": ids[:4]}])
        self.assertEqual(document["plugins"][ids[-1]]["recommendation"], [363_636])
        self.assertEqual(state["recommendation"]["starts_at"], stats.format_iso(DAY_START))
        self.assertEqual(state["recommendation"]["seen"], dict.fromkeys(ids, first))
        self.assertEqual(state["recommendation"]["checkpoints"][first], {"debt": {}, "pending": []})
        self.assertEqual(state["samples"][ids[-1]]["sampled_at"], document["generated_at"])

        next_day = DAY_START + timedelta(days=1)
        stats.run(self.index, self.output, None, next_day + timedelta(hours=7), fetch=self.fetch())
        document = read_json(self.output)
        self.assertEqual(document["periods"][0]["starts_at"], "2026-12-13T02:00:00Z")
        self.assertEqual(document["periods"][0]["recommendations"], ids[4:8])
        self.assertEqual(document["plugins"][ids[-1]]["recommendation"][0], 727_272)

    def test_second_utc_date_within_same_period_replays_from_its_start(self):
        self.write_index([plugin(plugin_id) for plugin_id in catalog(11)])
        stats.run(self.index, self.output, None, DAY_START, fetch=self.fetch())
        before = read_json(self.output)
        stats.run(self.index, self.output, None, DAY_START + timedelta(hours=4), fetch=self.fetch())
        after = read_json(self.output)
        self.assertNotEqual(after.pop("generated_at"), before.pop("generated_at"))
        self.assertEqual(after, before)

    def test_second_utc_date_in_later_period_keeps_only_unsettled_periods(self):
        ids = catalog(11)
        self.write_index([plugin(plugin_id) for plugin_id in ids])
        stats.run(self.index, self.output, None, DAY_START, fetch=self.fetch())
        before = read_json(self.output)
        stats.run(self.index, self.output, None, DAY_START + timedelta(hours=10), fetch=self.fetch())
        after = read_json(self.output)
        self.assertEqual(after["periods"], before["periods"][1:])
        for plugin_id in ids:
            self.assertEqual(after["plugins"][plugin_id]["recommendation"], before["plugins"][plugin_id]["recommendation"][1:])

    def test_second_utc_date_reuses_debt_with_fresh_trend_scores(self):
        ids = catalog(12)
        self.write_index([plugin(plugin_id) for plugin_id in ids])
        first_run = DAY_START - timedelta(days=1)

        def fetch(count):
            return FakeGitHub({"owner/plugins": {}}, {"owner/plugins": [[
                release("2026-12-01T00:00:00Z", (f"{ids[0]}_1.0.0.zip", count)),
            ]]})

        stats.run(self.index, self.output, None, first_run, fetch=fetch(10))
        stats.run(self.index, self.output, None, DAY_START, fetch=fetch(20))
        before = read_json(self.output)["plugins"][ids[0]]
        start = DAY_START + timedelta(hours=18)
        checkpoint = read_json(self.state)["state"]["recommendation"]["checkpoints"][stats.format_iso(start)]
        stats.run(self.index, self.output, None, start, fetch=fetch(50))
        after = read_json(self.output)
        self.assertGreater(after["plugins"][ids[0]]["score"], before["score"])
        self.assertEqual(after["periods"][0]["starts_at"], stats.format_iso(start))
        self.assertEqual(read_json(self.state)["state"]["samples"][ids[0]]["daily_downloads"],
                         {"2026-12-11": 10, "2026-12-12": 30})
        self.assertEqual(after["plugins"][ids[0]]["recommendation"],
                         [round(Fraction(checkpoint["debt"][ids[0]]) * stats.PRIORITY_SCALE)])

    def test_new_id_on_second_utc_date_starts_at_observed_period(self):
        ids = catalog(11)
        self.write_index([plugin(plugin_id) for plugin_id in ids])
        stats.run(self.index, self.output, None, DAY_START, fetch=self.fetch())
        new_id = "author.zz"
        self.write_index([plugin(plugin_id) for plugin_id in [*ids, new_id]])
        stats.run(self.index, self.output, None, DAY_START + timedelta(hours=13), fetch=self.fetch())
        document, state = read_json(self.output), read_json(self.state)["state"]["recommendation"]
        self.assertEqual(state["seen"][new_id], "2026-12-12T08:00:00Z")
        self.assertEqual([period["starts_at"] for period in document["periods"]],
                         ["2026-12-12T08:00:00Z", "2026-12-12T14:00:00Z"])
        self.assertEqual(document["periods"][0]["recommendations"][0], new_id)
        self.assertEqual(document["plugins"][new_id]["recommendation"], [1_333_333, -333_333])

    def test_next_day_records_only_new_downloads_and_observed_zero(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        tomorrow = NOW + timedelta(days=1)
        stats.run(self.index, self.output, None, tomorrow, fetch=self.fetch(b_downloads=64))
        samples = read_json(self.state)["state"]["samples"]
        self.assertEqual(samples["author.a"]["daily_downloads"], {tomorrow.date().isoformat(): 0})
        self.assertEqual(samples["author.b"]["daily_downloads"], {tomorrow.date().isoformat(): 4})
        plugins = read_json(self.output)["plugins"]
        self.assertGreater(plugins["author.b"]["score"], plugins["author.a"]["score"])

    def test_sampling_gap_starts_a_new_baseline(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        stats.run(self.index, self.output, None, NOW + timedelta(days=2), fetch=self.fetch(a_downloads=100))
        self.assertEqual(read_json(self.state)["state"]["samples"]["author.a"]["daily_downloads"], {})
        self.assertIsNone(read_json(self.output)["plugins"]["author.a"]["score"])

    def test_short_interval_across_two_utc_dates_does_not_count_as_a_day(self):
        stats.run(self.index, self.output, None, NOW - timedelta(hours=1), fetch=self.fetch())
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch(a_downloads=100))
        self.assertIsNone(read_json(self.output)["plugins"]["author.a"]["score"])

    def test_repository_change_restarts_baseline_and_keeps_other_sources(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        self.write_index([plugin("author.a", "https://github.com/other/repo"), plugin("author.b")])
        stats.run(self.index, self.output, None, NOW + timedelta(days=1), fetch=self.fetch())
        state = read_json(self.state)["state"]
        self.assertEqual(state["samples"]["author.a"]["repository"], "other/repo")
        self.assertIsNone(state["metrics"]["author.a"]["downloads"])
        self.assertEqual(read_json(self.output)["plugins"]["author.b"]["score"], 0.0)

    def test_release_and_repository_updates_do_not_grant_first_exposure(self):
        ids = catalog(11)
        released, migrated = ids[0], ids[-1]
        self.write_index([plugin(plugin_id) for plugin_id in ids])
        stats.run(self.index, self.output, None, DAY_START, fetch=self.fetch())
        previous = read_json(self.state)["state"]["recommendation"]
        self.write_index([
            {**plugin(plugin_id, "https://github.com/other/repo" if plugin_id == migrated
                      else "https://github.com/owner/plugins"), "version": "2.0.0"} for plugin_id in ids
        ])
        starts_at = DAY_START + timedelta(days=1)
        fetch = FakeGitHub(
            {"owner/plugins": {"stargazers_count": 1}, "other/repo": {"stargazers_count": 2}},
            {"owner/plugins": [[release("2026-12-12T19:00:00Z", (f"{released}_2.0.0.zip", 9))]],
             "other/repo": [[release("2026-12-12T19:00:00Z", (f"{migrated}_2.0.0.zip", 3))]]},
        )
        stats.run(self.index, self.output, None, starts_at, fetch=fetch)
        state = read_json(self.state)["state"]
        self.assertEqual(state["metrics"][released]["downloads"], 9)
        self.assertEqual(state["metrics"][migrated]["downloads"], 3)
        self.assertEqual(state["recommendation"]["seen"], previous["seen"])
        self.assertTrue(all(not checkpoint["pending"] for checkpoint in state["recommendation"]["checkpoints"].values()))
        self.assertEqual(state["samples"][migrated]["daily_downloads"], {})

    def test_json_output_is_byte_stable_under_index_reordering(self):
        ids = catalog(34)
        for name, entries in (("forward", ids), ("backward", ids[::-1])):
            directory = self.root / name
            self.write_index([plugin(plugin_id) for plugin_id in entries])
            stats.run(self.index, directory / "stats.json", None, DAY_START, fetch=self.fetch())
            stats.run(self.index, directory / "stats.json", None, DAY_START + timedelta(days=1), fetch=self.fetch())
        for name in ("stats.json", "stats-state.json"):
            self.assertEqual((self.root / "forward" / name).read_bytes(), (self.root / "backward" / name).read_bytes())

    def test_cli_can_write_state_to_an_explicit_path(self):
        state_path = self.root / "custom" / "history.json"
        args = ["update_stats.py", "--index", str(self.index), "--output", str(self.output),
                "--state", str(state_path), "--now", stats.format_iso(NOW)]
        with patch.object(stats.sys, "argv", args), patch.object(stats, "api_get", self.fetch()):
            self.assertEqual(stats.main(), 0)
        self.assertTrue(self.output.exists())
        self.assertTrue(state_path.exists())
        self.assertFalse(self.state.exists())

    def test_dry_run_does_not_write_either_file(self):
        code = stats.run(self.index, self.output, None, NOW, dry_run=True, fetch=self.fetch())
        self.assertEqual(code, 0)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(json.loads(self.out.getvalue())["schema_version"], 3)

    def test_v2_files_are_not_used_as_baselines_or_as_seen_history(self):
        previous = {"schema_version": 2, "generated_at": stats.format_iso(DAY_START), "plugins": {},
                    "state": {"queue": ["author.old"], "samples": {"author.old": {}}}}
        for path in (self.output, self.state):
            path.write_text(json.dumps(previous), encoding="utf-8")
        self.write_index([plugin(plugin_id) for plugin_id in catalog(11)])
        stats.run(self.index, self.output, None, DAY_START + timedelta(hours=1), fetch=self.fetch())
        state = read_json(self.state)["state"]
        self.assertEqual(set(state["samples"]), set(catalog(11)))
        self.assertEqual(set(state["recommendation"]["seen"]), set(catalog(11)))
        self.assertTrue(all(not checkpoint["pending"] for checkpoint in state["recommendation"]["checkpoints"].values()))
        self.assertTrue(all(entry["score"] is None for entry in read_json(self.output)["plugins"].values()))

    def test_total_failure_keeps_both_files(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        before = [path.read_bytes() for path in (self.output, self.state)]

        def failing(path, token):
            raise RuntimeError("boom")

        code = stats.run(self.index, self.output, None, NOW + timedelta(days=1), fetch=failing)
        self.assertEqual(code, 1)
        self.assertEqual([path.read_bytes() for path in (self.output, self.state)], before)

    def test_rate_limit_is_not_swallowed(self):
        def limited(path, token):
            raise stats.RateLimitError("limited")

        with self.assertRaises(stats.RateLimitError):
            stats.run(self.index, self.output, None, NOW, fetch=limited)


if __name__ == "__main__":
    unittest.main()
