import html
import json
from urllib.parse import quote

from src.md_archive import append_articles, append_feed_annotation, append_feed_record
from src.render import FEED_JS, render_site


def _meta(**overrides):
    meta = {
        "guid": "guid-1",
        "feed_id": "feed-1",
        "feed_url": "https://example.com/feed.xml",
        "site_url": "https://example.com",
        "link": "https://example.com/a",
        "title": "Safe & Sound",
        "author": "Ada",
        "published": "2026-05-01T10:00:00Z",
        "fetched_at": "2026-05-01T11:00:00Z",
    }
    meta.update(overrides)
    return meta


def _feed_meta(**overrides):
    meta = {
        "feed_id": "feed-1",
        "feed_url": "https://example.com/feed.xml",
        "site_url": "https://example.com",
        "title": "Example Feed",
    }
    meta.update(overrides)
    return meta


def _build_archive(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(),
                "# Heading\n\nBody **bold** and [link](https://example.com/x).\n",
            ),
            (
                _meta(
                    guid="guid-2",
                    link="https://example.com/b",
                    title='<script>alert("x")</script>Evil & Co',
                    published="2026-05-01T12:00:00Z",
                ),
                "Hello\n\n<script>alert('bad')</script>\n\n"
                '<a href="javascript:alert(1)">click</a>\n',
            ),
        ],
    )
    feeds = tmp_path / "feeds"
    for record in records:
        append_feed_record(str(feeds), _feed_meta(), record)

    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "guid-2",
            "file": records[1]["file"],
            "offset": records[1]["offset"],
            "category": "Tech",
            "summary": "Older summary",
            "score": 3,
            "classified_at": "2026-05-02T00:00:00Z",
        },
    )
    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "guid-2",
            "file": records[1]["file"],
            "offset": records[1]["offset"],
            "category": "Insight",
            "summary": "Latest <b>summary</b> & more",
            "score": 9,
            "classified_at": "2026-05-03T00:00:00Z",
        },
    )
    return records


def test_render_site_pages_json_feed_and_safety(tmp_path):
    records = _build_archive(tmp_path)
    site = tmp_path / "_site"
    summary = render_site(site, tmp_path / "archive", tmp_path / "feeds")

    assert summary == {"days": 1, "articles": 2, "feeds": 1}

    daily_path = site / "2026" / "05" / "01.html"
    index_path = site / "index.html"
    feed_path = site / "feeds" / "feed-1.html"
    json_path = site / "feeds" / "feed-1.json"
    script_path = site / "assets" / "feed.js"
    md_path = site / "archive" / "2026" / "05" / "01.md"
    assert daily_path.is_file()
    assert index_path.is_file()
    assert feed_path.is_file()
    assert json_path.is_file()
    assert script_path.is_file()
    assert "Range" in script_path.read_text(encoding="utf-8")
    assert md_path.read_bytes() == (
        tmp_path / "archive" / "2026" / "05" / "01.md"
    ).read_bytes()

    daily = daily_path.read_text(encoding="utf-8")
    assert 'id="guid-1"' in daily
    assert 'id="guid-2"' in daily
    assert "&lt;script&gt;" in daily
    # Article content never contributes a script tag: the only one on the
    # page is the site's own asset.
    assert daily.count("<script") == 1
    assert '<script src="../../assets/site.js" defer></script>' in daily
    assert "javascript:alert" not in daily
    assert "<strong>bold</strong>" in daily
    assert "https://example.com/a" in daily
    assert "https://example.com/b" in daily
    assert "Example Feed" in daily

    index = index_path.read_text(encoding="utf-8")
    assert "2026/05/01.html" in index
    assert "feeds/feed-1.html" in index
    assert "feeds/feed-1.json" in index
    assert "Example Feed" in index

    feed_page = feed_path.read_text(encoding="utf-8")
    assert 'data-feed-json="feed-1.json"' in feed_page
    assert "../assets/feed.js" in feed_page
    assert "Example Feed" in feed_page
    assert "<strong>bold</strong>" not in feed_page
    assert "Hello" not in feed_page

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["version"] == "https://jsonfeed.org/version/1.1"
    assert data["title"] == "Example Feed"
    assert data["home_page_url"] == "https://example.com"
    assert data["feed_url"] == "../feeds/feed-1.json"
    assert len(data["items"]) == 2

    items = {item["id"]: item for item in data["items"]}
    assert set(items) == {"guid-1", "guid-2"}
    assert items["guid-1"]["url"] == "https://example.com/a"
    assert items["guid-1"]["date_published"] == "2026-05-01T10:00:00Z"
    assert "content_html" not in items["guid-1"]
    assert items["guid-1"]["content_text"] == "Safe & Sound"
    assert items["guid-2"]["url"] == "https://example.com/b"
    assert items["guid-2"]["title"] == "Evil & Co"
    assert items["guid-2"]["summary"] == "Latest summary & more"
    assert "content_html" not in items["guid-2"]
    assert items["guid-2"]["content_text"] == "Latest summary & more"
    assert items["guid-2"]["tags"] == ["Insight"]
    assert items["guid-2"]["_score"] == 9
    assert items["guid-2"]["_daily_url"].startswith("../2026/05/01.html#")

    archive_ref = items["guid-1"]["_archive"]
    assert archive_ref["file"] == "archive/2026/05/01.md"
    assert archive_ref["offset"] == records[0]["offset"]
    assert archive_ref["length"] == records[0]["length"]
    assert archive_ref["body_offset"] == records[0]["body_offset"]
    assert archive_ref["body_len"] == records[0]["body_len"]
    assert archive_ref["sha256"] == records[0]["sha256"]

    json_text = json_path.read_text(encoding="utf-8")
    assert "<strong>bold</strong>" not in json_text
    assert "Hello" not in json_text
    assert "<script" not in json_text.lower()

    # The feed records point back to the exact archived offsets.
    assert records[0]["offset"] != records[1]["offset"]
    assert records[1]["file"] == "archive/2026/05/01.md"


