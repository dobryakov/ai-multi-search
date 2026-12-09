from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.enrich.contact_normalize import (
    apex_domain,
    confidence_from_percent,
    normalize_apollo_email_status,
    normalize_hunter_status,
)
from app.normalize.schema import ContactEnrichRequest
from app.providers.base import ProviderRequest
from app.providers.contact_apollo import ApolloContactProvider
from app.providers.contact_hunter import HunterContactProvider
from app.services.search import SearchService


# ---------------------------------------------------------------- normalizers


def test_normalize_email_statuses():
    assert normalize_apollo_email_status("verified") == "valid"
    assert normalize_apollo_email_status("bounced") == "invalid"
    assert normalize_apollo_email_status("guessed") == "unknown"
    assert normalize_apollo_email_status(None) == "unknown"
    assert normalize_hunter_status("deliverable") == "valid"
    assert normalize_hunter_status("undeliverable") == "invalid"
    assert normalize_hunter_status("accept_all") == "catch_all"
    assert normalize_hunter_status("whatever") == "unknown"


def test_apex_domain_and_confidence():
    assert apex_domain("https://www.Stripe.com/about") == "stripe.com"
    assert apex_domain("stripe.com") == "stripe.com"
    assert confidence_from_percent(95) == 0.95
    assert confidence_from_percent(0.8) == 0.8
    assert confidence_from_percent("nope") == 0.0


def test_request_requires_name_or_domain():
    with pytest.raises(ValueError):
        ContactEnrichRequest(target_role="CTO")
    ok = ContactEnrichRequest(domain="stripe.com")
    assert ok.domain == "stripe.com"


# ---------------------------------------------------------------- providers


def _mock_client(get_json=None, post_responses=None):
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    if get_json is not None:
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = get_json
        client.get = AsyncMock(return_value=resp)

    if post_responses is not None:
        posts = []
        for payload in post_responses:
            r = MagicMock()
            r.status_code = 200
            r.raise_for_status = MagicMock()
            r.json.return_value = payload
            posts.append(r)
        client.post = AsyncMock(side_effect=posts)
    return client


@pytest.mark.asyncio
async def test_apollo_people_search_and_match():
    settings = Settings(apollo_api_key="test-key")
    provider = ApolloContactProvider(settings)
    # 1) people search returns a locked email, 2) bulk_match reveals it.
    search_payload = {
        "people": [
            {
                "id": "p1",
                "name": "Jane Doe",
                "title": "Head of Marketing",
                "linkedin_url": "https://www.linkedin.com/in/janedoe",
                "email": "email_not_unlocked@domain.com",
                "organization": {"name": "Acme"},
            }
        ]
    }
    match_payload = {
        "matches": [
            {"id": "p1", "email": "jane@acme.com", "email_status": "verified"}
        ]
    }
    client = _mock_client(post_responses=[search_payload, match_payload])
    with patch(
        "app.providers.contact_apollo.get_http_client", return_value=client
    ):
        out = await provider.run(
            ProviderRequest(
                query="Acme",
                extra={"domain": "acme.com", "target_role": "Head of Marketing", "limit": 10},
            )
        )

    contacts = out.raw["contacts"]
    assert len(contacts) == 1
    assert contacts[0]["full_name"] == "Jane Doe"
    assert contacts[0]["role"] == "Head of Marketing"
    assert contacts[0]["email"] == "jane@acme.com"
    assert contacts[0]["email_status"] == "valid"
    assert contacts[0]["source_url"] == "https://www.linkedin.com/in/janedoe"
    # search body carried the domain + title filter
    first_body = client.post.await_args_list[0].kwargs["json"]
    assert first_body["q_organization_domains_list"] == ["acme.com"]
    assert first_body["person_titles"] == ["Head of Marketing"]


@pytest.mark.asyncio
async def test_hunter_domain_search_maps_contacts():
    settings = Settings(hunter_api_key="test-key")
    provider = HunterContactProvider(settings)
    payload = {
        "data": {
            "emails": [
                {
                    "value": "cto@acme.com",
                    "first_name": "John",
                    "last_name": "Smith",
                    "position": "CTO",
                    "confidence": 97,
                    "linkedin": "https://linkedin.com/in/johnsmith",
                    "verification": {"status": "valid"},
                    "sources": [{"uri": "https://acme.com/team"}],
                },
                {
                    "value": "sales@acme.com",
                    "first_name": "",
                    "last_name": "",
                    "position": "Sales",
                    "confidence": 50,
                    "verification": {"status": "accept_all"},
                },
            ]
        }
    }
    client = _mock_client(get_json=payload)
    with patch(
        "app.providers.contact_hunter.get_http_client", return_value=client
    ):
        out = await provider.run(
            ProviderRequest(query="", extra={"domain": "acme.com", "limit": 10})
        )
    contacts = out.raw["contacts"]
    assert len(contacts) == 2
    assert contacts[0]["email"] == "cto@acme.com"
    assert contacts[0]["email_status"] == "valid"
    assert contacts[0]["confidence"] == 0.97
    assert contacts[0]["source_url"] == "https://acme.com/team"
    assert contacts[1]["email_status"] == "catch_all"
    params = client.get.await_args.kwargs["params"]
    assert params["domain"] == "acme.com"
    assert params["api_key"] == "test-key"


