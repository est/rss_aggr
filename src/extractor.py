"""Best-effort full-text extraction for feeds that only publish excerpts.

The durable archive normally stores the content supplied by the feed. Many
feeds only include a one-line summary or an image, so this module optionally
fetches the linked page and extracts its main text. It is intentionally
best-effort: any network/parse failure returns an empty string and the caller
keeps the original feed body.
"""
from __future__ import annotations

import re
from urllib.parse import urljoin

import requests

try:  # pragma: no cover - fallback for older checkouts during refactors
    from src.urls import is_safe_public_http_url
except ImportError:  # pragma: no cover
    from src.urls import is_safe_http_url as is_safe_public_http_url

from src.sanitize import sanitize_markdown

DEFAULT_USER_AGENT = "rss_aggr/1.0 (+https://github.com/est/rss_aggr/)"
DEFAULT_TIMEOUT = 10
MAX_BYTES = 5_000_000
MAX_REDIRECTS = 5
MAX_TEXT_CHARS = 100_000
MIN_EXTRACTED_CHARS = 40

_TEXT_CONTENT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^\s;\"']+)", re.IGNORECASE)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _looks_like_html(html: str) -> bool:
    head = html[:2048].lower()
    return "<html" in head or "<body" in head or "<article" in head


def _header_value(headers, name: str) -> str:
    if not headers:
        return ""
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    return value if isinstance(value, str) else ""


def extract_article_text(
    url: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    user_agent: str = DEFAULT_USER_AGENT,
    min_chars: int = MIN_EXTRACTED_CHARS,
    max_chars: int = MAX_TEXT_CHARS,
) -> str:
    """Fetch ``url`` and return its main text as Markdown, or ``""``.

    The URL must be a public http(s) URL. Redirects are followed manually, up
    to :data:`MAX_REDIRECTS` hops, validating every target before requesting
    it so a public URL cannot redirect to an internal address. Response size
    is capped so a broken or hostile page cannot exhaust the runner. Any
    failure is swallowed: this is an enhancement, never a reason to fail the
    fetch step.
    """
    if not is_safe_public_http_url(url):
        return ""

    current_url = url
    resp = None
    content_type = ""
    raw = b""

    try:
        for hop in range(MAX_REDIRECTS + 1):
            if not is_safe_public_http_url(current_url):
                return ""
            try:
                resp = requests.get(
                    current_url,
                    timeout=(5, timeout),
                    headers={"User-Agent": user_agent},
                    stream=True,
                    allow_redirects=False,
                )
            except requests.RequestException:
                return ""

            status = getattr(resp, "status_code", 0) or 0
            headers = getattr(resp, "headers", {}) or {}

            if status in _REDIRECT_STATUSES:
                location = _header_value(headers, "Location")
                if not location.strip() or hop >= MAX_REDIRECTS:
                    return ""
                try:
                    next_url = urljoin(current_url, location.strip())
                except ValueError:
                    return ""
                # Validate before making the next request; close and drop the
                # redirect response first.
                resp.close()
                resp = None
                if not is_safe_public_http_url(next_url):
                    return ""
                current_url = next_url
                continue

            if 300 <= status < 400 or not resp.ok:
                return ""
            # Re-check the final URL as reported by the client as well.
            if not is_safe_public_http_url(getattr(resp, "url", "") or current_url):
                return ""

            content_type = _header_value(headers, "Content-Type").lower()
            if content_type and not any(
                kind in content_type for kind in _TEXT_CONTENT_TYPES
            ):
                return ""

            chunks: list[bytes] = []
            total = 0
            try:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    remaining = MAX_BYTES - total
                    if remaining <= 0:
                        break
                    chunks.append(chunk[:remaining])
                    total += len(chunks[-1])
                    if total >= MAX_BYTES:
                        break
            except Exception:  # noqa: BLE001 - network failure is best-effort
                return ""
            raw = b"".join(chunks)
            break
        else:
            return ""
    finally:
        if resp is not None:
            resp.close()

    if not raw:
        return ""

    try:
        # Decode with the declared charset (or BOM) before checking whether
        # the document looks like HTML, so UTF-16/GBK pages are handled too.
        candidates: list[str] = []
        match = _CHARSET_RE.search(content_type)
        if match:
            candidates.append(match.group(1).strip())
        if raw.startswith(b"\xef\xbb\xbf"):
            candidates.append("utf-8-sig")
        elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            candidates.append("utf-16")
        candidates.append("utf-8")
        html = ""
        for encoding in candidates:
            try:
                html = raw.decode(encoding, errors="replace")
                break
            except (LookupError, UnicodeError):
                continue
        if not _looks_like_html(html):
            return ""
    except Exception:  # noqa: BLE001 - extraction is best-effort
        return ""

    try:
        import trafilatura

        extracted = trafilatura.extract(
            html,
            url=url,
            output_format="markdown",
            include_comments=False,
            include_tables=False,
            include_formatting=True,
            include_links=True,
            favor_precision=True,
        )
    except Exception:  # noqa: BLE001 - optional dependency / parser failure
        return ""

    try:
        text = sanitize_markdown(extracted or "").strip()
    except Exception:  # noqa: BLE001 - sanitizer should never break extraction
        return ""
    if len(text) < min_chars:
        return ""
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n\n…"
    return text


def is_public_http_url(url: str) -> bool:
    """Compatibility wrapper used by callers/tests."""
    return is_safe_public_http_url(url)


def looks_like_html(text: str) -> bool:
    """Small helper kept public for tests."""
    return _looks_like_html(text)