def test_daily_page_folds_articles_behind_details(tmp_path):
    _build_archive(tmp_path)
    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")

    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")

    # Every article is a foldable block; the anchor still points at it.
    assert '<details class="article foldable" id="guid-1">' in daily
    assert '<details class="article foldable" id="guid-2">' in daily
    assert "<article" not in daily

    # The title is the summary, the body is folded away below it. The title
    # itself is plain text: a link inside <summary> would navigate instead of
    # unfolding the entry.
    assert "<summary>" in daily
    assert '<h2 class="title">Safe &amp; Sound</h2>' in daily
    assert '<a href="https://example.com/a">Original</a>' in daily
    assert daily.index("<summary>") < daily.index('<div class="body">')
    assert '<div class="body">' in daily
    assert "<strong>bold</strong>" in daily

    # Fold controls stay hidden until site.js takes over.
    assert '<div class="toolbar" id="fold-controls" hidden>' in daily
    assert '<script src="../../assets/site.js" defer></script>' in daily

    site_js = (site / "assets" / "site.js").read_text(encoding="utf-8")
    assert "data-fold" in site_js
    assert "openFromHash" in site_js


def test_feed_page_folds_entries_and_loads_body_on_expand(tmp_path):
    _build_archive(tmp_path)
    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")

    feed_page = (site / "feeds" / "feed-1.html").read_text(encoding="utf-8")
    assert '<div class="toolbar" id="fold-controls" hidden>' in feed_page
    assert '<script src="../assets/site.js" defer></script>' in feed_page

    feed_js = (site / "assets" / "feed.js").read_text(encoding="utf-8")
    assert 'node("details", "item foldable")' in feed_js
    assert 'details.addEventListener("toggle"' in feed_js
    # Bodies are no longer preloaded while scrolling past a collapsed entry.
    assert "IntersectionObserver" not in feed_js


def test_render_is_deterministic(tmp_path):
    _build_archive(tmp_path)
    site = tmp_path / "_site"

    render_site(site, tmp_path / "archive", tmp_path / "feeds")
    first = {
        path.relative_to(site).as_posix(): path.read_bytes()
        for path in sorted(site.rglob("*"))
        if path.is_file()
    }

    render_site(site, tmp_path / "archive", tmp_path / "feeds")
    second = {
        path.relative_to(site).as_posix(): path.read_bytes()
        for path in sorted(site.rglob("*"))
        if path.is_file()
    }

    assert first == second


def test_empty_archive_produces_valid_index(tmp_path):
    site = tmp_path / "_site"
    summary = render_site(site, tmp_path / "missing-archive", tmp_path / "missing-feeds")

    assert summary == {"days": 0, "articles": 0, "feeds": 0}
    index = (site / "index.html").read_text(encoding="utf-8")
    assert index.startswith("<!DOCTYPE html>")
    assert "<title>Markdown Archive</title>" in index
    assert "No archived articles yet." in index
    assert "No feed indexes yet." in index
    assert index.rstrip().endswith("</html>")
    assert "<script" not in index.lower()


