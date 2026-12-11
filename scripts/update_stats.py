#!/usr/bin/env python3
"""采集插件下载量，生成趋势与推荐排序。"""

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from statistics import median

from validate_index import asset_version, parse_repository

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "index.json"
DEFAULT_OUTPUT = ROOT / "stats.json"
API = "https://api.github.com"
USER_AGENT = "aicode-plugin-stats"
PER_PAGE = 100
MAX_RELEASE_PAGES = 3
SCHEMA_VERSION = 3
STATE_FILENAME = "stats-state.json"
SHORT_WINDOW = 7
LONG_WINDOW = 28
SHORT_WEIGHT = 0.7
FRONT_SIZE = 10
TREND_SIZE = 6
RECOMMENDATION_POSITIONS = (2, 4, 6, 8)
RECOMMENDATION_DAY_HOUR = 20
RECOMMENDATION_PERIOD = timedelta(hours=6)
FIRST_EXPOSURE_WINDOW = timedelta(days=7)
PRIORITY_SCALE = 1_000_000


class RateLimitError(RuntimeError):
    """GitHub API 匿名或令牌限额耗尽。"""


def escape_annotation(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def error(message):
    print(f"::error file=stats.json::{escape_annotation(message)}", file=sys.stderr)


def warning(message):
    print(f"::warning file=stats.json::{escape_annotation(message)}", file=sys.stderr)


def api_headers(token):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def api_get(path, token):
    request = urllib.request.Request(f"{API}{path}", headers=api_headers(token))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code == 403 and exc.headers.get("X-RateLimit-Remaining") == "0":
            raise RateLimitError("GitHub API 触发限流，请配置 GITHUB_TOKEN") from exc
        if exc.code == 429:
            raise RateLimitError("GitHub API 触发限流，请稍后重试") from exc
        raise RuntimeError(f"GitHub API 返回 HTTP {exc.code}: {path}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API 请求失败: {path}: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GitHub API 返回非法 JSON: {path}") from exc


def parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        result = datetime.fromisoformat(text)
    except ValueError:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def format_iso(value):
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def plugin_assets(plugin_id, releases):
    assets = {}
    released_at = None
    for release in releases:
        if release.get("draft"):
            continue
        published_at = parse_iso(release.get("published_at"))
        for asset in release.get("assets") or []:
            if asset_version(plugin_id, asset.get("name", "")) is None:
                continue
            asset_id = asset.get("id")
            count = asset.get("download_count")
            if type(asset_id) is not int or type(count) is not int or count < 0:
                raise RuntimeError("Release 资产标识或下载计数无效")
            created_at = parse_iso(asset.get("created_at"))
            available_at = max(published_at, created_at) if published_at and created_at else None
            assets[str(asset_id)] = (count, available_at)
            if published_at and (released_at is None or published_at > released_at):
                released_at = published_at
    return assets, released_at


def download_delta(previous, current, before, now):
    deltas = []
    for asset_id, (count, available_at) in current.items():
        if asset_id in previous:
            old_count = previous[asset_id]
            if count >= old_count:
                deltas.append(count - old_count)
        elif available_at is not None and before < available_at <= now:
            deltas.append(count)
    return sum(deltas) if deltas else None


def fetch_releases(fetch, owner, repo, token):
    releases = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        batch = fetch(
            f"/repos/{owner}/{repo}/releases?per_page={PER_PAGE}&page={page}", token
        )
        if not isinstance(batch, list):
            raise RuntimeError("Release 列表不可用")
        releases.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return releases


def collect_metrics(plugins, token, fetch=None):
    """按仓库去重抓取，返回 (统计结果, 仓库组数, 成功仓库数)；限流直接抛出。"""
    fetch = fetch or api_get
    groups = {}
    for plugin in plugins:
        plugin_id = plugin.get("id")
        repository = parse_repository(plugin.get("repository"))
        if not isinstance(plugin_id, str) or not plugin_id or repository is None:
            warning(f"跳过无效插件条目: {plugin_id!r}")
            continue
        key = tuple(part.lower() for part in repository)
        groups.setdefault(key, []).append(plugin)

    fresh = {}
    succeeded = 0
    for (owner, repo), entries in groups.items():
        try:
            repo_info = fetch(f"/repos/{owner}/{repo}", token)
            if not isinstance(repo_info, dict):
                warning(f"{owner}/{repo}: 仓库不存在或不可访问，保留旧统计")
                continue
            raw_stars = repo_info.get("stargazers_count")
            stars = raw_stars if isinstance(raw_stars, int) and raw_stars > 0 else 0
            releases = fetch_releases(fetch, owner, repo, token)
            repo_metrics = {}
            for plugin in entries:
                plugin_id = plugin["id"]
                assets, released_at = plugin_assets(plugin_id, releases)
                repo_metrics[plugin_id] = {
                    "metrics": {
                        "stars": stars,
                        "downloads": sum(count for count, _ in assets.values()),
                        "released_at": format_iso(released_at) if released_at else None,
                    },
                    "assets": assets,
                }
            fresh.update(repo_metrics)
            succeeded += 1
        except RateLimitError:
            raise
        except RuntimeError as exc:
            warning(f"{owner}/{repo}: 抓取失败，保留旧统计: {exc}")
    return fresh, len(groups), succeeded


def update_samples(repositories, fresh, previous, now):
    today = now.date()
    cutoff = (today - timedelta(days=LONG_WINDOW - 1)).isoformat()
    samples = {}
    for plugin_id, repository in repositories.items():
        sample = previous.get(plugin_id, {})
        if sample.get("repository") != repository:
            sample = {"repository": repository}
        daily = {
            day: count for day, count in sample.get("daily_downloads", {}).items()
            if cutoff <= day <= today.isoformat()
        }
        if plugin_id in fresh:
            assets = fresh[plugin_id]["assets"]
            before = parse_iso(sample.get("sampled_at"))
            # 跨缺采日或过短采样间隔的差值不代表一天的下载量。
            if (before is not None and (today - before.date()).days == 1
                    and timedelta(hours=18) <= now - before <= timedelta(hours=30)):
                delta = download_delta(sample["assets"], assets, before, now)
                if delta is not None:
                    daily[today.isoformat()] = delta
            sample = {
                "repository": repository,
                "sampled_at": format_iso(now),
                "assets": {asset_id: count for asset_id, (count, _) in assets.items()},
            }
        samples[plugin_id] = {**sample, "daily_downloads": daily}
    return samples


def trend_scores(samples, today):
    signals = {}
    medians = {}
    for offset in range(LONG_WINDOW):
        day = (today - timedelta(days=offset)).isoformat()
        values = {
            plugin_id: math.log1p(sample["daily_downloads"][day])
            for plugin_id, sample in samples.items() if day in sample["daily_downloads"]
        }
        signals[offset] = values
        if values:
            medians[offset] = median(values.values())

    if not medians:
        return dict.fromkeys(samples)
    fallback = median(value for day in signals.values() for value in day.values())
    scores = {}
    for plugin_id in samples:
        if not any(plugin_id in values for values in signals.values()):
            scores[plugin_id] = None
            continue
        daily = [signals[d].get(plugin_id, medians.get(d, fallback)) for d in range(LONG_WINDOW)]
        short_mean = sum(daily[:SHORT_WINDOW]) / SHORT_WINDOW
        long_mean = sum(daily) / LONG_WINDOW
        scores[plugin_id] = round(SHORT_WEIGHT * short_mean + (1 - SHORT_WEIGHT) * long_mean, 6)
    return scores


def rank_plugins(scores):
    return sorted(scores, key=lambda plugin_id: (scores[plugin_id] is None, -(scores[plugin_id] or 0), plugin_id))


def recommendation_weights(scores, ranked):
    base = Fraction(6, 5)
    groups = {}
    weights = dict.fromkeys(ranked, base)
    for plugin_id in ranked:
        if (score := scores[plugin_id]) is not None:
            groups.setdefault(score, []).append(plugin_id)
    count = sum(map(len, groups.values()))
    if count < 2:
        return weights

    start = 0
    for tied in groups.values():
        end = start + len(tied)
        weight = 2 - (2 - base) * Fraction(start + end - 1, 2 * (count - 1))
        for plugin_id in tied:
            weights[plugin_id] = weight
        start = end
    return weights


def recommendation_shares(weights, capacity):
    shares = {}
    remaining_weight = sum(weights.values())
    for plugin_id, weight in sorted(weights.items(), key=lambda item: (-item[1], item[0])):
        share = min(Fraction(1), Fraction(capacity, remaining_weight) * weight)
        shares[plugin_id] = share
        capacity -= share
        remaining_weight -= weight
    return shares


def period_front(ranked, trends, recommended):
    selected = set(trends).union(recommended)
    remaining = [plugin_id for plugin_id in ranked if plugin_id not in selected]
    fill = FRONT_SIZE - len(trends) - len(recommended)
    front = trends + remaining[:fill]
    for position, plugin_id in zip(RECOMMENDATION_POSITIONS, recommended):
        front.insert(position, plugin_id)
    return front


def settle_period(ranked, weights, shares, debt, pending):
    balances = {plugin_id: debt.get(plugin_id, 0) + shares.get(plugin_id, 0) for plugin_id in ranked}
    priorities = {
        plugin_id: round((balance + (1 if plugin_id in shares and plugin_id in pending else 0)) * PRIORITY_SCALE)
        for plugin_id, balance in balances.items()
    }
    recommended = sorted(shares, key=lambda plugin_id: (-priorities[plugin_id], -weights[plugin_id], plugin_id))
    recommended = recommended[:len(RECOMMENDATION_POSITIONS)]
    for plugin_id in recommended:
        balances[plugin_id] -= 1
    return recommended, priorities, balances


def plan_recommendations(scores, previous, now):
    day_start = now.replace(hour=RECOMMENDATION_DAY_HOUR, minute=0, second=0, microsecond=0)
    if now < day_start:
        day_start -= timedelta(days=1)
    end = day_start + timedelta(days=1)
    start = day_start + ((now - day_start) // RECOMMENDATION_PERIOD) * RECOMMENDATION_PERIOD
    day_key = format_iso(day_start)

    ranked = rank_plugins(scores)
    trends, weights, shares = [], {}, {}
    if len(ranked) > FRONT_SIZE:
        trends = [plugin_id for plugin_id in ranked if scores[plugin_id] is not None][:TREND_SIZE]
        weights = recommendation_weights(scores, ranked)
        candidates = {plugin_id: weight for plugin_id, weight in weights.items() if plugin_id not in trends}
        shares = recommendation_shares(candidates, min(len(candidates), len(RECOMMENDATION_POSITIONS)))

    debt, pending = {}, set()
    if previous:
        checkpoints = previous["checkpoints"]
        key = format_iso(start) if day_key == previous["starts_at"] else max(checkpoints)
        checkpoint = checkpoints[key]
        debt = {plugin_id: Fraction(value) for plugin_id, value in checkpoint["debt"].items() if plugin_id in scores}
        pending = set(checkpoint["pending"])
        seen = previous["seen"].copy()
        new_ids = scores.keys() - seen.keys()
        seen.update(dict.fromkeys(new_ids, format_iso(start)))
        pending.update(new_ids)
    else:
        seen = dict.fromkeys(ranked, format_iso(start))
    expires = {plugin_id: parse_iso(seen[plugin_id]) + FIRST_EXPOSURE_WINDOW for plugin_id in pending}

    periods = []
    priorities = {plugin_id: [] for plugin_id in ranked}
    checkpoints = {}
    while True:
        key = format_iso(start)
        pending = {plugin_id for plugin_id in pending if start < expires[plugin_id]}
        if start == end:
            # 同日续算仍用精确欠额，跨日量化避免目录变化导致分母长期膨胀。
            debt = {
                plugin_id: Fraction(round(value * PRIORITY_SCALE), PRIORITY_SCALE)
                for plugin_id, value in debt.items()
            }
        checkpoints[key] = {
            "debt": {plugin_id: str(value) for plugin_id, value in debt.items() if value},
            "pending": sorted(pending),
        }
        if start == end:
            break
        recommended, period_priorities, debt = settle_period(ranked, weights, shares, debt, pending)
        pending.difference_update(period_front(ranked, trends, recommended))
        periods.append({"starts_at": key, "recommendations": recommended})
        for plugin_id, value in period_priorities.items():
            priorities[plugin_id].append(value)
        start += RECOMMENDATION_PERIOD
    return periods, priorities, {"starts_at": day_key, "seen": seen, "checkpoints": checkpoints}


def load_previous(path):
    if not path.is_file():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warning(f"读取 {path.name} 失败，将整体重建: {exc}")
        return {}
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION:
        return {}
    state = document.get("state")
    if (not isinstance(state, dict) or not isinstance(state.get("samples"), dict)
            or not isinstance(state.get("metrics"), dict) or not isinstance(state.get("recommendation"), dict)):
        warning(f"{path.name} 统计状态不完整，将重新采样")
        return {}
    return document


def write_atomic(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp")
    temp.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(temp, path)


def load_plugins(index_path):
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        error(f"读取 {index_path.name} 失败: {exc}")
        return None
    plugins = index.get("plugins") if isinstance(index, dict) else None
    if not isinstance(plugins, list):
        error(f"{index_path.name} 缺少 plugins 数组")
        return None
    return plugins


def run(index_path, output_path, token, now=None, dry_run=False, fetch=None, *, state_path=None):
    state_path = state_path if state_path is not None else output_path.with_name(STATE_FILENAME)
    if output_path.resolve() == state_path.resolve():
        error("排行快照与采集状态必须使用不同的文件")
        return 1
    plugins = load_plugins(index_path)
    if plugins is None:
        return 1
    if not plugins:
        warning("index.json 没有插件，跳过统计")
        return 0

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    previous = load_previous(state_path)
    last_run = parse_iso(previous.get("generated_at"))
    if last_run is not None and last_run.date() >= now.date():
        print("已有当日统计，保留现有排序")
        return 0

    fresh, attempted, succeeded = collect_metrics(plugins, token, fetch)
    if attempted > 0 and succeeded == 0:
        error("所有仓库统计抓取失败，保留现有 stats.json")
        return 1

    repositories = {
        plugin["id"]: "/".join(repository).lower()
        for plugin in plugins if isinstance(plugin.get("id"), str)
        and (repository := parse_repository(plugin.get("repository"))) is not None
    }
    previous_state = previous.get("state", {})
    previous_samples = previous_state.get("samples", {})
    previous_metrics = previous_state.get("metrics", {})
    samples = update_samples(repositories, fresh, previous_samples, now)
    scores = trend_scores(samples, now.date())
    periods, priorities, recommendation = plan_recommendations(scores, previous_state.get("recommendation", {}), now)
    generated_at = format_iso(now)
    document = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "periods": periods,
        "plugins": {
            plugin_id: {"repository": repository, "score": scores[plugin_id], "recommendation": priorities[plugin_id]}
            for plugin_id, repository in repositories.items()
        },
    }
    if dry_run:
        print(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    metrics = {}
    for plugin_id, repository in repositories.items():
        if plugin_id in fresh:
            metrics[plugin_id] = fresh[plugin_id]["metrics"]
        elif previous_samples.get(plugin_id, {}).get("repository") == repository:
            metrics[plugin_id] = previous_metrics[plugin_id]
        else:
            metrics[plugin_id] = {"stars": None, "downloads": None, "released_at": None}
    state_document = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "state": {"samples": samples, "metrics": metrics, "recommendation": recommendation},
    }
    write_atomic(output_path, document)
    write_atomic(state_path, state_document)
    print(f"已更新 {output_path.name} 和 {state_path.name}: {len(repositories)} 个插件")
    return 0


def main():
    parser = argparse.ArgumentParser(description="生成插件趋势与推荐排序")
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--state", type=Path, help="采集状态文件，默认与输出同目录的 stats-state.json")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN"))
    parser.add_argument("--now", help="ISO 8601 时间，仅用于本地调试")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    now = None
    if args.now:
        now = parse_iso(args.now)
        if now is None:
            parser.error("--now 必须是 ISO 8601 时间")

    try:
        return run(args.index, args.output, args.token, now, args.dry_run, state_path=args.state)
    except RateLimitError as exc:
        error(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
