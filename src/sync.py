"""Sync external feed lists into feeds.toml."""
import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from src.opml_parser import parse_opml_bytes
from src.urls import canonical_url, is_safe_public_http_url

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


class SyncSourceError(RuntimeError):
    """A remote feed-list source could not be fetched or parsed."""


def _source_label(source: dict) -> str:
    name = str(source.get("name") or "").strip()
    url = str(source.get("url") or "").strip()
    return name or url or "source"


def _looks_like_opml(content: bytes, url_path: str) -> bool:
    """Decide OPML vs TOML from the URL suffix, then from the content."""
    path = (url_path or "").lower()
    if path.endswith((".opml", ".xml")):
        return True
    if path.endswith(".toml"):
        return False
    head = content[:2000]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    head = head.lstrip()
    return head.startswith(b"<") or b"<opml" in head.lower()


def _parse_toml_feeds(content: bytes) -> list[dict]:
    try:
        data = tomllib.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SyncSourceError(f"invalid TOML feed list: {exc}") from exc
    if not isinstance(data, dict):
        raise SyncSourceError("invalid TOML feed list: top level is not a table")

    feeds: list[dict] = []
    for cat in data.get("category", []) or []:
        if not isinstance(cat, dict):
            continue
        for feed in cat.get("feed", []) or []:
            if not isinstance(feed, dict):
                continue
            feeds.append(
                {
                    "title": feed.get("title", ""),
                    "url": feed.get("url", ""),
                    "site": feed.get("site", ""),
                    "source_category": cat.get("name", ""),
                }
            )
    return feeds


MAX_SOURCE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5


