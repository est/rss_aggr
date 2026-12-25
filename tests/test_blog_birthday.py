import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from src.blog_birthday import (
    compact_report,
    discover_homepage,
    extract_archive_dates,
    extract_post_date,
    find_next_page,
    load_feed_sites,
    parse_date_token,
    parse_sitemap,
    resolve_birthday,
    summarize_sitemap_urls,
    url_date,
)


class DateParsingTests(unittest.TestCase):
    def test_parse_date_token_formats(self):
        self.assertEqual(parse_date_token("2020-06-22T09:10:06.000Z"), "2020-06-22")
        self.assertEqual(parse_date_token("2020/6/2"), "2020-06-02")
        self.assertEqual(parse_date_token("2020年6月22日"), "2020-06-22")
        self.assertEqual(parse_date_token("no date here"), None)
        self.assertEqual(parse_date_token("2020-02-30"), None)
        self.assertEqual(parse_date_token("2099-01-01"), None)

    def test_url_date_patterns(self):
        self.assertEqual(url_date("https://e.com/2020/06/22/hello/"), "2020-06-22")
        self.assertEqual(url_date("https://e.com/posts/2020-06-22-hello/"), "2020-06-22")
        self.assertEqual(url_date("https://e.com/posts/2019/2019-12-28_x/"), "2019-12-28")
        self.assertEqual(url_date("https://e.com/20200622/hello/"), "2020-06-22")
        self.assertIsNone(url_date("https://e.com/archives/2018-01/"))
        self.assertIsNone(url_date("https://e.com/p/hello/"))


class SitemapParsingTests(unittest.TestCase):
    def test_parse_sitemap_index_resolves_relative_locs(self):
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<sitemap><loc>/post-sitemap.xml</loc></sitemap>"
            "</sitemapindex>"
        )
        kind, items = parse_sitemap(text, "https://e.com/sitemap.xml")
        self.assertEqual(kind, "index")
        self.assertEqual(items, ["https://e.com/post-sitemap.xml"])

    def test_parse_sitemap_urlset(self):
        text = (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://e.com/2020/06/22/a/</loc>"
            "<lastmod>2020-06-22T00:00:00Z</lastmod></url>"
            "<url><loc>https://e.com/about/</loc></url>"
            "</urlset>"
        )
        kind, items = parse_sitemap(text, "https://e.com/sitemap.xml")
        self.assertEqual(kind, "urlset")
        self.assertEqual(
            items,
            [
                ("https://e.com/2020/06/22/a/", "2020-06-22T00:00:00Z"),
                ("https://e.com/about/", ""),
            ],
        )

    def test_summarize_rejects_uniform_build_lastmod(self):
        items = [
            (f"https://e.com/posts/post-{i}/", "2026-08-06T17:20:52+08:00")
            for i in range(5)
        ]
        summary = summarize_sitemap_urls(items, "e.com")
        self.assertIn("uniform", summary["lastmod_rejected"])
        self.assertIsNone(summary["oldest_lastmod"])
        self.assertEqual(summary["post_urls"], 5)

    def test_summarize_keeps_varied_lastmod_and_filters_non_posts(self):
        items = [
            ("https://e.com/", "2010-01-01"),
            ("https://e.com/category/tech/", "2010-01-02"),
            ("https://e.com/about/", "2010-01-03"),
            ("https://e.com/archives/", "2010-01-04"),
            ("https://e.com/archives/2018-01/", "2010-01-05"),
            ("https://e.com/msg.html", "2010-01-06"),
            ("https://e.com/archives/811", "2021-01-01T07:24:35+00:00"),
            ("https://e.com/p/hello/", "2022-05-06T00:00:00Z"),
            ("https://e.com/2021/03/04/slug/", "2022-01-01"),
        ]
        summary = summarize_sitemap_urls(items, "e.com")
        self.assertEqual(summary["lastmod_rejected"], "")
        self.assertEqual(summary["oldest_lastmod"]["url"], "https://e.com/archives/811")
        self.assertEqual(summary["oldest_lastmod"]["date"], "2021-01-01")
        self.assertEqual(
            summary["oldest_dated_url"],
            {"date": "2021-03-04", "url": "https://e.com/2021/03/04/slug/", "count": 1},
        )
        self.assertEqual(summary["post_urls"], 3)

    def test_summarize_dated_translation_variants(self):
        items = [
            ("https://e.com/posts/2019/2019-12-28_x/", ""),
            ("https://e.com/2020/01/02/y/", ""),
            ("https://e.com/about/", ""),
        ]
        summary = summarize_sitemap_urls(items, "e.com")
        self.assertEqual(summary["oldest_dated_url"]["date"], "2019-12-28")


