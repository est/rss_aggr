# RSS Aggregator

把一堆 RSS 源变成可以长期保存、按天浏览、按 feed 聚合的 Markdown 归档。

它做四件事：

1. 抓取 RSS；
2. 把文章 HTML 清洗成 Markdown，永久保存；
3. 可选地用 AI 分类/打分；
4. 生成每日静态页面、每 feed 的轻量 HTML（JS 读 JSON，再按 Range 拉正文）和 JSON Feed。

> feed 提供的正文（多数情况下是清洗后的 Markdown，也可能是摘要）会进入 `data` 分支的 git；AI 只是增强，不是必需品，且默认关闭（`config.toml` 的 `[ai] enabled = false`）。关闭时 `--classify` 是 no-op：文章仍然输出标题和链接，只是没有分类、摘要和评分，也不会产生分类器 warning/error。

## 先理解三个概念

先说结论：**`archive/`、`feeds/` 这些是工作区里的相对路径；它们的持久化位置是 `data` 分支上的同名路径，不在 `main`。Actions cache 只是这些路径的热副本。**

| 概念 | 工作区路径（真实文件） | 持久化在哪 | 谁写 | 丢了会怎样 |
|------|------------------------|------------|------|------------|
| 归档 | `archive/YYYY/MM/DD.md` | `data` 分支 | `--fetch` | 不能丢，事实来源 |
| 每 feed 索引 | `feeds/<feed_id>.jsonl` | `data` 分支 | `--fetch` / `--classify` | 可从 archive 补回 / 重建（全量重建会丢 annotation） |
| feed 状态 | `feed_state.json` | `data` 分支 | `--fetch` / `src.feed_state` | 可从 `data` 上一份快照恢复；缺失会重新抓取并重建失败计数 |
| 文章状态 | `article_state.json`（`{"v":1,"articles":[...]}`；`pending` / `classified` / `skipped` / `unclassified`、attempts、归档坐标、`indexed`） | `data` 分支 | `--fetch` / `--classify` / `--cleanup` | 可从 `data` 上一份快照恢复；缺失会强制重抓窗口 |
| 运行报告 | `status.json` | 不持久化（仅工作区当轮） | `--report` / `--check` | 可随时重新生成 |
| 热缓存 | `.runtime/`（CI 内部） | Actions cache | workflow | 能丢，丢了从 `data` 冷启动 |
| 人工摘要（遗留） | `output/` | 仅工作区；不再进 cache/data（旧 `data` 残留下一份快照删除） | `--classify`（仅 AI 开启时）/ `--report` | 能丢，不是归档，也不参与去重 |
| 对外站点 | `_site/` | Pages artifact | `src.render` | 能随时重建 |

- **archive**：按文章发布日期（UTC）写入 `archive/YYYY/MM/DD.md`，append-only，永不修改已有字节。
- **feeds**：`feeds/<feed_id>.jsonl`，按 feed 聚合；用字节 offset 指向 archive。
- **data 分支**：持久化 `archive/`、`feeds/`、`feed_state.json`、`article_state.json`；分支根目录下就是这些路径。
- **Actions cache**：只用于加速，不是唯一真相；cache 可能比 `data` 新。
- **main 分支**：只有代码、配置和文档；本地运行时数据被 `.gitignore` 忽略，本地跑完也不会自动推 `data`。

> 注意：`feeds.toml` 是订阅源清单（在 `main`），`feeds/` 是每 feed 的索引目录（在 `data`），两者不是一回事。

`output/` 是给人看的遗留摘要表格，派生自文章状态和分类结果；**安全删除**，不再参与 fetch/classify 的去重，也不再进入 Actions cache 或新快照（旧 `data` 的残留会在下一份快照删除）。给其他系统消费请读渲染后的 JSON Feed（`_site/feeds/<id>.json`）；JSON 里只有元数据、摘要和归档坐标（`_archive`），没有全文。全文在 `archive/YYYY/MM/DD.md` 和每日页面里；per-feed 页面会按坐标对 `_site/archive/YYYY/MM/DD.md` 发 HTTP Range 请求，只取需要的那一段。不要直接依赖 `data` 分支的文件布局。

