from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import router as api_router
from app.auth.api_keys import require_api_key
from app.cache.redis import Cache
from app.capabilities.registry import CapabilityRegistry
from app.config import Settings
from app.mcp_server import create_mcp
from app.normalize.schema import (
    ScrapeRequest,
    ScrapeResult,
    SearchRequest,
    SearchResponse,
    SearchResultItem,
)
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.errors import ProviderSelectionError
from app.providers.manager import ProviderManager
from app.services.search import SearchService


class FakeCooldown:
    async def get(self, name: str):  # noqa: ANN201
        return None

    async def mark(self, name: str, reason: str) -> int:  # noqa: ANN201
        return 0

    async def active_map(self) -> dict:
        return {}


class FakeCache:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}
        self.gets: list[str] = []
        self.sets: list[str] = []
        self.ttls: dict[str, int | None] = {}

    @staticmethod
    def make_key(capability: str, query: str, params: dict) -> str:
        return Cache.make_key(capability, query, params)

    async def get_json(self, key: str):  # noqa: ANN201
        self.gets.append(key)
        return self.data.get(key)

    async def set_json(self, key: str, value: dict, ttl: int | None = None) -> None:  # noqa: ANN201
        self.sets.append(key)
        self.data[key] = value
        self.ttls = getattr(self, "ttls", {})
        self.ttls[key] = ttl


class FakeUsage:
    def __init__(self) -> None:
        self.record_provider = AsyncMock()
        self.record_request = AsyncMock()
        self.record_openrouter = AsyncMock()


class FakeProvider(BaseProvider):
    def __init__(
        self,
        name: str,
        *,
        capability: str = "web_search",
        priority: int = 10,
        cost: int = 5,
        mode: str = "ok",
        available: bool = True,
    ) -> None:
        self.name = name
        self.capability = capability  # type: ignore[assignment]
        self.priority = priority
        self.cost = cost
        self.mode = mode
        self.is_available = available
        self.calls: list[ProviderRequest] = []

    def available(self) -> bool:
        return self.is_available

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        self.calls.append(request)
        if self.mode == "error":
            raise RuntimeError(f"{self.name} boom")
        if self.capability == "scrape":
            if self.mode == "empty":
                return ProviderResponse(scrape_results=[])
            return ProviderResponse(
                scrape_results=[
                    ScrapeResult(
                        url=request.url,
                        title=self.name,
                        markdown=f"content from {self.name}",
                        source=self.name,
                    )
                ]
            )
        if self.mode == "empty":
            return ProviderResponse(results=[])
        return ProviderResponse(
            results=[
                SearchResultItem(
                    title=self.name,
                    url=f"https://{self.name}.example/",
                    snippet="",
                    source=self.name,
                )
            ]
        )


def _settings() -> Settings:
    return Settings(
        openrouter_api_key="",
        llm_api_key="",
        llm_base_url="https://openrouter.ai/api",
        structure_model="",
        enrich_facet_delay_ms=0,
    )


def _service(providers: list[FakeProvider], cache: FakeCache | None = None):
    settings = _settings()
    usage = FakeUsage()
    manager = ProviderManager(
        CapabilityRegistry(providers),
        usage=usage,
        cooldown=FakeCooldown(),
    )
    cache = cache or FakeCache()
    service = SearchService(
        manager=manager,
        cache=cache,
        usage=usage,
        settings=settings,
    )
    return service, cache, manager


# ------------------------------------------------------------------ schema


def test_request_fields_are_optional_and_backward_compatible():
    search = SearchRequest(query="q")
    assert search.providers is None
    assert search.max_cost is None

    scrape = ScrapeRequest(url="https://example.com")
    assert scrape.providers is None
    assert scrape.max_cost is None

    filtered = SearchRequest(
        query="q",
        providers=["searxng"],
        max_cost=5,
    )
    assert filtered.providers == ["searxng"]
    assert filtered.max_cost == 5

    with pytest.raises(ValueError):
        SearchRequest(query="q", max_cost=-1)


# ---------------------------------------------------------------- manager


@pytest.mark.asyncio
async def test_manager_providers_filter_preserves_priority_order():
    searxng = FakeProvider("searxng", priority=10, cost=5, mode="empty")
    serper = FakeProvider("serper", priority=30, cost=25)
    firecrawl = FakeProvider("firecrawl_search", priority=60, cost=40)
    manager = ProviderManager(
        CapabilityRegistry([firecrawl, serper, searxng]),
        usage=FakeUsage(),
        cooldown=FakeCooldown(),
    )

    response, used, chain, attempts = await manager.execute(
        "web_search",
        ProviderRequest(
            query="q",
            providers=["firecrawl_search", "searxng"],
        ),
    )

    assert used == "firecrawl_search"
    assert chain == ["searxng", "firecrawl_search"]
    assert [a["provider"] for a in attempts] == ["searxng", "firecrawl_search"]
    assert len(serper.calls) == 0
    assert response.results[0].source == "firecrawl_search"


