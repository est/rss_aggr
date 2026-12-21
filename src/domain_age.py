"""Domain registration-age lookup via WHOIS (with RDAP fallback).

The implementation uses only the Python standard library for WHOIS (TCP port
43) and the existing ``requests`` dependency for RDAP.  It intentionally does
not shell out to the ``whois`` binary, so it works on stock GitHub Actions
``ubuntu-latest`` runners without installing extra packages.

Results are cached in a small JSON file keyed by registrable domain.  Shared
hosting suffixes (for example ``github.io`` or ``pages.dev``) are flagged:
their WHOIS registration date belongs to the platform, not to the blog.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import tempfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

CACHE_VERSION = 1
DEFAULT_CACHE_PATH = ".whois-cache.json"
DEFAULT_WHOIS_PORT = 43
DEFAULT_TIMEOUT = 8.0
DEFAULT_RDAP_TIMEOUT = 10.0
MAX_RESPONSE_BYTES = 128 * 1024
# A domain's creation date is immutable (ignoring rare expiry/re-registration),
# so successful lookups and shared-hosting classifications are cached without
# expiry.  Only failed lookups expire and retry after a day.
CACHE_TTL_OK = None
CACHE_TTL_ERROR = timedelta(days=1)

IANA_WHOIS_SERVER = "whois.iana.org"
RDAP_BASE_URL = "https://rdap.org/domain/"

# Common multi-label public suffixes.  This is not a full PSL replacement; it
# covers the suffixes most likely to appear in this archive and avoids a new
# dependency.  Unknown suffixes fall back to the last two labels.
MULTI_LABEL_SUFFIXES = frozenset(
    {
        "ac.cn",
        "ac.jp",
        "ac.uk",
        "asn.au",
        "co.id",
        "co.il",
        "co.in",
        "co.jp",
        "co.kr",
        "co.nz",
        "co.uk",
        "co.za",
        "com.ar",
        "com.au",
        "com.br",
        "com.cn",
        "com.hk",
        "com.mx",
        "com.my",
        "com.pl",
        "com.sg",
        "com.tr",
        "com.tw",
        "com.ua",
        "com.vn",
        "edu.au",
        "edu.cn",
        "edu.hk",
        "edu.tw",
        "gov.cn",
        "gov.uk",
        "gov.tw",
        "id.au",
        "in.th",
        "net.au",
        "net.cn",
        "net.ru",
        "net.uk",
        "ne.jp",
        "nic.in",
        "or.jp",
        "or.kr",
        "org.au",
        "org.cn",
        "org.hk",
        "org.ru",
        "org.tw",
        "org.uk",
        "per.kr",
    }
)

# Domains under these suffixes are hosted by a shared platform.  The
# platform's registration date says nothing about the author's blog age.
SHARED_HOSTING_SUFFIXES = frozenset(
    {
        "appspot.com",
        "bearblog.dev",
        "blogspot.com",
        "codeberg.page",
        "deno.dev",
        "framer.website",
        "gitbook.io",
        "github.io",
        "gitlab.io",
        "gitee.io",
        "hashnode.dev",
        "hatenablog.com",
        "herokuapp.com",
        "medium.com",
        "netlify.app",
        "neocities.org",
        "notion.site",
        "pages.dev",
        "readthedocs.io",
        "substack.com",
        "telegra.ph",
        "tumblr.com",
        "vercel.app",
        "wixsite.com",
        "wordpress.com",
    }
)

_CREATION_KEYS = (
    "creation date",
    "created on",
    "created date",
    "created",
    "domain registration date",
    "domain create date",
    "record created",
    "registered on",
    "registered date",
    "registration date",
    "registration time",
    "registered",
    "date registered",
    "registration date",
)
_CREATION_RE = re.compile(
    r"^\s*\[?(" + "|".join(re.escape(key) for key in _CREATION_KEYS) + r")\]?"
    r"\s*[:：]?\s*(.+?)\s*$",
    re.IGNORECASE,
)
_DATE_TOKEN_RE = re.compile(
    r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?"
    r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?|"
    r"\d{1,2}-[A-Za-z]{3}-\d{4}|\d{4}/\d{2}/\d{2})"
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S%z",
    "%Y-%m-%d %H:%M:%S %Z",
    "%d-%b-%Y",
    "%d-%B-%Y",
)


@dataclass
class DomainLookup:
    domain: str
    status: str  # "ok" | "error"
    created: str | None = None
    source: str | None = None  # "whois" | "rdap"
    error: str = ""
    checked_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_domain(url: str) -> str:
    """Return the lower-cased hostname from a URL, or an empty string."""
    if not isinstance(url, str):
        return ""
    value = url.strip()
    if not value:
        return ""
    if "://" not in value:
        value = "http://" + value
    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return ""
    host = host.strip().rstrip(".").lower()
    if not host or host == "localhost":
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ""
    if "." not in host or not re.fullmatch(r"[a-z0-9\-._]+", host):
        return ""
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    return host


def registrable_domain(host: str) -> str:
    """Return the registrable domain for a hostname (best-effort eTLD+1)."""
    normalized = (host or "").strip().rstrip(".").lower()
    if not normalized:
        return ""
    try:
        normalized = normalized.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    labels = [label for label in normalized.split(".") if label]
    if len(labels) <= 2:
        return normalized
    last_two = ".".join(labels[-2:])
    if last_two in MULTI_LABEL_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last_two


def domain_from_url(url: str) -> str:
    """Return the registrable domain for an article URL, or an empty string."""
    host = extract_domain(url)
    return registrable_domain(host) if host else ""


def is_shared_hosting(domain: str) -> bool:
    """Whether a registrable domain belongs to a shared hosting platform."""
    normalized = (domain or "").strip().rstrip(".").lower()
    if not normalized:
        return False
    for suffix in SHARED_HOSTING_SUFFIXES:
        if normalized == suffix or normalized.endswith("." + suffix):
            return True
    return False


def _parse_date_value(value: str) -> date | None:
    text = (value or "").strip()
    match = _DATE_TOKEN_RE.search(text)
    if not match:
        return None
    raw = match.group(1)
    token = raw.replace("T", " ")
    candidates = (
        raw,
        raw.replace("Z", "+00:00"),
        token,
        token.replace("Z", "+00:00"),
    )
    for candidate in candidates:
        try:
            return datetime.fromisoformat(candidate).date()
        except ValueError:
            continue
    for fmt in _DATE_FORMATS:
        for candidate in (raw, token):
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def parse_creation_date(text: str) -> date | None:
    """Extract the domain creation/registration date from WHOIS text."""
    for line in (text or "").splitlines():
        match = _CREATION_RE.match(line)
        if not match:
            continue
        parsed = _parse_date_value(match.group(2))
        if parsed is not None:
            return parsed
    return None


def parse_whois_refer(text: str) -> str:
    """Find a referral WHOIS server in an IANA/registry response."""
    for line in (text or "").splitlines():
        match = re.match(
            r"^\s*(?:refer|whois|registrar whois server)\s*[:：]\s*(\S+)\s*$",
            line,
            re.IGNORECASE,
        )
        if match:
            server = match.group(1).strip().rstrip("/")
            if server and "." in server:
                return server.lower()
    return ""


def whois_query(server: str, query: str, *, port: int = DEFAULT_WHOIS_PORT,
                timeout: float = DEFAULT_TIMEOUT) -> str:
    """Send a single WHOIS query and return decoded text (bounded size)."""
    chunks: list[bytes] = []
    total = 0
    with socket.create_connection((server, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((query + "\r\n").encode("ascii", "ignore"))
        while total < MAX_RESPONSE_BYTES:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
            total += len(data)
    return b"".join(chunks).decode("utf-8", "replace")


def _tld_server(tld: str, timeout: float) -> str:
    errors: list[str] = []
    try:
        response = whois_query(IANA_WHOIS_SERVER, tld, timeout=timeout)
        server = parse_whois_refer(response)
        if server:
            return server
        errors.append("no referral")
    except OSError as exc:
        errors.append(str(exc))
    # Fallback convention used by many ccTLD registries.
    fallback = f"whois.nic.{tld}"
    try:
        whois_query(fallback, tld, timeout=timeout)
        return fallback
    except OSError as exc:
        errors.append(f"{fallback}: {exc}")
    raise LookupError(f"no WHOIS server for .{tld} ({'; '.join(errors)[:160]})")


def whois_lookup_domain(domain: str, *, timeout: float = DEFAULT_TIMEOUT) -> date | None:
    """Look up a domain's creation date using registry/registrar WHOIS."""
    normalized = registrable_domain(domain)
    if not normalized or "." not in normalized:
        return None
    tld = normalized.rsplit(".", 1)[-1]
    server = _tld_server(tld, timeout)
    try:
        response = whois_query(server, normalized, timeout=timeout)
    except OSError:
        fallback = f"whois.nic.{tld}"
        if fallback == server:
            raise
        response = whois_query(fallback, normalized, timeout=timeout)
    created = parse_creation_date(response)
    if created is not None:
        return created

    # Thin WHOIS registries may not include creation dates; try the registrar
    # server advertised by the registry response.
    registrar_server = parse_whois_refer(response)
    if registrar_server and registrar_server != server.lower():
        registrar_response = whois_query(registrar_server, normalized, timeout=timeout)
        created = parse_creation_date(registrar_response)
        if created is not None:
            return created
    return None


