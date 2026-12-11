import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zlib import crc32

import update_stats as stats

NOW = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)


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
    def test_interleaves_rotation_and_reaches_every_catalog_entry(self):
        scores = {f"plugin{i}": 5.0 if i < 8 else None for i in range(34)}
        appeared = set()
        queue = []
        for day in range(13):
            order, queue = stats.rank_plugins(scores, queue)
            self.assertCountEqual(order, scores.keys())
            if day == 0:
                self.assertEqual((order[3], order[7]), ("plugin8", "plugin9"))
            appeared.update(order[:10])
        self.assertEqual(appeared, scores.keys())

    def test_unscored_tail_preserves_index_order(self):
        scores = {f"plugin{i}": 5.0 if i < 8 else None for i in range(15)}
        queue = list(reversed(scores))
        order, _ = stats.rank_plugins(scores, queue)
        self.assertEqual(order[10:], [f"plugin{i}" for i in range(8, 13)])

    def test_small_catalog_is_sorted_without_rotations(self):
        order, _ = stats.rank_plugins({"a": None, "b": 1.0, "c": 0}, [])
        self.assertEqual(order, ["b", "c", "a"])

    def test_removed_and_added_plugins_update_queue(self):
        order, queue = stats.rank_plugins({"a": 1, "b": 1, "new": None}, ["gone", "b", "a"])
        self.assertEqual(order, ["b", "a", "new"])
        self.assertEqual(queue, order)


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

    def test_writes_stats_for_all_plugins(self):
        code = stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        self.assertEqual(code, 0)
        document = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(document["schema_version"], 2)
        self.assertEqual(document["generated_at"], "2026-12-11T00:00:00Z")
        self.assertEqual(document["order"], ["author.a", "author.b"])
        self.assertEqual(document["plugins"]["author.a"]["downloads"], 40)
        self.assertEqual(document["plugins"]["author.a"]["stars"], 5)
        self.assertIsNone(document["plugins"]["author.a"]["score"])

    def test_same_day_does_not_advance_queue_or_move_sampling_baseline(self):
        fetch = self.fetch()
        stats.run(self.index, self.output, None, NOW, fetch=fetch)
        before = self.output.read_text(encoding="utf-8")
        calls = fetch.calls.copy()
        stats.run(self.index, self.output, None, NOW + timedelta(hours=2), fetch=fetch)
        self.assertEqual(self.output.read_text(encoding="utf-8"), before)
        self.assertEqual(fetch.calls, calls)

    def test_next_day_records_only_new_downloads_and_observed_zero(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        tomorrow = NOW + timedelta(days=1)
        stats.run(self.index, self.output, None, tomorrow, fetch=self.fetch(b_downloads=64))
        document = json.loads(self.output.read_text(encoding="utf-8"))
        samples = document["state"]["samples"]
        self.assertEqual(samples["author.a"]["daily_downloads"], {tomorrow.date().isoformat(): 0})
        self.assertEqual(samples["author.b"]["daily_downloads"], {tomorrow.date().isoformat(): 4})
        self.assertEqual(document["order"], ["author.b", "author.a"])

    def test_sampling_gap_starts_a_new_baseline(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        stats.run(self.index, self.output, None, NOW + timedelta(days=2), fetch=self.fetch(a_downloads=100))
        document = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(document["state"]["samples"]["author.a"]["daily_downloads"], {})
        self.assertIsNone(document["plugins"]["author.a"]["score"])

    def test_short_interval_across_two_utc_dates_does_not_count_as_a_day(self):
        stats.run(self.index, self.output, None, NOW - timedelta(hours=1), fetch=self.fetch())
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch(a_downloads=100))
        document = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertIsNone(document["plugins"]["author.a"]["score"])

    def test_repository_change_restarts_baseline_and_keeps_other_sources(self):
        stats.run(self.index, self.output, None, NOW, fetch=self.fetch())
        self.write_index([plugin("author.a", "https://github.com/other/repo"), plugin("author.b")])
        stats.run(self.index, self.output, None, NOW + timedelta(days=1), fetch=self.fetch())
        document = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(document["state"]["samples"]["author.a"]["repository"], "other/repo")
        self.assertIsNone(document["plugins"]["author.a"]["downloads"])
        self.assertEqual(document["plugins"]["author.b"]["score"], 0.0)

    def test_dry_run_does_not_write(self):
        code = stats.run(self.index, self.output, None, NOW, dry_run=True, fetch=self.fetch())
        self.assertEqual(code, 0)
        self.assertFalse(self.output.exists())

    def test_total_failure_keeps_previous_file(self):
        self.output.write_text('{"schema_version":1,"generated_at":"old","plugins":{}}', encoding="utf-8")
        before = self.output.read_text(encoding="utf-8")

        def failing(path, token):
            raise RuntimeError("boom")

        code = stats.run(self.index, self.output, None, NOW, fetch=failing)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_text(encoding="utf-8"), before)

    def test_rate_limit_is_not_swallowed(self):
        def limited(path, token):
            raise stats.RateLimitError("limited")

        with self.assertRaises(stats.RateLimitError):
            stats.run(self.index, self.output, None, NOW, fetch=limited)


if __name__ == "__main__":
    unittest.main()