页面上的每篇文章都是一个 `<details>` 折叠块：标题就是折叠把手，正文默认收起，点标题展开；每日页还有 “Expand all / Collapse all”。per-feed 页面的正文在展开那一条时才去请求。

完整的“概念 → 路径/分支 → 运行流程”对照见 [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md)。

## 快速开始（本地）

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 可选：启用 Claude provider 或原文回抓时才需要
# pip install -r requirements-optional.txt

# 可选：配置 AI（同时在 config.toml 设 [ai] enabled = true）
export OPENAI_API_KEY=sk-...

# 抓取 + 分类 + 清理
python -m src.main

# 生成静态站点（feeds.toml 提供当前显示 title/site）
python -m src.render --site _site --archive archive --feeds feeds --feed-config feeds.toml
```

per-feed 页面通过 `fetch` 加载 JSON 和 Markdown 片段，需要通过 HTTP 打开（GitHub Pages 或本地静态服务器）；直接 `file://` 打开会加载失败。

也可以按步骤运行：

```bash
python -m src.main --sync       # 同步 sources.toml 里的外部源列表
python -m src.main --fetch      # 抓 RSS，写 archive/、feeds/、article_state.json、feed_state.json
python -m src.main --classify   # AI 分类（默认 no-op）；写 output/ 和 feed annotation
python -m src.main --curate     # 确定性隐藏归档里的垃圾/预览/导航页（append-only skip annotation）
python -m src.main --cleanup    # 清理过期 article_state（done 1 天；pending/failed 按 keep_days）
python -m src.main --report     # 生成 status.json 派生报告（不进 data/cache）
python -m src.main --check      # 检查运行时契约
```

本地生成的文件都在 `.gitignore` 里，不会进 `main`：

```text
archive/        永久归档
feeds/          per-feed JSONL 索引
output/         人工摘要（派生，可删）
_site/          渲染结果
feed_state.json 每 feed 运行状态
article_state.json  {"v":1,"articles":[...]} 文章处理状态
status.json     派生报告（可删，不进 data/cache）
```

## 配置

主要看三个文件：

| 文件 | 作用 |
|------|------|
| `config.toml` | AI、抓取、过滤、限制 |
| `feeds.toml` | 具体订阅源，按分类组织 |
| `sources.toml` | 外部 OPML/TOML 源列表，`--sync` 会合并进 `feeds.toml` |

- `feeds.toml` 里的 URL 按 canonical URL 去重（http/https、www、尾斜杠等），**第一次出现的条目胜出**；`--sync` 也会清理 canonical 重复项。
- 要永久停止一个 feed，保留条目并设 `skip = true`，不要直接删除；直接删除的 URL 只要还在 `sources.toml` 里，下一次 `--sync` 会把它加回来。
- `--sync` 会拒绝非 http(s)/内网地址；源站抓取或解析失败会让本次同步失败，单个非法 feed URL 只记 warning 并跳过。

存储布局固定为工作区根目录下的 `archive/`、`feeds/`、`output/`（`src/paths.py`）。`config.toml` 里不再有 `[storage]` 覆盖；写了会被拒绝启动。

`config.toml` 常用项：

