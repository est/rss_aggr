"""One-time migration of a legacy ``articles.json`` into the Markdown archive.

Old caches stored raw feed HTML in ``content``/``content_length``. This tool
sanitizes each body into Markdown, appends it to the durable daily archive,
creates/extends the per-feed index and writes a metadata-only
``article_state.json`` (``{"v": 1, "articles": [...]}``) carrying archive
offsets. The ``--articles`` input remains a legacy bare JSON array.

Usage::

    python -m src.backfill --articles articles.json --root . \
        --feeds feeds --out article_state.json

The migration is idempotent: entries whose canonical link/guid already exists
in the feed index or in the daily archive are not archived again. If an archive
record exists but its feed index record is missing (for example, an index
append failed after the archive append succeeded), the index is repaired from
the archive record instead of duplicating the body.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

from src import md_archive
from src.article_state import (
    STATUS_PENDING,
    archive_fields,
    article_keys,
    save_articles,
)
from src.sanitize import sanitize_html, sanitize_text
from src.urls import canonical_url


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_legacy(path: str | Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON array of articles")
    return [item for item in data if isinstance(item, dict)]


def _dedup_entries(entries: list[dict]) -> list[dict]:
    """Keep the first entry for each canonical link/guid pair."""
    seen: set[str] = set()
    unique: list[dict] = []
    for entry in entries:
        keys = article_keys(entry)
        if not keys:
            continue
        if any(key in seen for key in keys):
            continue
        seen.update(keys)
        unique.append(entry)
    return unique


def _load_feed_entries(path: str | Path = "feeds.toml") -> list[dict]:
    """Return configured feed entries, preserving duplicate titles."""
    target = Path(path)
    if not target.is_file():
        return []
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries: list[dict] = []
    for category in data.get("category", []):
        for feed in category.get("feed", []):
            title = str(feed.get("title") or "").strip()
            url = str(feed.get("url") or "").strip()
            site = str(feed.get("site") or "").strip()
            if title and url:
                entries.append({"title": title, "url": url, "site": site})
    return entries


def _load_feed_map(path: str | Path = "feeds.toml") -> dict[str, tuple[str, str]]:
    """Map feed title -> (feed_url, site_url) from the current feeds.toml.

    Kept for backward compatibility; duplicate titles resolve to the first
    entry here. :func:`backfill` uses all entries through
    :func:`_load_feed_entries` so it can disambiguate by feed_id/url/site.
    """
    mapping: dict[str, tuple[str, str]] = {}
    for entry in _load_feed_entries(path):
        mapping.setdefault(entry["title"].lower(), (entry["url"], entry["site"]))
    return mapping


def _site_key(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return canonical_url(text) or text.rstrip("/")


def _select_feed_entry(
    article: dict, entries: list[dict]
) -> dict | None:
    """Pick one configured feed for a legacy article, or None if ambiguous."""
    if not entries:
        return None
    title_key = str(article.get("feed_title") or "").strip().lower()
    wanted_id = str(article.get("feed_id") or "").strip()
    site_key = _site_key(article.get("site_url"))

    candidates = [
        entry
        for entry in entries
        if title_key and entry["title"].lower() == title_key
    ]
    if not candidates and not title_key:
        candidates = list(entries)

    if wanted_id and candidates:
        by_id = [
            entry
            for entry in candidates
            if md_archive.feed_id(entry["url"], entry["site"], entry["title"])
            == wanted_id
        ]
        if by_id:
            candidates = by_id

    if site_key and candidates:
        by_site = [
            entry for entry in candidates if _site_key(entry["site"]) == site_key
        ]
        if by_site:
            candidates = by_site

    if len(candidates) == 1:
        return candidates[0]

    # If the legacy title did not match but another identity uniquely does,
    # still use it when that is unambiguous.
    if wanted_id:
        by_id = [
            entry
            for entry in entries
            if md_archive.feed_id(entry["url"], entry["site"], entry["title"])
            == wanted_id
        ]
        if len(by_id) == 1:
            return by_id[0]
    if site_key:
        by_site = [
            entry for entry in entries if _site_key(entry["site"]) == site_key
        ]
        if len(by_site) == 1:
            return by_site[0]
    return None


def _feed_meta(
    article: dict,
    feed_map: dict[str, tuple[str, str]] | None = None,
    feed_entries: list[dict] | None = None,
) -> dict:
    feed_url = article.get("feed_url") or ""
    site_url = article.get("site_url") or ""
    title = article.get("feed_title") or ""
    if not feed_url:
        if feed_entries is not None:
            entries = feed_entries
        elif feed_map:
            entries = [
                {"title": key, "url": value[0], "site": value[1]}
                for key, value in feed_map.items()
            ]
        else:
            entries = []
        selected = _select_feed_entry(article, entries)
        if selected:
            feed_url = selected["url"]
            site_url = site_url or selected["site"]
            if not title:
                title = selected["title"]
    return {
        "feed_id": article.get("feed_id")
        or md_archive.feed_id(feed_url, site_url, title),
        "feed_url": feed_url,
        "site_url": site_url,
        "title": title,
    }


def _archive_meta(article: dict, feed_meta: dict, fetched_at: str) -> dict:
    return {
        "guid": article.get("guid") or "",
        "feed_id": feed_meta["feed_id"],
        "feed_url": feed_meta["feed_url"],
        "site_url": feed_meta["site_url"],
        "feed_title": sanitize_text(feed_meta.get("title") or article.get("feed_title") or ""),
        "feed_category": sanitize_text(article.get("feed_category") or ""),
        "link": (article.get("link") or "").strip(),
        "title": sanitize_text(article.get("title") or ""),
        "author": sanitize_text(article.get("author") or ""),
        "published": article.get("published") or "",
        "fetched_at": fetched_at,
    }


def _archive_index_map(root: str | Path) -> dict[str, tuple[dict, dict]]:
    """Scan archive records once, mapping dedup keys to index records."""
    archive_dir = md_archive._archive_dir(root)
    index: dict[str, tuple[dict, dict]] = {}
    for path in md_archive._archive_files(archive_dir):
        for record in md_archive.iter_records(path):
            meta = record["meta"]
            identifier = md_archive._text(meta.get("feed_id")) or md_archive.feed_id(
                md_archive._text(meta.get("feed_url")),
                md_archive._text(meta.get("site_url")),
                md_archive._text(meta.get("title")),
            )
            index_record = {
                "kind": "article",
                "v": 1,
                "feed_id": identifier,
                "file": md_archive._file_relpath(path, archive_dir),
                "offset": record["offset"],
                "length": record["length"],
                "body_offset": record["body_offset"],
                "body_len": record["body_len"],
                "sha256": record["sha256"],
                "guid": md_archive._text(meta.get("guid")),
                "link": md_archive._text(meta.get("link")),
                "title": md_archive._text(meta.get("title")),
                "author": md_archive._text(meta.get("author")),
                "published": md_archive._text(meta.get("published")),
            }
            archived_feed_meta = {
                "feed_id": identifier,
                "feed_url": md_archive._text(meta.get("feed_url")),
                "site_url": md_archive._text(meta.get("site_url")),
                "title": md_archive._text(meta.get("feed_title")),
            }
            for key in article_keys(index_record):
                index.setdefault(key, (index_record, archived_feed_meta))
    return index


def _load_index_state(
    feeds_dir: str | Path, feed_meta: dict
) -> tuple[dict[str, dict], list[dict]]:
    """Return ``(key -> article record, all records)`` for one feed index.

    A headerless index is repaired via md_archive before reading. Corrupt
    indexes raise instead of being treated as empty (which would append onto
    headerless/corrupt data).
    """
    path = Path(feeds_dir) / f"{feed_meta['feed_id']}.jsonl"
    if not path.exists():
        return {}, []
    md_archive.repair_feed_index_header(path, feed_meta)
    _header, records = md_archive.read_feed_index(path)
    index: dict[str, dict] = {}
    for record in records:
        if record.get("kind", "article") != "article":
            continue
        for key in article_keys(record):
            index.setdefault(key, record)
    return index, records


def _index_map(feeds_dir: str | Path, feed_meta: dict) -> dict[str, dict]:
    """Map canonical/guid keys to existing article records for one feed."""
    index, _records = _load_index_state(feeds_dir, feed_meta)
    return index


def _existing_record(article: dict, index: dict[str, dict]) -> dict | None:
    for key in article_keys(article):
        if key in index:
            return index[key]
    return None


def _existing_archive(
    article: dict, archive_index: dict[str, tuple[dict, dict]]
) -> tuple[dict, dict] | None:
    for key in article_keys(article):
        if key in archive_index:
            return archive_index[key]
    return None


def _annotation_matches(
    annotation: dict, guid: str, link: str, file: str, offset
) -> bool:
    a_guid = str(annotation.get("guid") or "").strip()
    if guid and a_guid and a_guid == guid:
        return True
    a_link = str(annotation.get("link") or "").strip()
    if link and a_link:
        if (canonical_url(a_link) or a_link) == (canonical_url(link) or link):
            return True
    a_file = str(annotation.get("file") or "").strip()
    a_offset = annotation.get("offset")
    if file and a_file == file and offset is not None and a_offset == offset:
        return True
    return False


def _annotation_for(
    article: dict, record: dict, fetched_at: str
) -> dict | None:
    classification = article.get("classification")
    if not isinstance(classification, dict) or not classification:
        return None
    return {
        "guid": article.get("guid") or record.get("guid") or "",
        "link": (article.get("link") or record.get("link") or "").strip(),
        "file": record.get("file") or "",
        "offset": record.get("offset"),
        "category": classification.get("category") or "",
        "summary": classification.get("summary") or "",
        "score": classification.get("score"),
        "classified_at": article.get("classified_at") or fetched_at,
    }


def _metadata_record(
    article: dict, record: dict | None, feed_meta: dict, fetched_at: str
) -> dict:
    """Build the metadata-only article_state row for one migrated article."""
    metadata = {
        key: value
        for key, value in article.items()
        if key not in ("content", "content_length")
    }
    link = (article.get("link") or "").strip()
    metadata["guid"] = article.get("guid") or (record or {}).get("guid") or ""
    metadata["link"] = link
    metadata.setdefault("title", "")
    metadata.setdefault("author", "")
    metadata.setdefault("published", "")
    metadata["feed_id"] = metadata.get("feed_id") or feed_meta["feed_id"]
    metadata["feed_url"] = metadata.get("feed_url") or feed_meta["feed_url"]
    metadata["site_url"] = metadata.get("site_url") or feed_meta["site_url"]
    metadata["feed_title"] = metadata.get("feed_title") or feed_meta["title"]
    metadata["canonical"] = link or metadata["guid"]
    if link:
        metadata["canonical"] = canonical_url(link) or link
    metadata["status"] = metadata.get("status") or STATUS_PENDING
    metadata["attempts"] = int(metadata.get("attempts") or 0)
    metadata["cached_at"] = metadata.get("cached_at") or fetched_at
    if record:
        metadata.update(archive_fields(record))
        metadata["indexed"] = True
    return metadata


def backfill(
    articles_path: str | Path,
    root: str | Path = ".",
    feeds_dir: str | Path = "feeds",
    out: str | Path | None = None,
    feed_config: str | Path = "feeds.toml",
) -> dict:
    """Migrate a legacy articles.json into the Markdown archive.

    Returns a small counters dict for logging/tests.
    """
    legacy = _load_legacy(articles_path)
    entries = _dedup_entries(legacy)
    fetched_at = _now_iso()
    feed_entries = _load_feed_entries(feed_config)
    feed_map: dict[str, tuple[str, str]] = {}
    for entry in feed_entries:
        feed_map.setdefault(entry["title"].lower(), (entry["url"], entry["site"]))
    archive_index = _archive_index_map(root)

    # Group by feed so one feed header/index is used for all of its articles.
    groups: dict[str, tuple[dict, list[dict]]] = {}
    for article in entries:
        feed_meta = _feed_meta(article, feed_map, feed_entries)
        group = groups.setdefault(feed_meta["feed_id"], (feed_meta, []))
        group[1].append(article)

    output: list[dict] = []
    stats = {
        "input": len(legacy),
        "entries": len(entries),
        "archived": 0,
        "annotations": 0,
        "skipped_existing": 0,
        "index_repaired": 0,
        "feeds": len(groups),
        "batch_appends": 0,
    }

    state_cache: dict[str, tuple[dict, list[dict]]] = {}
    annotation_cache: dict[str, list[dict]] = {}
    index_batches: dict[str, tuple[dict, list[dict]]] = {}
    pending_annotations: list[tuple[dict, dict]] = []

    def state_for(meta: dict) -> tuple[dict, list[dict]]:
        identifier = meta["feed_id"]
        if identifier not in state_cache:
            state_cache[identifier] = _load_index_state(feeds_dir, meta)
            annotation_cache[identifier] = [
                record
                for record in state_cache[identifier][1]
                if record.get("kind") == "annotation"
            ]
        return state_cache[identifier]

    def queue_index_record(meta: dict, record: dict) -> None:
        entry = index_batches.get(meta["feed_id"])
        if entry is None:
            index_batches[meta["feed_id"]] = (meta, [record])
        else:
            entry[1].append(record)

    def queue_annotation(meta: dict, article: dict, record: dict) -> None:
        annotation = _annotation_for(article, record, fetched_at)
        if annotation is None:
            return
        state_for(meta)
        known = annotation_cache.setdefault(meta["feed_id"], [])
        guid = str(annotation.get("guid") or "").strip()
        link = str(annotation.get("link") or "").strip()
        file = str(annotation.get("file") or "").strip()
        offset = annotation.get("offset")
        if any(
            _annotation_matches(existing, guid, link, file, offset)
            for existing in known
        ):
            return
        pending_annotations.append((meta, annotation))
        known.append(annotation)
        stats["annotations"] += 1

    for feed_id, (feed_meta, group_entries) in groups.items():
        index, _records = state_for(feed_meta)
        by_identity: dict[int, dict] = {}
        pending_items: list[tuple[dict, str]] = []
        pending_entries: list[dict] = []
        pending_meta: dict = feed_meta

        for article in group_entries:
            existing = _existing_record(article, index)
            if existing is not None:
                by_identity[id(article)] = existing
                stats["skipped_existing"] += 1
                queue_annotation(feed_meta, article, existing)
                continue

            archived = _existing_archive(article, archive_index)
            if archived is not None:
                record, archived_feed_meta = archived
                by_identity[id(article)] = record
                stats["skipped_existing"] += 1
                stats["index_repaired"] += 1
                state_for(archived_feed_meta)
                queue_index_record(archived_feed_meta, record)
                queue_annotation(archived_feed_meta, article, record)
                continue

            link = (article.get("link") or "").strip()
            body = sanitize_html(
                article.get("content") or "",
                base_url=link or feed_meta.get("site_url") or "",
            )
            pending_items.append(
                (_archive_meta(article, feed_meta, fetched_at), body)
            )
            pending_entries.append(article)

        if pending_items:
            records = md_archive.append_articles(root, pending_items)
            if len(records) != len(pending_items):
                raise RuntimeError(
                    f"{feed_id}: archive returned {len(records)} record(s) "
                    f"for {len(pending_items)} article(s)"
                )
            for article, record in zip(pending_entries, records):
                by_identity[id(article)] = record
                queue_index_record(pending_meta, record)
                for key in article_keys(record):
                    index.setdefault(key, record)
                stats["archived"] += 1
                queue_annotation(pending_meta, article, record)

        for article in group_entries:
            record = by_identity.get(id(article))
            output.append(
                _metadata_record(article, record, feed_meta, fetched_at)
            )

    for identifier in sorted(index_batches):
        meta, records = index_batches[identifier]
        md_archive.append_feed_records(feeds_dir, meta, records)
        stats["batch_appends"] += 1

    for meta, annotation in pending_annotations:
        md_archive.append_feed_annotation(feeds_dir, meta, annotation)

    destination = out if out is not None else articles_path
    save_articles(output, str(destination))
    stats["out"] = str(destination)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate a legacy articles.json into the Markdown archive"
    )
    parser.add_argument(
        "--articles", required=True, help="legacy articles.json to read"
    )
    parser.add_argument(
        "--root", default=".", help="project root (archive files go to ROOT/archive)"
    )
    parser.add_argument(
        "--feeds", default="feeds", help="per-feed index directory"
    )
    parser.add_argument(
        "--out",
        default=None,
        help="write metadata-only cache here (default: overwrite --articles)",
    )
    parser.add_argument(
        "--feed-config",
        default="feeds.toml",
        help="feeds.toml used to map legacy feed_title -> feed URL",
    )
    args = parser.parse_args(argv)

    stats = backfill(
        articles_path=args.articles,
        root=args.root,
        feeds_dir=args.feeds,
        out=args.out,
        feed_config=args.feed_config,
    )
    print(json.dumps(stats, ensure_ascii=False, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
