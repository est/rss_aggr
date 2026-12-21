#!/usr/bin/env python3
"""Scrape V2EX VXNA node for RSS feed submission posts and add new feeds to feeds.toml.

Usage:
    python3 vxna/scrape.py [--token TOKEN] [--pages N]

Prefer setting the token via the VXNA_TOKEN environment variable so it does not
appear in process arguments.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.urls import canonical_url, is_safe_public_http_url  # noqa: E402

USER_AGENT = "rss_aggr/1.0 (+https://github.com/est/rss_aggr/)"


def fetch_page(token: str, page: int) -> list:
    """Fetch a single page of VXNA topics via V2EX API v2."""
    auth = token if token.startswith("Bearer ") else f"Bearer {token}"
    url = f"https://www.v2ex.com/api/v2/nodes/vxna/topics?p={page}"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": auth,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    result = data.get("result", [])
    return result if isinstance(result, list) else []


def extract_rss_feeds(topic: dict) -> list[tuple[str, str, str]]:
    """Extract RSS feed URLs from a VXNA topic.

    Returns list of (clean_title, rss_url, site_url).
    """
    content = topic.get("content", "")
    title = topic.get("title", "")

    urls = re.findall(r'https?://[^\s\)">\n]+', content)
    rss_urls = [
        u.rstrip(",.)]")
        for u in urls
        if re.search(r"(rss|feed|atom|\.xml)", u, re.I)
    ]
    rss_explicit = re.findall(
        r'(?:RSS|rss|订阅源)[：:\s]*(https?://[^\s\)">\n]+)', content
    )
    for url in rss_explicit:
        url = url.rstrip(",.)]")
        if url not in rss_urls:
            rss_urls.append(url)

    feeds = []
    for url in rss_urls:
        if not is_safe_public_http_url(url):
            continue
        site_match = re.search(r"https?://([^/]+)", url)
        site = f"https://{site_match.group(1)}" if site_match else ""
        if site and not is_safe_public_http_url(site):
            site = ""
        clean_title = re.sub(r"申请(收录|更换|移除)|个人博客|～|~", "", title).strip(": ：")
        feeds.append((clean_title, url, site))
    return feeds


def _toml_string(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def load_existing_urls(feeds_file: str) -> set:
    """Load existing feed URLs from feeds.toml as canonical keys."""
    try:
        content = Path(feeds_file).read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    urls = set()
    for raw in re.findall(r'url\s*=\s*"((?:[^"\\]|\\.)*)"', content):
        try:
            value = json.loads(f'"{raw}"')
        except ValueError:
            value = raw
        urls.add(canonical_url(value) or value)
    return urls


def add_feeds_to_toml(feeds_file: str, new_feeds: list[tuple[str, str, str]]):
    """Append new feeds to feeds.toml with escaped TOML strings."""
    lines = []
    for title, url, site in new_feeds:
        clean_title = title[:60] if title else url.split("//")[-1].split("/")[0]
        lines.append("")
        lines.append("[[category.feed]]")
        lines.append(f"title = {_toml_string(clean_title)}")
        lines.append(f"url = {_toml_string(url)}")
        lines.append(f"site = {_toml_string(site)}")
        lines.append("")

    with open(feeds_file, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description="Scrape VXNA for RSS feeds")
    parser.add_argument(
        "--token",
        default=os.environ.get("VXNA_TOKEN", ""),
        help="V2EX API bearer token (prefer VXNA_TOKEN env var)",
    )
    parser.add_argument("--pages", type=int, default=50, help="Max pages to scrape")
    parser.add_argument("--feeds-file", default="feeds.toml", help="Path to feeds.toml")
    parser.add_argument("--dry-run", action="store_true", help="Don't write, just print")
    args = parser.parse_args()

    if not args.token:
        print("Error: VXNA_TOKEN not set. Use --token or set VXNA_TOKEN env var.")
        sys.exit(1)

    existing_urls = load_existing_urls(args.feeds_file)
    print(f"Existing feeds: {len(existing_urls)}")

    all_feeds = []
    for page in range(1, args.pages + 1):
        topics = fetch_page(args.token, page)
        if not topics:
            print(f"Page {page}: empty - stopping")
            break
        print(f"Page {page}: {len(topics)} topics")
        for topic in topics:
            all_feeds.extend(extract_rss_feeds(topic))

    seen = set()
    unique = []
    for title, url, site in all_feeds:
        key = canonical_url(url) or url
        if key in seen or key in existing_urls:
            continue
        seen.add(key)
        unique.append((title, url, site))

    print(f"\nNew feeds found: {len(unique)}")
    if args.dry_run:
        for _title, url, _site in unique:
            print(f"  + {url}")
        return

    add_feeds_to_toml(args.feeds_file, unique)
    print(f"Added {len(unique)} new feeds to {args.feeds_file}")
    for _title, url, _site in unique:
        print(f"  + {url}")


if __name__ == "__main__":
    main()
