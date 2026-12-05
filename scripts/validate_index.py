#!/usr/bin/env python3
"""校验 index.json 的格式、仓库、Release 资产与包内清单。"""

import argparse
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "index.json"
DEFAULT_SCHEMA = ROOT / "schema" / "index.schema.json"
API = "https://api.github.com"
USER_AGENT = "aicode-plugin-index-validator"
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
DEFAULT_KEY = "default"

SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$"
)
REPOSITORY = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?$")

errors = []
warnings = []


def escape_annotation(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def error(message):
    errors.append(message)
    print(f"::error file=index.json::{escape_annotation(message)}")


def warning(message):
    warnings.append(message)
    print(f"::warning file=index.json::{escape_annotation(message)}")


def normalize_tag(tag):
    return tag.strip().lower().replace("_", "-")


def parse_localized(value):
    if isinstance(value, str):
        return {DEFAULT_KEY: value.strip()}
    if isinstance(value, dict):
        result = {}
        for tag, text in value.items():
            if not isinstance(text, str):
                return None
            result[normalize_tag(tag)] = text.strip()
        return result or None
    return None


def resolve_localized(values, tag):
    tag = normalize_tag(tag)
    language = tag.split("-")[0]
    for key in (tag, language, DEFAULT_KEY, "en"):
        if key in values:
            return values[key]
    return next(iter(values.values()))


def semver_key(version):
    match = SEMVER.match(version)
    if not match:
        return (0, 0, 0, 0, ())
    major, minor, patch, prerelease, _ = match.groups()
    if prerelease is None:
        return (int(major), int(minor), int(patch), 1, ())
    identifiers = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in prerelease.split(".")
    )
    return (int(major), int(minor), int(patch), 0, identifiers)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 字段重复: {key!r}")
        result[key] = value
    return result


def load_index(path):
    if not path.is_file():
        error(f"找不到 {path}")
        return None
    if path.stat().st_size > MAX_INDEX_BYTES:
        error(f"{path.name} 超过 2 MiB")
        return None
    try:
        index = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError) as exc:
        error(f"{path.name} 不是合法 JSON: {exc}")
        return None
    if not isinstance(index, dict):
        error(f"{path.name} 顶层必须是对象")
        return None
    plugins = index.get("plugins")
    if not isinstance(plugins, list):
        error(f"{path.name} 缺少 plugins 数组")
        return None
    return index


def validate_schema(index, schema_path):
    try:
        import jsonschema
    except ImportError:
        error("缺少 jsonschema 依赖，请运行 python3 -m pip install jsonschema")
        return
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        error(f"读取 {schema_path.name} 失败: {exc}")
        return
    validator = jsonschema.Draft202012Validator(schema)
    for issue in sorted(validator.iter_errors(index), key=lambda e: list(e.absolute_path)):
        path = "/".join(str(part) for part in issue.absolute_path) or "(root)"
        error(f"schema: {path}: {issue.message}")


def plugins_by_id(index, source):
    plugins = {}
    for plugin in index["plugins"]:
        plugin_id = plugin.get("id") if isinstance(plugin, dict) else None
        if not isinstance(plugin_id, str) or not plugin_id:
            error(f"{source}: 插件条目缺少合法 id")
        elif plugin_id in plugins:
            error(f"{source}: 插件 ID 重复: {plugin_id}")
        else:
            plugins[plugin_id] = plugin
    return plugins


def same_plugin(old, new):
    if old != new:
        return False
    # 客户端按字典的顺序选择回退语言。
    return all(
        not isinstance(new[field], dict) or list(old[field]) == list(new[field])
        for field in ("name", "description")
    )


def repository_key(entry):
    repository = parse_repository(entry.get("repository"))
    return tuple(part.lower() for part in repository) if repository else None


def changed_plugins(base, current):
    removed = [base[plugin_id] for plugin_id in sorted(base.keys() - current.keys())]
    changed = []
    for plugin_id, plugin in current.items():
        old = base.get(plugin_id)
        if old is not None and same_plugin(old, plugin):
            continue
        changed.append(plugin)
    total = len(removed) + len(changed)
    if total > 1:
        error(f"一个上架 PR 最多只能新增、更新或删除一个插件，本次涉及 {total} 个，请拆分 PR")
        return [], []
    if changed:
        plugin_id = changed[0]["id"]
        is_new = plugin_id not in base
        if is_new and plugin_id != next(reversed(current)):
            error(f"{plugin_id}: 新增插件必须添加到 plugins 数组末尾")
            return [], []
        print(f"{'新增' if is_new else '更新'}: {plugin_id}")
    elif removed:
        print(f"删除: {removed[0]['id']}")
    return changed, removed


