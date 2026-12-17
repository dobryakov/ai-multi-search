from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.cache.redis import Cache
from app.config import Settings
from app.providers.apollo_keys import apollo_key_cooldown_name, apollo_key_id
from app.providers.base import ProviderRequest
from app.providers.contact_apollo import ApolloContactProvider
from app.providers.cooldown import ProviderCooldownout
from app.providers.errors import ProviderEndpointError


def test_resolved_apollo_keys_single():
    s = Settings(apollo_api_key="apollo-aaa", apollo_api_keys="")
    assert s.resolved_apollo_keys() == ["apollo-aaa"]
    assert s.resolved_apollo_key() == "apollo-aaa"


def test_resolved_apollo_keys_pool_overrides_and_dedupes():
    s = Settings(
        apollo_api_key="apollo-ignored",
        apollo_api_keys=" apollo-one ,apollo-two, apollo-one ,",
    )
    assert s.resolved_apollo_keys() == ["apollo-one", "apollo-two"]
    assert s.resolved_apollo_key() == "apollo-one"


def test_resolved_apollo_keys_empty():
    s = Settings(apollo_api_key="", apollo_api_keys="")
    assert s.resolved_apollo_keys() == []
    assert s.resolved_apollo_key() == ""


def test_apollo_key_id_stable_suffix():
    assert apollo_key_id("3m1fybEVX1bjbYbG4vArUQ") == "apollo:bG4vArUQ"
    assert apollo_key_id("CXNsGoSlZZ9T3Q9c6xzVlA") == "apollo:9c6xzVlA"


@pytest.mark.asyncio
async def test_failover_on_429_uses_second_key():
    settings = Settings(
        apollo_api_key="",
        apollo_api_keys="apollo-primaryxxxx,apollo-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = ApolloContactProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.apollo.io/api/v1/mixed_people/search")
    resp_429 = httpx.Response(429, request=req, text="rate limited")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "people": [
                {
                    "id": "p1",
                    "name": "Ada Lovelace",
                    "title": "CTO",
                    "email": "ada@example.com",
                    "email_status": "verified",
                    "linkedin_url": "https://linkedin.com/in/ada",
                    "organization": {"name": "Example"},
                }
            ]
        },
    )

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=[
            httpx.HTTPStatusError("rate limited", request=req, response=resp_429),
            resp_ok,
        ]
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.contact_apollo.get_http_client", return_value=mock_client):
        out = await provider.run(
            ProviderRequest(
                query="Example",
                limit=3,
                extra={"domain": "example.com"},
            )
        )

    assert len(out.raw["contacts"]) == 1
    assert out.raw["contacts"][0]["email"] == "ada@example.com"
    assert out.raw.get("apollo_key_id") == apollo_key_id("apollo-secondaryyy")
    assert await cooldown.is_active(apollo_key_cooldown_name("apollo-primaryxxxx"))
    assert not await cooldown.is_active(apollo_key_cooldown_name("apollo-secondaryyy"))
    assert mock_client.post.await_count == 2
    assert mock_client.post.await_args.kwargs["headers"]["X-Api-Key"] == "apollo-secondaryyy"


@pytest.mark.asyncio
async def test_failover_on_403_uses_second_key():
    settings = Settings(
        apollo_api_keys="apollo-primaryxxxx,apollo-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = ApolloContactProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.apollo.io/api/v1/mixed_people/search")
    resp_403 = httpx.Response(403, request=req, text="plan gated")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "people": [
                {
                    "id": "p1",
                    "name": "Bob",
                    "title": "CEO",
                    "email": "bob@acme.com",
                    "email_status": "verified",
                }
            ]
        },
    )

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=[
            httpx.HTTPStatusError("forbidden", request=req, response=resp_403),
            resp_ok,
        ]
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.contact_apollo.get_http_client", return_value=mock_client):
        out = await provider.run(
            ProviderRequest(query="Acme", limit=1, extra={"domain": "acme.com"})
        )

    assert out.raw.get("apollo_key_id") == apollo_key_id("apollo-secondaryyy")
    assert await cooldown.is_active(apollo_key_cooldown_name("apollo-primaryxxxx"))


@pytest.mark.asyncio
async def test_all_keys_403_raises_plan_error():
    settings = Settings(
        apollo_api_keys="apollo-primaryxxxx,apollo-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = ApolloContactProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.apollo.io/api/v1/mixed_people/search")
    resp_403 = httpx.Response(403, request=req, text="plan gated")

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=httpx.HTTPStatusError("forbidden", request=req, response=resp_403)
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.contact_apollo.get_http_client", return_value=mock_client):
        with pytest.raises(ProviderEndpointError, match="not available on current plan"):
            await provider.run(
                ProviderRequest(query="Acme", limit=1, extra={"domain": "acme.com"})
            )

    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_no_failover_on_400():
    settings = Settings(
        apollo_api_keys="apollo-primaryxxxx,apollo-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = ApolloContactProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.apollo.io/api/v1/mixed_people/search")
    resp_400 = httpx.Response(400, request=req, text="bad request")

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=httpx.HTTPStatusError("bad", request=req, response=resp_400)
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.contact_apollo.get_http_client", return_value=mock_client):
        with pytest.raises(httpx.HTTPStatusError):
            await provider.run(
                ProviderRequest(query="q", limit=1, extra={"domain": "x.com"})
            )

    assert mock_client.post.await_count == 1
    assert not await cooldown.is_active(apollo_key_cooldown_name("apollo-primaryxxxx"))


@pytest.mark.asyncio
async def test_skip_already_cooling_key():
    settings = Settings(
        apollo_api_keys="apollo-primaryxxxx,apollo-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    await cooldown.mark(apollo_key_cooldown_name("apollo-primaryxxxx"), "manual")
    provider = ApolloContactProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://api.apollo.io/api/v1/mixed_people/search")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "people": [
                {
                    "id": "p1",
                    "name": "Cara",
                    "title": "VP",
                    "email": "cara@x.com",
                    "email_status": "verified",
                }
            ]
        },
    )
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=resp_ok)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.contact_apollo.get_http_client", return_value=mock_client):
        out = await provider.run(
            ProviderRequest(query="q", limit=1, extra={"domain": "x.com"})
        )

    assert out.raw.get("apollo_key_id") == apollo_key_id("apollo-secondaryyy")
    assert mock_client.post.await_count == 1
    assert mock_client.post.await_args.kwargs["headers"]["X-Api-Key"] == "apollo-secondaryyy"
