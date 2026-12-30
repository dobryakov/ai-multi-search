from __future__ import annotations

import asyncio
import logging
import time
from typing import Any


_BLOCKED_CONTACT_LOCALS = {
    "privacy", "gdpr", "legal", "compliance", "support", "noreply",
    "donotreply", "abuse", "security", "careers", "jobs", "billing",
    "admin", "postmaster", "dpo", "recruiting",
}


def _canonical_providers(providers: list[str] | None) -> list[str] | None:
    """Order-insensitive cache identity for a provider allow-list."""
    if providers is None:
        return None
    return sorted(set(providers))


def _sendable_goal_met(contacts: list[Contact], person_name: str | None) -> bool:
    """Stop the provider chain only for a valid, usable address of the target."""
    target = " ".join((person_name or "").casefold().split())
    for contact in contacts:
        if not contact.email or contact.email_status != "valid":
            continue
        local = contact.email.split("@", 1)[0].split("+", 1)[0].lower()
        if "".join(c for c in local if c.isalnum()) in _BLOCKED_CONTACT_LOCALS:
            continue
        if target and " ".join(contact.full_name.casefold().split()) != target:
            continue
        return True
    return False

from app.cache.redis import Cache, get_cache
from app.config import Settings, get_settings
from app.enrich.company_facets import (
    ENRICH_PURPOSE,
    build_facet_queries,
    build_primary_company_query,
    company_name_for_facets,
    facet_meta_entry,
    merge_primary_and_facet_hits,
)
from app.intent.router import IntentRouter
from app.normalize.failure import format_failure_for_log, summarize_provider_attempts
from app.normalize.schema import (
    CapabilitiesResponse,
    CapabilityName,
    Contact,
    ContactEnrichRequest,
    ContactEnrichResponse,
    LinkedInProfileRequest,
    LinkedInProfileResponse,
    OpenRouterRequestUsage,
    ProviderAttemptUsage,
    RequestFailure,
    RequestUsage,
    ScrapeRequest,
    ScrapeResult,
    SearchRequest,
    SearchResponse,
    SearchResultItem,
)
from app.providers.base import ProviderRequest
from app.providers.cooldown import (
    ProviderCooldownout,
    cooldown_reason_from_error,
    get_provider_cooldown,
)
from app.providers.errors import ProviderEndpointError
from app.providers.manager import ProviderManager, build_default_manager
from app.providers.spend import (
    extract_provider_spend,
    format_provider_spend,
    scrapingdog_credit_estimate,
)
from app.providers.scrapingdog_profile import (
    COOLDOWN_ALIASES,
    PROVIDER_NAME as SCRAPINGDOG_PROFILE,
    fetch_scrapingdog_profile,
    resolve_premium,
    resolve_profile_id,
    unwrap_profile_payload,
)
from app.structure.extractor import (
    StructureExtractor,
    merge_openrouter_usage,
    want_structured,
)
from app.usage.tracker import UsageTracker, get_usage_tracker

logger = logging.getLogger(__name__)