```toml
[ai]
enabled = false           # 默认关闭；关闭时 --classify 为 no-op
provider = "custom"       # 仅 enabled = true 时生效
model = "mimo-v2.5-free"
base_url = "https://opencode.ai/zen/v1"

[fetch]
timeout_seconds = 15
keep_days = 14
max_workers = 10
# 短正文回抓原文：off | short（只处理正文小于阈值的条目）| always
full_text_mode = "off"
full_text_min_chars = 500
full_text_timeout_seconds = 10
full_text_max_per_feed = 3

[filter]
skip_titles = ["周报", "newsletter", "weekly digest"]
# 正则标题过滤（大小写不敏感）；fetch 与 --curate 都会使用
skip_title_patterns = []
skip_prompt = "如果是新闻汇总、链接合集、个人日记，category 设为 skip"
# 如果 feed 只输出短摘要，连续 N 篇短正文后自动停用该源
skip_no_full_text = true
min_full_text_chars = 500
no_full_text_after = 5
# 确定性入库过滤（不依赖 AI）：空正文、导航/归档/搜索页、图片或纯链接存根、
# 阅读全文/会员预览、结构化日报/简报、严格链接合集；不会仅凭字数隐藏短笔记
quality_filter = true
skip_link_roundups = true
# 新条目连续 N 条全部被质量过滤后隔离该源（有合格条目会清零）
quality_reject_after = 5
# 保守的模板化源隔离：单轮 >=N 篇、模板标题占比达标，且全部匿名或短正文；
# 连续 template_feed_after 轮命中后隔离（可用 --forget 恢复）
template_feed_filter = true
template_feed_min_articles = 5
template_feed_min_ratio = 0.6
template_feed_after = 2

[limits]
max_feeds = 2000          # 每轮最多尝试多少个源（需覆盖到期的活跃源）
max_articles = 200        # 每轮最多分类多少篇
max_entries_per_feed = 50 # 单个源每轮最多取多少篇
max_backlog = 5000        # pending+failed 超过这个数 --check 失败（AI 关闭时只计 failed）
fetch_deadline_seconds = 1800 # 单轮 fetch 调度预算，避免最坏情况撞上 60 分钟 job 上限
```

单篇 feed 的过滤规则可以直接写：

```toml
[[category.feed]]
title = "example"
url = "https://example.com/rss.xml"
site = "https://example.com"
skip_prompt = "标题以 TIL 开头就设为 skip"
# 单源标题过滤：子串 + 正则（与全局规则叠加）
skip_titles = ["广告", "sponsored"]
skip_title_patterns = ["^AD:", "^Promo\\s"]
```

## 归档长什么样

`archive/2026/11/01.md` 由一条条记录追加而成：

```markdown
<!-- rss-aggr:article v1
{"v":1,"guid":"...","feed_id":"...","body_len":1234,"body_sha256":"...", ...}
-->
这里是清洗后的 Markdown 正文。
<!-- /rss-aggr -->
```

- `body_len` 是 UTF-8 字节数，用来精确切分正文。
- 正文里出现 `<!--`、`-->`、代码块都不会破坏解析。
- 记录 append-only；只有运行中断留下的“未完成尾巴”可以修复。
- 文件按 LF 固定，偏移量在 checkout 后仍然有效。

每个 feed 对应一个 `feeds/<feed_id>.jsonl`：

```json
{"v":1,"kind":"feed","feed_id":"...","feed_url":"...","title":"Example"}
{"v":1,"kind":"article","file":"archive/2026/11/01.md","offset":0,"length":1450,"guid":"...","link":"...","title":"..."}
{"v":1,"kind":"annotation","guid":"...","category":"Tech","summary":"...","score":8}
```

- article 记录负责“这篇文章在哪”。
- annotation 记录负责“AI 怎么评价”，最新一条胜出。
- 索引是派生数据，坏了可以从 archive 补回或重建；`--repair-indexes` 只补缺失记录、保留 annotation，`--rebuild-indexes` 会丢 annotation。
- 分类时先追加 annotation，再写 `output/`，最后才标记 `classified`；annotation 写入失败的行保持 `pending`（带 `annotation_error`）并在下一轮重试，不会提交 `classified` 状态，也不会为它写 `output/` 行。
- AI 判定为 `skip` 的文章会追加一条 `category=skip` 的 annotation；渲染每日页、feed JSON 和 Range 用的 Markdown 副本时会隐藏它，archive 本身仍保留。
- feed header 里的 title/site 是历史值；`src.render` 默认用 `feeds.toml` 当前配置覆盖显示，不回写 append-only 的 JSONL。新文章用新配置，历史归档记录保留历史元数据。

## Feed 汇总页

`src.render` 会额外生成一个派生的 Feed 汇总页（不修改 `archive/` / `feeds/` / `data` 分支）：

