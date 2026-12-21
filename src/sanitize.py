"""Sanitize untrusted feed HTML and convert it to durable Markdown.

Feed HTML is hostile input: it may contain scripts, forms, event handlers,
``javascript:`` URLs, tracking pixels, broken markup and non-UTF-8 leftovers.
This module strips all of that before handing the result to ``html2text``, so
the archived Markdown is safe to render later and stable across runs.
"""
from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from urllib.parse import unquote

import bleach
import html2text

# Tags that carry normal article content and are safe to keep.
ALLOWED_TAGS = [
    "p",
    "br",
    "strong",
    "b",
    "em",
    "i",
    "code",
    "pre",
    "blockquote",
    "ul",
    "ol",
    "li",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "a",
    "img",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "hr",
    "sup",
    "sub",
    "del",
    "ins",
]

ALLOWED_ATTRIBUTES = {
    "a": ["href", "title"],
    "img": ["src", "alt", "title", "width", "height"],
    "th": ["align", "colspan", "rowspan"],
    "td": ["align", "colspan", "rowspan"],
}

# Only web/mail links survive. This also rejects javascript:, data:, vbscript:
# and file: URLs because bleach validates the protocol of every URL attribute.
ALLOWED_PROTOCOLS = ["http", "https", "mailto"]

# Elements whose complete contents are never article text.
_DROP_BLOCKS = (
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "form",
    "noscript",
    "template",
    "svg",
    "math",
    "button",
)

# Separate elements that are unambiguously non-content and self-closing-ish.
_DROP_TAGS = ("input", "link", "meta", "base")