def test_feed_config_overlays_current_title_and_site(tmp_path):
    _build_archive(tmp_path)
    config = tmp_path / "feeds.toml"
    config.write_text(
        '[[category]]\n'
        'name = "Test"\n'
        "\n"
        "[[category.feed]]\n"
        'title = "Renamed Feed"\n'
        'url = "https://example.com/feed.xml"\n'
        'site = "https://new.example.org"\n',
        encoding="utf-8",
    )
    jsonl_path = tmp_path / "feeds" / "feed-1.jsonl"
    original_jsonl = jsonl_path.read_bytes()

    site = tmp_path / "_site_with_config"
    render_site(
        site,
        tmp_path / "archive",
        tmp_path / "feeds",
        feed_config=config,
    )

    # Rendering never rewrites the append-only JSONL header.
    assert jsonl_path.read_bytes() == original_jsonl

    index = (site / "index.html").read_text(encoding="utf-8")
    assert "Renamed Feed" in index
    assert "Example Feed" not in index

    feed_page = (site / "feeds" / "feed-1.html").read_text(encoding="utf-8")
    assert "<title>Renamed Feed</title>" in feed_page
    assert 'href="https://new.example.org"' in feed_page
    assert "Example Feed" not in feed_page

    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")
    assert "Renamed Feed" in daily
    assert "Example Feed" not in daily
    assert 'href="../../feeds/feed-1.html"' in daily

    data = json.loads((site / "feeds" / "feed-1.json").read_text(encoding="utf-8"))
    assert data["title"] == "Renamed Feed"
    assert data["home_page_url"] == "https://new.example.org"
    assert data["feed_url"] == "../feeds/feed-1.json"

    # Without a feed config the archived header remains authoritative.
    plain_site = tmp_path / "_site_without_config"
    render_site(plain_site, tmp_path / "archive", tmp_path / "feeds")

    plain_index = (plain_site / "index.html").read_text(encoding="utf-8")
    assert "Example Feed" in plain_index
    assert "Renamed Feed" not in plain_index

    plain_data = json.loads(
        (plain_site / "feeds" / "feed-1.json").read_text(encoding="utf-8")
    )
    assert plain_data["title"] == "Example Feed"
    assert plain_data["home_page_url"] == "https://example.com"
    assert jsonl_path.read_bytes() == original_jsonl


def test_skip_annotation_hides_article_from_daily_and_feed(tmp_path):
    records = _build_archive(tmp_path)
    feeds = tmp_path / "feeds"
    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "guid-1",
            "file": records[0]["file"],
            "offset": records[0]["offset"],
            "category": " Skip ",
            "summary": "Hidden summary",
            "score": 1,
            "classified_at": "2026-05-04T00:00:00Z",
        },
    )

    site = tmp_path / "_site_skip"
    summary = render_site(site, tmp_path / "archive", tmp_path / "feeds")

    assert summary == {"days": 1, "articles": 1, "feeds": 1}
    index = (site / "index.html").read_text(encoding="utf-8")
    assert "1 article" in index

    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")
    assert 'id="guid-1"' not in daily
    assert "Safe &amp; Sound" not in daily
    assert 'id="guid-2"' in daily
    assert "Evil &amp; Co" in daily

    data = json.loads((site / "feeds" / "feed-1.json").read_text(encoding="utf-8"))
    assert {item["id"] for item in data["items"]} == {"guid-2"}

    # The published Markdown copy must not leak the skipped record either.
    md_text = (site / "archive" / "2026" / "05" / "01.md").read_text(
        encoding="utf-8"
    )
    assert "guid-1" not in md_text
    assert "Safe & Sound" not in md_text
    assert "guid-2" in md_text

    # Offsets in the JSON Feed are translated to the filtered Markdown file.
    item = data["items"][0]
    md_bytes = (site / "archive" / "2026" / "05" / "01.md").read_bytes()
    ref = item["_archive"]
    body = md_bytes[ref["body_offset"] : ref["body_offset"] + ref["body_len"]]
    assert b"Hello" in body

    # A newer annotation can make the article visible again.
    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "guid-1",
            "file": records[0]["file"],
            "offset": records[0]["offset"],
            "category": "Tech",
            "summary": "Visible again",
            "score": 8,
            "classified_at": "2026-05-05T00:00:00Z",
        },
    )

    visible_site = tmp_path / "_site_visible"
    visible_summary = render_site(
        visible_site, tmp_path / "archive", tmp_path / "feeds"
    )
    assert visible_summary == {"days": 1, "articles": 2, "feeds": 1}

    visible_daily = (visible_site / "2026" / "05" / "01.html").read_text(
        encoding="utf-8"
    )
    assert 'id="guid-1"' in visible_daily
    assert "Safe &amp; Sound" in visible_daily

    visible_data = json.loads(
        (visible_site / "feeds" / "feed-1.json").read_text(encoding="utf-8")
    )
    assert {item["id"] for item in visible_data["items"]} == {"guid-1", "guid-2"}


