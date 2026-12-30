from __future__ import annotations

import logging
import time
from typing import Any

from app.capabilities.registry import CapabilityRegistry
from app.config import Settings, get_settings
from app.normalize.failure import classify_attempt_error
from app.normalize.schema import CapabilityName, SearchResultItem
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.errors import ProviderSelectionError
from app.providers.cooldown import (
    ProviderCooldownout,
    cooldown_reason_from_error,
    get_provider_cooldown,
)
from app.providers.contact_apollo import ApolloContactProvider
from app.providers.contact_dropcontact import DropcontactContactProvider
from app.providers.contact_firecrawl import FirecrawlContactProvider
from app.providers.contact_hunter import HunterContactProvider
from app.providers.contact_perplexity import PerplexityContactProvider
from app.providers.person_scrapingdog import ScrapingdogCompanyProvider, ScrapingdogPeopleProvider
from app.providers.person_slug import linkedin_people_query, linkedin_person_slug
from app.providers.scrape_crawl4ai import Crawl4AIProvider
from app.providers.scrape_trafilatura import TrafilaturaProvider
from app.providers.web_brave import BraveSearchProvider
from app.providers.web_firecrawl import (
    FirecrawlCompanyProvider,
    FirecrawlScrapeProvider,
    FirecrawlSearchProvider,
)
from app.providers.web_searxng import SearxngProvider
from app.providers.web_serpapi import SerpApiCompanyProvider, SerpApiPersonProvider, SerpApiProvider
from app.providers.web_serper import SerperCompanyProvider, SerperPersonProvider, SerperProvider
from app.providers.web_tavily import TavilyProvider
from app.providers.spend import extract_provider_spend
from app.usage.tracker import UsageTracker, get_usage_tracker

logger = logging.getLogger(__name__)


def dedupe_results(results: list[SearchResultItem]) -> list[SearchResultItem]:
    seen: set[str] = set()
    out: list[SearchResultItem] = []
    for item in results:
        key = (item.url or item.title).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