def rdap_lookup_domain(domain: str, *, timeout: float = DEFAULT_RDAP_TIMEOUT) -> date | None:
    """Fallback lookup using an RDAP bootstrap redirector."""
    normalized = registrable_domain(domain)
    if not normalized or "." not in normalized:
        return None
    import requests

    response = requests.get(
        RDAP_BASE_URL + normalized,
        timeout=timeout,
        headers={"Accept": "application/rdap+json, application/json"},
    )
    response.raise_for_status()
    payload = response.json()
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return None
    for event in events:
        if not isinstance(event, dict):
            continue
        action = str(event.get("eventAction") or "").strip().lower()
        if action != "registration":
            # Some RDAP servers use "registrationdate" or "created".
            if action not in {"registrationdate", "created", "registered"}:
                continue
        parsed = _parse_date_value(str(event.get("eventDate") or ""))
        if parsed is not None:
            return parsed
    return None


def lookup_domain(domain: str, *, timeout: float = DEFAULT_TIMEOUT,
                  rdap_timeout: float = DEFAULT_RDAP_TIMEOUT,
                  use_rdap: bool = True) -> DomainLookup:
    """Resolve a domain's creation date with WHOIS then optional RDAP."""
    normalized = registrable_domain(domain)
    checked_at = _utc_now_iso()
    if not normalized:
        return DomainLookup("", "error", error="invalid domain", checked_at=checked_at)
    if is_shared_hosting(normalized):
        return DomainLookup(
            normalized,
            "skipped",
            error="shared hosting suffix (platform registration date is not blog age)",
            checked_at=checked_at,
        )
    errors: list[str] = []
    try:
        created = whois_lookup_domain(normalized, timeout=timeout)
        if created is not None:
            return DomainLookup(
                normalized,
                "ok",
                created=created.isoformat(),
                source="whois",
                checked_at=checked_at,
            )
        errors.append("whois: no creation date")
    except (OSError, LookupError, ValueError) as exc:
        errors.append(f"whois: {exc}")

    if use_rdap:
        try:
            created = rdap_lookup_domain(normalized, timeout=rdap_timeout)
            if created is not None:
                return DomainLookup(
                    normalized,
                    "ok",
                    created=created.isoformat(),
                    source="rdap",
                    checked_at=checked_at,
                )
            errors.append("rdap: no registration event")
        except Exception as exc:  # requests/network/JSON errors
            errors.append(f"rdap: {exc}")
    return DomainLookup(
        normalized,
        "error",
        error="; ".join(errors)[:300],
        checked_at=checked_at,
    )


