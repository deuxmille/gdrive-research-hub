"""Web article / Substack / technical blog collector (httpx + trafilatura + Playwright fallback)."""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlparse

import httpx
import trafilatura
from bs4 import BeautifulSoup

from grh.collectors.base import BaseCollector, CollectionResult
from grh.models import IntelItem, IntelThread

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
}


def _extract_with_trafilatura(html: str, url: str) -> tuple[str, dict[str, Any]]:
    extracted = trafilatura.bare_extraction(
        html,
        url=url,
        include_tables=True,
        include_links=True,
        favor_recall=True,
    )
    meta: dict[str, Any] = {}
    text = ""
    if extracted is not None:
        if isinstance(extracted, dict):
            text = str(extracted.get("text") or "").strip()
            meta = {
                "title": str(extracted.get("title") or "").strip(),
                "author": str(extracted.get("author") or "").strip(),
                "date": str(extracted.get("date") or "").strip(),
                "sitename": str(extracted.get("sitename") or "").strip(),
            }
        else:
            text = str(getattr(extracted, "text", "") or "").strip()
            meta = {
                "title": str(getattr(extracted, "title", "") or "").strip(),
                "author": str(getattr(extracted, "author", "") or "").strip(),
                "date": str(getattr(extracted, "date", "") or "").strip(),
                "sitename": str(getattr(extracted, "sitename", "") or "").strip(),
            }

    if len(text) < 200:
        soup = BeautifulSoup(html, "html.parser")
        if not meta.get("title") and soup.title and soup.title.string:
            meta["title"] = soup.title.string.strip()
        container = soup.find("article") or soup.find("main") or soup.body
        if container:
            for tag in container.select("script, style, nav, footer, aside"):
                tag.decompose()
            bs_text = re.sub(r"\n{3,}", "\n\n", container.get_text("\n", strip=True)).strip()
            if len(bs_text) > len(text):
                text = bs_text

    return text, meta


async def _fetch_html_playwright(url: str, cdp_endpoint: str | None = None) -> str:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = None
        owns_browser = False
        page = None
        try:
            if cdp_endpoint:
                try:
                    browser = await p.chromium.connect_over_cdp(cdp_endpoint)
                except Exception:
                    browser = None
            if browser is None:
                browser = await p.chromium.launch(headless=True)
                owns_browser = True

            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=35_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass
            return await page.content()
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if owns_browser and browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass


class WebArticleCollector(BaseCollector):
    """Collect technical blogs, Substack posts, and long-form web articles."""

    name = "web_article"

    def __init__(
        self,
        cdp_endpoint: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        min_text_chars: int = 200,
    ) -> None:
        self.cdp_endpoint = cdp_endpoint
        self.transport = transport
        self.min_text_chars = min_text_chars

    def can_handle(self, target: str) -> bool:
        lower = target.strip().lower()
        return lower.startswith(("http://", "https://"))

    async def collect(self, target: str, **kwargs: Any) -> CollectionResult:
        url = target.strip()
        warnings: list[str] = []
        html = ""
        text = ""
        meta: dict[str, Any] = {}
        requests_used = 0
        used_playwright = False

        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=25.0,
                headers=DEFAULT_HEADERS,
                transport=self.transport,
            ) as client:
                requests_used += 1
                resp = await client.get(url)
                if resp.status_code < 400:
                    html = resp.text
                    text, meta = _extract_with_trafilatura(html, url)
                else:
                    warnings.append(f"httpx returned HTTP {resp.status_code}; trying Playwright fallback")
        except Exception as exc:
            warnings.append(f"httpx fetch failed ({type(exc).__name__}); trying Playwright fallback")

        if len(text) < self.min_text_chars:
            try:
                requests_used += 1
                pw_html = await _fetch_html_playwright(
                    url, cdp_endpoint=kwargs.get("cdp_endpoint", self.cdp_endpoint)
                )
                if pw_html:
                    pw_text, pw_meta = _extract_with_trafilatura(pw_html, url)
                    if len(pw_text) > len(text):
                        text = pw_text
                        meta = {**meta, **{k: v for k, v in pw_meta.items() if v}}
                        used_playwright = True
            except Exception as exc:
                warnings.append(f"Playwright fallback failed ({type(exc).__name__}): {exc}")

        if not text:
            raise RuntimeError(f"Failed to extract readable article text from {url}")

        parsed_url = urlparse(url)
        domain = parsed_url.netloc.lower()
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        item_id = f"web:{digest}"
        title = meta.get("title") or parsed_url.path.strip("/") or domain
        author = meta.get("author") or meta.get("sitename") or domain

        item = IntelItem(
            item_id=item_id,
            source_type="web_article",
            platform="web",
            url=url,
            author_handle=author,
            author_name=author,
            created_at=meta.get("date", ""),
            title=title,
            raw_text=text,
            thread_root_id=item_id,
            hop_depth=0,
            metadata={
                "domain": domain,
                "sitename": meta.get("sitename", ""),
                "used_playwright_fallback": used_playwright,
            },
        )
        thread = IntelThread(
            seed_url=url,
            root_item=item,
            items=[item],
            hop_depth=0,
            status="collected",
        )
        return CollectionResult(
            seed=target,
            collector_name=self.name,
            threads=[thread],
            items=[item],
            warnings=warnings,
            requests_used=requests_used,
        )
