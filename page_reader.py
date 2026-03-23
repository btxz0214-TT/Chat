"""Fetch a URL and extract main visible text from HTML for the chat agent `read_page` tool."""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 120_000
FETCH_TIMEOUT = 30.0


def _html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "svg", "iframe"]):
        tag.decompose()
    root = soup.find("main") or soup.find("article") or soup.find("body") or soup
    text = root.get_text(separator="\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


async def execute_read_page(url: str) -> str:
    """
    GET the URL, strip scripts/styles/tags, return a JSON string suitable for a tool message body.
    """
    raw_url = (url or "").strip()
    if not raw_url:
        return json.dumps({"error": "missing_url"}, ensure_ascii=False)

    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https"):
        return json.dumps(
            {"error": "only_http_https_allowed", "url": raw_url},
            ensure_ascii=False,
        )

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(FETCH_TIMEOUT),
            follow_redirects=True,
            headers={
                "User-Agent": "PhaseA-ChatAgent/1.0 (read_page; +https://ai-builders.com)",
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            },
        ) as client:
            resp = await client.get(raw_url)
    except httpx.RequestError as e:
        return json.dumps(
            {"error": "fetch_failed", "url": raw_url, "detail": str(e)},
            ensure_ascii=False,
        )

    body = resp.content
    ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()

    if len(body) > MAX_RESPONSE_BYTES:
        return json.dumps(
            {
                "error": "response_too_large",
                "url": raw_url,
                "max_bytes": MAX_RESPONSE_BYTES,
            },
            ensure_ascii=False,
        )

    if resp.status_code >= 400:
        preview = body.decode("utf-8", errors="replace")[:2000]
        return json.dumps(
            {
                "error": "http_error",
                "url": raw_url,
                "status": resp.status_code,
                "preview": preview,
            },
            ensure_ascii=False,
        )

    decoded = body.decode("utf-8", errors="replace")

    looks_html = "html" in ct or decoded.lstrip()[:1] == "<"
    if not looks_html:
        text = decoded[:MAX_TEXT_CHARS]
        if len(decoded) > MAX_TEXT_CHARS:
            text = text.rstrip() + "\n... [truncated]"
        return json.dumps(
            {
                "url": raw_url,
                "status": resp.status_code,
                "content_type": ct or None,
                "text": text,
            },
            ensure_ascii=False,
        )

    text = _html_to_text(decoded)
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 40].rstrip() + "\n... [truncated]"

    return json.dumps(
        {
            "url": raw_url,
            "status": resp.status_code,
            "content_type": ct or "text/html",
            "text": text,
        },
        ensure_ascii=False,
    )