@pytest.mark.asyncio
async def test_manager_max_cost_filter_skips_expensive_provider():
    cheap = FakeProvider("searxng", priority=10, cost=5)
    expensive = FakeProvider("firecrawl_search", priority=60, cost=40)
    manager = ProviderManager(
        CapabilityRegistry([cheap, expensive]),
        usage=FakeUsage(),
        cooldown=FakeCooldown(),
    )

    _response, used, chain, _attempts = await manager.execute(
        "web_search",
        ProviderRequest(query="q", max_cost=5),
    )

    assert used == "searxng"
    assert chain == ["searxng"]
    assert len(expensive.calls) == 0


@pytest.mark.asyncio
async def test_manager_filters_intersect_and_preserve_order():
    searxng = FakeProvider("searxng", priority=10, cost=5, mode="empty")
    serper = FakeProvider("serper", priority=30, cost=25)
    manager = ProviderManager(
        CapabilityRegistry([searxng, serper]),
        usage=FakeUsage(),
        cooldown=FakeCooldown(),
    )

    response, used, chain, attempts = await manager.execute(
        "web_search",
        ProviderRequest(
            query="q",
            providers=["serper", "searxng"],
            max_cost=10,
        ),
    )

    # Intersection: serper is in the allow-list but excluded by max_cost, so
    # only searxng runs; it returns empty and there is NO fallback to the
    # cost-filtered serper (used stays None on an empty-only chain).
    assert used is None
    assert response.results == []
    assert chain == ["searxng"]
    assert [a["provider"] for a in attempts] == ["searxng"]
    assert attempts[0]["outcome"] == "empty"
    assert len(serper.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "providers,max_cost",
    [
        (["unknown_provider"], None),
        ([], None),
        (["searxng"], 0),
        (["serper"], 10),
    ],
)
async def test_manager_empty_filtered_set_raises_no_allowed_providers(
    providers, max_cost
):
    searxng = FakeProvider("searxng", cost=5)
    serper = FakeProvider("serper", priority=30, cost=25)
    manager = ProviderManager(
        CapabilityRegistry([searxng, serper]),
        usage=FakeUsage(),
        cooldown=FakeCooldown(),
    )

    with pytest.raises(ProviderSelectionError) as excinfo:
        await manager.execute(
            "web_search",
            ProviderRequest(query="q", providers=providers, max_cost=max_cost),
        )

    assert excinfo.value.code == "no_allowed_providers"
    assert len(searxng.calls) == 0
    assert len(serper.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "error"])
async def test_manager_allowed_empty_or_error_does_not_fallback_to_paid(mode):
    searxng = FakeProvider("searxng", priority=10, cost=5, mode=mode)
    serper = FakeProvider("serper", priority=30, cost=25)
    usage = FakeUsage()
    manager = ProviderManager(
        CapabilityRegistry([searxng, serper]),
        usage=usage,
        cooldown=FakeCooldown(),
    )

    response, used, chain, attempts = await manager.execute(
        "web_search",
        ProviderRequest(query="q", providers=["searxng"]),
    )

    assert used is None
    assert response.results == []
    assert chain == ["searxng"]
    assert [a["provider"] for a in attempts] == ["searxng"]
    assert len(serper.calls) == 0


# ---------------------------------------------------------------- service


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "error"])
async def test_search_service_allowed_empty_or_error_reports_usage_and_no_fallback(
    mode,
):
    searxng = FakeProvider("searxng", priority=10, cost=5, mode=mode)
    serper = FakeProvider("serper", priority=30, cost=25)
    service, _cache, _manager = _service([searxng, serper])

    response = await service.search(
        SearchRequest(
            query="q",
            type="web_search",
            structured=False,
            providers=["searxng"],
        )
    )

    assert response.ok is False
    assert response.provider_used is None
    assert response.results == []
    assert response.fallback_chain == ["searxng"]
    assert [p.provider for p in response.usage.providers] == ["searxng"]
    assert response.usage.providers[0].outcome == mode
    assert response.failure is not None
    assert response.failure.code in {"empty_result", "all_providers_failed"}
    assert [r.provider for r in response.failure.reasons] == ["searxng"]
    assert len(serper.calls) == 0


