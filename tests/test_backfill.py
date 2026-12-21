import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from src import md_archive
from src.article_state import load_articles
from src.backfill import backfill, main


def _legacy_articles():
    return [
        {
            "guid": "g1",
            "link": "https://www.example.com/a/?utm_source=x",
            "title": "A",
            "author": "Author",
            "published": "2026-05-01T12:00:00Z",
            "cached_at": "2026-05-02T00:00:00Z",
            "feed_title": "Example Feed",
            "status": "pending",
            "content": '<p>Hello <script>alert("x")</script></p>',
            "content_length": 42,
        },
        {
            "guid": "g2",
            "link": "https://example.com/b",
            "title": "B",
            "author": "",
            "published": "2026-05-02T03:00:00Z",
            "cached_at": "2026-05-02T04:00:00Z",
            "feed_title": "Example Feed",
            "status": "classified",
            "classification": {"category": "Tech", "score": 8, "summary": "ok"},
            "content": "<p>Second body</p>",
            "content_length": 18,
        },
    ]


class BackfillTests(unittest.TestCase):
    def test_backfill_migrates_content_into_archive_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("old.json").write_text(
                json.dumps(_legacy_articles()), encoding="utf-8"
            )

            stats = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles.json"
            )

            self.assertEqual(stats["entries"], 2)
            self.assertEqual(stats["archived"], 2)
            self.assertEqual(stats["skipped_existing"], 0)

            first = Path("archive/2026/05/01.md")
            second = Path("archive/2026/05/02.md")
            self.assertTrue(first.is_file())
            self.assertTrue(second.is_file())
            self.assertNotIn(
                "<script", first.read_text(encoding="utf-8")
            )
            self.assertNotIn("alert", first.read_text(encoding="utf-8"))

            rows = load_articles("articles.json")
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertNotIn("content", row)
                self.assertNotIn("content_length", row)
                self.assertTrue(row["archive_file"].startswith("archive/"))
                self.assertIn("archive_offset", row)
                self.assertIn("archive_length", row)
                self.assertIn("archive_body_len", row)
                self.assertIn("archive_sha256", row)

            self.assertEqual(rows[0]["status"], "pending")
            self.assertEqual(rows[0]["canonical"], "example.com/a")
            self.assertEqual(rows[1]["status"], "classified")
            self.assertEqual(rows[1]["classification"]["category"], "Tech")

            feed_id = rows[0]["feed_id"]
            index_path = Path("feeds") / f"{feed_id}.jsonl"
            self.assertTrue(index_path.is_file())
            header, records = md_archive.read_feed_index(index_path)
            self.assertEqual(header["title"], "Example Feed")
            articles = [r for r in records if r.get("kind") == "article"]
            self.assertEqual(len(articles), 2)

            parsed = md_archive.read_record(
                first, articles[0]["offset"], articles[0]["length"]
            )
            self.assertIn("Hello", parsed["body"])
            self.assertNotIn("<script", parsed["body"])
            self.assertEqual(articles[0]["sha256"], rows[0]["archive_sha256"])

    def test_backfill_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("old.json").write_text(
                json.dumps(_legacy_articles()), encoding="utf-8"
            )
            backfill("old.json", root=".", feeds_dir="feeds", out="articles.json")

            archive_files = sorted(Path("archive").rglob("*.md"))
            sizes = {path: path.stat().st_size for path in archive_files}
            index_path = next(Path("feeds").glob("*.jsonl"))
            index_size = index_path.stat().st_size

            stats = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles.json"
            )

            self.assertEqual(stats["archived"], 0)
            self.assertEqual(stats["skipped_existing"], 2)
            for path in archive_files:
                self.assertEqual(path.stat().st_size, sizes[path])
            self.assertEqual(index_path.stat().st_size, index_size)

            rows = load_articles("articles.json")
            self.assertEqual(len(rows), 2)
            self.assertTrue(all("content" not in row for row in rows))
            self.assertTrue(all("archive_file" in row for row in rows))

    def test_backfill_dedups_canonical_variants_and_skips_unidentifiable(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            articles = [
                {
                    "guid": "g1",
                    "link": "https://example.com/a/?utm_source=x",
                    "title": "First",
                    "published": "2026-05-01T12:00:00Z",
                    "content": "<p>one</p>",
                },
                {
                    "guid": "g2",
                    "link": "https://www.example.com/a",
                    "title": "Duplicate",
                    "published": "2026-05-01T12:00:00Z",
                    "content": "<p>two</p>",
                },
                {"title": "No identity", "content": "<p>lost</p>"},
            ]
            Path("old.json").write_text(json.dumps(articles), encoding="utf-8")

            stats = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles.json"
            )

            self.assertEqual(stats["entries"], 1)
            self.assertEqual(stats["archived"], 1)
            records = list(md_archive.iter_records("archive/2026/05/01.md"))
            self.assertEqual(len(records), 1)
            self.assertIn("one", records[0]["body"])
            self.assertEqual(len(load_articles("articles.json")), 1)

    def test_cli_writes_out_file(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("old.json").write_text(
                json.dumps(_legacy_articles()), encoding="utf-8"
            )
            code = main(
                [
                    "--articles",
                    "old.json",
                    "--root",
                    ".",
                    "--feeds",
                    "feeds",
                    "--out",
                    "articles.json",
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue(Path("articles.json").is_file())
            self.assertTrue(Path("feeds").is_dir())
            self.assertTrue(Path("archive").is_dir())

    def test_backfill_repairs_index_from_archive_without_duplicating_body(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("old.json").write_text(
                json.dumps(_legacy_articles()), encoding="utf-8"
            )
            backfill("old.json", root=".", feeds_dir="feeds", out="articles1.json")
            archive_files = sorted(Path("archive").rglob("*.md"))
            sizes = {path: path.stat().st_size for path in archive_files}
            for path in Path("feeds").glob("*.jsonl"):
                path.unlink()

            stats = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles2.json"
            )

            self.assertEqual(stats["archived"], 0)
            self.assertEqual(stats["skipped_existing"], 2)
            self.assertEqual(stats["index_repaired"], 2)
            for path in archive_files:
                self.assertEqual(path.stat().st_size, sizes[path])
            index_path = next(Path("feeds").glob("*.jsonl"))
            self.assertEqual(md_archive.validate_feed_index(index_path), [])
            header, records = md_archive.read_feed_index(index_path)
            self.assertEqual(header["title"], "Example Feed")
            self.assertEqual(
                sorted(r["guid"] for r in records if r.get("kind") == "article"),
                ["g1", "g2"],
            )
            self.assertEqual(
                [r["guid"] for r in records if r.get("kind") == "annotation"],
                ["g2"],
            )
            rows = load_articles("articles2.json")
            self.assertTrue(all(row.get("indexed") for row in rows))
            self.assertEqual(len(list(md_archive.iter_records(archive_files[0]))), 1)
            self.assertEqual(len(list(md_archive.iter_records(archive_files[1]))), 1)

    def test_backfill_batches_feed_index_appends_per_feed(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("old.json").write_text(
                json.dumps(_legacy_articles()), encoding="utf-8"
            )
            with mock.patch.object(
                md_archive,
                "append_feed_records",
                wraps=md_archive.append_feed_records,
            ) as spy:
                stats = backfill(
                    "old.json", root=".", feeds_dir="feeds", out="articles.json"
                )

            self.assertEqual(stats["batch_appends"], 1)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(len(spy.call_args.args[2]), 2)

    def test_backfill_repairs_headerless_index_instead_of_appending_to_it(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            legacy = _legacy_articles()
            Path("old.json").write_text(json.dumps(legacy), encoding="utf-8")
            feed_id = md_archive.feed_id("", "", "Example Feed")
            feeds_dir = Path("feeds")
            feeds_dir.mkdir()
            index_path = feeds_dir / f"{feed_id}.jsonl"
            existing_record = {
                "kind": "article",
                "v": 1,
                "feed_id": feed_id,
                "file": "archive/2026/05/01.md",
                "offset": 0,
                "length": 10,
                "body_offset": 30,
                "body_len": 5,
                "sha256": "x" * 64,
                "guid": "g1",
                "link": legacy[0]["link"],
                "title": "A",
                "author": "",
                "published": "",
            }
            index_path.write_text(
                json.dumps(existing_record, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            stats = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles.json"
            )

            self.assertEqual(stats["archived"], 1)
            self.assertEqual(stats["skipped_existing"], 1)
            self.assertEqual(md_archive.validate_feed_index(index_path), [])
            header, records = md_archive.read_feed_index(index_path)
            self.assertEqual(header["kind"], "feed")
            self.assertEqual(header["feed_id"], feed_id)
            articles = [r for r in records if r.get("kind") == "article"]
            self.assertEqual(sorted(r["guid"] for r in articles), ["g1", "g2"])

    def test_backfill_duplicate_feed_titles_use_site_and_feed_id_matching(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("feeds.toml").write_text(
                "\n".join(
                    [
                        '[[category]]',
                        'name = "Dup"',
                        '[[category.feed]]',
                        'title = "Dup"',
                        'url = "https://one.example/feed.xml"',
                        'site = "https://one.example"',
                        '[[category.feed]]',
                        'title = "Dup"',
                        'url = "https://two.example/feed.xml"',
                        'site = "https://two.example"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            one_id = md_archive.feed_id(
                "https://one.example/feed.xml", "https://one.example", "Dup"
            )
            two_id = md_archive.feed_id(
                "https://two.example/feed.xml", "https://two.example", "Dup"
            )
            articles = [
                {
                    "guid": "g1",
                    "link": "https://two.example/a",
                    "title": "A",
                    "feed_title": "Dup",
                    "site_url": "https://two.example/",
                    "content": "<p>one</p>",
                },
                {
                    "guid": "g2",
                    "link": "https://two.example/b",
                    "title": "B",
                    "feed_title": "Dup",
                    "feed_id": two_id,
                    "content": "<p>two</p>",
                },
                {
                    "guid": "g3",
                    "link": "https://unknown.example/c",
                    "title": "C",
                    "feed_title": "Dup",
                    "content": "<p>ambiguous</p>",
                },
            ]
            Path("old.json").write_text(json.dumps(articles), encoding="utf-8")

            backfill("old.json", root=".", feeds_dir="feeds", out="articles.json")

            rows = {row["guid"]: row for row in load_articles("articles.json")}
            self.assertEqual(rows["g1"]["feed_id"], two_id)
            self.assertEqual(rows["g1"]["feed_url"], "https://two.example/feed.xml")
            self.assertEqual(rows["g2"]["feed_id"], two_id)
            self.assertEqual(rows["g2"]["feed_url"], "https://two.example/feed.xml")
            self.assertEqual(rows["g3"]["feed_id"], md_archive.feed_id("", "", "Dup"))
            self.assertNotEqual(rows["g3"]["feed_id"], one_id)
            self.assertFalse((Path("feeds") / f"{one_id}.jsonl").exists())
            header, _records = md_archive.read_feed_index(
                Path("feeds") / f"{two_id}.jsonl"
            )
            self.assertEqual(header["feed_url"], "https://two.example/feed.xml")

    def test_backfill_writes_missing_annotation_for_existing_indexed_article(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("old.json").write_text(
                json.dumps(_legacy_articles()), encoding="utf-8"
            )
            backfill("old.json", root=".", feeds_dir="feeds", out="articles.json")
            index_path = next(Path("feeds").glob("*.jsonl"))
            lines = index_path.read_text(encoding="utf-8").splitlines()
            kept = [
                line
                for line in lines
                if json.loads(line).get("kind") != "annotation"
            ]
            index_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
            archive_sizes = {
                path: path.stat().st_size
                for path in Path("archive").rglob("*.md")
            }

            stats = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles.json"
            )
            self.assertEqual(stats["archived"], 0)
            self.assertEqual(stats["annotations"], 1)
            _header, records = md_archive.read_feed_index(index_path)
            annotations = [r for r in records if r.get("kind") == "annotation"]
            self.assertEqual(len(annotations), 1)
            self.assertEqual(annotations[0]["guid"], "g2")
            self.assertEqual(annotations[0]["link"], "https://example.com/b")
            for path, size in archive_sizes.items():
                self.assertEqual(path.stat().st_size, size)

            before = index_path.read_bytes()
            again = backfill(
                "old.json", root=".", feeds_dir="feeds", out="articles.json"
            )
            self.assertEqual(again["annotations"], 0)
            self.assertEqual(index_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