class ProviderManager:
    def __init__(
        self,
        registry: CapabilityRegistry,
        usage: UsageTracker | None = None,
        cooldown: ProviderCooldownout | None = None,
    ) -> None:
        self.registry = registry
        self.usage = usage or get_usage_tracker()
        self.cooldown = cooldown or get_provider_cooldown()

    def _candidate_providers(
        self,
        capability: CapabilityName,
        *,
        exclude_scrapingdog: bool = False,
    ) -> list[BaseProvider]:
        providers = self.registry.providers_for(capability, only_available=True)
        # Scrapingdog /google is forbidden: never call it, even if a registry still lists it.
        providers = [p for p in providers if p.name != "scrapingdog_google"]
        # Expensive Scrapingdog company Profile API (~50 credits): keep last.
        deferred_company = [p for p in providers if p.name == "scrapingdog_company"]
        providers = [p for p in providers if p.name != "scrapingdog_company"]
        web_search = [
            p
            for p in self.registry.providers_for("web_search", only_available=True)
            if p.name != "scrapingdog_google"
        ]
        if capability == "person_search":
            # Specialized person providers first, then ordinary web_search.
            seen = {p.name for p in providers}
            for provider in web_search:
                if provider.name not in seen:
                    providers.append(provider)
                    seen.add(provider.name)
        elif capability == "company_search":
            # Ordinary web_search first (SearXNG/Serper/…), then specialized
            # company hops such as firecrawl_company. scrapingdog_google stays out.
            seen = {p.name for p in web_search}
            specialized = [p for p in providers if p.name not in seen]
            providers = [*web_search, *specialized]
        if deferred_company:
            providers.extend(deferred_company)
        if exclude_scrapingdog:
            providers = [p for p in providers if not p.name.startswith("scrapingdog_")]
        return providers

    @staticmethod
    def _filter_providers(
        providers: list[BaseProvider],
        *,
        providers_filter: list[str] | None,
        max_cost: int | None,
    ) -> list[BaseProvider]:
        filtered = list(providers)
        if providers_filter is not None:
            allowed = set(providers_filter)
            filtered = [p for p in filtered if p.name in allowed]
        if max_cost is not None:
            filtered = [p for p in filtered if p.cost <= max_cost]
        return filtered

    def select_providers(
        self,
        capability: CapabilityName,
        *,
        providers: list[str] | None = None,
        max_cost: int | None = None,
        exclude_scrapingdog: bool = False,
    ) -> list[BaseProvider]:
        """Return the capability chain after optional provider/cost filters.

        Filters are intersected and preserve the registry chain order. When a
        filter is supplied and removes every available provider, raise
        ProviderSelectionError (``no_allowed_providers``) instead of returning
        an empty chain. Calls without filters keep the legacy empty-chain
        behavior.
        """
        candidates = self._candidate_providers(
            capability, exclude_scrapingdog=exclude_scrapingdog
        )
        filtered = self._filter_providers(
            candidates,
            providers_filter=providers,
            max_cost=max_cost,
        )
        if (providers is not None or max_cost is not None) and not filtered:
            raise ProviderSelectionError(
                capability,
                providers=providers,
                max_cost=max_cost,
            )
        return filtered

    def validate_selection(
        self,
        capability: CapabilityName,
        *,
        providers: list[str] | None = None,
        max_cost: int | None = None,
        exclude_scrapingdog: bool = False,
    ) -> list[BaseProvider]:
        """Validate a filtered chain without executing any provider."""
        return self.select_providers(
            capability,
            providers=providers,
            max_cost=max_cost,
            exclude_scrapingdog=exclude_scrapingdog,
        )

    async def execute(
        self,
        capability: CapabilityName,
        request: ProviderRequest,
    ) -> tuple[ProviderResponse, str | None, list[str], list[dict[str, Any]]]:
        providers = self.select_providers(
            capability,
            providers=request.providers,
            max_cost=request.max_cost,
            exclude_scrapingdog=bool((request.extra or {}).get("exclude_scrapingdog")),
        )
        # Scrapingdog has no people-by-name API. Name queries → SERP chain with
        # site:linkedin.com/in. Explicit LinkedIn person id/URL → Profile API
        # (scrapingdog_people, expensive) may run; still append site: for fallbacks.
        if capability == "person_search":
            person_slug = linkedin_person_slug(request.query)
            extra = dict(request.extra or {})
            if person_slug:
                extra["linkedin_person_slug"] = person_slug
            request = ProviderRequest(
                query=linkedin_people_query(request.query),
                limit=request.limit,
                country=request.country,
                language=request.language,
                url=request.url,
                formats=request.formats,
                extra=extra,
                providers=request.providers,
                max_cost=request.max_cost,
            )

        chain: list[str] = []
        attempts: list[dict[str, Any]] = []
        errors: list[str] = []
        for provider in providers:
            cooling = await self.cooldown.get(provider.name)
            if cooling:
                chain.append(provider.name)
                attempts.append(
                    {
                        "provider": provider.name,
                        "outcome": "skipped_cooldown",
                        "latency_ms": 0.0,
                        "cooldown_remaining_seconds": cooling.get("remaining_seconds"),
                        "error": f"cooldown:{cooling.get('reason')}",
                    }
                )
                continue

            chain.append(provider.name)
            started = time.perf_counter()
            try:
                response = await provider.run(request)
                latency_ms = (time.perf_counter() - started) * 1000
                empty_detail: str | None = None
                if capability == "scrape":
                    usable = [
                        r
                        for r in response.scrape_results
                        if (r.markdown or r.text or r.html or "").strip()
                    ]
                    if response.scrape_results and not usable:
                        empty_detail = "empty extract (no markdown/text/html)"
                    ok = bool(usable)
                    if ok:
                        response.scrape_results = usable
                else:
                    ok = bool(response.results)
                    if not ok:
                        empty_detail = "empty search results"
                outcome = "ok" if ok else "empty"
                await self.usage.record_provider(
                    provider=provider.name,
                    outcome=outcome,
                    latency_ms=latency_ms,
                )
                attempt: dict[str, Any] = {
                    "provider": provider.name,
                    "outcome": outcome,
                    "latency_ms": round(latency_ms, 1),
                }
                if empty_detail:
                    attempt["error"] = empty_detail
                if isinstance(response.raw, dict):
                    if response.raw.get("endpoint"):
                        attempt["endpoint"] = response.raw.get("endpoint")
                    if response.raw.get("endpoint_attempts"):
                        attempt["endpoint_attempts"] = response.raw.get("endpoint_attempts")
                    attempt.update(extract_provider_spend(response.raw))
                attempts.append(attempt)
                if ok:
                    if capability != "scrape":
                        response.results = dedupe_results(response.results)[: request.limit]
                    return response, provider.name, chain, attempts
                logger.info(
                    "Provider %s returned empty for %s: %s",
                    provider.name,
                    capability,
                    empty_detail or "no results",
                )
                errors.append(f"{provider.name}: {empty_detail or 'empty'}")
            except Exception as exc:  # noqa: BLE001
                latency_ms = (time.perf_counter() - started) * 1000
                logger.warning(
                    "Provider %s failed capability=%s: %s",
                    provider.name,
                    capability,
                    exc,
                )
                await self.usage.record_provider(
                    provider=provider.name,
                    outcome="error",
                    latency_ms=latency_ms,
                )
                reason = cooldown_reason_from_error(exc)
                cooldown_remaining = None
                if reason:
                    cooldown_remaining = await self.cooldown.mark(provider.name, reason)
                err_attempt: dict[str, Any] = {
                    "provider": provider.name,
                    "outcome": "error",
                    "latency_ms": round(latency_ms, 1),
                    "error": str(exc)[:500],
                    "cooldown_remaining_seconds": cooldown_remaining or None,
                }
                endpoint = getattr(exc, "endpoint", None)
                endpoint_attempts = getattr(exc, "endpoint_attempts", None)
                if endpoint:
                    err_attempt["endpoint"] = endpoint
                if endpoint_attempts:
                    err_attempt["endpoint_attempts"] = endpoint_attempts
                attempts.append(err_attempt)
                errors.append(f"{provider.name}: {exc}")
                # A host that does not resolve, or an SSRF target, will not
                # become fetchable on Crawl4AI/Firecrawl. Stop the scrape chain.
                if capability == "scrape" and classify_attempt_error(
                    "error", str(exc)
                ) in {"dns_unresolved", "blocked_url"}:
                    logger.warning(
                        "Stopping scrape chain after unfetchable URL provider=%s: %s",
                        provider.name,
                        exc,
                    )
                    break

        if not chain:
            logger.warning("No providers available for capability=%s", capability)
        else:
            logger.warning(
                "All providers exhausted for capability=%s chain=%s errors=%s",
                capability,
                ",".join(chain),
                " | ".join(errors)[:800] if errors else "(none)",
            )
        empty = ProviderResponse()
        empty.raw = {"errors": errors}
        return empty, None, chain, attempts