def api_headers():
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def api_get(path):
    request = urllib.request.Request(f"{API}{path}", headers=api_headers())
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code == 403 and exc.headers.get("X-RateLimit-Remaining") == "0":
            raise RuntimeError("GitHub API 触发限流，请配置 GITHUB_TOKEN") from exc
        raise RuntimeError(f"GitHub API 返回 HTTP {exc.code}: {path}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API 请求失败: {path}: {exc.reason}") from exc


def parse_repository(url):
    if not isinstance(url, str):
        return None
    match = REPOSITORY.fullmatch(url)
    if not match:
        return None
    owner, repo = match.groups()
    repo = repo.removesuffix(".git")
    if owner in (".", "..") or repo in ("", ".", ".."):
        return None
    return owner, repo


def asset_name(plugin_id, version):
    return f"{plugin_id}_{version}.zip"


def asset_version(plugin_id, name):
    prefix = f"{plugin_id}_"
    if not name.startswith(prefix) or not name.endswith(".zip"):
        return None
    version = name[len(prefix) : -len(".zip")]
    if version.startswith("v") or not SEMVER.match(version):
        return None
    return version


def find_asset(releases, plugin):
    plugin_id = plugin.get("id")
    version = plugin.get("version")
    if version:
        expected = asset_name(plugin_id, version)
        for release in releases:
            if release.get("draft"):
                continue
            for asset in release.get("assets", []):
                if asset.get("name") == expected:
                    return asset, version
        return None, None
    candidates = []
    for release in releases:
        if release.get("draft"):
            continue
        for asset in release.get("assets", []):
            candidate = asset_version(plugin_id, asset.get("name", ""))
            if candidate:
                candidates.append((candidate, asset))
    if not candidates:
        return None, None
    version, asset = max(candidates, key=lambda item: semver_key(item[0]))
    return asset, version


