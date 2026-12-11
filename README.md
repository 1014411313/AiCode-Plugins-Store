# AiCode 插件索引

## 概述

本仓库的 `main` 分支维护 `index.json`，用于描述可用插件及其发布信息。GitHub Actions 每天北京时间 04:00 采集公开数据，把最新排行快照 `stats.json` 发布到 `data` 分支。

插件源码与安装包不存放在本仓库。插件可以分别维护在独立仓库，也可以由多个插件共享一个 GitHub monorepo；每个插件通过源码仓库的 Release 发布自己的安装包。

## 仓库结构

`main` 分支：

```text
.
├── index.json
├── schema/
│   └── index.schema.json
├── scripts/
│   ├── update_stats.py
│   ├── test_update_stats.py
│   └── validate_index.py
└── .github/
    └── workflows/
        ├── update-stats.yml
        └── validate-index.yml
```

- `index.json`：插件索引的唯一数据文件。
- `schema/index.schema.json`：索引的 JSON Schema，用于编辑器和校验工具检查格式。
- `scripts/update_stats.py`：抓取星标与下载量、生成 `stats.json` 的脚本。
- `scripts/test_update_stats.py`：统计脚本的单元测试。
- `scripts/validate_index.py`：本地与 CI 共用的校验脚本。
- `.github/workflows/validate-index.yml`：推送到 `main` 或提交 PR 时自动校验。
- `.github/workflows/update-stats.yml`：从 `main` 运行，读回上一次统计并发布 `data` 分支的 `stats.json`。`data` 只保留最新的一个快照提交。

## 索引格式

### 顶层字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `schema_version` | integer | 是 | 索引格式版本，当前固定为 `1` |
| `plugins` | array | 是 | 插件条目列表 |

### `plugins[]` 字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 是 | 插件唯一标识，必须与包内 `plugin.json` 的 `id` 一致，格式为 `发布者.插件名` |
| `name` | string \| object | 是 | 插件展示名称，可写成字符串或语言映射 |
| `description` | string \| object | 是 | 插件简介，可写成字符串或语言映射 |
| `author` | string | 是 | 发布者标识，必须与包内 `plugin.json` 的 `publisher` 一致 |
| `repository` | string | 是 | 插件源码仓库，必须为 GitHub 仓库地址；多个插件可以填写同一个仓库 |
| `logo` | string | 否 | 插件图标地址，必须为 https URL |
| `homepage` | string | 否 | 项目主页地址，必须为 https URL |
| `license` | string | 否 | 许可证标识，例如 `MIT` |
| `tags` | array | 否 | 分类标签；填写时 1–4 个且不可重复 |
| `version` | string | 否 | 当前版本，SemVer，不能以 `v` 开头；未填写时默认最新版 |
| `min_plugin_api_version` | string | 否 | 最低插件接口版本，SemVer 格式；与宿主实现的插件接口版本比较，未填写时不限 |

`min_app_version` 已废弃，App 不再读取；请改用 `min_plugin_api_version`。

`tags` 可选值：

`provider`、`tool`、`skill`、`agent`、`mcp`、`ui`、`integration`、`editor`、`other`。

### 本地化文本

`name` 与 `description` 可以写成两种形式：

- 单一字符串：对所有语言生效；
- 语言标签到文本的映射，可含 `default` 键：`{"default": "Demo Kit", "zh-CN": "演示套件"}`。

取值顺序：完整标签（`zh-CN`）→ 语言部分（`zh`）→ `default` → `en` → 第一项。标签统一为小写、`-` 分隔，`zh_CN` 与 `zh-cn` 视为同一个；标签必须是 `zh`、`zh-cn` 这类语言标签，最多 16 种。`name` 最多 120 字符且不允许换行，`description` 最多 2000 字符且允许换行。

## 示例

```json
{
  "schema_version": 1,
  "plugins": [
    {
      "id": "author-name.aicode-sample-plugin",
      "name": { "default": "AiCode Sample Plugin", "zh-CN": "AiCode 示例插件" },
      "description": { "default": "An AiCode sample plugin.", "zh-CN": "一个 AiCode 示例插件。" },
      "author": "author-name",
      "repository": "https://github.com/author-name/aicode-sample-plugin",
      "logo": "https://raw.githubusercontent.com/author-name/aicode-sample-plugin/main/logo.png",
      "homepage": "https://github.com/author-name/aicode-sample-plugin",
      "license": "MIT",
      "tags": ["tool"],
      "version": "1.0.0",
      "min_plugin_api_version": "1.1.0"
    }
  ]
}
```

