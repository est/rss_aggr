import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

from src import fetcher
from src.article_state import article_keys
from src.fetcher import (
    _detect_encoding,
    _parse_entry_published,
    _request_with_retry,
    fetch_feed,
)


def _response(status_code, headers=None, body=b"", url="https://example.com/feed"):
    resp = requests.Response()
    resp.status_code = status_code
    resp.headers.update(headers or {})
    resp._content = body if isinstance(body, bytes) else body.encode("utf-8")
    resp.url = url
    resp.encoding = "utf-8"
    return resp


def _rss(items):
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<rss version=\"2.0\"><channel><title>Test</title>",
    ]
    for item in items:
        parts.append("<item>")
        parts.append(f"<title>{item['title']}</title>")
        parts.append(f"<link>{item['link']}</link>")
        if "guid" in item:
            if item["guid"] is not None:
                parts.append(f"<guid>{item['guid']}</guid>")
        else:
            parts.append(f"<guid>{item['link']}</guid>")
        if item.get("published"):
            parts.append(f"<pubDate>{item['published']}</pubDate>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "".join(parts)


FEED = {"xml_url": "https://example.com/feed", "title": "Test", "category": "tech"}


class RequestRetryTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("src.fetcher.time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_304_returned_without_raising(self):
        resp = _response(304, {"ETag": '"v1"'})
        with mock.patch("src.fetcher.requests.get", return_value=resp) as get:
            result = _request_with_retry("https://example.com/feed", {}, (5, 15))
        self.assertEqual(result.status_code, 304)
        self.assertEqual(get.call_count, 1)

    def test_5xx_is_retried_then_succeeds(self):
        responses = [_response(500), _response(503), _response(200)]
        with mock.patch("src.fetcher.requests.get", side_effect=responses) as get:
            result = _request_with_retry("https://example.com/feed", {}, (5, 15))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_429_is_retried_with_retry_after(self):
        responses = [_response(429, {"Retry-After": "7"}), _response(200)]
        with mock.patch("src.fetcher.requests.get", side_effect=responses):
            result = _request_with_retry("https://example.com/feed", {}, (5, 15))
        self.assertEqual(result.status_code, 200)
        self.sleep.assert_called_once_with(7.0)

    def test_404_is_not_retried(self):
        with mock.patch("src.fetcher.requests.get", return_value=_response(404)) as get:
            with self.assertRaises(requests.exceptions.HTTPError):
                _request_with_retry("https://example.com/feed", {}, (5, 15))
        self.assertEqual(get.call_count, 1)
        self.sleep.assert_not_called()

    def test_5xx_exhausts_retries_and_raises(self):
        with mock.patch("src.fetcher.requests.get", return_value=_response(500)) as get:
            with self.assertRaises(requests.exceptions.HTTPError):
                _request_with_retry("https://example.com/feed", {}, (5, 15))
        self.assertEqual(get.call_count, fetcher.MAX_RETRIES + 1)

    def test_connection_error_is_retried(self):
        responses = [requests.exceptions.ConnectionError("reset"), _response(200)]
        with mock.patch("src.fetcher.requests.get", side_effect=responses):
            result = _request_with_retry("https://example.com/feed", {}, (5, 15))
        self.assertEqual(result.status_code, 200)


class FetchFeedTests(unittest.TestCase):
    def test_304_returns_not_modified_and_updates_validators(self):
        resp = _response(304, {"ETag": '"new"', "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"})
        feed_state = {"etag": '"old"'}
        with mock.patch("src.fetcher._request_with_retry", return_value=resp), \
                mock.patch("src.fetcher.feedparser.parse") as parse:
            result = fetch_feed(FEED, feed_state=feed_state)

        self.assertEqual(result["status"], "not_modified")
        self.assertEqual(result["entries"], [])
        self.assertEqual(feed_state["etag"], '"new"')
        self.assertIn("last_modified", feed_state)
        parse.assert_not_called()

    def test_304_without_validators_preserves_existing_state(self):
        resp = _response(304)
        feed_state = {
            "etag": '"old"',
            "last_modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        }
        with mock.patch("src.fetcher._request_with_retry", return_value=resp), \
                mock.patch("src.fetcher.feedparser.parse") as parse:
            result = fetch_feed(FEED, feed_state=feed_state)

        self.assertEqual(result["status"], "not_modified")
        self.assertEqual(feed_state["etag"], '"old"')
        self.assertEqual(
            feed_state["last_modified"], "Wed, 01 Jan 2025 00:00:00 GMT"
        )
        parse.assert_not_called()

    def test_http_error_returns_error_status(self):
        resp = _response(404)
        exc = requests.exceptions.HTTPError("404 Client Error", response=resp)
        with mock.patch("src.fetcher._request_with_retry", side_effect=exc):
            result = fetch_feed(FEED)
        self.assertEqual(result["status"], "error")
        self.assertIn("404", result["error"])
        self.assertEqual(result["entries"], [])

    def test_malformed_feed_returns_parse_error(self):
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body="not xml at all"),
        ):
            result = fetch_feed(FEED)
        self.assertEqual(result["status"], "error")
        self.assertIn("parse error", result["error"])

    def test_invalid_published_dates_become_empty(self):
        now = datetime.now(timezone.utc)
        self.assertEqual(
            _parse_entry_published({"published_parsed": (1, 1, 1, 0, 0, 0, 0, 0, 0)}, now), "")
        self.assertEqual(
            _parse_entry_published({"published_parsed": (1970, 1, 1, 0, 0, 0, 0, 0, 0)}, now), "")
        future = (now + timedelta(days=30)).timetuple()
        self.assertEqual(_parse_entry_published({"published_parsed": future}, now), "")
        self.assertEqual(_parse_entry_published({}, now), "")

    def test_valid_published_date_normalized(self):
        now = datetime.now(timezone.utc)
        parsed = (2025, 6, 15, 12, 30, 0, 0, 0, 0)
        self.assertEqual(
            _parse_entry_published({"published_parsed": parsed}, now),
            "2025-06-15T12:30:00Z",
        )
        # updated_parsed is the fallback.
        self.assertEqual(
            _parse_entry_published({"updated_parsed": parsed}, now),
            "2025-06-15T12:30:00Z",
        )

    def test_fetch_with_invalid_dates_returns_empty_published(self):
        body = _rss([
            {"title": "bad", "link": "https://example.com/1",
             "published": "Mon, 01 Jan 0001 00:00:00 GMT"},
        ])
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(FEED)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(result["entries"][0]["published"], "")

    def test_max_entries_per_feed_caps_and_sorts_newest_first(self):
        items = [
            {"title": f"item{i}", "link": f"https://example.com/{i}",
             "published": pub}
            for i, pub in enumerate([
                "Wed, 01 Jan 2025 00:00:00 GMT",
                "Sun, 05 Jan 2025 00:00:00 GMT",
                "Fri, 03 Jan 2025 00:00:00 GMT",
                "Tue, 07 Jan 2025 00:00:00 GMT",
                "Thu, 02 Jan 2025 00:00:00 GMT",
            ])
        ]
        body = _rss(items)
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(FEED, keep_days=3650, max_entries_per_feed=2)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["entries"]), 2)
        self.assertEqual(
            [e["published"] for e in result["entries"]],
            ["2025-01-07T00:00:00Z", "2025-01-05T00:00:00Z"],
        )
        self.assertEqual(result["entries"][0]["title"], "item3")

    def test_max_entries_zero_is_unlimited(self):
        items = [
            {"title": f"item{i}", "link": f"https://example.com/{i}",
             "published": "Wed, 01 Jan 2025 00:00:00 GMT"}
            for i in range(5)
        ]
        body = _rss(items)
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(FEED, keep_days=3650, max_entries_per_feed=0)
        self.assertEqual(len(result["entries"]), 5)

    def test_fetch_all_feeds_passes_max_entries(self):
        body = _rss([
            {"title": f"item{i}", "link": f"https://example.com/{i}",
             "published": "Wed, 01 Jan 2025 00:00:00 GMT"}
            for i in range(4)
        ])
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            results = fetcher.fetch_all_feeds([FEED], keep_days=3650, max_entries_per_feed=2)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(len(results[0]["entries"]), 2)

    def test_empty_guid_with_link_is_kept_and_missing_identity_is_skipped(self):
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<rss version="2.0"><channel><title>Test</title>'
            "<item><title>with link</title>"
            "<link>https://example.com/one</link><guid></guid></item>"
            "<item><title>no identity</title></item>"
            "</channel></rss>"
        )
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ):
            result = fetch_feed(FEED, keep_days=3650)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            [e["link"] for e in result["entries"]],
            ["https://example.com/one"],
        )
        self.assertTrue(result["entries"][0]["guid"])

    def test_parse_error_does_not_persist_conditional_headers(self):
        html = _response(
            200,
            {
                "ETag": '"bad"',
                "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
            },
            body="<html><body>blocked</body></html>",
        )
        good = _response(
            200,
            body=_rss([
                {"title": "item", "link": "https://example.com/1",
                 "published": "Wed, 01 Jan 2025 00:00:00 GMT"},
            ]),
        )
        feed_state = {
            "etag": '"old"',
            "last_modified": "Tue, 31 Dec 2024 00:00:00 GMT",
        }
        with mock.patch(
            "src.fetcher._request_with_retry", side_effect=[html, good]
        ) as request:
            first = fetch_feed(FEED, feed_state=feed_state)
            self.assertEqual(first["status"], "error")
            self.assertNotIn("etag", feed_state)
            self.assertNotIn("last_modified", feed_state)

            second = fetch_feed(FEED, feed_state=feed_state)

        self.assertEqual(second["status"], "ok")
        second_headers = request.call_args_list[1].args[1]
        self.assertNotIn("If-None-Match", second_headers)
        self.assertNotIn("If-Modified-Since", second_headers)


