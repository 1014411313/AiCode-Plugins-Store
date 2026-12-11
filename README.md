# AiCode 插件索引

## 概述

本仓库的 `main` 分支维护 `index.json`，用于描述可用插件及其发布信息。GitHub Actions 每天北京时间 04:00 采集公开数据，把最新榜单 `stats.json` 和采集状态 `stats-state.json` 一起发布到 `data` 分支。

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
- `scripts/update_stats.py`：采集下载量、计算趋势和推荐，分别生成榜单和采集状态。
- `scripts/test_update_stats.py`：统计脚本的单元测试。
- `scripts/validate_index.py`：本地与 CI 共用的校验脚本。
- `.github/workflows/validate-index.yml`：推送到 `main` 或提交 PR 时自动校验。
- `.github/workflows/update-stats.yml`：从 `main` 运行，读回上一次采集状态，再将两份数据文件写入同一个快照提交。`data` 只保留最新的一次快照。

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
| `schema_version` | integer | 排行格式版本，固定为 `3` |
| `generated_at` | string | 采样时间，UTC ISO 8601（如 `2026-12-11T20:00:00Z`） |
| `periods` | array | 本榜单剩余的 1–4 个时段，按 `starts_at` 升序；各含时段 UTC 开始时间和有序的 0–4 个 `recommendations` 插件 ID |
| `plugins` | object | 以插件 `id` 为键的排行条目 |

### 插件条目

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `score` | number \| null | 非负趋势分；窗口内没有有效下载增量时为 `null` |
| `repository` | string | GitHub `owner/repo`（小写），用于识别同 ID 更换源码仓库后的旧榜单 |
| `recommendation` | array | 各时段的推荐优先级（百万分之一为单位的有符号整数）；按 `periods` 一一对应 |

`stats-state.json` 单独保存采集计数、下载增量和推荐续算状态，只供工作流下一次采集使用。App 不下载这份文件。

### 趋势与推荐

```text
日信号 = ln(1 + 当日新增下载量)
趋势分 = 0.7 × 最近 7 天的日均信号 + 0.3 × 最近 28 天的日均信号
```

- 每个插件按 GitHub Release 资产 ID 比较相邻 UTC 日、采样间隔约一天的计数。首次采样只记基线；删除旧资产、缺采日或计数回退不会变成下载突增。只有在采样间隔内新发布的资产才可从零计入。下载量会包含 CI、镜像和重复下载，不等于真实安装数。
- 缺失日用该来源同日的中位信号补齐；整天无可比数据时用窗口内可比样本的中位信号。历史累计下载、仓库星标、发版时间都不参与评分。
- 热榜超过 10 项时，前 10 项通常最多有 6 个趋势位，推荐位安排在第 3、5、7、9 名。热榜不超过 10 项时，不设推荐位；有趋势分的插件按分排序并标为「趋势」，无分的排在后面。
- 「趋势」和「推荐」徽标只在热榜原榜前 10 中标记实际入选趋势位或推荐位的插件。补入空位的普通条目不打标，搜索时也按原榜名次显示徽标。
- 未获趋势位的插件按推荐权重分配份额。无趋势分与最低百分位共享基础权重 1.2；有分时按趋势百分位从 1.2 线性加到 2.0，并列取平均百分位；有分项不足两项时均用基础权重。每段累加应得推荐份额，推荐一次扣 1；优先补足份额缺口。首次上架且尚未进入热榜前 10 的插件，头 7 天有一次首曝加成，只用于推荐位的选择。
- 每天采集一次，发布北京时间 04:00、10:00、16:00、22:00 的时段榜单。推荐位每 6 小时更新一次。同一时段、同一批索引和榜单快照的结果一致。
- AiCode 合并多来源时，先按来源优先级去重：内置来源优先，自定义来源按配置顺序。再按保留条目的 `score` 取趋势位，按同一时段的 `recommendation` 分配推荐位。自定义源请使用相同的趋势分和推荐口径。
- 个别仓库采样失败时沿用其上次统计，本日增量视为缺失；全部采样失败或触发 GitHub API 限流时保留上次快照。

### 本地运行

首次采集只建立基线，下一次有效采集才会产出趋势分。本地榜单和采集状态不随 `main` 提交。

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
- 榜单与采集状态由工作流发布；上架 PR 只改 `index.json`，包含其它文件新增、删除、重命名或修改的 PR 会被直接拒绝。
- 索引中出现的每种语言文本必须与包内清单一致；索引未覆盖的语言只给出警告。
- 提交前可在本地运行 `python3 scripts/validate_index.py`，需要先安装依赖：`python3 -m pip install jsonschema`。
