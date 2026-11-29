"""Read bounded Markdown from DeepSeek's standalone Fetch API."""

import asyncio
import json
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx2

from .attraction_research import DEEPSEEK_API

MAX_FETCH_EXCERPT_CHARS = 6000
MAX_FETCH_RESPONSE_BYTES = 256 * 1024
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL_SUFFIXES = {"home", "internal", "lan", "local", "localhost", "onion"}


def _public_https_url(url: str) -> bool:
    if (
        not url
        or len(url) > 8192
        or any(ch.isspace() or ord(ch) < 32 or ch in "\\\x7f" for ch in url)
    ):
        return False
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.username is not None or parts.port == 0:
            return False
        host = (parts.hostname or "").encode("idna").decode("ascii").removesuffix(".")
    except ValueError:
        return False
    # Only DNS names are used for page evidence. DNS resolution and site access
    # take place at the Fetch provider, never from this process.
    labels = host.split(".")
    suffix = labels[-1]
    return (
        1 < len(labels)
        and len(host) <= 253
        and all(_HOST_LABEL.fullmatch(label) for label in labels)
        and suffix[0].isalpha()
        and suffix not in _LOCAL_SUFFIXES
        and not host.endswith(".home.arpa")
    )


async def fetch_research_excerpt(
    client: httpx2.AsyncClient, headers: Mapping[str, str], url: str
) -> tuple[str | None, str | None]:
    """Return a contiguous page excerpt or a diagnostic code for a selected source URL."""
    if not _public_https_url(url):
        return None, "fetch_url_invalid"

    request_headers = httpx2.Headers(headers)
    request_headers["Accept-Encoding"] = "identity"
    body = bytearray()
    try:
        async with asyncio.timeout(15):
            async with client.stream(
                "POST",
                f"{DEEPSEEK_API}/tools/fetch",
                headers=request_headers,
                json={"url": url},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    return None, "fetch_http_error"
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    return None, "fetch_response_format"
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    if len(body) + len(chunk) > MAX_FETCH_RESPONSE_BYTES:
                        return None, "fetch_response_too_large"
                    body.extend(chunk)
    except TimeoutError, httpx2.TimeoutException:
        return None, "fetch_timeout"
    except httpx2.HTTPError:
        return None, "fetch_connection_error"

    try:
        payload = json.loads(body)
    except ValueError, RecursionError:
        return None, "fetch_response_format"
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, str):
        return None, "fetch_response_format"
    content = content.strip()
    if not content:
        return None, "fetch_content_empty"
    return content[:MAX_FETCH_EXCERPT_CHARS].rstrip(), None