def test_feed_urls_use_base_url_for_feed_document(tmp_path):
    _build_archive(tmp_path)
    site = tmp_path / "_site"
    render_site(
        site,
        tmp_path / "archive",
        tmp_path / "feeds",
        base_url="https://aggregator.example/",
    )

    data = json.loads((site / "feeds" / "feed-1.json").read_text(encoding="utf-8"))
    # home_page_url stays the source site; feed_url points at the aggregator.
    assert data["home_page_url"] == "https://example.com"
    assert data["feed_url"] == "https://aggregator.example/feeds/feed-1.json"


def test_guidless_record_anchor_matches_json_item_id(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(guid="", link="https://example.com/no-guid", title="No GUID"),
                "# No guid\n\nBody text.\n",
            )
        ],
    )
    feeds = tmp_path / "feeds"
    append_feed_record(str(feeds), _feed_meta(), records[0])

    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")

    anchor = f"article-{records[0]['offset']}"
    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")
    assert f'id="{anchor}"' in daily

    data = json.loads((site / "feeds" / "feed-1.json").read_text(encoding="utf-8"))
    assert data["items"][0]["id"] == anchor
    assert data["items"][0]["_daily_url"].endswith(f"#{anchor}")


def test_guidless_skip_annotation_hides_daily_archive_and_json_feed(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(guid="", link="https://example.com/guidless", title="Guidless item"),
                "# Guidless\n\nSecret guidless body.\n",
            )
        ],
    )
    feeds = tmp_path / "feeds"
    append_feed_record(str(feeds), _feed_meta(), records[0])
    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "",
            "file": records[0]["file"],
            "offset": records[0]["offset"],
            "category": "Skip",
            "summary": "Should not appear",
            "score": 0,
            "classified_at": "2026-05-04T00:00:00Z",
        },
    )

    site = tmp_path / "_site"
    summary = render_site(site, tmp_path / "archive", tmp_path / "feeds")
    assert summary == {"days": 1, "articles": 0, "feeds": 1}

    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")
    assert "Guidless item" not in daily
    assert "Secret guidless body" not in daily
    assert f'id="article-{records[0]["offset"]}"' not in daily

    raw_copy = (site / "archive" / "2026" / "05" / "01.md").read_text(
        encoding="utf-8"
    )
    assert "Guidless item" not in raw_copy
    assert "Secret guidless body" not in raw_copy

    data = json.loads((site / "feeds" / "feed-1.json").read_text(encoding="utf-8"))
    assert data["items"] == []


def test_guidless_annotation_without_offset_falls_back_to_file_and_feed(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(guid="", link="https://example.com/one", title="One"),
                "Body one.\n",
            ),
            (
                _meta(guid="", link="https://example.com/two", title="Two"),
                "Body two.\n",
            ),
        ],
    )
    feeds = tmp_path / "feeds"
    for record in records:
        append_feed_record(str(feeds), _feed_meta(), record)
    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "",
            "file": records[0]["file"],
            "offset": None,
            "category": "Skip",
            "classified_at": "2026-05-04T00:00:00Z",
        },
    )

    site = tmp_path / "_site"
    summary = render_site(site, tmp_path / "archive", tmp_path / "feeds")
    assert summary == {"days": 1, "articles": 0, "feeds": 1}


