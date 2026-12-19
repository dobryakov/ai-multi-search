from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.enrich.contact_normalize import (
    apex_domain,
    confidence_from_percent,
    normalize_anymailfinder_status,
    normalize_apollo_email_status,
    normalize_hunter_status,
    role_to_decision_categories,
)
from app.normalize.schema import Contact, ContactEnrichRequest
from app.providers.base import ProviderRequest, ProviderResponse
from app.providers.contact_apollo import ApolloContactProvider
from app.providers.contact_firecrawl import FirecrawlContactProvider
from app.providers.contact_hunter import HunterContactProvider
from app.providers.contact_perplexity import PerplexityContactProvider
from app.providers.errors import ProviderEndpointError
from app.services.search import SearchService, _sendable_goal_met


def test_sendable_goal_rejects_blocked_and_wrong_person():
    contacts = [
        Contact(full_name="Jane Doe", email="privacy@acme.com", email_status="valid"),
        Contact(full_name="John Smith", email="john@acme.com", email_status="valid"),
    ]
    assert _sendable_goal_met(contacts, "Jane Doe") is False
    assert _sendable_goal_met(contacts, None) is True
    contacts.append(Contact(full_name="Jane Doe", email="jane@acme.com", email_status="valid"))
    assert _sendable_goal_met(contacts, "Jane Doe") is True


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


@pytest.mark.asyncio
async def test_hunter_role_filter_token_match():
    """Token-based filter: 'Head of Marketing' matches position 'VP Marketing'."""
    settings = Settings(hunter_api_key="test-key")
    provider = HunterContactProvider(settings)
    payload = {
        "data": {
            "emails": [
                {
                    "value": "vp@acme.com",
                    "first_name": "Alice",
                    "last_name": "Wu",
                    "position": "VP Marketing",
                    "confidence": 90,
                    "verification": {"status": "deliverable"},
                    "sources": [],
                },
                {
                    "value": "eng@acme.com",
                    "first_name": "Bob",
                    "last_name": "Lee",
                    "position": "Software Engineer",
                    "confidence": 80,
                    "verification": {"status": "deliverable"},
                    "sources": [],
                },
            ]
        }
    }
    client = _mock_client(get_json=payload)
    with patch("app.providers.contact_hunter.get_http_client", return_value=client):
        out = await provider.run(
            ProviderRequest(
                query="",
                extra={"domain": "acme.com", "target_role": "head of marketing", "limit": 10},
            )
        )
    contacts = out.raw["contacts"]
    # "marketing" token matches "VP Marketing" but not "Software Engineer"
    assert len(contacts) == 1
    assert contacts[0]["email"] == "vp@acme.com"


def test_provider_availability_gated_by_key():
    assert ApolloContactProvider(
        Settings(apollo_api_key="", apollo_api_keys="")
    ).available() is False
    assert ApolloContactProvider(Settings(apollo_api_key="k")).available() is True
    assert ApolloContactProvider(
        Settings(apollo_api_key="", apollo_api_keys="k1,k2")
    ).available() is True
    assert HunterContactProvider(Settings(hunter_api_key="k")).available() is True


# ---------------------------------------------------------------- service / chain


