from __future__ import annotations

import socket

import pytest

from app.capabilities.registry import CapabilityRegistry
from app.normalize.schema import ScrapeResult
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.http_util import public_url_block_reason, raise_if_unfetchable_scrape_url
from app.providers.manager import ProviderManager
from app.providers.scrape_trafilatura import TrafilaturaProvider
from app.providers.web_firecrawl import FirecrawlScrapeProvider
from app.config import Settings


def test_dns_miss_is_distinct_from_ssrf(monkeypatch):
    def boom(host, _port):  # noqa: ANN001
        raise socket.gaierror("nxdomain")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    assert public_url_block_reason("https://no-such-host.invalid/") == "dns"
    with pytest.raises(ValueError, match="DNS resolution failed"):
        raise_if_unfetchable_scrape_url("https://no-such-host.invalid/")


def test_localhost_is_ssrf():
    assert public_url_block_reason("http://127.0.0.1/") == "ssrf"
    with pytest.raises(ValueError, match="SSRF"):
        raise_if_unfetchable_scrape_url("http://localhost/")


class _PaidScrape(BaseProvider):
    name = "firecrawl_scrape"
    capability = "scrape"
    priority = 40
    cost = 40

    def __init__(self) -> None:
        self.calls = 0

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(
            scrape_results=[
                ScrapeResult(
                    url=request.url or "",
                    title="paid",
                    markdown="# paid",
                    text="paid",
                    source=self.name,
                )
            ]
        )


@pytest.mark.asyncio
async def test_dns_miss_stops_scrape_chain_before_firecrawl(monkeypatch):
    def boom(host, _port):  # noqa: ANN001
        raise socket.gaierror("nxdomain")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    paid = _PaidScrape()
    manager = ProviderManager(CapabilityRegistry([TrafilaturaProvider(Settings()), paid]))
    response, used, chain, attempts = await manager.execute(
        "scrape",
        ProviderRequest(url="https://guessed-brand-xyz.invalid/", formats=["markdown"]),
    )
    assert used is None
    assert response.scrape_results == []
    assert chain == ["trafilatura"]
    assert paid.calls == 0
    assert attempts[0]["provider"] == "trafilatura"
    assert "DNS resolution failed" in (attempts[0].get("error") or "")


@pytest.mark.asyncio
async def test_firecrawl_scrape_refuses_unresolved_host(monkeypatch):
    def boom(host, _port):  # noqa: ANN001
        raise socket.gaierror("nxdomain")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    provider = FirecrawlScrapeProvider(Settings(firecrawl_api_key="fc", firecrawl_api_keys=""))
    with pytest.raises(ValueError, match="DNS resolution failed"):
        await provider.run(ProviderRequest(url="https://guessed-brand-xyz.invalid/"))
