from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator


CapabilityName = Literal[
    "web_search",
    "person_search",
    "company_search",
    "scrape",
    "search_and_scrape",
    "contact_enrich",
]
CompanyEnrichFacet = Literal["culture", "hiring", "funding", "vendors", "initiatives"]
# Verification state of a discovered email, normalized across providers.
EmailStatus = Literal["valid", "catch_all", "invalid", "unknown"]


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    type: CapabilityName | None = None
    limit: int = Field(default=10, ge=1, le=50)
    language: str | None = None
    country: str | None = None
    scrape: bool = False
    exclude_scrapingdog: bool = False
    formats: list[str] = Field(default_factory=lambda: ["markdown"])
    # None = auto (on for person_search/company_search). True/False force.
    structured: bool | None = None
    # Opt-in engage research fan-out (company_search only). Default off.
    enrich: bool = False
    # Optional subset of engage facets. None keeps the full generic set.
    enrich_facets: list[CompanyEnrichFacet] | None = None
    # Short disambiguation hint such as an industry; used only by enrich queries.
    enrich_context: str | None = Field(default=None, max_length=200)
    # Optional provider allow-list (names as exposed by GET /v1/capabilities).
    # None = no provider-name filter. Chain order still follows registry priority.
    providers: list[str] | None = None
    # Optional maximum provider cost (same unit as GET /v1/capabilities cost).
    # None = no cost filter. Applied together with providers (intersection).
    max_cost: int | None = Field(default=None, ge=0)


class ScrapeRequest(BaseModel):
    url: HttpUrl
    formats: list[str] = Field(default_factory=lambda: ["markdown"])
    providers: list[str] | None = None
    max_cost: int | None = Field(default=None, ge=0)


class LinkedInProfileRequest(BaseModel):
    """Forced Scrapingdog LinkedIn Profile API (no SERP / fallback).

    Provide exactly one of ``id`` (vanity slug) or ``url`` (LinkedIn /in or /company).
    """

    type: Literal["person", "company"]
    id: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=500)
    # None → Settings.scrapingdog_linkedin_premium (default True).
    premium: bool | None = None


class ContactEnrichRequest(BaseModel):
    """Find decision-maker contacts for a company.

    Provide at least one of ``name`` or ``domain``. ``target_role`` narrows
    the people returned (e.g. "Head of Marketing", "CTO").

    ``ai_search`` (default False) opts into the last-resort OpenRouter /
    Perplexity web-search provider after structured contact providers.
    """

    name: str | None = Field(default=None, max_length=300)
    domain: str | None = Field(default=None, max_length=253)
    target_role: str | None = Field(default=None, max_length=200)
    person_name: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=10, ge=1, le=25)
    ai_search: bool = False
    goal: Literal["any_contact", "sendable_email"] = "any_contact"

    @model_validator(mode="after")
    def _require_name_or_domain(self) -> "ContactEnrichRequest":
        if not (self.name and self.name.strip()) and not (
            self.domain and self.domain.strip()
        ):
            raise ValueError("contact_enrich requires at least one of name or domain")
        return self


class Contact(BaseModel):
    full_name: str = ""
    role: str = ""
    linkedin_url: str = ""
    email: str | None = None
    email_status: EmailStatus = "unknown"
    # 0..1 confidence in the contact / email match.
    confidence: float = 0.0
    # GDPR provenance: where this record was sourced from.
    source_url: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class SearchResultItem(BaseModel):
    title: str = ""
    url: str = ""
    snippet: str = ""
    source: str = ""
    content: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class ScrapeResult(BaseModel):
    url: str
    title: str = ""
    markdown: str | None = None
    html: str | None = None
    text: str | None = None
    source: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class ProviderAttemptUsage(BaseModel):
    provider: str
    outcome: Literal["ok", "empty", "error", "skipped_cooldown"]
    latency_ms: float = 0.0
    error: str | None = None
    cooldown_remaining_seconds: int | None = None
    endpoint: str | None = None
    endpoint_attempts: list[dict[str, Any]] | None = None
    # When the upstream response exposes spend (Firecrawl credits, estimated USD, …).
    cost_usd: float | None = None
    credits: float | None = None
    credits_estimated: bool | None = None
    key_id: str | None = None


class FailureReason(BaseModel):
    """One provider attempt that did not yield a usable result."""

    provider: str
    outcome: Literal["empty", "error", "skipped_cooldown"]
    code: str
    message: str | None = None
    cooldown_remaining_seconds: int | None = None
    latency_ms: float = 0.0


class RequestFailure(BaseModel):
    """Top-level failure when the capability returned no usable results."""

    code: Literal[
        "all_providers_failed",
        "all_providers_cooldown",
        "empty_result",
        "no_providers",
    ]
    message: str
    reasons: list[FailureReason] = Field(default_factory=list)


class OpenRouterRequestUsage(BaseModel):
    model: str | None = None
    ok: bool = True
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    id: str | None = None
    error: str | None = None
    purpose: str | None = None
    parts: list[dict[str, Any]] | None = None


class RequestUsage(BaseModel):
    """Per-request spend / provider activity (this call only)."""

    cache_hit: bool = False
    latency_ms: float = 0.0
    provider_used: str | None = None
    providers: list[ProviderAttemptUsage] = Field(default_factory=list)
    openrouter: OpenRouterRequestUsage | None = None
    cost_usd: float = 0.0
    notes: str | None = (
        "cost_usd sums known USD for this request (OpenRouter/Jev + provider estimates). "
        "Provider-native credits (e.g. Firecrawl) are on providers[].credits when exposed. "
        "When results are empty, see top-level failure for a human-readable summary."
    )


class LinkedInProfileResponse(BaseModel):
    type: Literal["person", "company"]
    id: str
    url: str
    provider_used: str = "scrapingdog_profile"
    premium: bool = True
    profile: Any
    usage: RequestUsage = Field(default_factory=RequestUsage)
    meta: dict[str, Any] = Field(default_factory=dict)


class ContactEnrichResponse(BaseModel):
    capability: Literal["contact_enrich"] = "contact_enrich"
    company_name: str | None = None
    domain: str | None = None
    target_role: str | None = None
    provider_used: str | None = None
    fallback_chain: list[str] = Field(default_factory=list)
    contacts: list[Contact] = Field(default_factory=list)
    # True when at least one contact was returned.
    ok: bool = True
    failure: RequestFailure | None = None
    usage: RequestUsage = Field(default_factory=RequestUsage)
    meta: dict[str, Any] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    capability: CapabilityName
    provider_used: str | None = None
    fallback_chain: list[str] = Field(default_factory=list)
    results: list[SearchResultItem] = Field(default_factory=list)
    scrape_results: list[ScrapeResult] = Field(default_factory=list)
    # LLM-normalized entity object (person/company/web); null when skipped/failed.
    structured: dict[str, Any] | None = None
    # True when the capability returned at least one usable hit / scrape page.
    ok: bool = True
    # Populated when ok=false: stable code + per-provider reasons (also in logs).
    failure: RequestFailure | None = None
    usage: RequestUsage = Field(default_factory=RequestUsage)
    meta: dict[str, Any] = Field(default_factory=dict)


class ProviderInfo(BaseModel):
    name: str
    capability: CapabilityName
    available: bool
    priority: int
    cost: int
    cooldown: bool = False
    cooldown_remaining_seconds: int = 0
    cooldown_reason: str | None = None


class CapabilityInfo(BaseModel):
    name: CapabilityName
    available: bool
    providers: list[ProviderInfo]


class CapabilitiesResponse(BaseModel):
    capabilities: list[CapabilityInfo]