@pytest.mark.asyncio
async def test_hunter_skips_without_domain():
    settings = Settings(hunter_api_key="test-key")
    provider = HunterContactProvider(settings)
    out = await provider.run(ProviderRequest(query="Acme", extra={"name": "Acme"}))
    assert out.raw["contacts"] == []
    assert out.raw["endpoint_attempts"][0]["reason"] == "no_domain"


def test_provider_availability_gated_by_key():
    assert ApolloContactProvider(Settings(apollo_api_key="")).available() is False
    assert ApolloContactProvider(Settings(apollo_api_key="k")).available() is True
    assert HunterContactProvider(Settings(hunter_api_key="k")).available() is True


# ---------------------------------------------------------------- service / chain


def _service_no_keys() -> SearchService:
    settings = Settings(
        apollo_api_key="",
        hunter_api_key="",
        dropcontact_api_key="",
        openrouter_api_key="",
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()
    return service


@pytest.mark.asyncio
async def test_contact_enrich_no_providers_configured():
    service = _service_no_keys()
    resp = await service.contact_enrich(
        ContactEnrichRequest(domain="acme.com"), api_key_hint="test"
    )
    assert resp.ok is False
    assert resp.failure is not None
    assert resp.failure.code == "no_providers"
    assert resp.contacts == []
    assert resp.usage.cost_usd == 0.0


@pytest.mark.asyncio
async def test_contact_enrich_chain_uses_first_with_contacts():
    settings = Settings(
        apollo_api_key="a",
        hunter_api_key="h",
        apollo_cost_per_contact_usd=0.05,
        openrouter_api_key="",
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()

    async def fake_apollo(request):  # noqa: ANN001
        from app.providers.base import ProviderResponse

        return ProviderResponse(
            raw={
                "provider": "apollo",
                "contacts": [
                    {
                        "full_name": "Jane Doe",
                        "role": "CMO",
                        "linkedin_url": "https://linkedin.com/in/jane",
                        "email": "jane@acme.com",
                        "email_status": "valid",
                        "confidence": 0.9,
                        "source_url": "https://linkedin.com/in/jane",
                    }
                ],
                "cost_usd": 0.05,
                "resolved_domain": "acme.com",
                "endpoint": "mixed_people/search",
            }
        )

    # Patch the Apollo provider instance in the registry.
    providers = service.manager.registry.providers_for("contact_enrich")
    assert providers[0].name == "apollo"
    providers[0].run = AsyncMock(side_effect=fake_apollo)  # type: ignore[method-assign]
    hunter_spy = AsyncMock()
    providers[1].run = hunter_spy  # type: ignore[method-assign]

    resp = await service.contact_enrich(
        ContactEnrichRequest(name="Acme", domain="acme.com", target_role="CMO"),
        api_key_hint="test",
    )
    assert resp.ok is True
    assert resp.provider_used == "apollo"
    assert len(resp.contacts) == 1
    assert resp.contacts[0].email == "jane@acme.com"
    assert resp.contacts[0].email_status == "valid"
    assert resp.usage.cost_usd == 0.05
    assert resp.domain == "acme.com"
    # First provider won → Hunter not called.
    hunter_spy.assert_not_called()
    service.cache.set_json.assert_awaited()


@pytest.mark.asyncio
async def test_contact_enrich_falls_through_to_hunter_on_empty():
    settings = Settings(apollo_api_key="a", hunter_api_key="h", openrouter_api_key="")
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()

    from app.providers.base import ProviderResponse

    providers = service.manager.registry.providers_for("contact_enrich")
    providers[0].run = AsyncMock(  # apollo returns nothing
        return_value=ProviderResponse(raw={"provider": "apollo", "contacts": []})
    )
    providers[1].run = AsyncMock(
        return_value=ProviderResponse(
            raw={
                "provider": "hunter",
                "contacts": [
                    {
                        "full_name": "John Smith",
                        "role": "CTO",
                        "email": "cto@acme.com",
                        "email_status": "valid",
                        "confidence": 0.9,
                        "source_url": "https://acme.com/team",
                    }
                ],
                "cost_usd": 0.0,
            }
        )
    )

    resp = await service.contact_enrich(
        ContactEnrichRequest(domain="acme.com"), api_key_hint="test"
    )
    assert resp.ok is True
    assert resp.provider_used == "hunter"
    assert resp.fallback_chain == ["apollo", "hunter"]
    assert resp.contacts[0].email == "cto@acme.com"


def test_capabilities_endpoint_lists_contact_enrich(client):
    r = client.get("/v1/capabilities", headers={"Authorization": "Bearer test-key"})
    assert r.status_code == 200
    names = [c["name"] for c in r.json()["capabilities"]]
    assert "contact_enrich" in names
