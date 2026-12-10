from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.cache.redis import Cache
from app.config import Settings
from app.providers.base import ProviderRequest
from app.providers.cooldown import ProviderCooldownout
from app.providers.firecrawl_keys import (
    firecrawl_key_cooldown_name,
    firecrawl_key_id,
)
from app.providers.contact_firecrawl import FirecrawlContactProvider
from app.providers.web_firecrawl import (
    FirecrawlSearchProvider,
    _firecrawl_search_items,
)


def test_firecrawl_search_items_v2_web():
    items = _firecrawl_search_items(
        {
            "success": True,
            "data": {
                "web": [
                    {
                        "url": "https://example.com",
                        "title": "Ex",
                        "description": "d",
                    }
                ]
            },
        }
    )
    assert len(items) == 1
    assert items[0]["url"] == "https://example.com"


def test_resolved_firecrawl_keys_single():
    s = Settings(firecrawl_api_key="fc-aaa", firecrawl_api_keys="")
    assert s.resolved_firecrawl_keys() == ["fc-aaa"]


def test_resolved_firecrawl_keys_pool_overrides_and_dedupes():
    s = Settings(
        firecrawl_api_key="fc-ignored",
        firecrawl_api_keys=" fc-one ,fc-two, fc-one ,",
    )
    assert s.resolved_firecrawl_keys() == ["fc-one", "fc-two"]


def test_resolved_firecrawl_keys_empty():
    s = Settings(firecrawl_api_key="", firecrawl_api_keys="")
    assert s.resolved_firecrawl_keys() == []


def test_firecrawl_key_id_stable_suffix():
    assert firecrawl_key_id("fc-dc6ebf07101d4b72874c6fb233b15464") == "fc:33b15464"
    assert firecrawl_key_id("fc-07f3bf8a915c436fb0c74233aeb9318d") == "fc:aeb9318d"


def test_contact_key_falls_back_to_pool_first():
    s = Settings(
        firecrawl_api_key="fc-old",
        firecrawl_api_keys="fc-pool1,fc-pool2",
        firecrawl_contact_api_key="",
    )
    assert s.resolved_firecrawl_contact_key() == "fc-pool1"


@pytest.mark.asyncio
async def test_failover_on_429_uses_second_key():
    settings = Settings(
        firecrawl_api_key="",
        firecrawl_api_keys="fc-primaryxxxxx,fc-secondaryyyy",
        firecrawl_base_url="https://api.firecrawl.dev",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = FirecrawlSearchProvider(settings=settings, cooldown=cooldown)

    req_a = httpx.Request("POST", "https://api.firecrawl.dev/v2/search")
    resp_429 = httpx.Response(429, request=req_a, text="rate limited")
    resp_ok = httpx.Response(
        200,
        request=req_a,
        json={
            "success": True,
            "data": {
                "web": [
                    {
                        "title": "Hit",
                        "url": "https://example.com",
                        "description": "ok",
                    }
                ]
            },
        },
    )

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=[
            httpx.HTTPStatusError("rate limited", request=req_a, response=resp_429),
            resp_ok,
        ]
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.web_firecrawl.get_http_client", return_value=mock_client):
        out = await provider.run(ProviderRequest(query="openai", limit=3))

    assert len(out.results) == 1
    assert out.results[0].url == "https://example.com"
    assert out.raw.get("firecrawl_key_id") == firecrawl_key_id("fc-secondaryyyy")
    assert await cooldown.is_active(firecrawl_key_cooldown_name("fc-primaryxxxxx"))
    assert not await cooldown.is_active(firecrawl_key_cooldown_name("fc-secondaryyyy"))
    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_no_failover_on_400():
    settings = Settings(
        firecrawl_api_keys="fc-primaryxxxxx,fc-secondaryyyy",
        firecrawl_base_url="https://api.firecrawl.dev",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = FirecrawlSearchProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.firecrawl.dev/v2/search")
    resp_400 = httpx.Response(400, request=req, text="bad request")

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=httpx.HTTPStatusError("bad", request=req, response=resp_400)
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.web_firecrawl.get_http_client", return_value=mock_client):
        with pytest.raises(httpx.HTTPStatusError):
            await provider.run(ProviderRequest(query="q", limit=1))

    assert mock_client.post.await_count == 1
    assert not await cooldown.is_active(firecrawl_key_cooldown_name("fc-primaryxxxxx"))


@pytest.mark.asyncio
async def test_skip_already_cooling_key():
    settings = Settings(
        firecrawl_api_keys="fc-primaryxxxxx,fc-secondaryyyy",
        firecrawl_base_url="https://api.firecrawl.dev",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    await cooldown.mark(firecrawl_key_cooldown_name("fc-primaryxxxxx"), "manual")
    provider = FirecrawlSearchProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.firecrawl.dev/v2/search")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "success": True,
            "data": {
                "web": [{"title": "t", "url": "https://x", "description": "s"}]
            },
        },
    )
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=resp_ok)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.web_firecrawl.get_http_client", return_value=mock_client):
        out = await provider.run(ProviderRequest(query="q", limit=1))

    assert out.raw.get("firecrawl_key_id") == firecrawl_key_id("fc-secondaryyyy")
    assert mock_client.post.await_count == 1
    auth = mock_client.post.await_args.kwargs["headers"]["Authorization"]
    assert auth.endswith("fc-secondaryyyy")


@pytest.mark.asyncio
async def test_contact_failover_on_402_uses_second_key():
    settings = Settings(
        firecrawl_api_keys="fc-primaryxxxxx,fc-secondaryyyy",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=True,
        firecrawl_base_url="https://api.firecrawl.dev",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = FirecrawlContactProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.firecrawl.dev/v2/scrape")
    resp_402 = httpx.Response(402, request=req, text="Payment Required")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "data": {
                "alexandria": [
                    {
                        "creditsCost": 1,
                        "data": {
                            "person_full_name": "Ada Lovelace",
                            "person_job_title": "CEO",
                            "email": "ada@example.com",
                            "email_status": "valid",
                            "person_linkedin_url": "https://www.linkedin.com/in/ada",
                            "decision_maker_category": "ceo",
                        },
                    }
                ]
            }
        },
    )
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=[
            httpx.HTTPStatusError("pay", request=req, response=resp_402),
            resp_ok,
        ]
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.contact_firecrawl.get_http_client", return_value=mock_client):
        out = await provider.run(
            ProviderRequest(
                query="Example",
                limit=1,
                extra={"domain": "example.com", "target_role": "CEO", "name": "Example"},
            )
        )

    assert out.raw.get("firecrawl_key_id") == firecrawl_key_id("fc-secondaryyyy")
    contacts = out.raw.get("contacts") or []
    assert len(contacts) == 1
    assert contacts[0]["email"] == "ada@example.com"
    assert await cooldown.is_active(firecrawl_key_cooldown_name("fc-primaryxxxxx"))
    assert mock_client.post.await_count == 2