def _service_no_keys() -> SearchService:
    settings = Settings(
        apollo_api_key="",
        apollo_api_keys="",
        hunter_api_key="",
        dropcontact_api_key="",
        openrouter_api_key="",
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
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
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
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
    settings = Settings(
        apollo_api_key="a",
        hunter_api_key="h",
        openrouter_api_key="",
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
    )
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


# ---------------------------------------------------------------- firecrawl provider


@pytest.mark.asyncio
async def test_sendable_goal_continues_after_unknown_email():
    settings = Settings(
        apollo_api_key="a", hunter_api_key="h", openrouter_api_key="",
        firecrawl_api_key="", firecrawl_api_keys="", firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()
    from app.providers.base import ProviderResponse

    providers = service.manager.registry.providers_for("contact_enrich")
    providers[0].run = AsyncMock(return_value=ProviderResponse(raw={
        "contacts": [{"full_name": "Jane Doe", "role": "CEO",
                      "email": "jane@acme.com", "email_status": "unknown"}],
        "cost_usd": 0.01,
    }))
    providers[1].run = AsyncMock(return_value=ProviderResponse(raw={
        "contacts": [{"full_name": "John Smith", "role": "CTO",
                      "email": "john@acme.com", "email_status": "valid"}],
        "cost_usd": 0.02,
    }))
    resp = await service.contact_enrich(ContactEnrichRequest(
        name="Acme", domain="acme.com", person_name="Jane Doe", goal="sendable_email",
    ))
    assert resp.fallback_chain == ["apollo", "hunter"]
    assert [c.email_status for c in resp.contacts] == ["valid", "unknown"]
    assert resp.usage.cost_usd == 0.03
    assert providers[1].run.call_args.args[0].extra["person_name"] == "Jane Doe"


def test_anymailfinder_status_and_role_mapping():
    assert normalize_anymailfinder_status("valid") == "valid"
    assert normalize_anymailfinder_status("blacklisted") == "invalid"
    assert normalize_anymailfinder_status("not_found") == "unknown"
    assert normalize_anymailfinder_status("risky") == "catch_all"
    assert role_to_decision_categories("Head of Marketing") == ["marketing"]
    assert role_to_decision_categories("VP Sales") == ["sales"]
    assert role_to_decision_categories("ceo") == ["ceo"]
    assert role_to_decision_categories(None) == ["ceo", "marketing", "sales"]


def test_firecrawl_provider_availability():
    on = Settings(
        firecrawl_api_key="fc",
        firecrawl_api_keys="",
        firecrawl_contact_enrich_enabled=True,
    )
    assert FirecrawlContactProvider(on).available() is True
    off = Settings(
        firecrawl_api_key="fc",
        firecrawl_api_keys="",
        firecrawl_contact_enrich_enabled=False,
    )
    assert FirecrawlContactProvider(off).available() is False
    nokey = Settings(
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
    )
    assert FirecrawlContactProvider(nokey).available() is False


@pytest.mark.asyncio
async def test_firecrawl_provider_parses_alexandria_response():
    settings = Settings(firecrawl_api_key="fc", firecrawl_contact_enrich_enabled=True)
    provider = FirecrawlContactProvider(settings)
    payload = {
        "success": True,
        "data": {
            "alexandria": [
                {
                    "provider": "anymailfinder",
                    "capability": "people/decision-maker",
                    "creditsCost": 100,
                    "data": {
                        "decision_maker_category": "marketing",
                        "email": "cmo@acme.com",
                        "email_status": "valid",
                        "person_full_name": "Mia Marketing",
                        "person_job_title": "CMO",
                        "person_linkedin_url": "https://linkedin.com/in/mia",
                    },
                }
            ]
        },
    }
    client = _mock_client(post_responses=[payload])
    with patch(
        "app.providers.contact_firecrawl.get_http_client", return_value=client
    ):
        out = await provider.run(
            ProviderRequest(
                query="Acme",
                extra={"domain": "acme.com", "target_role": "Head of Marketing", "limit": 10},
            )
        )
    contacts = out.raw["contacts"]
    assert len(contacts) == 1
    assert contacts[0]["full_name"] == "Mia Marketing"
    assert contacts[0]["role"] == "CMO"
    assert contacts[0]["email"] == "cmo@acme.com"
    assert contacts[0]["email_status"] == "valid"
    assert contacts[0]["source_url"] == "https://linkedin.com/in/mia"
    # Correct Alexandria body + endpoint
    body = client.post.await_args.kwargs["json"]
    assert body["alexandria"]["provider"] == "anymailfinder"
    assert body["alexandria"]["capability"] == "people/decision-maker"
    assert body["alexandria"]["options"]["decision_maker_category"] == ["marketing"]
    assert body["alexandria"]["options"]["domain"] == "acme.com"
    assert client.post.await_args.args[0].endswith("/v2/scrape")


@pytest.mark.asyncio
async def test_firecrawl_403_raises_provider_endpoint_error():
    settings = Settings(firecrawl_api_key="fc", firecrawl_contact_enrich_enabled=True)
    provider = FirecrawlContactProvider(settings)
    import httpx

    resp = MagicMock()
    resp.status_code = 403
    resp.json.return_value = {"requiresAction": {"url": "https://firecrawl.dev/terms"}}
    err = httpx.HTTPStatusError(
        "403", request=httpx.Request("POST", "https://api.firecrawl.dev/v2/scrape"), response=resp
    )
    resp.raise_for_status = MagicMock(side_effect=err)
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.post = AsyncMock(return_value=resp)
    with patch(
        "app.providers.contact_firecrawl.get_http_client", return_value=client
    ):
        with pytest.raises(ProviderEndpointError):
            await provider.run(
                ProviderRequest(query="Acme", extra={"domain": "acme.com", "target_role": "ceo"})
            )


@pytest.mark.asyncio
async def test_contact_enrich_firecrawl_primary_then_fallback():
    settings = Settings(
        firecrawl_api_key="fc",
        firecrawl_contact_enrich_enabled=True,
        apollo_api_key="a",
        hunter_api_key="h",
        openrouter_api_key="",
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()

    providers = service.manager.registry.providers_for("contact_enrich")
    assert providers[0].name == "firecrawl_contact"
    assert [p.name for p in providers[:3]] == ["firecrawl_contact", "apollo", "hunter"]

    # Firecrawl is the primary and returns a contact → it wins.
    providers[0].run = AsyncMock(  # type: ignore[method-assign]
        return_value=ProviderResponse(
            raw={
                "provider": "firecrawl_contact",
                "contacts": [
                    {
                        "full_name": "Mia Marketing",
                        "role": "CMO",
                        "email": "cmo@acme.com",
                        "email_status": "valid",
                        "confidence": 0.9,
                        "source_url": "https://linkedin.com/in/mia",
                    }
                ],
                "cost_usd": 0.0,
                "resolved_domain": "acme.com",
            }
        )
    )
    apollo_spy = AsyncMock()
    hunter_spy = AsyncMock()
    providers[1].run = apollo_spy  # type: ignore[method-assign]
    providers[2].run = hunter_spy  # type: ignore[method-assign]

    resp = await service.contact_enrich(
        ContactEnrichRequest(name="Acme", domain="acme.com", target_role="CMO")
    )
    assert resp.ok is True
    assert resp.provider_used == "firecrawl_contact"
    assert resp.contacts[0].email == "cmo@acme.com"
    apollo_spy.assert_not_called()
    hunter_spy.assert_not_called()


@pytest.mark.asyncio
async def test_contact_enrich_firecrawl_terms_falls_back_to_hunter():
    settings = Settings(
        firecrawl_api_key="fc",
        firecrawl_contact_enrich_enabled=True,
        apollo_api_key="a",
        hunter_api_key="h",
        openrouter_api_key="",
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()

    providers = service.manager.registry.providers_for("contact_enrich")
    providers[0].run = AsyncMock(  # firecrawl: terms not accepted
        side_effect=ProviderEndpointError(
            "firecrawl alexandria not available (HTTP 403)",
            endpoint="people/decision-maker",
            endpoint_attempts=[{"status_code": 403, "reason": "terms_or_not_enabled"}],
        )
    )
    providers[1].run = AsyncMock(  # apollo: empty
        return_value=ProviderResponse(raw={"provider": "apollo", "contacts": []})
    )
    providers[2].run = AsyncMock(  # hunter: has a contact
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

    resp = await service.contact_enrich(ContactEnrichRequest(domain="acme.com"))
    assert resp.ok is True
    assert resp.provider_used == "hunter"
    assert resp.fallback_chain == ["firecrawl_contact", "apollo", "hunter"]
    # The 403 terms error is recorded on the firecrawl attempt.
    fc_attempt = next(p for p in resp.usage.providers if p.provider == "firecrawl_contact")
    assert fc_attempt.outcome == "error"


def test_capabilities_endpoint_lists_contact_enrich(client):
    r = client.get("/v1/capabilities", headers={"Authorization": "Bearer test-key"})
    assert r.status_code == 200
    names = [c["name"] for c in r.json()["capabilities"]]
    assert "contact_enrich" in names


# ---------------------------------------------------------------- perplexity / ai_search


def test_ai_search_defaults_false():
    req = ContactEnrichRequest(domain="acme.com")
    assert req.ai_search is False


def test_perplexity_available_needs_openrouter_key():
    assert (
        PerplexityContactProvider(Settings(openrouter_api_key="", llm_api_key="")).available()
        is False
    )
    assert (
        PerplexityContactProvider(Settings(openrouter_api_key="sk-or")).available() is True
    )
    assert PerplexityContactProvider(Settings(openrouter_api_key="sk-or")).requires_ai_search is True
    assert PerplexityContactProvider(Settings(openrouter_api_key="sk-or")).priority == 50


@pytest.mark.asyncio
async def test_perplexity_parses_openrouter_json_and_caps_confidence():
    settings = Settings(openrouter_api_key="sk-or", perplexity_contact_model="perplexity/sonar-pro-search")
    provider = PerplexityContactProvider(settings)
    or_payload = {
        "id": "gen-1",
        "model": "perplexity/sonar-pro-search",
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "contacts": [
                                {
                                    "full_name": "Julian Lübke",
                                    "role": "Founder",
                                    "linkedin_url": "https://linkedin.com/in/julian",
                                    "email": None,
                                    "confidence": 0.95,
                                },
                                {
                                    "full_name": "Philipp Hoffmann",
                                    "role": "Founder",
                                    "linkedin_url": None,
                                    "email": "not-an-email",
                                    "confidence": 0.8,
                                },
                                {"full_name": "", "role": "CEO", "confidence": 1.0},
                            ]
                        }
                    ),
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url_citation": {
                                "url": "https://deeploi.io/imprint",
                                "title": "Imprint",
                                "start_index": 0,
                                "end_index": 0,
                            },
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "cost": 0.0123},
    }
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    http_resp = MagicMock()
    http_resp.raise_for_status = MagicMock()
    http_resp.json.return_value = or_payload
    client.post = AsyncMock(return_value=http_resp)

    with patch("app.providers.contact_perplexity.httpx.AsyncClient", return_value=client):
        resp = await provider.run(
            ProviderRequest(
                query="deeploi",
                extra={"domain": "deeploi.io", "limit": 5},
            )
        )

    contacts = resp.raw["contacts"]
    assert len(contacts) == 2
    assert contacts[0]["full_name"] == "Julian Lübke"
    assert contacts[0]["confidence"] == 0.55  # capped
    assert contacts[0]["source_url"] == ""
    assert contacts[0]["email_status"] == "unknown"
    assert contacts[0]["extra"]["source_url_precision"] == "none"
    assert contacts[0]["extra"]["citations"][0]["url"] == "https://deeploi.io/imprint"
    assert contacts[1]["email"] is None  # invalid email dropped
    assert resp.raw["cost_usd"] == 0.0123
    # Perplexity rejects json_object; request must not send response_format.
    posted = client.post.await_args.kwargs["json"]
    assert "response_format" not in posted


@pytest.mark.asyncio
async def test_contact_enrich_ai_search_off_skips_perplexity():
    settings = Settings(
        apollo_api_key="",
        apollo_api_keys="",
        hunter_api_key="",
        openrouter_api_key="sk-or",
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()

    providers = service.manager.registry.providers_for("contact_enrich")
    names = [p.name for p in providers]
    assert "perplexity_contact" in names
    perplexity = next(p for p in providers if p.name == "perplexity_contact")
    spy = AsyncMock()
    perplexity.run = spy  # type: ignore[method-assign]

    resp = await service.contact_enrich(
        ContactEnrichRequest(domain="acme.com", ai_search=False)
    )
    assert resp.ok is False
    assert "perplexity_contact" not in resp.fallback_chain
    assert resp.meta.get("ai_search") is False
    spy.assert_not_called()


@pytest.mark.asyncio
async def test_contact_enrich_ai_search_uses_perplexity_last():
    settings = Settings(
        apollo_api_key="a",
        hunter_api_key="",
        openrouter_api_key="sk-or",
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
    )
    service = SearchService(settings=settings)
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()

    providers = service.manager.registry.providers_for("contact_enrich")
    assert [p.name for p in providers] == ["apollo", "perplexity_contact"]

    async def empty_apollo(_request):  # noqa: ANN001
        return ProviderResponse(
            raw={
                "provider": "apollo",
                "contacts": [],
                "cost_usd": 0.0,
                "endpoint": "mixed_people/search",
            }
        )

    async def fake_perplexity(_request):  # noqa: ANN001
        return ProviderResponse(
            raw={
                "provider": "perplexity_contact",
                "contacts": [
                    {
                        "full_name": "Aaron Katz",
                        "role": "CEO",
                        "linkedin_url": "",
                        "email": None,
                        "email_status": "unknown",
                        "confidence": 0.55,
                        "source_url": "",
                        "extra": {
                            "provider": "perplexity_contact",
                            "source_url_precision": "none",
                            "citations": [],
                        },
                    }
                ],
                "cost_usd": 0.009,
                "endpoint": "chat/completions",
            }
        )

    providers[0].run = AsyncMock(side_effect=empty_apollo)  # type: ignore[method-assign]
    providers[1].run = AsyncMock(side_effect=fake_perplexity)  # type: ignore[method-assign]

    resp = await service.contact_enrich(
        ContactEnrichRequest(domain="clickhouse.com", ai_search=True)
    )
    assert resp.ok is True
    assert resp.provider_used == "perplexity_contact"
    assert resp.fallback_chain == ["apollo", "perplexity_contact"]
    assert resp.contacts[0].full_name == "Aaron Katz"
    assert resp.usage.cost_usd == 0.009
    assert resp.meta.get("ai_search") is True


@pytest.mark.asyncio
async def test_contact_enrich_perplexity_402_goes_cooldown():
    import httpx

    from app.cache.redis import Cache
    from app.providers.cooldown import ProviderCooldownout

    settings = Settings(
        apollo_api_key="",
        apollo_api_keys="",
        hunter_api_key="",
        openrouter_api_key="sk-or",
        firecrawl_api_key="",
        firecrawl_api_keys="",
        firecrawl_contact_api_key="",
        firecrawl_contact_enrich_enabled=False,
        provider_cooldown_seconds=600,
        redis_url="redis://localhost:9/0",
    )
    cache = Cache(settings)
    cache._redis = None
    service = SearchService(settings=settings)
    service.cache = cache
    service.cache.get_json = AsyncMock(return_value=None)
    service.cache.set_json = AsyncMock()
    service.usage.record_request = AsyncMock()
    service.usage.record_provider = AsyncMock()
    service.cooldown = ProviderCooldownout(cache=cache, settings=settings)

    providers = service.manager.registry.providers_for("contact_enrich")
    perplexity = next(p for p in providers if p.name == "perplexity_contact")

    async def boom(_request):  # noqa: ANN001
        req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
        resp = httpx.Response(402, request=req, text="Payment Required")
        raise httpx.HTTPStatusError("Payment Required", request=req, response=resp)

    perplexity.run = AsyncMock(side_effect=boom)  # type: ignore[method-assign]

    resp1 = await service.contact_enrich(
        ContactEnrichRequest(domain="acme.com", ai_search=True)
    )
    assert resp1.ok is False
    assert resp1.fallback_chain == ["perplexity_contact"]
    attempt = resp1.usage.providers[0]
    assert attempt.outcome == "error"
    assert attempt.cooldown_remaining_seconds == 600
    assert await service.cooldown.is_active("perplexity_contact")

    resp2 = await service.contact_enrich(
        ContactEnrichRequest(domain="acme.com", ai_search=True)
    )
    assert resp2.fallback_chain == ["perplexity_contact"]
    assert resp2.usage.providers[0].outcome == "skipped_cooldown"