class SearchService:
    def __init__(
        self,
        manager: ProviderManager | None = None,
        intent: IntentRouter | None = None,
        cache: Cache | None = None,
        usage: UsageTracker | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.usage = usage or get_usage_tracker()
        if manager is None:
            self.cooldown = get_provider_cooldown()
            self.manager = build_default_manager(
                self.settings, usage=self.usage, cooldown=self.cooldown
            )
        else:
            self.manager = manager
            self.cooldown = manager.cooldown
        self.intent = intent or IntentRouter(self.settings)
        self.cache = cache or get_cache()
        self.structure = StructureExtractor(self.settings)

    async def capabilities(self) -> CapabilitiesResponse:
        desc = self.manager.registry.describe()
        cooling = await self.cooldown.active_map()
        for cap in desc.capabilities:
            for provider in cap.providers:
                info = cooling.get(provider.name)
                if not info:
                    continue
                provider.cooldown = True
                provider.cooldown_remaining_seconds = int(info.get("remaining_seconds") or 0)
                provider.cooldown_reason = info.get("reason")
                provider.available = False
            # Capability is live if any configured provider is not cooling down.
            cap.available = any(p.available for p in cap.providers)
        return desc

    async def usage_snapshot(self) -> dict[str, Any]:
        return await self.usage.snapshot()

    async def _record_openrouter(self, usage: dict[str, Any] | None) -> None:
        if not usage:
            return
        await self.usage.record_openrouter(
            ok=bool(usage.get("ok", True)),
            model=str(usage.get("model") or self.settings.llm_model),
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cost=float(usage.get("cost_usd") or 0.0),
        )

    @staticmethod
    def _openrouter_block(raw: dict[str, Any] | None) -> OpenRouterRequestUsage | None:
        if not raw:
            return None
        parts = raw.get("parts")
        return OpenRouterRequestUsage(
            model=raw.get("model"),
            ok=bool(raw.get("ok", True)),
            input_tokens=int(raw.get("input_tokens") or 0),
            output_tokens=int(raw.get("output_tokens") or 0),
            cost_usd=float(raw.get("cost_usd") or 0.0),
            id=raw.get("id"),
            error=raw.get("error"),
            purpose=raw.get("purpose"),
            parts=parts if isinstance(parts, list) else None,
        )

    @staticmethod
    def _provider_blocks(attempts: list[dict[str, Any]] | None) -> list[ProviderAttemptUsage]:
        out: list[ProviderAttemptUsage] = []
        for item in attempts or []:
            outcome = item.get("outcome") or "error"
            if outcome not in {"ok", "empty", "error", "skipped_cooldown"}:
                outcome = "error"
            cost_usd = item.get("cost_usd")
            credits = item.get("credits")
            out.append(
                ProviderAttemptUsage(
                    provider=str(item.get("provider") or "unknown"),
                    outcome=outcome,  # type: ignore[arg-type]
                    latency_ms=float(item.get("latency_ms") or 0.0),
                    error=item.get("error"),
                    cooldown_remaining_seconds=item.get("cooldown_remaining_seconds"),
                    endpoint=item.get("endpoint"),
                    endpoint_attempts=item.get("endpoint_attempts"),
                    cost_usd=float(cost_usd) if cost_usd is not None else None,
                    credits=float(credits) if credits is not None else None,
                    credits_estimated=bool(item["credits_estimated"])
                    if item.get("credits_estimated") is not None
                    else None,
                    key_id=str(item["key_id"]) if item.get("key_id") else None,
                )
            )
        return out

    def _build_usage(
        self,
        *,
        provider_used: str | None,
        attempts: list[dict[str, Any]] | None,
        openrouter_raw: dict[str, Any] | None,
        cache_hit: bool,
        latency_ms: float,
    ) -> RequestUsage:
        openrouter = self._openrouter_block(openrouter_raw)
        providers = self._provider_blocks(attempts)
        provider_cost = sum(float(p.cost_usd or 0.0) for p in providers)
        or_cost = float(openrouter.cost_usd) if openrouter else 0.0
        return RequestUsage(
            cache_hit=cache_hit,
            latency_ms=round(latency_ms, 1),
            provider_used=provider_used,
            providers=providers,
            openrouter=openrouter,
            cost_usd=round(or_cost + provider_cost, 6),
        )

    @staticmethod
    def _apply_outcome(
        response: SearchResponse,
        *,
        attempts: list[dict[str, Any]] | None,
    ) -> RequestFailure | None:
        """Set ``ok`` / ``failure`` from results + provider attempts."""
        has_hits = bool(response.results)
        has_pages = any(
            (p.markdown or p.text or p.html or "").strip()
            for p in response.scrape_results
        )
        ok = has_hits or has_pages
        response.ok = ok
        if ok:
            response.failure = None
            return None
        failure = summarize_provider_attempts(
            attempts, capability=response.capability
        )
        if failure is None and not (attempts or []):
            failure = RequestFailure(
                code="no_providers",
                message=f"{response.capability} failed: no providers attempted",
                reasons=[],
            )
        elif failure is None:
            failure = RequestFailure(
                code="empty_result",
                message=f"{response.capability} failed: empty result with no provider errors",
                reasons=[],
            )
        response.failure = failure
        # Keep a compact copy in meta for older clients that only read meta.
        response.meta = {
            **(response.meta or {}),
            "failure_code": failure.code,
            "failure_message": failure.message,
        }
        return failure

    def _log_request(
        self,
        *,
        capability: str,
        query: str,
        provider_used: str | None,
        fallback_chain: list[str],
        latency_ms: float,
        status: str,
        api_key_hint: str = "",
        error: str | None = None,
        openrouter_usage: dict[str, Any] | None = None,
        provider_attempts: list[dict[str, Any]] | None = None,
        failure: RequestFailure | None = None,
    ) -> None:
        or_cost = (openrouter_usage or {}).get("cost_usd")
        failure_bit = format_failure_for_log(failure)
        spend_bit = format_provider_spend(provider_attempts)
        line = (
            "search capability=%s status=%s provider=%s latency_ms=%.1f key=%s chain=%s "
            "openrouter_cost=%s provider_spend=%s attempts=%s query=%r%s%s"
        )
        args = (
            capability,
            status,
            provider_used,
            latency_ms,
            api_key_hint or "-",
            ",".join(fallback_chain),
            or_cost,
            spend_bit or "-",
            len(provider_attempts or []),
            query[:200],
            f" error={error}" if error else "",
            f" failure={failure_bit}" if failure_bit else "",
        )
        if status in {"empty", "error"}:
            logger.warning(line, *args)
            if failure and failure.reasons:
                for reason in failure.reasons:
                    logger.warning(
                        "search provider_failure capability=%s provider=%s outcome=%s "
                        "code=%s cooldown_s=%s latency_ms=%.1f message=%r",
                        capability,
                        reason.provider,
                        reason.outcome,
                        reason.code,
                        reason.cooldown_remaining_seconds,
                        reason.latency_ms,
                        (reason.message or "")[:300],
                    )
        else:
            logger.info(line, *args)

    async def search(self, req: SearchRequest, *, api_key_hint: str = "") -> SearchResponse:
        started = time.perf_counter()
        decision = await self.intent.route(req.query, req.type)
        await self._record_openrouter(decision.openrouter_usage)
        capability: CapabilityName = decision.capability
        if req.scrape and capability == "web_search":
            capability = "search_and_scrape"

        do_structure = want_structured(req.structured, capability)
        do_enrich = bool(req.enrich) and capability == "company_search"
        enrich_facets = list(req.enrich_facets) if req.enrich_facets is not None else None
        # Reject impossible provider filters before cache lookup or any provider call.
        if req.providers is not None or req.max_cost is not None:
            if capability == "search_and_scrape":
                validation_caps: list[CapabilityName] = ["web_search", "scrape"]
            elif capability == "scrape":
                validation_caps = ["scrape"]
            elif do_enrich:
                validation_caps = ["web_search"]
            else:
                validation_caps = [capability]
            for validation_cap in validation_caps:
                self.manager.validate_selection(
                    validation_cap,
                    providers=req.providers,
                    max_cost=req.max_cost,
                    exclude_scrapingdog=req.exclude_scrapingdog,
                )
        cache_params = {
            "limit": req.limit,
            "language": req.language,
            "country": req.country,
            "scrape": req.scrape,
            "exclude_scrapingdog": req.exclude_scrapingdog,
            "formats": req.formats,
            "type": req.type,
            "structured": do_structure,
            "enrich": do_enrich,
            "enrich_facets": enrich_facets,
            "enrich_context": req.enrich_context,
            "providers": _canonical_providers(req.providers),
            "max_cost": req.max_cost,
            "company_enrich_schema": 3,
        }
        cache_key = self.cache.make_key(capability, decision.normalized_query, cache_params)
        cached = await self.cache.get_json(cache_key)
        if cached:
            response = SearchResponse.model_validate(cached)
            latency_ms = (time.perf_counter() - started) * 1000
            # Cache hit: reuse stored provider activity, attach fresh OpenRouter cost for this call.
            prior_attempts = [
                a.model_dump() if hasattr(a, "model_dump") else a
                for a in (response.usage.providers if response.usage else [])
            ] or list(response.meta.get("provider_attempts") or [])
            combined_or = merge_openrouter_usage(
                decision.openrouter_usage,
                response.meta.get("structure_usage") if isinstance(response.meta, dict) else None,
            )
            response.meta = {
                **(response.meta or {}),
                "intent_source": decision.source,
                "confidence": decision.confidence,
                "cache_hit": True,
                "structured": bool(response.structured),
            }
            response.usage = self._build_usage(
                provider_used=response.provider_used,
                attempts=prior_attempts,
                openrouter_raw=combined_or or decision.openrouter_usage,
                cache_hit=True,
                latency_ms=latency_ms,
            )
            failure = self._apply_outcome(response, attempts=prior_attempts)
            status = "ok" if response.ok else "empty"
            await self.usage.record_request(
                capability=capability, status=status, cache_hit=True
            )
            self._log_request(
                capability=capability,
                query=req.query,
                provider_used=response.provider_used,
                fallback_chain=response.fallback_chain,
                latency_ms=latency_ms,
                status=status,
                api_key_hint=api_key_hint,
                openrouter_usage=combined_or or decision.openrouter_usage,
                provider_attempts=prior_attempts,
                failure=failure,
            )
            return response

        provider_attempts: list[dict[str, Any]] = []
        structure_usage: dict[str, Any] | None = None
        try:
            if capability == "scrape":
                url = str(decision.entities.get("url") or decision.normalized_query)
                scrape_resp = await self._scrape_url(
                    url,
                    req.formats,
                    providers=req.providers,
                    max_cost=req.max_cost,
                )
                provider_attempts = scrape_resp["attempts"]
                response = SearchResponse(
                    capability="scrape",
                    provider_used=scrape_resp["provider_used"],
                    fallback_chain=scrape_resp["fallback_chain"],
                    scrape_results=scrape_resp["results"],
                    meta={
                        "intent_source": decision.source,
                        "confidence": decision.confidence,
                        "cache_hit": bool(scrape_resp.get("cache_hit")),
                    },
                )
            elif capability == "search_and_scrape":
                response = await self._search_and_scrape(req, decision.normalized_query, decision)
                provider_attempts = [
                    a.model_dump() if hasattr(a, "model_dump") else a
                    for a in (response.usage.providers if response.usage else [])
                ]
            else:
                company_name = company_name_for_facets(
                    decision.normalized_query or req.query
                )
                primary_query = (
                    build_primary_company_query(
                        company_name, req.enrich_context or ""
                    )
                    if do_enrich
                    else decision.normalized_query
                )
                provider_req = ProviderRequest(
                    query=primary_query,
                    limit=req.limit,
                    language=req.language,
                    country=req.country,
                    extra={"exclude_scrapingdog": req.exclude_scrapingdog},
                    providers=req.providers,
                    max_cost=req.max_cost,
                )
                primary_capability = "web_search" if do_enrich else capability
                raw, used, chain, attempts = await self.manager.execute(
                    primary_capability, provider_req
                )
                provider_attempts = attempts
                response = SearchResponse(
                    capability=capability,
                    provider_used=used,
                    fallback_chain=chain,
                    results=raw.results,
                    meta={
                        "intent_source": decision.source,
                        "confidence": decision.confidence,
                        "cache_hit": False,
                        "errors": raw.raw.get("errors"),
                    },
                )
                if do_enrich:
                    enrich_out = await self._enrich_company_facets(
                        company_query=decision.normalized_query or req.query,
                        primary=list(response.results),
                        language=req.language,
                        country=req.country,
                        facet_allowlist=enrich_facets,
                        context=req.enrich_context or "",
                        exclude_scrapingdog=req.exclude_scrapingdog,
                        providers=req.providers,
                        max_cost=req.max_cost,
                    )
                    response.results = enrich_out["results"]
                    response.meta["enrich"] = True
                    response.meta["enrich_purpose"] = ENRICH_PURPOSE
                    response.meta["facets"] = enrich_out["facets"]
                    response.meta["enrich_facet_limit"] = enrich_out["enrich_facet_limit"]
                    response.meta["enrich_primary_query"] = primary_query
                    provider_attempts.extend(enrich_out["attempts"])
                    if enrich_out["fallback_chain"]:
                        response.fallback_chain = list(response.fallback_chain) + list(
                            enrich_out["fallback_chain"]
                        )

            if do_structure and response.results and capability != "scrape":
                structured, structure_usage = await self.structure.extract(
                    query=decision.normalized_query or req.query,
                    capability=capability,
                    results=response.results,
                    enrich=do_enrich,
                )
                response.structured = structured
                await self._record_openrouter(structure_usage)
                response.meta["structured"] = bool(structured)
                response.meta["structure_usage"] = structure_usage
                if structure_usage and structure_usage.get("error") and not structured:
                    response.meta["structure_error"] = structure_usage.get("error")

            combined_or = merge_openrouter_usage(decision.openrouter_usage, structure_usage)
            latency_ms = (time.perf_counter() - started) * 1000
            response.usage = self._build_usage(
                provider_used=response.provider_used,
                attempts=provider_attempts,
                openrouter_raw=combined_or,
                cache_hit=False,
                latency_ms=latency_ms,
            )
            failure = self._apply_outcome(response, attempts=provider_attempts)
            status = "ok" if response.ok else "empty"
            await self.cache.set_json(cache_key, response.model_dump(mode="json"))
            await self.usage.record_request(capability=capability, status=status, cache_hit=False)
            self._log_request(
                capability=capability,
                query=req.query,
                provider_used=response.provider_used,
                fallback_chain=response.fallback_chain,
                latency_ms=latency_ms,
                status=status,
                api_key_hint=api_key_hint,
                openrouter_usage=combined_or,
                provider_attempts=provider_attempts,
                failure=failure,
            )
            return response
        except Exception as exc:  # noqa: BLE001
            await self.usage.record_request(capability=capability, status="error", cache_hit=False)
            self._log_request(
                capability=capability,
                query=req.query,
                provider_used=None,
                fallback_chain=[],
                latency_ms=(time.perf_counter() - started) * 1000,
                status="error",
                api_key_hint=api_key_hint,
                error=str(exc),
                openrouter_usage=merge_openrouter_usage(decision.openrouter_usage, structure_usage),
                provider_attempts=provider_attempts,
            )
            raise

    async def _linkedin_cooldown_active(self) -> dict[str, Any] | None:
        """Any Scrapingdog Profile sibling on cooldown blocks the forced endpoint."""
        best: dict[str, Any] | None = None
        for name in COOLDOWN_ALIASES:
            info = await self.cooldown.get(name)
            if not info:
                continue
            if best is None or int(info.get("remaining_seconds") or 0) > int(
                best.get("remaining_seconds") or 0
            ):
                best = info
        return best

    async def _mark_linkedin_cooldown(self, reason: str) -> int | None:
        remaining = None
        for name in COOLDOWN_ALIASES:
            remaining = await self.cooldown.mark(name, reason)
        return remaining

    async def linkedin_profile(
        self,
        req: LinkedInProfileRequest,
        *,
        api_key_hint: str = "",
    ) -> LinkedInProfileResponse:
        """Forced Scrapingdog Profile API — no SERP / Firecrawl / fallback chain."""
        started = time.perf_counter()
        slug, canonical_url = resolve_profile_id(
            kind=req.type,
            profile_id=req.id,
            url=req.url,
        )
        premium = resolve_premium(self.settings, req.premium)

        if not self.settings.scrapingdog_api_key.strip():
            raise ProviderEndpointError(
                "scrapingdog profile unavailable: SCRAPINGDOG_API_KEY not configured",
                endpoint="profile",
                endpoint_attempts=[
                    {
                        "endpoint": "profile",
                        "type": "profile" if req.type == "person" else "company",
                        "skipped": True,
                        "reason": "no_api_key",
                    }
                ],
            )

        cooling = await self._linkedin_cooldown_active()
        if cooling:
            remaining = int(cooling.get("remaining_seconds") or 0)
            latency_ms = (time.perf_counter() - started) * 1000
            attempt = {
                "provider": SCRAPINGDOG_PROFILE,
                "outcome": "skipped_cooldown",
                "latency_ms": 0.0,
                "cooldown_remaining_seconds": remaining,
                "error": f"cooldown:{cooling.get('reason')}",
                "endpoint": "profile",
            }
            await self.usage.record_request(
                capability=f"linkedin_profile_{req.type}",
                status="error",
                cache_hit=False,
            )
            self._log_request(
                capability=f"linkedin_profile_{req.type}",
                query=f"{req.type}:{slug}",
                provider_used=None,
                fallback_chain=[SCRAPINGDOG_PROFILE],
                latency_ms=latency_ms,
                status="error",
                api_key_hint=api_key_hint,
                error=attempt["error"],
                provider_attempts=[attempt],
            )
            raise ProviderEndpointError(
                f"scrapingdog profile cooling down ({remaining}s): {cooling.get('reason')}",
                endpoint="profile",
                endpoint_attempts=[
                    {
                        "endpoint": "profile",
                        "skipped": True,
                        "reason": "cooldown",
                        "cooldown_remaining_seconds": remaining,
                    }
                ],
            )

        provider_attempts: list[dict[str, Any]] = []
        try:
            data, endpoint_attempts = await fetch_scrapingdog_profile(
                settings=self.settings,
                kind=req.type,
                profile_id=slug,
                premium=premium,
            )
            latency_ms = (time.perf_counter() - started) * 1000
            spend = scrapingdog_credit_estimate(
                endpoint="profile",
                profile_type="profile" if req.type == "person" else "company",
                premium=premium,
            )
            for row in endpoint_attempts:
                if isinstance(row, dict) and not row.get("skipped"):
                    row.update(
                        {
                            k: spend[k]
                            for k in ("credits", "credits_estimated")
                            if k in spend
                        }
                    )
            attempt = {
                "provider": SCRAPINGDOG_PROFILE,
                "outcome": "ok",
                "latency_ms": round(latency_ms, 1),
                "endpoint": "profile",
                "endpoint_attempts": endpoint_attempts,
                **extract_provider_spend({"endpoint_attempts": endpoint_attempts, **spend}),
            }
            provider_attempts = [attempt]
            await self.usage.record_provider(
                provider=SCRAPINGDOG_PROFILE,
                outcome="ok",
                latency_ms=latency_ms,
            )
            response = LinkedInProfileResponse(
                type=req.type,
                id=slug,
                url=canonical_url,
                provider_used=SCRAPINGDOG_PROFILE,
                premium=premium,
                profile=unwrap_profile_payload(data),
                usage=self._build_usage(
                    provider_used=SCRAPINGDOG_PROFILE,
                    attempts=provider_attempts,
                    openrouter_raw=None,
                    cache_hit=False,
                    latency_ms=latency_ms,
                ),
                meta={
                    "endpoint": "profile",
                    "scrapingdog_type": "profile" if req.type == "person" else "company",
                },
            )
            await self.usage.record_request(
                capability=f"linkedin_profile_{req.type}",
                status="ok",
                cache_hit=False,
            )
            self._log_request(
                capability=f"linkedin_profile_{req.type}",
                query=f"{req.type}:{slug}",
                provider_used=SCRAPINGDOG_PROFILE,
                fallback_chain=[SCRAPINGDOG_PROFILE],
                latency_ms=latency_ms,
                status="ok",
                api_key_hint=api_key_hint,
                provider_attempts=provider_attempts,
            )
            return response
        except ProviderEndpointError as exc:
            latency_ms = (time.perf_counter() - started) * 1000
            await self.usage.record_provider(
                provider=SCRAPINGDOG_PROFILE,
                outcome="error",
                latency_ms=latency_ms,
            )
            reason = cooldown_reason_from_error(exc)
            cooldown_remaining = None
            if reason:
                cooldown_remaining = await self._mark_linkedin_cooldown(reason)
            attempt = {
                "provider": SCRAPINGDOG_PROFILE,
                "outcome": "error",
                "latency_ms": round(latency_ms, 1),
                "error": str(exc)[:300],
                "cooldown_remaining_seconds": cooldown_remaining or None,
                "endpoint": getattr(exc, "endpoint", None),
                "endpoint_attempts": getattr(exc, "endpoint_attempts", None),
            }
            provider_attempts = [attempt]
            await self.usage.record_request(
                capability=f"linkedin_profile_{req.type}",
                status="error",
                cache_hit=False,
            )
            self._log_request(
                capability=f"linkedin_profile_{req.type}",
                query=f"{req.type}:{slug}",
                provider_used=None,
                fallback_chain=[SCRAPINGDOG_PROFILE],
                latency_ms=latency_ms,
                status="error",
                api_key_hint=api_key_hint,
                error=str(exc),
                provider_attempts=provider_attempts,
            )
            raise
        except Exception as exc:  # noqa: BLE001
            latency_ms = (time.perf_counter() - started) * 1000
            await self.usage.record_request(
                capability=f"linkedin_profile_{req.type}",
                status="error",
                cache_hit=False,
            )
            self._log_request(
                capability=f"linkedin_profile_{req.type}",
                query=f"{req.type}:{slug}",
                provider_used=None,
                fallback_chain=[SCRAPINGDOG_PROFILE],
                latency_ms=latency_ms,
                status="error",
                api_key_hint=api_key_hint,
                error=str(exc),
                provider_attempts=provider_attempts,
            )
            raise

    async def contact_enrich(
        self,
        req: ContactEnrichRequest,
        *,
        api_key_hint: str = "",
    ) -> ContactEnrichResponse:
        """Find decision-maker contacts (+ verified email) for a company.

        Dynamic provider chain (Apollo → Hunter → Dropcontact, optional
        Firecrawl Contact when enabled, optional Perplexity when
        ``ai_search=True``), each key-gated, with provider cooldown on
        401/402/429. First provider returning at least one contact wins;
        empty/skip continues the chain.
        """
        started = time.perf_counter()
        name = (req.name or "").strip() or None
        domain = (req.domain or "").strip() or None
        target_role = (req.target_role or "").strip() or None
        person_name = (req.person_name or "").strip() or None
        ai_search = bool(req.ai_search)

        cache_params = {
            "name": name,
            "domain": domain,
            "target_role": target_role,
            "person_name": person_name,
            "limit": req.limit,
            "ai_search": ai_search,
            "goal": req.goal,
            "contact_enrich_schema": 2,
        }
        cache_key = self.cache.make_key(
            "contact_enrich", name or domain or "", cache_params
        )
        cached = await self.cache.get_json(cache_key)
        if cached:
            response = ContactEnrichResponse.model_validate(cached)
            latency_ms = (time.perf_counter() - started) * 1000
            prior_attempts = [
                a.model_dump() if hasattr(a, "model_dump") else a
                for a in (response.usage.providers if response.usage else [])
            ]
            response.meta = {**(response.meta or {}), "cache_hit": True}
            response.usage = self._build_usage(
                provider_used=response.provider_used,
                attempts=prior_attempts,
                openrouter_raw=None,
                cache_hit=True,
                latency_ms=latency_ms,
            )
            response.usage.cost_usd = 0.0  # cached: no new spend this call
            status = "ok" if response.ok else "empty"
            await self.usage.record_request(
                capability="contact_enrich", status=status, cache_hit=True
            )
            self._log_request(
                capability="contact_enrich",
                query=f"{name or ''}|{domain or ''}",
                provider_used=response.provider_used,
                fallback_chain=response.fallback_chain,
                latency_ms=latency_ms,
                status=status,
                api_key_hint=api_key_hint,
                provider_attempts=prior_attempts,
                failure=response.failure,
            )
            return response

        provider_req = ProviderRequest(
            query=name or "",
            limit=req.limit,
            extra={
                "name": name,
                "domain": domain,
                "target_role": target_role,
                "person_name": person_name,
                "limit": req.limit,
                "ai_search": ai_search,
            },
        )
        providers = self.manager.registry.providers_for(
            "contact_enrich", only_available=True
        )
        if not ai_search:
            providers = [
                p for p in providers if not getattr(p, "requires_ai_search", False)
            ]
        chain: list[str] = []
        attempts: list[dict[str, Any]] = []
        contacts: list[Contact] = []
        provider_used: str | None = None
        cost_usd_total = 0.0
        resolved_domain = domain

        try:
            for provider in providers:
                cooling = await self.cooldown.get(provider.name)
                if cooling:
                    chain.append(provider.name)
                    attempts.append(
                        {
                            "provider": provider.name,
                            "outcome": "skipped_cooldown",
                            "latency_ms": 0.0,
                            "cooldown_remaining_seconds": cooling.get(
                                "remaining_seconds"
                            ),
                            "error": f"cooldown:{cooling.get('reason')}",
                        }
                    )
                    continue

                chain.append(provider.name)
                started_p = time.perf_counter()
                try:
                    resp = await provider.run(provider_req)
                    latency_ms = (time.perf_counter() - started_p) * 1000
                    raw = resp.raw or {}
                    raw_contacts = raw.get("contacts") or []
                    ok = bool(raw_contacts)
                    outcome = "ok" if ok else "empty"
                    cost_usd_total += float(raw.get("cost_usd") or 0.0)
                    if raw.get("resolved_domain"):
                        resolved_domain = raw.get("resolved_domain")
                    await self.usage.record_provider(
                        provider=provider.name,
                        outcome=outcome,
                        latency_ms=latency_ms,
                    )
                    attempt: dict[str, Any] = {
                        "provider": provider.name,
                        "outcome": outcome,
                        "latency_ms": round(latency_ms, 1),
                    }
                    if raw.get("endpoint"):
                        attempt["endpoint"] = raw.get("endpoint")
                    if raw.get("endpoint_attempts"):
                        attempt["endpoint_attempts"] = raw.get("endpoint_attempts")
                    attempt.update(extract_provider_spend(raw))
                    if not ok:
                        attempt["error"] = "no contacts returned"
                    attempts.append(attempt)
                    if ok:
                        found = [Contact.model_validate(c) for c in raw_contacts]
                        if req.goal == "sendable_email":
                            seen = {(c.email or "").lower() or c.linkedin_url or c.full_name.lower()
                                    for c in contacts}
                            for contact in found:
                                key = (contact.email or "").lower() or contact.linkedin_url or contact.full_name.lower()
                                if key not in seen:
                                    contacts.append(contact)
                                    seen.add(key)
                        else:
                            contacts = found[: req.limit]
                        provider_used = provider.name
                        if req.goal == "any_contact" or _sendable_goal_met(contacts, person_name):
                            break
                except Exception as exc:  # noqa: BLE001
                    latency_ms = (time.perf_counter() - started_p) * 1000
                    logger.warning(
                        "contact_enrich provider %s failed: %s", provider.name, exc
                    )
                    await self.usage.record_provider(
                        provider=provider.name,
                        outcome="error",
                        latency_ms=latency_ms,
                    )
                    reason = cooldown_reason_from_error(exc)
                    cooldown_remaining = None
                    if reason:
                        cooldown_remaining = await self.cooldown.mark(
                            provider.name, reason
                        )
                    attempts.append(
                        {
                            "provider": provider.name,
                            "outcome": "error",
                            "latency_ms": round(latency_ms, 1),
                            "error": str(exc)[:500],
                            "cooldown_remaining_seconds": cooldown_remaining or None,
                            "endpoint": getattr(exc, "endpoint", None),
                            "endpoint_attempts": getattr(exc, "endpoint_attempts", None),
                        }
                    )

            latency_ms = (time.perf_counter() - started) * 1000
            ok = bool(contacts)
            failure: RequestFailure | None = None
            if not ok:
                if not chain:
                    failure = RequestFailure(
                        code="no_providers",
                        message=(
                            "contact_enrich failed: no provider configured "
                            "(set APOLLO_API_KEY[S] / HUNTER_API_KEY)"
                        ),
                        reasons=[],
                    )
                else:
                    failure = summarize_provider_attempts(
                        attempts, capability="contact_enrich"
                    ) or RequestFailure(
                        code="empty_result",
                        message="contact_enrich failed: no contacts found",
                        reasons=[],
                    )
            usage = self._build_usage(
                provider_used=provider_used,
                attempts=attempts,
                openrouter_raw=None,
                cache_hit=False,
                latency_ms=latency_ms,
            )
            usage.cost_usd = round(cost_usd_total, 6)
            response = ContactEnrichResponse(
                company_name=name,
                domain=resolved_domain,
                target_role=target_role,
                provider_used=provider_used,
                fallback_chain=chain,
                contacts=(sorted(contacts, key=lambda c: c.email_status == "valid", reverse=True)
                          [: req.limit] if req.goal == "sendable_email" else contacts),
                ok=ok,
                failure=failure,
                usage=usage,
                meta={
                    "cache_hit": False,
                    "ai_search": ai_search,
                    "goal": req.goal,
                    "providers_available": [p.name for p in providers],
                },
            )
            if ok:
                await self.cache.set_json(cache_key, response.model_dump(mode="json"))
            status = "ok" if ok else "empty"
            await self.usage.record_request(
                capability="contact_enrich", status=status, cache_hit=False
            )
            self._log_request(
                capability="contact_enrich",
                query=f"{name or ''}|{domain or ''}",
                provider_used=provider_used,
                fallback_chain=chain,
                latency_ms=latency_ms,
                status=status,
                api_key_hint=api_key_hint,
                provider_attempts=attempts,
                failure=failure,
            )
            return response
        except Exception as exc:  # noqa: BLE001
            await self.usage.record_request(
                capability="contact_enrich", status="error", cache_hit=False
            )
            self._log_request(
                capability="contact_enrich",
                query=f"{name or ''}|{domain or ''}",
                provider_used=None,
                fallback_chain=chain,
                latency_ms=(time.perf_counter() - started) * 1000,
                status="error",
                api_key_hint=api_key_hint,
                error=str(exc),
                provider_attempts=attempts,
            )
            raise

    async def scrape(self, req: ScrapeRequest, *, api_key_hint: str = "") -> SearchResponse:
        started = time.perf_counter()
        url = str(req.url)
        try:
            scrape_resp = await self._scrape_url(
                url,
                req.formats,
                providers=req.providers,
                max_cost=req.max_cost,
            )
            latency_ms = (time.perf_counter() - started) * 1000
            cache_hit = bool(scrape_resp.get("cache_hit"))
            response = SearchResponse(
                capability="scrape",
                provider_used=scrape_resp["provider_used"],
                fallback_chain=scrape_resp["fallback_chain"],
                scrape_results=scrape_resp["results"],
                usage=self._build_usage(
                    provider_used=scrape_resp["provider_used"],
                    attempts=scrape_resp["attempts"],
                    openrouter_raw=None,
                    cache_hit=cache_hit,
                    latency_ms=latency_ms,
                ),
                meta={"cache_hit": cache_hit, "url": url},
            )
            if cache_hit:
                response.usage.cost_usd = 0.0
            failure = self._apply_outcome(response, attempts=scrape_resp["attempts"])
            status = "ok" if response.ok else "empty"
            await self.usage.record_request(
                capability="scrape", status=status, cache_hit=cache_hit
            )
            self._log_request(
                capability="scrape",
                query=url,
                provider_used=response.provider_used,
                fallback_chain=response.fallback_chain,
                latency_ms=latency_ms,
                status=status,
                api_key_hint=api_key_hint,
                provider_attempts=scrape_resp["attempts"],
                failure=failure,
            )
            return response
        except Exception as exc:  # noqa: BLE001
            await self.usage.record_request(capability="scrape", status="error", cache_hit=False)
            self._log_request(
                capability="scrape",
                query=url,
                provider_used=None,
                fallback_chain=[],
                latency_ms=(time.perf_counter() - started) * 1000,
                status="error",
                api_key_hint=api_key_hint,
                error=str(exc),
            )
            raise

    @staticmethod
    def _scrape_cache_params(
        formats: list[str] | None,
        providers: list[str] | None,
        max_cost: int | None,
    ) -> dict[str, Any]:
        cleaned = [f for f in (formats or ["markdown"]) if f]
        return {
            "formats": sorted(set(cleaned)) or ["markdown"],
            "providers": _canonical_providers(providers),
            "max_cost": max_cost,
            "scrape_schema": 1,
        }

    async def _scrape_url(
        self,
        url: str,
        formats: list[str],
        *,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> dict[str, Any]:
        # Reject impossible filters before a cached page can hide them.
        if providers is not None or max_cost is not None:
            self.manager.validate_selection(
                "scrape",
                providers=providers,
                max_cost=max_cost,
            )
        cache_key = self.cache.make_key(
            "scrape",
            url,
            self._scrape_cache_params(formats, providers, max_cost),
        )
        cached = await self.cache.get_json(cache_key)
        if cached:
            results = [
                ScrapeResult.model_validate(item)
                for item in (cached.get("results") or [])
                if isinstance(item, dict)
            ]
            return {
                "provider_used": cached.get("provider_used"),
                "fallback_chain": list(cached.get("fallback_chain") or []),
                "results": results,
                "attempts": list(cached.get("attempts") or []),
                "errors": cached.get("errors"),
                "cache_hit": True,
            }

        raw, used, chain, attempts = await self.manager.execute(
            "scrape",
            ProviderRequest(
                url=url,
                formats=formats,
                providers=providers,
                max_cost=max_cost,
            ),
        )
        errors = (raw.raw or {}).get("errors") if isinstance(raw.raw, dict) else None
        await self.cache.set_json(
            cache_key,
            {
                "provider_used": used,
                "fallback_chain": chain,
                "results": [item.model_dump(mode="json") for item in raw.scrape_results],
                "attempts": attempts,
                "errors": errors,
            },
            ttl=self.settings.scrape_cache_ttl_seconds,
        )
        return {
            "provider_used": used,
            "fallback_chain": chain,
            "results": raw.scrape_results,
            "attempts": attempts,
            "errors": errors,
            "cache_hit": False,
        }

    async def _enrich_company_facets(
        self,
        *,
        company_query: str,
        primary: list[SearchResultItem],
        language: str | None,
        country: str | None,
        facet_allowlist: list[str] | None = None,
        context: str = "",
        exclude_scrapingdog: bool = False,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> dict[str, Any]:
        """Sequential engage-research facet SERPs with a short delay (soft-fail per facet)."""
        name = company_name_for_facets(company_query)
        facet_limit = max(1, int(self.settings.enrich_facet_limit or 3))
        delay_ms = max(0, int(self.settings.enrich_facet_delay_ms or 0))
        facet_batches: list[tuple[str, list[SearchResultItem]]] = []
        facet_meta: list[dict[str, Any]] = []
        attempts: list[dict[str, Any]] = []
        chains: list[str] = []

        queries = build_facet_queries(
            name, allowlist=facet_allowlist, context=context
        )
        for index, (facet_id, facet_query) in enumerate(queries):
            if index > 0 and delay_ms:
                await asyncio.sleep(delay_ms / 1000.0)
            try:
                raw, _used, chain, facet_attempts = await self.manager.execute(
                    "web_search",
                    ProviderRequest(
                        query=facet_query,
                        limit=facet_limit,
                        language=language,
                        country=country,
                        extra={"exclude_scrapingdog": exclude_scrapingdog},
                        providers=providers,
                        max_cost=max_cost,
                    ),
                )
                hits = list(raw.results or [])[:facet_limit]
                facet_batches.append((facet_id, hits))
                facet_meta.append(
                    facet_meta_entry(
                        facet_id=facet_id,
                        query=facet_query,
                        hit_count=len(hits),
                    )
                )
                attempts.extend(facet_attempts)
                chains.extend(chain)
            except Exception as exc:  # noqa: BLE001
                logger.warning("company enrich facet %s failed: %s", facet_id, exc)
                facet_batches.append((facet_id, []))
                facet_meta.append(
                    facet_meta_entry(
                        facet_id=facet_id,
                        query=facet_query,
                        hit_count=0,
                        error=str(exc)[:300],
                    )
                )
                attempts.append(
                    {
                        "provider": "enrich_facet",
                        "outcome": "error",
                        "latency_ms": 0.0,
                        "error": f"{facet_id}:{exc}"[:300],
                    }
                )

        return {
            "results": merge_primary_and_facet_hits(
                primary, facet_batches, primary_facet="funding"
            ),
            "facets": facet_meta,
            "enrich_facet_limit": facet_limit,
            "attempts": attempts,
            "fallback_chain": chains,
            "company_name": name,
        }

    async def _search_and_scrape(
        self,
        req: SearchRequest,
        query: str,
        decision: Any,
    ) -> SearchResponse:
        if req.providers is not None or req.max_cost is not None:
            for capability in ("web_search", "scrape"):
                self.manager.validate_selection(
                    capability,
                    providers=req.providers,
                    max_cost=req.max_cost,
                    exclude_scrapingdog=req.exclude_scrapingdog,
                )
        provider_req = ProviderRequest(
            query=query,
            limit=req.limit,
            language=req.language,
            country=req.country,
            extra={"exclude_scrapingdog": req.exclude_scrapingdog},
            providers=req.providers,
            max_cost=req.max_cost,
        )
        raw, used, chain, attempts = await self.manager.execute("web_search", provider_req)
        scrape_results: list[ScrapeResult] = []
        scrape_chain: list[str] = []
        all_attempts = list(attempts)
        for item in raw.results[: min(3, req.limit)]:
            if not item.url:
                continue
            try:
                part = await self._scrape_url(
                    item.url,
                    req.formats,
                    providers=req.providers,
                    max_cost=req.max_cost,
                )
                scrape_results.extend(part["results"])
                scrape_chain.extend(part["fallback_chain"])
                all_attempts.extend(part["attempts"])
                if part["results"]:
                    md = part["results"][0].markdown or part["results"][0].text
                    item.content = md
            except Exception as exc:  # noqa: BLE001
                logger.warning("scrape after search failed for %s: %s", item.url, exc)

        return SearchResponse(
            capability="search_and_scrape",
            provider_used=used,
            fallback_chain=chain + scrape_chain,
            results=raw.results,
            scrape_results=scrape_results,
            usage=self._build_usage(
                provider_used=used,
                attempts=all_attempts,
                openrouter_raw=decision.openrouter_usage,
                cache_hit=False,
                latency_ms=0.0,
            ),
            meta={
                "intent_source": decision.source,
                "confidence": decision.confidence,
                "cache_hit": False,
            },
        )
