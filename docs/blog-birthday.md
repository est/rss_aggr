# 博客生日：用站点内容证据找最早文章（原型与可行性记录）

状态：已全量探测并接入 Feed 汇总页（手动刷新的只读快照，未改 `data` 分支）
日期：2026-12-25
原型：`src/blog_birthday.py`、`tests/test_blog_birthday.py`
展示数据：`blog_birthdays.json`（由 `src.feed_summary` / `src.render` 读取）

## 背景与方向

想做「博客生日」：给每个源庆祝建站/开始写作的周年。

最初想用独立域名的 WHOIS 注册时间，但注册时间不等于开始写博客的时间：

- 域名可能提前注册、过期重注、转卖、停放多年后才建站；
- `eu.org` 这类免费子域名没有可用的注册时间（或 WHOIS 信息不完整）；
- 托管平台（`github.io`、`pages.dev`、`substack.com` 等）的 WHOIS 是平台年龄。

因此这次换了一个方向：**不查 WHOIS，改从站点自己的内容日历里找「最早可考文章」**。
把「最早一篇仍能找到的文章的发布日期」当作生日。它是一个带证据和置信度的近似值，
不是法律意义上的建站时间。

## 原型做了什么

`src/blog_birthday.py` 是一个只读 CLI：输入 `feeds.toml`（或单个 `--site`），输出每个站点的
最早文章日期、方法、置信度和证据；不写 `archive/`、`feeds/`、`data` 分支，不发任何修改请求。

证据来源按可靠程度分层：

| 方式 | `method` | 置信度 | 说明 |
|------|-----------|--------|------|
| WordPress 兼容 REST | `wp_rest` | high | 从首页 `<link rel="https://api.w.org/">` 或 WordPress generator 找到 API，请求 `wp/v2/posts?orderby=date&order=asc&per_page=1`。Typecho 装了兼容插件时也适用。 |
| Blogger JSON feed | `blogger_feed` | high | `feeds/posts/default?orderby=published&reverse=true&max-results=1&alt=json`；`reverse=true` 才是最早。 |
| Substack archive API | `substack_archive` | high | `/api/v1/archive?sort=asc&limit=1`。 |
| 带日期的 sitemap URL | `dated_sitemap_url` | medium | 如 `/2020/06/22/slug/`、`/posts/2019-12-28_x/`，取全部文章 URL 里最早的日期。 |
| sitemap 最老 lastmod + 页面 meta | `sitemap_lastmod_post_meta` | medium | 先按 sitemap `lastmod` 找最老候选文章，再抓该页的 `article:published_time` / JSON-LD `datePublished` 得到真实发布日期。 |
| 归档/列表页 | `archive_listing` | medium / low | 解析 `/archives/`、`/posts/`、`/archive` 等页面里的 `<time datetime>`、嵌入 JSON 日期和可见绝对日期；会跟随分页（最多 8 页），超过上限标 low。 |
| sitemap 最老 lastmod（未取到页面 meta） | `sitemap_lastmod` | low | 仅当 lastmod 不是统一构建时间时使用，不能保证等于发布日期。 |

几个关键过滤器：

- **排除非文章 URL**：首页、分页、`category/tag/author/page/feed/about/links/guestbook/msg` 等；
  保留 `/archives/123.html`、`/archives/start.html` 这类常见文章路径。
- **拒绝统一的 sitemap lastmod**：Hugo/Hexo/VuePress 等静态生成器常把所有 URL 的 lastmod 写成
  同一构建时间（实测 `mumulhl.eu.org`、`ycyin.eu.org`、`space520.eu.org` 的旧 sitemap 都有这个现象）。
  如果 ≥3 个 lastmod 完全相同或落在同一分钟，整批丢弃并记录原因。
- **避免把列表页的多个 `<time>` 当文章日期**：验证单篇文章页时，`<time>` 回退只在整页只有一个
  不同日期时接受；否则只信 meta / JSON-LD。
- **多个证据的合并**：保留全部证据；最终取所有可信证据里**最早的日期**（每个日期都代表“那天至少
  存在一篇文章”，所以都是真实首篇日期的上界，越早越接近；同一天优先高置信来源）。

## 接入 Feed 汇总页

探测由独立 CLI 手动运行，结果压缩为仓库内的 `blog_birthdays.json`，不进入每轮采集：

```json
{
  "v": 1,
  "generated_at": "2026-12-25T...Z",
  "sites": 1500,
  "found": 960,
  "results": [
    {
      "site": "https://shinekid.com",
      "host": "shinekid.com",
      "birthday": "1999-12-15",
      "confidence": "high",
      "method": "wp_rest",
      "evidence_url": "https://shinekid.com/wp-json/wp/v2/posts?...",
      "evidence_detail": "...",
      "checked_at": "2026-12-25T08:16:00Z"
    }
  ]
}
```