@pytest.mark.asyncio
async def test_search_service_empty_filter_raises_before_cache_and_providers():
    searxng = FakeProvider("searxng", cost=5)
    service, cache, _manager = _service([searxng])

    with pytest.raises(ProviderSelectionError) as excinfo:
        await service.search(
            SearchRequest(
                query="q",
                type="web_search",
                structured=False,
                providers=["nope"],
            )
        )

    assert excinfo.value.code == "no_allowed_providers"
    assert cache.gets == []
    assert len(searxng.calls) == 0


@pytest.mark.asyncio
async def test_scrape_filters_and_no_fallback_to_disallowed_scrapers():
    trafilatura = FakeProvider(
        "trafilatura",
        capability="scrape",
        priority=10,
        cost=5,
        mode="error",
    )
    crawl4ai = FakeProvider(
        "crawl4ai",
        capability="scrape",
        priority=20,
        cost=15,
    )
    firecrawl = FakeProvider(
        "firecrawl_scrape",
        capability="scrape",
        priority=40,
        cost=40,
    )
    service, _cache, _manager = _service([trafilatura, crawl4ai, firecrawl])

    response = await service.scrape(
        ScrapeRequest(url="https://example.com", providers=["trafilatura"])
    )

    assert response.ok is False
    assert response.scrape_results == []
    assert response.fallback_chain == ["trafilatura"]
    assert [p.provider for p in response.usage.providers] == ["trafilatura"]
    assert response.usage.providers[0].outcome == "error"
    assert response.failure is not None
    assert response.failure.reasons[0].provider == "trafilatura"
    assert len(crawl4ai.calls) == 0
    assert len(firecrawl.calls) == 0


@pytest.mark.asyncio
async def test_scrape_max_cost_filter_and_empty_filtered_set():
    trafilatura = FakeProvider(
        "trafilatura",
        capability="scrape",
        priority=10,
        cost=5,
    )
    crawl4ai = FakeProvider(
        "crawl4ai",
        capability="scrape",
        priority=20,
        cost=15,
    )
    service, _cache, _manager = _service([trafilatura, crawl4ai])

    response = await service.scrape(
        ScrapeRequest(url="https://example.com", max_cost=5)
    )
    assert response.ok is True
    assert response.provider_used == "trafilatura"
    assert len(crawl4ai.calls) == 0

    with pytest.raises(ProviderSelectionError) as excinfo:
        await service.scrape(
            ScrapeRequest(url="https://example.com", providers=["missing"])
        )
    assert excinfo.value.code == "no_allowed_providers"


@pytest.mark.asyncio
async def test_scrape_without_filters_keeps_fallback_behavior():
    trafilatura = FakeProvider(
        "trafilatura",
        capability="scrape",
        priority=10,
        cost=5,
        mode="empty",
    )
    crawl4ai = FakeProvider(
        "crawl4ai",
        capability="scrape",
        priority=20,
        cost=15,
    )
    service, _cache, _manager = _service([trafilatura, crawl4ai])

    response = await service.scrape(ScrapeRequest(url="https://example.com"))

    assert response.ok is True
    assert response.provider_used == "crawl4ai"
    assert response.fallback_chain == ["trafilatura", "crawl4ai"]


@pytest.mark.asyncio
async def test_scrape_response_is_cached_by_url_and_filters():
    trafilatura = FakeProvider(
        "trafilatura",
        capability="scrape",
        priority=10,
        cost=5,
    )
    firecrawl = FakeProvider(
        "firecrawl_scrape",
        capability="scrape",
        priority=40,
        cost=40,
    )
    cache = FakeCache()
    service, _cache, _manager = _service([trafilatura, firecrawl], cache=cache)

    first = await service.scrape(ScrapeRequest(url="https://example.com"))
    second = await service.scrape(ScrapeRequest(url="https://example.com"))
    filtered = await service.scrape(
        ScrapeRequest(url="https://example.com", max_cost=5)
    )

    assert first.ok is True
    assert first.usage.cache_hit is False
    assert second.usage.cache_hit is True
    assert second.usage.cost_usd == 0.0
    assert second.scrape_results[0].markdown == first.scrape_results[0].markdown
    assert len(trafilatura.calls) == 2  # default miss + max_cost miss
    assert filtered.usage.cache_hit is False
    assert filtered.provider_used == "trafilatura"

    again_filtered = await service.scrape(
        ScrapeRequest(url="https://example.com", max_cost=5)
    )
    assert again_filtered.usage.cache_hit is True
    assert len(trafilatura.calls) == 2
    assert set(cache.ttls.values()) == {86400}


