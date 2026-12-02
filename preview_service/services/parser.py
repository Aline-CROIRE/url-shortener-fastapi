"""Read the title, description and favicon from the <head> of an HTML page.

We use BeautifulSoup, never regular expressions: real HTML is messy (attributes in
any order and case, single/double/no quotes, comments, unclosed tags), and a parser
handles all of that the way a browser does.
"""

from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

# Same sizes as the shortener's columns (title is VARCHAR(255)); the others are
# TEXT there, but capped here so one page cannot store megabytes
TITLE_MAX_LENGTH = 255
DESCRIPTION_MAX_LENGTH = 1000
FAVICON_MAX_LENGTH = 2048  # like the longest original_url the shortener accepts

WEB_SCHEMES = ("http", "https")
# <link rel="..."> values, best first ("shortcut icon" contains the word "icon")
ICON_RELS = ("icon", "apple-touch-icon", "apple-touch-icon-precomposed")


@dataclass(frozen=True)
class PageMetadata:
    """What a preview shows. None = the page does not say."""

    title: str | None
    description: str | None
    favicon: str | None


def clean_text(text: str | None, max_length: int) -> str | None:
    """Collapse all whitespace to single spaces, cut to max_length; empty -> None."""
    if text is None:
        return None
    text = " ".join(text.split())
    return text[:max_length] or None


def meta_content(soup: BeautifulSoup, key: str) -> str | None:
    """Return content="..." of <meta property="key"> or <meta name="key"> (any case)."""
    for tag in soup.select("meta"):  # a CSS selector: every <meta> tag
        names = (tag.get("property"), tag.get("name"))
        if any(isinstance(name, str) and name.lower() == key for name in names):
            content = tag.get("content")
            if isinstance(content, str) and content.strip():
                return content
    return None


def first_text(*candidates: str | None, max_length: int) -> str | None:
    """Return the first candidate that is not empty after cleaning."""
    for candidate in candidates:
        cleaned = clean_text(candidate, max_length)
        if cleaned:
            return cleaned
    return None


def base_url(soup: BeautifulSoup, page_url: str) -> str:
    """Return the address relative links start from: <base href> if valid, else the page."""
    base = soup.select_one("base[href]")  # the first <base> that has an href
    if base is not None:
        candidate = urljoin(page_url, str(base["href"]).strip())
        if urlsplit(candidate).scheme in WEB_SCHEMES:
            return candidate
    return page_url


def absolute_web_url(base: str, href: str) -> str | None:
    """Make href absolute; None if it is not http(s) (data:, javascript:) or too long."""
    url = urljoin(base, href.strip())
    if urlsplit(url).scheme not in WEB_SCHEMES or len(url) > FAVICON_MAX_LENGTH:
        return None
    return url


def find_favicon(soup: BeautifulSoup, page_url: str) -> str:
    """Return the best icon link as an absolute URL, else <site>/favicon.ico."""
    base = base_url(soup, page_url)
    links = [tag for tag in soup.find_all("link", href=True) if isinstance(tag, Tag)]
    for wanted in ICON_RELS:
        for link in links:
            # rel is a list of words: rel="shortcut icon" -> ["shortcut", "icon"]
            rel = link.get("rel")
            words: list[str] = [rel] if isinstance(rel, str) else list(rel or [])
            href = link["href"]
            if wanted in (word.lower() for word in words) and isinstance(href, str):
                url = absolute_web_url(base, href)
                if url:
                    return url
    # Browsers look here when a page names no icon; relative to the SITE, not <base>
    return urljoin(page_url, "/favicon.ico")


def parse_metadata(html: bytes, page_url: str, encoding: str | None = None) -> PageMetadata:
    """Return the page's title, description and favicon.

    Args:
        html: The page bytes (possibly cut off; the <head> comes first).
        page_url: The page's final address, after redirects (for relative links).
        encoding: The charset from the HTTP header, if any. Without it BeautifulSoup
            reads <meta charset> or guesses.
    """
    # "html.parser" is Python's own parser: no extra C library to install
    soup = BeautifulSoup(html, "html.parser", from_encoding=encoding)
    title_tag = soup.find("title")
    tab_title = title_tag.get_text() if isinstance(title_tag, Tag) else None
    return PageMetadata(
        title=first_text(meta_content(soup, "og:title"), tab_title, max_length=TITLE_MAX_LENGTH),
        description=first_text(
            meta_content(soup, "description"),
            meta_content(soup, "og:description"),
            max_length=DESCRIPTION_MAX_LENGTH,
        ),
        favicon=find_favicon(soup, page_url),
    )