（上面是 `blog_birthdays.json` 实际字段形状的节选，`sites` / `found` 为全量数字。）

- `compact_report` 只保留 `status == "found"` 的站点，并选出与最终日期/方法一致的证据。
- `src.feed_summary.build_feed_summary(..., birthdays="blog_birthdays.json")` 按站点/feed 完整主机名
  （去掉前导 `www.`、忽略大小写）匹配，写入每行 `blog_birthday`、`blog_birthday_confidence`、
  `blog_birthday_method`、`blog_birthday_years`、证据 URL/detail、`checked_at` 字段。
- `_site/feeds-summary.html` 新增可排序的 **Blog birthday** 列、**Birthday known** 筛选与统计卡片；
  格子展示日期、约合年数、置信度/方法，以及证据链接。总览 `totals` 增加已知数与 high/medium/low 计数。
- `src.render` / `collect.yml` 通过 `--birthdays blog_birthdays.json` 传入；文件缺失或损坏时页面照常渲染，
  该列显示 `—`。
- 展示的是「最早可考文章日」而非法律意义的建站日；low 置信度、导入迁移站点或无法枚举旧文章的站点仍可能偏晚。

## 实测：抽样 80 个源

2026-12-25 对 `feeds.toml` 中启用源按 `--sample 80 --seed 7` 抽样，`--workers 8 --timeout 6`：

- 80 个站点，耗时约 112 秒；
- **46 个解析出日期**（57.5%）；其余 34 个中：
  - 16 个 unresolved（站点可访问但没有可用的 sitemap/归档页/API）；
  - 18 个 error（本轮环境的网络/DNS/SSL/超时，或站点返回 429/444/重定向循环，不是结论）。
- 排除本轮网络错误后，可访问样本的解析率约 **46/62 = 74%**。
- 置信度分布：high 6、medium 34、low 6。
- 方法分布：`archive_listing` 15、`sitemap_lastmod_post_meta` 13、`dated_sitemap_url` 7、
  `wp_rest` 6、`sitemap_lastmod` 5（共 46）。
- 抽样中最早的是 `yezhaner.net` 2010-10-02（WP REST，标题「新的旅程。」），最新的是
  `blog.mcenahle.page` 2025-12-24。
- 6 个 high 结果都来自发布者接口：`yezhaner.net`、`hugeterry.cn`、`lhcy.org`、`raymondhouch.com`、
  `ahdw.casacam.net`、`www.apple-lab.cn`。

## 实测：全量 1500 个站点

2026-12-25 对 `feeds.toml` 启用源去重后的全部站点（跳过 `skip = true`）运行：

```bash
python -m src.blog_birthday --feeds-config feeds.toml --workers 24 --timeout 5 \
  --out /tmp/birthdays.md --json-out /tmp/birthdays.json --compact-out blog_birthdays.json
```

- **1500 个站点，耗时 267.8 秒**；
- **960 个解析出日期**（64.0%），256 个 unresolved，284 个 error；
  排除本轮网络/站点错误的可达样本解析率约 **960 / (960 + 256) = 78.9%**。
- 置信度：high 95、medium 731、low 134。
- 方法：`archive_listing` 421、`sitemap_lastmod_post_meta` 223、`dated_sitemap_url` 130、
  `sitemap_lastmod` 91、`wp_rest` 85、`blogger_feed` 10。
- 已把 compact 结果提交为 `blog_birthdays.json`（1500 sites / 960 found，约 373 KB），供 Feed 汇总页直接读取；
  unresolved / error 不写入该文件，但完整报告保留在本地 `/tmp/birthdays.json`。

### `eu.org` 的 7 个源（抽样与全量结果一致）

不需要单独处理 `eu.org`，直接当普通站点探测即可，**4/7 已有结果**：

| 域名 | 结果 | 置信度 | 方法 |
|------|------|--------|------|
| `www.n0tr00t.eu.org` | 2022-07-18 | low | `sitemap_lastmod`（lastmod 有变化，未取到页面 meta） |
| `66619.eu.org` | 2022-10-09 | medium | `archive_listing`（NotionNext `/archive`，38 个日期） |
| `space520.eu.org` | 2023-01-01 | medium | `sitemap_lastmod_post_meta`（WordPress sitemap + 页面 `datePublished`） |
| `mumulhl.eu.org` | 2023-06-30 | medium | `archive_listing` + sitemap 候选页 `/p/first-post/` 的 meta 互相印证 |

未解析的 3 个：