```text
_site/feeds-summary.html      搜索、筛选、排序的表格页面
_site/feed-summary.json       页面数据（也可供其他程序读取）
_site/assets/feed-summary.js  前端脚本（原生 JS，无外部依赖）
```

数据来源与口径：

- `feeds.toml`：标题、分类、站点、RSS 地址、`skip`、`priority`
- `feed_state.json`：`disabled` / `disabled_reason` / `error_kind`、失败次数、`last_ok`、`is_aggregator`
- `feeds/*.jsonl`：每源文章数、7d/30d 篇数、隐藏文章数、最早/最晚发布时间、作者、文章链接域名
- `archive/` 正文：按 prose 字符数启发式判断全文/摘要（阈值 500，与质量审计一致）
- 可选 `.whois-cache.json`：站点域名注册时间 / 年龄；共享托管平台单独标记，不当作博客年龄
- 可选 `blog_birthdays.json`：只读站点探测得到的「最早可考文章日期」（博客生日）、置信度、方法、证据链接

页面字段包括：

- 状态：手动 `skip`、自动 disabled + 原因、失败中、从未抓取；同时汇总全站文章数、去重数、可见/隐藏数
- 文章量：总篇数、近 7/30 天、隐藏数、已知最早文章时间、估算每月篇数（`归档篇数 / 最早文章至今月数`，不足 1 个月按 1 个月计）
- 博客生日：站点探测得到的已知最早文章日期、约合年数、置信度（high / medium / low）、方法名与证据链接；可用「Birthday known」筛选。
  这是内容证据（发布者 API、带日期的 sitemap、验证过的 lastmod、归档列表），不是 WHOIS 注册时间；详见 `docs/blog-birthday.md`
- 全文 RSS：全文 / 混合 / 摘要 / 样本不足 / 未知（按正文长度分布 + `no_full_text` 禁用状态推断）
- 多作者：已知作者数；只统计 feed 实际暴露的 `author`，缺失显示 Unknown（TODO：更完整的作者采集）
- 聚合源：`feed_state.is_aggregator` + 文章外链域名占比
- RSS 地址与文章地址：分别展示 RSS 地址、站点地址、文章主域名，以及是否同域/跨域比例；文章链接按同源最长公共前缀压缩并加省略号，完整地址保留在链接 `title` 中
- 域名年龄：已知 / Unknown（TODO：等 WHOIS 缓存补齐）/ 共享托管；共享同一注册域名的多个独立站点（如 `*.eu.org`、`*.sol.build`）显示 Shared domain 并隐藏 WHOIS 年龄，缓存数据保留不删
- favicon：Google S2（`https://www.google.com/s2/favicons?domain=...`），加载失败时保留首字母兜底

域名年龄与 `collect.yml` 的衔接：

- `collect.yml` 渲染前 restore 前缀为 `whois-cache-` 的 Actions cache（`domain-audit.yml` 保存），用
  `--whois-cache .whois-cache.json` 传给 `src.render`；缓存不存在时页面正常渲染，年龄显示 Unknown。
- `domain-audit.yml` 每周额外运行 `src.domain_audit --feeds-config feeds.toml --site-domain-limit 150`，
  优先查询未查询过 / 最久未更新的配置站点域名，逐步补齐 1900+ 源的 WHOIS 缓存；
  共享托管后缀直接缓存为 `skipped`，不发网络请求。
- 本地预览：先运行 fetch/或已有 `feeds/`、`archive/`、`feed_state.json`，再
  `python -m src.render --site _site --archive archive --feeds feeds --feed-config feeds.toml --feed-state feed_state.json --whois-cache .whois-cache.json --birthdays blog_birthdays.json`
  （后四个参数有同名默认值；`--whois-cache ''` / `--birthdays ''` 可关闭）。

博客生日数据与 `collect.yml` 的衔接：

