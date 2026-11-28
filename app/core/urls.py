"""URLs from outside feeds that end up in a link on the frontend.

Only `http` and `https` addresses with a host are passed on: a `javascript:` or
`data:` value would run or render in the visitor's page.
"""

from typing import Any
from urllib.parse import urlsplit

ALLOWED_SCHEMES = frozenset({"http", "https"})


def http_url(value: Any) -> str | None:
    """The stripped value when it is an absolute http(s) URL with a host, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError:  # e.g. an invalid IPv6 literal
        return None
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not host:
        return None
    return text
