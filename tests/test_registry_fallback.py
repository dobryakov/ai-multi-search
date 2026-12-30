from __future__ import annotations

import pytest

from app.capabilities.registry import CapabilityRegistry
from app.config import Settings
from app.normalize.schema import SearchResultItem
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.manager import ProviderManager, build_default_providers, dedupe_results
from app.providers.web_scrapingdog_google import ScrapingdogGoogleProvider


class FailProvider(BaseProvider):
    name = "fail"
    capability = "web_search"
    priority = 1
    cost = 1

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise RuntimeError("boom")


class OkProvider(BaseProvider):
    name = "ok"
    capability = "web_search"
    priority = 2
    cost = 1

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            results=[
                SearchResultItem(title="A", url="https://a.example", snippet="x", source="ok"),
                SearchResultItem(title="A dup", url="https://a.example", snippet="y", source="ok"),
            ]
        )


class MissingKeyProvider(BaseProvider):
    name = "missing"
    capability = "web_search"
    priority = 0
    cost = 1

    def available(self) -> bool:
        return False

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise AssertionError("should not run")


@pytest.mark.asyncio
async def test_fallback_chain_skips_unavailable_and_failures():
    registry = CapabilityRegistry([MissingKeyProvider(), FailProvider(), OkProvider()])
    manager = ProviderManager(registry)
    response, used, chain, attempts = await manager.execute(
        "web_search",
        ProviderRequest(query="q", limit=10),
    )
    assert used == "ok"
    assert chain == ["fail", "ok"]
    assert len(response.results) == 1
    assert response.results[0].url == "https://a.example"
    assert [a["outcome"] for a in attempts] == ["error", "ok"]


def test_dedupe_results():
    items = [
        SearchResultItem(title="1", url="https://x", snippet=""),
        SearchResultItem(title="2", url="https://x", snippet=""),
        SearchResultItem(title="3", url="https://y", snippet=""),
    ]
    out = dedupe_results(items)
    assert [i.url for i in out] == ["https://x", "https://y"]


def test_capabilities_availability():
    registry = CapabilityRegistry([MissingKeyProvider(), OkProvider()])
    desc = registry.describe()
    web = next(c for c in desc.capabilities if c.name == "web_search")
    assert web.available is True
    names = {p.name: p.available for p in web.providers}
    assert names["missing"] is False
    assert names["ok"] is True


class _CompanyCheap(BaseProvider):
    name = "serper_company"
    capability = "company_search"
    priority = 40
    cost = 25

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise RuntimeError("cheap failed")


class _ScrapingdogCompany(BaseProvider):
    name = "scrapingdog_company"
    capability = "company_search"
    priority = 10  # high in registry sort; manager must still defer it
    cost = 50

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            results=[SearchResultItem(title="C", url="https://c.example", snippet="", source=self.name)]
        )


class _WebCheap(BaseProvider):
    name = "searxng"
    capability = "web_search"
    priority = 10
    cost = 5

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise RuntimeError("web failed")


class _GoogleLast(BaseProvider):
    name = "scrapingdog_google"
    capability = "web_search"
    priority = 100
    cost = 100

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise RuntimeError("google should not run")


@pytest.mark.asyncio
async def test_scrapingdog_company_deferred_after_cheap_web():
    registry = CapabilityRegistry(
        [_ScrapingdogCompany(), _CompanyCheap(), _WebCheap(), _GoogleLast()]
    )
    manager = ProviderManager(registry)
    response, used, chain, _attempts = await manager.execute(
        "company_search",
        ProviderRequest(query="amazon", limit=5),
    )
    assert used == "scrapingdog_company"
    assert chain == ["searxng", "serper_company", "scrapingdog_company"]
    assert "scrapingdog_google" not in chain
    assert response.results[0].source == "scrapingdog_company"


def test_default_company_search_starts_with_web_search():
    settings = Settings(
        searxng_url="http://searxng:8080",
        serper_api_key="s",
        serpapi_api_key="sa",
        firecrawl_api_key="fc",
        scrapingdog_api_key="sd",
    )
    registry = CapabilityRegistry(build_default_providers(settings))
    manager = ProviderManager(registry)
    names = [p.name for p in manager._candidate_providers("company_search")]
    assert names[0] == "searxng"
    assert names.index("searxng") < names.index("firecrawl_company")
    assert names.index("serper") < names.index("firecrawl_company")
    assert names[-1] == "scrapingdog_company"


class ScrapingdogFallbackProvider(OkProvider):
    name = "scrapingdog_google"
    priority = 100


@pytest.mark.asyncio
async def test_scrapingdog_google_never_runs_even_when_other_providers_fail():
    registry = CapabilityRegistry([FailProvider(), ScrapingdogFallbackProvider()])
    manager = ProviderManager(registry)
    response, used, chain, attempts = await manager.execute(
        "web_search",
        ProviderRequest(query="CEO Acme"),
    )
    assert used is None
    assert response.results == []
    assert chain == ["fail"]
    assert "scrapingdog_google" not in chain
    assert all(a["provider"] != "scrapingdog_google" for a in attempts)


@pytest.mark.asyncio
async def test_exclude_scrapingdog_skips_fallback_even_when_first_provider_fails():
    registry = CapabilityRegistry([FailProvider(), ScrapingdogFallbackProvider()])
    manager = ProviderManager(registry)
    response, used, chain, attempts = await manager.execute(
        "person_search",
        ProviderRequest(query="CEO Acme", extra={"exclude_scrapingdog": True}),
    )
    assert used is None
    assert response.results == []
    assert "scrapingdog_google" not in chain
    assert all(a["provider"] != "scrapingdog_google" for a in attempts)


def test_default_providers_omit_scrapingdog_google():
    names = [p.name for p in build_default_providers(Settings(scrapingdog_api_key="x"))]
    assert "scrapingdog_google" not in names
    assert "scrapingdog_people" in names
    assert "scrapingdog_company" in names
    assert ScrapingdogGoogleProvider(Settings(scrapingdog_api_key="x")).available() is False