- 探测是独立的只读步骤，不在每轮采集中执行；结果压缩后提交为 `blog_birthdays.json`，由 `src.render` 直接读取。
- 需要刷新时本地运行（只发 GET/HEAD，不写 archive/data）：
  `python -m src.blog_birthday --feeds-config feeds.toml --workers 24 --timeout 5 --out /tmp/birthdays.md --json-out /tmp/birthdays.json --compact-out blog_birthdays.json`
- 文件缺失或格式错误时页面正常渲染，博客生日列显示 `—`；未解析的站点不写入该文件。

## 分支模型

只有两个长期分支：

| 分支 | 内容 | 谁写 |
|------|------|------|
| `main` | 代码、配置、文档、workflow | 人 + `sync-feeds` |
| `data` | `archive/`、`feeds/`、`feed_state.json`、`article_state.json`、`.gitattributes`（旧快照可能残留 `output/`，下一份快照会删除） | 采集 workflow，距最近 `data: snapshot` ≥20 小时一次普通 commit |

- `data` 是永久归档；`archive/` 和 `feeds/` 只追加。
- `feed_state.json`（每 feed 的 `last_ok` / `last_attempt` / 失败计数 / `disabled` / `retry_at` / ETag / `is_aggregator` / `short_content_streak`，以及顶层 `last_fetch` / `last_classify`）和 `article_state.json` 每轮整体替换。
- `status.json` 是 `--report` / `--check` 现算的派生报告，不写入 `data`，也不进 cache；部署时复制为站点上的 `_site/health.json`。
- Actions cache 保存 `feed_state.json`、`article_state.json`、`archive/`、`feeds/`；不含 `status.json` 和 `output/`。cache key 为 `rss-runtime-<run_id>-<run_attempt>`，重跑不会命中失败尝试的精确 key。
- `output/` 是遗留派生摘要；新快照不写入、cache 不保存，并会删除旧快照残留的 `output/`。
- `data` 快照节奏按最近的 `data: snapshot ...` commit 计算（约 20 小时）；人工 commit 不会重置计时。`data` 上带 `.gitattributes` 固定 `archive/**/*.md` 和 `feeds/*.jsonl` 的 LF。
- `state.json` / `articles.json` 只是迁移期旧名：loader 仍能 fallback 读取，`python -m src.migrate_state` 会拆分，下一份 `data` 快照会删除。
- 每轮 `--fetch` 会按 `feeds.toml` 清理 `feed_state.json` 中已移除的 feed；`skip = true` 的条目会保留。被移除后重新加回的 URL 从干净状态开始。
- **不需要 `gh-pages`**：GitHub Pages 直接从 Actions artifact 部署。
- 旧仓库迁移完成后应删除 `gh-pages`；`src/archive.py` / `scripts/migrate_branches.sh` 等 legacy 工具已移除。

## GitHub Actions

| Workflow | 触发 | 做什么 |
|----------|------|--------|
| `collect.yml` | 每 6 小时 + 手动 | 恢复 cache/data → 抓取 → 清洗归档 → AI 分类（默认 no-op）→ 确定性清理历史垃圾（`--curate`）→ 清理 → 报告 → 渲染 → 校验契约（结果写入 health.json）→ 发布 health.json/部署 Pages → 失败时标红 → 保存 cache → 约每 20 小时一次 data 快照 |
| `sync-feeds.yml` | 每周一 + 手动 | 跑 lint/test 后同步外部源列表，只提交 `feeds.toml`（有源错误时不写文件） |
| `domain-audit.yml` | 每周一 + 手动 | 从 `data` 分支读取归档，WHOIS/RDAP 查域名注册时间并输出域名年龄质量审计报告（artifact + summary，缓存 `.whois-cache.json`） |
| `ci.yml` | push main / PR | 运行 ruff + pytest，避免未测试改动进入 main |

首次运行如果没有 `data` 分支（或 `data` 只有 ADR-016 布局）：