def download_asset(asset, plugin_id):
    size = asset.get("size")
    if not isinstance(size, int) or size <= 0 or size > MAX_ARCHIVE_BYTES:
        error(f"{plugin_id}: Release 资产大小非法: {size}")
        return None
    url = asset.get("browser_download_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        error(f"{plugin_id}: Release 资产缺少 https 下载地址")
        return None
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read(MAX_ARCHIVE_BYTES + 1)
    except urllib.error.URLError as exc:
        error(f"{plugin_id}: 下载 Release 资产失败: {exc}")
        return None
    if len(data) > MAX_ARCHIVE_BYTES:
        error(f"{plugin_id}: Release 资产超过 16 MiB")
        return None
    return data


def read_manifest(data, plugin_id):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            try:
                info = archive.getinfo("plugin.json")
            except KeyError:
                error(f"{plugin_id}: ZIP 根目录缺少 plugin.json")
                return None
            if info.file_size > MAX_MANIFEST_BYTES:
                error(f"{plugin_id}: plugin.json 超过 1 MiB")
                return None
            return json.loads(archive.read(info).decode("utf-8"))
    except (zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError) as exc:
        error(f"{plugin_id}: 读取 plugin.json 失败: {exc}")
        return None


def check_localized(plugin_id, field, index_value, manifest_value):
    index_text = parse_localized(index_value)
    manifest_text = parse_localized(manifest_value)
    if index_text is None:
        error(f"{plugin_id}: 索引 {field} 不是字符串或语言映射")
        return
    if manifest_text is None:
        error(f"{plugin_id}: 包内 {field} 不是字符串或语言映射")
        return
    for tag, text in index_text.items():
        actual = resolve_localized(manifest_text, tag)
        if actual != text:
            error(
                f"{plugin_id}: {field} 的 {tag} 文本与包内不一致: "
                f"索引={text!r} 包内={actual!r}"
            )
    missing = sorted(set(manifest_text) - set(index_text))
    if missing:
        warning(f"{plugin_id}: 索引 {field} 未覆盖包内语言: {', '.join(missing)}")


def check_manifest(plugin, manifest, version):
    plugin_id = plugin["id"]
    if not isinstance(manifest, dict):
        error(f"{plugin_id}: 包内 plugin.json 顶层必须是对象")
        return
    checks = (
        ("id", manifest.get("id"), plugin.get("id")),
        ("version", manifest.get("version"), version),
        ("publisher", manifest.get("publisher"), plugin.get("author")),
        ("repository", manifest.get("repository"), plugin.get("repository")),
    )
    for field, actual, expected in checks:
        if actual != expected:
            error(
                f"{plugin_id}: 包内 {field}={actual!r} 与索引 {expected!r} 不一致"
            )
    check_localized(plugin_id, "name", plugin.get("name"), manifest.get("name"))
    check_localized(
        plugin_id, "description", plugin.get("description"), manifest.get("description")
    )


def check_previous_repository_owner(plugin, pr_author_id):
    if pr_author_id is None:
        return
    plugin_id = plugin.get("id")
    repository = parse_repository(plugin.get("repository"))
    if repository is None:
        error(f"{plugin_id}: 原 repository 不是 GitHub 仓库地址")
        return
    owner, repo = repository
    try:
        repository_info = api_get(f"/repos/{owner}/{repo}")
    except RuntimeError as exc:
        error(f"{plugin_id}: {exc}")
        return
    if not isinstance(repository_info, dict):
        error(f"{plugin_id}: 原仓库 {owner}/{repo} 不存在或不可访问")
        return
    repository_owner = repository_info.get("owner") or {}
    if repository_owner.get("type") != "User" or repository_owner.get("id") != pr_author_id:
        error(f"{plugin_id}: PR 作者必须是原仓库 {owner}/{repo} 的个人仓库所有者")


def check_plugin(plugin, pr_author_id=None):
    plugin_id = plugin.get("id")
    if not isinstance(plugin_id, str) or not plugin_id:
        error("插件条目缺少合法 id")
        return
    version = plugin.get("version")
    if version is not None and not isinstance(version, str):
        error(f"{plugin_id}: version 必须是字符串")
        return
    repository = parse_repository(plugin.get("repository"))
    if repository is None:
        error(f"{plugin_id}: repository 不是 GitHub 仓库地址")
        return
    owner, repo = repository
    try:
        repository_info = api_get(f"/repos/{owner}/{repo}")
        if repository_info is None:
            error(f"{plugin_id}: {owner}/{repo} 仓库不存在或不可访问")
            return
        if pr_author_id is not None:
            repository_owner = repository_info.get("owner") or {}
            if repository_owner.get("type") != "User" or repository_owner.get("id") != pr_author_id:
                error(f"{plugin_id}: PR 作者必须是 {owner}/{repo} 的个人仓库所有者")
                return
            full_name = repository_info.get("full_name", f"{owner}/{repo}")
            if full_name.lower() != f"{owner}/{repo}".lower():
                error(
                    f"{plugin_id}: 仓库已迁移或更名，请在本次 PR 中将 repository 更新为 "
                    f"https://github.com/{full_name}"
                )
                return
        if version:
            releases = api_get(f"/repos/{owner}/{repo}/releases?per_page=100")
            releases = releases if isinstance(releases, list) else []
        else:
            latest = api_get(f"/repos/{owner}/{repo}/releases/latest")
            releases = [latest] if isinstance(latest, dict) else []
        asset, resolved_version = find_asset(releases, plugin)
        if asset is None:
            expected = (
                asset_name(plugin_id, version)
                if version
                else f"{plugin_id}_*.zip"
            )
            error(f"{plugin_id}: 未找到 Release 资产 {expected}")
            return
        data = download_asset(asset, plugin_id)
        if data is None:
            return
        manifest = read_manifest(data, plugin_id)
        if manifest is None:
            return
        before = len(errors)
        check_manifest(plugin, manifest, resolved_version)
        if len(errors) == before:
            print(f"OK: {plugin_id} {resolved_version}")
    except RuntimeError as exc:
        error(f"{plugin_id}: {exc}")


def validate_index(index_path, schema_path, base_path, pr_author_id):
    index = load_index(index_path)
    if index is None:
        return 0
    validate_schema(index, schema_path)
    current = plugins_by_id(index, "索引")
    base = load_index(base_path) if base_path is not None else None
    if errors:
        return 0
    if base is not None:
        base_plugins = plugins_by_id(base, "目标分支索引")
        if errors:
            return 0
        plugins, removed = changed_plugins(base_plugins, current)
        if errors:
            return 0
        for old in removed:
            check_previous_repository_owner(old, pr_author_id)
        for plugin in plugins:
            old = base_plugins.get(plugin["id"])
            if old is not None and repository_key(old) != repository_key(plugin):
                check_previous_repository_owner(old, pr_author_id)
        if errors:
            return 0
    else:
        plugins, removed = list(current.values()), []
    for plugin in plugins:
        check_plugin(plugin, pr_author_id)
    return len(plugins) + len(removed)


def main():
    parser = argparse.ArgumentParser(description="校验 AiCode 插件索引")
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--base-index", type=Path, help="PR 目标分支的索引文件")
    parser.add_argument("--pr-author-id", type=int, help="GitHub 事件中的 PR 作者账号 ID")
    args = parser.parse_args()
    if (args.base_index is None) != (args.pr_author_id is None):
        parser.error("--base-index 和 --pr-author-id 必须一起使用")
    if args.pr_author_id is not None and args.pr_author_id <= 0:
        parser.error("--pr-author-id 必须是正整数")

    count = validate_index(args.index, args.schema, args.base_index, args.pr_author_id)

    print()
    if warnings:
        print(f"警告 {len(warnings)} 条")
    if errors:
        print(f"发现 {len(errors)} 个错误")
        return 1
    if args.base_index is not None:
        print(f"PR 索引校验通过，验证 {count} 个新增、更新或删除的插件")
    else:
        print(f"索引校验通过，共 {count} 个插件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
