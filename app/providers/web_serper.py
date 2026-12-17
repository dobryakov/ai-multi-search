from __future__ import annotations

import logging

from app.config import Settings, get_settings
from app.normalize.schema import SearchResultItem
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.cooldown import (
    ProviderCooldownout,
    cooldown_reason_from_error,
    get_provider_cooldown,
)
from app.providers.errors import ProviderEndpointError
from app.providers.http_util import get_http_client
from app.providers.serper_keys import (
    SerperKeyPool,
    serper_key_cooldown_name,
    serper_key_id,
)

logger = logging.getLogger(__name__)


class SerperProvider(BaseProvider):
    name = "serper"
    capability = "web_search"
    priority = 30
    cost = 25

    def __init__(
        self,
        settings: Settings | None = None,
        cooldown: ProviderCooldownout | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.cooldown = cooldown or get_provider_cooldown()
        self.pool = SerperKeyPool(self.settings, self.cooldown)

    def available(self) -> bool:
        return bool(self.pool.keys())

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        keys = self.pool.keys()
        if not keys:
            raise ProviderEndpointError(
                "serper unavailable: no API keys configured",
                endpoint="/search",
            )

        payload: dict[str, object] = {
            "q": request.query,
            "num": request.limit,
        }
        if request.country:
            payload["gl"] = request.country
        if request.language:
            payload["hl"] = request.language

        last_cooldown_exc: BaseException | None = None
        tried = 0
        data: dict | None = None

        async with get_http_client() as client:
            for key in keys:
                kid = serper_key_id(key)
                if await self.cooldown.is_active(serper_key_cooldown_name(key)):
                    logger.info("Serper skip cooling key_id=%s", kid)
                    continue

                tried += 1
                try:
                    resp = await client.post(
                        "https://google.serper.dev/search",
                        headers={"X-API-KEY": key, "Content-Type": "application/json"},
                        json=payload,
                    )
                    resp.raise_for_status()
                    body = resp.json()
                    if not isinstance(body, dict):
                        body = {"data": body}
                    data = {**body, "serper_key_id": kid}
                    break
                except Exception as exc:  # noqa: BLE001
                    reason = cooldown_reason_from_error(exc)
                    if reason:
                        await self.pool.mark_cooldown(key, reason)
                        last_cooldown_exc = exc
                        logger.warning(
                            "Serper key cooldown-class failure key_id=%s: %s",
                            kid,
                            exc,
                        )
                        continue
                    raise

        if data is None:
            if last_cooldown_exc is not None:
                raise last_cooldown_exc
            if tried == 0:
                raise ProviderEndpointError(
                    "serper unavailable: all API keys cooling down",
                    endpoint="/search",
                )
            raise ProviderEndpointError(
                "serper unavailable: no usable API keys",
                endpoint="/search",
            )

        results: list[SearchResultItem] = []
        kg = data.get("knowledgeGraph") or {}
        if kg:
            results.append(
                SearchResultItem(
                    title=kg.get("title") or "Knowledge Graph",
                    url=kg.get("website") or kg.get("descriptionLink") or "",
                    snippet=kg.get("description") or "",
                    source=self.name,
                    extra={"type": "knowledgeGraph", "kg": kg},
                )
            )
        answer = data.get("answerBox") or {}
        if answer:
            results.append(
                SearchResultItem(
                    title=answer.get("title") or "Answer",
                    url=answer.get("link") or "",
                    snippet=answer.get("answer") or answer.get("snippet") or "",
                    source=self.name,
                    extra={"type": "answerBox"},
                )
            )
        for item in data.get("organic", [])[: request.limit]:
            results.append(
                SearchResultItem(
                    title=item.get("title") or "",
                    url=item.get("link") or "",
                    snippet=item.get("snippet") or "",
                    source=self.name,
                )
            )
        return ProviderResponse(results=results[: request.limit], raw=data)


class SerperPersonProvider(SerperProvider):
    name = "serper_person"
    capability = "person_search"
    priority = 40
    cost = 25


class SerperCompanyProvider(SerperProvider):
    name = "serper_company"
    capability = "company_search"
    priority = 40
    cost = 25