def build_default_providers(settings: Settings | None = None) -> list[BaseProvider]:
    settings = settings or get_settings()
    return [
        SearxngProvider(settings),
        BraveSearchProvider(settings),
        SerperProvider(settings),
        SerpApiProvider(settings),
        TavilyProvider(settings),
        FirecrawlSearchProvider(settings),
        # scrapingdog_google (/google) is forbidden and not registered.
        # Profile-by-id only (expensive 50–100 credits); skips without LinkedIn id.
        ScrapingdogPeopleProvider(settings),
        SerperPersonProvider(settings),
        SerpApiPersonProvider(settings),
        ScrapingdogCompanyProvider(settings),
        FirecrawlCompanyProvider(settings),
        SerperCompanyProvider(settings),
        SerpApiCompanyProvider(settings),
        TrafilaturaProvider(settings),
        Crawl4AIProvider(settings),
        FirecrawlScrapeProvider(settings),
        # Contact enrichment (decision-maker + verified email). Key-gated.
        # Firecrawl Alexandria is opt-in and last among dedicated contact APIs.
        FirecrawlContactProvider(settings),
        ApolloContactProvider(settings),
        HunterContactProvider(settings),
        DropcontactContactProvider(settings),
        # Last-resort AI web search; only used when request.ai_search=True.
        PerplexityContactProvider(settings),
    ]


def build_default_manager(
    settings: Settings | None = None,
    usage: UsageTracker | None = None,
    cooldown: ProviderCooldownout | None = None,
) -> ProviderManager:
    registry = CapabilityRegistry(build_default_providers(settings))
    return ProviderManager(registry, usage=usage, cooldown=cooldown)


def provider_status(registry: CapabilityRegistry) -> dict[str, Any]:
    return registry.describe().model_dump()
