"""Take out of a text what people should not post in a public issue.

ffmpeg, aiohttp and the operating system quote the address they could not
reach, and stream URLs hold the key to the video.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Final

ADDRESS: Final = "<address>"

_URL = re.compile(r"\b([a-z][a-z0-9+.-]*)://[^\s'\"]+", re.IGNORECASE)
# "Failed to resolve hostname x", "Cannot connect to host x:443" and
# "getaddrinfo(x, 5000)".
_HOST = re.compile(r"(\bhost(?:name)? |\bgetaddrinfo\()[^\s,:()]+(?::\d+)?")
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?![\w.]*\w)")
_MAC = re.compile(r"\b[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}\b", re.IGNORECASE)
# Also matches a time such as 23:15:12.
_IPV6 = re.compile(r"(?<![\w:])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}", re.IGNORECASE)


def _ipv6(match: re.Match[str]) -> str:
    try:
        ipaddress.IPv6Address(match[0])
    except ValueError:
        return match[0]
    return ADDRESS


def redact(text: str) -> str:
    """Return the text without URLs, host names and addresses."""
    text = _URL.sub(r"\1://...", text)
    text = _HOST.sub(rf"\1{ADDRESS}", text)
    text = _IPV4.sub(ADDRESS, text)
    text = _MAC.sub(ADDRESS, text)
    return _IPV6.sub(_ipv6, text)