@pytest.mark.asyncio
async def test_cache_key_separates_provider_and_cost_filters():
    searxng = FakeProvider("searxng", priority=10, cost=5)
    serper = FakeProvider("serper", priority=30, cost=25)
    cache = FakeCache()
    service, _cache, _manager = _service([searxng, serper], cache=cache)

    base = dict(query="q", type="web_search", structured=False)

    r_default = await service.search(SearchRequest(**base))
    assert r_default.provider_used == "searxng"
    assert r_default.usage.cache_hit is False

    r_searxng = await service.search(SearchRequest(**base, providers=["searxng"]))
    assert r_searxng.provider_used == "searxng"
    assert r_searxng.usage.cache_hit is False

    r_searxng_again = await service.search(
        SearchRequest(**base, providers=["searxng"])
    )
    assert r_searxng_again.usage.cache_hit is True

    r_searxng_cost = await service.search(
        SearchRequest(**base, providers=["searxng"], max_cost=5)
    )
    assert r_searxng_cost.provider_used == "searxng"
    assert r_searxng_cost.usage.cache_hit is False

    r_serper = await service.search(SearchRequest(**base, providers=["serper"]))
    assert r_serper.provider_used == "serper"
    assert r_serper.usage.cache_hit is False

    r_default_again = await service.search(SearchRequest(**base))
    assert r_default_again.provider_used == "searxng"
    assert r_default_again.usage.cache_hit is True
    assert len(set(cache.sets)) == 4


@pytest.mark.asyncio
async def test_search_and_scrape_validates_both_phases_before_any_call():
    searxng = FakeProvider("searxng", priority=10, cost=5)
    trafilatura = FakeProvider(
        "trafilatura",
        capability="scrape",
        priority=10,
        cost=5,
    )
    service, cache, _manager = _service([searxng, trafilatura])

    # searxng is not a scrape provider -> the scrape phase has no allowed provider.
    with pytest.raises(ProviderSelectionError) as excinfo:
        await service.search(
            SearchRequest(
                query="q",
                type="search_and_scrape",
                structured=False,
                providers=["searxng"],
            )
        )

    assert excinfo.value.code == "no_allowed_providers"
    assert cache.gets == []
    assert len(searxng.calls) == 0
    assert len(trafilatura.calls) == 0


@pytest.mark.asyncio
async def test_search_and_scrape_propagates_filters_to_both_phases():
    searxng = FakeProvider("searxng", priority=10, cost=5)
    serper = FakeProvider("serper", priority=30, cost=25)
    trafilatura = FakeProvider(
        "trafilatura",
        capability="scrape",
        priority=10,
        cost=5,
    )
    crawl4ai = FakeProvider(
        "crawl4ai",
        capability="scrape",
        priority=20,
        cost=15,
    )
    service, _cache, _manager = _service(
        [searxng, serper, trafilatura, crawl4ai]
    )

    response = await service.search(
        SearchRequest(
            query="q",
            type="search_and_scrape",
            structured=False,
            providers=["searxng", "trafilatura"],
            max_cost=5,
            limit=1,
        )
    )

    assert response.ok is True
    assert response.provider_used == "searxng"
    assert response.scrape_results[0].source == "trafilatura"
    assert len(serper.calls) == 0
    assert len(crawl4ai.calls) == 0
    assert all(call.providers == ["searxng", "trafilatura"] for call in searxng.calls)
    assert all(call.max_cost == 5 for call in searxng.calls)
    assert all(call.providers == ["searxng", "trafilatura"] for call in trafilatura.calls)


# ----------------------------------------------------------------- routes


class _SelectionErrorService:
    def __init__(self, *, capability: str) -> None:
        self.capability = capability

    async def search(self, req, *, api_key_hint=""):  # noqa: ANN001
        raise ProviderSelectionError(
            self.capability,
            providers=req.providers,
            max_cost=req.max_cost,
        )

    async def scrape(self, req, *, api_key_hint=""):  # noqa: ANN001
        raise ProviderSelectionError(
            self.capability,
            providers=req.providers,
            max_cost=req.max_cost,
        )


class _CacheStub:
    async def check_rate_limit(self, identity: str) -> bool:
        return True


def _client_for_service(service, monkeypatch):
    monkeypatch.setattr("app.api.routes.get_cache", lambda: _CacheStub())
    app = FastAPI()
    app.include_router(api_router)
    app.state.search_service = service
    app.dependency_overrides[require_api_key] = lambda: "test-key"
    return TestClient(app)


def test_http_search_returns_400_no_allowed_providers(monkeypatch):
    service = _SelectionErrorService(capability="web_search")
    client = _client_for_service(service, monkeypatch)
    with client:
        resp = client.post(
            "/v1/search",
            json={
                "query": "site:hh.ru/vacancy сметчик Екатеринбург",
                "providers": ["unknown"],
            },
        )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "no_allowed_providers"
    assert resp.json()["detail"]["capability"] == "web_search"


