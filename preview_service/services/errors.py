"""Everything that can go wrong while previewing a page, with its HTTP answer.

422 = permanent: asking again gives the same result (do not retry).
502 / 504 = the target website is broken or slow right now (it may recover).
"""


class PreviewError(Exception):
    """Base class: a short machine-readable code, an HTTP status and a safe message."""

    code = "preview_error"
    http_status = 502
    message = "The page could not be previewed."

    def __init__(self, message: str | None = None) -> None:
        """Keep an optional message; it must never contain internal details."""
        super().__init__(message or self.message)
        self.message = message or self.message


class BlockedUrlError(PreviewError):
    """The URL points to something we must never call (SSRF guard)."""

    code = "blocked_url"
    http_status = 422
    message = "This address is not allowed: only public http(s) websites can be previewed."


class UnresolvableHostError(PreviewError):
    """The host name has no address (a typo or a domain that does not exist)."""

    code = "unresolvable_host"
    http_status = 422
    message = "The website's name could not be found."


class TooManyRedirectsError(PreviewError):
    """The site sent us through more redirects than allowed."""

    code = "too_many_redirects"
    http_status = 422
    message = "The page redirects too many times."


class NotHtmlError(PreviewError):
    """The answer is not a web page (an image, a PDF, JSON, ...)."""

    code = "not_html"
    http_status = 422
    message = "The address is not an HTML page."


class TargetStatusError(PreviewError):
    """The site answered with an error status."""

    code = "target_status"
    message = "The website answered with an error."

    def __init__(self, status_code: int) -> None:
        """4xx = the page is not there (permanent, 422); 5xx = the site is broken (502)."""
        super().__init__(f"The website answered with HTTP {status_code}.")
        self.target_status = status_code
        self.http_status = 422 if status_code < 500 else 502


class TargetUnreachableError(PreviewError):
    """The site could not be reached (connection refused, TLS failure, ...)."""

    code = "target_unreachable"
    http_status = 502
    message = "The website could not be reached."


class TargetTimeoutError(PreviewError):
    """The site was too slow."""

    code = "target_timeout"
    http_status = 504
    message = "The website took too long to answer."
