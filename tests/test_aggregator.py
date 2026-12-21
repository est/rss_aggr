from src.aggregator import _extract_domain, is_aggregator


def _entries(domains: list[str], authors: list[str] | None = None) -> list[dict]:
    authors = authors or [""] * len(domains)
    return [
        {"link": f"https://{domain}/post", "author": author}
        for domain, author in zip(domains, authors)
    ]


def test_many_domains_without_authors_is_aggregator():
    entries = _entries([f"site{i}.example" for i in range(6)])
    assert is_aggregator(entries)


def test_many_authors_on_one_domain_is_not_aggregator():
    entries = _entries(
        ["blog.example"] * 6,
        [f"author{i}" for i in range(6)],
    )
    assert not is_aggregator(entries)


def test_many_domains_and_many_authors_is_aggregator():
    entries = _entries(
        [f"site{i}.example" for i in range(6)],
        [f"author{i}" for i in range(6)],
    )
    assert is_aggregator(entries)


def test_small_feed_is_not_aggregator():
    assert not is_aggregator(_entries([f"site{i}.example" for i in range(3)]))


def test_many_domains_with_single_author_still_is_aggregator():
    entries = _entries(
        [f"site{i}.example" for i in range(5)],
        ["", "", "", "", "Alice"],
    )
    assert is_aggregator(entries)


def test_author_ratio_uses_only_entries_with_authors():
    entries = _entries(
        [f"site{i}.example" for i in range(6)],
        ["Alice", "Bob", "", "", "", ""],
    )
    assert is_aggregator(entries)

    # Four authored entries but only two distinct authors on distinct domains:
    # author diversity among authored entries is 0.5, below threshold.
    entries = _entries(
        [f"site{i}.example" for i in range(6)],
        ["Alice", "Alice", "Bob", "Bob", "", ""],
    )
    assert not is_aggregator(entries)


def test_extract_domain_handles_none_and_non_strings():
    assert _extract_domain(None) == ""
    assert _extract_domain(123) == ""
    assert _extract_domain("") == ""
    assert _extract_domain("https://www.Example.com/post") == "example.com"


def test_aggregator_ignores_non_string_links_and_authors():
    entries = [
        {"link": None, "author": None},
        {"link": 123, "author": 456},
        {"link": "https://site1.example/post", "author": ""},
        {"link": "https://site2.example/post"},
        {"link": "https://site3.example/post"},
        {"link": "https://site4.example/post"},
        {"link": "https://site5.example/post"},
    ]
    assert is_aggregator(entries)