class _FakeResponse:
    """Minimal response stand-in exposing only chosen attributes."""

    def __init__(self, status_code=200, headers=None, content=None,
                 text=None, url=""):
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        if content is not None:
            self.content = content
        if text is not None:
            self.text = text


class EncodingAndLinkTests(unittest.TestCase):
    def test_detect_encoding_strips_quoted_charset_header(self):
        resp = _FakeResponse(
            headers={"Content-Type": 'text/xml; charset="GBK"'},
            content=b"<rss/>",
        )
        self.assertEqual(_detect_encoding(resp).lower(), "gbk")

    def test_detect_encoding_reads_xml_prolog_and_meta_charset(self):
        prolog = '<?xml version="1.0" encoding="gbk"?><rss/>'.encode("gbk")
        self.assertEqual(
            _detect_encoding(_FakeResponse(content=prolog)).lower(), "gbk"
        )
        meta = '<html><head><meta charset="gbk"></head></html>'.encode("gbk")
        self.assertEqual(
            _detect_encoding(_FakeResponse(content=meta)).lower(), "gbk"
        )
        http_meta = (
            '<html><head><meta http-equiv="Content-Type" '
            'content="text/html; charset=gb2312"></head></html>'
        ).encode("gbk")
        self.assertEqual(
            _detect_encoding(_FakeResponse(content=http_meta)).lower(),
            "gb2312",
        )

    def test_gbk_xml_feed_decodes_without_replacement_chars(self):
        xml = (
            '<?xml version="1.0" encoding="gbk"?>'
            '<rss version="2.0"><channel><title>测试</title>'
            "<item><title>中文标题</title>"
            "<link>https://example.com/gbk</link><guid>g1</guid></item>"
            "</channel></rss>"
        )
        resp = _FakeResponse(
            headers={"Content-Type": "application/xml"},
            content=xml.encode("gbk"),
        )
        with mock.patch("src.fetcher._request_with_retry", return_value=resp):
            result = fetch_feed(FEED, keep_days=3650)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["entries"][0]["title"], "中文标题")
        self.assertNotIn("\ufffd", result["entries"][0]["title"])

    def test_utf8_feed_decodes_without_replacement_chars(self):
        body = _rss([
            {"title": "中文标题", "link": "https://example.com/u8",
             "published": "Sun, 15 Jun 2025 12:30:00 GMT"},
        ])
        resp = _FakeResponse(
            headers={"Content-Type": "application/rss+xml"},
            content=body.encode("utf-8"),
        )
        with mock.patch("src.fetcher._request_with_retry", return_value=resp):
            result = fetch_feed(FEED, keep_days=3650)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["entries"][0]["title"], "中文标题")
        self.assertNotIn("\ufffd", result["entries"][0]["title"])

    def test_fake_response_with_only_text_or_only_content_works(self):
        body = _rss([
            {"title": "plain", "link": "https://example.com/plain",
             "published": "Sun, 15 Jun 2025 12:30:00 GMT"},
        ])
        for resp in (
            _FakeResponse(text=body),
            _FakeResponse(content=body.encode("utf-8")),
        ):
            with mock.patch("src.fetcher._request_with_retry", return_value=resp):
                result = fetch_feed(FEED, keep_days=3650)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["entries"][0]["link"], "https://example.com/plain")

    def test_relative_links_resolved_against_site_url(self):
        body = _rss([
            {"title": "rel", "link": "post/1"},
            {"title": "root", "link": "/other"},
        ])
        feed = {
            "xml_url": "https://example.com/blog/feed.xml",
            "html_url": "https://example.com/blog/",
            "title": "Test",
            "category": "tech",
        }
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(feed, keep_days=3650)
        links = [e["link"] for e in result["entries"]]
        self.assertEqual(
            links,
            ["https://example.com/blog/post/1", "https://example.com/other"],
        )
        self.assertIn("link:example.com/blog/post/1", article_keys(result["entries"][0]))

    def test_relative_links_fall_back_to_feed_url(self):
        body = _rss([{"title": "rel", "link": "post/1"}])
        feed = {"xml_url": "https://example.com/blog/feed.xml", "title": "Test"}
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(feed, keep_days=3650)
        self.assertEqual(
            result["entries"][0]["link"],
            "https://example.com/blog/post/1",
        )


