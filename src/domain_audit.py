"""Audit domain registration age against archived content quality (no AI).

Reads the same archive/feed indexes as ``src.quality`` and computes per-domain
WHOIS age plus deterministic quality metrics (flagged ratio, body length).
The report is observational: it never hides or curates articles on its own.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib

from src import md_archive
from src.domain_age import (
    DEFAULT_CACHE_PATH,
    DEFAULT_RDAP_TIMEOUT,
    DEFAULT_TIMEOUT,
    DomainLookup,
    age_days,
    domain_from_url,
    get_cached_lookup,
    is_shared_hosting,
    load_cache,
    lookup_domain,
    save_cache,
)
from src.quality import assess_article, body_metrics

AGE_BUCKETS = (
    ("unknown", None, None),
    ("<1y", 0, 365),
    ("1-3y", 365, 3 * 365),
    ("3-5y", 3 * 365, 5 * 365),
    ("5-10y", 5 * 365, 10 * 365),
    ("10y+", 10 * 365, None),
)


def _parse_day(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.date()
    except ValueError:
        return None


def _record_day(record: dict) -> date | None:
    raw = record.get("published") or record.get("updated") or record.get("fetched_at")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return _parse_day(raw)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.date()


def _read_body(archive_root: Path, record: dict, cache: dict[Path, bytes | None]) -> str | None:
    archive_file = record.get("file")
    if not archive_file:
        return None
    path = Path(archive_file)
    if not path.is_absolute():
        if path.parts and path.parts[0] == "archive":
            path = archive_root.parent / path
        else:
            path = archive_root / path
    if path not in cache:
        try:
            cache[path] = path.read_bytes()
        except OSError:
            cache[path] = None
    raw = cache.get(path)
    if raw is None:
        return None
    offset = record.get("body_offset")
    length = record.get("body_len")
    if (
        isinstance(offset, int)
        and not isinstance(offset, bool)
        and offset >= 0
        and isinstance(length, int)
        and not isinstance(length, bool)
        and length >= 0
        and offset + length <= len(raw)
    ):
        try:
            return raw[offset : offset + length].decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        parsed = md_archive.read_record(path, record.get("offset"), record.get("length"))
    except (OSError, ValueError):
        return None
    return str(parsed.get("body") or "")


def collect_domain_stats(
    archive: str | Path = "archive",
    feeds: str | Path = "feeds",
    *,
    since: date | None = None,
    until: date | None = None,
) -> dict:
    """Aggregate article count and deterministic quality signals per domain."""
    archive_target = Path(archive)
    archive_root = archive_target if archive_target.name == "archive" else archive_target / "archive"
    feeds_dir = Path(feeds)
    cache: dict[Path, bytes | None] = {}
    domains: dict[str, dict] = defaultdict(
        lambda: {
            "articles": 0,
            "flagged": 0,
            "reasons": Counter(),
            "body_chars": [],
            "prose_chars": [],
            "feeds": set(),
        }
    )
    scanned = 0
    skipped_unresolved = 0

    if feeds_dir.is_dir():
        for index_path in sorted(feeds_dir.glob("*.jsonl")):
            try:
                header, records = md_archive.read_feed_index(index_path)
            except (OSError, ValueError):
                continue
            if not header:
                continue
            feed_title = str(header.get("title") or index_path.stem)
            for record in records:
                if str(record.get("kind") or "article") != "article":
                    continue
                day = _record_day(record)
                if since is not None and (day is None or day < since):
                    continue
                if until is not None and (day is None or day > until):
                    continue
                scanned += 1
                link = str(record.get("link") or "")
                domain = domain_from_url(link)
                if not domain:
                    skipped_unresolved += 1
                    continue
                stats = domains[domain]
                stats["articles"] += 1
                stats["feeds"].add(feed_title)
                body = _read_body(archive_root, record, cache)
                if body is None:
                    continue
                stripped = body.strip()
                metrics = body_metrics(stripped)
                stats["body_chars"].append(len(stripped))
                stats["prose_chars"].append(metrics["prose_chars"])
                reason = assess_article(
                    str(record.get("title") or ""),
                    stripped,
                    link,
                    skip_roundups=True,
                )
                if reason:
                    stats["flagged"] += 1
                    stats["reasons"][reason] += 1

    return {
        "scanned": scanned,
        "skipped_unresolved": skipped_unresolved,
        "domains": domains,
    }


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    position = 0
    while position < len(order):
        end = position + 1
        while end < len(order) and values[order[end]] == values[order[position]]:
            end += 1
        average_rank = (position + 1 + end) / 2.0
        for offset in range(position, end):
            ranks[order[offset]] = average_rank
        position = end
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman rank correlation with average ranks for ties (no scipy)."""
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx = _ranks([float(value) for value in xs])
    ry = _ranks([float(value) for value in ys])
    mean_x = sum(rx) / len(rx)
    mean_y = sum(ry) / len(ry)
    numerator = sum((a - mean_x) * (b - mean_y) for a, b in zip(rx, ry))
    denominator_x = sum((a - mean_x) ** 2 for a in rx) ** 0.5
    denominator_y = sum((b - mean_y) ** 2 for b in ry) ** 0.5
    if denominator_x == 0 or denominator_y == 0:
        return None
    return numerator / (denominator_x * denominator_y)