class HtmlParsingTests(unittest.TestCase):
    def test_extract_post_date_prefers_metadata_and_single_time(self):
        meta_html = (
            '<meta content="2020-06-22T09:10:06Z" property="article:published_time">'
            '<time datetime="2021-01-01">updated</time>'
        )
        self.assertEqual(extract_post_date(meta_html), "2020-06-22")
        jsonld = '<script type="application/ld+json">{"datePublished":"2020-05-01T00:00:00Z"}</script>'
        self.assertEqual(extract_post_date(jsonld), "2020-05-01")
        single_time = '<div><time datetime="2019-02-03T12:00:00Z">date</time></div>'
        self.assertEqual(extract_post_date(single_time), "2019-02-03")
        listing_times = (
            '<time datetime="2026-11-12"></time>'
            '<time datetime="2026-02-24"></time>'
        )
        self.assertIsNone(extract_post_date(listing_times))

    def test_extract_archive_dates(self):
        html = (
            '<time datetime="2024-08-15T10:00:00Z">Aug 15</time>'
            '<script>{"publishDay":"2022-12-29","publishDate":1690675200000}</script>'
            "<p>2020年6月22日</p>"
        )
        dates = extract_archive_dates(html)
        self.assertIn("2024-08-15", dates)
        self.assertIn("2022-12-29", dates)
        self.assertIn("2020-06-22", dates)

    def test_discover_homepage(self):
        html = (
            '<meta name="generator" content="WordPress 6.4">'
            '<link rel="https://api.w.org/" href="/wp-json/">'
            '<a href="/archives/">归档</a>'
            '<a href="https://other.example/archive/">archive</a>'
        )
        found = discover_homepage(html, "https://e.com/")
        self.assertEqual(found["api_roots"], ["https://e.com/wp-json/"])
        self.assertEqual(found["generators"], ["WordPress 6.4"])
        self.assertEqual(found["archive_urls"], ["https://e.com/archives/"])

    def test_find_next_page(self):
        rel = '<link rel="next" href="/archives/page/2/">'
        self.assertEqual(
            find_next_page(rel, "https://e.com/archives/"),
            "https://e.com/archives/page/2/",
        )
        anchor = '<a href="/archives/page/2/">下一页</a>'
        self.assertEqual(
            find_next_page(anchor, "https://e.com/archives/"),
            "https://e.com/archives/page/2/",
        )
        numbered = '<a href="/archives/page/3/">3</a>'
        self.assertEqual(
            find_next_page(numbered, "https://e.com/archives/page/2/"),
            "https://e.com/archives/page/3/",
        )
        self.assertIsNone(find_next_page('<a href="/page/1/">首页</a>', "https://e.com/"))