def test_skip_in_one_feed_does_not_hide_same_guid_in_another(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(
                    guid="shared-guid",
                    feed_id="feed-1",
                    link="https://example.com/one",
                    title="Feed one version",
                ),
                "Feed one body.\n",
            ),
            (
                _meta(
                    guid="shared-guid",
                    feed_id="feed-2",
                    feed_url="https://other.example/feed.xml",
                    site_url="https://other.example",
                    link="https://other.example/two",
                    title="Feed two version",
                ),
                "Feed two body.\n",
            ),
        ],
    )
    feeds = tmp_path / "feeds"
    feed_one = _feed_meta(
        feed_id="feed-1",
        feed_url="https://example.com/feed.xml",
        site_url="https://example.com",
        title="Feed One",
    )
    feed_two = _feed_meta(
        feed_id="feed-2",
        feed_url="https://other.example/feed.xml",
        site_url="https://other.example",
        title="Feed Two",
    )
    append_feed_record(str(feeds), feed_one, records[0])
    append_feed_record(str(feeds), feed_two, records[1])
    append_feed_annotation(
        str(feeds),
        feed_one,
        {
            "guid": "shared-guid",
            "file": records[0]["file"],
            "offset": records[0]["offset"],
            "category": "Skip",
            "classified_at": "2026-05-04T00:00:00Z",
        },
    )

    site = tmp_path / "_site"
    summary = render_site(site, tmp_path / "archive", tmp_path / "feeds")
    assert summary == {"days": 1, "articles": 1, "feeds": 2}

    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")
    assert "Feed one version" not in daily
    assert "Feed one body" not in daily
    assert "Feed two version" in daily
    assert daily.count('id="shared-guid"') == 1

    raw_copy = (site / "archive" / "2026" / "05" / "01.md").read_text(
        encoding="utf-8"
    )
    assert "Feed one body" not in raw_copy
    assert "Feed two body" in raw_copy

    feed_one_data = json.loads(
        (site / "feeds" / "feed-1.json").read_text(encoding="utf-8")
    )
    feed_two_data = json.loads(
        (site / "feeds" / "feed-2.json").read_text(encoding="utf-8")
    )
    assert feed_one_data["items"] == []
    assert {item["id"] for item in feed_two_data["items"]} == {"shared-guid"}


def test_plain_text_removes_entity_encoded_markup_from_json_feed(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(
                    guid="guid-encoded",
                    title=(
                        "2 &lt; 3 &amp; &lt;b&gt;bold&lt;/b&gt; "
                        "&lt;script&gt;alert(1)&lt;/script&gt;done"
                    ),
                ),
                "Body.\n",
            )
        ],
    )
    feeds = tmp_path / "feeds"
    append_feed_record(str(feeds), _feed_meta(), records[0])
    append_feed_annotation(
        str(feeds),
        _feed_meta(),
        {
            "guid": "guid-encoded",
            "file": records[0]["file"],
            "offset": records[0]["offset"],
            "category": "&lt;b&gt;Tech&lt;/b&gt;",
            "summary": (
                "&lt;b&gt;Summary&lt;/b&gt; "
                "&lt;script&gt;bad()&lt;/script&gt;ok"
            ),
            "score": 5,
            "classified_at": "2026-05-04T00:00:00Z",
        },
    )

    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")
    json_path = site / "feeds" / "feed-1.json"
    data = json.loads(json_path.read_text(encoding="utf-8"))
    item = data["items"][0]
    assert item["title"] == "2 < 3 & bold done"
    assert item["summary"] == "Summary ok"
    assert item["content_text"] == "Summary ok"
    assert item["tags"] == ["Tech"]
    for value in (item["title"], item["summary"], item["content_text"]):
        assert "<script" not in value.lower()
        assert "<b>" not in value
        assert "</" not in value
    json_text = json_path.read_text(encoding="utf-8").lower()
    assert "<script" not in json_text
    assert "<b>" not in json_text


def test_item_id_matches_anchor_for_guid_with_special_characters(tmp_path):
    guid = 'guid&<>"\'\u00e9'
    records = append_articles(
        str(tmp_path),
        [(_meta(guid=guid, title="Special", link=""), "Body.\n")],
    )
    feeds = tmp_path / "feeds"
    append_feed_record(str(feeds), _feed_meta(), records[0])

    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")

    daily = (site / "2026" / "05" / "01.html").read_text(encoding="utf-8")
    assert f'id="{html.escape(guid, quote=True)}"' in daily

    data = json.loads((site / "feeds" / "feed-1.json").read_text(encoding="utf-8"))
    item = data["items"][0]
    assert item["id"] == guid
    assert item["_daily_url"].endswith("#" + quote(guid, safe=""))
    # Without base_url, relative URLs are not emitted as JSON Feed item urls.
    assert "url" not in item


