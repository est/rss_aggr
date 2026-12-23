"""RSS feed fetcher using feedparser."""
import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urljoin

import feedparser
import requests

from src.article_state import article_keys
from src.extractor import extract_article_text
from src.quality import is_utility_url

DEFAULT_KEEP_DAYS = 7
# Only accept a full-text extraction when it is clearly better than the feed
# body. The experiment on real feeds showed that blind replacement can shrink
# or replace content with cookie/nav boilerplate.
FULL_TEXT_MIN_ACCEPT_CHARS = 300
FULL_TEXT_MIN_GAIN_CHARS = 150
FULL_TEXT_MIN_GAIN_RATIO = 1.5
MAX_RETRIES = 2
RETRY_BACKOFF = [1, 2]  # seconds
RETRY_AFTER_MAX = 60  # cap server-provided Retry-After so a run cannot stall
MIN_PUBLISHED_YEAR = 1990
# Undated entries cannot be filtered by keep_days, so cap how many are returned
# per feed to avoid dumping an unbounded historical archive on every run.
MAX_UNDATED_ENTRIES = 50
FETCH_DEADLINE_ERROR = "fetch deadline exceeded"

_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^\s;\"']+)", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(
    r"<\?xml[^>]*?\bencoding\s*=\s*([\"'])([^\"']+)\1", re.IGNORECASE
)
_META_CHARSET_RE = re.compile(
    r"<meta[^>]+charset\s*=\s*[\"']?([A-Za-z0-9._:-]+)", re.IGNORECASE
)
_XML_DECL_CHARSET_RE = re.compile(
    r"(<\?xml[^>]*?\bencoding\s*=\s*)([\"'])[^\"']*\2", re.IGNORECASE
)


def _header_get(headers, name: str):
    """Case-insensitive header lookup that also works on plain dicts."""
    if not headers:
        return None
    try:
        value = headers.get(name)
    except AttributeError:
        value = None
    if value is not None:
        return value
    lower = name.lower()
    try:
        items = dict(headers).items()
    except (TypeError, ValueError):
        return None
    for key, val in items:
        if str(key).lower() == lower:
            return val
    return None


def _normalize_timeout(timeout: int | tuple | None) -> tuple:
    """Normalize timeout to (connect, read) tuple."""
    if timeout is None:
        return (5, 15)
    if isinstance(timeout, tuple):
        return timeout
    return (timeout, timeout)


def _response_body_bytes(resp) -> bytes:
    """Best-effort raw body bytes from a real or fake response object."""
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    if isinstance(content, str):
        return content.encode("utf-8")
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return text.encode("utf-8")
    return b""


def _encoding_candidates(resp) -> list[str]:
    """Encoding candidates in priority order.

    Priority: Content-Type charset header > BOM > XML prolog encoding > HTML
    meta charset > utf-8 > gb18030. Quotes around charset values are stripped.
    """
    candidates: list[str] = []

    def _add(value):
        if not value:
            return
        val = str(value).strip().strip("\"'").strip()
        if not val:
            return
        if any(val.lower() == existing.lower() for existing in candidates):
            return
        candidates.append(val)

    headers = getattr(resp, "headers", None) or {}
    content_type = _header_get(headers, "Content-Type")
    if content_type:
        match = _CHARSET_RE.search(str(content_type))
        if match:
            _add(match.group(1))

    raw = _response_body_bytes(resp)
    head = raw[:16384]
    if raw.startswith(b"\x00\x00\xfe\xff"):
        _add("utf-32-be")
    elif raw.startswith(b"\xff\xfe\x00\x00"):
        _add("utf-32-le")
    elif raw.startswith(b"\xef\xbb\xbf"):
        _add("utf-8-sig")
    elif raw.startswith(b"\xff\xfe"):
        _add("utf-16-le")
    elif raw.startswith(b"\xfe\xff"):
        _add("utf-16-be")

    head_text = head.decode("latin-1", errors="ignore")
    match = _XML_ENCODING_RE.search(head_text[:2048])
    if match:
        _add(match.group(2))
    match = _META_CHARSET_RE.search(head_text)
    if match:
        _add(match.group(1))

    _add("utf-8")
    _add("gb18030")
    return candidates


def _detect_encoding(resp: requests.Response) -> str:
    """Detect response encoding with priority: charset header > BOM > XML/meta > utf-8."""
    candidates = _encoding_candidates(resp)
    return candidates[0] if candidates else "utf-8"