class ResolveBirthdayTests(unittest.TestCase):
    def _resolve(self, site, responses, *, feed_url=""):
        def fake_request(_session, url, _timeout, _max_bytes):
            if url in responses:
                value = responses[url]
                if isinstance(value, tuple):
                    text, final, error = value
                    return text, final, error
                return value, url, ""
            return None, url, "HTTP 404"

        with patch("src.blog_birthday._request_text", side_effect=fake_request):
            return resolve_birthday(
                site,
                feed_url=feed_url,
                timeout=1,
                now=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )

    def test_wordpress_rest_high_confidence(self):
        queries = []

        def fake_request(_session, url, _timeout, _max_bytes):
            if url == "https://e.com/":
                return (
                    '<link rel="https://api.w.org/" href="https://e.com/wp-json/">',
                    url,
                    "",
                )
            if url.startswith("https://e.com/wp-json/wp/v2/posts?"):
                queries.append(url)
                payload = [
                    {
                        "date": "2010-01-02T03:04:05",
                        "link": "https://e.com/archives/first.html",
                        "title": {"rendered": "First"},
                    }
                ]
                return json.dumps(payload), url, ""
            return None, url, "HTTP 404"

        with patch("src.blog_birthday._request_text", side_effect=fake_request):
            result = resolve_birthday("https://e.com", timeout=1)
        self.assertEqual(result.status, "found")
        self.assertEqual(result.birthday, "2010-01-02")
        self.assertEqual(result.confidence, "high")
        self.assertEqual(result.method, "wp_rest")
        self.assertTrue(any("orderby=date" in url and "order=asc" in url for url in queries))
        self.assertTrue(any("per_page=1" in url for url in queries))

    def test_blogger_feed_reverse_returns_earliest(self):
        def fake_request(_session, url, _timeout, _max_bytes):
            if url == "https://foo.blogspot.com/":
                return "<html><body>blog</body></html>", url, ""
            if "feeds/posts/default" in url:
                self.assertIn("reverse=true", url)
                payload = {
                    "feed": {
                        "entry": [
                            {
                                "published": {"$t": "2015-07-05T14:22:00.000+08:00"},
                                "link": [{"href": "https://foo.blogspot.com/2015/07/first.html"}],
                            }
                        ]
                    }
                }
                return json.dumps(payload), url, ""
            return None, url, "HTTP 404"

        with patch("src.blog_birthday._request_text", side_effect=fake_request):
            result = resolve_birthday("https://foo.blogspot.com", timeout=1)
        self.assertEqual(result.status, "found")
        self.assertEqual(result.birthday, "2015-07-05")
        self.assertEqual(result.method, "blogger_feed")
        self.assertEqual(result.confidence, "high")

    def test_sitemap_dated_url_and_uniform_lastmod_is_ignored(self):
        sitemap = (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://e.com/2020/06/22/hello/</loc>"
            "<lastmod>2026-08-06T17:20:52+08:00</lastmod></url>"
            "<url><loc>https://e.com/posts/second/</loc>"
            "<lastmod>2026-08-06T17:20:52+08:00</lastmod></url>"
            "<url><loc>https://e.com/posts/third/</loc>"
            "<lastmod>2026-08-06T17:20:52+08:00</lastmod></url>"
            "</urlset>"
        )
        result = self._resolve(
            "https://e.com",
            {
                "https://e.com/": "<html>no api</html>",
                "https://e.com/robots.txt": "Sitemap: https://e.com/sitemap.xml\n",
                "https://e.com/sitemap.xml": sitemap,
            },
        )
        self.assertEqual(result.status, "found")
        self.assertEqual(result.birthday, "2020-06-22")
        self.assertEqual(result.method, "dated_sitemap_url")
        self.assertEqual(result.confidence, "medium")
        self.assertEqual(len(result.evidence), 1)

    def test_sitemap_lastmod_verified_by_post_meta(self):
        sitemap = (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://e.com/archives/811</loc>"
            "<lastmod>2023-01-01T07:24:35+00:00</lastmod></url>"
            "<url><loc>https://e.com/archives/2</loc>"
            "<lastmod>2023-02-01T07:24:35+00:00</lastmod></url>"
            "</urlset>"
        )
        post = '<meta property="article:published_time" content="2022-12-31T23:00:00Z">'
        result = self._resolve(
            "https://e.com",
            {
                "https://e.com/": "<html>no api</html>",
                "https://e.com/sitemap.xml": sitemap,
                "https://e.com/archives/811": post,
            },
        )
        self.assertEqual(result.status, "found")
        self.assertEqual(result.birthday, "2022-12-31")
        self.assertEqual(result.method, "sitemap_lastmod_post_meta")
        self.assertEqual(result.confidence, "medium")

    def test_archive_listing_follows_pagination(self):
        page1 = (
            '<time datetime="2024-01-01">Jan</time>'
            '<a rel="next" href="/archives/page/2/">下一页</a>'
        )
        page2 = '<time datetime="2020-02-03">Feb</time>'
        result = self._resolve(
            "https://e.com",
            {
                "https://e.com/": '<a href="/archives/">归档</a>',
                "https://e.com/archives/": page1,
                "https://e.com/archives/page/2/": page2,
            },
        )
        self.assertEqual(result.status, "found")
        self.assertEqual(result.birthday, "2020-02-03")
        self.assertEqual(result.method, "archive_listing")
        self.assertEqual(result.confidence, "medium")
        self.assertIn("2 archive page(s)", result.evidence[0]["detail"])

    def test_unresolved_and_error(self):
        unresolved = self._resolve(
            "https://e.com",
            {"https://e.com/": "<html>nothing here</html>"},
        )
        self.assertEqual(unresolved.status, "unresolved")
        self.assertIsNone(unresolved.birthday)
        failed = self._resolve(
            "https://e.com",
            {"https://e.com/": (None, "https://e.com/", "ConnectionError: refused")},
        )
        self.assertEqual(failed.status, "error")