1. 从 `data` 恢复或从空状态启动（工作流不再读取旧 `gh-pages` 的 state/articles/output）；
2. 运行 `python -m src.migrate_state` 把 legacy `state.json` / `articles.json` 拆成 `feed_state.json` / `article_state.json`；
3. 如果 cache 或 `data` 里仍有 raw `articles.json` / `article_state.json` 正文，用 `src.backfill` 清洗后写入新的 `archive/` 和 `feeds/`；
4. 都没有正文时设置 `RSS_FORCE_FETCH=1` 重新抓取 14 天窗口；
5. 成功后创建/更新含 `archive/`、`feeds/`、`feed_state.json`、`article_state.json` 的 `data` 分支；确认页面正常后删除旧 `gh-pages`：

```bash
git push origin --delete gh-pages
```

> GitHub Pages 的 Source 需要设置为 **GitHub Actions**。这里不使用 Jekyll。

## 手动迁移旧数据

如果不想等 workflow 自动回填：

### 1. 迁移状态文件（legacy）

旧工作区可能只有 `state.json` / `articles.json`。loader 仍会 fallback，但建议显式拆分：

```bash
python -m src.migrate_state
# 迁移后删除旧文件：
python -m src.migrate_state --remove-legacy
```

结果写入 `feed_state.json` 和 `article_state.json`；下一份 `data` 快照会移除旧文件。

### 2. 回填旧的 raw 正文

```bash
python -m src.backfill \
  --articles OLD_ARTICLES_JSON \
  --root . \
  --feeds feeds \
  --out article_state.json
```

或者用包装脚本：

```bash
scripts/backfill_archive.sh OLD_ARTICLES_JSON --out article_state.json
```

`--articles` 读取 legacy 的 bare JSON 数组（如果拿到 `{"v":1,"articles":[...]}`，先取出 `articles` 再传入；CI 会自动做这一步）。

回填会：

- 把 raw HTML 清洗成 Markdown；
- 写入 `archive/YYYY/MM/DD.md`；
- 创建/扩展 `feeds/<feed_id>.jsonl`；
- 输出 metadata-only 的 `article_state.json`（versioned object：`{"v":1,"articles":[...]}`）。

旧行如果已经有分类结果，会顺便写入 feed annotation。重复执行不会重复归档。

## 运维工具

```bash
# 校验归档 framing / checksum
python -m src.md_archive --validate archive

# 只修复未完成的尾部记录（不会动中间损坏）
python -m src.md_archive --repair archive

# 只补 feed 索引里缺失的记录（保留已有记录和 annotation）
python -m src.md_archive --repair-indexes archive --feeds feeds

# 从 archive 全量重建 feed 索引（annotation 会丢）
python -m src.md_archive --rebuild-indexes archive --feeds feeds

# 校验 offset/length/sha，删除失效索引记录
python -m src.md_archive --reconcile-indexes archive --feeds feeds

# 让单个 feed 忘掉 disabled/ETag/retry，下一轮强制重试
python -m src.feed_state --forget "https://example.com/rss.xml"

# 按 feeds.toml 清理 feed_state（fetch 每轮也会自动做；skip=true 会保留）
python -m src.feed_state --prune --feeds-config feeds.toml

# 内容质量审计：统计垃圾模式 + 列出低产源（只读，不改数据）
# 有 .whois-cache.json 时会自动离线附带域名年龄与“极新高频源”复核列表
python -m src.quality audit --archive archive --feeds feeds \
  --feeds-config feeds.toml --out quality-audit.md
# 也可显式指定域名缓存，或关闭（传空字符串）
python -m src.quality audit --whois-cache .whois-cache.json

# 历史归档清理：先 dry-run 看数量，确认后加 --apply 写 skip annotation
python -m src.quality curate --archive archive --feeds feeds
python -m src.quality curate --archive archive --feeds feeds --apply

# 域名年龄审计：WHOIS/RDAP 取注册时间，与质量指标做相关性分析（只读）
python -m src.domain_audit --archive archive --feeds feeds \
  --cache .whois-cache.json --out domain-audit.md --json-out domain-audit.json
# 只看最近 7 天，或只用已有缓存离线跑
python -m src.domain_audit --since 2026-12-15 --until 2026-12-21
python -m src.domain_audit --offline
```

## 内容质量整理（确定性，无 AI）

不依赖 AI 的质量整理分三层：

