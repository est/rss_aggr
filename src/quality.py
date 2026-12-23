"""Deterministic content-quality checks and archive curation (no AI).

The quality filter is intentionally conservative: it only rejects content
that is unambiguously non-content (empty bodies, utility/navigation pages,
image/link-only stubs, excerpt previews and strict link roundups). Short but
legitimate notes are *not* rejected by length alone; the audit command reports
feed-level yield so whole-feed curation can be reviewed separately.

Curation is append-only: it writes a ``category=skip`` annotation (the
existing hiding mechanism) and never rewrites the archive. A newer non-skip
annotation overrides curation and is preserved on subsequent runs.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from src import md_archive
from src.domain_age import (
    age_days,
    domain_from_url,
    get_cached_lookup,
    is_shared_hosting,
    load_cache,
)
from src.urls import canonical_url

# Exact title matches (casefolded) for utility / navigation pages. A match is
# only treated as junk when the body is short as well (see NAV_MAX_BODY_CHARS),
# so a long real "About" article is never hidden.
NAV_TITLES = frozenset(
    {
        "归档",
        "文章归档",
        "归档页",
        "搜索",
        "站内搜索",
        "首页",
        "标签",
        "分类",
        "友情链接",
        "友链",
        "关于",
        "关于我",
        "关于本站",
        "个人简介",
        "资源导航",
        "创作支持",
        "文章列表",
        "学习网站收藏",
        "redirect",
        "about",
        "links",
        "link",
        "search",
        "archives",
        "archive",
        "tags",
        "categories",
        "home",
        "contact",
        "sitemap",
        "index",
        "404",
        "not found",
    }
)

# Separators commonly used in site/page titles such as
# "暖暖の小窝｜关于我 · 资源导航 · 创作支持".
_TITLE_SPLIT_RE = re.compile(r"\s*[|｜·•—–]\s*|\s*[：:]\s*|\s+-\s+")

# URL segments that identify utility pages when the body is short. Segments
# like tags/search/page are only meaningful as a path segment; "archives" is
# checked on the last segment so real posts under /archives/<slug> are kept.
NAV_LAST_SEGMENTS = frozenset(
    {"search", "archives", "archive", "about", "links", "link", "go", "sitemap", "contact", "tags", "categories"}
)
NAV_ANY_SEGMENTS = frozenset({"search", "tag", "tags", "category", "categories", "author", "page"})

NAV_MAX_BODY_CHARS = 400

# Short pages containing at least two distinct navigation/utility markers are
# treated as utility pages even when their title is not an exact NAV_TITLES
# match (e.g. an "about" page with title "暖暖の小窝").
_UTILITY_BODY_MARKER_RE = re.compile(
    r"(?:个人简介|关于我|关于本站|资源导航|创作支持|友情链接|联系方式|"
    r"打赏|赞助|站点地图|免责声明|隐私政策|版权声明|留言板|文章归档|"
    r"\babout(?:\s+me)?\b|\bcontact\b|\bsponsor\b|\bsupport\b|"
    r"\bsubscribe\b|\bfollow\s+me\b|\bnewsletter\b|\brss\b|"
    r"\bsitemap\b|\bprivacy\b|\bdisclaimer\b)",
    re.IGNORECASE,
)
STUB_MAX_PROSE_CHARS = 20
# 1-9 visible characters (e.g. "摘要", "test", "备忘") is never an article.
TINY_MAX_PROSE_CHARS = 10
EXCERPT_MAX_PROSE_CHARS = 600
PAYWALL_MAX_PROSE_CHARS = 800
WP_TAIL_MAX_REMAINDER_CHARS = 300
ROUNDUP_MIN_LINKS = 8
DIGEST_MIN_LINKS = 5
DIGEST_MIN_NUMBERED = 4
EXCERPT_SHORT_PROSE_CHARS = 200

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?:[^()]|\([^()]*\))*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)")
_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>", re.IGNORECASE)
_BARE_URL_RE = re.compile(r"https?://[^\s<>\])\"']+", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_PUNCT_RE = re.compile(r"[#>*_`~|\[\]()!]")
_WS_RE = re.compile(r"\s+")

_READMORE_RE = re.compile(
    r"(?:阅读全文|阅读原文|查看全文|继续阅读|阅读更多|点击查看完整文章|点击查看|"
    r"continue reading|read more|read the full|full article)",
    re.IGNORECASE,
)
_PAYWALL_RE = re.compile(
    r"(?:成为会员|加入会员|订阅会员|会员专属|请加入会员|members?[- ]only|"
    r"subscribe to (?:continue|read)|paywall|premium content)",
    re.IGNORECASE,
)
_WP_TAIL_RE = re.compile(
    r"The post\s+.{0,400}?\s+appeared first on\s+.{0,200}?(?:\.|$)",
    re.IGNORECASE | re.DOTALL,
)

_DIGEST_TITLE_RE = re.compile(
    r"(?:简报|日报|周报|月报|早报|晚报|快讯|资讯(?:精选|汇总)?|"
    r"每日(?:精选|要闻|速递|简报|资讯)|每周(?:精选|要闻|速递|简报|资讯)|"
    r"weekly|daily|digest|roundup|briefing|newsletter|morning\s+brief|"
    r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2})",
    re.IGNORECASE,
)
_DIGEST_NUMBERED_RE = re.compile(
    r"(?m)^\s*(?:#{1,6}\s*)?(?:\[[^\]]*\]\([^)]*\)\s*)?"
    r"(?:\d{1,3}\s*(?:\\?[.、)）])|[一二三四五六七八九十]+[、.])"
)
_DIGEST_BOILERPLATE_RE = re.compile(
    r"(?:从\s*\d+\s*条.{0,30}?筛选|筛选出\s*\d+\s*条|"
    r"以下共\s*\d+\s*条|共\s*\d+\s*条|"
    r"条(?:重要|精选|热门)?(?:资讯|新闻|内容)|"
    r"本(?:期|日|周)(?:简报|日报|周报|精选|导读)|"
    r"\d+\s*条(?:重要|精选)?(?:资讯|新闻)|"
    r"today'?s\s+(?:digest|briefing|roundup)|"
    r"this\s+(?:week|issue)'?s\s+(?:digest|roundup|briefing)|"
    r"in\s+this\s+(?:issue|digest|briefing))",
    re.IGNORECASE,
)

_TEMPLATE_TITLE_RE = re.compile(
    r"(?:【[^】]{1,20}】|\[[^\]]{1,20}\]|"
    r"\bv?\d+\.\d+(?:\.\d+)?\b|"
    r"更新|教程|指南|测评|评测|盘点|汇总|合集|日报|周报|简报|"
    r"精选|速递|首发|实测|清单|对比|攻略|必看|"
    r"\b(?:review|guide|roundup|digest|weekly|daily|update|tutorial)\b)",
    re.IGNORECASE,
)
_LEADING_EMOJI_RE = re.compile(
    r"^[\s]*[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]"
)
_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+"
)
_TITLE_DATE_RE = re.compile(
    r"(?<!\d)\d{4}\s*[-/.年]\s*\d{1,2}"
    r"(?:\s*[-/.月]\s*\d{1,2}(?:\s*日)?)?"
    r"(?!\d)"
)
_TITLE_NUMBER_RE = re.compile(r"\d+(?:\.\d+)*")
_CN_SERIAL_RE = re.compile(
    r"(第)[零一二三四五六七八九十百千万两]+(?=[期集周月年天章节回])"
)
_COMMERCIAL_MARKER_RE = re.compile(
    r"(?:优惠码|优惠券|折扣|促销|限时|团购|返利|返佣|佣金|邀请码|推荐码|"
    r"广告|推广|代购|下单|购买链接|立即购买|免费试用|注册送|首月|"
    r"\b(?:affiliate|coupon|discount|promo\s+code|buy\s+now|shop\s+now|"
    r"sponsored|sponsor|referral\s+code|free\s+trial)\b)",
    re.IGNORECASE,
)

# Feed-level title-skeleton review metrics. Skeleton concentration is an audit
# signal only: legitimate weekly columns, changelogs, and date-titled diaries
# can also have highly repetitive skeletons, so it never auto-hides articles.
TITLE_SKELETON_SAMPLE_SIZE = 20
TITLE_SKELETON_MIN_SAMPLE = 5
TITLE_SKELETON_REVIEW_RATIO = 0.5
TITLE_SKELETON_REVIEW_TOP2_RATIO = 0.75


def body_metrics(body: str) -> dict:
    """Return deterministic size/link metrics for a Markdown/plain body."""
    text = body or ""
    image_count = len(_MD_IMAGE_RE.findall(text))
    text = _MD_IMAGE_RE.sub(" ", text)

    link_count = len(_MD_LINK_RE.findall(text))
    text = _MD_LINK_RE.sub(lambda match: match.group(1), text)

    link_count += len(_AUTOLINK_RE.findall(text))
    text = _AUTOLINK_RE.sub(" ", text)

    link_count += len(_BARE_URL_RE.findall(text))
    text = _BARE_URL_RE.sub(" ", text)

    text = _HTML_TAG_RE.sub(" ", text)
    text = _MD_PUNCT_RE.sub(" ", text)
    prose_chars = len(_WS_RE.sub("", text))
    return {
        "body_chars": len((body or "").strip()),
        "prose_chars": prose_chars,
        "links": link_count,
        "images": image_count,
    }


def title_skeleton(title: str) -> str:
    """Normalize a title so recurring templates collapse to the same skeleton.

    Dates, numbers/versions, and emoji become placeholders while punctuation
    and fixed words are kept. This intentionally only measures structural
    similarity for feed-level review; it is never used as a hard filter.
    """
    text = unicodedata.normalize("NFKC", title or "").casefold().strip()
    text = _TITLE_DATE_RE.sub("<DATE>", text)
    text = _TITLE_NUMBER_RE.sub("<N>", text)
    text = _CN_SERIAL_RE.sub(r"\1<N>", text)
    text = _EMOJI_RE.sub("<E>", text)
    return _WS_RE.sub(" ", text).strip()


def _title_skeleton_metrics(titles: list[str]) -> dict:
    skeletons = [title_skeleton(title) for title in titles]
    skeletons = [skeleton for skeleton in skeletons if skeleton]
    counts = Counter(skeletons)
    sample = len(skeletons)
    if not sample:
        return {
            "sample": 0,
            "unique": 0,
            "dominant": "",
            "ratio": 0.0,
            "top2_ratio": 0.0,
        }
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    dominant, dominant_count = ordered[0]
    top2_count = sum(count for _, count in ordered[:2])
    return {
        "sample": sample,
        "unique": len(counts),
        "dominant": dominant,
        "ratio": dominant_count / sample,
        "top2_ratio": top2_count / sample,
    }


def visible_length(body: str) -> int:
    """Approximate visible character count without URLs/images/markup."""
    return body_metrics(body)["prose_chars"]


def _is_nav_title(title: str) -> bool:
    raw = _WS_RE.sub(" ", (title or "").strip())
    if not raw:
        return False
    candidates = [raw, *_TITLE_SPLIT_RE.split(raw)]
    for candidate in candidates:
        normalized = candidate.strip(" -_|｜·•—–").casefold()
        if normalized in NAV_TITLES:
            return True
    return False


def is_utility_url(link: str) -> bool:
    """Whether a URL path looks like a utility/navigation page."""
    if not isinstance(link, str) or not link.strip():
        return False
    try:
        parsed = urlsplit(link.strip())
    except ValueError:
        return False
    query = parsed.query.casefold()
    if re.search(r"(?:^|&)(?:s|q|search|keyword)=", query):
        return True
    path = unquote(parsed.path or "")
    segments = [segment.casefold() for segment in path.split("/") if segment]
    if not segments:
        return False
    last = re.sub(r"\.(?:html?|php|aspx?)$", "", segments[-1].casefold())
    if last in NAV_LAST_SEGMENTS:
        return True
    if any(segment in NAV_ANY_SEGMENTS for segment in segments):
        return True
    return False


def _utility_body_markers(text: str) -> set[str]:
    return {
        match.group(0).casefold()
        for match in _UTILITY_BODY_MARKER_RE.finditer(text or "")
    }


def is_utility_page(title: str, body: str, link: str = "") -> bool:
    """Whether an entry is a utility/navigation page rather than an article."""
    stripped = (body or "").strip()
    if visible_length(stripped) >= NAV_MAX_BODY_CHARS:
        return False
    if _is_nav_title(title):
        return True
    if is_utility_url(link):
        return True
    return len(_utility_body_markers(stripped)) >= 2


def _has_markdown_link(body: str) -> bool:
    return bool(
        _MD_LINK_RE.search(body)
        or _AUTOLINK_RE.search(body)
        or _BARE_URL_RE.search(body)
    )


def is_preview_excerpt(body: str) -> bool:
    """Whether a body looks like a feed excerpt with a read-more/paywall tail."""
    stripped = (body or "").strip()
    if not stripped:
        return False
    prose = visible_length(stripped)
    tail = stripped[-400:]
    if prose < EXCERPT_MAX_PROSE_CHARS and _READMORE_RE.search(tail):
        if _has_markdown_link(tail) or _has_markdown_link(stripped):
            return True
    if prose < PAYWALL_MAX_PROSE_CHARS and _PAYWALL_RE.search(tail):
        return True
    match = _WP_TAIL_RE.search(stripped)
    if match:
        remainder = stripped[: match.start()] + stripped[match.end() :]
        if visible_length(remainder) < WP_TAIL_MAX_REMAINDER_CHARS:
            return True
    return False


def is_link_roundup(body: str) -> bool:
    """Detect a dense link roundup / digest with little prose."""
    metrics = body_metrics(body)
    links = metrics["links"]
    if links < ROUNDUP_MIN_LINKS:
        return False
    return metrics["prose_chars"] < max(500, 25 * links)


def is_structured_digest(title: str, body: str) -> bool:
    """Detect a structured digest/roundup.

    Requires all of: a digest keyword or date in the title, a numbered list,
    multiple links, and a digest-style boilerplate sentence. Each signal alone
    is common in real articles; together they identify daily/weekly digests
    even when the prose is too long for the generic link-roundup threshold.
    """
    title_text = title or ""
    body_text = body or ""
    if not _DIGEST_TITLE_RE.search(title_text):
        return False
    if not _DIGEST_BOILERPLATE_RE.search(body_text):
        return False
    if len(_DIGEST_NUMBERED_RE.findall(body_text)) < DIGEST_MIN_NUMBERED:
        return False
    return body_metrics(body_text)["links"] >= DIGEST_MIN_LINKS


def _rule_list(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def matches_title_rule(
    title: str,
    skip_titles: list[str] | tuple[str, ...] | None = None,
    skip_title_patterns: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Whether a title matches configured substring or regex rules."""
    text = title or ""
    folded = text.casefold()
    for keyword in _rule_list(skip_titles):
        if keyword.strip() and keyword.casefold() in folded:
            return True
    for pattern in _rule_list(skip_title_patterns):
        if not pattern:
            continue
        try:
            if re.search(pattern, text, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def is_template_title(title: str) -> bool:
    """Heuristic for templated / formulaic high-volume titles."""
    text = _WS_RE.sub(" ", (title or "").strip())
    if not text:
        return False
    if _LEADING_EMOJI_RE.match(text):
        return True
    if text.endswith(("？", "?")):
        return True
    return bool(_TEMPLATE_TITLE_RE.search(text))


def commercial_markers(text: str) -> set[str]:
    """Return distinct commercial/promotional markers found in text."""
    return {
        match.group(0).casefold()
        for match in _COMMERCIAL_MARKER_RE.finditer(text or "")
    }


def assess_article(
    title: str,
    body: str,
    link: str = "",
    *,
    skip_roundups: bool = True,
    skip_titles: list[str] | tuple[str, ...] | None = None,
    skip_title_patterns: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Return a deterministic rejection reason, or ``None`` to keep.

    Reasons: ``empty_body``, ``title_rule``, ``utility_page``,
    ``excerpt_preview``, ``link_or_image_stub``, ``text_too_short``,
    ``digest``, ``link_roundup``.
    """
    stripped = (body or "").strip()
    if not stripped:
        return "empty_body"
    if matches_title_rule(title, skip_titles, skip_title_patterns):
        return "title_rule"
    if is_utility_page(title, stripped, link):
        return "utility_page"
    if is_preview_excerpt(stripped):
        return "excerpt_preview"
    metrics = body_metrics(stripped)
    if metrics["prose_chars"] < STUB_MAX_PROSE_CHARS and (
        metrics["links"] or metrics["images"]
    ):
        return "link_or_image_stub"
    if metrics["prose_chars"] < TINY_MAX_PROSE_CHARS:
        return "text_too_short"
    if skip_roundups and is_structured_digest(title, stripped):
        return "digest"
    if skip_roundups and is_link_roundup(stripped):
        return "link_roundup"
    return None


# ---------------------------------------------------------------------------
# Archive curation / audit
# ---------------------------------------------------------------------------
def _archive_root(path: str | Path) -> Path:
    target = Path(path)
    return target if target.name == "archive" else target / "archive"


def _record_path(archive_root: Path, archive_file: str) -> Path:
    path = Path(archive_file)
    if path.is_absolute():
        return path
    if path.parts and path.parts[0] == "archive":
        return archive_root.parent / path
    return archive_root / path


def _read_body_from_record(archive_root: Path, record: dict) -> str | None:
    """Read a body using the index offsets without caching whole archive files."""
    archive_file = record.get("file")
    if not archive_file:
        return None
    path = _record_path(archive_root, archive_file)
    body_offset = record.get("body_offset")
    body_len = record.get("body_len")
    if (
        isinstance(body_offset, int)
        and not isinstance(body_offset, bool)
        and body_offset >= 0
        and isinstance(body_len, int)
        and not isinstance(body_len, bool)
        and body_len >= 0
    ):
        try:
            with path.open("rb") as handle:
                handle.seek(body_offset)
                raw = handle.read(body_len)
            if len(raw) == body_len:
                return raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
    offset = record.get("offset")
    length = record.get("length")
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or offset < 0
        or (
            length is not None
            and (
                not isinstance(length, int)
                or isinstance(length, bool)
                or length < 0
            )
        )
    ):
        return None
    try:
        parsed = md_archive.read_record(path, offset, length)
    except (OSError, ValueError):
        return None
    return str(parsed.get("body") or "")


def _annotation_rank(record: dict, index: int) -> tuple:
    raw = str(record.get("classified_at") or "").strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        timestamp = dt.timestamp()
    except (TypeError, ValueError):
        timestamp = 0.0
    return (timestamp, index)


def _annotation_indexes(
    records: list[dict],
) -> tuple[
    dict[str, tuple[tuple, dict]],
    dict[tuple, tuple[tuple, dict]],
    set[str],
    set[tuple],
]:
    """Index newest annotations by guid/file-offset and curated identities."""
    by_guid: dict[str, tuple[tuple, dict]] = {}
    by_file_offset: dict[tuple, tuple[tuple, dict]] = {}
    curated_guids: set[str] = set()
    curated_file_offsets: set[tuple] = set()
    for index, record in enumerate(records):
        if str(record.get("kind") or "article") != "annotation":
            continue
        rank = _annotation_rank(record, index)
        guid = str(record.get("guid") or "").strip()
        file = str(record.get("file") or "")
        offset = record.get("offset")
        if guid:
            previous = by_guid.get(guid)
            if previous is None or rank > previous[0]:
                by_guid[guid] = (rank, record)
        if file and isinstance(offset, int) and not isinstance(offset, bool):
            key = (file, offset)
            previous = by_file_offset.get(key)
            if previous is None or rank > previous[0]:
                by_file_offset[key] = (rank, record)
        if str(record.get("summary") or "").startswith("quality filter:"):
            if guid:
                curated_guids.add(guid)
            if file and isinstance(offset, int) and not isinstance(offset, bool):
                curated_file_offsets.add((file, offset))
    return by_guid, by_file_offset, curated_guids, curated_file_offsets


def _latest_annotation(
    record: dict,
    by_guid: dict[str, tuple[tuple, dict]],
    by_file_offset: dict[tuple, tuple[tuple, dict]],
) -> dict | None:
    candidates = []
    guid = str(record.get("guid") or "").strip()
    if guid and guid in by_guid:
        candidates.append(by_guid[guid])
    file = str(record.get("file") or "")
    offset = record.get("offset")
    if (
        file
        and isinstance(offset, int)
        and not isinstance(offset, bool)
        and (file, offset) in by_file_offset
    ):
        candidates.append(by_file_offset[(file, offset)])
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def _is_skip(annotation: dict | None) -> bool:
    if not annotation:
        return False
    return str(annotation.get("category") or "").strip().casefold() == "skip"


def curate_archive(
    archive: str | Path = "archive",
    feeds: str | Path = "feeds",
    *,
    apply: bool = False,
    skip_roundups: bool = True,
    skip_titles: list[str] | tuple[str, ...] | None = None,
    skip_title_patterns: list[str] | tuple[str, ...] | None = None,
    feed_title_rules: dict | None = None,
    now: str | None = None,
) -> dict:
    """Scan feed indexes and optionally append skip annotations for junk.

    Idempotent: records whose latest annotation is already ``skip`` are left
    untouched. If an article was previously curated and a newer non-skip
    annotation exists (manual/AI override), it is not hidden again. With
    ``apply=False`` this is a dry run that only reports counts.
    """
    archive_root = _archive_root(archive)
    feeds_dir = Path(feeds)
    timestamp = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    by_reason: Counter = Counter()
    by_feed: dict[str, dict] = defaultdict(lambda: {"title": "", "flagged": 0, "reasons": Counter()})
    scanned = 0
    flagged = 0
    already_skipped = 0
    overridden = 0
    annotations_written = 0
    read_errors = 0

    if feeds_dir.is_dir():
        for index_path in sorted(feeds_dir.glob("*.jsonl")):
            try:
                header, records = md_archive.read_feed_index(index_path)
            except (OSError, ValueError) as exc:
                print(f"WARNING: cannot read feed index {index_path}: {exc}", flush=True)
                continue
            if not header:
                continue
            feed_meta = {
                "feed_id": str(header.get("feed_id") or index_path.stem),
                "feed_url": header.get("feed_url") or "",
                "site_url": header.get("site_url") or "",
                "title": header.get("title") or "",
            }
            feed_rules = {}
            if feed_title_rules:
                feed_url = str(feed_meta["feed_url"])
                feed_rules = (
                    feed_title_rules.get(feed_url)
                    or feed_title_rules.get(canonical_url(feed_url) or feed_url)
                    or {}
                )
            effective_skip_titles = _rule_list(skip_titles) + _rule_list(
                feed_rules.get("skip_titles")
            )
            effective_skip_patterns = _rule_list(skip_title_patterns) + _rule_list(
                feed_rules.get("skip_title_patterns")
            )
            (
                by_guid,
                by_file_offset,
                curated_guids,
                curated_file_offsets,
            ) = _annotation_indexes(records)
            pending_annotations: list[dict] = []
            feed_info = by_feed[feed_meta["feed_id"]]
            feed_info["title"] = feed_meta["title"]

            for record in records:
                if str(record.get("kind") or "article") != "article":
                    continue
                scanned += 1
                guid = str(record.get("guid") or "").strip()
                record_file = str(record.get("file") or "")
                record_offset = record.get("offset")
                file_offset_key = (record_file, record_offset)
                was_curated = (
                    (guid and guid in curated_guids)
                    or (
                        record_file
                        and isinstance(record_offset, int)
                        and not isinstance(record_offset, bool)
                        and file_offset_key in curated_file_offsets
                    )
                )
                latest = _latest_annotation(record, by_guid, by_file_offset)
                if _is_skip(latest):
                    already_skipped += 1
                    continue
                if was_curated and latest is not None:
                    # A newer non-skip annotation explicitly restored it.
                    overridden += 1
                    continue
                body = _read_body_from_record(archive_root, record)
                if body is None:
                    read_errors += 1
                    continue
                reason = assess_article(
                    str(record.get("title") or ""),
                    body,
                    str(record.get("link") or ""),
                    skip_roundups=skip_roundups,
                    skip_titles=effective_skip_titles,
                    skip_title_patterns=effective_skip_patterns,
                )
                if reason is None:
                    continue
                flagged += 1
                by_reason[reason] += 1
                feed_info["flagged"] += 1
                feed_info["reasons"][reason] += 1
                pending_annotations.append(
                    {
                        "guid": guid,
                        "link": str(record.get("link") or ""),
                        "file": record_file,
                        "offset": record_offset,
                        "category": "skip",
                        "summary": f"quality filter: {reason}",
                        "score": None,
                        "classified_at": timestamp,
                    }
                )

            if apply and pending_annotations:
                md_archive.append_feed_annotations(
                    feeds_dir, feed_meta, pending_annotations
                )
                annotations_written += len(pending_annotations)

    return {
        "scanned": scanned,
        "flagged": flagged,
        "already_skipped": already_skipped,
        "overridden": overridden,
        "annotations_written": annotations_written,
        "read_errors": read_errors,
        "by_reason": dict(sorted(by_reason.items())),
        "by_feed": {
            feed_id: {
                "title": info["title"],
                "flagged": info["flagged"],
                "reasons": dict(sorted(info["reasons"].items())),
            }
            for feed_id, info in sorted(
                by_feed.items(), key=lambda item: (-item[1]["flagged"], item[0])
            )
            if info["flagged"]
        },
        "applied": bool(apply),
    }


def _load_feed_titles(feeds_config: str | Path | None) -> dict[str, str]:
    if not feeds_config:
        return {}
    path = Path(feeds_config)
    if not path.is_file():
        return {}
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
        import tomli as tomllib
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, ValueError):
        return {}
    titles: dict[str, str] = {}
    for category in data.get("category", []) or []:
        for feed in category.get("feed", []) or []:
            url = str(feed.get("url") or "").strip()
            title = str(feed.get("title") or "").strip()
            if url:
                titles[url] = title or url
    return titles


def _parse_timestamp(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def audit_archive(
    archive: str | Path = "archive",
    feeds: str | Path = "feeds",
    feeds_config: str | Path | None = "feeds.toml",
    *,
    skip_roundups: bool = True,
    whois_cache: str | Path | None = None,
    now: datetime | str | None = None,
) -> dict:
    """Build a deterministic quality report over the archived feed indexes.

    When ``whois_cache`` points at a readable domain-age cache (produced by
    ``src.domain_audit``), feed rows are enriched with registration age and a
    small review list of young high-volume domains.  No network or filtering
    happens here; missing/stale cache entries are simply left blank.
    """
    archive_root = _archive_root(archive)
    feeds_dir = Path(feeds)
    titles = _load_feed_titles(feeds_config)
    whois_data: dict = {"domains": {}}
    whois_cache_path = Path(whois_cache) if whois_cache else None
    if whois_cache_path is not None and whois_cache_path.is_file():
        whois_data = load_cache(whois_cache_path)
    now_dt = _parse_timestamp(now) if now is not None else None
    now = now_dt or datetime.now(timezone.utc)
    cutoff_24h = now - timedelta(hours=24)
    cutoff_7d = now - timedelta(days=7)
    reason_by_feed: dict[str, dict] = defaultdict(lambda: {"title": "", "url": "", "reasons": Counter()})
    lengths: dict[str, list[int]] = defaultdict(list)
    template_counts: Counter = Counter()
    excerpt_counts: Counter = Counter()
    commercial_counts: Counter = Counter()
    commercial_markers_by_feed: dict[str, Counter] = defaultdict(Counter)
    title_entries: dict[str, list[tuple[datetime, int, str]]] = defaultdict(list)
    title_seq = 0
    articles_24h: Counter = Counter()
    articles_7d: Counter = Counter()
    feed_titles: dict[str, str] = {}
    feed_urls: dict[str, str] = {}
    feed_sites: dict[str, str] = {}
    total = 0
    by_reason: Counter = Counter()
    short_notes = 0
    read_errors = 0

    if feeds_dir.is_dir():
        for index_path in sorted(feeds_dir.glob("*.jsonl")):
            try:
                header, records = md_archive.read_feed_index(index_path)
            except (OSError, ValueError):
                read_errors += 1
                continue
            if not header:
                continue
            feed_id = str(header.get("feed_id") or index_path.stem)
            feed_url = str(header.get("feed_url") or "")
            feed_title = titles.get(feed_url) or str(header.get("title") or feed_id)
            feed_titles[feed_id] = feed_title
            feed_urls[feed_id] = feed_url
            feed_sites[feed_id] = str(header.get("site_url") or "") or feed_url
            for record in records:
                if str(record.get("kind") or "article") != "article":
                    continue
                body = _read_body_from_record(archive_root, record)
                if body is None:
                    read_errors += 1
                    continue
                total += 1
                stripped = body.strip()
                title = str(record.get("title") or "")
                prose_chars = body_metrics(stripped)["prose_chars"]
                lengths[feed_id].append(prose_chars)
                if prose_chars < EXCERPT_SHORT_PROSE_CHARS:
                    excerpt_counts[feed_id] += 1
                if is_template_title(title):
                    template_counts[feed_id] += 1
                markers = commercial_markers(f"{title}\n{stripped}")
                if markers:
                    commercial_counts[feed_id] += 1
                    commercial_markers_by_feed[feed_id].update(markers)
                published = _parse_timestamp(
                    record.get("published") or record.get("fetched_at")
                )
                if published is not None:
                    if published >= cutoff_24h:
                        articles_24h[feed_id] += 1
                    if published >= cutoff_7d:
                        articles_7d[feed_id] += 1
                if title.strip():
                    title_dt = published or datetime.min.replace(tzinfo=timezone.utc)
                    title_entries[feed_id].append((title_dt, title_seq, title))
                    title_seq += 1
                reason = assess_article(
                    title,
                    stripped,
                    str(record.get("link") or ""),
                    skip_roundups=skip_roundups,
                )
                if reason:
                    by_reason[reason] += 1
                    reason_by_feed[feed_id]["reasons"][reason] += 1
                elif prose_chars < 100:
                    short_notes += 1

    feeds_report = []
    low_yield = []
    young_high_volume = []
    template_high_volume = []
    title_skeleton_feeds = []
    for feed_id, lens in lengths.items():
        count = len(lens)
        if not count:
            continue
        median = statistics.median(lens)
        short_ratio = sum(1 for length in lens if length < 500) / count
        template_ratio = template_counts[feed_id] / count
        excerpt_ratio = excerpt_counts[feed_id] / count
        commercial_articles = commercial_counts[feed_id]
        commercial_ratio = commercial_articles / count
        recent_titles = [
            title
            for _dt, _seq, title in sorted(
                title_entries.get(feed_id, []),
                key=lambda entry: (entry[0], entry[1]),
                reverse=True,
            )[:TITLE_SKELETON_SAMPLE_SIZE]
        ]
        skeleton_metrics = _title_skeleton_metrics(recent_titles)
        skeleton_ratio = skeleton_metrics["ratio"]
        skeleton_top2_ratio = skeleton_metrics["top2_ratio"]
        reasons = reason_by_feed[feed_id]["reasons"]
        flagged = sum(reasons.values())
        domain = domain_from_url(feed_sites.get(feed_id, ""))
        shared = is_shared_hosting(domain) if domain else False
        domain_created = None
        domain_age = None
        domain_status = ""
        if domain:
            entry = get_cached_lookup(
                domain, whois_data, now=now, allow_stale=True
            )
            if entry is not None:
                domain_status = entry.status
                domain_created = entry.created
                if entry.status == "ok" and not shared:
                    domain_age = age_days(entry.created, now=now)
        item = {
            "feed_id": feed_id,
            "title": feed_titles.get(feed_id, feed_id),
            "url": feed_urls.get(feed_id, ""),
            "articles": count,
            "articles_24h": articles_24h[feed_id],
            "articles_7d": articles_7d[feed_id],
            "median_prose_chars": int(median),
            "short_ratio": round(short_ratio, 3),
            "template_ratio": round(template_ratio, 3),
            "excerpt_ratio": round(excerpt_ratio, 3),
            "title_skeleton_sample": skeleton_metrics["sample"],
            "title_skeleton_unique": skeleton_metrics["unique"],
            "title_skeleton_dominant": skeleton_metrics["dominant"],
            "title_skeleton_ratio": round(skeleton_ratio, 3),
            "title_skeleton_top2_ratio": round(skeleton_top2_ratio, 3),
            "commercial_articles": commercial_articles,
            "commercial_ratio": round(commercial_ratio, 3),
            "commercial_markers": dict(sorted(commercial_markers_by_feed[feed_id].items())),
            "flagged": flagged,
            "reasons": dict(sorted(reasons.items())),
            "domain": domain,
            "domain_created": domain_created,
            "domain_age_days": domain_age,
            "domain_shared_hosting": shared,
            "domain_status": domain_status,
        }
        feeds_report.append(item)
        if count >= 5 and short_ratio >= 0.9:
            low_yield.append(item)
        if (
            count >= 3
            and domain_age is not None
            and domain_age < 365
            and not shared
        ):
            young_high_volume.append(item)
        if item["articles_7d"] >= 5 and (
            item["template_ratio"] >= 0.25
            or item["excerpt_ratio"] >= 0.6
            or item["commercial_ratio"] >= 0.5
        ):
            template_high_volume.append(item)
        if (
            skeleton_metrics["sample"] >= TITLE_SKELETON_MIN_SAMPLE
            and (
                skeleton_ratio >= TITLE_SKELETON_REVIEW_RATIO
                or skeleton_top2_ratio >= TITLE_SKELETON_REVIEW_TOP2_RATIO
            )
        ):
            title_skeleton_feeds.append(item)

    feeds_report.sort(key=lambda item: (item["median_prose_chars"], -item["articles"]))
    low_yield.sort(key=lambda item: (-item["articles"], item["median_prose_chars"]))
    young_high_volume.sort(key=lambda item: (-item["articles"], item["median_prose_chars"]))
    template_high_volume.sort(
        key=lambda item: (-item["articles_7d"], -item["template_ratio"], item["feed_id"])
    )
    title_skeleton_feeds.sort(
        key=lambda item: (
            -item["title_skeleton_ratio"],
            -item["title_skeleton_top2_ratio"],
            -item["articles"],
            item["feed_id"],
        )
    )
    generated_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "generated_at": generated_at,
        "records": total,
        "read_errors": read_errors,
        "by_reason": dict(sorted(by_reason.items())),
        "short_notes_kept": short_notes,
        "low_yield_feed_count": len(low_yield),
        "low_yield_article_count": sum(item["articles"] for item in low_yield),
        "low_yield_feeds": low_yield,
        "whois_cache_loaded": bool(whois_data.get("domains")),
        "feeds_with_domain_age": sum(
            1 for item in feeds_report if item["domain_age_days"] is not None
        ),
        "young_high_volume_feed_count": len(young_high_volume),
        "young_high_volume_feeds": young_high_volume,
        "template_high_volume_feed_count": len(template_high_volume),
        "template_high_volume_feeds": template_high_volume,
        "title_skeleton_feed_count": len(title_skeleton_feeds),
        "title_skeleton_feeds": title_skeleton_feeds,
        "feeds": feeds_report,
    }


def _render_audit_markdown(report: dict) -> str:
    lines = [
        "# Content Quality Audit",
        "",
        f"> Generated at {report['generated_at']}",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Scanned articles | {report['records']} |",
    ]
    for reason, count in (report.get("by_reason") or {}).items():
        lines.append(f"| Flagged: {reason} | {count} |")
    lines.extend(
        [
            f"| Flagged total | {sum((report.get('by_reason') or {}).values())} |",
            f"| Short notes kept (<100 chars, not junk) | {report['short_notes_kept']} |",
            f"| Low-yield feeds (n>=5, >=90% <500 chars) | {report['low_yield_feed_count']} |",
            f"| Articles in low-yield feeds | {report['low_yield_article_count']} |",
            f"| Feeds with domain age (WHOIS cache) | {report.get('feeds_with_domain_age', 0)} |",
            f"| Young high-volume review candidates | {report.get('young_high_volume_feed_count', 0)} |",
            f"| Template/high-volume review candidates | {report.get('template_high_volume_feed_count', 0)} |",
            f"| Title-skeleton review candidates | {report.get('title_skeleton_feed_count', 0)} |",
            "",
            "## Low-yield feeds (review for whole-feed skip)",
            "",
            "| Articles | Median prose chars | <500 ratio | Flagged | Domain age (d) | Feed | URL |",
            "|----------|--------------------|------------|---------|----------------|------|-----|",
        ]
    )
    for item in report.get("low_yield_feeds") or []:
        title = str(item["title"]).replace("|", "\\|")
        age = item.get("domain_age_days")
        age_text = "—" if age is None else str(age)
        lines.append(
            f"| {item['articles']} | {item['median_prose_chars']} | "
            f"{item['short_ratio']:.0%} | {item['flagged']} | {age_text} | {title} | {item['url']} |"
        )
    lines.extend(
        [
            "",
            "## Young high-volume feeds (weak review signal, not auto-hidden)",
            "",
            "| Articles | Domain age (d) | Domain | Feed | URL |",
            "|----------|----------------|--------|------|-----|",
        ]
    )
    for item in report.get("young_high_volume_feeds") or []:
        title = str(item["title"]).replace("|", "\\|")
        lines.append(
            f"| {item['articles']} | {item['domain_age_days']} | "
            f"{item.get('domain') or '—'} | {title} | {item['url']} |"
        )
    lines.extend(
        [
            "",
            "## Template / excerpt / commercial high-volume feeds (review signal)",
            "",
            "| 24h | 7d | Template % | Excerpt % | Commercial % | Markers | Feed | URL |",
            "|-----|----|------------|-----------|--------------|---------|------|-----|",
        ]
    )
    for item in report.get("template_high_volume_feeds") or []:
        title = str(item["title"]).replace("|", "\\|")
        marker_text = ", ".join(
            f"{marker}×{count}"
            for marker, count in (item.get("commercial_markers") or {}).items()
        ) or "—"
        lines.append(
            f"| {item.get('articles_24h', 0)} | {item.get('articles_7d', 0)} | "
            f"{item.get('template_ratio', 0):.0%} | "
            f"{item.get('excerpt_ratio', 0):.0%} | "
            f"{item.get('commercial_ratio', 0):.0%} | "
            f"{marker_text} | {title} | {item['url']} |"
        )
    lines.extend(
        [
            "",
            "## Title-skeleton similarity (review signal, not auto-hidden)",
            "",
            "| Articles | Sample | Median prose chars | Dominant % | Top2 % | Skeleton | Feed | URL |",
            "|----------|--------|--------------------|------------|--------|----------|------|-----|",
        ]
    )
    for item in report.get("title_skeleton_feeds") or []:
        title = str(item["title"]).replace("|", "\\|")
        skeleton = str(item.get("title_skeleton_dominant") or "—").replace("|", "\\|")
        lines.append(
            f"| {item['articles']} | {item.get('title_skeleton_sample', 0)} | "
            f"{item.get('median_prose_chars', 0)} | "
            f"{item.get('title_skeleton_ratio', 0):.0%} | "
            f"{item.get('title_skeleton_top2_ratio', 0):.0%} | "
            f"{skeleton} | {title} | {item['url']} |"
        )
    lines.append("")
    return "\n".join(lines)


def _cmd_audit(args) -> int:
    report = audit_archive(
        args.archive,
        args.feeds,
        args.feeds_config or None,
        skip_roundups=not args.no_skip_roundups,
        whois_cache=args.whois_cache or None,
    )
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(_render_audit_markdown(report), encoding="utf-8")
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    flagged = sum(report["by_reason"].values())
    print(
        f"Audited {report['records']} article(s): {flagged} flagged "
        f"({report['by_reason']}), {report['short_notes_kept']} short note(s) kept, "
        f"{report['low_yield_feed_count']} low-yield feed(s), "
        f"{report.get('young_high_volume_feed_count', 0)} young high-volume feed(s), "
        f"{report.get('template_high_volume_feed_count', 0)} template/high-volume feed(s), "
        f"{report.get('title_skeleton_feed_count', 0)} title-skeleton review feed(s)",
        flush=True,
    )
    return 0


def _cmd_curate(args) -> int:
    summary = curate_archive(
        args.archive,
        args.feeds,
        apply=args.apply,
        skip_roundups=not args.no_skip_roundups,
    )
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    mode = "applied" if args.apply else "dry-run"
    print(
        f"Curation ({mode}): scanned {summary['scanned']}, flagged {summary['flagged']} "
        f"({summary['by_reason']}), already skipped {summary['already_skipped']}, "
        f"overridden {summary.get('overridden', 0)}, "
        f"annotations written {summary['annotations_written']}, "
        f"read errors {summary['read_errors']}",
        flush=True,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic content-quality audit and curation (no AI)."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit_parser = subparsers.add_parser(
        "audit", help="report junk patterns and low-yield feeds"
    )
    audit_parser.add_argument("--archive", default="archive")
    audit_parser.add_argument("--feeds", default="feeds")
    audit_parser.add_argument("--feeds-config", default="feeds.toml")
    audit_parser.add_argument("--out", default="", help="write Markdown report")
    audit_parser.add_argument("--json-out", default="", help="write JSON report")
    audit_parser.add_argument(
        "--whois-cache",
        default=".whois-cache.json",
        help="optional domain-age cache generated by src.domain_audit (offline enrichment)",
    )
    audit_parser.add_argument(
        "--no-skip-roundups", action="store_true", help="do not count link roundups"
    )
    audit_parser.set_defaults(func=_cmd_audit)

    curate_parser = subparsers.add_parser(
        "curate", help="hide junk articles via append-only skip annotations"
    )
    curate_parser.add_argument("--archive", default="archive")
    curate_parser.add_argument("--feeds", default="feeds")
    curate_parser.add_argument(
        "--apply", action="store_true", help="write annotations (default is dry-run)"
    )
    curate_parser.add_argument(
        "--no-skip-roundups", action="store_true", help="do not hide link roundups"
    )
    curate_parser.add_argument("--json-out", default="", help="write JSON summary")
    curate_parser.set_defaults(func=_cmd_curate)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