class FeedSelectionTests(unittest.TestCase):
    def test_load_feed_sites_skips_disabled_and_dedupes_hosts(self):
        content = '''
[[category]]
name = "Blogs"

[[category.feed]]
title = "A"
url = "https://a.example/feed.xml"
site = "https://a.example/"

[[category.feed]]
title = "A duplicate"
url = "https://www.a.example/atom.xml"
site = "https://www.a.example"

[[category.feed]]
title = "Disabled"
url = "https://disabled.example/feed"
site = "https://disabled.example"
skip = true

[[category.feed]]
title = "B"
url = "https://b.example/rss"
site = "https://b.example"
'''
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feeds.toml"
            path.write_text(content, encoding="utf-8")
            sites = load_feed_sites(path)
        self.assertEqual([item["host"] for item in sites], ["a.example", "b.example"])
        self.assertEqual(sites[0]["feed_url"], "https://a.example/feed.xml")


class CompactReportTests(unittest.TestCase):
    def test_compact_report_keeps_found_rows_and_matching_evidence(self):
        report = {
            "generated_at": "2026-12-25T00:00:00Z",
            "sites": 3,
            "results": [
                {
                    "site": "https://z.example",
                    "host": "z.example",
                    "status": "found",
                    "birthday": "2022-01-01",
                    "confidence": "low",
                    "method": "sitemap_lastmod",
                    "checked_at": "2026-12-25T00:00:00Z",
                    "evidence": [
                        {"kind": "dated_sitemap_url", "date": "2021-01-01", "url": "https://z.example/old", "detail": "old"},
                        {"kind": "sitemap_lastmod", "date": "2022-01-01", "url": "https://z.example/lastmod", "detail": "chosen"},
                    ],
                },
                {
                    "site": "https://missing.example",
                    "host": "missing.example",
                    "status": "unresolved",
                    "birthday": None,
                    "confidence": None,
                    "method": None,
                    "checked_at": "2026-12-25T00:00:00Z",
                    "evidence": [],
                },
                {
                    "site": "https://a.example",
                    "host": "a.example",
                    "status": "found",
                    "birthday": "2010-01-02",
                    "confidence": "high",
                    "method": "wp_rest",
                    "checked_at": "2026-12-25T00:00:00Z",
                    "evidence": [
                        {"kind": "wp_rest", "date": "2010-01-02", "url": "https://a.example/wp-json/wp/v2/posts?per_page=1", "detail": "oldest post"},
                    ],
                },
            ],
        }
        compact = compact_report(report)
        self.assertEqual(compact["v"], 1)
        self.assertEqual(compact["generated_at"], "2026-12-25T00:00:00Z")
        self.assertEqual(compact["sites"], 3)
        self.assertEqual(compact["found"], 2)
        self.assertEqual([row["host"] for row in compact["results"]], ["a.example", "z.example"])
        z_row = compact["results"][1]
        self.assertEqual(z_row["birthday"], "2022-01-01")
        self.assertEqual(z_row["evidence_url"], "https://z.example/lastmod")
        self.assertEqual(z_row["evidence_detail"], "chosen")
        self.assertEqual(
            set(compact["results"][0]),
            {
                "site",
                "host",
                "birthday",
                "confidence",
                "method",
                "evidence_url",
                "evidence_detail",
                "checked_at",
            },
        )


if __name__ == "__main__":
    unittest.main()