def _bucket_for(days: int | None) -> str:
    if days is None:
        return "unknown"
    for label, lower, upper in AGE_BUCKETS:
        if label == "unknown":
            continue
        if lower is not None and days < lower:
            continue
        if upper is not None and days >= upper:
            continue
        return label
    return "unknown"


def audit_domains(
    archive: str | Path = "archive",
    feeds: str | Path = "feeds",
    *,
    cache_path: str | Path = DEFAULT_CACHE_PATH,
    since: str | date | None = None,
    until: str | date | None = None,
    workers: int = 4,
    timeout: float = DEFAULT_TIMEOUT,
    rdap_timeout: float = DEFAULT_RDAP_TIMEOUT,
    offline: bool = False,
    use_rdap: bool = True,
    now: datetime | None = None,
    resolver=None,
) -> dict:
    """Build a per-domain age/quality report and persist WHOIS cache updates."""
    since_day = _parse_day(since)
    until_day = _parse_day(until)
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    collected = collect_domain_stats(archive, feeds, since=since_day, until=until_day)
    stats_by_domain: dict[str, dict] = collected["domains"]
    cache = load_cache(cache_path)

    lookups: dict[str, DomainLookup] = {}
    misses: list[str] = []
    for domain in sorted(stats_by_domain):
        cached = get_cached_lookup(domain, cache, now=now_dt, allow_stale=offline)
        if cached is not None:
            lookups[domain] = cached
        else:
            misses.append(domain)

    refreshed = 0
    if misses and not offline:
        from concurrent.futures import as_completed

        def resolve(domain: str) -> DomainLookup:
            try:
                if resolver is not None:
                    result = resolver(domain)
                    return (
                        result
                        if isinstance(result, DomainLookup)
                        else DomainLookup(**result)
                    )
                return lookup_domain(
                    domain,
                    timeout=timeout,
                    rdap_timeout=rdap_timeout,
                    use_rdap=use_rdap,
                )
            except Exception as exc:  # keep one bad domain from aborting the audit
                return DomainLookup(
                    domain,
                    "error",
                    error=f"lookup failed: {exc}"[:300],
                    checked_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                )

        cache_dirty = 0
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = {pool.submit(resolve, domain): domain for domain in misses}
            for future in as_completed(futures):
                domain = futures[future]
                result = future.result()
                lookups[domain] = result
                cache.setdefault("domains", {})[domain] = result.to_dict()
                refreshed += 1
                cache_dirty += 1
                # Persist partial progress so a killed/slow run never loses
                # expensive WHOIS answers that already succeeded.
                if cache_dirty >= 20:
                    save_cache(cache_path, cache)
                    cache_dirty = 0
        if cache_dirty:
            save_cache(cache_path, cache)
    elif misses:
        for domain in misses:
            lookups[domain] = DomainLookup(
                domain,
                "error",
                error="offline and not cached",
                checked_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )

    if refreshed and not (misses and not offline):
        save_cache(cache_path, cache)

    domain_report: list[dict] = []
    bucket_rows: dict[str, dict] = {
        label: {
            "bucket": label,
            "domains": 0,
            "articles": 0,
            "flagged": 0,
            "body_chars": [],
        }
        for label, _lower, _upper in AGE_BUCKETS
    }
    for domain in sorted(stats_by_domain):
        stats = stats_by_domain[domain]
        lookup = lookups.get(domain) or DomainLookup(domain, "error", error="missing lookup")
        shared = is_shared_hosting(domain)
        days = None if shared else age_days(lookup.created, now=now_dt)
        if lookup.status != "ok":
            days = None
        articles = int(stats["articles"])
        flagged = int(stats["flagged"])
        body_chars = stats["body_chars"]
        median_chars = int(statistics.median(body_chars)) if body_chars else 0
        item = {
            "domain": domain,
            "created": lookup.created,
            "age_days": days,
            "age_years": round(days / 365.0, 2) if days is not None else None,
            "source": lookup.source,
            "status": lookup.status,
            "shared_hosting": shared,
            "error": lookup.error,
            "articles": articles,
            "flagged": flagged,
            "flagged_ratio": round(flagged / articles, 4) if articles else 0.0,
            "median_body_chars": median_chars,
            "reasons": dict(sorted(stats["reasons"].items())),
            "feeds": sorted(stats["feeds"]),
        }
        domain_report.append(item)
        bucket = bucket_rows["unknown" if (days is None or shared) else _bucket_for(days)]
        bucket["domains"] += 1
        bucket["articles"] += articles
        bucket["flagged"] += flagged
        bucket["body_chars"].extend(body_chars)

    buckets = []
    for label, _lower, _upper in AGE_BUCKETS:
        row = bucket_rows[label]
        chars = row["body_chars"]
        buckets.append(
            {
                "bucket": label,
                "domains": row["domains"],
                "articles": row["articles"],
                "flagged": row["flagged"],
                "flagged_ratio": round(row["flagged"] / row["articles"], 4)
                if row["articles"]
                else 0.0,
                "median_body_chars": int(statistics.median(chars)) if chars else 0,
            }
        )

    paired = [
        (item["age_days"], item["flagged_ratio"], item["median_body_chars"])
        for item in domain_report
        if not item["shared_hosting"]
        and item["age_days"] is not None
        and item["articles"] > 0
    ]
    correlation = {
        "n": len(paired),
        "spearman_age_vs_flagged_ratio": spearman(
            [row[0] for row in paired], [row[1] for row in paired]
        ),
        "spearman_age_vs_median_body_chars": spearman(
            [row[0] for row in paired], [row[2] for row in paired]
        ),
    }
    review_candidates = [
        item
        for item in domain_report
        if item["age_days"] is not None
        and item["age_days"] < 365
        and not item["shared_hosting"]
        and item["articles"] >= 3
    ]
    review_candidates.sort(key=lambda item: (-item["articles"], item["age_days"]))
    domain_report.sort(key=lambda item: (item["age_days"] is None, -(item["age_days"] or 0)))

    return {
        "generated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "since": since_day.isoformat() if since_day else None,
        "until": until_day.isoformat() if until_day else None,
        "scanned_articles": collected["scanned"],
        "skipped_unresolved": collected["skipped_unresolved"],
        "domains_checked": len(domain_report),
        "lookups_refreshed": refreshed,
        "lookup_sources": dict(
            sorted(Counter(item["source"] or "none" for item in domain_report).items())
        ),
        "lookup_ok": sum(1 for item in domain_report if item["status"] == "ok"),
        "lookup_errors": sum(
            1 for item in domain_report if item["status"] == "error"
        ),
        "shared_hosting_domains": sum(
            1 for item in domain_report if item["shared_hosting"]
        ),
        "correlation": correlation,
        "age_buckets": buckets,
        "review_candidate_count": len(review_candidates),
        "review_candidates": review_candidates,
        "domains": domain_report,
    }


