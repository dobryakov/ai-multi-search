from __future__ import annotations

import os
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ai-multi-search"
    public_base_url: str = "http://127.0.0.1:18100"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    # Directory for rotating app.log (mounted to host ./logs in docker-compose).
    log_dir: str = "logs"

    # Comma-separated bearer keys. Empty = fail-closed (API/MCP refuse requests).
    api_keys: str = ""

    redis_url: str = "redis://redis:6379/0"
    cache_ttl_seconds: int = 900
    # /v1/scrape page cache; search/contact keep CACHE_TTL_SECONDS.
    scrape_cache_ttl_seconds: int = 86400
    rate_limit_per_minute: int = 60
    # Skip providers after 401/402/403/429 (or quota-like errors) for this many seconds.
    provider_cooldown_seconds: int = 900

    # OpenRouter / Jev (Decisions API). Prefer OPENROUTER_API_KEY if LLM_API_KEY empty.
    openrouter_api_key: str = ""
    llm_base_url: str = "https://openrouter.ai/api"
    llm_api_key: str = ""
    llm_model: str = "typesafe/jev-1.14"
    intent_confidence_threshold: float = 0.55
    llm_timeout_seconds: float = 12.0
    # Cheap OpenRouter chat model for post-search entity structuring.
    structure_model: str = "google/gemini-2.5-flash-lite"
    structure_timeout_seconds: float = 15.0
    # Company enrich fan-out (engage research): hits per facet + delay between SERPs.
    enrich_facet_limit: int = 3
    enrich_facet_delay_ms: int = 300

    # Provider keys / URLs
    searxng_url: str = ""
    # Comma-separated SearXNG engine names passed as ?engines=…
    # Engines that work through datacenter proxy egress (Google/DDG/Brave CAPTCHA).
    searxng_engines: str = "bing,yahoo,yandex"
    brave_api_key: str = ""
    serper_api_key: str = ""
    # Optional comma-separated Serper key pool (ordered failover).
    # When set, replaces the single-key list; otherwise [serper_api_key]
    # (or legacy SERPER_DEV_API_KEY).
    serper_api_keys: str = ""
    serpapi_api_key: str = ""
    tavily_api_key: str = ""
    firecrawl_api_key: str = ""
    # Optional comma-separated Firecrawl key pool (ordered failover).
    # When set, replaces the single-key list; otherwise [firecrawl_api_key].
    firecrawl_api_keys: str = ""
    firecrawl_base_url: str = "https://api.firecrawl.dev"
    scrapingdog_api_key: str = ""
    # LinkedIn Profile API (`/profile`): premium proxies. Default on — without
    # premium Scrapingdog often returns 400 / thin payloads for LinkedIn.
    scrapingdog_linkedin_premium: bool = True
    crawl4ai_url: str = ""

    # Contact enrichment providers (contact_enrich capability).
    apollo_api_key: str = ""
    # Optional comma-separated Apollo key pool (ordered failover).
    # When set, replaces the single-key list; otherwise [apollo_api_key].
    apollo_api_keys: str = ""
    hunter_api_key: str = ""
    dropcontact_api_key: str = ""
    # Firecrawl Alexandria contact path (anymailfinder decision-maker + verify).
    # Off by default: a hit spends Firecrawl credits from the same monthly
    # scrape/search budget. Reuses firecrawl_api_key unless a dedicated key is
    # set. When enabled, runs after Apollo/Hunter/Dropcontact.
    firecrawl_contact_enrich_enabled: bool = False
    firecrawl_contact_api_key: str = ""
    # Optional per-record USD estimates surfaced in usage.cost_usd. These APIs
    # bill in credits, not USD, so leave 0.0 unless you want an estimate.
    apollo_cost_per_contact_usd: float = 0.0
    hunter_cost_per_request_usd: float = 0.0
    dropcontact_cost_per_request_usd: float = 0.0
    firecrawl_contact_cost_per_contact_usd: float = 0.0
    # AI web-search fallback for contact_enrich (OpenRouter Perplexity).
    # Gated per-request via ContactEnrichRequest.ai_search (default False);
    # these settings only pick model / timeout when the caller opts in.
    perplexity_contact_model: str = "perplexity/sonar-pro-search"
    perplexity_contact_timeout_seconds: float = 45.0

    def resolved_firecrawl_keys(self) -> list[str]:
        """Ordered unique Firecrawl API keys (pool or single FIRECRAWL_API_KEY)."""
        raw = self.firecrawl_api_keys.strip()
        if raw:
            out: list[str] = []
            seen: set[str] = set()
            for part in raw.split(","):
                key = part.strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                out.append(key)
            return out
        single = self.firecrawl_api_key.strip()
        return [single] if single else []

    def resolved_apollo_keys(self) -> list[str]:
        """Ordered unique Apollo API keys (pool or single APOLLO_API_KEY)."""
        raw = self.apollo_api_keys.strip()
        if raw:
            out: list[str] = []
            seen: set[str] = set()
            for part in raw.split(","):
                key = part.strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                out.append(key)
            return out
        single = self.apollo_api_key.strip()
        return [single] if single else []

    def resolved_apollo_key(self) -> str:
        """First Apollo key (pool or APOLLO_API_KEY)."""
        keys = self.resolved_apollo_keys()
        return keys[0] if keys else ""

    def resolved_firecrawl_contact_key(self) -> str:
        if self.firecrawl_contact_api_key.strip():
            return self.firecrawl_contact_api_key.strip()
        keys = self.resolved_firecrawl_keys()
        return keys[0] if keys else ""

    http_timeout_seconds: float = 30.0
    scrape_max_bytes: int = 2_000_000

    # Outbound proxy pool (direct-fetch scrape providers only, e.g. trafilatura).
    # Off by default. The list is a secret file (git-ignored), one proxy per
    # line as host:port:user:pass (Webshare download format) or host:port.
    # Missing or malformed file => pool stays empty and requests run directly.
    proxy_enabled: bool = False
    proxy_list_file: str = "secrets/proxies.txt"
    # Per-proxy quarantine after a transport/proxy failure (separate from the
    # provider-level PROVIDER_COOLDOWN_SECONDS).
    proxy_cooldown_seconds: int = 600

    @field_validator("api_keys", mode="before")
    @classmethod
    def _strip_keys(cls, value: object) -> object:
        return value if value is not None else ""

    def api_key_set(self) -> set[str]:
        return {k.strip() for k in self.api_keys.split(",") if k.strip()}

    def resolved_llm_api_key(self) -> str:
        if self.llm_api_key.strip():
            return self.llm_api_key.strip()
        if self.openrouter_api_key.strip():
            return self.openrouter_api_key.strip()
        return os.getenv("OPENROUTER_API_KEY", "").strip()

    def llm_configured(self) -> bool:
        return bool(self.resolved_llm_api_key())

    def decisions_url(self) -> str:
        base = (self.llm_base_url or "https://openrouter.ai/api").rstrip("/")
        if base.endswith("/alpha/decisions"):
            return base
        if base.endswith("/v1"):
            return base[: -len("/v1")] + "/alpha/decisions"
        if base.endswith("/alpha"):
            return base + "/decisions"
        return base + "/alpha/decisions"

    def resolved_serper_keys(self) -> list[str]:
        """Ordered unique Serper API keys (pool or single SERPER_API_KEY)."""
        raw = self.serper_api_keys.strip()
        if raw:
            out: list[str] = []
            seen: set[str] = set()
            for part in raw.split(","):
                key = part.strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                out.append(key)
            return out
        single = self.serper_api_key.strip()
        if single:
            return [single]
        legacy = os.getenv("SERPER_DEV_API_KEY", "").strip()
        return [legacy] if legacy else []

    def resolved_serper_key(self) -> str:
        """First Serper key (pool or SERPER_API_KEY / legacy SERPER_DEV_API_KEY)."""
        keys = self.resolved_serper_keys()
        return keys[0] if keys else ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
