import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from src import md_archive
from src.domain_age import DomainLookup
from src.domain_audit import (
    audit_domains,
    collect_domain_stats,
    seed_feed_site_domains,
    spearman,
)


def _meta(**overrides):
    meta = {
        "guid": "guid-1",
        "feed_id": "feed-1",
        "feed_url": "https://example.com/feed.xml",
        "site_url": "https://example.com",
        "link": "https://example.com/a",
        "title": "A",
        "author": "Author",
        "published": "2026-05-01T23:30:00Z",
        "fetched_at": "2026-05-02T00:00:00Z",
    }
    meta.update(overrides)
    return meta


def _feed_meta():
    return {
        "feed_id": "feed-1",
        "feed_url": "https://example.com/feed.xml",
        "site_url": "https://example.com",
        "title": "Example",
    }


class DomainAuditTests(unittest.TestCase):
    def _seed(self, tmp):
        records = md_archive.append_articles(
            tmp,
            [
                (
                    _meta(guid="g-old-1", link="https://example.com/post"),
                    "A substantive old-domain article. " * 30 + "\n",
                ),
                (
                    _meta(guid="g-old-2", link="https://example.com/bad"),
                    "[keep reading](https://example.com/a)\n",
                ),
                (
                    _meta(
                        guid="g-new-1",
                        link="https://example.net/post",
                        published="2026-12-20T00:00:00Z",
                    ),
                    "A substantive new-domain article. " * 30 + "\n",
                ),
                (
                    _meta(
                        guid="g-gh",
                        link="https://someone.github.io/post",
                        published="2026-12-20T00:00:00Z",
                    ),
                    "A substantive shared-hosting article. " * 30 + "\n",
                ),
            ],
        )
        md_archive.append_feed_records(Path(tmp) / "feeds", _feed_meta(), records)

    def test_collect_and_audit_join_whois_age_with_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._seed(tmp)
            cache_path = Path(tmp) / "cache.json"
            created = {
                "example.com": "2000-01-01",
                "example.net": "2026-01-01",
                "github.io": "2008-01-01",
            }

            def resolver(domain):
                return DomainLookup(
                    domain,
                    "ok",
                    created[domain],
                    "whois",
                    "",
                    "2026-12-22T00:00:00Z",
                )

            now = datetime(2026, 12, 22, tzinfo=timezone.utc)
            report = audit_domains(
                Path(tmp) / "archive",
                Path(tmp) / "feeds",
                cache_path=cache_path,
                now=now,
                workers=2,
                resolver=resolver,
            )
            self.assertEqual(report["scanned_articles"], 4)
            self.assertEqual(report["domains_checked"], 3)
            by_domain = {item["domain"]: item for item in report["domains"]}
            self.assertEqual(by_domain["example.com"]["articles"], 2)
            self.assertEqual(by_domain["example.com"]["flagged"], 1)
            self.assertEqual(by_domain["example.com"]["created"], "2000-01-01")
            self.assertTrue(by_domain["github.io"]["shared_hosting"])
            self.assertIsNone(by_domain["github.io"]["age_days"])
            self.assertEqual(by_domain["github.io"]["status"], "ok")
            # Shared hosting is excluded from correlation pairs.
            self.assertEqual(report["correlation"]["n"], 2)
            self.assertTrue(cache_path.is_file())
            # new.example.net has 1 article only, so it is not a >=3 review candidate.
            self.assertEqual(report["review_candidates"], [])

            # Cached results mean no extra resolver calls on the next run.
            calls = []
            report2 = audit_domains(
                Path(tmp) / "archive",
                Path(tmp) / "feeds",
                cache_path=cache_path,
                now=now,
                workers=2,
                resolver=lambda d: calls.append(d),
            )
            self.assertEqual(calls, [])
            self.assertEqual(report2["lookups_refreshed"], 0)

    def test_since_until_filters_articles(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._seed(tmp)
            stats = collect_domain_stats(
                Path(tmp) / "archive",
                Path(tmp) / "feeds",
                since=datetime(2026, 12, 1).date(),
                until=datetime(2026, 12, 21).date(),
            )
            self.assertEqual(stats["scanned"], 2)
            self.assertEqual(set(stats["domains"]), {"example.net", "github.io"})

    def test_offline_uses_cached_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._seed(tmp)
            cache_path = Path(tmp) / "cache.json"
            cache_path.write_text(
                '{"v":1,"domains":{"example.com":{"domain":"example.com",'
                '"status":"ok","created":"2001-01-01","source":"whois",'
                '"checked_at":"2026-12-01T00:00:00Z"}}}',
                encoding="utf-8",
            )
            report = audit_domains(
                Path(tmp) / "archive",
                Path(tmp) / "feeds",
                cache_path=cache_path,
                offline=True,
                now=datetime(2026, 12, 22, tzinfo=timezone.utc),
            )
            by_domain = {item["domain"]: item for item in report["domains"]}
            self.assertEqual(by_domain["example.com"]["created"], "2001-01-01")
            self.assertIn("offline", by_domain["example.net"]["error"])

    def test_seed_feed_site_domains_is_incremental_and_caches_shared(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "feeds.toml"
            config.write_text(
                "\n".join(
                    [
                        "[[category]]",
                        'name = "Blogs"',
                        "",
                        "[[category.feed]]",
                        'title = "Alpha"',
                        'url = "https://alpha.example/feed.xml"',
                        'site = "https://alpha.example"',
                        "",
                        "[[category.feed]]",
                        'title = "Beta Shared"',
                        'url = "https://beta.github.io/feed.xml"',
                        'site = "https://beta.github.io"',
                        "",
                        "[[category.feed]]",
                        'title = "Gamma"',
                        'url = "https://gamma.example/feed.xml"',
                        'site = "https://gamma.example"',
                        "",
                        "[[category.feed]]",
                        'title = "Delta"',
                        'url = "https://delta.example/feed.xml"',
                        'site = "https://delta.example"',
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            cache_path = Path(tmp) / ".whois-cache.json"
            now = datetime(2026, 12, 22, tzinfo=timezone.utc)
            calls = []

            def resolver(domain):
                calls.append(domain)
                return DomainLookup(
                    domain,
                    "ok",
                    created="2010-01-01",
                    source="whois",
                    checked_at="2026-12-22T00:00:00Z",
                )

            first = seed_feed_site_domains(
                config, cache_path, limit=2, resolver=resolver, now=now
            )
            self.assertEqual(first["feed_domains"], 4)
            self.assertEqual(first["attempted"], 2)
            self.assertEqual(first["resolved"], 2)
            self.assertEqual(first["cached_shared"], 1)
            self.assertEqual(first["missing"], 1)
            self.assertEqual(calls, ["alpha.example", "delta.example"])
            self.assertTrue(cache_path.is_file())

            second = seed_feed_site_domains(
                config, cache_path, limit=2, resolver=resolver, now=now
            )
            self.assertEqual(calls, ["alpha.example", "delta.example", "gamma.example"])
            self.assertEqual(second["attempted"], 1)
            self.assertEqual(second["cached_ok"], 3)
            self.assertEqual(second["cached_shared"], 1)
            self.assertEqual(second["missing"], 0)

            third = seed_feed_site_domains(
                config, cache_path, limit=2, offline=True, now=now
            )
            self.assertEqual(third["attempted"], 0)
            self.assertEqual(third["missing"], 0)

    def test_spearman(self):
        self.assertAlmostEqual(spearman([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertAlmostEqual(spearman([1, 2, 3, 4], [40, 30, 20, 10]), -1.0)
        self.assertIsNone(spearman([1, 2], [1, 2]))
        self.assertIsNone(spearman([1, 1, 1], [1, 2, 3]))


if __name__ == "__main__":
    unittest.main()