def _render_markdown(report: dict) -> str:
    lines = [
        "# Domain Age Audit",
        "",
        f"> Generated at {report['generated_at']}",
    ]
    if report.get("since") or report.get("until"):
        lines.append(
            f"> Window: {report.get('since') or 'start'} .. {report.get('until') or 'end'}"
        )
    corr = report.get("correlation") or {}
    lines.extend(
        [
            "",
            "| Metric | Value |",
            "|--------|-------|",
            f"| Scanned articles | {report['scanned_articles']} |",
            f"| Domains | {report['domains_checked']} |",
            f"| Lookup ok / error | {report['lookup_ok']} / {report['lookup_errors']} |",
            f"| Shared-hosting domains (age excluded) | {report['shared_hosting_domains']} |",
            f"| Fresh WHOIS/RDAP lookups | {report['lookups_refreshed']} |",
            f"| Review candidates (young + >=3 articles) | {report.get('review_candidate_count', 0)} |",
            f"| Spearman: age vs flagged ratio | {_fmt_corr(corr.get('spearman_age_vs_flagged_ratio'))} (n={corr.get('n', 0)}) |",
            f"| Spearman: age vs median body chars | {_fmt_corr(corr.get('spearman_age_vs_median_body_chars'))} |",
            "",
            "## Age buckets",
            "",
            "| Bucket | Domains | Articles | Flagged | Flagged % | Median body chars |",
            "|--------|---------|----------|---------|-----------|-------------------|",
        ]
    )
    for row in report.get("age_buckets") or []:
        lines.append(
            f"| {row['bucket']} | {row['domains']} | {row['articles']} | "
            f"{row['flagged']} | {row['flagged_ratio']:.1%} | {row['median_body_chars']} |"
        )
    lines.extend(
        [
            "",
            "## Review candidates (young domain <1y, >=3 articles; weak signal only)",
            "",
            "| Articles | Age (days) | Domain | Flagged | Median chars | Feeds |",
            "|----------|-------------|--------|---------|--------------|-------|",
        ]
    )
    for item in report.get("review_candidates") or []:
        lines.append(
            f"| {item['articles']} | {item['age_days']} | {_esc(item['domain'])} | "
            f"{item['flagged_ratio']:.1%} | {item['median_body_chars']} | "
            f"{_esc(', '.join(item['feeds']))} |"
        )
    lines.extend(
        [
            "",
            "## Domains (oldest first)",
            "",
            "| Domain | Age (days) | Created | Source | Articles | Flagged | Median chars | Shared |",
            "|--------|-------------|---------|--------|----------|---------|--------------|--------|",
        ]
    )
    for item in report.get("domains") or []:
        age = "—" if item["age_days"] is None else str(item["age_days"])
        lines.append(
            f"| {_esc(item['domain'])} | {age} | {item['created'] or '—'} | "
            f"{item['source'] or '—'} | {item['articles']} | "
            f"{item['flagged_ratio']:.1%} | {item['median_body_chars']} | "
            f"{'yes' if item['shared_hosting'] else 'no'} |"
        )
    lines.append("")
    return "\n".join(lines)


