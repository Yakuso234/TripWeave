import json

import httpx2
import pytest

from tripweave.research_fetch import (
    MAX_FETCH_EXCERPT_CHARS,
    MAX_FETCH_RESPONSE_BYTES,
    fetch_research_excerpt,
)


async def test_fetch_posts_selected_url_to_deepseek_and_bounds_the_excerpt():
    source = "https://museum.example.org/visit?hall=east"
    quote = "东馆开放时间 09:00–17:00。"
    content = f"# 参观指南\n\n{quote}\n\n" + "正文" * MAX_FETCH_EXCERPT_CHARS

    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.deepseek.com/v1/tools/fetch"
        assert request.headers["Authorization"] == "Bearer test-only"
        assert json.loads(request.content) == {"url": source}
        return httpx2.Response(200, json={"title": "参观指南", "content": content})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        excerpt, error = await fetch_research_excerpt(
            client, {"Authorization": "Bearer test-only"}, source
        )
    assert error is None
    assert excerpt == content[:MAX_FETCH_EXCERPT_CHARS]
    assert quote in excerpt


@pytest.mark.parametrize(
    "url",
    [
        "http://museum.example.org/visit",
        "https://user:password@museum.example.org/visit",
        "https://museum.example.org\\/visit",
        "https://127.0.0.1/visit",
        "https://[::1]/visit",
        "https://museum.localhost/visit",
        "https://museum.home.arpa/visit",
        "https://museum.example.org/invalid path",
    ],
)
async def test_fetch_rejects_ineligible_urls_before_any_request(url):
    def respond(_request):
        pytest.fail("ineligible URLs must not trigger a Fetch API request")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        assert await fetch_research_excerpt(client, {}, url) == (None, "fetch_url_invalid")


@pytest.mark.parametrize(
    "status, body, code",
    [
        (302, b"", "fetch_http_error"),
        (404, b"", "fetch_http_error"),
        (200, b"not JSON", "fetch_response_format"),
        (200, b'{"content":null}', "fetch_response_format"),
        (200, b'{"content":"   "}', "fetch_content_empty"),
        (200, b"x" * (MAX_FETCH_RESPONSE_BYTES + 1), "fetch_response_too_large"),
    ],
)
async def test_fetch_returns_bounded_diagnostics_without_following_redirects(status, body, code):
    def respond(request):
        assert request.url.host == "api.deepseek.com"
        return httpx2.Response(status, content=body, headers={"Location": "https://example.org/"})

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), follow_redirects=True
    ) as client:
        assert await fetch_research_excerpt(client, {}, "https://museum.example.org/") == (
            None,
            code,
        )