_DROP_BLOCK_RE = re.compile(
    r"<(?P<tag>" + "|".join(_DROP_BLOCKS) + r")\b[^>]*>.*?</(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)
# An unclosed <script>/<style> is treated as running to the end of the input;
# leaving its body behind would embed executable-looking text in the Markdown.
_DROP_UNCLOSED_RE = re.compile(
    r"<(script|style)\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL
)
_DROP_OPEN_RE = re.compile(
    r"</?(?:" + "|".join(_DROP_BLOCKS) + r")\b[^>]*>", re.IGNORECASE
)
_DROP_TAG_RE = re.compile(
    r"</?(?:" + "|".join(_DROP_TAGS) + r")\b[^>]*>", re.IGNORECASE
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_UNCLOSED_COMMENT_RE = re.compile(r"<!--.*\Z", re.DOTALL)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_DIMENSION_RE = re.compile(r"\b(?:width|height)\s*=\s*[\"']?(\d+)", re.IGNORECASE)
_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.IGNORECASE
)
_CRLF_RE = re.compile(r"\r\n?")
_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
# Defense in depth: even if html2text turned escaped code into raw markup, the
# archived Markdown must never contain an executable element.
_DANGEROUS_MARKUP_RE = re.compile(
    r"<\s*/?\s*(?:script|style|iframe|object|embed|form|input|button"
    r"|svg|math|template|noscript|link|meta|base)\b",
    re.IGNORECASE,
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_CONTROL_RE = re.compile(r"[\x00-\x20\x7f]+")
# CommonMark backslash escapes in link destinations.
_MARKDOWN_ESCAPE_RE = re.compile(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~])")
_DANGEROUS_SCHEME_RE = re.compile(r"^(?:javascript|vbscript|data|file):", re.IGNORECASE)
# Reference definitions: up to 3 leading spaces, ``[label]:``, then the rest.
_REF_DEF_RE = re.compile(
    r"^(?P<prefix>[ \t]{0,3}\[(?:[^\]\\\n]|\\.)+\]:)(?P<rest>.*)$"
)
_AUTOLINK_RE = re.compile(r"<([^<>\s]+)>")
# Raw HTML tags other than autolinks (which contain a colon in the scheme).
_RAW_HTML_TAG_RE = re.compile(
    r"</?[A-Za-z][A-Za-z0-9-]*(?=[\s/>]|\Z)[^<>\n]*(?:>|$)", re.MULTILINE
)
_DANGEROUS_ATTR_RE = re.compile(
    r"""(?ix)
    (?P<prefix>\b(?:href|src|action|formaction|xlink:href)\s*=\s*)
    (?:
        "(?P<dq>[^"]*)"
      | '(?P<sq>[^']*)'
      | (?P<uq>[^\s"'=<>`]+)
    )
    """
)
_LEFTOVER_TAG_RE = re.compile(r"<(?=[A-Za-z/!?])[^>]*(?:>|\Z)", re.DOTALL)


def _drop_tracking_pixels(match: re.Match[str]) -> str:
    """Return an empty string for 1x1/0x0 or hidden images, else the tag."""
    tag = match.group(0)
    if _HIDDEN_STYLE_RE.search(tag):
        return ""
    dimensions = [int(value) for value in _DIMENSION_RE.findall(tag)]
    if dimensions and all(value <= 1 for value in dimensions):
        return ""
    return tag


def _pre_clean(html: str) -> str:
    """Remove elements bleach cannot safely neutralize on its own."""
    text = _COMMENT_RE.sub("", html)
    text = _UNCLOSED_COMMENT_RE.sub("", text)
    # Paired blocks first (repeatedly, to handle nesting of similar tags).
    for _ in range(3):
        cleaned = _DROP_BLOCK_RE.sub("", text)
        if cleaned == text:
            break
        text = cleaned
    text = _DROP_UNCLOSED_RE.sub("", text)
    text = _DROP_OPEN_RE.sub("", text)
    text = _DROP_TAG_RE.sub("", text)
    text = _IMG_RE.sub(_drop_tracking_pixels, text)
    return text


def _normalize(markdown: str) -> str:
    """Normalize line endings/blank runs and guarantee one final newline."""
    text = _CRLF_RE.sub("\n", markdown)
    text = _CONTROL_RE.sub("", text)
    text = _EXCESS_NEWLINES_RE.sub("\n\n", text)
    text = text.strip()
    if not text:
        return ""
    return text + "\n"


def _destination_is_dangerous(value: str) -> bool:
    """Whether a Markdown destination starts with a blocked URL scheme.

    Decodes entities, backslash escapes, percent escapes, and embedded
    whitespace/control characters first so obfuscated spellings such as
    ``&#x6a;avascript:``, ``java\\nscript:`` and ``java\\script:`` are caught.
    """
    if not isinstance(value, str):
        return False
    text = value
    for _ in range(4):
        changed = html_lib.unescape(text)
        changed = _MARKDOWN_ESCAPE_RE.sub(r"\1", changed)
        try:
            changed = unquote(changed)
        except Exception:  # noqa: BLE001 - malformed percent escapes cannot break scrub
            pass
        changed = _WHITESPACE_CONTROL_RE.sub("", changed)
        if changed == text:
            break
        text = changed
    # Angle-bracket destinations keep their leading ``<`` in the raw slice.
    if text.startswith("<"):
        text = text[1:]
    return bool(_DANGEROUS_SCHEME_RE.match(text))


def _scrub_inline_links(markdown: str) -> str:
    """Neutralize dangerous destinations in inline/image links.

    Handles bare destinations, ``<...>`` angle destinations, optional titles,
    nested parentheses and control characters inside the destination.
    """
    out: list[str] = []
    i = 0
    length = len(markdown)
    while i < length:
        idx = markdown.find("](", i)
        if idx == -1:
            out.append(markdown[i:])
            break
        out.append(markdown[i : idx + 2])
        start = idx + 2
        j = start
        depth = 1
        escaped = False
        while j < length:
            ch = markdown[j]
            if escaped:
                escaped = False
                j += 1
                continue
            if ch == "\\":
                escaped = True
                j += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= length:
            tail = markdown[start:]
            out.append("#" if _destination_is_dangerous(tail) else tail)
            break
        inside = markdown[start:j]
        out.append("#" if _destination_is_dangerous(inside) else inside)
        out.append(")")
        i = j + 1
    return "".join(out)


def _scrub_reference_definitions(markdown: str) -> str:
    """Neutralize dangerous ``[label]: destination`` reference definitions."""
    lines = markdown.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        match = _REF_DEF_RE.match(line)
        if match:
            rest = match.group("rest")
            dangerous = _destination_is_dangerous(rest)
            consumed_next = False
            if not dangerous and i + 1 < len(lines):
                # A definition may put its destination on the next line, and
                # obfuscators can split ``javascript:`` across a newline.
                if _destination_is_dangerous(rest + lines[i + 1]):
                    dangerous = True
                    consumed_next = True
            if dangerous:
                out.append(match.group("prefix") + " #")
                i += 2 if consumed_next else 1
                continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _scrub_html_attributes(markdown: str) -> str:
    """Neutralize dangerous URL attributes in any raw HTML that slipped through."""

    def _replace(match: re.Match[str]) -> str:
        raw_value = match.group("dq")
        if raw_value is None:
            raw_value = match.group("sq")
        if raw_value is None:
            raw_value = match.group("uq") or ""
        if not _destination_is_dangerous(raw_value):
            return match.group(0)
        prefix = match.group("prefix")
        if match.group("dq") is not None:
            return prefix + '"#"'
        if match.group("sq") is not None:
            return prefix + "'#'"
        return prefix + "#"

    return _DANGEROUS_ATTR_RE.sub(_replace, markdown)


def _scrub_markdown(markdown: str) -> str:
    """Remove executable markup/link protocols that slipped through as text."""
    if markdown is None:
        return ""
    if not isinstance(markdown, str):
        markdown = str(markdown)
    text = _CRLF_RE.sub("\n", markdown)
    text = _DANGEROUS_MARKUP_RE.sub(lambda match: "&lt;" + match.group(0)[1:], text)
    text = _scrub_html_attributes(text)
    text = _scrub_inline_links(text)
    text = _scrub_reference_definitions(text)

    def _autolink(match: re.Match[str]) -> str:
        return "#" if _destination_is_dangerous(match.group(1)) else match.group(0)

    text = _AUTOLINK_RE.sub(_autolink, text)
    # Neutralize any remaining raw HTML tags (e.g. ``<img onerror=...>``) by
    # escaping their opening angle bracket; normal autolinks were left intact.
    text = _RAW_HTML_TAG_RE.sub(lambda match: "&lt;" + match.group(0)[1:], text)
    return text


def sanitize_markdown(markdown: str) -> str:
    """Normalize and scrub already-extracted Markdown for archiving.

    Applies the same dangerous-link/markup guarantees as :func:`sanitize_html`
    without converting HTML, so external extractor output can be cleaned too.
    """
    if markdown is None:
        return ""
    if not isinstance(markdown, str):
        markdown = str(markdown)
    return _normalize(_scrub_markdown(markdown))


# Public alias for callers that prefer the shorter name.
scrub_markdown = sanitize_markdown


class _TagStripper(HTMLParser):
    """Collect text while dropping tags/comments without re-decoding entities."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        pass

    def handle_decl(self, decl: str) -> None:
        pass

    def handle_pi(self, data: str) -> None:
        pass

    def unknown_decl(self, data: str) -> None:
        pass

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass

    def handle_endtag(self, tag: str) -> None:
        pass

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass


def _unescape_all(text: str) -> str:
    """Decode HTML entities repeatedly so nested encodings cannot hide tags."""
    for _ in range(5):
        decoded = html_lib.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def _strip_tags(text: str) -> str:
    """Strip HTML tags from entity-decoded text, including unclosed tags."""
    parser = _TagStripper()
    try:
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    except Exception:  # noqa: BLE001 - malformed markup degrades to regex stripping
        pass
    # HTMLParser leaves incomplete tags (e.g. ``<img onerror=...`` with no
    # closing ``>``) in the data stream; remove those as well.
    return _LEFTOVER_TAG_RE.sub("", text)


def _plain_text_fallback(raw: str) -> str:
    """Last-resort conversion: escaped, tag-free plain text."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", "", raw)
    text = re.sub(r"<[^>]*>", " ", text)
    text = html_lib.unescape(text)
    return _normalize(html_lib.escape(text, quote=False))