1. **入库闸门（`[filter] quality_filter = true`）**：`--fetch` 写归档前过滤
   明确垃圾内容 —— 空正文；标题子串/正则规则（全局 `[filter] skip_titles`/
   `skip_title_patterns` + `feeds.toml` 单源 `skip_titles`/
   `skip_title_patterns`）；短正文的导航/归档/搜索页（按分隔符拆分的标题
   片段、URL 路径，或正文出现多个个人简介/资源导航/创作支持等标记）；
   图片/纯链接存根；1–9 字占位正文（如 `摘要`/`test`）；`[阅读全文]`/
   会员预览/WP 尾巴；结构化日报/简报（`digest`：标题含日报/简报/日期等 +
   编号列表 + 多链接 + “以下共 N 条/从 N 条中筛选出”等模板句）；以及严格
   链接合集（`skip_link_roundups`）。**不会**按字数一律隐藏短笔记/诗句。
   连续 `quality_reject_after` 条全部被过滤的源会以
   `disabled_reason = "rss content filtered as low quality"`（`error_kind =
   "low_quality"`）隔离，可用 `src.feed_state --forget URL` 恢复。
   短正文闸门在写归档前判断：如果本批让 `skip_no_full_text` 达到
   `no_full_text_after`，会隔离该源并跳过本批归档，不把刚触发隔离的摘要
   批次写进归档。
   模板化高频源另有保守隔离：单轮新条目 ≥ `template_feed_min_articles`、
   模板标题占比 ≥ `template_feed_min_ratio`，且全部条目匿名或均为短正文，
   连续 `template_feed_after` 轮命中后以
   `disabled_reason = "rss content looks templated or high-volume"`
   （`error_kind = "low_quality"`）长期隔离，并跳过触发当轮归档；可用
   `template_feed_filter = false` 关闭。
2. **历史清理（`--curate`）**：对已有归档运行同样的确定性规则，并应用
   `config.toml [filter]` 的 `skip_titles`/`skip_title_patterns` 与
   `feeds.toml` 单源标题规则；命中文章
   追加一条 `category=skip` 的 feed annotation（append-only、保留原文、
   可逆），render 会自动从每日页、JSON Feed 和 Range 用的 Markdown 中隐藏
   它们。命令幂等；workflow 每轮在 classify 后运行 `--curate`。如果之后追加
   了更新的非 skip annotation（人工/AI 覆盖），curate 不会再把它隐藏回去。
3. **源级审计（`src.quality audit`）**：列出低产源（≥5 篇且 ≥90% 正文
   <500 字），并输出每源近 24h/7d 篇数、模板标题占比、<200 字短正文占比、
   商业/推广信号文章数与命中词；`articles_7d >= 5` 且模板占比 ≥25%、短正文
   占比 ≥60% 或商业信号占比 ≥50% 的源进入 `template_high_volume_feeds`
   供人工复核（不会自动改 `feeds.toml`）。另取每个源最近至多 20 条非空标题
   计算归一化骨架（日期/数字/emoji 替换为占位符）集中度：输出
   `title_skeleton_sample`、`title_skeleton_unique`、`title_skeleton_dominant`、
   `title_skeleton_ratio`、`title_skeleton_top2_ratio`；样本 ≥5 且主导骨架
   ≥50% 或前两骨架 ≥75% 的源进入 `title_skeleton_feeds` 复核列表（只读审查
   指标，不参与自动隔离）。`is_aggregator` 旧状态里可能残留
   历史误报，每次成功抓取会刷新清除；该标记目前仍不作为隔离依据。

### 域名年龄审计（WHOIS，无 AI）

`src.domain_audit` 用域名注册时间和归档质量指标做只读相关性分析：按文章链接
域名统计篇数、中位正文长度、`assess_article` 垃圾命中率，计算年龄与这些指标的
Spearman 秩相关，并按年龄分桶。WHOIS 用纯 Python socket 查 43 端口（不依赖系统
`whois` 命令，GitHub Actions 可直接跑），失败时回退 RDAP；`github.io`、`pages.dev`
等共享托管平台会单独标记并排除年龄统计。成功查询结果永久缓存在
`.whois-cache.json`（不会每次重查；只有失败结果 1 天后重试），支持 `--offline`
离线复用；报告只观察，不自动隐藏文章。CI 由 `domain-audit.yml` 每周定时/手动
执行并上传 artifact。

