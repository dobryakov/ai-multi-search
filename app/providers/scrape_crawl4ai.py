from __future__ import annotations

import httpx

from app.config import Settings, get_settings
from app.normalize.schema import ScrapeResult
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.http_util import get_http_client, is_safe_public_url
from app.providers.proxy_pool import get_proxy_pool


class Crawl4AIProvider(BaseProvider):
    name = "crawl4ai"
    capability = "scrape"
    priority = 20
    cost = 15

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return bool(self.settings.crawl4ai_url.strip())

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        if not is_safe_public_url(request.url):
            raise ValueError("URL blocked by SSRF protection")
        base = self.settings.crawl4ai_url.rstrip("/")
        payload: dict = {"urls": [request.url], "priority": 10}

        # crawl4ai is a separate service that fetches the target itself, so the
        # proxy must go to IT, not on our hop to crawl4ai. crawl4ai accepts a
        # per-request proxy, so we reuse the same pool (rotation + cooldown).
        # NOTE: proxy_config is crawl4ai's documented browser-proxy shape; adjust
        # the key here if your crawl4ai version expects it elsewhere.
        pool = get_proxy_pool()
        proxy = pool.acquire()
        if proxy is not None:
            payload["proxy_config"] = {
                "server": f"http://{proxy.host}:{proxy.port}",
                "username": proxy.username or "",
                "password": proxy.password or "",
            }

        # The hop to crawl4ai itself is never proxied (it is our own infra).
        async with get_http_client() as client:
            try:
                resp = await client.post(f"{base}/crawl", json=payload)
                resp.raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                # A 502/504 from crawl4ai usually means the downstream proxy
                # failed; quarantine it so the next scrape rotates away.
                if proxy is not None and (
                    isinstance(exc, httpx.TransportError) or status in (502, 504)
                ):
                    pool.mark_failed(proxy, reason=type(exc).__name__)
                raise
            data = resp.json()
        results = data.get("results") or data.get("data") or []
        item = results[0] if results else data
        scrape = ScrapeResult(
            url=request.url,
            title=(item.get("metadata") or {}).get("title") or item.get("title") or "",
            markdown=item.get("markdown") or (item.get("markdown_v2") or {}).get("raw_markdown"),
            html=item.get("html"),
            text=item.get("cleaned_html") or item.get("text"),
            source=self.name,
        )
        return ProviderResponse(scrape_results=[scrape], raw=data if isinstance(data, dict) else {})