def _normalize_xml_declaration(text: str) -> str:
    """Rewrite a decoded XML declaration's encoding attribute to utf-8.

    The returned string is already decoded Unicode, so leaving a stale
    ``encoding="gbk"`` declaration would make feedparser treat it as a mismatch.
    """
    return _XML_DECL_CHARSET_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}utf-8{m.group(2)}",
        text,
        count=1,
    )


def _decode_response_body(resp) -> str:
    """Decode a response body robustly from raw bytes when available.

    Supports real ``requests.Response`` objects and fake responses that expose
    only ``.content`` or only ``.text``.
    """
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
        if not raw:
            text = getattr(resp, "text", None)
            return text if isinstance(text, str) else ""
        for encoding in _encoding_candidates(resp):
            try:
                text = raw.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
            return _normalize_xml_declaration(text)
        # Last resort: keep extracting what we can rather than fail the feed.
        return _normalize_xml_declaration(raw.decode("utf-8", errors="replace"))
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return _normalize_xml_declaration(text)
    if isinstance(content, str):
        return _normalize_xml_declaration(content)
    return ""


def _retry_after_seconds(resp: requests.Response) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP date)."""
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        retry_dt = parsedate_to_datetime(value)
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=timezone.utc)
        delta = (retry_dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


def _backoff_delay(attempt: int, resp: requests.Response | None = None) -> float:
    """Exponential backoff, preferring a server-provided Retry-After."""
    if resp is not None:
        retry_after = _retry_after_seconds(resp)
        if retry_after is not None:
            return min(retry_after, RETRY_AFTER_MAX)
    if attempt < len(RETRY_BACKOFF):
        return RETRY_BACKOFF[attempt]
    return min(2 ** attempt, RETRY_AFTER_MAX)


def _request_with_retry(url: str, headers: dict, timeout: tuple,
                        max_retries: int = MAX_RETRIES) -> requests.Response:
    """GET with exponential backoff retry for transient errors.

    304 is returned as-is (never raised). 429 and 5xx responses are retried;
    other 4xx responses fail immediately.
    """
    last_exc = None
    for attempt in range(max_retries + 1):
        resp = None
        try:
            resp = requests.get(url, timeout=timeout, headers=headers)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            last_exc = e
        else:
            if resp.status_code == 304:
                return resp
            if resp.status_code == 429 or resp.status_code >= 500:
                last_exc = requests.exceptions.HTTPError(
                    f"{resp.status_code} Server Error for url: {url}", response=resp)
            else:
                resp.raise_for_status()
                return resp

        if attempt < max_retries:
            time.sleep(_backoff_delay(attempt, resp))
        else:
            break

    if last_exc is None:
        raise requests.exceptions.RequestException(f"request failed for {url}")
    raise last_exc


def _normalize_published_dt(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    if dt.year < MIN_PUBLISHED_YEAR:
        return ""
    if dt > now + timedelta(hours=1):
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_raw_entry_date(value) -> datetime | None:
    """Parse a raw feed date string (ISO 8601 or RFC 822/2822)."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        pass
    # email.utils maps out-of-range years like "0001" to 2001; reject obvious
    # pre-1990 4-digit years in RFC 822/2822 dates before parsing.
    year_match = re.search(r"(?<![\d+-])(\d{4})(?!\d)", raw)
    if year_match and int(year_match.group(1)) < MIN_PUBLISHED_YEAR:
        return None
    try:
        return parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_entry_published(entry, now: datetime | None = None) -> str:
    """Return a normalized UTC ISO timestamp, or "" when unusable.

    Uses feedparser's ``*_parsed`` tuples first and falls back to the raw
    ``published``/``updated`` strings when those are missing or invalid.
    Rejects pre-1990 dates (feedparser often yields year 1 / epoch for broken
    feeds) and dates more than an hour in the future.
    """
    now = now or datetime.now(timezone.utc)
    for key in ("published_parsed", "updated_parsed"):
        try:
            if key not in entry:
                continue
        except TypeError:
            pass
        parsed = entry.get(key)
        if not parsed:
            continue
        try:
            dt = datetime(*tuple(parsed)[:6], tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        normalized = _normalize_published_dt(dt, now)
        if normalized:
            return normalized

    for key in ("published", "updated"):
        try:
            if key not in entry:
                continue
        except TypeError:
            pass
        normalized = _normalize_published_dt(_parse_raw_entry_date(entry.get(key)), now)
        if normalized:
            return normalized
    return ""


def _update_conditional_state(
    feed_state: dict | None, resp: requests.Response, *, keep_missing: bool = False
):
    if feed_state is None:
        return
    headers = getattr(resp, "headers", None) or {}
    etag = _header_get(headers, "ETag")
    last_mod = _header_get(headers, "Last-Modified")
    if etag:
        feed_state["etag"] = etag
    elif not keep_missing:
        feed_state.pop("etag", None)
    if last_mod:
        feed_state["last_modified"] = last_mod
    elif not keep_missing:
        feed_state.pop("last_modified", None)


def _visible_length(html: str) -> int:
    """Approximate the readable text length of feed content."""
    if not html:
        return 0
    text = re.sub(r"<[^>]+>", " ", html)
    return len(unescape(text).strip())


def _title_keywords(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def _compile_title_patterns(patterns) -> list[re.Pattern]:
    compiled: list[re.Pattern] = []
    if isinstance(patterns, str):
        patterns = [patterns]
    if not isinstance(patterns, (list, tuple)):
        return compiled
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern:
            continue
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error:
            continue
    return compiled


def fetch_feed(feed_info: dict, timeout: int | tuple | None = None,
               keep_days: int = DEFAULT_KEEP_DAYS,
               user_agent: str = "rss_aggr/1.0", skip_titles: list[str] = None,
               feed_state: dict | None = None,
               max_entries_per_feed: int = 0,
               full_text_mode: str = "off",
               full_text_min_chars: int = 500,
               full_text_timeout: int = 10,
               full_text_max_per_feed: int = 3,
               known_keys: set[str] | None = None,
               extra_known_keys: set[str] | None = None,
               skip_title_patterns: list[str] | None = None) -> dict:
    """Fetch a single RSS feed, return entries within keep_days, filtered by rules.

    Args:
        feed_state: dict from feed_state.json for this feed (stores etag/last_modified).
        max_entries_per_feed: cap on returned entries (0 = unlimited). Entries
            are sorted newest-first, duplicates within the feed are collapsed,
            and entries already present in ``known_keys`` are filtered out
            before the cap is applied.
        skip_title_patterns: global regex title filters. Per-feed
            ``skip_titles``/``skip_title_patterns`` in ``feed_info`` are added.
    """
    timeout = _normalize_timeout(timeout)
    keywords = _title_keywords(skip_titles) + _title_keywords(
        feed_info.get("skip_titles")
    )
    skip_keywords = [s.casefold() for s in keywords if s]
    title_patterns = _compile_title_patterns(
        _title_keywords(skip_title_patterns)
        + _title_keywords(feed_info.get("skip_title_patterns"))
    )
    headers = {"User-Agent": user_agent}

    # Conditional request headers
    if feed_state:
        if feed_state.get("etag"):
            headers["If-None-Match"] = feed_state["etag"]
        if feed_state.get("last_modified"):
            headers["If-Modified-Since"] = feed_state["last_modified"]

    try:
        resp = _request_with_retry(feed_info["xml_url"], headers, timeout)
    except requests.exceptions.HTTPError as e:
        return {
            "feed": feed_info,
            "status": "error",
            "error": str(e),
            "entries": [],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        return {
            "feed": feed_info,
            "status": "error",
            "error": str(e),
            "entries": [],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    if resp.status_code == 304:
        # A 304 is still a valid validator refresh; keep existing validators
        # when a CDN/proxy omits ETag/Last-Modified from the 304 response.
        _update_conditional_state(feed_state, resp, keep_missing=True)
        return {
            "feed": feed_info,
            "status": "not_modified",
            "entries": [],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    parsed = feedparser.parse(_decode_response_body(resp))

    # A malformed feed or an HTML/WAF page must not look like a healthy empty
    # feed, otherwise it never enters the error/disable lifecycle.
    if not parsed.entries and (
        getattr(parsed, "bozo", False) or not getattr(parsed, "version", "")
    ):
        reason = getattr(parsed, "bozo_exception", None) or "not a feed document"
        # Do not persist validators from a response we could not parse: they
        # would make the next request 304 and starve the feed forever.
        if feed_state is not None:
            feed_state.pop("etag", None)
            feed_state.pop("last_modified", None)
        return {
            "feed": feed_info,
            "status": "error",
            "error": f"parse error: {reason}",
            "entries": [],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    # Only trust conditional headers from a response that parsed as a feed.
    _update_conditional_state(feed_state, resp)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=keep_days)
    feed_xml_url = (
        feed_info.get("xml_url") or getattr(resp, "url", None) or ""
    ).strip()
    site_url = (
        feed_info.get("html_url")
        or feed_info.get("site_url")
        or (parsed.feed.get("link") if getattr(parsed, "feed", None) else "")
        or ""
    ).strip()
    base_url = site_url or feed_xml_url
    entries = []
    for entry in parsed.entries:
        pub_date = _parse_entry_published(entry, now)

        # Skip articles older than keep_days
        if pub_date:
            try:
                pub_dt = datetime.strptime(pub_date, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                if pub_dt < cutoff:
                    continue
            except ValueError:
                pub_date = ""

        content = ""
        if hasattr(entry, "content") and entry.content:
            raw = entry.content
            content = raw if isinstance(raw, str) else raw[0].get("value", "")
        elif hasattr(entry, "summary"):
            content = entry.summary
        elif hasattr(entry, "description"):
            content = entry.description

        raw_link = (entry.get("link") or "").strip()
        link = urljoin(base_url, raw_link) if base_url and raw_link else raw_link

        entry_id = (entry.get("id") or link or "").strip()
        if not entry_id:
            # No usable identity means the entry cannot be deduped or rendered.
            continue
        guid = hashlib.sha256(entry_id.encode()).hexdigest()[:16]

        author = entry.get("author", "")
        if not author and hasattr(entry, "authors") and entry.authors:
            author = entry.authors[0].get("name", "")

        title = entry.get("title", "")

        # Filter: skip by title keywords / regex rules (global + per-feed)
        title_folded = title.casefold()
        if skip_keywords and any(p in title_folded for p in skip_keywords):
            continue
        if title_patterns and any(p.search(title) for p in title_patterns):
            continue

        entries.append({
            "guid": guid,
            "title": title,
            "link": link,
            "author": author,
            "content": content,
            "published": pub_date,
            "feed_title": feed_info.get("title", ""),
            "feed_category": feed_info.get("category", ""),
        })

    # Newest first; undated entries sort last. Keeps ties stable.
    entries.sort(key=lambda e: (e["published"] != "", e["published"]), reverse=True)

    # Collapse duplicate link/guid entries within the same feed, keeping the
    # newest (first after sorting) representative.
    deduped = []
    seen_keys: set[str] = set()
    for entry in entries:
        keys = article_keys(entry)
        if keys and any(key in seen_keys for key in keys):
            continue
        seen_keys.update(keys)
        deduped.append(entry)
    entries = deduped

    # Filter out entries we already have before applying the per-feed cap, so
    # known newest entries do not crowd out unseen older ones.
    if known_keys or extra_known_keys:
        global_known = known_keys or set()
        feed_known = extra_known_keys or set()
        entries = [
            entry for entry in entries
            if not any(
                key in global_known or key in feed_known
                for key in article_keys(entry)
            )
        ]

    # Cap undated entries too: they bypass the keep_days window.
    if MAX_UNDATED_ENTRIES > 0:
        dated = [entry for entry in entries if entry["published"]]
        undated = [entry for entry in entries if not entry["published"]]
        entries = dated + undated[:MAX_UNDATED_ENTRIES]

    if max_entries_per_feed and max_entries_per_feed > 0:
        entries = entries[:max_entries_per_feed]

    mode = (full_text_mode or "off").strip().lower()
    if mode in ("short", "always"):
        limit = full_text_max_per_feed if full_text_max_per_feed > 0 else len(entries)
        extracted_count = 0
        for entry in entries:
            if extracted_count >= limit:
                break
            if (
                (known_keys and any(key in known_keys for key in article_keys(entry)))
                or (
                    extra_known_keys
                    and any(key in extra_known_keys for key in article_keys(entry))
                )
            ):
                # The main fetch step will skip this duplicate; do not fetch
                # the original page just to throw the body away.
                continue
            if mode == "short" and _visible_length(entry.get("content", "")) >= full_text_min_chars:
                continue
            link = (entry.get("link") or "").strip()
            if not link or is_utility_url(link):
                continue
            extracted = extract_article_text(
                link,
                timeout=full_text_timeout,
                user_agent=user_agent,
            )
            if not extracted:
                continue
            extracted_len = len(extracted.strip())
            original_len = _visible_length(entry.get("content", ""))
            if (
                extracted_len < FULL_TEXT_MIN_ACCEPT_CHARS
                or extracted_len < original_len + FULL_TEXT_MIN_GAIN_CHARS
                or extracted_len < original_len * FULL_TEXT_MIN_GAIN_RATIO
            ):
                continue
            entry["extracted_markdown"] = extracted
            extracted_count += 1

    return {
        "feed": feed_info,
        "status": "ok",
        "entries": entries,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_all_feeds(feeds: list[dict], timeout: int = 15, keep_days: int = DEFAULT_KEEP_DAYS,
                    user_agent: str = "rss_aggr/1.0", skip_titles: list[str] = None,
                    max_workers: int = 10, feeds_state: dict | None = None,
                    max_entries_per_feed: int = 0,
                    full_text_mode: str = "off",
                    full_text_min_chars: int = 500,
                    full_text_timeout: int = 10,
                    full_text_max_per_feed: int = 3,
                    known_keys: set[str] | None = None,
                    known_keys_by_feed: dict[str, set[str]] | None = None,
                    deadline_seconds: float | None = None,
                    skip_title_patterns: list[str] | None = None) -> list[dict]:
    """Fetch all feeds in parallel with progress logging.

    Results are always returned in the order of ``feeds`` (not completion
    order) so cross-feed dedupe attribution is deterministic.

    Args:
        max_workers: number of parallel threads.
        feeds_state: dict of {url: feed_state} from feed_state.json for conditional requests.
        max_entries_per_feed: per-feed entry cap (0 = unlimited).
        full_text_mode: ``off``, ``short`` or ``always``; see src.extractor.
        deadline_seconds: optional overall deadline. Tasks that would start at
            or after the deadline return an error result without making network
            requests.
    """
    total = len(feeds)
    done = 0
    ok = 0
    not_mod = 0
    err = 0
    results: list[dict] = []
    deadline = (
        None if deadline_seconds is None
        else time.monotonic() + deadline_seconds
    )
    print(f"  Starting {total} feeds ({max_workers} workers, keep_days={keep_days})...", flush=True)

    def _error_result(f, error: str) -> dict:
        return {
            "feed": f,
            "status": "error",
            "error": error,
            "entries": [],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    def _fetch_one(f):
        if deadline is not None and time.monotonic() >= deadline:
            return _error_result(f, FETCH_DEADLINE_ERROR)
        url = f["xml_url"]
        fs = (feeds_state or {}).get(url)
        return fetch_feed(f, timeout, keep_days, user_agent, skip_titles,
                          feed_state=fs, max_entries_per_feed=max_entries_per_feed,
                          full_text_mode=full_text_mode,
                          full_text_min_chars=full_text_min_chars,
                          full_text_timeout=full_text_timeout,
                          full_text_max_per_feed=full_text_max_per_feed,
                          known_keys=known_keys,
                          extra_known_keys=(known_keys_by_feed or {}).get(url),
                          skip_title_patterns=skip_title_patterns)

    ordered_results: list[dict | None] = [None] * total
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_fetch_one, f): (idx, f)
            for idx, f in enumerate(feeds)
        }
        for future in as_completed(futures):
            idx, f = futures[future]
            try:
                r = future.result()
            except Exception as e:
                r = _error_result(f, str(e))
            ordered_results[idx] = r
            done += 1
            if r["status"] == "ok":
                ok += 1
                n = len(r["entries"])
                print(f"  [{done}/{total}] OK  {r['feed']['title']} ({n} entries)", flush=True)
            elif r["status"] == "not_modified":
                not_mod += 1
                print(f"  [{done}/{total}] 304 {r['feed']['title']}", flush=True)
            else:
                err += 1
                print(f"  [{done}/{total}] ERR {r['feed']['title']}: {r.get('error', '')[:100]}", flush=True)

    results = [r for r in ordered_results if r is not None]
    print(f"  Fetch done: {ok} ok, {not_mod} not modified, {err} errors", flush=True)
    return results
