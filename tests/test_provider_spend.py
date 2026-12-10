from __future__ import annotations

from app.providers.spend import (
    extract_provider_spend,
    format_provider_spend,
    scrapingdog_credit_estimate,
)
from app.services.search import SearchService


def test_extract_firecrawl_search_credits_used():
    spend = extract_provider_spend(
        {
            "success": True,
            "creditsUsed": 2,
            "firecrawl_key_id": "fc:aeb9318d",
            "data": {"web": []},
        }
    )
    assert spend == {"credits": 2.0, "key_id": "fc:aeb9318d"}


def test_extract_firecrawl_scrape_metadata_credits():
    spend = extract_provider_spend(
        {
            "success": True,
            "data": {
                "markdown": "# hi",
                "metadata": {"title": "t", "creditsUsed": 1},
            },
            "firecrawl_key_id": "fc:33b15464",
        }
    )
    assert spend["credits"] == 1.0
    assert spend["key_id"] == "fc:33b15464"


def test_extract_contact_hint_and_cost():
    spend = extract_provider_spend(
        {
            "cost_usd": 0.05,
            "credits_hint": {"firecrawl_credits": 100},
            "firecrawl_key_id": "fc:deadbeef",
        }
    )
    assert spend == {
        "cost_usd": 0.05,
        "credits": 100.0,
        "key_id": "fc:deadbeef",
    }


def test_extract_endpoint_attempts_credits_sum():
    spend = extract_provider_spend(
        {
            "endpoint_attempts": [
                {"credits": 40, "category": "ceo"},
                {"credits": 60, "category": "cto"},
            ]
        }
    )
    assert spend == {"credits": 100.0}


def test_scrapingdog_credit_schedule():
    assert scrapingdog_credit_estimate(endpoint="google")["credits"] == 5
    assert scrapingdog_credit_estimate(
        endpoint="profile", profile_type="profile", premium=False
    )["credits"] == 50
    assert scrapingdog_credit_estimate(
        endpoint="profile", profile_type="profile", premium=True
    )["credits"] == 100
    assert scrapingdog_credit_estimate(
        endpoint="profile", profile_type="company"
    )["credits"] == 10


def test_extract_scrapingdog_estimated_credits():
    spend = extract_provider_spend(scrapingdog_credit_estimate(endpoint="google"))
    assert spend == {"credits": 5.0, "credits_estimated": True}


def test_format_provider_spend():
    text = format_provider_spend(
        [
            {"provider": "searxng", "outcome": "empty"},
            {
                "provider": "firecrawl_search",
                "credits": 2,
                "key_id": "fc:aeb9318d",
            },
            {
                "provider": "scrapingdog_google",
                "credits": 5,
                "credits_estimated": True,
            },
            {"provider": "hunter", "cost_usd": 0.01},
        ]
    )
    assert text == (
        "firecrawl_search:credits=2,key=fc:aeb9318d;"
        "scrapingdog_google:credits~5;hunter:cost_usd=0.01"
    )


def test_build_usage_sums_provider_and_openrouter_usd():
    service = SearchService.__new__(SearchService)
    usage = service._build_usage(
        provider_used="hunter",
        attempts=[
            {"provider": "hunter", "outcome": "ok", "latency_ms": 1, "cost_usd": 0.02},
            {
                "provider": "firecrawl_search",
                "outcome": "ok",
                "latency_ms": 1,
                "credits": 3,
            },
        ],
        openrouter_raw={"cost_usd": 0.001, "ok": True, "model": "jev"},
        cache_hit=False,
        latency_ms=10.0,
    )
    assert usage.cost_usd == 0.021
    assert usage.providers[0].cost_usd == 0.02
    assert usage.providers[1].credits == 3.0
