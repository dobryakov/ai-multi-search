from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.cache.redis import Cache
from app.config import Settings
from app.providers.base import ProviderRequest
from app.providers.cooldown import ProviderCooldownout
from app.providers.serper_keys import serper_key_cooldown_name, serper_key_id
from app.providers.web_serper import SerperProvider


def test_resolved_serper_keys_single():
    s = Settings(serper_api_key="serper-aaa", serper_api_keys="")
    assert s.resolved_serper_keys() == ["serper-aaa"]
    assert s.resolved_serper_key() == "serper-aaa"


def test_resolved_serper_keys_pool_overrides_and_dedupes():
    s = Settings(
        serper_api_key="serper-ignored",
        serper_api_keys=" serper-one ,serper-two, serper-one ,",
    )
    assert s.resolved_serper_keys() == ["serper-one", "serper-two"]
    assert s.resolved_serper_key() == "serper-one"


def test_resolved_serper_keys_empty():
    s = Settings(serper_api_key="", serper_api_keys="")
    assert s.resolved_serper_keys() == []
    assert s.resolved_serper_key() == ""


def test_serper_key_id_stable_suffix():
    assert serper_key_id("5f1b0b3b165af0fcddfb4dc50cbc12119ee1bca0") == "serper:9ee1bca0"
    assert serper_key_id("ff01e127a462dffec02dbe0fc895de1c6bc3e005") == "serper:6bc3e005"


@pytest.mark.asyncio
async def test_failover_on_429_uses_second_key():
    settings = Settings(
        serper_api_key="",
        serper_api_keys="serper-primaryxxxx,serper-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = SerperProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://google.serper.dev/search")
    resp_429 = httpx.Response(429, request=req, text="rate limited")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "organic": [
                {
                    "title": "Hit",
                    "link": "https://example.com",
                    "snippet": "ok",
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

    with patch("app.providers.web_serper.get_http_client", return_value=mock_client):
        out = await provider.run(ProviderRequest(query="openai", limit=3))

    assert len(out.results) == 1
    assert out.results[0].url == "https://example.com"
    assert out.raw.get("serper_key_id") == serper_key_id("serper-secondaryyy")
    assert await cooldown.is_active(serper_key_cooldown_name("serper-primaryxxxx"))
    assert not await cooldown.is_active(serper_key_cooldown_name("serper-secondaryyy"))
    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_no_failover_on_400():
    settings = Settings(
        serper_api_keys="serper-primaryxxxx,serper-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = SerperProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://google.serper.dev/search")
    resp_400 = httpx.Response(400, request=req, text="bad request")

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=httpx.HTTPStatusError("bad", request=req, response=resp_400)
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.web_serper.get_http_client", return_value=mock_client):
        with pytest.raises(httpx.HTTPStatusError):
            await provider.run(ProviderRequest(query="q", limit=1))

    assert mock_client.post.await_count == 1
    assert not await cooldown.is_active(serper_key_cooldown_name("serper-primaryxxxx"))


@pytest.mark.asyncio
async def test_failover_on_400_not_enough_credits():
    settings = Settings(
        serper_api_keys="serper-primaryxxxx,serper-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    provider = SerperProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://google.serper.dev/search")
    resp_400 = httpx.Response(
        400,
        request=req,
        text='{"message":"Not enough credits","statusCode":400}',
    )
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "organic": [
                {
                    "title": "Hit",
                    "link": "https://example.com",
                    "snippet": "ok",
                }
            ]
        },
    )
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(
        side_effect=[
            httpx.HTTPStatusError(
                "Client error '400 Bad Request' for url 'https://google.serper.dev/search'",
                request=req,
                response=resp_400,
            ),
            resp_ok,
        ]
    )
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.web_serper.get_http_client", return_value=mock_client):
        out = await provider.run(ProviderRequest(query="openai", limit=3))

    assert len(out.results) == 1
    assert out.raw.get("serper_key_id") == serper_key_id("serper-secondaryyy")
    assert await cooldown.is_active(serper_key_cooldown_name("serper-primaryxxxx"))
    assert not await cooldown.is_active(serper_key_cooldown_name("serper-secondaryyy"))
    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_skip_already_cooling_key():
    settings = Settings(
        serper_api_keys="serper-primaryxxxx,serper-secondaryyy",
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    cooldown = ProviderCooldownout(cache=cache, settings=settings)
    await cooldown.mark(serper_key_cooldown_name("serper-primaryxxxx"), "manual")
    provider = SerperProvider(settings=settings, cooldown=cooldown)

    req = httpx.Request("POST", "https://google.serper.dev/search")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "organic": [{"title": "t", "link": "https://x", "snippet": "s"}],
        },
    )
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=resp_ok)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.web_serper.get_http_client", return_value=mock_client):
        out = await provider.run(ProviderRequest(query="q", limit=1))

    assert out.raw.get("serper_key_id") == serper_key_id("serper-secondaryyy")
    assert mock_client.post.await_count == 1
    assert mock_client.post.await_args.kwargs["headers"]["X-API-KEY"] == "serper-secondaryyy"