def sanitize_text(value: str) -> str:
    """Strip markup from a short metadata field (title/author/feed name).

    Entities are decoded *before* tags are stripped so inputs such as
    ``&lt;img src=x onerror=...&gt;`` are recognized as markup and removed
    instead of being decoded into raw tags afterwards. Titles are stored in
    the JSON archive header and later HTML-escaped; this keeps the archive
    itself free of raw tags and control characters.
    """
    if value is None:
        return ""
    text = str(value)
    text = _CRLF_RE.sub(" ", text)
    text = _CONTROL_RE.sub("", text)
    # Decode entities first, then strip the revealed tags. Never re-unescape
    # after stripping, otherwise entity-encoded markup would become raw HTML.
    text = _unescape_all(text)
    text = _strip_tags(text)
    text = _CRLF_RE.sub(" ", text)
    text = _CONTROL_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_html(html: str, base_url: str = "") -> str:
    """Sanitize untrusted feed HTML and return deterministic Markdown.

    Relative links and images are resolved against ``base_url``. The result
    always ends with exactly one newline (or is empty) and never contains
    scripts, event handlers or ``javascript:``/``data:`` link targets.
    Malformed input never raises; conversion failures degrade to escaped text.
    """
    if html is None:
        return ""
    if not isinstance(html, str):
        html = str(html)
    raw = _CRLF_RE.sub("\n", html)
    if not raw.strip():
        return ""

    try:
        cleaned = bleach.clean(
            _pre_clean(raw),
            tags=ALLOWED_TAGS,
            attributes=ALLOWED_ATTRIBUTES,
            protocols=ALLOWED_PROTOCOLS,
            strip=True,
            strip_comments=True,
        )

        converter = html2text.HTML2Text()
        converter.body_width = 0
        converter.baseurl = base_url or ""
        converter.ignore_links = False
        converter.ignore_images = False
        converter.ignore_emphasis = False
        converter.protect_links = False
        converter.unicode_snob = True
        converter.skip_internal_links = False
        converter.single_line_break = False
        converter.wrap_links = False
        converter.decode_errors = "replace"
        markdown = converter.handle(cleaned)
    except Exception:  # noqa: BLE001 - hostile input must never break ingest
        return _plain_text_fallback(raw)

    return _normalize(_scrub_markdown(markdown))