- `blog.laoliu.eu.org`：sitemap 是全站统一构建时间，没找到有日期的归档页；
- `sess.xhustudio.eu.org`：同上；
- `ycyin.eu.org`：VuePress，sitemap lastmod 是统一构建时间，`/posts/` 列表没有日期（日期只在每篇文章
  的 JSON-LD 里）。

所以 `eu.org` 的难点不是 WHOIS，而是「没有统一可枚举的文章日历」；静态站仍然有办法，但需要更深的
文章遍历或源码仓库历史。

## 已知误判与局限（原型阶段接受）

- **迁移/导入**：只能找到当前站点仍公开、可枚举的最早文章；从旧平台搬来的文章若已删除/隐藏就找不到。
- **占位日期/非文章页日期**：全量中 `jdhao.github.io` 的 `/1990/01/01/privacy-policy/` 被
  `dated_sitemap_url` 当成 1990-01-01（同站 sitemap meta 与归档给出 2017 / 2023）。这类固定占位日期
  需要条目级过滤或异常日期规则；当前按证据原样展示，保留为已知误判。
- **归档页可能混入非文章条目**：例如抽样中 `gaoran.cc/archive` 把「友情链接」页的 `start_date: 2020-01-01`
  当作日期，得到 2020-01-01，而 sitemap 候选文章 meta 给出 2020-05-12。原型保留最早日期规则，未做条目级
  过滤；后续需要按条目 URL/标题/类型过滤。
- **sitemap lastmod 是修改时间**：WordPress/Yoast 等 sitemap 的 lastmod 可能是最后修改时间；已做
  「候选页 meta 二次确认」，但若首篇文章后来被修改，它可能排不到最老候选，结果会偏晚。
- **只支持日期精度到天**；URL 只有 `/YYYY/MM/` 的情况目前不当作日期证据。
- **单页文章 meta 提取**：没有 meta 时，昵称/留言板等页面可能有多个 `<time>`，已拒绝多个不同日期的
  回退；但仅有一个日期的非文章页仍可能被当作候选（配合 URL 过滤和 lastmod 变化判断降低概率）。
- **分页上限 8 页**：长列表（如 `blog.sehnsucht.top`）只能拿到较老但不是最早的一页，标 low；不保证生日准确。
- **未做长期缓存**：每次运行都会重新请求；当前用提交在仓库里的 `blog_birthdays.json` 作为只读快照，
  collect 每轮直接读取而不重新探测，需要时手动刷新。批量跑会慢且不礼貌，也容易触发限流（抽样中已有 429）。
- **未覆盖的强证据**：GitHub/Gitee 源码仓库首次提交（对 `github.io` 和静态博客很有用）、Wayback/CDX
  最早快照、Google/Bing 索引、站点自身年份归档二分探测（WordPress `/YYYY/MM/` 状态码）等。

## 如果继续做

1. **加仓库历史证据**：从首页/页脚/「Edit this page」发现源码仓库；GitHub Actions 带 token 可查仓库
   首次 commit/最早带文章日期的 commit；对 95 个 `github.io` 源和大量 Hugo/Hexo 静态站有效。
2. **补静态站归档遍历**：对 `/posts/` 等无日期列表按文章 URL 抓可取 meta 的候选（限量），或识别 Hugo
   Stack / Hexo / VuePress / NotionNext 等归档 JSON；`ycyin.eu.org` 类站点可解。
3. **归档条目级过滤**：把日期和条目链接/标题关联起来，排除 about/links/留言板/友链等静态页，减少
   `gaoran.cc` 类误判。
4. **缓存与集成（已完成基础版）**：已用仓库内 compact JSON 快照接入 Feed 汇总页；尚未做 Actions
   cache/定向重试，当前刷新仍是手动全量重跑，后续可加成功结果长期缓存、失败 1–7 天重试与增量刷新。
5. **产品呈现**：后续可做按周年/生日排序展示「最近要过生日的博客」，当天高亮；low 置信度标记“约”，
   并允许人工覆盖日期（可在 `feeds.toml` 或独立配置里写 `birthday = "YYYY-MM-DD"`）。

## 复现

```bash
# 单个站点
python -m src.blog_birthday --site https://mumulhl.eu.org --out birthday.md --json-out birthday.json

# 抽样 80 个源（固定种子，便于比较改动）
python -m src.blog_birthday --sample 80 --seed 7 --workers 8 --timeout 6 \
  --out birthday-sample.md --json-out birthday-sample.json

# 刷新 Feed 汇总页使用的 compact 快照
python -m src.blog_birthday --feeds-config feeds.toml --workers 24 --timeout 5 \
  --out /tmp/birthdays.md --json-out /tmp/birthdays.json --compact-out blog_birthdays.json

# 只跑相关测试
python -m pytest -q tests/test_blog_birthday.py tests/test_feed_summary.py
```