def _fetch_source_bytes(
    url: str,
    label: str,
    user_agent: str,
    *,
    timeout: int = 30,
    attempts: int = 2,
) -> bytes:
    """Fetch a remote feed list with redirect and size guards.

    Every redirect target is re-validated with ``is_safe_public_http_url`` so
    a public source cannot bounce the runner to an internal address. The body
    is capped at ``MAX_SOURCE_BYTES`` to avoid loading huge/unbounded payloads.
    """
    current = url
    last_exc: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            for _hop in range(MAX_REDIRECTS + 1):
                if not is_safe_public_http_url(current):
                    raise SyncSourceError(
                        f"{label}: invalid or non-public source URL: {current!r}"
                    )
                resp = requests.get(
                    current,
                    timeout=timeout,
                    headers={"User-Agent": user_agent},
                    allow_redirects=False,
                    stream=True,
                )
                status = getattr(resp, "status_code", 200)
                if status in (301, 302, 303, 307, 308):
                    headers = getattr(resp, "headers", {}) or {}
                    location = headers.get("Location") or headers.get("location")
                    close = getattr(resp, "close", None)
                    if close is not None:
                        close()
                    if not location:
                        raise SyncSourceError(
                            f"{label}: redirect response missing Location header"
                        )
                    current = urljoin(current, location)
                    continue
                if status is not None and status >= 400:
                    resp.raise_for_status()
                chunks = []
                total = 0
                if hasattr(resp, "iter_content"):
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_SOURCE_BYTES:
                            raise SyncSourceError(
                                f"{label}: source response exceeds "
                                f"{MAX_SOURCE_BYTES} bytes"
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
                content = getattr(resp, "content", b"")
                if len(content) > MAX_SOURCE_BYTES:
                    raise SyncSourceError(
                        f"{label}: source response exceeds {MAX_SOURCE_BYTES} bytes"
                    )
                return content
            raise SyncSourceError(
                f"{label}: too many redirects (max {MAX_REDIRECTS})"
            )
        except SyncSourceError:
            raise
        except requests.RequestException as exc:
            last_exc = exc
            if attempt + 1 < max(1, attempts):
                continue
    raise SyncSourceError(f"{label}: fetch failed: {last_exc}") from last_exc


def parse_remote(source: dict, user_agent: str = "rss_aggr/1.0") -> list[dict]:
    """Fetch and parse a remote feed list (OPML or TOML).

    Raises :class:`SyncSourceError` when the source URL is not a public
    http(s) URL, the request fails, the payload cannot be parsed, or the
    payload contains no feeds. It never silently returns an empty list.
    """
    url = str(source.get("url") or "").strip()
    label = _source_label(source)
    if not is_safe_public_http_url(url):
        raise SyncSourceError(
            f"{label}: invalid or non-public source URL: {url!r}"
        )

    print(f"  Fetching {label}... ", end="", flush=True)
    try:
        content = _fetch_source_bytes(url, label, user_agent)
    except SyncSourceError:
        print("FAILED")
        raise
    try:
        if _looks_like_opml(content, urlsplit(url).path):
            feeds = parse_opml_bytes(content)
        else:
            feeds = _parse_toml_feeds(content)
    except SyncSourceError:
        print("FAILED")
        raise
    except Exception as exc:  # XML/TOML parser errors are source-specific
        print("FAILED")
        raise SyncSourceError(f"{label}: cannot parse feed list: {exc}") from exc

    if not feeds:
        print("FAILED")
        raise SyncSourceError(f"{label}: source contained no feeds")

    print(f"{len(feeds)} feeds")
    return feeds


def load_feeds_toml(path: Path) -> dict:
    """Load existing feeds.toml."""
    if not path.exists():
        return {"category": []}
    with open(path, "rb") as f:
        return tomllib.load(f)


def _toml_string(value: str) -> str:
    """Encode a Python string as a TOML basic string.

    JSON string escaping is compatible with TOML basic strings for the
    characters we care about (quotes, backslashes, newlines, control chars).
    TOML also forbids DEL (U+007F), which JSON leaves unescaped.
    """
    return json.dumps(str(value), ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_value(value) -> str | None:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (list, tuple)):
        encoded = [_toml_value(item) for item in value]
        if any(item is None for item in encoded):
            return None
        return "[" + ", ".join(item for item in encoded if item is not None) + "]"
    return None


def _write_mapping(lines: list[str], mapping: dict, skip: set[str] | None = None):
    for key, value in mapping.items():
        if skip and key in skip:
            continue
        encoded = _toml_value(value)
        if encoded is None:
            raise ValueError(
                f"unsupported TOML value for {key!r}: {type(value).__name__}"
            )
        lines.append(f"{key} = {encoded}")


def dedupe_feeds(data: dict) -> int:
    """Remove canonical duplicate feed entries in place.

    An active entry wins over a ``skip = true`` duplicate; otherwise the first
    occurrence wins. Returns the number of removed entries.
    """
    seen: dict[str, tuple[list[dict], int]] = {}
    removed = 0
    for cat in data.get("category", []):
        kept: list[dict] = []
        for feed in cat.get("feed", []):
            url = (feed.get("url") or "").strip()
            key = canonical_url(url) or url
            if key and key in seen:
                previous, index = seen[key]
                if previous[index].get("skip") and not feed.get("skip"):
                    previous[index] = feed
                removed += 1
                continue
            if key:
                seen[key] = (kept, len(kept))
            kept.append(feed)
        if "feed" in cat:
            cat["feed"] = kept
    return removed


def _feed_block_lines(feed: dict) -> list[str]:
    lines = ["[[category.feed]]"]
    _write_mapping(lines, feed)
    lines.append("")
    return lines


def _append_feeds_text(text: str, new_by_cat: dict[str, list[dict]]) -> str:
    """Append new feeds to existing TOML text while preserving comments/order.

    Existing ``[[category]]`` sections are split by header line; new
    ``[[category.feed]]`` blocks are inserted at the end of the matching
    category section, or a new category section is appended when missing.
    Falls back to a full serialisation only when the existing text cannot be
    parsed as TOML.
    """
    if not text.strip():
        data = {
            "category": [
                {"name": name, "feed": feeds}
                for name, feeds in new_by_cat.items()
            ]
        }
        lines: list[str] = []
        _write_mapping(lines, data, skip={"category"})
        if lines:
            lines.append("")
        for cat in data["category"]:
            lines.append("[[category]]")
            lines.append(f"name = {_toml_string(cat['name'])}")
            lines.append("")
            for feed in cat["feed"]:
                lines.extend(_feed_block_lines(feed))
        return "\n".join(lines)

    # Split the file into leading preamble + category sections.
    starts = [m.start() for m in re.finditer(r"(?m)^\[\[category\]\]\s*$", text)]
    if not starts:
        # No category headers (unexpected but valid maybe): append new sections.
        extra = []
        for name, feeds in new_by_cat.items():
            extra.append("[[category]]")
            extra.append(f"name = {_toml_string(name)}")
            extra.append("")
            for feed in feeds:
                extra.extend(_feed_block_lines(feed))
        return text.rstrip() + "\n\n" + "\n".join(extra)

    preamble = text[: starts[0]].rstrip()
    sections = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        sections.append(text[start:end].rstrip() + "\n")
    remaining = dict(new_by_cat)
    out_sections = []
    for section in sections:
        try:
            parsed = tomllib.loads(section)
            name = (parsed.get("category") or [{}])[0].get("name", "")
        except (ValueError, TypeError):
            name = ""
        if name in remaining:
            block = "\n".join(
                line for feed in remaining.pop(name) for line in _feed_block_lines(feed)
            )
            section = section.rstrip() + "\n\n" + block.rstrip() + "\n"
        out_sections.append(section)
    for name, feeds in remaining.items():
        lines = ["[[category]]", f"name = {_toml_string(name)}", ""]
        for feed in feeds:
            lines.extend(_feed_block_lines(feed))
        out_sections.append("\n".join(lines).rstrip() + "\n")
    pieces = ([preamble + "\n\n"] if preamble else []) + out_sections
    return "".join(pieces)


def save_feeds_toml(data: dict, path: Path):
    """Save feeds.toml in human-readable format with escaped values."""
    lines = []
    _write_mapping(lines, data, skip={"category"})
    if lines:
        lines.append("")
    for cat in data.get("category", []):
        lines.append("[[category]]")
        lines.append(f"name = {_toml_string(cat.get('name', ''))}")
        _write_mapping(lines, cat, skip={"name", "feed"})
        lines.append("")
        for feed in cat.get("feed", []):
            lines.append("[[category.feed]]")
            _write_mapping(lines, feed)
            lines.append("")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(path)


def sync(
    sources_path: str = "sources.toml",
    feeds_path: str = "feeds.toml",
    user_agent: str = "rss_aggr/1.0",
) -> dict:
    """Fetch external sources, merge into feeds.toml and return stats.

    Source failures are isolated: the remaining sources are still processed,
    but feeds.toml is only written when no source-level errors occurred so a
    partial sync can never be committed. Existing comments and formatting in
    feeds.toml are preserved for normal append-only syncs.

    Returns a dict with ``new``, ``skipped``, ``removed``, ``total``,
    ``errors`` (source-level failures; fatal for the sync step) and
    ``warnings`` (individual invalid/empty entries that were skipped).
    """
    with open(sources_path, "rb") as f:
        config = tomllib.load(f)

    sources = config.get("source", [])
    existing = load_feeds_toml(Path(feeds_path))
    errors: list[str] = []
    warnings: list[str] = []
    stats = {
        "new": 0,
        "skipped": 0,
        "removed": 0,
        "total": 0,
        "errors": errors,
        "warnings": warnings,
    }

    existing_feeds_by_url: dict[str, dict] = {}
    for cat in existing.get("category", []):
        for feed in cat.get("feed", []):
            url = (feed.get("url") or "").strip()
            if url:
                key = canonical_url(url) or url
                existing_feeds_by_url.setdefault(key, feed)
    stats["total"] = len(existing_feeds_by_url)

    if not sources:
        print("No sources configured")
        return stats

    print(f"[sync] {len(sources)} sources to sync")

    new_by_cat: dict[str, list[dict]] = {}

    for source in sources:
        label = _source_label(source)
        try:
            feeds = parse_remote(source, user_agent)
        except Exception as exc:  # keep syncing the remaining sources
            message = str(exc) or f"{label}: unknown error"
            if not message.startswith(label):
                message = f"{label}: {message}"
            errors.append(message)
            print(f"  {message}")
            continue

        target_cat = source.get("category", "Imported")
        for f in feeds:
            url = (f.get("url") or "").strip()
            if not url:
                warnings.append(f"{label}: skipped feed with no URL")
                continue
            if not is_safe_public_http_url(url):
                warnings.append(
                    f"{label}: skipped invalid or non-public feed URL: {url!r}"
                )
                continue

            site = (f.get("site") or "").strip()
            if site and not is_safe_public_http_url(site):
                warnings.append(
                    f"{label}: dropped invalid or non-public site URL "
                    f"for {url!r}: {site!r}"
                )
                site = ""

            key = canonical_url(url) or url
            if key in existing_feeds_by_url:
                stats["skipped"] += 1
                continue
            feed_entry = {
                "title": f.get("title", ""),
                "url": url,
                "site": site,
                "priority": source.get("priority", 10),
            }
            existing_feeds_by_url[key] = feed_entry
            new_by_cat.setdefault(target_cat, []).append(feed_entry)
            stats["new"] += 1

    # Merge into the parsed structure for dedupe/stats regardless of errors so
    # callers see accurate counters, but only write the file when clean.
    for cat_name, new_feeds in new_by_cat.items():
        found = False
        for cat in existing.get("category", []):
            if cat.get("name") == cat_name:
                cat.setdefault("feed", []).extend(new_feeds)
                found = True
                break
        if not found:
            existing.setdefault("category", []).append({
                "name": cat_name,
                "feed": list(new_feeds),
            })

    stats["removed"] = dedupe_feeds(existing)
    stats["total"] = sum(
        len(cat.get("feed", [])) for cat in existing.get("category", [])
    )
    if errors:
        print(
            "\n[sync] Source errors present; feeds.toml was NOT modified "
            f"({len(errors)} error(s))"
        )
    else:
        path = Path(feeds_path)
        if stats["removed"]:
            # Canonical duplicate cleanup needs a full rewrite (rare).
            save_feeds_toml(existing, path)
        elif new_by_cat:
            original = path.read_text(encoding="utf-8") if path.exists() else ""
            updated = _append_feeds_text(original, new_by_cat)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(updated, encoding="utf-8")
            tmp.replace(path)
    print(
        f"\n[sync] Done: +{stats['new']} new, {stats['skipped']} skipped (dup), "
        f"{stats['removed']} removed (canonical dup), "
        f"{stats['total']} total, {len(errors)} errors, "
        f"{len(warnings)} warnings"
    )
    return stats


if __name__ == "__main__":
    sync()
