from __future__ import annotations

import pytest

from app.normalize.failure import (
    classify_attempt_error,
    format_failure_for_log,
    summarize_provider_attempts,
)
from app.normalize.schema import ScrapeResult
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.capabilities.registry import CapabilityRegistry
from app.providers.manager import ProviderManager


def test_classify_http_403_from_httpx_message():
    msg = (
        "Client error '403 Forbidden' for url "
        "'https://www.crunchbase.com/organization/carsales'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/403"
    )
    assert classify_attempt_error("error", msg) == "http_403"


def test_classify_http_402_and_cooldown():
    assert (
        classify_attempt_error(
            "error",
            "Client error '402 Payment Required' for url 'https://api.firecrawl.dev/v1/scrape'",
        )
        == "http_402"
    )
    assert classify_attempt_error("skipped_cooldown", "cooldown:http_402") == "cooldown_http_402"
    assert classify_attempt_error("empty", "empty extract (no markdown/text/html)") == "empty_result"
    assert classify_attempt_error("error", "URL DNS resolution failed") == "dns_unresolved"
    assert classify_attempt_error("error", "URL blocked by SSRF protection") == "blocked_url"


def test_summarize_scrape_chain():
    failure = summarize_provider_attempts(
        [
            {
                "provider": "trafilatura",
                "outcome": "error",
                "latency_ms": 67.9,
                "error": "Client error '403 Forbidden' for url 'https://www.crunchbase.com/x'",
            },
            {
                "provider": "firecrawl_scrape",
                "outcome": "error",
                "latency_ms": 488.3,
                "error": "Client error '402 Payment Required' for url 'https://api.firecrawl.dev/v1/scrape'",
                "cooldown_remaining_seconds": 900,
            },
        ],
        capability="scrape",
    )
    assert failure is not None
    assert failure.code == "all_providers_failed"
    assert failure.reasons[0].code == "http_403"
    assert failure.reasons[1].code == "http_402"
    assert "trafilatura:http_403" in failure.message
    assert "firecrawl_scrape:http_402" in failure.message
    assert "cooldown 900s" in failure.message
    assert "all_providers_failed" in format_failure_for_log(failure)


class EmptyScrapeProvider(BaseProvider):
    name = "empty_scrape"
    capability = "scrape"
    priority = 1
    cost = 1

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            scrape_results=[
                ScrapeResult(url=request.url or "", title="", markdown=None, text=None, source=self.name)
            ]
        )


class OkScrapeProvider(BaseProvider):
    name = "ok_scrape"
    capability = "scrape"
    priority = 2
    cost = 1

    def available(self) -> bool:
        return True

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            scrape_results=[
                ScrapeResult(
                    url=request.url or "",
                    title="Hi",
                    markdown="# hello",
                    text="hello",
                    source=self.name,
                )
            ]
        )


@pytest.mark.asyncio
async def test_manager_treats_blank_scrape_as_empty_and_falls_through():
    registry = CapabilityRegistry([EmptyScrapeProvider(), OkScrapeProvider()])
    manager = ProviderManager(registry)
    response, used, chain, attempts = await manager.execute(
        "scrape",
        ProviderRequest(url="https://example.com", formats=["markdown"]),
    )
    assert used == "ok_scrape"
    assert chain == ["empty_scrape", "ok_scrape"]
    assert response.scrape_results[0].markdown == "# hello"
    assert attempts[0]["outcome"] == "empty"
    assert "empty extract" in (attempts[0].get("error") or "")