def _fmt_corr(value) -> str:
    if value is None:
        return "—"
    return f"{value:+.3f}"


def _esc(value) -> str:
    return str(value).replace("|", "\\|")


def _feed_site_domains(feeds_config: str | Path) -> set[str]:
    target = Path(feeds_config)
    if not target.is_file():
        return set()
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    domains: set[str] = set()
    for category in data.get("category") or []:
        if not isinstance(category, dict):
            continue
        for feed in category.get("feed") or []:
            if not isinstance(feed, dict):
                continue
            site = str(feed.get("site") or "").strip()
            url = str(feed.get("url") or "").strip()
            domain = domain_from_url(site) or domain_from_url(url)
            if domain:
                domains.add(domain)
    return domains


def seed_feed_site_domains(
    feeds_config: str | Path = "feeds.toml",
    cache_path: str | Path = DEFAULT_CACHE_PATH,
    *,
    limit: int = 100,
    workers: int = 4,
    timeout: float = DEFAULT_TIMEOUT,
    rdap_timeout: float = DEFAULT_RDAP_TIMEOUT,
    offline: bool = False,
    use_rdap: bool = True,
    now: datetime | None = None,
    resolver=None,
) -> dict:
    """Gradually populate the WHOIS cache for feed site domains.

    The feed summary page only reads cached ages, so this weekly seeding keeps
    the shared cache moving toward full coverage without slowing collection.
    Never-queried domains and the oldest cached failures are chosen first, at
    most ``limit`` per run (``limit <= 0`` means unlimited).
    """
    domains = _feed_site_domains(feeds_config)
    cache = load_cache(cache_path)
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    entries = cache.setdefault("domains", {})

    shared_dirty = False
    for domain in sorted(domains):
        if is_shared_hosting(domain) and not isinstance(entries.get(domain), dict):
            entries[domain] = DomainLookup(
                domain,
                "skipped",
                error="shared hosting suffix (platform registration date is not blog age)",
                checked_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ).to_dict()
            shared_dirty = True
    if shared_dirty and not offline:
        save_cache(cache_path, cache)

    candidates: list[tuple[str, str]] = []
    for domain in sorted(domains):
        if get_cached_lookup(domain, cache, now=now_dt) is not None:
            continue
        entry = entries.get(domain) if isinstance(entries, dict) else None
        checked_at = str(entry.get("checked_at") or "") if isinstance(entry, dict) else ""
        candidates.append((checked_at, domain))
    candidates.sort()
    selected = candidates if limit <= 0 else candidates[:limit]

    attempted = 0
    resolved = 0
    skipped = 0
    failed = 0
    if selected and not offline:
        def resolve(domain: str) -> DomainLookup:
            try:
                if resolver is not None:
                    result = resolver(domain)
                    return (
                        result
                        if isinstance(result, DomainLookup)
                        else DomainLookup(**result)
                    )
                return lookup_domain(
                    domain,
                    timeout=timeout,
                    rdap_timeout=rdap_timeout,
                    use_rdap=use_rdap,
                )
            except Exception as exc:
                return DomainLookup(
                    domain,
                    "error",
                    error=f"lookup failed: {exc}"[:300],
                    checked_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                )

        dirty = 0
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = {pool.submit(resolve, domain): domain for _checked, domain in selected}
            for future in as_completed(futures):
                domain = futures[future]
                result = future.result()
                entries[domain] = result.to_dict()
                attempted += 1
                if result.status == "ok":
                    resolved += 1
                elif result.status == "skipped":
                    skipped += 1
                else:
                    failed += 1
                dirty += 1
                if dirty >= 20:
                    save_cache(cache_path, cache)
                    dirty = 0
        if dirty:
            save_cache(cache_path, cache)

    cached_ok = 0
    cached_shared = 0
    cached_error = 0
    missing = 0
    for domain in domains:
        lookup = get_cached_lookup(domain, cache, now=now_dt, allow_stale=True)
        if lookup is None:
            missing += 1
        elif lookup.status == "ok":
            cached_ok += 1
        elif lookup.status == "skipped":
            cached_shared += 1
        else:
            cached_error += 1
    return {
        "feed_domains": len(domains),
        "missing_before": len(candidates),
        "attempted": attempted,
        "resolved": resolved,
        "skipped": skipped,
        "failed": failed,
        "cached_ok": cached_ok,
        "cached_shared": cached_shared,
        "cached_error": cached_error,
        "missing": missing,
        "offline": offline,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Audit domain registration age against archived content quality"
    )
    parser.add_argument("--archive", default="archive")
    parser.add_argument("--feeds", default="feeds")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    parser.add_argument("--since", default="", help="include articles published on/after YYYY-MM-DD")
    parser.add_argument("--until", default="", help="include articles published on/before YYYY-MM-DD")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--rdap-timeout", type=float, default=DEFAULT_RDAP_TIMEOUT)
    parser.add_argument("--offline", action="store_true", help="use cached lookups only")
    parser.add_argument("--no-rdap", action="store_true", help="WHOIS only; no RDAP fallback")
    parser.add_argument("--out", default="", help="write Markdown report")
    parser.add_argument("--json-out", default="", help="write JSON report")
    parser.add_argument("--lookup", default="", help="look up one domain and print JSON")
    parser.add_argument(
        "--feeds-config",
        default="",
        help="optional feeds.toml: also seed WHOIS cache for feed site domains",
    )
    parser.add_argument(
        "--site-domain-limit",
        type=int,
        default=100,
        help="max feed site domains to query per run when seeding (<=0 unlimited)",
    )
    parser.add_argument("--summary", action="store_true", help="append Markdown report to GITHUB_STEP_SUMMARY")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.lookup:
        cache = load_cache(args.cache)
        from src.domain_age import lookup_with_cache

        result, refreshed = lookup_with_cache(
            args.lookup,
            cache,
            offline=args.offline,
            timeout=args.timeout,
            rdap_timeout=args.rdap_timeout,
            use_rdap=not args.no_rdap,
        )
        if refreshed:
            save_cache(args.cache, cache)
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0

    report = audit_domains(
        args.archive,
        args.feeds,
        cache_path=args.cache,
        since=args.since or None,
        until=args.until or None,
        workers=args.workers,
        timeout=args.timeout,
        rdap_timeout=args.rdap_timeout,
        offline=args.offline,
        use_rdap=not args.no_rdap,
    )
    markdown = _render_markdown(report)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(markdown, encoding="utf-8")
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(
        f"Audited {report['scanned_articles']} article(s) across "
        f"{report['domains_checked']} domain(s): "
        f"{report['lookup_ok']} resolved, {report['lookup_errors']} errors, "
        f"{report['lookups_refreshed']} fresh lookup(s)",
        flush=True,
    )
    corr = report.get("correlation") or {}
    print(
        "Spearman age vs flagged_ratio: "
        f"{_fmt_corr(corr.get('spearman_age_vs_flagged_ratio'))} (n={corr.get('n', 0)})",
        flush=True,
    )
    if args.feeds_config:
        seeded = seed_feed_site_domains(
            args.feeds_config,
            args.cache,
            limit=args.site_domain_limit,
            workers=args.workers,
            timeout=args.timeout,
            rdap_timeout=args.rdap_timeout,
            offline=args.offline,
            use_rdap=not args.no_rdap,
        )
        print(
            f"Feed site domains: {seeded['feed_domains']} total, "
            f"{seeded['attempted']} attempted this run, "
            f"{seeded['resolved']} resolved / {seeded['skipped']} shared / "
            f"{seeded['failed']} failed; cached now ok={seeded['cached_ok']} "
            f"shared={seeded['cached_shared']} error={seeded['cached_error']} "
            f"missing={seeded['missing']}",
            flush=True,
        )
    if args.summary:
        import os

        target = os.environ.get("GITHUB_STEP_SUMMARY")
        if target:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(markdown.rstrip() + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
