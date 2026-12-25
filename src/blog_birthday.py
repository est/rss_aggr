"""Find the earliest attested post date ("blog birthday") for feed sites.

The prototype is deliberately read-only and does not touch the archive or the
``data`` branch.  It asks the site itself for the earliest post date instead of
using WHOIS registration time, which is unreliable for independent domains
and often unavailable for free subdomains such as ``eu.org``.

Evidence sources (all optional, tried independently):

* WordPress-compatible REST API: oldest published post in ascending order.
* Blogger Atom/JSON feed with ``reverse=true``.
* Substack public archive API with ``sort=asc``.
* Sitemap URLs containing a publish date (e.g. ``/2020/06/22/slug/``).
* Sitemap ``lastmod`` values when they are not a uniform build timestamp,
  optionally verified against the oldest candidate post page's metadata.
* Archive/listing pages (``/archives/``, ``/posts/``) with a full list of
  dated entries; pagination is followed for a bounded number of pages.

Results are evidence, not absolute truth: an imported/migrated blog or a
partial sitemap can only tell us about the earliest post we can still find.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html as html_lib
import json
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib

import requests

USER_AGENT = "rss_aggr-blog-birthday/0.1 (+https://github.com/est/rss_aggr)"
DEFAULT_TIMEOUT = 7.0
MAX_HOMEPAGE_BYTES = 2 * 1024 * 1024
MAX_SITEMAP_BYTES = 5 * 1024 * 1024
MAX_POST_BYTES = 1024 * 1024
MAX_SUBSITEMAPS = 20
MAX_SITEMAP_URLS = 50_000
MAX_ARCHIVE_PAGES = 8
MAX_ARCHIVE_CANDIDATES = 4
CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}

_DATE_TOKEN_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
)
_URL_DATE_PATTERNS = (
    re.compile(r"/((?:19|20)\d{2})/(\d{1,2})/(\d{1,2})(?:/|$)"),
    re.compile(r"/((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})(?:/|$|[-_])"),
    re.compile(r"/((?:19|20)\d{2})(\d{2})(\d{2})(?:/|$|[-_])"),
)
_NON_POST_HOSTS = {"twitter.com", "x.com", "facebook.com", "github.com", "gitee.com"}
_EXCLUDED_PATH_SEGMENTS = frozenset(
    {
        "about",
        "about-me",
        "about.html",
        "archives",
        "archive",
        "author",
        "authors",
        "category",
        "categories",
        "category.html",
        "comments",
        "contact",
        "feed",
        "feeds",
        "friend",
        "friend-links",
        "friends",
        "guestbook",
        "label",
        "labels",
        "link",
        "links",
        "message",
        "messages",
        "msg",
        "msg.html",
        "page",
        "pages",
        "privacy",
        "rss",
        "search",
        "tag",
        "tags",
        "tag.html",
    }
)
_EXCLUDED_EXTENSIONS = (
    ".7z",
    ".avi",
    ".css",
    ".gif",
    ".gz",
    ".ico",
    ".jpeg",
    ".jpg",
    ".js",
    ".json",
    ".mp3",
    ".mp4",
    ".pdf",
    ".png",
    ".rar",
    ".rss",
    ".svg",
    ".tar",
    ".txt",
    ".webp",
    ".woff",
    ".woff2",
    ".xml",
    ".zip",
)
_NONPOST_SITEMAP_HINTS = (
    "attachment",
    "author",
    "category",
    "media",
    "page",
    "pages",
    "portfolio",
    "shuoshuo",
    "tag",
    "taxonom",
    "user",
)
_ARCHIVE_LINK_WORDS = re.compile(
    r"归档|歸檔|存档|存檔|全部文章|全部博文|所有文章|文章列表|archive|archives|posts",
    re.IGNORECASE,
)
_NEXT_LINK_TEXT_RE = re.compile(
    r"^(?:older(?:\s+(?:posts|entries))?|next(?:\s+(?:page|posts))?|"
    r"下一页|下一頁|更早|较早)\s*[»›>]*$",
    re.IGNORECASE,
)
_POST_META_KEYS = frozenset(
    {
        "article:published_time",
        "og:article:published_time",
        "date",
        "datepublished",
        "publish-date",
        "pubdate",
        "dc.date.issued",
    }
)


class _FetchError(Exception):
    pass


@dataclass
class Evidence:
    kind: str
    date: str
    url: str = ""
    detail: str = ""
    confidence: str = "medium"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BirthdayResult:
    site: str
    host: str
    status: str  # found | unresolved | error
    checked_at: str
    birthday: str | None = None
    confidence: str | None = None
    method: str | None = None
    evidence: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pure parsing helpers
# ---------------------------------------------------------------------------
def _today() -> date:
    return datetime.now(timezone.utc).date()


def _normalize_date(year: str | int, month: str | int, day: str | int) -> str | None:
    try:
        value = date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return None
    if value.year < 1990 or value > _today() + timedelta(days=1):
        return None
    return value.isoformat()


def parse_date_token(value: str | None) -> str | None:
    """Extract the first plausible calendar date from ``value``."""
    if not value:
        return None
    text = str(value).strip()
    match = _DATE_TOKEN_RE.search(text)
    if not match:
        return None
    return _normalize_date(*match.groups())


def url_date(url: str) -> str | None:
    """Return the full publish date embedded in a URL path, if any."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    for pattern in _URL_DATE_PATTERNS:
        match = pattern.search(path)
        if match:
            normalized = _normalize_date(*match.groups())
            if normalized:
                return normalized
    return None