def test_http_scrape_returns_400_no_allowed_providers(monkeypatch):
    service = _SelectionErrorService(capability="scrape")
    client = _client_for_service(service, monkeypatch)
    with client:
        resp = client.post(
            "/v1/scrape",
            json={"url": "https://example.com", "providers": ["unknown"]},
        )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "no_allowed_providers"
    assert resp.json()["detail"]["capability"] == "scrape"


# -------------------------------------------------------------------- MCP


class _McpFakeService:
    def __init__(self, *, raise_selection: bool = False) -> None:
        self.requests: list[tuple[str, object]] = []
        self.raise_selection = raise_selection

    async def search(self, req, *, api_key_hint=""):  # noqa: ANN001
        if self.raise_selection:
            raise ProviderSelectionError(
                req.type or "web_search",
                providers=req.providers,
                max_cost=req.max_cost,
            )
        self.requests.append(("search", req))
        return SearchResponse(capability=req.type or "web_search")

    async def scrape(self, req, *, api_key_hint=""):  # noqa: ANN001
        if self.raise_selection:
            raise ProviderSelectionError(
                "scrape",
                providers=req.providers,
                max_cost=req.max_cost,
            )
        self.requests.append(("scrape", req))
        return SearchResponse(capability="scrape")


@pytest.mark.asyncio
async def test_mcp_tools_expose_and_forward_provider_filters(monkeypatch):
    fake = _McpFakeService()
    monkeypatch.setattr("app.mcp_server._service", fake)
    mcp = create_mcp()
    tools = mcp._tool_manager

    for name in ("search", "search_web", "scrape", "search_and_scrape"):
        tool = tools.get_tool(name)
        assert tool is not None, name
        props = tool.parameters["properties"]
        assert "providers" in props
        assert "max_cost" in props

    await tools.call_tool(
        "search",
        {
            "query": "site:hh.ru/vacancy сметчик Екатеринбург",
            "providers": ["searxng"],
            "max_cost": 5,
        },
    )
    await tools.call_tool(
        "search_web",
        {"query": "q", "providers": ["searxng"], "max_cost": 5},
    )
    await tools.call_tool(
        "scrape",
        {
            "url": "https://example.com/vacancy/123",
            "providers": ["trafilatura"],
            "max_cost": 5,
        },
    )
    await tools.call_tool(
        "search_and_scrape",
        {
            "query": "q",
            "providers": ["searxng", "trafilatura"],
            "max_cost": 5,
        },
    )

    assert len(fake.requests) == 4
    for kind, req in fake.requests:
        assert req.providers is not None
        assert req.max_cost == 5
    assert fake.requests[0][1].providers == ["searxng"]
    assert fake.requests[0][1].query == "site:hh.ru/vacancy сметчик Екатеринбург"
    assert fake.requests[1][1].type == "web_search"
    assert fake.requests[2][0] == "scrape"
    assert fake.requests[2][1].providers == ["trafilatura"]
    assert fake.requests[3][1].type == "search_and_scrape"
    assert fake.requests[3][1].scrape is True
    assert fake.requests[3][1].providers == ["searxng", "trafilatura"]


@pytest.mark.asyncio
async def test_mcp_tools_send_none_when_filter_args_omitted(monkeypatch):
    fake = _McpFakeService()
    monkeypatch.setattr("app.mcp_server._service", fake)
    mcp = create_mcp()
    tools = mcp._tool_manager

    await tools.call_tool("search", {"query": "q"})
    await tools.call_tool("search_web", {"query": "q"})
    await tools.call_tool("scrape", {"url": "https://example.com"})

    for _kind, req in fake.requests:
        assert req.providers is None
        assert req.max_cost is None


@pytest.mark.asyncio
async def test_mcp_tool_translates_no_allowed_providers_error(monkeypatch):
    fake = _McpFakeService(raise_selection=True)
    monkeypatch.setattr("app.mcp_server._service", fake)
    mcp = create_mcp()
    tools = mcp._tool_manager

    result = await tools.call_tool(
        "search",
        {"query": "q", "providers": ["unknown"]},
    )
    assert result["error"] == "no_allowed_providers"
    assert result["code"] == "no_allowed_providers"
    assert result["status"] == 400

    result_scrape = await tools.call_tool(
        "scrape",
        {"url": "https://example.com", "providers": ["unknown"]},
    )
    assert result_scrape["error"] == "no_allowed_providers"
    assert result_scrape["code"] == "no_allowed_providers"