class RawDateFallbackTests(unittest.TestCase):
    def test_raw_rfc822_and_iso_fallbacks(self):
        now = datetime(2025, 6, 20, tzinfo=timezone.utc)
        self.assertEqual(
            _parse_entry_published(
                {"published": "Sun, 15 Jun 2025 12:30:00 GMT"}, now
            ),
            "2025-06-15T12:30:00Z",
        )
        self.assertEqual(
            _parse_entry_published(
                {"published": "2025-06-15T12:30:00Z"}, now
            ),
            "2025-06-15T12:30:00Z",
        )
        self.assertEqual(
            _parse_entry_published(
                {"updated": "2025-06-15T12:30:00+08:00"}, now
            ),
            "2025-06-15T04:30:00Z",
        )
        # Invalid *_parsed falls back to a valid raw date string.
        self.assertEqual(
            _parse_entry_published(
                {
                    "published_parsed": (1, 1, 1, 0, 0, 0, 0, 0, 0),
                    "published": "2025-06-15T12:30:00Z",
                },
                now,
            ),
            "2025-06-15T12:30:00Z",
        )

    def test_raw_dates_reject_pre_1990_and_future(self):
        now = datetime(2025, 6, 20, tzinfo=timezone.utc)
        self.assertEqual(
            _parse_entry_published(
                {"published": "Mon, 01 Jan 0001 00:00:00 GMT"}, now
            ),
            "",
        )
        self.assertEqual(
            _parse_entry_published(
                {"published": "1990-01-01T00:00:00Z"}, now
            ),
            "1990-01-01T00:00:00Z",
        )
        self.assertEqual(
            _parse_entry_published(
                {"published": "Mon, 01 Jan 1999 00:00:00 GMT"}, now
            ),
            "1999-01-01T00:00:00Z",
        )
        self.assertEqual(
            _parse_entry_published(
                {"published": "2025-07-20T00:00:00Z"}, now
            ),
            "",
        )


