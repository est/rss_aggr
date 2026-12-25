"""Derived per-feed summary page (static JSON + searchable HTML table).

Everything on this page is derived from existing workspace artifacts:

* ``feeds.toml`` for configured titles/sites/categories/skip flags
* ``feed_state.json`` for disabled/failure/last-seen/aggregator state
* ``feeds/<feed_id>.jsonl`` for archived article counts, authors, links and
  publication dates
* ``archive/`` for prose length heuristics (full-text vs excerpt)
* optional ``.whois-cache.json`` for domain registration ages
* optional ``blog_birthdays.json`` for earliest attested post dates
  (blog birthdays) probed from site content

Missing inputs degrade gracefully: unknown values are shown as unknown and
the page still renders.  No network access is performed here.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib

from src import md_archive
from src.domain_age import (
    age_days,
    domain_from_url,
    get_cached_lookup,
    is_shared_hosting,
    load_cache,
)
from src.quality import body_metrics
from src.urls import canonical_url

MIN_FULL_TEXT_CHARS = 500
MIN_FULL_TEXT_SAMPLE = 3
MONTH_DAYS = 30.4375
_TITLE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DAY_FILE_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})\.md")
SAFE_URL_SCHEMES = ("http", "https")


def _text(value) -> str:
    if value is None:
        return ""
    return str(value)


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_http_url(value) -> str:
    raw = _text(value).strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in SAFE_URL_SCHEMES or not parsed.hostname:
        return ""
    return raw


def _slug(value, fallback: str = "feed") -> str:
    text = _TITLE_SLUG_RE.sub("-", _text(value).strip()).strip("-._")
    return text[:120] or fallback


def _canonical_file(value) -> str:
    text = _text(value).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    match = _DAY_FILE_RE.fullmatch(text) or _DAY_FILE_RE.search(text)
    if match:
        return f"archive/{match.group(1)}/{match.group(2)}/{match.group(3)}.md"
    return text


def _record_guid(record: dict) -> str:
    guid = _text(record.get("guid")).strip()
    if not guid:
        meta = record.get("meta")
        if isinstance(meta, dict):
            guid = _text(meta.get("guid")).strip()
    return guid


def _valid_offset(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _hidden_count(records: list[dict]) -> int:
    """Count articles whose newest annotation is ``category=skip``.

    Uses the same identity/fallback rules as ``src.render``: GUID first,
    then ``(file, offset)``, then ``(file)``.  Later records win on timestamp
    ties.
    """
    latest: dict[tuple, tuple[tuple, dict]] = {}
    for index, record in enumerate(records):
        if _text(record.get("kind")).strip() != "annotation":
            continue
        guid = _record_guid(record)
        file = _canonical_file(record.get("file"))
        offset = record.get("offset")
        if guid:
            identity = ("guid", guid)
        elif file and _valid_offset(offset):
            identity = ("file_offset", file, offset)
        elif file:
            identity = ("file", file)
        else:
            continue
        classified = _parse_dt(record.get("classified_at"))
        rank = (
            1 if classified else 0,
            classified.timestamp() if classified else 0.0,
            index,
        )
        previous = latest.get(identity)
        if previous is None or rank > previous[0]:
            latest[identity] = (rank, record)

    if not latest:
        return 0

    def is_skip(annotation: dict) -> bool:
        return _text(annotation.get("category")).strip().casefold() == "skip"

    hidden = 0
    for record in records:
        if (_text(record.get("kind")).strip() or "article") != "article":
            continue
        identities: list[tuple] = []
        guid = _record_guid(record)
        if guid:
            identities.append(("guid", guid))
        file = _canonical_file(record.get("file"))
        if file:
            offset = record.get("offset")
            if _valid_offset(offset):
                identities.append(("file_offset", file, offset))
            identities.append(("file", file))
        matches = [
            latest[identity][1]
            for identity in identities
            if identity in latest
        ]
        if not matches:
            continue
        chosen = max(
            matches,
            key=lambda item: (
                1 if _parse_dt(item.get("classified_at")) else 0,
                (_parse_dt(item.get("classified_at")) or datetime.min.replace(tzinfo=timezone.utc)).timestamp(),
            ),
        )
        if is_skip(chosen):
            hidden += 1
    return hidden


def _record_path(archive_root: Path, record_file: str) -> Path:
    path = Path(record_file)
    if path.is_absolute():
        return path
    if path.parts and path.parts[0] == "archive":
        return archive_root.parent / path
    return archive_root / path


def _read_body(archive_root: Path, record: dict, files_cache: dict[Path, bytes | None]) -> str | None:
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
        if path not in files_cache:
            try:
                files_cache[path] = path.read_bytes()
            except OSError:
                files_cache[path] = None
        raw = files_cache[path]
        if raw is None:
            return None
        try:
            return raw[body_offset:body_offset + body_len].decode("utf-8")
        except UnicodeDecodeError:
            return None
    offset = record.get("offset")
    length = record.get("length")
    if not _valid_offset(offset):
        return None
    try:
        parsed = md_archive.read_record(path, offset, length)
    except (OSError, ValueError):
        return None
    return str(parsed.get("body") or "")


def _load_config_feeds(path: str | Path | None) -> list[dict]:
    if not path:
        return []
    target = Path(path)
    if not target.is_file():
        return []
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows: list[dict] = []
    for category in data.get("category") or []:
        if not isinstance(category, dict):
            continue
        category_name = _text(category.get("name")).strip()
        for feed in category.get("feed") or []:
            if not isinstance(feed, dict):
                continue
            title = _text(feed.get("title")).strip()
            feed_url = _text(feed.get("url")).strip()
            site_url = _text(feed.get("site")).strip()
            if not (title or feed_url or site_url):
                continue
            rows.append(
                {
                    "title": title,
                    "feed_url": feed_url,
                    "site_url": site_url,
                    "category": category_name,
                    "manual_skip": bool(feed.get("skip")),
                    "priority": feed.get("priority"),
                }
            )
    return rows


def _load_state_feeds(path: str | Path | None) -> dict:
    if not path:
        return {}
    target = Path(path)
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    feeds = data.get("feeds")
    return feeds if isinstance(feeds, dict) else {}


def _load_indexes(feeds_dir: Path) -> list[dict]:
    indexes: list[dict] = []
    if not feeds_dir.is_dir():
        return indexes
    for path in sorted(feeds_dir.glob("*.jsonl")):
        try:
            header, records = md_archive.read_feed_index(path)
        except (OSError, ValueError):
            continue
        if not header:
            continue
        indexes.append({"header": header, "records": records, "stem": path.stem})
    return indexes


def _longest_common_prefix(values: list[str]) -> str:
    """Longest character prefix shared by all non-empty values."""
    items = [value for value in values if value]
    if not items:
        return ""
    shortest = min(items)
    longest = max(items)
    for index, char in enumerate(shortest):
        if char != longest[index]:
            return shortest[:index]
    return shortest


def _classify_full_text(article_count: int, body_chars: list[int], state: dict) -> str:
    reason = _text(state.get("disabled_reason")).lower()
    error_kind = _text(state.get("error_kind")).lower()
    if "does not provide full text" in reason or error_kind == "no_full_text":
        return "excerpt"
    if not body_chars:
        return "unknown"
    if len(body_chars) < MIN_FULL_TEXT_SAMPLE:
        return "insufficient"
    short_ratio = sum(1 for length in body_chars if length < MIN_FULL_TEXT_CHARS) / len(body_chars)
    if short_ratio >= 0.9:
        return "excerpt"
    if short_ratio <= 0.5:
        return "full"
    return "mixed"


def _domain_age_info(
    domain: str,
    cache: dict,
    now: datetime,
) -> dict:
    info = {
        "domain_age_status": "unknown",
        "domain_age_days": None,
        "domain_age_years": None,
        "domain_created": None,
        "domain_age_source": None,
        "domain_age_error": "",
        "shared_hosting": False,
        "multi_blog_domain": False,
    }
    if not domain:
        info["domain_age_status"] = "no_domain"
        return info
    if is_shared_hosting(domain):
        info["domain_age_status"] = "shared"
        info["shared_hosting"] = True
        return info
    lookup = get_cached_lookup(domain, cache, now=now, allow_stale=True)
    if lookup is None:
        return info
    if lookup.status == "skipped":
        info["domain_age_status"] = "shared"
        info["shared_hosting"] = True
        return info
    if lookup.status == "ok" and lookup.created:
        days = age_days(lookup.created, now=now)
        info["domain_age_status"] = "known"
        info["domain_age_days"] = days
        info["domain_age_years"] = round(days / 365.25, 1) if days is not None else None
        info["domain_created"] = lookup.created
        info["domain_age_source"] = lookup.source
        return info
    info["domain_age_status"] = "error"
    info["domain_age_error"] = lookup.error
    return info


def _host_key(host) -> str:
    normalized = _text(host).strip().rstrip(".").lower()
    if normalized.startswith("www."):
        normalized = normalized[4:]
    return normalized


def _url_host(value) -> str:
    raw = _text(value).strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        return (urlsplit(raw).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _suppress_multi_blog_domain_ages(rows: list[dict]) -> None:
    """Hide WHOIS ages for domains shared by multiple distinct site hosts.

    Free subdomain providers such as ``eu.org`` (and multi-blog setups like
    ``*.sol.build``) map many independent blogs to one registrable domain.
    The cached WHOIS record is left untouched, but showing it as a blog's age
    is misleading, so the row becomes ``domain_age_status="multi_blog"``.
    Duplicate feeds for the same site host (with or without ``www.``) do not
    count as multiple blogs.
    """
    hosts_by_domain: dict[str, set[str]] = {}
    for row in rows:
        domain = _text(row.get("site_domain")).strip()
        if not domain:
            continue
        host = _host_key(
            _url_host(row.get("site_url")) or _url_host(row.get("feed_url"))
        )
        hosts_by_domain.setdefault(domain, set()).add(host or domain)
    shared_domains = {
        domain for domain, hosts in hosts_by_domain.items() if len(hosts) > 1
    }
    if not shared_domains:
        return
    for row in rows:
        if row.get("site_domain") not in shared_domains:
            continue
        if row.get("domain_age_status") == "shared":
            continue
        row["domain_age_status"] = "multi_blog"
        row["domain_age_days"] = None
        row["domain_age_years"] = None
        row["domain_created"] = None
        row["domain_age_source"] = None
        row["domain_age_error"] = ""
        row["multi_blog_domain"] = True


def _load_birthdays(path: str | Path | None) -> dict[str, dict]:
    """Load compact blog-birthday probe results keyed by normalized host."""
    if not path:
        return {}
    target = Path(path)
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return {}
    by_host: dict[str, dict] = {}
    for item in data["results"]:
        if not isinstance(item, dict):
            continue
        host = _host_key(item.get("host"))
        birthday = _text(item.get("birthday")).strip()
        if not host or not birthday:
            continue
        by_host.setdefault(host, item)
    return by_host


def _birthday_info(
    site_domain: str,
    feed_domain: str,
    birthdays: dict[str, dict],
    now: datetime,
) -> dict:
    info = {
        "blog_birthday": None,
        "blog_birthday_confidence": None,
        "blog_birthday_method": None,
        "blog_birthday_years": None,
        "blog_birthday_evidence_url": "",
        "blog_birthday_evidence_detail": "",
        "blog_birthday_checked_at": "",
    }
    entry = birthdays.get(_host_key(site_domain)) or birthdays.get(_host_key(feed_domain))
    if not entry:
        return info
    birthday = _text(entry.get("birthday")).strip()
    if not birthday:
        return info
    info["blog_birthday"] = birthday
    info["blog_birthday_confidence"] = _text(entry.get("confidence")).strip() or None
    info["blog_birthday_method"] = _text(entry.get("method")).strip() or None
    info["blog_birthday_evidence_url"] = _text(entry.get("evidence_url")).strip()
    info["blog_birthday_evidence_detail"] = _text(entry.get("evidence_detail")).strip()
    info["blog_birthday_checked_at"] = _text(entry.get("checked_at")).strip()
    birthday_dt = _parse_dt(birthday)
    if birthday_dt is not None:
        days = max((now - birthday_dt).total_seconds() / 86400.0, 0.0)
        info["blog_birthday_years"] = round(days / 365.25, 1)
    return info


def _build_index_stats(
    records: list[dict],
    archive_root: Path,
    now: datetime,
    feed_domain: str,
    files_cache: dict[Path, bytes | None],
    state: dict,
) -> dict:
    articles = 0
    hidden = _hidden_count(records)
    published: list[datetime] = []
    authors: set[str] = set()
    domains: Counter = Counter()
    links: list[str] = []
    body_chars: list[int] = []
    latest_link = ""
    latest_link_dt: datetime | None = None
    cutoff_7d = now.timestamp() - 7 * 86400
    cutoff_30d = now.timestamp() - 30 * 86400
    articles_7d = 0
    articles_30d = 0

    for record in records:
        if (_text(record.get("kind")).strip() or "article") != "article":
            continue
        articles += 1
        published_dt = _parse_dt(record.get("published"))
        if published_dt is not None:
            published.append(published_dt)
            if published_dt.timestamp() >= cutoff_7d:
                articles_7d += 1
            if published_dt.timestamp() >= cutoff_30d:
                articles_30d += 1
        author = _text(record.get("author")).strip()
        if author:
            authors.add(author.casefold())
        link = _text(record.get("link")).strip()
        if link:
            links.append(link)
            domain = domain_from_url(link)
            if domain:
                domains[domain] += 1
            if latest_link_dt is None or (
                published_dt is not None and published_dt >= latest_link_dt
            ):
                latest_link = link
                latest_link_dt = published_dt
        body = _read_body(archive_root, record, files_cache)
        if body is not None:
            body_chars.append(body_metrics(body.strip())["prose_chars"])

    earliest = min(published) if published else None
    latest = max(published) if published else None
    posts_per_month = None
    if earliest is not None and articles > 0:
        span_days = max((now - earliest).total_seconds() / 86400.0, 1.0)
        months = max(span_days / MONTH_DAYS, 1.0)
        posts_per_month = round(articles / months, 1)

    external = 0
    matched = 0
    if feed_domain:
        for domain, count in domains.items():
            matched += count
            if domain != feed_domain:
                external += count
    external_ratio = round(external / matched, 3) if matched else None
    top_domains = [
        {"domain": domain, "articles": count}
        for domain, count in sorted(domains.items(), key=lambda item: (-item[1], item[0]))[:5]
    ]
    primary_domain = top_domains[0]["domain"] if top_domains else ""
    short_ratio = None
    if body_chars:
        short_ratio = round(
            sum(1 for length in body_chars if length < MIN_FULL_TEXT_CHARS) / len(body_chars),
            3,
        )
    return {
        "articles": articles,
        "hidden_articles": min(hidden, articles),
        "visible_articles": max(articles - min(hidden, articles), 0),
        "articles_7d": articles_7d,
        "articles_30d": articles_30d,
        "earliest_published": _iso(earliest),
        "latest_published": _iso(latest),
        "posts_per_month": posts_per_month,
        "median_body_chars": int(statistics.median(body_chars)) if body_chars else None,
        "short_body_ratio": short_ratio,
        "body_sample_size": len(body_chars),
        "author_count": len(authors),
        "authors": sorted(authors),
        "multi_author": len(authors) >= 2 if authors else None,
        "article_domains": top_domains,
        "article_domain": primary_domain,
        "external_articles": external if feed_domain else None,
        "matched_articles": matched if feed_domain else None,
        "external_link_ratio": external_ratio,
        "cross_domain": (external > 0) if feed_domain and matched else None,
        "sample_article_link": latest_link,
        "article_link_prefix": _longest_common_prefix(links),
        "full_text": _classify_full_text(articles, body_chars, state),
    }


def _primary_status(manual_skip: bool, has_state: bool, state: dict) -> str:
    if manual_skip:
        return "manual_skip"
    if bool(state.get("disabled")):
        return "disabled"
    if not has_state:
        return "never_fetched"
    if int(state.get("consecutive_failures") or 0) > 0:
        return "failing"
    return "active"


def build_feed_summary(
    feeds_config: str | Path | None = "feeds.toml",
    feeds_dir: str | Path = "feeds",
    *,
    archive_dir: str | Path = "archive",
    feed_state: str | Path | None = "feed_state.json",
    whois_cache: str | Path | None = ".whois-cache.json",
    birthdays: str | Path | None = "blog_birthdays.json",
    output_ids: dict[str, str] | None = None,
    now: datetime | str | None = None,
) -> dict:
    """Build the complete summary document from existing workspace inputs."""
    if isinstance(now, str):
        now_dt = _parse_dt(now)
    elif isinstance(now, datetime):
        if now.tzinfo is None:
            now_dt = now.replace(tzinfo=timezone.utc)
        else:
            now_dt = now.astimezone(timezone.utc)
    else:
        now_dt = None
    now_dt = now_dt or datetime.now(timezone.utc)
    archive_root = Path(archive_dir)
    if archive_root.name != "archive" and (archive_root / "archive").is_dir():
        archive_root = archive_root / "archive"
    feeds_path = Path(feeds_dir)
    output_ids = output_ids or {}
    cache = load_cache(whois_cache) if whois_cache else {"v": 1, "domains": {}}
    birthday_by_host = _load_birthdays(birthdays)
    state_feeds = _load_state_feeds(feed_state)
    state_by_canonical: dict[str, dict] = {}
    for url, info in state_feeds.items():
        key = canonical_url(url) or _text(url).strip()
        if key and isinstance(info, dict):
            state_by_canonical.setdefault(key, info)

    indexes = _load_indexes(feeds_path)
    index_by_url: dict[str, dict] = {}
    index_by_id: dict[str, dict] = {}
    for index in indexes:
        header = index["header"]
        feed_id = _text(header.get("feed_id")).strip() or index["stem"]
        index["feed_id"] = feed_id
        feed_url = _text(header.get("feed_url")).strip()
        key = canonical_url(feed_url) or feed_url
        if key:
            index_by_url.setdefault(key, index)
        index_by_id.setdefault(feed_id, index)

    configured = _load_config_feeds(feeds_config)
    rows: list[dict] = []
    used_indexes: set[str] = set()
    files_cache: dict[Path, bytes | None] = {}

    def make_row(config_entry: dict | None, index: dict | None) -> dict:
        entry = config_entry or {}
        header = index["header"] if index else {}
        feed_url = _text(entry.get("feed_url") or header.get("feed_url")).strip()
        site_url = _text(entry.get("site_url") or header.get("site_url")).strip()
        title = _text(entry.get("title") or header.get("title")).strip()
        feed_id = (
            _text(header.get("feed_id")).strip()
            or (index["stem"] if index else "")
            or md_archive.feed_id(feed_url, site_url, title)
        )
        if not title:
            title = feed_id or feed_url or site_url
        state = state_feeds.get(feed_url)
        if not isinstance(state, dict):
            state = state_by_canonical.get(canonical_url(feed_url) or feed_url, {})
        has_state = bool(state)
        manual_skip = bool(entry.get("manual_skip")) if config_entry is not None else False
        status = _primary_status(manual_skip, has_state, state)
        feed_domain = domain_from_url(feed_url) or domain_from_url(site_url)
        site_domain = domain_from_url(site_url) or feed_domain
        stats_records = index["records"] if index else []
        stats = _build_index_stats(
            stats_records, archive_root, now_dt, feed_domain, files_cache, state
        )
        age_info = _domain_age_info(site_domain, cache, now_dt)
        birthday_info = _birthday_info(
            _url_host(site_url) or site_domain,
            _url_host(feed_url) or feed_domain,
            birthday_by_host,
            now_dt,
        )
        output_id = output_ids.get(feed_id) if index else ""
        if index and not output_id:
            output_id = _slug(feed_id, _slug(index["stem"]))
        per_feed_href = f"feeds/{output_id}.html" if output_id else ""
        favicon_domain = site_domain or domain_from_url(feed_url)
        favicon_url = (
            f"https://www.google.com/s2/favicons?domain={quote(favicon_domain, safe='')}&sz=64"
            if favicon_domain
            else ""
        )
        row = {
            "feed_id": feed_id,
            "title": title,
            "category": _text(entry.get("category")).strip(),
            "priority": entry.get("priority"),
            "site_url": _safe_http_url(site_url),
            "feed_url": _safe_http_url(feed_url),
            "site_domain": site_domain,
            "feed_domain": feed_domain,
            "favicon_url": favicon_url,
            "per_feed_href": per_feed_href,
            "manual_skip": manual_skip,
            "has_state": has_state,
            "disabled": bool(state.get("disabled")),
            "disabled_reason": _text(state.get("disabled_reason")),
            "error_kind": _text(state.get("error_kind")),
            "last_error": _text(state.get("last_error")),
            "consecutive_failures": int(state.get("consecutive_failures") or 0),
            "retry_at": _text(state.get("retry_at")),
            "last_ok": _text(state.get("last_ok")),
            "last_attempt": _text(state.get("last_attempt")),
            "status": status,
            "is_aggregator": bool(state.get("is_aggregator")),
        }
        row.update(stats)
        row.update(age_info)
        row.update(birthday_info)
        return row

    for entry in configured:
        key = canonical_url(entry["feed_url"]) or entry["feed_url"]
        index = index_by_url.get(key)
        if index is None and entry["feed_url"]:
            derived_id = md_archive.feed_id(
                entry["feed_url"], entry["site_url"], entry["title"]
            )
            index = index_by_id.get(derived_id)
        if index is not None:
            used_indexes.add(index["feed_id"])
        rows.append(make_row(entry, index))

    for index in indexes:
        if index["feed_id"] in used_indexes:
            continue
        rows.append(make_row(None, index))

    rows.sort(key=lambda row: (row["title"].casefold(), row["feed_id"]))
    _suppress_multi_blog_domain_ages(rows)
    status_counts = Counter(row["status"] for row in rows)
    totals = {
        "feed_rows": len(rows),
        "configured_feeds": len(configured),
        "manual_skip": sum(1 for row in rows if row["manual_skip"]),
        "auto_disabled": sum(1 for row in rows if row["disabled"]),
        "disabled_only": status_counts.get("disabled", 0),
        "never_fetched": status_counts.get("never_fetched", 0),
        "failing": status_counts.get("failing", 0),
        "active": status_counts.get("active", 0),
        "feed_indexes": len(indexes),
        "feeds_with_articles": sum(1 for row in rows if row["articles"] > 0),
        "archived_articles": sum(row["articles"] for row in rows),
        "hidden_articles": sum(row["hidden_articles"] for row in rows),
        "visible_articles": sum(row["visible_articles"] for row in rows),
        "aggregator_feeds": sum(1 for row in rows if row["is_aggregator"]),
        "cross_domain_feeds": sum(1 for row in rows if row["cross_domain"]),
        "multi_author_feeds": sum(1 for row in rows if row["multi_author"]),
        "domain_age_known_feeds": sum(
            1 for row in rows if row["domain_age_status"] == "known"
        ),
        "domain_age_shared_feeds": sum(
            1 for row in rows if row["domain_age_status"] == "shared"
        ),
        "domain_age_multi_blog_feeds": sum(
            1 for row in rows if row["domain_age_status"] == "multi_blog"
        ),
        "domain_age_unknown_feeds": sum(
            1 for row in rows if row["domain_age_status"] in {"unknown", "error", "no_domain"}
        ),
        "birthday_known_feeds": sum(1 for row in rows if row["blog_birthday"]),
        "birthday_high_confidence_feeds": sum(
            1 for row in rows if row["blog_birthday_confidence"] == "high"
        ),
        "birthday_medium_confidence_feeds": sum(
            1 for row in rows if row["blog_birthday_confidence"] == "medium"
        ),
        "birthday_low_confidence_feeds": sum(
            1 for row in rows if row["blog_birthday_confidence"] == "low"
        ),
    }
    # Global unique articles (GUID when present, otherwise link or archive identity).
    unique_keys: set[str] = set()
    for index in indexes:
        feed_id = index["feed_id"]
        for record in index["records"]:
            if (_text(record.get("kind")).strip() or "article") != "article":
                continue
            guid = _record_guid(record)
            link = _text(record.get("link")).strip()
            if guid:
                unique_keys.add("guid:" + guid)
            elif link:
                unique_keys.add("link:" + link)
            else:
                unique_keys.add(
                    f"ref:{feed_id}:{_text(record.get('file'))}:{record.get('offset')}"
                )
    totals["unique_articles"] = len(unique_keys)
    return {
        "generated_at": _iso(now_dt),
        "totals": totals,
        "feeds": rows,
    }


SUMMARY_CSS = """\
:root {
  color-scheme: light dark;
  --fg: #1b1b1b;
  --muted: #5f6368;
  --bg: #ffffff;
  --panel: #f6f7f9;
  --border: #d9dde3;
  --link: #0b5cad;
  --ok-bg: #e6f4ea;
  --ok-fg: #176b33;
  --warn-bg: #fff4e0;
  --warn-fg: #8a5300;
  --bad-bg: #fdecea;
  --bad-fg: #9a2a1f;
}
@media (prefers-color-scheme: dark) {
  :root {
    --fg: #e8e8e8;
    --muted: #a5a5a5;
    --bg: #151515;
    --panel: #1e1e1e;
    --border: #333333;
    --link: #7cb7ff;
    --ok-bg: #17351f;
    --ok-fg: #8ddba4;
    --warn-bg: #3b2a12;
    --warn-fg: #f0c47a;
    --bad-bg: #3b1a17;
    --bad-fg: #f3a39a;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 2rem 1.25rem 4rem;
  color: var(--fg);
  background: var(--bg);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif;
}
main { max-width: 96rem; margin: 0 auto; }
a { color: var(--link); }
h1 { margin: 0 0 0.25rem; line-height: 1.25; }
nav { margin-bottom: 1rem; }
.meta { color: var(--muted); font-size: 0.88rem; }
.cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(10.5rem, 1fr));
  gap: 0.6rem;
  margin: 1rem 0 1.25rem;
}
.card {
  padding: 0.65rem 0.8rem;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--panel);
}
.card .value { font-size: 1.35rem; font-weight: 650; line-height: 1.2; }
.card .label { color: var(--muted); font-size: 0.8rem; }
.controls {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 0.6rem;
  margin: 0 0 0.75rem;
}
.controls input[type="search"] {
  min-width: 16rem;
  flex: 1 1 22rem;
  padding: 0.45rem 0.65rem;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--bg);
  color: var(--fg);
  font: inherit;
}
.chips { display: flex; flex-wrap: wrap; gap: 0.35rem; }
.chip {
  padding: 0.3rem 0.6rem;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--bg);
  color: var(--fg);
  font: inherit;
  font-size: 0.82rem;
  cursor: pointer;
}
.chip[aria-pressed="true"] {
  border-color: var(--link);
  background: var(--link);
  color: var(--bg);
}
.table-wrap { overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; }
table { border-collapse: collapse; width: 100%; font-size: 0.86rem; }
th, td {
  padding: 0.5rem 0.55rem;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: top;
}
th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--panel);
  white-space: nowrap;
  font-weight: 600;
}
th button {
  padding: 0;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  text-align: left;
}
th button:hover { color: var(--link); }
th[data-state="asc"] button::after { content: " ▲"; font-size: 0.7rem; }
th[data-state="desc"] button::after { content: " ▼"; font-size: 0.7rem; }
tbody tr:hover { background: var(--panel); }
tbody tr:last-child td { border-bottom: 0; }
.feed-cell { min-width: 13rem; max-width: 20rem; }
.url-cell { min-width: 12rem; max-width: 22rem; overflow-wrap: anywhere; }
.feed-title { display: flex; align-items: center; gap: 0.45rem; font-weight: 600; }
.feed-title a { overflow-wrap: anywhere; }
.favicon {
  position: relative;
  display: inline-flex;
  flex: 0 0 20px;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: 4px;
  background: var(--panel);
  color: var(--muted);
  font-size: 0.75rem;
  font-weight: 700;
  overflow: hidden;
}
.favicon img { position: absolute; inset: 0; width: 20px; height: 20px; }
.sub { color: var(--muted); font-size: 0.78rem; line-height: 1.35; overflow-wrap: anywhere; }
.article-link {
  display: block;
  max-width: 16rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.site-link {
  display: block;
  max-width: 14rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.badge {
  display: inline-block;
  padding: 0.08rem 0.42rem;
  border-radius: 999px;
  font-size: 0.75rem;
  font-weight: 600;
  white-space: nowrap;
}
.badge.ok { background: var(--ok-bg); color: var(--ok-fg); }
.badge.warn { background: var(--warn-bg); color: var(--warn-fg); }
.badge.bad { background: var(--bad-bg); color: var(--bad-fg); }
.badge.neutral { background: var(--panel); color: var(--muted); border: 1px solid var(--border); }
.nowrap { white-space: nowrap; }
.notes { margin-top: 1.25rem; color: var(--muted); font-size: 0.82rem; }
.notes li { margin-bottom: 0.25rem; }
.empty { padding: 1rem; color: var(--muted); font-style: italic; }
"""

SUMMARY_JS = r"""(() => {
  "use strict";
  const table = document.getElementById("feed-table");
  const tbody = document.getElementById("feed-rows");
  const overview = document.getElementById("overview");
  const filters = document.getElementById("filters");
  const search = document.getElementById("search");
  const resultCount = document.getElementById("result-count");
  if (!table || !tbody || !overview || !filters || !search || !resultCount) return;

  const STATUS_LABELS = {
    active: "Active",
    manual_skip: "Manual skip",
    disabled: "Disabled",
    never_fetched: "Never fetched",
    failing: "Failing",
  };
  const FULLTEXT_LABELS = {
    full: ["Full text", "ok"],
    mixed: ["Mixed", "warn"],
    excerpt: ["Excerpt", "bad"],
    insufficient: ["Sample too small", "neutral"],
    unknown: ["Unknown", "neutral"],
  };
  const FULLTEXT_RANK = { full: 0, mixed: 1, excerpt: 2, insufficient: 3, unknown: 4 };
  const STATUS_RANK = { active: 0, failing: 1, disabled: 2, manual_skip: 3, never_fetched: 4 };
  const FILTERS = [
    ["all", "All"],
    ["active", "Active"],
    ["failing", "Failing"],
    ["manual_skip", "Manual skip"],
    ["disabled", "Auto disabled"],
    ["disabled_only", "Disabled (not skipped)"],
    ["never_fetched", "Never fetched"],
    ["with_articles", "Has articles"],
    ["aggregator", "Aggregator"],
    ["excerpt", "Excerpt-like"],
    ["cross_domain", "Cross-domain links"],
    ["age_known", "Domain age known"],
    ["age_unknown", "Domain age TODO"],
    ["birthday_known", "Birthday known"],
  ];
  let activeFilter = "all";
  let sortKey = "articles";
  let sortDir = -1;
  let feedData = [];

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  };
  const safeUrl = (value, base) => {
    const raw = value == null ? "" : String(value).trim();
    if (!raw) return "";
    try {
      const url = new URL(raw, base || location.href);
      if (url.protocol === "http:" || url.protocol === "https:") return url.href;
    } catch (_) {
      return "";
    }
    return "";
  };
  const fmtDate = (value) => {
    if (!value) return "";
    const raw = String(value);
    return raw.length >= 10 ? raw.slice(0, 10) : raw;
  };
  const fmtPct = (value) => {
    if (value == null || Number.isNaN(Number(value))) return "";
    return `${Math.round(Number(value) * 100)}%`;
  };
  const fmtNumber = (value) => {
    if (value == null) return "";
    if (typeof value === "number") {
      return Number.isFinite(value) ? value.toLocaleString() : "";
    }
    return String(value);
  };
  const parseTime = (value) => {
    if (!value) return null;
    const ms = Date.parse(String(value));
    return Number.isFinite(ms) ? ms : null;
  };
  const cmp = (a, b) => {
    // Null/undefined always sort last regardless of direction.
    const aNull = a == null || a === "";
    const bNull = b == null || b === "";
    if (aNull && bNull) return 0;
    if (aNull) return 1;
    if (bNull) return -1;
    if (typeof a === "number" && typeof b === "number") return a - b;
    if (typeof a === "boolean" && typeof b === "boolean") return Number(a) - Number(b);
    return String(a).localeCompare(String(b), undefined, { sensitivity: "base" });
  };
  const SORT_ACCESSORS = {
    title: (row) => row.title || row.feed_id,
    status: (row) => STATUS_RANK[row.status] ?? 9,
    articles: (row) => Number(row.articles || 0),
    posts_per_month: (row) => (row.posts_per_month == null ? null : Number(row.posts_per_month)),
    earliest_published: (row) => parseTime(row.earliest_published),
    blog_birthday: (row) => parseTime(row.blog_birthday),
    domain_age_years: (row) => (row.domain_age_status === "known" ? Number(row.domain_age_years) : null),
    full_text: (row) => FULLTEXT_RANK[row.full_text] ?? 9,
    author_count: (row) => (row.author_count > 0 ? Number(row.author_count) : null),
    is_aggregator: (row) => Boolean(row.is_aggregator),
    external_link_ratio: (row) => (row.external_link_ratio == null ? null : Number(row.external_link_ratio)),
    last_ok: (row) => parseTime(row.last_ok),
  };

  const matchesFilter = (row, name) => {
    switch (name) {
      case "all": return true;
      case "active": return row.status === "active";
      case "failing": return row.status === "failing";
      case "manual_skip": return row.status === "manual_skip";
      case "disabled": return Boolean(row.disabled);
      case "disabled_only": return row.status === "disabled";
      case "never_fetched": return row.status === "never_fetched";
      case "with_articles": return Number(row.articles || 0) > 0;
      case "aggregator": return Boolean(row.is_aggregator);
      case "excerpt": return row.full_text === "excerpt";
      case "cross_domain": return row.cross_domain === true;
      case "age_known": return row.domain_age_status === "known";
      case "age_unknown": return ["unknown", "error", "no_domain"].includes(row.domain_age_status);
      case "birthday_known": return Boolean(row.blog_birthday);
      default: return true;
    }
  };

  const renderCards = (totals) => {
    const cards = [
      ["Configured feeds", totals.configured_feeds],
      ["Active", totals.active],
      ["Manual skip", totals.manual_skip],
      ["Auto disabled", totals.auto_disabled],
      ["Disabled (not skipped)", totals.disabled_only],
      ["Never fetched", totals.never_fetched],
      ["Failing", totals.failing],
      ["With articles", totals.feeds_with_articles],
      ["Archived articles", totals.archived_articles],
      ["Visible articles", totals.visible_articles],
      ["Hidden articles", totals.hidden_articles],
      ["Aggregators", totals.aggregator_feeds],
      ["Domain age known", `${totals.domain_age_known_feeds} / ${totals.feed_rows}`],
      ["Birthday known", `${totals.birthday_known_feeds} / ${totals.feed_rows}`],
    ];
    const frag = document.createDocumentFragment();
    for (const [label, value] of cards) {
      const card = el("div", "card");
      card.append(el("div", "value", fmtNumber(value)), el("div", "label", label));
      frag.append(card);
    }
    overview.replaceChildren(frag);
  };

  const renderFilters = (totals) => {
    const counts = {
      all: totals.feed_rows,
      active: totals.active,
      failing: totals.failing,
      manual_skip: totals.manual_skip,
      disabled: totals.auto_disabled,
      disabled_only: totals.disabled_only,
      never_fetched: totals.never_fetched,
      with_articles: totals.feeds_with_articles,
      aggregator: totals.aggregator_feeds,
      excerpt: feedData.filter((row) => row.full_text === "excerpt").length,
      cross_domain: totals.cross_domain_feeds,
      age_known: totals.domain_age_known_feeds,
      age_unknown: totals.domain_age_unknown_feeds,
      birthday_known: totals.birthday_known_feeds,
    };
    const frag = document.createDocumentFragment();
    for (const [key, label] of FILTERS) {
      const button = el("button", "chip", `${label} (${counts[key] ?? 0})`);
      button.type = "button";
      button.dataset.filter = key;
      button.setAttribute("aria-pressed", key === activeFilter ? "true" : "false");
      button.addEventListener("click", () => {
        activeFilter = key;
        renderFilters(totals);
        renderRows();
      });
      frag.append(button);
    }
    filters.replaceChildren(frag);
  };

  const badge = (text, tone) => el("span", `badge ${tone || "neutral"}`, text);

  const statusCell = (row) => {
    const td = el("td");
    const labels = {
      active: ["Active", "ok"],
      manual_skip: ["Manual skip", "warn"],
      disabled: ["Auto disabled", "bad"],
      never_fetched: ["Never fetched", "neutral"],
      failing: ["Failing", "warn"],
    };
    const [label, tone] = labels[row.status] || [row.status, "neutral"];
    td.append(badge(label, tone));
    if (row.manual_skip && row.disabled) {
      td.append(el("div", "sub", "also auto disabled"));
    }
    if (row.disabled && row.disabled_reason) {
      const reason = el("div", "sub", row.disabled_reason);
      reason.title = row.disabled_reason;
      td.append(reason);
    }
    if (row.consecutive_failures > 0) {
      td.append(el("div", "sub", `${row.consecutive_failures} consecutive failure(s)`));
    }
    if (row.error_kind && row.error_kind !== "no_full_text") {
      td.append(el("div", "sub", `kind: ${row.error_kind}`));
    }
    return td;
  };

  const feedCell = (row) => {
    const td = el("td", "feed-cell");
    const titleLine = el("div", "feed-title");
    const fav = el("span", "favicon", (row.title || row.site_domain || "?").trim().slice(0, 1).toUpperCase());
    const faviconUrl = safeUrl(row.favicon_url, location.href);
    if (faviconUrl) {
      const img = document.createElement("img");
      img.src = faviconUrl;
      img.alt = "";
      img.width = 20;
      img.height = 20;
      img.loading = "lazy";
      img.decoding = "async";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.remove(), { once: true });
      fav.append(img);
    }
    titleLine.append(fav);
    const href = safeUrl(row.per_feed_href, location.href) || safeUrl(row.site_url, location.href);
    const title = el(href ? "a" : "span", null, row.title || row.feed_id);
    if (href) title.href = href;
    titleLine.append(title);
    td.append(titleLine);
    const subBits = [];
    if (row.site_domain) subBits.push(row.site_domain);
    if (row.category) subBits.push(row.category);
    if (row.priority != null) subBits.push(`priority ${row.priority}`);
    if (subBits.length) td.append(el("div", "sub", subBits.join(" · ")));
    return td;
  };

  const countCell = (row) => {
    const td = el("td", "nowrap");
    td.append(el("div", null, fmtNumber(row.articles)));
    const bits = [];
    if (row.articles_7d) bits.push(`7d ${row.articles_7d}`);
    if (row.articles_30d) bits.push(`30d ${row.articles_30d}`);
    if (row.hidden_articles) bits.push(`hidden ${row.hidden_articles}`);
    if (bits.length) td.append(el("div", "sub", bits.join(" · ")));
    return td;
  };

  const fullTextCell = (row) => {
    const td = el("td");
    const [label, tone] = FULLTEXT_LABELS[row.full_text] || [row.full_text, "neutral"];
    td.append(badge(label, tone));
    const bits = [];
    if (row.median_body_chars != null) bits.push(`median ${row.median_body_chars} chars`);
    if (row.short_body_ratio != null) bits.push(`<500: ${fmtPct(row.short_body_ratio)}`);
    if (bits.length) td.append(el("div", "sub", bits.join(" · ")));
    return td;
  };

  const domainAgeCell = (row) => {
    const td = el("td", "nowrap");
    const setTitle = (node, text) => {
      if (!text) return node;
      node.title = text;
      td.title = text;
      return node;
    };
    if (row.domain_age_status === "known") {
      const bits = [];
      if (row.domain_created) bits.push(`since ${row.domain_created}`);
      if (row.domain_age_source) bits.push(row.domain_age_source);
      const detail = bits.join(" · ");
      td.append(
        setTitle(
          el("div", null, row.domain_age_years != null ? `${row.domain_age_years}y` : "known"),
          detail ? `Domain age: ${detail}` : "Domain age known",
        ),
      );
    } else if (row.domain_age_status === "shared") {
      td.append(setTitle(badge("Shared hosting", "neutral"), "Shared hosting platform: WHOIS age ignored"));
    } else if (row.domain_age_status === "multi_blog") {
      td.append(setTitle(badge("Shared domain", "neutral"), "Multiple blogs share this domain; WHOIS age hidden"));
    } else if (row.domain_age_status === "error") {
      td.append(setTitle(badge("Lookup error", "warn"), row.domain_age_error || "WHOIS lookup error"));
    } else {
      td.append(setTitle(badge("Unknown", "neutral"), "TODO: not in WHOIS cache"));
    }
    return td;
  };

  const authorsCell = (row) => {
    const td = el("td");
    if (row.author_count > 0) {
      td.append(el("div", null, row.multi_author ? `Yes (${row.author_count})` : "No (1 known)"));
      if (row.authors && row.authors.length) {
        const names = el("div", "sub", row.authors.slice(0, 3).join(", ") + (row.authors.length > 3 ? ` +${row.authors.length - 3}` : ""));
        names.title = row.authors.join(", ");
        td.append(names);
      }
    } else {
      td.append(el("div", "sub", "Unknown (author metadata missing)"));
    }
    return td;
  };

  const aggregatorCell = (row) => {
    const td = el("td");
    td.append(el("div", null, row.is_aggregator ? "Yes" : "No"));
    if (row.external_link_ratio != null) {
      td.append(el("div", "sub", `external links ${fmtPct(row.external_link_ratio)}`));
    }
    return td;
  };

  const rssCell = (row) => {
    const td = el("td", "url-cell");
    const href = safeUrl(row.feed_url, location.href);
    if (href) {
      const shown = row.feed_url.replace(/^https?:\/\//i, "");
      const link = el("a", null, shown);
      link.href = href;
      link.title = row.feed_url;
      td.append(link);
    } else {
      td.append(el("div", "sub", "—"));
    }
    if (row.site_url) {
      const siteHref = safeUrl(row.site_url, location.href);
      if (siteHref) {
        const shownSite = row.site_url.replace(/^https?:\/\//i, "");
        const site = el("a", "sub site-link", shownSite);
        site.href = siteHref;
        site.title = row.site_url;
        const siteLine = el("div");
        siteLine.append(site);
        td.append(siteLine);
      }
    }
    return td;
  };

  const articleLinkLabel = (row) => {
    const full = row.sample_article_link || "";
    if (!full) return "";
    const stripOrigin = (value) => String(value).replace(/^https?:\/\/[^/]+/i, "");
    const path = stripOrigin(full);
    const prefixPath = stripOrigin(row.article_link_prefix || "");
    // Drop the directory prefix shared by every article link in this feed;
    // the full URL stays in the link title and the rest is ellipsized by CSS.
    const dirEnd = prefixPath.lastIndexOf("/");
    const commonDir = dirEnd >= 0 ? prefixPath.slice(0, dirEnd + 1) : "";
    if (
      prefixPath.length < path.length &&
      commonDir.length > 1 &&
      commonDir.length < path.length &&
      path.startsWith(commonDir)
    ) {
      const rest = path.slice(commonDir.length).replace(/^\/+/, "");
      if (rest) return `…/${rest}`;
    }
    return path || full;
  };

  const articleLinksCell = (row) => {
    const td = el("td");
    if (!row.articles) {
      td.append(el("div", "sub", "—"));
      return td;
    }
    if (row.article_domain) {
      td.append(el("div", null, row.article_domain));
    }
    const bits = [];
    if (row.cross_domain === true) bits.push(`differs from feed domain (${fmtPct(row.external_link_ratio)})`);
    else if (row.cross_domain === false) bits.push("same as feed domain");
    if (row.article_domains && row.article_domains.length > 1) {
      bits.push(`+${row.article_domains.length - 1} more domain(s)`);
    }
    if (bits.length) td.append(el("div", "sub", bits.join(" · ")));
    const sample = safeUrl(row.sample_article_link, location.href);
    if (sample) {
      const link = el("a", "sub article-link", articleLinkLabel(row));
      link.href = sample;
      link.title = row.sample_article_link;
      const linkLine = el("div");
      linkLine.append(link);
      td.append(linkLine);
    }
    return td;
  };

  const monthlyCell = (row) => {
    const td = el("td", "nowrap");
    td.append(el("div", null, row.posts_per_month == null ? "—" : `~${row.posts_per_month}`));
    if (row.posts_per_month != null) td.append(el("div", "sub", "posts / month (est.)"));
    return td;
  };

  const earliestCell = (row) => {
    const td = el("td", "nowrap");
    if (row.earliest_published) {
      const date = el("div", null, fmtDate(row.earliest_published));
      date.title = row.earliest_published;
      td.append(date);
      if (row.latest_published) {
        td.append(el("div", "sub", `latest ${fmtDate(row.latest_published)}`));
      }
    } else {
      td.append(el("div", "sub", "—"));
    }
    return td;
  };

  const birthdayCell = (row) => {
    const td = el("td", "nowrap");
    if (!row.blog_birthday) {
      td.append(el("div", "sub", "—"));
      return td;
    }
    const dateNode = el("div", null, fmtDate(row.blog_birthday));
    dateNode.title = row.blog_birthday;
    td.append(dateNode);
    const bits = [];
    if (row.blog_birthday_years != null) bits.push(`~${row.blog_birthday_years}y`);
    if (row.blog_birthday_confidence) bits.push(row.blog_birthday_confidence);
    if (row.blog_birthday_method) bits.push(row.blog_birthday_method);
    if (bits.length) td.append(el("div", "sub", bits.join(" · ")));
    const evidenceHref = safeUrl(row.blog_birthday_evidence_url, location.href);
    if (evidenceHref) {
      const link = el("a", "sub", "evidence");
      link.href = evidenceHref;
      link.title = row.blog_birthday_evidence_detail || row.blog_birthday_evidence_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      td.append(link);
    } else if (row.blog_birthday_evidence_detail) {
      const detail = el("div", "sub", row.blog_birthday_evidence_detail);
      detail.title = row.blog_birthday_evidence_detail;
      td.append(detail);
    }
    return td;
  };

  const lastOkCell = (row) => {
    const td = el("td", "nowrap");
    if (row.last_ok) {
      const date = el("div", null, fmtDate(row.last_ok));
      date.title = row.last_ok;
      td.append(date);
    } else {
      td.append(el("div", "sub", "—"));
    }
    if (row.last_attempt && row.last_attempt !== row.last_ok) {
      td.append(el("div", "sub", `attempt ${fmtDate(row.last_attempt)}`));
    }
    return td;
  };

  const filteredSorted = () => {
    const query = (search.value || "").trim().toLowerCase();
    const currentFilter = activeFilter;
    const accessor = SORT_ACCESSORS[sortKey] || SORT_ACCESSORS.articles;
    const rows = feedData.filter((row) => {
      if (!matchesFilter(row, currentFilter)) return false;
      if (!query) return true;
      const haystack = [
        row.title,
        row.site_domain,
        row.feed_domain,
        row.feed_url,
        row.site_url,
        row.category,
        row.article_domain,
        ...(row.article_domains || []).map((item) => item.domain),
        ...(row.authors || []),
      ].join(" ").toLowerCase();
      return haystack.includes(query);
    });
    rows.sort((a, b) => {
      const left = accessor(a);
      const right = accessor(b);
      const leftNull = left == null || left === "";
      const rightNull = right == null || right === "";
      if (leftNull && rightNull) return String(a.title).localeCompare(String(b.title));
      if (leftNull) return 1;
      if (rightNull) return -1;
      const result = cmp(left, right);
      if (result !== 0) return result * sortDir;
      return String(a.title).localeCompare(String(b.title));
    });
    return rows;
  };

  const renderRows = () => {
    const rows = filteredSorted();
    resultCount.textContent = `${rows.length} / ${feedData.length} feeds`;
    const frag = document.createDocumentFragment();
    if (!rows.length) {
      const tr = el("tr");
      const td = el("td", "empty", "No matching feeds.");
      td.colSpan = 13;
      tr.append(td);
      frag.append(tr);
    }
    for (const row of rows) {
      const tr = document.createElement("tr");
      tr.append(
        feedCell(row),
        statusCell(row),
        countCell(row),
        monthlyCell(row),
        earliestCell(row),
        birthdayCell(row),
        domainAgeCell(row),
        fullTextCell(row),
        authorsCell(row),
        aggregatorCell(row),
        rssCell(row),
        articleLinksCell(row),
        lastOkCell(row),
      );
      frag.append(tr);
    }
    tbody.replaceChildren(frag);
    for (const button of table.querySelectorAll("th button[data-sort]")) {
      const th = button.closest("th");
      const active = button.dataset.sort === sortKey;
      const state = active ? (sortDir > 0 ? "ascending" : "descending") : "none";
      if (th) {
        th.setAttribute("aria-sort", state);
        th.dataset.state = active ? (sortDir > 0 ? "asc" : "desc") : "";
      }
    }
  };

  const bindSorting = () => {
    for (const button of table.querySelectorAll("th button[data-sort]")) {
      button.addEventListener("click", () => {
        const key = button.dataset.sort;
        if (sortKey === key) {
          sortDir = -sortDir;
        } else {
          sortKey = key;
          const numeric = new Set(["articles", "posts_per_month", "earliest_published", "blog_birthday", "domain_age_years", "author_count", "last_ok", "external_link_ratio"]);
          sortDir = numeric.has(key) ? -1 : 1;
        }
        renderRows();
      });
    }
  };

  const main = async () => {
    const response = await fetch("feed-summary.json", { cache: "no-cache" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    feedData = Array.isArray(data.feeds) ? data.feeds : [];
    const totals = data.totals || {};
    renderCards(totals);
    renderFilters(totals);
    bindSorting();
    search.addEventListener("input", renderRows);
    renderRows();
  };

  main().catch((error) => {
    resultCount.textContent = `Could not load feed summary: ${error.message}`;
    tbody.replaceChildren();
    const tr = document.createElement("tr");
    const td = el("td", "empty", `Could not load feed-summary.json: ${error.message}`);
    td.colSpan = 13;
    tr.append(td);
    tbody.append(tr);
  });
})();
"""


def _render_summary_html() -> str:
    columns = [
        ("title", "Feed"),
        ("status", "Status"),
        ("articles", "Articles"),
        ("posts_per_month", "Posts / month"),
        ("earliest_published", "Earliest article"),
        ("blog_birthday", "Blog birthday"),
        ("domain_age_years", "Domain age"),
        ("full_text", "Full text"),
        ("author_count", "Multiple authors"),
        ("is_aggregator", "Aggregator"),
        (None, "RSS URL"),
        ("external_link_ratio", "Article links"),
        ("last_ok", "Last OK"),
    ]
    header_cells = []
    for key, label in columns:
        if key is None:
            header_cells.append('<th scope="col">RSS URL</th>')
        else:
            header_cells.append(
                f'<th scope="col"><button type="button" data-sort="{key}">{label}</button></th>'
            )
    header_html = "".join(header_cells)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Feed Summary - Markdown Archive</title>\n"
        f"<style>\n{SUMMARY_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        "<main>\n"
        '<nav><a href="index.html">← Archive</a></nav>\n'
        "<header>\n"
        "<h1>Feed Summary</h1>\n"
        '<p class="meta">Derived from feeds.toml, feed_state.json, feeds/*.jsonl, '
        "archive content, optional WHOIS cache and optional blog birthday probe "
        "results. Click a column header to sort.</p>\n"
        "</header>\n"
        '<section id="overview" class="cards" aria-label="Overview"></section>\n'
        '<section class="controls" aria-label="Search and filters">\n'
        '<label class="meta">Search <input id="search" type="search" '
        'placeholder="title, site, URL, domain, author" autocomplete="off"></label>\n'
        '<div id="filters" class="chips" role="group" aria-label="Filters"></div>\n'
        '<span id="result-count" class="meta"></span>\n'
        "</section>\n"
        '<div class="table-wrap">\n'
        '<table id="feed-table">\n'
        f"<thead><tr>{header_html}</tr></thead>\n"
        '<tbody id="feed-rows"></tbody>\n'
        "</table>\n"
        "</div>\n"
        '<section class="notes">\n'
        "<h2>Notes / TODO</h2>\n"
        "<ul>\n"
        "<li><strong>Full text</strong> is a heuristic from archived prose length "
        f"(short &lt; {MIN_FULL_TEXT_CHARS} chars); feeds already auto-disabled as "
        "\"rss does not provide full text\" are marked Excerpt.</li>\n"
        "<li><strong>Multiple authors</strong> only reflects author metadata present "
        "in archived feed entries; Unknown means the feed does not expose authors "
        "(TODO: richer author capture).</li>\n"
        "<li><strong>Posts / month</strong> approximates archived articles divided by "
        "months since the earliest known article (minimum one month).</li>\n"
        "<li><strong>Blog birthday</strong> is the earliest attested post date "
        "found by the read-only site probe (publisher API, dated sitemap URL, "
        "verified lastmod or archive listing), not WHOIS registration. "
        "Confidence high/medium/low reflects the evidence type; — means not "
        "resolved or no dated evidence was found.</li>\n"
        "<li><strong>Domain age</strong> comes only from the shared WHOIS cache; "
        "Unknown means not queried yet (TODO: weekly domain audit backfills site "
        "domains gradually). Shared hosting platforms and domains used by "
        "multiple distinct blog sites (e.g. eu.org subdomains) hide the WHOIS "
        "age; the cache itself is kept.</li>\n"
        "<li><strong>Aggregator</strong> uses the is_aggregator flag from feed_state; "
        "article-link domain statistics are shown alongside it.</li>\n"
        "<li><strong>Favicons</strong> are loaded from Google S2; if unavailable the "
        "letter fallback remains.</li>\n"
        "</ul>\n"
        "</section>\n"
        "</main>\n"
        '<script src="assets/feed-summary.js" defer></script>\n'
        "</body>\n"
        "</html>\n"
    )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def write_feed_summary(
    site_dir: str | Path,
    summary: dict,
    *,
    page_name: str = "feeds-summary.html",
    data_name: str = "feed-summary.json",
) -> None:
    """Write the summary HTML shell, JS asset and JSON data under ``site_dir``."""
    site = Path(site_dir)
    _write_text(site / page_name, _render_summary_html())
    _write_text(
        site / data_name,
        json.dumps(summary, ensure_ascii=False, separators=(",", ":")) + "\n",
    )
    _write_text(site / "assets" / "feed-summary.js", SUMMARY_JS)
