import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import md_archive
from src.quality import (
    assess_article,
    audit_archive,
    body_metrics,
    commercial_markers,
    curate_archive,
    is_preview_excerpt,
    is_structured_digest,
    is_template_title,
    is_utility_page,
    is_utility_url,
    title_skeleton,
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


class AssessArticleTests(unittest.TestCase):
    def test_empty_body_is_rejected(self):
        self.assertEqual(assess_article("Title", "   ", "https://a.com/1"), "empty_body")

    def test_utility_title_with_short_body_is_rejected(self):
        self.assertEqual(
            assess_article("归档", "short", "https://a.com/archives/"), "utility_page"
        )
        self.assertEqual(
            assess_article("Search", "short", "https://a.com/x"), "utility_page"
        )

    def test_real_about_page_with_body_is_kept(self):
        body = "A real about page. " * 30
        self.assertIsNone(assess_article("About", body, "https://a.com/about/"))

    def test_utility_url_only_matches_short_bodies(self):
        self.assertTrue(is_utility_url("https://a.com/search/"))
        self.assertTrue(is_utility_url("https://a.com/page/search/"))
        self.assertTrue(is_utility_url("https://a.com/archive.html"))
        self.assertTrue(is_utility_url("https://a.com/?s=foo"))
        # A real post under /archives/<slug> must not be treated as a nav page.
        self.assertFalse(is_utility_url("https://a.com/archives/2026/my-post"))
        self.assertTrue(is_utility_page("Whatever", "short", "https://a.com/tags/foo"))
        long_body = "substantive body " * 40
        self.assertFalse(is_utility_page("Whatever", long_body, "https://a.com/search/"))

    def test_utility_title_segments_and_body_markers_are_rejected(self):
        title = "暖暖の小窝｜关于我 · 资源导航 · 创作支持"
        self.assertTrue(
            is_utility_page(
                title,
                "个人简介 这里是关于我和资源导航。欢迎关注订阅。",
                "https://nuan.example/about",
            )
        )
        self.assertEqual(
            assess_article(
                title,
                "个人简介 资源导航 创作支持",
                "https://nuan.example/about",
            ),
            "utility_page",
        )
        # Longer real pages are still kept despite utility-looking title parts.
        long_body = "This is a real personal essay with substance. " * 20
        self.assertIsNone(
            assess_article(
                "关于我 · 资源导航",
                long_body,
                "https://nuan.example/about",
            )
        )
        self.assertEqual(
            assess_article(
                "随便写写",
                "个人简介 资源导航 创作支持",
                "https://nuan.example/page",
            ),
            "utility_page",
        )

    def test_title_substring_and_regex_rules_are_rejected(self):
        body = "A real complete article body with enough prose. " * 5
        self.assertEqual(
            assess_article(
                "Weekly AI Roundup",
                body,
                "https://a.com/1",
                skip_title_patterns=[r"^(?:weekly|daily)\s+ai"],
            ),
            "title_rule",
        )
        self.assertEqual(
            assess_article(
                "Some 周报",
                body,
                "https://a.com/1",
                skip_titles=["周报"],
            ),
            "title_rule",
        )
        self.assertIsNone(
            assess_article(
                "A normal post",
                body,
                "https://a.com/1",
                skip_titles=["周报"],
                skip_title_patterns=[r"^AD:"],
            )
        )

    def test_structured_digest_detection_and_toggle(self):
        body = (
            "> 从 226 条内容中筛选出 5 条重要资讯。\n\n"
            + "\n".join(
                f"{index}. [News item {index}](https://example.com/{index})"
                for index in range(1, 7)
            )
            + "\n\n"
            + "补充说明文字。" * 100
        )
        self.assertTrue(is_structured_digest("Horizon 简报 · 2026-12-22", body))
        self.assertEqual(
            assess_article("Horizon 简报 · 2026-12-22", body, "https://a.com/d"),
            "digest",
        )
        self.assertIsNone(
            assess_article(
                "Horizon 简报 · 2026-12-22",
                body,
                "https://a.com/d",
                skip_roundups=False,
            )
        )
        # Without the boilerplate or enough numbered items it is not a digest.
        self.assertFalse(
            is_structured_digest(
                "2026-12-22 随笔",
                "1. [One](https://a.com/1)\n2. [Two](https://a.com/2)\n"
                "3. [Three](https://a.com/3)\n4. [Four](https://a.com/4)\n"
                "5. [Five](https://a.com/5)",
            )
        )
        # Markdown-link headings with escaped numbers (常见博客日报格式).
        md_digest = "以下共 10 条，2026 年 12 月 22 日日报。\n\n" + "\n".join(
            f'### [](https://a.com/p#{index} "{index}. 标题"){index}\\. 标题\n'
            f"[来源](https://a.com/{index})"
            for index in range(1, 6)
        )
        self.assertTrue(
            is_structured_digest(
                "电商资讯日报｜2026年12月22日：今日要闻",
                md_digest,
            )
        )

    def test_template_title_and_commercial_helpers(self):
        self.assertTrue(is_template_title("🆕 WinRust v0.8.8 更新，任务栏能截图"))
        self.assertTrue(is_template_title("想靠账号接单，前10条发什么？"))
        self.assertFalse(is_template_title("A normal thoughtful essay"))
        self.assertEqual(
            commercial_markers("限时优惠码来袭，使用 discount 领取"),
            {"限时", "优惠码", "discount"},
        )

    def test_preview_excerpt_markers(self):
        self.assertTrue(
            is_preview_excerpt(
                "An excerpt paragraph. [阅读全文](https://a.com/post)"
            )
        )
        self.assertTrue(
            is_preview_excerpt(
                "An excerpt paragraph. The post [X](https://a.com/x) appeared first on [Blog](https://a.com)."
            )
        )
        self.assertTrue(
            is_preview_excerpt("A member preview... （请加入会员继续阅读）")
        )
        # A long article with a trailing WP footer is kept (its body is real).
        long_body = "This is a full article body. " * 30
        self.assertFalse(
            is_preview_excerpt(
                long_body + " The post X appeared first on Blog."
            )
        )

    def test_link_or_image_stub_is_rejected_but_plain_short_note_is_kept(self):
        self.assertEqual(
            assess_article("Post", "![pic](https://a.com/x.png)", "https://a.com/1"),
            "link_or_image_stub",
        )
        self.assertEqual(
            assess_article("Post", "<https://a.com/other>", "https://a.com/1"),
            "link_or_image_stub",
        )
        self.assertIsNone(
            assess_article("Post", "A short but complete personal note.", "https://a.com/1")
        )

    def test_tiny_placeholder_bodies_are_rejected(self):
        for body in ("摘要", "test", "备忘", "###"):
            self.assertEqual(
                assess_article("Post", body, "https://a.com/1"), "text_too_short", body
            )
        self.assertIsNone(
            assess_article("Post", "一首完整的小诗在这里", "https://a.com/1")
        )

    def test_link_roundup_is_rejected_and_can_be_disabled(self):
        body = "\n".join(
            f"- [link {index}](https://example.com/{index})" for index in range(10)
        )
        self.assertEqual(
            assess_article("Digest", body, "https://a.com/digest"), "link_roundup"
        )
        self.assertIsNone(
            assess_article(
                "Digest", body, "https://a.com/digest", skip_roundups=False
            )
        )
        prose_heavy = body + "\n\n" + "Real commentary. " * 100
        self.assertIsNone(assess_article("Post", prose_heavy, "https://a.com/post"))

    def test_body_metrics_counts_links_images_and_prose(self):
        metrics = body_metrics(
            "Hello [one](https://a.com) and ![img](https://a.com/i.png) <https://b.com>"
        )
        self.assertEqual(metrics["images"], 1)
        self.assertEqual(metrics["links"], 2)
        self.assertGreater(metrics["prose_chars"], 0)

    def test_title_skeleton_normalizes_dates_numbers_emoji_and_serials(self):
        first = title_skeleton("🆕 Tool v1.2.3 更新 · 2026-12-22 第12期")
        second = title_skeleton("🆕 Tool v2.0.0 更新 · 2026.01.03 第7期")
        self.assertEqual(first, "<E> tool v<N> 更新 · <DATE> 第<N>期")
        self.assertEqual(first, second)
        self.assertEqual(title_skeleton("周刊 第十二期"), title_skeleton("周刊 第七期"))
        self.assertEqual(title_skeleton("周刊 第十二期"), "周刊 第<N>期")


class CurateArchiveTests(unittest.TestCase):
    def _seed(self, tmp):
        archive_root = Path(tmp) / "archive"
        feeds_dir = Path(tmp) / "feeds"
        records = md_archive.append_articles(
            tmp,
            [
                (_meta(guid="g-junk", link="https://a.com/search/", title="搜索"), "short\n"),
                (
                    _meta(guid="g-good", link="https://a.com/post", title="Real post"),
                    "This is a real article with plenty of content. " * 10 + "\n",
                ),
                (
                    _meta(guid="g-annotated", link="https://a.com/stub", title="Stub"),
                    "![cover](https://a.com/c.png)\n",
                ),
            ],
        )
        md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
        # Existing non-skip annotation must be overridden by curation.
        md_archive.append_feed_annotation(
            feeds_dir,
            _feed_meta(),
            {
                "guid": "g-annotated",
                "file": records[2]["file"],
                "offset": records[2]["offset"],
                "category": "Tech",
                "summary": "old",
                "score": 5,
                "classified_at": "2026-05-02T00:00:00Z",
            },
        )
        return archive_root, feeds_dir

    def test_dry_run_does_not_write_annotations(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root, feeds_dir = self._seed(tmp)
            summary = curate_archive(archive_root, feeds_dir, apply=False)
            self.assertEqual(summary["flagged"], 2)
            self.assertEqual(summary["annotations_written"], 0)
            self.assertEqual(summary["by_reason"]["utility_page"], 1)
            self.assertEqual(summary["by_reason"]["link_or_image_stub"], 1)
            _header, records = md_archive.read_feed_index(
                feeds_dir / "feed-1.jsonl"
            )
            annotations = [r for r in records if r.get("kind") == "annotation"]
            self.assertEqual(len(annotations), 1)

    def test_apply_is_append_only_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root, feeds_dir = self._seed(tmp)
            archive_before = {
                path.relative_to(archive_root): path.read_bytes()
                for path in archive_root.rglob("*.md")
            }
            first = curate_archive(
                archive_root, feeds_dir, apply=True, now="2026-12-22T00:00:00Z"
            )
            self.assertEqual(first["flagged"], 2)
            self.assertEqual(first["annotations_written"], 2)

            second = curate_archive(archive_root, feeds_dir, apply=True)
            self.assertEqual(second["flagged"], 0)
            self.assertEqual(second["already_skipped"], 2)
            self.assertEqual(second["annotations_written"], 0)

            archive_after = {
                path.relative_to(archive_root): path.read_bytes()
                for path in archive_root.rglob("*.md")
            }
            self.assertEqual(archive_before, archive_after)

            header, records = md_archive.read_feed_index(feeds_dir / "feed-1.jsonl")
            self.assertEqual(header["kind"], "feed")
            self.assertEqual(
                len([r for r in records if r.get("kind") == "article"]), 3
            )
            annotations = [r for r in records if r.get("kind") == "annotation"]
            latest_skip = [r for r in annotations if r.get("category") == "skip"]
            self.assertEqual(len(latest_skip), 2)
            self.assertEqual(latest_skip[0]["classified_at"], "2026-12-22T00:00:00Z")
            self.assertIn("quality filter:", latest_skip[0]["summary"])
            self.assertEqual(
                len(md_archive.validate_feed_index(feeds_dir / "feed-1.jsonl")), 0
            )

    def test_curate_respects_later_non_skip_annotation_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root, feeds_dir = self._seed(tmp)
            first = curate_archive(
                archive_root, feeds_dir, apply=True, now="2026-12-22T00:00:00Z"
            )
            self.assertEqual(first["annotations_written"], 2)

            # Simulate a manual/AI override of one curated article.
            md_archive.append_feed_annotation(
                feeds_dir,
                _feed_meta(),
                {
                    "guid": "g-junk",
                    "file": "archive/2026/05/01.md",
                    "offset": md_archive.read_feed_index(
                        feeds_dir / "feed-1.jsonl"
                    )[1][0]["offset"],
                    "category": "Tech",
                    "summary": "manual restore",
                    "score": 8,
                    "classified_at": "2026-12-23T00:00:00Z",
                },
            )
            second = curate_archive(
                archive_root, feeds_dir, apply=True, now="2026-12-24T00:00:00Z"
            )
            self.assertEqual(second["annotations_written"], 0)
            self.assertEqual(second["overridden"], 1)
            _header, records = md_archive.read_feed_index(
                feeds_dir / "feed-1.jsonl"
            )
            latest = [r for r in records if r.get("kind") == "annotation"][-1]
            self.assertEqual(latest["guid"], "g-junk")
            self.assertEqual(latest["category"], "Tech")

    def test_audit_uses_prose_length_not_raw_url_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            links = "\n".join(
                f"- [very long label {index}](https://example.com/{'x' * 300})"
                for index in range(6)
            )
            records = md_archive.append_articles(
                tmp,
                [
                    (
                        _meta(guid=f"g-{index}", link=f"https://a.com/{index}", title=f"T{index}"),
                        f"Short prose. {links}\n",
                    )
                    for index in range(5)
                ],
            )
            md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
            report = audit_archive(archive_root, feeds_dir, feeds_config=None)
            self.assertEqual(report["low_yield_feed_count"], 1)
            self.assertLess(report["feeds"][0]["median_prose_chars"], 500)

    def test_audit_reports_low_yield_and_keeps_short_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            records = md_archive.append_articles(
                tmp,
                [
                    (
                        _meta(guid=f"g-{index}", link=f"https://a.com/{index}", title=f"T{index}"),
                        "Short personal note.\n",
                    )
                    for index in range(5)
                ]
                + [
                    (
                        _meta(guid="g-junk", link="https://a.com/search/", title="搜索"),
                        "\n",
                    )
                ],
            )
            md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
            report = audit_archive(archive_root, feeds_dir, feeds_config=None)
            self.assertEqual(report["records"], 6)
            self.assertEqual(report["by_reason"], {"empty_body": 1})
            self.assertEqual(report["short_notes_kept"], 5)
            self.assertEqual(report["low_yield_feed_count"], 1)
            self.assertEqual(report["feeds_with_domain_age"], 0)
            self.assertEqual(report["young_high_volume_feed_count"], 0)

    def test_audit_enriches_feed_with_whois_cache_and_review_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            records = md_archive.append_articles(
                tmp,
                [
                    (
                        _meta(
                            guid=f"g-{index}",
                            link=f"https://new.example.com/{index}",
                            title=f"T{index}",
                        ),
                        "Substantive personal article content. " * 20 + "\n",
                    )
                    for index in range(3)
                ],
            )
            feed_meta = dict(_feed_meta(), site_url="https://new.example.com")
            md_archive.append_feed_records(feeds_dir, feed_meta, records)
            created = (
                datetime.now(timezone.utc).date() - timedelta(days=30)
            ).isoformat()
            cache_path = Path(tmp) / "whois.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "v": 1,
                        "domains": {
                            "example.com": {
                                "domain": "example.com",
                                "status": "ok",
                                "created": created,
                                "source": "whois",
                                "checked_at": datetime.now(timezone.utc).strftime(
                                    "%Y-%m-%dT%H:%M:%SZ"
                                ),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            report = audit_archive(
                archive_root,
                feeds_dir,
                feeds_config=None,
                whois_cache=cache_path,
            )
            self.assertTrue(report["whois_cache_loaded"])
            self.assertEqual(report["feeds_with_domain_age"], 1)
            item = report["feeds"][0]
            self.assertEqual(item["domain"], "example.com")
            self.assertEqual(item["domain_age_days"], 30)
            self.assertEqual(report["young_high_volume_feed_count"], 1)
            self.assertEqual(
                report["young_high_volume_feeds"][0]["feed_id"], "feed-1"
            )

    def test_curate_applies_configured_title_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            records = md_archive.append_articles(
                tmp,
                [
                    (
                        _meta(
                            guid="g-title",
                            link="https://a.com/digest",
                            title="AD: Buy something",
                        ),
                        "A real body with plenty of prose. " * 20 + "\n",
                    )
                ],
            )
            md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
            summary = curate_archive(
                archive_root,
                feeds_dir,
                apply=True,
                now="2026-12-22T00:00:00Z",
                skip_titles=["Buy something"],
                skip_title_patterns=[r"^AD:"],
            )
            self.assertEqual(summary["flagged"], 1)
            self.assertEqual(summary["by_reason"], {"title_rule": 1})
            self.assertEqual(summary["annotations_written"], 1)

    def test_curate_applies_per_feed_title_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            records = md_archive.append_articles(
                tmp,
                [
                    (
                        _meta(
                            guid="g-feed-rule",
                            link="https://a.com/post",
                            title="Per-feed blocked title",
                        ),
                        "A real body with plenty of prose. " * 20 + "\n",
                    )
                ],
            )
            md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
            summary = curate_archive(
                archive_root,
                feeds_dir,
                apply=False,
                feed_title_rules={
                    _feed_meta()["feed_url"]: {
                        "skip_title_patterns": [r"^Per-feed blocked"]
                    }
                },
            )
            self.assertEqual(summary["flagged"], 1)
            self.assertEqual(summary["by_reason"], {"title_rule": 1})

    def test_audit_reports_volume_template_excerpt_and_commercial_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            records = md_archive.append_articles(
                tmp,
                [
                    (
                        _meta(
                            guid=f"g-{index}",
                            link=f"https://a.com/{index}",
                            title=f"🆕 Tool v1.{index} 更新",
                            author="",
                            published="2026-12-22T06:00:00Z",
                        ),
                        ("短正文 优惠码 " * 10) + "\n",
                    )
                    for index in range(5)
                ],
            )
            md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
            report = audit_archive(
                archive_root,
                feeds_dir,
                feeds_config=None,
                now="2026-12-22T12:00:00Z",
            )
            item = report["feeds"][0]
            self.assertEqual(item["articles_24h"], 5)
            self.assertEqual(item["articles_7d"], 5)
            self.assertEqual(item["template_ratio"], 1.0)
            self.assertEqual(item["excerpt_ratio"], 1.0)
            self.assertEqual(item["title_skeleton_sample"], 5)
            self.assertEqual(item["title_skeleton_unique"], 1)
            self.assertEqual(item["title_skeleton_ratio"], 1.0)
            self.assertEqual(item["title_skeleton_top2_ratio"], 1.0)
            self.assertEqual(item["title_skeleton_dominant"], "<E> tool v<N> 更新")
            self.assertEqual(item["commercial_articles"], 5)
            self.assertEqual(item["commercial_ratio"], 1.0)
            self.assertIn("优惠码", item["commercial_markers"])
            self.assertEqual(report["template_high_volume_feed_count"], 1)
            self.assertEqual(
                report["template_high_volume_feeds"][0]["feed_id"], "feed-1"
            )
            self.assertEqual(report["title_skeleton_feed_count"], 1)
            self.assertEqual(report["title_skeleton_feeds"][0]["feed_id"], "feed-1")

    def test_audit_title_skeleton_uses_latest_20_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_root = Path(tmp) / "archive"
            feeds_dir = Path(tmp) / "feeds"
            base = datetime(2026, 12, 1, tzinfo=timezone.utc)
            items = []
            for index in range(5):
                items.append(
                    (
                        _meta(
                            guid=f"old-{index}",
                            link=f"https://a.com/old/{index}",
                            title=f"Essay {chr(65 + index)}",
                            published=(base + timedelta(days=index)).isoformat(),
                        ),
                        "A substantial article body. " * 20 + "\n",
                    )
                )
            for index in range(20):
                items.append(
                    (
                        _meta(
                            guid=f"new-{index}",
                            link=f"https://a.com/new/{index}",
                            title=f"🆕 Tool v1.{index} · 2026-12-{index + 1:02d}",
                            published=(base + timedelta(days=10 + index)).isoformat(),
                        ),
                        "A substantial article body. " * 20 + "\n",
                    )
                )
            records = md_archive.append_articles(tmp, items)
            md_archive.append_feed_records(feeds_dir, _feed_meta(), records)
            report = audit_archive(archive_root, feeds_dir, feeds_config=None)
            item = report["feeds"][0]
            self.assertEqual(item["title_skeleton_sample"], 20)
            self.assertEqual(item["title_skeleton_unique"], 1)
            self.assertEqual(item["title_skeleton_ratio"], 1.0)
            self.assertEqual(item["title_skeleton_top2_ratio"], 1.0)
            self.assertEqual(item["title_skeleton_dominant"], "<E> tool v<N> · <DATE>")
            self.assertEqual(report["title_skeleton_feed_count"], 1)


if __name__ == "__main__":
    unittest.main()
