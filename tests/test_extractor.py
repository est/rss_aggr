from unittest.mock import patch

import requests

from src import extractor


class _FakeResponse:
    def __init__(
        self,
        body: bytes = b"",
        content_type: str | None = "text/html; charset=utf-8",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ):
        self.content = body
        self.headers = {}
        if content_type is not None:
            self.headers["Content-Type"] = content_type
        if headers:
            self.headers.update(headers)
        self.status_code = status
        self.ok = 200 <= status < 400
        self.encoding = "utf-8"
        self.closed = False
        self.bytes_read = 0

    def iter_content(self, chunk_size=64 * 1024):
        for index in range(0, len(self.content), chunk_size):
            chunk = self.content[index : index + chunk_size]
            self.bytes_read += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


def test_extract_rejects_non_public_url():
    with patch("src.extractor.requests.get") as get:
        assert extractor.extract_article_text("file:///etc/passwd") == ""
        assert extractor.extract_article_text("http://127.0.0.1/private") == ""
        assert extractor.extract_article_text("http://127.1/private") == ""
        get.assert_not_called()


def test_extract_returns_empty_for_network_error():
    with patch(
        "src.extractor.requests.get",
        side_effect=requests.ConnectionError("boom"),
    ):
        assert extractor.extract_article_text("https://example.com/post") == ""


def test_extract_returns_empty_for_non_html_response():
    response = _FakeResponse(b"%PDF-1.4", content_type="application/pdf")
    with patch("src.extractor.requests.get", return_value=response):
        assert extractor.extract_article_text("https://example.com/post") == ""


def test_extract_returns_markdown_text():
    html = b"<html><body><article><p>Hello world</p></article></body></html>"
    response = _FakeResponse(html)
    with patch("src.extractor.requests.get", return_value=response):
        with patch(
            "trafilatura.extract",
            return_value="# Hello\n\nworld " + "x" * 60,
        ) as extract:
            text = extractor.extract_article_text("https://example.com/post")
    assert text.startswith("# Hello\n\nworld")
    assert extract.called
    assert response.closed is True


def test_extract_falls_back_when_trafilatura_is_too_short():
    html = b"<html><body><article><p>Hi</p></article></body></html>"
    response = _FakeResponse(html)
    with patch("src.extractor.requests.get", return_value=response):
        with patch("trafilatura.extract", return_value="Hi"):
            assert extractor.extract_article_text("https://example.com/post") == ""


def test_extract_caps_text_length():
    html = b"<html><body><article><p>Long text</p></article></body></html>"
    response = _FakeResponse(html)
    with patch("src.extractor.requests.get", return_value=response):
        with patch("trafilatura.extract", return_value="x" * 1000):
            text = extractor.extract_article_text(
                "https://example.com/post", max_chars=100
            )
    assert len(text) <= 100 + 4
    assert text.endswith("…")


def test_extract_rejects_redirect_to_internal_host_without_following():
    redirect = _FakeResponse(
        content_type=None,
        status=302,
        headers={"Location": "http://127.0.0.1/secret"},
    )
    with patch("src.extractor.requests.get", return_value=redirect) as get:
        assert extractor.extract_article_text("https://example.com/post") == ""
    assert get.call_count == 1
    assert get.call_args.kwargs.get("allow_redirects") is False
    assert redirect.closed is True


def test_extract_follows_safe_redirects_manually_and_validates_targets():
    redirect = _FakeResponse(
        content_type=None,
        status=301,
        headers={"Location": "/final"},
    )
    final = _FakeResponse(b"<html><body><article><p>Hello</p></article></body></html>")
    with patch("src.extractor.requests.get", side_effect=[redirect, final]) as get:
        with patch("trafilatura.extract", return_value="# Hello\n\n" + "x" * 60):
            text = extractor.extract_article_text("https://example.com/start")
    assert text.startswith("# Hello")
    assert get.call_count == 2
    assert get.call_args_list[0].args[0] == "https://example.com/start"
    assert get.call_args_list[1].args[0] == "https://example.com/final"
    assert all(call.kwargs.get("allow_redirects") is False for call in get.call_args_list)
    assert redirect.closed is True
    assert final.closed is True


def test_extract_rejects_redirect_without_location_or_too_many_hops():
    missing = _FakeResponse(content_type=None, status=302)
    with patch("src.extractor.requests.get", return_value=missing):
        assert extractor.extract_article_text("https://example.com/post") == ""
    assert missing.closed is True

    chain = [
        _FakeResponse(
            content_type=None,
            status=302,
            headers={"Location": "https://example.com/next"},
        )
        for _ in range(extractor.MAX_REDIRECTS + 1)
    ]
    with patch("src.extractor.requests.get", side_effect=chain) as get:
        assert extractor.extract_article_text("https://example.com/post") == ""
    assert get.call_count == extractor.MAX_REDIRECTS + 1
    assert all(response.closed for response in chain)


def test_extract_caps_bytes_read():
    html = b"<html><body><p>" + b"a" * 1000 + b"</p></body></html>"
    response = _FakeResponse(html)
    seen: list[str] = []

    def _capture(page_html, **_kwargs):
        seen.append(page_html)
        return "extracted text " * 10

    with patch("src.extractor.requests.get", return_value=response):
        with patch.object(extractor, "MAX_BYTES", 64):
            with patch("trafilatura.extract", side_effect=_capture):
                text = extractor.extract_article_text("https://example.com/post")
    assert text
    assert len(seen) == 1
    assert len(seen[0].encode("utf-8")) <= 64
    assert response.closed is True


def test_extract_decodes_quoted_charset_and_utf16_pages():
    html = "<html><body><article><p>中文正文内容</p></article></body></html>"
    response = _FakeResponse(
        html.encode("gbk"), content_type='text/html; charset="gbk"'
    )
    seen: list[str] = []
    with patch("src.extractor.requests.get", return_value=response):
        with patch(
            "trafilatura.extract",
            side_effect=lambda page, **_kw: (seen.append(page), "中文正文内容" * 10)[1],
        ):
            assert extractor.extract_article_text("https://example.com/post")
    assert "中文正文内容" in seen[0]

    utf16 = _FakeResponse(
        html.encode("utf-16"), content_type="text/html; charset=utf-16"
    )
    seen.clear()
    with patch("src.extractor.requests.get", return_value=utf16):
        with patch(
            "trafilatura.extract",
            side_effect=lambda page, **_kw: (seen.append(page), "中文正文内容" * 10)[1],
        ):
            assert extractor.extract_article_text("https://example.com/post")
    assert "中文正文内容" in seen[0]


def test_extract_scrubs_extracted_markdown_links_and_markup():
    html = b"<html><body><article><p>Hello</p></article></body></html>"
    response = _FakeResponse(html)
    malicious = (
        "[click](javascript:alert(1)) "
        '<img src=x onerror="alert(2)"> '
        + "lorem ipsum " * 10
    )
    with patch("src.extractor.requests.get", return_value=response):
        with patch("trafilatura.extract", return_value=malicious):
            text = extractor.extract_article_text("https://example.com/post")
    assert "javascript:" not in text.lower()
    assert "<img" not in text.lower()
    assert "&lt;img" in text
    assert "[click](#)" in text