## Release 规范

- 资产文件名为 `{id}_{version}.zip`；同一个 Release 或同一个仓库可以同时发布多个插件资产。

## 插件统计

`stats.json` 是可选的排行索引。对于通过 GitHub 原始文件地址配置的插件源，AiCode 从该索引仓库的 `data` 分支根目录读取 `stats.json`。官方和第三方使用相同规则；未提供有效快照的来源仍可浏览插件目录。快照有效期为 72 小时。

### 顶层字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | integer | 排行格式版本，固定为 `2` |
| `generated_at` | string | 生成时间，UTC ISO 8601（如 `2026-12-11T20:00:00Z`） |
| `order` | array | 插件 ID 的完整排序（含轮换位），ID 不重复 |
| `plugins` | object | 以插件 `id` 为键的统计条目 |
| `state` | object | 工作流续算状态：最近一次采样、近 28 日的增量及轮换队列，客户端忽略 |

### 插件条目

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `score` | number \| null | 非负趋势分；窗口内没有有效下载增量时为 `null` |
| `repository` | string | 可选的 GitHub `owner/repo`（小写），用于识别同 ID 更换源码仓库后的旧榜单 |
| `stars` | integer \| null | 仓库星标，仅供统计 |
| `downloads` | integer \| null | 最近 300 个 Release 中该插件 zip 资产的累计下载量，仅供统计 |
| `released_at` | string \| null | 最近匹配到的 Release 发布时间 |

### 趋势与轮换

```text
日信号 = ln(1 + 当日新增下载量)
趋势分 = 0.7 × 最近 7 天的日均信号 + 0.3 × 最近 28 天的日均信号
```

- 每个插件按 GitHub Release 资产 ID 比较相邻 UTC 日、采样间隔约一天的计数。首次采样只记基线；删除旧资产、缺采日或计数回退不会变成下载突增。只有在采样间隔内新发布的资产才可从零计入。下载量会包含 CI、镜像和重复下载，不等于真实安装数。
- 缺失日用该来源同日的中位信号补齐；整天无可比数据时用窗口内可比样本的中位信号。历史累计下载、仓库星标、发版时间都不参与评分。
- 每天取 8 个趋势位，第 4 和第 8 个位置留给等得最久、未入选趋势位的插件。本日前十一起移到轮换队尾。可展示插件不超过 10 个时全部直接按分值展示。同一 UTC 日重复执行不推进。
- AiCode 在「热榜」合并多来源时，先按来源优先级去重（内置来源优先，自定义来源按配置顺序），再用保留条目的 `score` 合并趋势位并在设备上重新轮换。自定义源请使用相同的趋势分口径，让分值可以比较。
- 个别仓库采样失败时沿用其上次统计，本日增量视为缺失；全部采样失败或触发 GitHub API 限流时保留上次快照。

### 本地运行

首次采集只建立基线，下一次有效采集才会产出趋势分。本地生成的 `stats.json` 用于调试，不随 `main` 提交。

```bash
GITHUB_TOKEN=... python3 scripts/update_stats.py --dry-run
python3 scripts/test_update_stats.py
```

## 维护约定

- 一个插件对应 `plugins` 数组中的一个对象；多个对象可以共享同一个 `repository`。
- 每个上架 PR 最多新增、更新或删除一个插件。即使多个插件共享源码仓库，也要分别提交 PR。
- 新增插件时将条目追加到 `plugins` 数组末尾；更新时保留原有 `id`。删除插件或更换源码仓库地址时，PR 作者必须是原仓库的个人所有者。请用源码仓库所有者的个人 GitHub 账号发起 PR；索引的 `author` 是插件发布者标识，不作为 GitHub 账号凭据。
- PR 会检查索引格式和 ID 唯一性；新增或更新条目会检查仓库归属、Release 资产，以及包内 `plugin.json` 的 `id`、`version`、`publisher`、`repository` 与 `name` / `description`。删除或更换仓库时还会检查原仓库归属。
- 更改 ID、组织仓库上架或代提交，请联系商店维护者处理。
- 推送到 `main` 或手动触发工作流时，执行全量索引校验。
- `stats.json` 由工作流自动生成，请勿在 PR 中手动修改；上架 PR 只改 `index.json`。
- 索引中出现的每种语言文本必须与包内清单一致；索引未覆盖的语言只给出警告。
- 提交前可在本地运行 `python3 scripts/validate_index.py`，需要先安装依赖：`python3 -m pip install jsonschema`。