与现有质量体系的关系：域名年龄**不用于自动过滤**（老域名也可能是搬运站），只
作为源级审计上下文。`src.domain_audit` 和 `src.quality audit` 共用同一份
`.whois-cache.json`；后者会离线给每个 feed 附上域名年龄，并输出
`young_high_volume_feeds`（域名 <1 年且窗口内 ≥3 篇）供人工在 `feeds.toml`
确认是否 `skip = true`。

`full_text_mode` 仍默认 `off`；开启 `short` 时只接受明显更长的提取结果
（≥300 字、比原文多 ≥150 字且 ≥1.5 倍，跳过工具/导航 URL），不会用短结果
覆盖原正文。

AI 默认关闭（`[ai] enabled = false`），此时 `--classify` 是 no-op：

- 文章仍然会输出标题和链接；
- `Category / Summary / Score` 为空；
- 不会产生分类器 warning/error；`status.json` 仍会统计 pending/classified/skipped/unclassified/failed、output 状态和其他非分类 warning，并记录 `ai_enabled: false`；
- 需要分类时再设 `enabled = true` 并配置 provider/model/key；job 不会因为“AI 没配好”而不产出内容。使用 `provider = "claude"` 时需额外安装 `requirements-optional.txt`（`collect` workflow 会在检测到该配置时自动安装）。
- 分类结果为 `skip` 的文章会写入一条 `category=skip` 的 annotation；渲染每日页、feed JSON 和 Range 用的 Markdown 时会隐藏它，但 archive 本身仍保留。
- 原文回抓默认关闭（`full_text_mode = "off"`）。需要时安装 `requirements-optional.txt` 并设为 `"short"`：feed 正文短于 `full_text_min_chars` 的条目会尝试回抓原文（trafilatura），成功则用提取后的 Markdown 覆盖 feed 摘要；失败则保留原内容。单 feed 每轮最多回抓 `full_text_max_per_feed` 条（`collect` workflow 会在检测到 `full_text_mode != "off"` 时自动安装可选依赖）。
- `skip_no_full_text = true`（默认）时，如果某个 feed 的新文章连续 `no_full_text_after` 篇正文都短于 `min_full_text_chars`，会自动停用该 feed（触发阈值的那一批不写归档），`disabled_reason` 为 `rss does not provide full text`；以后不再抓取，直到用 `python -m src.feed_state --forget URL` 重新启用。只要有一篇长文就会把连续计数清零。

## 体积和限制

- feed 正文/摘要永久保留，所以仓库会增长；按当前数据估算，年增量在**数百 MB/年**量级，抓取量大时可能接近 1GB/年。
- Markdown 比 gzip/SQLite 更适合 git：diff 可读、delta 压缩有效。
- 旧 `gh-pages` / 旧历史里的正文不会自动消失；要立刻缩小仓库需要重写历史或重建仓库。
- 当前 Actions cache 会复制完整 `archive/` + `feeds/`；归档很大后，cache 传输和 10GB 配额会成为下一个瓶颈，后续可以改成只缓存最近窗口或增量渲染。
- Pages artifact 也有大小限制，长期可以只保留最近页面或把旧归档移到对象存储。

## 测试

```bash
pip install -r requirements.txt -r requirements-optional.txt -r requirements-dev.txt
python3.12 -m pytest -q
ruff check .
```

CI 在 push `main` 和 PR 时运行同样检查（`.github/workflows/ci.yml`）；`sync-feeds` 提交前也会跑 lint/test。

## 一句话总结

```text
RSS → 清洗后的 Markdown 永久归档 → per-feed 偏移索引 → 静态站点 / JSON Feed
```

`main` 放代码，`data` 放归档，cache 只负责跑得快。