def test_json_feed_item_urls_require_absolute_or_base_url(tmp_path):
    records = append_articles(
        str(tmp_path),
        [
            (
                _meta(
                    guid="abs",
                    link="https://example.com/abs",
                    title="Absolute",
                    published="2026-05-01T10:00:00Z",
                ),
                "Body abs.\n",
            ),
            (
                _meta(
                    guid="rel",
                    link="posts/relative",
                    title="Relative",
                    published="2026-05-01T11:00:00Z",
                ),
                "Body rel.\n",
            ),
            (
                _meta(
                    guid="nolink",
                    link="",
                    title="No link",
                    published="2026-05-01T12:00:00Z",
                ),
                "Body nolink.\n",
            ),
        ],
    )
    feeds = tmp_path / "feeds"
    for record in records:
        append_feed_record(str(feeds), _feed_meta(), record)

    plain_site = tmp_path / "_site_plain"
    render_site(plain_site, tmp_path / "archive", tmp_path / "feeds")
    plain_items = {
        item["id"]: item
        for item in json.loads(
            (plain_site / "feeds" / "feed-1.json").read_text(encoding="utf-8")
        )["items"]
    }
    assert plain_items["abs"]["url"] == "https://example.com/abs"
    assert "url" not in plain_items["rel"]
    assert "url" not in plain_items["nolink"]

    base_site = tmp_path / "_site_base"
    render_site(
        base_site,
        tmp_path / "archive",
        tmp_path / "feeds",
        base_url="https://aggregator.example/",
    )
    base_items = {
        item["id"]: item
        for item in json.loads(
            (base_site / "feeds" / "feed-1.json").read_text(encoding="utf-8")
        )["items"]
    }
    assert base_items["abs"]["url"] == "https://example.com/abs"
    assert base_items["rel"]["url"] == "https://aggregator.example/posts/relative"
    assert base_items["nolink"]["url"].startswith(
        "https://aggregator.example/2026/05/01.html#"
    )


def test_feed_js_range_fetch_reuses_full_response_and_validates_checksum(tmp_path):
    _build_archive(tmp_path)
    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")
    feed_js = (site / "assets" / "feed.js").read_text(encoding="utf-8")
    assert feed_js == FEED_JS

    start = feed_js.index("const fetchBytes =")
    end = feed_js.index("const fetchFullSlice =", start)
    fetch_bytes = feed_js[start:end]

    assert "response.status === 206" in fetch_bytes
    assert "Content-Range" in fetch_bytes
    # One Range request plus at most one full-file request after a 416. A 200
    # response is sliced directly instead of fetching the archive again.
    assert fetch_bytes.count("fetch(url") == 2
    assert "await (await fetch(url))" not in fetch_bytes
    assert "response.arrayBuffer()" in fetch_bytes
    assert "fetchFullSlice(url" in feed_js
    assert "archive checksum mismatch" in feed_js
    assert feed_js.count("bytes = await fetchFullSlice(url") == 1


def test_site_cleaning_removes_stale_outputs_but_keeps_unrelated_files(tmp_path):
    _build_archive(tmp_path)
    site = tmp_path / "_site"
    render_site(site, tmp_path / "archive", tmp_path / "feeds")

    # Simulate stale generated output from an older render plus unrelated files.
    stale_year = site / "2025" / "12" / "31.html"
    stale_year.parent.mkdir(parents=True, exist_ok=True)
    stale_year.write_text("stale day", encoding="utf-8")
    (site / "feeds" / "old-feed.html").write_text("stale feed", encoding="utf-8")
    (site / "feeds" / "old-feed.json").write_text("stale json", encoding="utf-8")
    stale_md = site / "archive" / "2025" / "12" / "31.md"
    stale_md.parent.mkdir(parents=True, exist_ok=True)
    stale_md.write_text("stale markdown", encoding="utf-8")
    (site / "assets" / "stale.js").write_text("stale script", encoding="utf-8")
    (site / "health.json").write_text('{"ok": true}\n', encoding="utf-8")
    (site / "notes.txt").write_text("keep me\n", encoding="utf-8")

    render_site(site, tmp_path / "archive", tmp_path / "feeds")

    assert not (site / "2025").exists()
    assert not (site / "feeds" / "old-feed.html").exists()
    assert not (site / "feeds" / "old-feed.json").exists()
    assert not (site / "archive" / "2025").exists()
    assert not (site / "assets" / "stale.js").exists()
    assert (site / "health.json").read_text(encoding="utf-8") == '{"ok": true}\n'
    assert (site / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert (site / "index.html").is_file()
    assert (site / "feeds" / "feed-1.json").is_file()
    assert (site / "assets" / "feed.js").is_file()