class EntryFilteringTests(unittest.TestCase):
    def test_max_entries_applied_after_known_filter(self):
        items = [
            {"title": "known-newest", "link": "https://example.com/1",
             "published": "Fri, 03 Jan 2025 00:00:00 GMT"},
            {"title": "unseen-newer", "link": "https://example.com/2",
             "published": "Thu, 02 Jan 2025 00:00:00 GMT"},
            {"title": "unseen-older", "link": "https://example.com/3",
             "published": "Wed, 01 Jan 2025 00:00:00 GMT"},
        ]
        known = set(article_keys({"link": "https://example.com/1"}))
        body = _rss(items)
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(
                FEED,
                keep_days=3650,
                max_entries_per_feed=2,
                known_keys=known,
            )
        self.assertEqual(
            [e["title"] for e in result["entries"]],
            ["unseen-newer", "unseen-older"],
        )

    def test_duplicate_link_or_guid_within_feed_deduped_before_cap(self):
        items = [
            {"title": "dup-newer", "link": "https://example.com/dup",
             "guid": "g1", "published": "Sun, 05 Jan 2025 00:00:00 GMT"},
            {"title": "dup-older", "link": "https://example.com/dup",
             "guid": "g2", "published": "Sat, 04 Jan 2025 00:00:00 GMT"},
            {"title": "same-guid", "link": "https://example.com/other",
             "guid": "g1", "published": "Fri, 03 Jan 2025 00:00:00 GMT"},
            {"title": "unique", "link": "https://example.com/u",
             "guid": "g3", "published": "Wed, 01 Jan 2025 00:00:00 GMT"},
        ]
        body = _rss(items)
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(FEED, keep_days=3650, max_entries_per_feed=2)
        self.assertEqual(
            [e["title"] for e in result["entries"]],
            ["dup-newer", "unique"],
        )

    def test_undated_entries_are_capped(self):
        items = [
            {"title": f"u{i}", "link": f"https://example.com/u{i}"}
            for i in range(fetcher.MAX_UNDATED_ENTRIES + 5)
        ]
        body = _rss(items)
        with mock.patch("src.fetcher._request_with_retry", return_value=_response(200, body=body)):
            result = fetch_feed(FEED, keep_days=7)
        self.assertEqual(len(result["entries"]), fetcher.MAX_UNDATED_ENTRIES)

    def test_title_keywords_and_regex_filters_global_and_per_feed(self):
        items = [
            {"title": "Weekly AI Roundup", "link": "https://example.com/1"},
            {"title": "AD: sponsored post", "link": "https://example.com/2"},
            {"title": "Per-feed blocked title", "link": "https://example.com/3"},
            {"title": "Global 周报 keyword", "link": "https://example.com/4"},
            {"title": "A normal article", "link": "https://example.com/5"},
        ]
        body = _rss(items)
        feed = dict(
            FEED,
            skip_titles=["blocked title"],
            skip_title_patterns=[r"^AD:"],
        )
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ):
            result = fetch_feed(
                feed,
                keep_days=3650,
                skip_titles=["周报"],
                skip_title_patterns=[r"^Weekly\s+AI"],
            )
        self.assertEqual(
            [e["title"] for e in result["entries"]],
            ["A normal article"],
        )

    def test_response_without_validators_removes_stale_conditionals(self):
        body = _rss([{"title": "x", "link": "https://example.com/x"}])
        feed_state = {
            "etag": '"old"',
            "last_modified": "Tue, 31 Dec 2024 00:00:00 GMT",
        }
        resp = _response(200, body=body)
        with mock.patch("src.fetcher._request_with_retry", return_value=resp):
            result = fetch_feed(FEED, feed_state=feed_state)
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("etag", feed_state)
        self.assertNotIn("last_modified", feed_state)

    def test_response_with_partial_validators_updates_only_present(self):
        body = _rss([{"title": "x", "link": "https://example.com/x"}])
        feed_state = {
            "etag": '"old"',
            "last_modified": "Tue, 31 Dec 2024 00:00:00 GMT",
        }
        resp = _response(200, {"ETag": '"new"'}, body=body)
        with mock.patch("src.fetcher._request_with_retry", return_value=resp):
            fetch_feed(FEED, feed_state=feed_state)
        self.assertEqual(feed_state["etag"], '"new"')
        self.assertNotIn("last_modified", feed_state)


