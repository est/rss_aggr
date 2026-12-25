import json
from datetime import datetime, timezone
from pathlib import Path

from src import md_archive
from src.feed_summary import build_feed_summary
from src.render import render_site


def _meta(**overrides):
    meta = {
        "guid": "guid-1",
        "feed_id": "alpha-id",
        "feed_url": "https://alpha.example/feed.xml",
        "site_url": "https://alpha.example",
        "link": "https://alpha.example/post-1",
        "title": "Alpha post",
        "author": "Alice",
        "published": "2026-04-01T00:00:00Z",
        "fetched_at": "2026-04-01T01:00:00Z",
    }
    meta.update(overrides)
    return meta


def _feed_meta(title, url, site, feed_id):
    return {
        "feed_id": feed_id,
        "feed_url": url,
        "site_url": site,
        "title": title,
    }


def _write_config(tmp_path: Path) -> Path:
    config = tmp_path / "feeds.toml"
    config.write_text(
        "\n".join(
            [
                "[[category]]",
                'name = "Blogs"',
                "",
                "[[category.feed]]",
                'title = "Alpha Blog"',
                'url = "https://alpha.example/feed.xml"',
                'site = "https://alpha.example"',
                "",
                "[[category.feed]]",
                'title = "Beta Skipped"',
                'url = "https://beta.example/rss"',
                'site = "https://beta.example"',
                "skip = true",
                "",
                "[[category.feed]]",
                'title = "Gamma Aggregator"',
                'url = "https://gamma.github.io/atom.xml"',
                'site = "https://gamma.github.io"',
                "",
                "[[category.feed]]",
                'title = "Delta Never"',
                'url = "https://delta.example/feed"',
                'site = "https://delta.example"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return config


def _seed(tmp_path: Path):
    alpha_meta = _feed_meta(
        "Alpha Blog",
        "https://alpha.example/feed.xml",
        "https://alpha.example",
        "alpha-id",
    )
    gamma_meta = _feed_meta(
        "Gamma Aggregator",
        "https://gamma.github.io/atom.xml",
        "https://gamma.github.io",
        "gamma-id",
    )
    long_body = "word " * 200 + "\n"
    alpha_specs = [
        ("alpha-1", "https://alpha.example/post-1", "2026-04-01T00:00:00Z", "Alice"),
        ("alpha-2", "https://alpha.example/post-2", "2026-04-15T00:00:00Z", "Bob"),
        ("alpha-3", "https://alpha.example/post-3", "2026-05-01T00:00:00Z", "Alice"),
        ("alpha-4", "https://alpha.example/post-4", "2026-05-20T00:00:00Z", "Bob"),
    ]
    alpha_records = md_archive.append_articles(
        str(tmp_path),
        [
            (
                _meta(
                    guid=guid,
                    feed_id="alpha-id",
                    feed_url=alpha_meta["feed_url"],
                    site_url=alpha_meta["site_url"],
                    link=link,
                    title=f"Alpha {guid}",
                    author=author,
                    published=published,
                ),
                long_body,
            )
            for guid, link, published, author in alpha_specs
        ],
    )
    gamma_specs = [
        ("gamma-1", "https://other.example/a", "2026-05-01T00:00:00Z"),
        ("gamma-2", "https://other.example/b", "2026-05-02T00:00:00Z"),
        ("gamma-3", "https://other.example/c", "2026-05-03T00:00:00Z"),
    ]
    gamma_records = md_archive.append_articles(
        str(tmp_path),
        [
            (
                _meta(
                    guid=guid,
                    feed_id="gamma-id",
                    feed_url=gamma_meta["feed_url"],
                    site_url=gamma_meta["site_url"],
                    link=link,
                    title=f"Gamma {guid}",
                    author="Solo",
                    published=published,
                ),
                "short note\n",
            )
            for guid, link, published in gamma_specs
        ],
    )
    feeds = tmp_path / "feeds"
    for record in alpha_records:
        md_archive.append_feed_record(str(feeds), alpha_meta, record)
    for record in gamma_records:
        md_archive.append_feed_record(str(feeds), gamma_meta, record)
    md_archive.append_feed_annotation(
        str(feeds),
        alpha_meta,
        {
            "guid": "alpha-1",
            "file": alpha_records[0]["file"],
            "offset": alpha_records[0]["offset"],
            "category": "skip",
            "classified_at": "2026-05-02T00:00:00Z",
        },
    )
    state_path = tmp_path / "feed_state.json"
    state_path.write_text(
        json.dumps(
            {
                "v": 1,
                "feeds": {
                    "https://alpha.example/feed.xml": {
                        "last_ok": "2026-05-31T00:00:00Z",
                        "last_attempt": "2026-05-31T00:00:00Z",
                        "consecutive_failures": 0,
                        "is_aggregator": False,
                    },
                    "https://beta.example/rss": {
                        "disabled": True,
                        "disabled_reason": "permanent error failed 3x consecutively",
                        "error_kind": "permanent",
                        "consecutive_failures": 3,
                    },
                    "https://gamma.github.io/atom.xml": {
                        "disabled": True,
                        "disabled_reason": "rss does not provide full text",
                        "error_kind": "no_full_text",
                        "is_aggregator": True,
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cache_path = tmp_path / ".whois-cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "v": 1,
                "domains": {
                    "alpha.example": {
                        "domain": "alpha.example",
                        "status": "ok",
                        "created": "2010-01-01",
                        "source": "whois",
                        "error": "",
                        "checked_at": "2026-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return alpha_meta, gamma_meta, state_path, cache_path


def test_build_feed_summary_derives_all_metrics(tmp_path):
    config = _write_config(tmp_path)
    alpha_meta, gamma_meta, state_path, cache_path = _seed(tmp_path)
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    alpha_id = md_archive.feed_id(
        alpha_meta["feed_url"], alpha_meta["site_url"], "Alpha Blog"
    )
    gamma_id = md_archive.feed_id(
        gamma_meta["feed_url"], gamma_meta["site_url"], "Gamma Aggregator"
    )
    data = build_feed_summary(
        config,
        tmp_path / "feeds",
        archive_dir=tmp_path / "archive",
        feed_state=state_path,
        whois_cache=cache_path,
        output_ids={alpha_id: "alpha-out", gamma_id: "gamma-out"},
        now=now,
    )
    rows = {row["title"]: row for row in data["feeds"]}
    totals = data["totals"]
    assert totals["configured_feeds"] == 4
    assert totals["manual_skip"] == 1
    assert totals["auto_disabled"] == 2
    assert totals["disabled_only"] == 1
    assert totals["never_fetched"] == 1
    assert totals["failing"] == 0
    assert totals["active"] == 1
    assert totals["feeds_with_articles"] == 2
    assert totals["archived_articles"] == 7
    assert totals["hidden_articles"] == 1
    assert totals["visible_articles"] == 6
    assert totals["unique_articles"] == 7
    assert totals["aggregator_feeds"] == 1
    assert totals["multi_author_feeds"] == 1
    assert totals["domain_age_known_feeds"] == 1
    assert totals["domain_age_shared_feeds"] == 1
    assert totals["domain_age_unknown_feeds"] == 2
    assert totals["birthday_known_feeds"] == 0
    assert totals["birthday_high_confidence_feeds"] == 0

    alpha = rows["Alpha Blog"]
    assert alpha["articles"] == 4
    assert alpha["hidden_articles"] == 1
    assert alpha["visible_articles"] == 3
    assert alpha["earliest_published"] == "2026-04-01T00:00:00Z"
    assert alpha["latest_published"] == "2026-05-20T00:00:00Z"
    assert alpha["posts_per_month"] == 2.0
    assert alpha["full_text"] == "full"
    assert alpha["author_count"] == 2
    assert alpha["multi_author"] is True
    assert alpha["is_aggregator"] is False
    assert alpha["cross_domain"] is False
    assert alpha["external_link_ratio"] == 0.0
    assert alpha["sample_article_link"] == "https://alpha.example/post-4"
    assert alpha["article_link_prefix"] == "https://alpha.example/post-"
    assert alpha["domain_age_status"] == "known"
    assert alpha["domain_age_years"] and alpha["domain_age_years"] > 10
    assert alpha["favicon_url"].startswith("https://www.google.com/s2/favicons?domain=alpha.example")
    assert alpha["per_feed_href"].startswith("feeds/")
    assert alpha["blog_birthday"] is None
    assert alpha["blog_birthday_years"] is None

    beta = rows["Beta Skipped"]
    assert beta["status"] == "manual_skip"
    assert beta["disabled"] is True
    assert beta["articles"] == 0
    assert beta["full_text"] == "unknown"
    assert beta["author_count"] == 0
    assert beta["domain_age_status"] == "unknown"

    gamma = rows["Gamma Aggregator"]
    assert gamma["status"] == "disabled"
    assert gamma["disabled_reason"] == "rss does not provide full text"
    assert gamma["full_text"] == "excerpt"
    assert gamma["is_aggregator"] is True
    assert gamma["cross_domain"] is True
    assert gamma["external_link_ratio"] == 1.0
    assert gamma["article_link_prefix"] == "https://other.example/"
    assert gamma["author_count"] == 1
    assert gamma["multi_author"] is False
    assert gamma["domain_age_status"] == "shared"
    assert gamma["shared_hosting"] is True

    delta = rows["Delta Never"]
    assert delta["status"] == "never_fetched"
    assert delta["has_state"] is False
    assert delta["articles"] == 0


def test_build_feed_summary_matches_birthdays_and_degrades_on_bad_file(tmp_path):
    config = _write_config(tmp_path)
    alpha_meta, gamma_meta, state_path, cache_path = _seed(tmp_path)
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    birthdays = tmp_path / "blog_birthdays.json"
    birthdays.write_text(
        json.dumps(
            {
                "v": 1,
                "generated_at": "2026-05-01T00:00:00Z",
                "sites": 10,
                "found": 2,
                "results": [
                    {
                        "site": "https://www.alpha.example",
                        "host": "www.ALPHA.example.",
                        "birthday": "2020-06-15",
                        "confidence": "high",
                        "method": "wp_rest",
                        "evidence_url": "https://alpha.example/wp-json/wp/v2/posts?per_page=1",
                        "evidence_detail": "oldest post",
                        "checked_at": "2026-05-01T00:00:00Z",
                    },
                    {
                        "site": "https://gamma.github.io",
                        "host": "www.gamma.github.io",
                        "birthday": "2025-05-01",
                        "confidence": "low",
                        "method": "sitemap_lastmod",
                        "evidence_url": "",
                        "evidence_detail": "varied lastmod",
                        "checked_at": "2026-05-01T00:00:00Z",
                    },
                    {"site": "https://bad.example", "host": "bad.example", "birthday": ""},
                ],
            }
        ),
        encoding="utf-8",
    )
    data = build_feed_summary(
        config,
        tmp_path / "feeds",
        archive_dir=tmp_path / "archive",
        feed_state=state_path,
        whois_cache=cache_path,
        birthdays=birthdays,
        now=now,
    )
    rows = {row["title"]: row for row in data["feeds"]}
    totals = data["totals"]
    assert totals["birthday_known_feeds"] == 2
    assert totals["birthday_high_confidence_feeds"] == 1
    assert totals["birthday_medium_confidence_feeds"] == 0
    assert totals["birthday_low_confidence_feeds"] == 1

    alpha = rows["Alpha Blog"]
    assert alpha["blog_birthday"] == "2020-06-15"
    assert alpha["blog_birthday_confidence"] == "high"
    assert alpha["blog_birthday_method"] == "wp_rest"
    assert alpha["blog_birthday_years"] == 6.0
    assert alpha["blog_birthday_evidence_url"].startswith("https://alpha.example/wp-json/")
    assert alpha["blog_birthday_evidence_detail"] == "oldest post"
    assert alpha["blog_birthday_checked_at"] == "2026-05-01T00:00:00Z"

    gamma = rows["Gamma Aggregator"]
    assert gamma["blog_birthday"] == "2025-05-01"
    assert gamma["blog_birthday_years"] == 1.1
    assert gamma["blog_birthday_confidence"] == "low"
    assert rows["Beta Skipped"]["blog_birthday"] is None
    assert rows["Delta Never"]["blog_birthday"] is None

    birthdays.write_text("{broken", encoding="utf-8")
    degraded = build_feed_summary(
        config,
        tmp_path / "feeds",
        archive_dir=tmp_path / "archive",
        feed_state=state_path,
        whois_cache=cache_path,
        birthdays=birthdays,
        now=now,
    )
    assert degraded["totals"]["birthday_known_feeds"] == 0
    assert all(row["blog_birthday"] is None for row in degraded["feeds"])


def test_multi_blog_domain_hides_whois_age_without_deleting_cache(tmp_path):
    config = tmp_path / "feeds.toml"
    config.write_text(
        "\n".join(
            [
                "[[category]]",
                'name = "Blogs"',
                "",
                "[[category.feed]]",
                'title = "EU One"',
                'url = "https://one.eu.org/feed.xml"',
                'site = "https://one.eu.org"',
                "",
                "[[category.feed]]",
                'title = "EU Two"',
                'url = "https://two.eu.org/atom.xml"',
                'site = "https://two.eu.org"',
                "",
                "[[category.feed]]",
                'title = "Single Main"',
                'url = "https://single.example/feed.xml"',
                'site = "https://single.example"',
                "",
                "[[category.feed]]",
                'title = "Single WWW"',
                'url = "https://www.single.example/atom.xml"',
                'site = "https://www.single.example"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    cache_path = tmp_path / ".whois-cache.json"
    cache_text = json.dumps(
        {
            "v": 1,
            "domains": {
                "eu.org": {
                    "domain": "eu.org",
                    "status": "ok",
                    "created": "1995-01-01",
                    "source": "whois",
                    "error": "",
                    "checked_at": "2026-01-01T00:00:00Z",
                },
                "single.example": {
                    "domain": "single.example",
                    "status": "ok",
                    "created": "2010-01-01",
                    "source": "whois",
                    "error": "",
                    "checked_at": "2026-01-01T00:00:00Z",
                },
            },
        }
    )
    cache_path.write_text(cache_text, encoding="utf-8")
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    data = build_feed_summary(
        config,
        tmp_path / "feeds",
        archive_dir=tmp_path / "archive",
        feed_state=None,
        whois_cache=cache_path,
        birthdays=None,
        now=now,
    )
    rows = {row["title"]: row for row in data["feeds"]}
    totals = data["totals"]
    assert totals["feed_rows"] == 4
    assert totals["domain_age_multi_blog_feeds"] == 2
    assert totals["domain_age_known_feeds"] == 2
    assert totals["domain_age_unknown_feeds"] == 0

    for title in ("EU One", "EU Two"):
        row = rows[title]
        assert row["site_domain"] == "eu.org"
        assert row["domain_age_status"] == "multi_blog"
        assert row["domain_age_years"] is None
        assert row["domain_age_days"] is None
        assert row["domain_created"] is None
        assert row["domain_age_source"] is None
        assert row["multi_blog_domain"] is True
        assert row["shared_hosting"] is False

    for title in ("Single Main", "Single WWW"):
        row = rows[title]
        assert row["domain_age_status"] == "known"
        assert row["domain_age_years"] and row["domain_age_years"] > 10
        assert row["multi_blog_domain"] is False

    assert cache_path.read_text(encoding="utf-8") == cache_text


def test_render_site_writes_summary_page_and_index_link(tmp_path):
    config = _write_config(tmp_path)
    _alpha_meta, _gamma_meta, state_path, cache_path = _seed(tmp_path)
    birthdays = tmp_path / "blog_birthdays.json"
    birthdays.write_text(
        json.dumps(
            {
                "v": 1,
                "results": [
                    {
                        "host": "alpha.example",
                        "birthday": "2020-06-15",
                        "confidence": "high",
                        "method": "wp_rest",
                        "evidence_url": "https://alpha.example/post-1",
                        "evidence_detail": "oldest post",
                        "checked_at": "2026-05-01T00:00:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    site = tmp_path / "_site"
    summary = render_site(
        site,
        tmp_path / "archive",
        tmp_path / "feeds",
        feed_config=config,
        feed_state=state_path,
        whois_cache=cache_path,
        birthdays=birthdays,
    )
    assert summary["feeds"] == 2
    page = site / "feeds-summary.html"
    data_path = site / "feed-summary.json"
    script = site / "assets" / "feed-summary.js"
    assert page.is_file()
    assert data_path.is_file()
    assert script.is_file()

    index = (site / "index.html").read_text(encoding="utf-8")
    assert 'href="feeds-summary.html"' in index
    page_html = page.read_text(encoding="utf-8")
    assert 'src="assets/feed-summary.js"' in page_html
    assert 'id="search"' in page_html
    assert 'id="feed-table"' in page_html
    assert "Google S2" in page_html
    assert "Blog birthday" in page_html
    assert "blog_birthday" in page_html

    data = json.loads(data_path.read_text(encoding="utf-8"))
    assert len(data["feeds"]) == 4
    assert data["totals"]["configured_feeds"] == 4
    assert data["totals"]["birthday_known_feeds"] == 1
    alpha_row = next(row for row in data["feeds"] if row["title"] == "Alpha Blog")
    assert alpha_row["blog_birthday"] == "2020-06-15"
    script_text = script.read_text(encoding="utf-8")
    assert script_text.startswith("(() => {")
    assert "feed-summary.json" in script_text
    assert "sortDir" in script_text
    assert "safeUrl" in script_text
    assert "articleLinkLabel" in script_text
    assert "birthdayCell" in script_text
    assert "birthday_known" in script_text
    assert "multi_blog" in script_text
    assert "Domain age:" in script_text
    assert "WHOIS age hidden" in script_text
    assert "platform age ignored" not in script_text
    assert 'el("div", null, link)' not in script_text
    assert 'el("div", null, site)' not in script_text


def test_render_site_summary_degrades_with_missing_inputs(tmp_path):
    site = tmp_path / "_site"
    summary = render_site(site, tmp_path / "missing-archive", tmp_path / "missing-feeds")
    assert summary == {"days": 0, "articles": 0, "feeds": 0}
    data = json.loads((site / "feed-summary.json").read_text(encoding="utf-8"))
    assert data["feeds"] == []
    assert data["totals"]["archived_articles"] == 0