def _host_key(host: str) -> str:
    normalized = (host or "").strip().rstrip(".").lower()
    if normalized.startswith("www."):
        normalized = normalized[4:]
    return normalized


def _is_post_url(url: str, base_host: str) -> bool:
    """Heuristic: does this sitemap URL look like an article rather than a page/taxonomy?"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    host = _host_key(parts.hostname or "")
    if not host or host in _NON_POST_HOSTS:
        return False
    if base_host and host != _host_key(base_host):
        return False
    path = parts.path or "/"
    lower_path = path.lower()
    if lower_path in ("", "/"):
        return False
    if lower_path.endswith(_EXCLUDED_EXTENSIONS):
        return False
    if lower_path.rstrip("/") in ("/archives", "/archive"):
        return False
    if re.match(r"^/archives?/(?:page/)?\d{4}(?:-\d{1,2})?/?$", lower_path):
        return False
    if re.match(r"^/archives?/(?:page/)?\d{4}/\d{1,2}/?$", lower_path):
        return False
    segments = [segment for segment in lower_path.strip("/").split("/") if segment]
    for segment in segments:
        stem = segment.rsplit(".", 1)[0]
        if segment in _EXCLUDED_PATH_SEGMENTS or stem in _EXCLUDED_PATH_SEGMENTS:
            # ``/archives/123.html`` and ``/archives/start.html`` are common
            # WordPress/Typecho post URLs; bare archive indexes were excluded
            # above, so keep paths below /archives/.
            if segment in {"archives", "archive"}:
                continue
            return False
        if segment in {"wp-json", "wp-content", "wp-includes", "xmlrpc.php"}:
            return False
    return True


def _parse_attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in re.finditer(
        r"([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))",
        tag,
    ):
        key = match.group(1).lower()
        value = next((group for group in match.groups()[1:] if group is not None), "")
        attrs.setdefault(key, html_lib.unescape(value).strip())
    return attrs


def parse_sitemap(xml_text: str, base_url: str) -> tuple[str, list] | None:
    """Parse a sitemap index or urlset; return kind and normalized items."""
    if not xml_text:
        return None
    text = xml_text.lstrip("\ufeff \t\r\n")
    if not text.startswith("<"):
        return None
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except (ET.ParseError, UnicodeError, ValueError):
        return None
    tag = root.tag.lower()
    if tag.endswith("sitemapindex"):
        items = []
        for node in root:
            if not node.tag.lower().endswith("sitemap"):
                continue
            loc = node.findtext("{*}loc") or ""
            loc = loc.strip()
            if loc:
                items.append(urljoin(base_url, loc))
        return "index", items
    if tag.endswith("urlset"):
        items = []
        for node in root:
            if not node.tag.lower().endswith("url"):
                continue
            loc = (node.findtext("{*}loc") or "").strip()
            if not loc:
                continue
            lastmod = (node.findtext("{*}lastmod") or "").strip()
            items.append((urljoin(base_url, loc), lastmod))
        return "urlset", items
    return None


def summarize_sitemap_urls(
    items: list[tuple[str, str]], base_host: str
) -> dict:
    """Extract dated-URL and lastmod evidence candidates from sitemap entries."""
    post_items = [(loc, lm) for loc, lm in items if _is_post_url(loc, base_host)]
    dated: list[tuple[str, str]] = []
    for loc, _lastmod in post_items:
        token = url_date(loc)
        if token:
            dated.append((token, loc))
    dated.sort()

    lastmods: list[tuple[str, str, str, str]] = []
    for loc, lastmod in post_items:
        token = parse_date_token(lastmod)
        if token:
            # Keep a comparable timestamp prefix for ordering candidates.
            iso_match = re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?", lastmod)
            sort_key = iso_match.group(0) if iso_match else token
            lastmods.append((token, sort_key, loc, lastmod))
    lastmods.sort(key=lambda row: (row[0], row[1]))

    lastmod_rejected = ""
    oldest_lastmod = None
    if lastmods:
        raw_values = [row[3] for row in lastmods]
        prefixes = {value[:16] for value in raw_values}
        if len(lastmods) >= 3 and (
            len(set(raw_values)) <= max(1, len(lastmods) // 10)
            or len(prefixes) == 1
        ):
            lastmod_rejected = "uniform sitemap lastmod (likely build timestamp)"
        else:
            token, _sort_key, loc, raw = lastmods[0]
            oldest_lastmod = {
                "date": token,
                "url": loc,
                "raw": raw,
                "count": len(lastmods),
            }

    return {
        "total_urls": len(items),
        "post_urls": len(post_items),
        "oldest_dated_url": (
            {"date": dated[0][0], "url": dated[0][1], "count": len(dated)}
            if dated
            else None
        ),
        "oldest_lastmod": oldest_lastmod,
        "lastmod_rejected": lastmod_rejected,
        "lastmod_count": len(lastmods),
    }


def extract_post_date(html_text: str) -> str | None:
    """Extract the published date from a single article page."""
    if not html_text:
        return None
    # Open Graph / article meta tags.
    for match in re.finditer(r"<meta\b[^>]*>", html_text, re.IGNORECASE):
        attrs = _parse_attrs(match.group(0))
        key = (
            attrs.get("property")
            or attrs.get("name")
            or attrs.get("itemprop")
            or ""
        ).strip().lower()
        if key in _POST_META_KEYS:
            parsed = parse_date_token(attrs.get("content"))
            if parsed:
                return parsed
    # JSON-LD datePublished (possibly nested or inside embedded JSON).
    for match in re.finditer(
        r"[\"']datePublished[\"']\s*:\s*[\"']([^\"']+)[\"']", html_text
    ):
        parsed = parse_date_token(match.group(1))
        if parsed:
            return parsed
    # WordPress/Notion-style embedded payloads.
    for match in re.finditer(
        r"[\"'](?:publishDay|pubDate|publishDate)[\"']\s*:\s*[\"']([^\"']+)[\"']",
        html_text,
    ):
        parsed = parse_date_token(match.group(1))
        if parsed:
            return parsed
    time_dates: set[str] = set()
    for match in re.finditer(r"<time\b[^>]*>", html_text, re.IGNORECASE):
        attrs = _parse_attrs(match.group(0))
        parsed = parse_date_token(attrs.get("datetime"))
        if parsed:
            time_dates.add(parsed)
    # A single-post page usually has one <time>; listing/message pages can
    # have many, so only trust a lone distinct <time> value.
    if len(time_dates) == 1:
        return next(iter(time_dates))
    return None


def extract_archive_dates(html_text: str) -> list[str]:
    """Collect all plausible post dates shown on an archive/listing page."""
    if not html_text:
        return []
    found: list[str] = []
    for match in re.finditer(r"<time\b[^>]*>", html_text, re.IGNORECASE):
        attrs = _parse_attrs(match.group(0))
        for value in (attrs.get("datetime"), attrs.get("content")):
            parsed = parse_date_token(value)
            if parsed:
                found.append(parsed)
    # Embedded site data (NotionNext, JSON-LD lists, etc.).
    for match in re.finditer(
        r"[\"'](?:datePublished|publishDay|pubDate|publishDate)[\"']\s*:\s*[\"']([^\"']+)[\"']",
        html_text,
    ):
        parsed = parse_date_token(match.group(1))
        if parsed:
            found.append(parsed)
    # Visible absolute dates (2020-06-22 / 2020/06/22 / 2020年6月22日).
    visible = re.sub(
        r"<script\b.*?</script>|<style\b.*?</style>", " ", html_text, flags=re.IGNORECASE | re.DOTALL
    )
    visible = re.sub(r"<[^>]+>", " ", visible)
    for match in _DATE_TOKEN_RE.finditer(visible):
        parsed = _normalize_date(*match.groups())
        if parsed:
            found.append(parsed)
    return found


def _strip_tags(fragment: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def _same_host(url: str, base_url: str) -> bool:
    try:
        return _host_key(urlsplit(url).hostname or "") == _host_key(
            urlsplit(base_url).hostname or ""
        )
    except ValueError:
        return False


def _normalize_base(url: str) -> str:
    value = (url or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    parts = urlsplit(value)
    path = parts.path or "/"
    if path.endswith("/index.html") or path.endswith("/index.htm"):
        path = path.rsplit("/", 1)[0] + "/"
    elif not path.endswith("/"):
        path += "/"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def discover_homepage(html_text: str, base_url: str) -> dict:
    """Discover API roots, generator and archive-like links from homepage HTML."""
    api_roots: list[str] = []
    generators: list[str] = []
    archive_urls: list[str] = []
    for match in re.finditer(r"<link\b[^>]*>", html_text or "", re.IGNORECASE):
        attrs = _parse_attrs(match.group(0))
        rel = (attrs.get("rel") or "").strip().lower()
        if rel == "https://api.w.org/" and attrs.get("href"):
            url = urljoin(base_url, attrs["href"])
            if url not in api_roots:
                api_roots.append(url)
    for match in re.finditer(r"<meta\b[^>]*>", html_text or "", re.IGNORECASE):
        attrs = _parse_attrs(match.group(0))
        if (attrs.get("name") or "").strip().lower() == "generator":
            content = (attrs.get("content") or "").strip()
            if content:
                generators.append(content)
    for match in re.finditer(
        r"<a\b([^>]*)>(.*?)</a>", html_text or "", re.IGNORECASE | re.DOTALL
    ):
        attrs = _parse_attrs(match.group(1))
        href = (attrs.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        url = urljoin(base_url, href)
        if not _same_host(url, base_url):
            continue
        anchor_text = _strip_tags(match.group(2))
        path = urlsplit(url).path.lower()
        is_archive_like = bool(_ARCHIVE_LINK_WORDS.search(anchor_text)) or bool(
            re.search(r"/(?:archives?|posts)(?:/|\.html?)?$", path)
        )
        if is_archive_like:
            url = url.split("#", 1)[0]
            if url not in archive_urls:
                archive_urls.append(url)
    return {
        "api_roots": api_roots,
        "generators": generators,
        "archive_urls": archive_urls,
    }


def find_next_page(html_text: str, current_url: str) -> str | None:
    """Find the next-page link for a paginated archive/listing."""
    if not html_text:
        return None
    current_page_match = re.search(r"/page/(\d+)/?$", urlsplit(current_url).path)
    current_page = int(current_page_match.group(1)) if current_page_match else 1
    for match in re.finditer(r"<link\b[^>]*>", html_text, re.IGNORECASE):
        attrs = _parse_attrs(match.group(0))
        href = (attrs.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        if "next" not in (attrs.get("rel") or "").lower().split():
            continue
        url = urljoin(current_url, href).split("#", 1)[0]
        if url != current_url and _same_host(url, current_url):
            return url
    for match in re.finditer(
        r"<a\b([^>]*)>(.*?)</a>", html_text, re.IGNORECASE | re.DOTALL
    ):
        attrs = _parse_attrs(match.group(1))
        href = (attrs.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        url = urljoin(current_url, href).split("#", 1)[0]
        if url == current_url or not _same_host(url, current_url):
            continue
        rel = (attrs.get("rel") or "").lower().split()
        if "next" in rel:
            return url
        text = _strip_tags(match.group(2))
        if _NEXT_LINK_TEXT_RE.match(text):
            return url
        next_page_match = re.search(r"/page/(\d+)/?$", urlsplit(url).path)
        if next_page_match and int(next_page_match.group(1)) == current_page + 1:
            return url
    return None


# ---------------------------------------------------------------------------
# HTTP + probes
# ---------------------------------------------------------------------------
def _request_text(
    session: requests.Session,
    url: str,
    timeout: float,
    max_bytes: int,
) -> tuple[str | None, str, str]:
    """Fetch a URL with a bounded body; return ``(text, final_url, error)``."""
    try:
        with session.get(url, timeout=timeout, allow_redirects=True, stream=True) as response:
            final_url = response.url or url
            if not response.ok:
                return None, final_url, f"HTTP {response.status_code}"
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(8192):
                if not chunk:
                    continue
                remaining = max_bytes - total
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
                if total >= max_bytes:
                    break
            raw = b"".join(chunks)
            if not raw:
                return "", final_url, ""
            encoding = response.encoding
            if not encoding or encoding.lower() in ("iso-8859-1", "latin-1"):
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    encoding = response.apparent_encoding or "utf-8"
                    text = raw.decode(encoding, "replace")
            else:
                text = raw.decode(encoding, "replace")
            return text, final_url, ""
    except requests.RequestException as exc:
        return None, url, f"{type(exc).__name__}: {exc}"[:180]


def _make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.8,*/*;q=0.5",
        }
    )
    return session


def _probe_wordpress(ctx: dict) -> Evidence | None:
    session: requests.Session = ctx["session"]
    timeout = ctx["timeout"]
    api_roots = list(ctx["discovery"].get("api_roots") or [])
    generators = " ".join(ctx["discovery"].get("generators") or []).lower()
    if not api_roots and "wordpress" in generators:
        api_roots.append(urljoin(ctx["base"], "wp-json/"))
    for api_root in api_roots[:2]:
        root = api_root if api_root.endswith("/") else api_root + "/"
        query = urlencode(
            {
                "orderby": "date",
                "order": "asc",
                "per_page": 1,
                "_fields": "date,link,title",
            }
        )
        post_url = urljoin(root, "wp/v2/posts") + "?" + query
        text, final_url, error = _request_text(session, post_url, timeout, MAX_POST_BYTES)
        if text is None:
            ctx["notes"].append(f"wp_rest: {error}")
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            ctx["notes"].append("wp_rest: response is not JSON")
            continue
        if not isinstance(payload, list) or not payload:
            ctx["notes"].append("wp_rest: no posts returned")
            continue
        first = payload[0] if isinstance(payload[0], dict) else {}
        parsed = parse_date_token(str(first.get("date") or ""))
        if parsed:
            title = ""
            raw_title = first.get("title")
            if isinstance(raw_title, dict):
                title = str(raw_title.get("rendered") or "")
            return Evidence(
                kind="wp_rest",
                date=parsed,
                url=str(first.get("link") or ""),
                detail=f"oldest wp/v2/posts entry; title={title[:80]!r}; api={final_url}",
                confidence="high",
            )
        ctx["notes"].append("wp_rest: oldest post has no parseable date")
    return None


def _probe_blogger(ctx: dict) -> Evidence | None:
    host = ctx["host"]
    generators = " ".join(ctx["discovery"].get("generators") or []).lower()
    if "blogspot." not in host and "blogger" not in generators:
        return None
    url = (
        f"https://{host}/feeds/posts/default"
        "?orderby=published&reverse=true&max-results=1&alt=json"
    )
    text, final_url, error = _request_text(ctx["session"], url, ctx["timeout"], MAX_POST_BYTES)
    if text is None:
        ctx["notes"].append(f"blogger: {error}")
        return None
    try:
        payload = json.loads(text)
        entries = payload["feed"].get("entry") or []
        first = entries[0] if entries else {}
        parsed = parse_date_token(str(first.get("published", {}).get("$t") or ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        ctx["notes"].append("blogger: invalid JSON feed")
        return None
    if not parsed:
        ctx["notes"].append("blogger: no published date")
        return None
    return Evidence(
        kind="blogger_feed",
        date=parsed,
        url=str(first.get("link", [{}])[-1].get("href") or "") if first.get("link") else "",
        detail=f"Blogger feed orderby=published&reverse=true; {final_url}",
        confidence="high",
    )


def _probe_substack(ctx: dict) -> Evidence | None:
    host = ctx["host"]
    generators = " ".join(ctx["discovery"].get("generators") or []).lower()
    if not host.endswith(".substack.com") and "substack" not in generators:
        return None
    url = f"https://{host}/api/v1/archive?sort=asc&limit=1"
    text, final_url, error = _request_text(ctx["session"], url, ctx["timeout"], MAX_POST_BYTES)
    if text is None:
        ctx["notes"].append(f"substack: {error}")
        return None
    try:
        payload = json.loads(text)
        first = payload[0] if isinstance(payload, list) and payload else {}
        parsed = parse_date_token(str(first.get("post_date") or ""))
    except (ValueError, TypeError):
        ctx["notes"].append("substack: invalid JSON")
        return None
    if not parsed:
        ctx["notes"].append("substack: no post_date")
        return None
    return Evidence(
        kind="substack_archive",
        date=parsed,
        url=str(first.get("canonical_url") or ""),
        detail=f"Substack archive sort=asc&limit=1; {final_url}",
        confidence="high",
    )


def _default_sitemap_candidates(base: str) -> list[str]:
    base = base if base.endswith("/") else base + "/"
    origin = urlunsplit((urlsplit(base).scheme, urlsplit(base).netloc, "/", "", ""))
    candidates: list[str] = []
    for candidate in (
        urljoin(base, "sitemap.xml"),
        urljoin(base, "sitemap_index.xml"),
        urljoin(base, "wp-sitemap.xml"),
        urljoin(base, "sitemap-index.xml"),
        urljoin(origin, "sitemap.xml"),
        urljoin(origin, "sitemap_index.xml"),
        urljoin(origin, "wp-sitemap.xml"),
    ):
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _sitemap_is_nonpost(url: str) -> bool:
    name = urlsplit(url).path.rsplit("/", 1)[-1].lower()
    if "post" in name and "page" not in name:
        return False
    return any(hint in name for hint in _NONPOST_SITEMAP_HINTS)


def _fetch_sitemap_items(
    ctx: dict, sitemap_url: str
) -> tuple[list[tuple[str, str]], bool, str]:
    """Fetch a sitemap (index or urlset); return items, truncated, error."""
    session: requests.Session = ctx["session"]
    timeout = ctx["timeout"]
    text, final_url, error = _request_text(session, sitemap_url, timeout, MAX_SITEMAP_BYTES)
    if text is None:
        return [], False, error
    parsed = parse_sitemap(text, final_url or sitemap_url)
    if parsed is None:
        return [], False, "not XML sitemap"
    kind, items = parsed
    if kind == "urlset":
        truncated = len(items) > MAX_SITEMAP_URLS
        return items[:MAX_SITEMAP_URLS], truncated, ""
    sub_urls = [item for item in items if not _sitemap_is_nonpost(item)]
    # Prefer explicit post sitemaps over unknown sub-sitemaps.
    sub_urls.sort(key=lambda item: 0 if "post" in urlsplit(item).path.lower() else 1)
    truncated = len(sub_urls) > MAX_SUBSITEMAPS
    all_items: list[tuple[str, str]] = []
    for sub_url in sub_urls[:MAX_SUBSITEMAPS]:
        sub_text, sub_final, sub_error = _request_text(
            session, sub_url, timeout, MAX_SITEMAP_BYTES
        )
        if sub_text is None:
            ctx["notes"].append(f"sitemap {sub_url}: {sub_error}")
            continue
        sub_parsed = parse_sitemap(sub_text, sub_final or sub_url)
        if sub_parsed is None or sub_parsed[0] != "urlset":
            continue
        sub_items = sub_parsed[1]
        remaining = MAX_SITEMAP_URLS - len(all_items)
        if remaining <= 0 or len(sub_items) > remaining:
            truncated = True
        all_items.extend(sub_items[: max(0, remaining)])
        if len(all_items) >= MAX_SITEMAP_URLS:
            break
    return all_items, truncated, ""


def _probe_sitemap(ctx: dict) -> list[Evidence]:
    session: requests.Session = ctx["session"]
    timeout = ctx["timeout"]
    base = ctx["base"]
    candidates: list[str] = []
    robots_text, _robots_final, _robots_err = _request_text(
        session, urljoin(base, "robots.txt"), timeout, 64 * 1024
    )
    if robots_text:
        for line in robots_text.splitlines():
            if line.lower().startswith("sitemap:"):
                value = line.split(":", 1)[1].strip()
                if value:
                    resolved = urljoin(base, value)
                    if resolved not in candidates:
                        candidates.append(resolved)
    for candidate in _default_sitemap_candidates(base):
        if candidate not in candidates:
            candidates.append(candidate)
    items: list[tuple[str, str]] = []
    used_sitemap = ""
    truncated = False
    errors: list[str] = []
    for candidate in candidates[:8]:
        fetched, subs_truncated, error = _fetch_sitemap_items(ctx, candidate)
        if not fetched:
            if error:
                errors.append(f"{candidate}: {error}")
            continue
        items = fetched
        used_sitemap = candidate
        truncated = subs_truncated
        break
    if not items:
        ctx["notes"].append("sitemap: no usable sitemap" + (f" ({errors[0]})" if errors else ""))
        return []
    summary = summarize_sitemap_urls(items, ctx["host"])
    ctx["notes"].append(
        f"sitemap: {summary['total_urls']} urls, {summary['post_urls']} post-like, "
        f"via {used_sitemap}"
    )
    evidences: list[Evidence] = []
    if summary["lastmod_rejected"]:
        ctx["notes"].append(f"sitemap: lastmod ignored ({summary['lastmod_rejected']})")
    oldest_dated = summary["oldest_dated_url"]
    if oldest_dated:
        evidences.append(
            Evidence(
                kind="dated_sitemap_url",
                date=oldest_dated["date"],
                url=oldest_dated["url"],
                detail=(
                    f"earliest dated URL among {oldest_dated['count']} dated sitemap "
                    "entries" + ("; sitemap truncated" if truncated else "")
                ),
                confidence="medium" if not truncated else "low",
            )
        )
    oldest_lastmod = summary["oldest_lastmod"]
    if oldest_lastmod:
        page_text, _page_final, _page_err = _request_text(
            session, oldest_lastmod["url"], timeout, MAX_POST_BYTES
        )
        meta_date = extract_post_date(page_text) if page_text else None
        if meta_date:
            evidences.append(
                Evidence(
                    kind="sitemap_lastmod_post_meta",
                    date=meta_date,
                    url=oldest_lastmod["url"],
                    detail=(
                        "page datePublished/datePublished metadata for the oldest "
                        f"sitemap lastmod candidate (lastmod={oldest_lastmod['raw'][:32]}"
                        + ("; sitemap truncated" if truncated else "")
                        + ")"
                    ),
                    confidence="medium" if not truncated else "low",
                )
            )
        else:
            evidences.append(
                Evidence(
                    kind="sitemap_lastmod",
                    date=oldest_lastmod["date"],
                    url=oldest_lastmod["url"],
                    detail=(
                        f"oldest of {oldest_lastmod['count']} varied sitemap lastmod values "
                        f"(raw={oldest_lastmod['raw'][:32]})"
                        + ("; sitemap truncated" if truncated else "")
                    ),
                    confidence="low",
                )
            )
    return evidences


def _archive_candidates(ctx: dict) -> list[str]:
    base = ctx["base"]
    candidates: list[str] = []
    for url in ctx["discovery"].get("archive_urls") or []:
        if url not in candidates:
            candidates.append(url)
    for path in ("archives/", "archive/", "posts/", "all/", "archives.html"):
        url = urljoin(base, path)
        if url not in candidates:
            candidates.append(url)
    return candidates[:MAX_ARCHIVE_CANDIDATES]


def _probe_archive(ctx: dict) -> Evidence | None:
    session: requests.Session = ctx["session"]
    timeout = ctx["timeout"]
    best: Evidence | None = None
    for candidate in _archive_candidates(ctx):
        text, final_url, error = _request_text(session, candidate, timeout, MAX_HOMEPAGE_BYTES)
        if text is None:
            continue
        dates = extract_archive_dates(text)
        if not dates:
            continue
        if len(dates) == 1 and not re.search(r"/(?:archives?|posts)/", urlsplit(final_url).path):
            continue
        visited = {final_url, candidate}
        pages = 1
        current_url = final_url
        current_text = text
        all_dates = list(dates)
        partial = False
        while pages < MAX_ARCHIVE_PAGES:
            next_url = find_next_page(current_text, current_url)
            if not next_url or next_url in visited:
                break
            visited.add(next_url)
            next_text, next_final, _next_err = _request_text(
                session, next_url, timeout, MAX_HOMEPAGE_BYTES
            )
            if next_text is None:
                partial = True
                break
            next_dates = extract_archive_dates(next_text)
            if not next_dates:
                break
            all_dates.extend(next_dates)
            current_url = next_final or next_url
            current_text = next_text
            pages += 1
        else:
            if find_next_page(current_text, current_url):
                partial = True
        if partial:
            # Check whether one more page exists beyond our budget.
            next_url = find_next_page(current_text, current_url)
            partial = bool(next_url and next_url not in visited)
        oldest = min(all_dates)
        evidence = Evidence(
            kind="archive_listing",
            date=oldest,
            url=candidate,
            detail=(
                f"{len(all_dates)} date(s) across {pages} archive page(s)"
                + (f"; pagination stopped after {MAX_ARCHIVE_PAGES} pages" if partial else "")
            ),
            confidence="medium" if not partial else "low",
        )
        if best is None:
            best = evidence
        elif (best.confidence == "low" and evidence.confidence == "medium") or (
            best.confidence == evidence.confidence and evidence.date < best.date
        ):
            best = evidence
        if best.confidence == "medium":
            break
    if best is None:
        ctx["notes"].append("archive: no dated archive/listing page found")
    return best


def _select_best(evidences: list[Evidence]) -> Evidence | None:
    if not evidences:
        return None
    # Every evidence date is an upper bound on the real first-post date
    # (a post exists on that date), so the earliest credible date wins; on a
    # tie prefer the more reliable evidence source.
    return sorted(
        evidences,
        key=lambda item: (item.date, -CONFIDENCE_RANK.get(item.confidence, 0), item.kind),
    )[0]


def resolve_birthday(
    site: str,
    *,
    feed_url: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> BirthdayResult:
    """Resolve one site's earliest attested post date."""
    checked_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    raw_site = (site or "").strip()
    if not raw_site:
        return BirthdayResult("", "", "error", checked_at, notes=["empty site URL"])
    if "://" not in raw_site:
        raw_site = "https://" + raw_site
    try:
        host = (urlsplit(raw_site).hostname or "").lower()
    except ValueError:
        host = ""
    base = _normalize_base(raw_site)
    notes: list[str] = []
    if not host:
        return BirthdayResult(site, "", "error", checked_at, notes=["invalid site URL"])

    own_session = session is None
    if session is None:
        session = _make_session()
    ctx = {
        "session": session,
        "timeout": timeout,
        "base": base,
        "host": host,
        "feed_url": feed_url,
        "homepage": "",
        "discovery": {"api_roots": [], "generators": [], "archive_urls": []},
        "notes": notes,
    }
    homepage_error = ""
    try:
        homepage_text, final_url, error = _request_text(
            session, base, timeout, MAX_HOMEPAGE_BYTES
        )
        if homepage_text is None:
            homepage_error = error
            notes.append(f"homepage: {error}")
        else:
            ctx["homepage"] = homepage_text
            ctx["base"] = _normalize_base(final_url or base)
            ctx["host"] = (urlsplit(ctx["base"]).hostname or host).lower()
            ctx["discovery"] = discover_homepage(homepage_text, ctx["base"])
    except Exception as exc:  # defensive: one bad page must not abort the run
        homepage_error = f"{type(exc).__name__}: {exc}"[:180]
        notes.append(f"homepage: {homepage_error}")

    evidences: list[Evidence] = []
    network_dead = bool(
        homepage_error and not homepage_error.startswith("HTTP ")
    )
    if network_dead:
        notes.append("skipped further probes after homepage network error")
    # Direct publisher APIs are authoritative when available; skip heavier
    # sitemap/archive probing once one succeeds.
    for probe in (_probe_wordpress, _probe_blogger, _probe_substack):
        if network_dead:
            break
        try:
            evidence = probe(ctx)
        except Exception as exc:
            notes.append(f"{probe.__name__}: {type(exc).__name__}: {exc}"[:180])
            continue
        if evidence is None:
            continue
        evidences.append(evidence)
        if evidence.confidence == "high":
            break

    if not network_dead and not any(item.confidence == "high" for item in evidences):
        try:
            evidences.extend(_probe_sitemap(ctx))
        except Exception as exc:
            notes.append(f"sitemap: {type(exc).__name__}: {exc}"[:180])
        try:
            archive_evidence = _probe_archive(ctx)
        except Exception as exc:
            notes.append(f"archive: {type(exc).__name__}: {exc}"[:180])
            archive_evidence = None
        if archive_evidence is not None:
            evidences.append(archive_evidence)

    if own_session:
        session.close()

    best = _select_best(evidences)
    if best is None:
        status = "error" if homepage_error and not evidences else "unresolved"
        return BirthdayResult(
            site=raw_site,
            host=host,
            status=status,
            checked_at=checked_at,
            evidence=[],
            notes=notes,
        )
    return BirthdayResult(
        site=raw_site,
        host=host,
        status="found",
        checked_at=checked_at,
        birthday=best.date,
        confidence=best.confidence,
        method=best.kind,
        evidence=[item.to_dict() for item in evidences],
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Feed selection / reports / CLI
# ---------------------------------------------------------------------------
def load_feed_sites(feeds_config: str | Path = "feeds.toml") -> list[dict]:
    """Read active unique feed sites from ``feeds.toml``."""
    target = Path(feeds_config)
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    sites: list[dict] = []
    seen: set[str] = set()
    for category in data.get("category") or []:
        if not isinstance(category, dict):
            continue
        category_name = str(category.get("name") or "")
        for feed in category.get("feed") or []:
            if not isinstance(feed, dict) or feed.get("skip") is True:
                continue
            raw_site = str(feed.get("site") or feed.get("url") or "").strip()
            if not raw_site:
                continue
            url = raw_site if "://" in raw_site else "https://" + raw_site
            try:
                host = (urlsplit(url).hostname or "").lower()
            except ValueError:
                host = ""
            key = _host_key(host)
            if not host or not key or key in seen:
                continue
            seen.add(key)
            sites.append(
                {
                    "site": _normalize_base(url).rstrip("/"),
                    "host": host,
                    "title": str(feed.get("title") or ""),
                    "feed_url": str(feed.get("url") or ""),
                    "category": category_name,
                }
            )
    return sites


def _render_markdown(report: dict) -> str:
    results = report.get("results") or []
    resolved = [item for item in results if item.get("status") == "found"]
    unresolved = [item for item in results if item.get("status") == "unresolved"]
    errors = [item for item in results if item.get("status") == "error"]
    resolved.sort(key=lambda item: (item.get("birthday") or "", item.get("host") or ""))
    lines = [
        "# Blog Birthday Probe",
        "",
        f"> Generated at {report['generated_at']}",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Sites probed | {len(results)} |",
        f"| Resolved | {len(resolved)} |",
        f"| High confidence | {sum(1 for item in resolved if item.get('confidence') == 'high')} |",
        f"| Medium confidence | {sum(1 for item in resolved if item.get('confidence') == 'medium')} |",
        f"| Low confidence | {sum(1 for item in resolved if item.get('confidence') == 'low')} |",
        f"| Unresolved | {len(unresolved)} |",
        f"| Errors | {len(errors)} |",
        "",
        "Confidence means: how sure we are that this is the site's earliest post "
        "(high = publisher API lists all posts; medium = dated sitemap URL or full "
        "archive listing; low = sitemap lastmod heuristic or partial listing).",
        "",
        "## Resolved",
        "",
    ]
    if resolved:
        now_day = date.fromisoformat(report["generated_at"][:10])
        lines.extend(
            [
                "| Host | Birthday | Age (days) | Confidence | Method | Evidence detail |",
                "|------|----------|------------|------------|--------|-----------------|",
            ]
        )
        for item in resolved:
            birthday = date.fromisoformat(item["birthday"])
            age = max(0, (now_day - birthday).days)
            evidence = item.get("evidence") or []
            chosen = next(
                (
                    entry
                    for entry in evidence
                    if entry.get("kind") == item.get("method")
                    and entry.get("date") == item.get("birthday")
                ),
                evidence[0] if evidence else {},
            )
            detail = chosen.get("detail", "")
            detail = detail.replace("|", "\\|")[:140]
            lines.append(
                f"| {item['host']} | {item['birthday']} | {age} | {item['confidence']} | "
                f"{item['method']} | {detail} |"
            )
    else:
        lines.append("_None._")
    if unresolved:
        lines.extend(
            [
                "",
                "## Unresolved",
                "",
                "| Host | Notes |",
                "|------|-------|",
            ]
        )
        for item in sorted(unresolved, key=lambda row: row.get("host") or ""):
            notes = "; ".join(item.get("notes") or []).replace("|", "\\|")[:240]
            lines.append(f"| {item['host']} | {notes} |")
    if errors:
        lines.extend(
            [
                "",
                "## Errors",
                "",
                "| Host | Notes |",
                "|------|-------|",
            ]
        )
        for item in sorted(errors, key=lambda row: row.get("host") or ""):
            notes = "; ".join(item.get("notes") or []).replace("|", "\\|")[:240]
            lines.append(f"| {item['host']} | {notes} |")
    lines.append("")
    return "\n".join(lines)


def compact_report(report: dict) -> dict:
    """Return the compact found-birthdays document consumed by feed summary."""
    results: list[dict] = []
    for item in report.get("results") or []:
        if not isinstance(item, dict) or item.get("status") != "found":
            continue
        evidences = item.get("evidence") or []
        chosen = next(
            (
                entry
                for entry in evidences
                if entry.get("kind") == item.get("method")
                and entry.get("date") == item.get("birthday")
            ),
            evidences[0] if evidences else {},
        )
        results.append(
            {
                "site": item.get("site", ""),
                "host": item.get("host", ""),
                "birthday": item.get("birthday"),
                "confidence": item.get("confidence"),
                "method": item.get("method"),
                "evidence_url": chosen.get("url", ""),
                "evidence_detail": chosen.get("detail", ""),
                "checked_at": item.get("checked_at", ""),
            }
        )
    results.sort(key=lambda row: str(row.get("host") or ""))
    return {
        "v": 1,
        "generated_at": report.get("generated_at", ""),
        "sites": report.get("sites", 0),
        "found": len(results),
        "results": results,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe feed sites for their earliest attested post date (blog birthday)"
    )
    parser.add_argument("--feeds-config", default="feeds.toml")
    parser.add_argument(
        "--site",
        action="append",
        default=[],
        help="probe this site URL instead of feeds.toml (repeatable)",
    )
    parser.add_argument("--limit", type=int, default=0, help="max sites from feeds.toml (0 = all)")
    parser.add_argument(
        "--sample",
        type=int,
        default=0,
        help="randomly sample N sites from feeds.toml (0 = disabled)",
    )
    parser.add_argument("--seed", type=int, default=42, help="random seed for --sample")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--out", default="", help="write Markdown report")
    parser.add_argument("--json-out", default="", help="write full JSON report")
    parser.add_argument(
        "--compact-out",
        default="",
        help="write compact found-birthdays JSON for feed-summary rendering",
    )
    parser.add_argument(
        "--summary", action="store_true", help="append Markdown report to GITHUB_STEP_SUMMARY"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.site:
        targets = []
        for raw in args.site:
            url = raw if "://" in raw else "https://" + raw
            targets.append({"site": _normalize_base(url).rstrip("/"), "feed_url": ""})
    else:
        targets = load_feed_sites(args.feeds_config)
        if args.sample > 0 and args.sample < len(targets):
            targets = random.Random(args.seed).sample(targets, args.sample)
        if args.limit > 0:
            targets = targets[: args.limit]
    started = time.time()

    def run(target: dict) -> dict:
        try:
            return resolve_birthday(
                target["site"],
                feed_url=target.get("feed_url", ""),
                timeout=args.timeout,
            ).to_dict()
        except Exception as exc:  # never let one site abort the batch
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return BirthdayResult(
                target.get("site", ""),
                target.get("host", ""),
                "error",
                now_iso,
                notes=[f"resolve crashed: {type(exc).__name__}: {exc}"[:180]],
            ).to_dict()

    results: list[dict] = []
    if targets:
        workers = max(1, int(args.workers))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run, targets))
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_seconds": round(time.time() - started, 1),
        "sites": len(results),
        "found": sum(1 for item in results if item.get("status") == "found"),
        "unresolved": sum(1 for item in results if item.get("status") == "unresolved"),
        "errors": sum(1 for item in results if item.get("status") == "error"),
        "results": results,
    }
    markdown = _render_markdown(report)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(markdown, encoding="utf-8")
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.compact_out:
        Path(args.compact_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.compact_out).write_text(
            json.dumps(compact_report(report), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.summary:
        target = os.environ.get("GITHUB_STEP_SUMMARY")
        if target:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(markdown.rstrip() + "\n")
    print(
        f"Probed {report['sites']} site(s): {report['found']} resolved, "
        f"{report['unresolved']} unresolved, {report['errors']} error(s), "
        f"{report['elapsed_seconds']}s",
        flush=True,
    )
    if not args.out and not args.json_out and not args.compact_out:
        print(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