class FetchAllOrderingAndDeadlineTests(unittest.TestCase):
    def test_results_follow_input_order_despite_completion_order(self):
        import threading

        feeds = [
            {"xml_url": "https://slow.example/feed", "title": "slow", "category": "t"},
            {"xml_url": "https://fast.example/feed", "title": "fast", "category": "t"},
        ]
        fast_done = threading.Event()

        def fake_fetch(f, *args, **kwargs):
            if "slow" in f["xml_url"]:
                fast_done.wait(timeout=1.0)
                time.sleep(0.02)
            else:
                fast_done.set()
            return {
                "feed": f,
                "status": "ok",
                "entries": [],
                "fetched_at": "now",
            }

        with mock.patch("src.fetcher.fetch_feed", side_effect=fake_fetch):
            results = fetcher.fetch_all_feeds(feeds, max_workers=2)
        self.assertEqual(
            [r["feed"]["xml_url"] for r in results],
            [f["xml_url"] for f in feeds],
        )

    def test_deadline_exceeded_returns_errors_without_fetching(self):
        feeds = [
            {"xml_url": "https://a.example/1", "title": "a", "category": "t"},
            {"xml_url": "https://a.example/2", "title": "b", "category": "t"},
        ]
        with mock.patch("src.fetcher.fetch_feed") as fetch:
            results = fetcher.fetch_all_feeds(feeds, deadline_seconds=0)
        fetch.assert_not_called()
        self.assertEqual(len(results), 2)
        for r in results:
            self.assertEqual(r["status"], "error")
            self.assertEqual(r["error"], "fetch deadline exceeded")

    def test_future_deadline_still_fetches(self):
        result = {
            "feed": FEED,
            "status": "ok",
            "entries": [],
            "fetched_at": "now",
        }
        with mock.patch("src.fetcher.fetch_feed", return_value=result) as fetch:
            results = fetcher.fetch_all_feeds([FEED], deadline_seconds=60)
        fetch.assert_called_once()
        self.assertEqual(results, [result])


