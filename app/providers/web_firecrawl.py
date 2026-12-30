from __future__ import annotations

import logging
from typing import Any

from app.config import Settings, get_settings
from app.normalize.schema import ScrapeResult, SearchResultItem
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.cooldown import (
    ProviderCooldownout,
    cooldown_reason_from_error,
    get_provider_cooldown,
)
from app.providers.errors import ProviderEndpointError
from app.providers.firecrawl_keys import (
    FirecrawlKeyPool,
    firecrawl_key_cooldown_name,
    firecrawl_key_id,
)
from app.providers.http_util import get_http_client, raise_if_unfetchable_scrape_url

logger = logging.getLogger(__name__)


class _FirecrawlBase(BaseProvider):
    """Shared Firecrawl HTTP with ordered multi-key failover."""

    def __init__(
        self,
        settings: Settings | None = None,
        cooldown: ProviderCooldownout | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.cooldown = cooldown or get_provider_cooldown()
        self.pool = FirecrawlKeyPool(self.settings, self.cooldown)

    def available(self) -> bool:
        return bool(self.pool.keys())

    async def _post_json(self, path: str, payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        keys = self.pool.keys()
        if not keys:
            raise ProviderEndpointError(
                "firecrawl unavailable: no API keys configured",
                endpoint=path,
            )

        base = self.settings.firecrawl_base_url.rstrip("/")
        url = f"{base}{path}"
        last_cooldown_exc: BaseException | None = None
        tried = 0

        async with get_http_client() as client:
            for key in keys:
                kid = firecrawl_key_id(key)
                if await self.cooldown.is_active(firecrawl_key_cooldown_name(key)):
                    logger.info("Firecrawl skip cooling key_id=%s path=%s", kid, path)
                    continue

                tried += 1
                try:
                    resp = await client.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    if not isinstance(data, dict):
                        data = {"data": data}
                    data = {**data, "firecrawl_key_id": kid}
                    return data, kid
                except Exception as exc:  # noqa: BLE001
                    reason = cooldown_reason_from_error(exc)
                    if reason:
                        await self.pool.mark_cooldown(key, reason)
                        last_cooldown_exc = exc
                        logger.warning(
                            "Firecrawl key cooldown-class failure key_id=%s path=%s: %s",
                            kid,
                            path,
                            exc,
                        )
                        continue
                    raise

        if last_cooldown_exc is not None:
            raise last_cooldown_exc
        if tried == 0:
            raise ProviderEndpointError(
                "firecrawl unavailable: all API keys cooling down",
                endpoint=path,
            )
        raise ProviderEndpointError(
            "firecrawl unavailable: no usable API keys",
            endpoint=path,
        )


def _firecrawl_search_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize Firecrawl search JSON (v2 ``data.web``; legacy list/results)."""
    raw = payload.get("data")
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = raw.get("web") or raw.get("results") or []
    else:
        items = payload.get("web") or []
    if isinstance(items, dict):
        items = items.get("web") or items.get("results") or []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


class FirecrawlSearchProvider(_FirecrawlBase):
    name = "firecrawl_search"
    capability = "web_search"
    priority = 60
    cost = 40

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        payload = {"query": request.query, "limit": request.limit}
        # Firecrawl removed /v1/search (410 ENDPOINT_REMOVED); v2 returns data.web[].
        data, _kid = await self._post_json("/v2/search", payload)
        items = _firecrawl_search_items(data)
        results = [
            SearchResultItem(
                title=item.get("title") or "",
                url=item.get("url") or "",
                snippet=item.get("description") or item.get("markdown") or "",
                source=self.name,
            )
            for item in items[: request.limit]
        ]
        return ProviderResponse(results=results, raw=data)


class FirecrawlScrapeProvider(_FirecrawlBase):
    name = "firecrawl_scrape"
    capability = "scrape"
    priority = 40
    cost = 40

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise_if_unfetchable_scrape_url(request.url or "")
        payload = {
            "url": request.url,
            "formats": request.formats or ["markdown"],
        }
        # Firecrawl removed /v1/scrape (410 ENDPOINT_REMOVED).
        data, _kid = await self._post_json("/v2/scrape", payload)
        body = data.get("data") or data
        if not isinstance(body, dict):
            body = {}
        scrape = ScrapeResult(
            url=request.url,
            title=(body.get("metadata") or {}).get("title") or "",
            markdown=body.get("markdown"),
            html=body.get("html"),
            text=body.get("content") or body.get("text"),
            source=self.name,
        )
        return ProviderResponse(scrape_results=[scrape], raw=data)


class FirecrawlCompanyProvider(FirecrawlSearchProvider):
    name = "firecrawl_company"
    capability = "company_search"
    priority = 30
    cost = 40
