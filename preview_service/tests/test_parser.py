"""Reading title, description and favicon out of an HTML page."""

import pytest

from preview_service.services.parser import (
    DESCRIPTION_MAX_LENGTH,
    FAVICON_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    parse_metadata,
)

PAGE = "https://example.com/blog/post"


def page(head: str) -> bytes:
    return f"<!doctype html><html><head>{head}</head><body>Hi</body></html>".encode()


# ------------------------------------------------------------------ title


def test_title_prefers_open_graph() -> None:
    html = page('<meta property="og:title" content="OG title"><title>Tab title</title>')
    assert parse_metadata(html, PAGE).title == "OG title"


def test_title_falls_back_to_the_title_tag() -> None:
    assert parse_metadata(page("<title>Tab title</title>"), PAGE).title == "Tab title"


def test_title_is_none_when_missing() -> None:
    assert parse_metadata(page(""), PAGE).title is None


def test_empty_og_title_falls_back_to_the_title_tag() -> None:
    html = page('<meta property="og:title" content="   "><title>Tab title</title>')
    assert parse_metadata(html, PAGE).title == "Tab title"


def test_whitespace_is_trimmed_and_collapsed() -> None:
    html = page("<title>\n   Hello \t\n  world   </title>")
    assert parse_metadata(html, PAGE).title == "Hello world"


def test_title_is_cut_to_the_column_size() -> None:
    html = page(f"<title>{'a' * 1000}</title>")
    assert len(parse_metadata(html, PAGE).title or "") == TITLE_MAX_LENGTH


# ------------------------------------------------------------------ description


def test_description_prefers_the_meta_description() -> None:
    html = page(
        '<meta name="description" content="Meta text">'
        '<meta property="og:description" content="OG text">'
    )
    assert parse_metadata(html, PAGE).description == "Meta text"


def test_description_falls_back_to_open_graph() -> None:
    html = page('<meta property="og:description" content="OG text">')
    assert parse_metadata(html, PAGE).description == "OG text"


def test_description_is_none_when_missing() -> None:
    assert parse_metadata(page("<title>x</title>"), PAGE).description is None


def test_meta_name_is_matched_case_insensitively() -> None:
    html = page('<meta NAME="Description" content="Shouting">')
    assert parse_metadata(html, PAGE).description == "Shouting"


def test_description_is_capped() -> None:
    html = page(f'<meta name="description" content="{"b" * 5000}">')
    assert len(parse_metadata(html, PAGE).description or "") == DESCRIPTION_MAX_LENGTH


# ------------------------------------------------------------------ favicon


@pytest.mark.parametrize(
    "link",
    [
        '<link rel="icon" href="/static/icon.png">',
        '<link rel="shortcut icon" href="/static/icon.png">',
        '<link rel="ICON" href="/static/icon.png">',
        '<link rel="apple-touch-icon" href="/static/icon.png">',
    ],
)
def test_favicon_from_link_tags(link: str) -> None:
    assert parse_metadata(page(link), PAGE).favicon == "https://example.com/static/icon.png"


def test_icon_wins_over_apple_touch_icon() -> None:
    html = page('<link rel="apple-touch-icon" href="/apple.png"><link rel="icon" href="/real.ico">')
    assert parse_metadata(html, PAGE).favicon == "https://example.com/real.ico"


def test_relative_favicon_becomes_absolute_from_the_page_folder() -> None:
    html = page('<link rel="icon" href="img/icon.png">')
    assert parse_metadata(html, PAGE).favicon == "https://example.com/blog/img/icon.png"


def test_protocol_relative_favicon_keeps_the_page_scheme() -> None:
    html = page('<link rel="icon" href="//cdn.example.net/icon.png">')
    assert parse_metadata(html, PAGE).favicon == "https://cdn.example.net/icon.png"


def test_base_tag_changes_where_relative_links_point() -> None:
    html = page('<base href="https://static.example.com/assets/"><link rel="icon" href="i.png">')
    assert parse_metadata(html, PAGE).favicon == "https://static.example.com/assets/i.png"


def test_a_non_web_base_tag_is_ignored() -> None:
    html = page('<base href="javascript:alert(1)//"><link rel="icon" href="i.png">')
    assert parse_metadata(html, PAGE).favicon == "https://example.com/blog/i.png"


def test_missing_favicon_falls_back_to_favicon_ico() -> None:
    assert parse_metadata(page(""), PAGE).favicon == "https://example.com/favicon.ico"


@pytest.mark.parametrize(
    "href",
    ["data:image/png;base64,AAAA", "javascript:alert(1)", "file:///etc/passwd"],
)
def test_non_web_favicons_are_ignored(href: str) -> None:
    html = page(f'<link rel="icon" href="{href}">')
    assert parse_metadata(html, PAGE).favicon == "https://example.com/favicon.ico"


def test_too_long_favicon_is_ignored() -> None:
    html = page(f'<link rel="icon" href="/{"c" * FAVICON_MAX_LENGTH}.png">')
    assert parse_metadata(html, PAGE).favicon == "https://example.com/favicon.ico"


# ------------------------------------------------------------------ messy pages


def test_charset_from_the_http_header_is_used() -> None:
    html = "<title>Café</title>".encode("latin-1")
    assert parse_metadata(html, PAGE, encoding="latin-1").title == "Café"


def test_charset_from_a_meta_tag_is_used() -> None:
    html = '<meta charset="latin-1"><title>Café</title>'.encode("latin-1")
    assert parse_metadata(html, PAGE).title == "Café"


def test_broken_html_does_not_crash() -> None:
    meta = parse_metadata(b"<html><head><title>Unclosed<meta name=description", PAGE)
    assert meta.favicon == "https://example.com/favicon.ico"


def test_empty_body_gives_only_the_fallback_favicon() -> None:
    meta = parse_metadata(b"", PAGE)
    assert (meta.title, meta.description) == (None, None)