class FullTextExtractionTests(unittest.TestCase):
    def _rss_with_descriptions(self, pairs):
        parts = [
            '<?xml version="1.0" encoding="utf-8"?>',
            "<rss version=\"2.0\"><channel><title>Test</title>",
        ]
        for link, description in pairs:
            parts.append("<item>")
            parts.append(f"<title>{link}</title>")
            parts.append(f"<link>{link}</link>")
            parts.append(f"<guid>{link}</guid>")
            parts.append(f"<description>{description}</description>")
            parts.append("</item>")
        parts.append("</channel></rss>")
        return "".join(parts)

    def test_short_feed_body_uses_extracted_markdown(self):
        body = self._rss_with_descriptions([
            ("https://example.com/short", "tiny summary"),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch(
            "src.fetcher.extract_article_text",
            return_value="# Full article\n\n" + "x" * 600,
        ) as extract:
            result = fetch_feed(FEED, keep_days=3650, full_text_mode="short")

        self.assertEqual(result["status"], "ok")
        entry = result["entries"][0]
        self.assertIn("Full article", entry["extracted_markdown"])
        extract.assert_called_once()

    def test_long_feed_body_is_not_refetched(self):
        body = self._rss_with_descriptions([
            ("https://example.com/long", "y" * 700),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch("src.fetcher.extract_article_text") as extract:
            result = fetch_feed(
                FEED,
                keep_days=3650,
                full_text_mode="short",
                full_text_min_chars=500,
            )

        self.assertNotIn("extracted_markdown", result["entries"][0])
        extract.assert_not_called()

    def test_too_short_extraction_is_not_accepted(self):
        body = self._rss_with_descriptions([
            ("https://example.com/short", "a feed body with some text"),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch(
            "src.fetcher.extract_article_text",
            return_value="too short",
        ):
            result = fetch_feed(FEED, keep_days=3650, full_text_mode="short")
        self.assertNotIn("extracted_markdown", result["entries"][0])

    def test_marginal_gain_is_not_accepted(self):
        original = "x" * 400
        body = self._rss_with_descriptions([
            ("https://example.com/short", original),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch(
            "src.fetcher.extract_article_text",
            return_value="y" * 450,
        ):
            result = fetch_feed(FEED, keep_days=3650, full_text_mode="short")
        self.assertNotIn("extracted_markdown", result["entries"][0])

    def test_utility_url_is_not_refetched_for_full_text(self):
        body = self._rss_with_descriptions([
            ("https://example.com/search/", "tiny"),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch("src.fetcher.extract_article_text") as extract:
            fetch_feed(FEED, keep_days=3650, full_text_mode="short")
        extract.assert_not_called()

    def test_full_text_mode_off_does_not_fetch(self):
        body = self._rss_with_descriptions([
            ("https://example.com/short", "tiny"),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch("src.fetcher.extract_article_text") as extract:
            fetch_feed(FEED, keep_days=3650, full_text_mode="off")
        extract.assert_not_called()

    def test_known_duplicate_is_not_refetched_for_full_text(self):
        body = self._rss_with_descriptions([
            ("https://example.com/short", "tiny"),
        ])
        known = set(article_keys({"link": "https://example.com/short"}))
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch("src.fetcher.extract_article_text") as extract:
            result = fetch_feed(
                FEED,
                keep_days=3650,
                full_text_mode="short",
                known_keys=known,
            )
        extract.assert_not_called()
        # Known entries are filtered out before the per-feed cap/full-text pass.
        self.assertEqual(result["entries"], [])

    def test_full_text_per_feed_cap(self):
        body = self._rss_with_descriptions([
            ("https://example.com/a", "a"),
            ("https://example.com/b", "b"),
        ])
        with mock.patch(
            "src.fetcher._request_with_retry",
            return_value=_response(200, body=body),
        ), mock.patch(
            "src.fetcher.extract_article_text",
            side_effect=lambda url, **kwargs: "# " + url + "\n\n" + "z" * 600,
        ) as extract:
            result = fetch_feed(
                FEED,
                keep_days=3650,
                full_text_mode="short",
                full_text_max_per_feed=1,
            )

        self.assertEqual(extract.call_count, 1)
        self.assertEqual(
            sum(1 for entry in result["entries"] if "extracted_markdown" in entry),
            1,
        )


if __name__ == "__main__":
    unittest.main()
