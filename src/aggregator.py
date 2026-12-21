"""Detect aggregator feeds by link domain and author diversity."""
from urllib.parse import urlparse


def _extract_domain(url: str) -> str:
    if not isinstance(url, str):
        return ""
    try:
        host = urlparse(url.strip()).hostname or ""
        if host.startswith("www."):
            host = host[4:]
        return host
    except (ValueError, TypeError):
        return ""


def is_aggregator(entries: list[dict], threshold: float = 0.7, min_articles: int = 5) -> bool:
    """Check if a feed is an aggregator.

    Domain diversity is the primary signal. Author diversity only confirms it
    when the feed actually exposes authors; a multi-author blog on one domain
    must not be classified as an aggregator just because it has many authors.
    """
    if len(entries) < min_articles:
        return False

    domains = set()
    authors = set()
    authored_entries = 0

    for entry in entries:
        domain = _extract_domain(entry.get("link", ""))
        if domain:
            domains.add(domain)

        raw_author = entry.get("author")
        author = raw_author.strip() if isinstance(raw_author, str) else ""
        if author:
            authors.add(author.lower())
            authored_entries += 1

    domain_ratio = len(domains) / len(entries)
    if domain_ratio < threshold:
        return False
    if not authors:
        return True
    # Author diversity is measured only over entries that actually expose an
    # author; entries with no author must not dilute a sparse author set.
    author_ratio = len(authors) / authored_entries
    return author_ratio >= threshold