def load_cache(path: str | Path) -> dict:
    """Load the WHOIS cache, returning an empty cache for missing/bad files."""
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"v": CACHE_VERSION, "domains": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("domains"), dict):
        return {"v": CACHE_VERSION, "domains": {}}
    return {"v": CACHE_VERSION, "domains": payload["domains"]}


def save_cache(path: str | Path, cache: dict) -> None:
    """Atomically write the WHOIS cache JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"v": CACHE_VERSION, "domains": cache.get("domains", {})}
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, target)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _cache_entry_fresh(
    entry: dict,
    now: datetime,
    *,
    ttl_ok: timedelta | None,
    ttl_error: timedelta,
) -> bool:
    if entry.get("status") in ("ok", "skipped"):
        # Immutable facts: never re-query a successful/skipped entry.
        if ttl_ok is None:
            return True
    checked = str(entry.get("checked_at") or "").strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(checked)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ttl = ttl_ok if entry.get("status") in ("ok", "skipped") else ttl_error
    if ttl is None:
        return True
    return now - dt < ttl and now >= dt - timedelta(minutes=5)


def _lookup_from_entry(domain: str, entry: dict) -> DomainLookup:
    return DomainLookup(
        domain=str(entry.get("domain") or domain),
        status=str(entry.get("status") or "error"),
        created=entry.get("created"),
        source=entry.get("source"),
        error=str(entry.get("error") or ""),
        checked_at=str(entry.get("checked_at") or ""),
    )


def get_cached_lookup(
    domain: str,
    cache: dict,
    *,
    now: datetime | None = None,
    allow_stale: bool = False,
) -> DomainLookup | None:
    """Return a cached lookup if fresh (or any cached entry when allow_stale)."""
    normalized = registrable_domain(domain)
    entries = cache.get("domains") if isinstance(cache, dict) else None
    if not isinstance(entries, dict) or not normalized:
        return None
    entry = entries.get(normalized)
    if not isinstance(entry, dict):
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if allow_stale or _cache_entry_fresh(
        entry, current, ttl_ok=CACHE_TTL_OK, ttl_error=CACHE_TTL_ERROR
    ):
        return _lookup_from_entry(normalized, entry)
    return None


def lookup_with_cache(
    domain: str,
    cache: dict,
    *,
    now: datetime | None = None,
    offline: bool = False,
    resolver=None,
    timeout: float = DEFAULT_TIMEOUT,
    rdap_timeout: float = DEFAULT_RDAP_TIMEOUT,
    use_rdap: bool = True,
) -> tuple[DomainLookup, bool]:
    """Return ``(lookup, refreshed)`` using and updating ``cache`` in place."""
    normalized = registrable_domain(domain)
    entries = cache.setdefault("domains", {})
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cached = get_cached_lookup(normalized, cache, now=current)
    if cached is not None:
        return cached, False
    if offline:
        stale = get_cached_lookup(normalized, cache, now=current, allow_stale=True)
        if stale is not None:
            return stale, False
        return (
            DomainLookup(
                normalized,
                "error",
                error="offline and not cached",
                checked_at=current.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
            False,
        )

    if resolver is None:
        def resolver(d: str) -> DomainLookup:
            return lookup_domain(
                d,
                timeout=timeout,
                rdap_timeout=rdap_timeout,
                use_rdap=use_rdap,
            )

    result = resolver(normalized)
    if not isinstance(result, DomainLookup):
        result = DomainLookup(**result)
    entries[normalized] = result.to_dict()
    return result, True


def age_days(created: str | None, *, now: datetime | None = None) -> int | None:
    """Return whole days since ``created`` (YYYY-MM-DD), or ``None``."""
    if not created:
        return None
    try:
        created_date = date.fromisoformat(str(created)[:10])
    except ValueError:
        return None
    current = now or datetime.now(timezone.utc)
    if isinstance(current, datetime):
        current_date = current.date()
    else:
        current_date = current
    return max(0, (current_date - created_date).days)
