from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.enrich.contact_normalize import (
    apex_domain,
    normalize_apollo_email_status,
)
from app.normalize.schema import Contact
from app.providers.apollo_keys import (
    ApolloKeyPool,
    apollo_key_cooldown_name,
    apollo_key_id,
)
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.cooldown import (
    ProviderCooldownout,
    cooldown_reason_from_error,
    get_provider_cooldown,
)
from app.providers.errors import ProviderEndpointError
from app.providers.http_util import get_http_client

logger = logging.getLogger(__name__)

_BASE = "https://api.apollo.io/api/v1"


def _is_locked_email(email: str | None) -> bool:
    if not email:
        return True
    low = email.strip().lower()
    return (not low) or "email_not_unlocked" in low or "domain.com" == low.split("@")[-1]


class ApolloContactProvider(BaseProvider):
    """Decision-maker contacts via Apollo.io (Organization + People Search + Match).

    Flow (a few credits per call):
      1. Resolve a company domain (People Search needs one). If only a name is
         given, Organization Search resolves ``primary_domain``.
      2. People Search by domain (optionally filtered by ``target_role``).
      3. Bulk People Match with email reveal to get verified emails +
         ``email_status`` for the matched people.

    Primary provider: returns role AND email verification state in one chain.
    Supports ordered multi-key failover (``APOLLO_API_KEYS``) with per-key
    cooldown on 401/402/429.
    """

    name = "apollo"
    capability = "contact_enrich"
    priority = 10
    cost = 60

    def __init__(
        self,
        settings: Settings | None = None,
        cooldown: ProviderCooldownout | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.cooldown = cooldown or get_provider_cooldown()
        self.pool = ApolloKeyPool(self.settings, self.cooldown)

    def available(self) -> bool:
        return bool(self.pool.keys())

    @staticmethod
    def _headers(key: str) -> dict[str, str]:
        return {
            "X-Api-Key": key.strip(),
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
        }

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        extra = request.extra or {}
        name = (request.query or extra.get("name") or "").strip()
        domain = apex_domain(extra.get("domain"))
        target_role = (extra.get("target_role") or "").strip()
        limit = max(1, int(extra.get("limit") or request.limit or 10))

        keys = self.pool.keys()
        if not keys:
            raise ProviderEndpointError(
                "apollo unavailable: no API keys configured",
                endpoint="mixed_people/search",
            )

        last_cooldown_exc: BaseException | None = None
        last_plan_exc: ProviderEndpointError | None = None
        tried = 0
        people: list[dict[str, Any]] = []
        matched: list[dict[str, Any]] = []
        endpoint_attempts: list[dict[str, Any]] = []
        resolved_domain = domain
        used_key_id: str | None = None

        async with get_http_client() as client:
            for key in keys:
                kid = apollo_key_id(key)
                if await self.cooldown.is_active(apollo_key_cooldown_name(key)):
                    logger.info("Apollo skip cooling key_id=%s", kid)
                    continue

                tried += 1
                attempts: list[dict[str, Any]] = []
                try:
                    run_domain = domain
                    if not run_domain and name:
                        run_domain = await self._resolve_domain(
                            client, key, name, attempts
                        )

                    people, _raw_search = await self._people_search(
                        client,
                        key,
                        domain=run_domain,
                        name=name,
                        target_role=target_role,
                        limit=limit,
                    )
                    attempts.append(
                        {"endpoint": "mixed_people/search", "people": len(people)}
                    )

                    matched = await self._reveal_emails(
                        client, key, people, attempts
                    )
                    endpoint_attempts = attempts
                    resolved_domain = run_domain
                    used_key_id = kid
                    break
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    # 403: plan excludes the endpoint. Cool this key and try the
                    # next (another key may be on a paid plan).
                    if status_code == 403:
                        endpoint = str(exc.request.url).rsplit("/api/v1/", 1)[-1]
                        await self.pool.mark_cooldown(key, "http_403")
                        last_plan_exc = ProviderEndpointError(
                            "apollo endpoint not available on current plan "
                            f"(HTTP 403 on {endpoint}); any paid Apollo plan "
                            "includes full API access",
                            endpoint=endpoint,
                            endpoint_attempts=[
                                {
                                    "endpoint": endpoint,
                                    "status_code": 403,
                                    "reason": "plan_gated",
                                    "apollo_key_id": kid,
                                }
                            ],
                        )
                        logger.warning(
                            "Apollo key plan-gated key_id=%s endpoint=%s",
                            kid,
                            endpoint,
                        )
                        continue
                    reason = cooldown_reason_from_error(exc)
                    if reason:
                        await self.pool.mark_cooldown(key, reason)
                        last_cooldown_exc = exc
                        logger.warning(
                            "Apollo key cooldown-class failure key_id=%s: %s",
                            kid,
                            exc,
                        )
                        continue
                    raise
                except Exception as exc:  # noqa: BLE001
                    reason = cooldown_reason_from_error(exc)
                    if reason:
                        await self.pool.mark_cooldown(key, reason)
                        last_cooldown_exc = exc
                        logger.warning(
                            "Apollo key cooldown-class failure key_id=%s: %s",
                            kid,
                            exc,
                        )
                        continue
                    raise
            else:
                if last_cooldown_exc is not None:
                    raise last_cooldown_exc
                if last_plan_exc is not None:
                    raise last_plan_exc
                if tried == 0:
                    raise ProviderEndpointError(
                        "apollo unavailable: all API keys cooling down",
                        endpoint="mixed_people/search",
                    )
                raise ProviderEndpointError(
                    "apollo unavailable: no usable API keys",
                    endpoint="mixed_people/search",
                )

        contacts = self._to_contacts(matched or people, domain=resolved_domain)
        with_email = sum(1 for c in contacts if c.email)
        cost_usd = round(
            self.settings.apollo_cost_per_contact_usd * with_email, 6
        )
        return ProviderResponse(
            results=[],
            raw={
                "provider": self.name,
                "contacts": [c.model_dump() for c in contacts],
                "cost_usd": cost_usd,
                "resolved_domain": resolved_domain,
                "endpoint": "mixed_people/search",
                "endpoint_attempts": endpoint_attempts,
                "credits_hint": {"people": len(people), "emails_revealed": with_email},
                "apollo_key_id": used_key_id,
            },
        )

    async def _resolve_domain(
        self,
        client: Any,
        key: str,
        name: str,
        attempts: list[dict[str, Any]],
    ) -> str:
        resp = await client.post(
            f"{_BASE}/mixed_companies/search",
            headers=self._headers(key),
            json={"q_organization_name": name, "page": 1, "per_page": 1},
        )
        resp.raise_for_status()
        data = resp.json()
        orgs = data.get("organizations") or data.get("accounts") or []
        domain = ""
        if orgs:
            domain = apex_domain(
                orgs[0].get("primary_domain")
                or orgs[0].get("website_url")
                or orgs[0].get("domain")
            )
        attempts.append(
            {"endpoint": "mixed_companies/search", "resolved_domain": domain}
        )
        return domain

    async def _people_search(
        self,
        client: Any,
        key: str,
        *,
        domain: str,
        name: str,
        target_role: str,
        limit: int,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        body: dict[str, Any] = {"page": 1, "per_page": min(limit, 25)}
        if domain:
            body["q_organization_domains_list"] = [domain]
        elif name:
            body["q_organization_name"] = name
        if target_role:
            body["person_titles"] = [target_role]
        resp = await client.post(
            f"{_BASE}/mixed_people/search",
            headers=self._headers(key),
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        people = (data.get("people") or []) + (data.get("contacts") or [])
        return people[:limit], data

    async def _reveal_emails(
        self,
        client: Any,
        key: str,
        people: list[dict[str, Any]],
        attempts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        ids = [p.get("id") for p in people if p.get("id")]
        need_reveal = any(_is_locked_email(p.get("email")) for p in people)
        if not ids or not need_reveal:
            return people
        resp = await client.post(
            f"{_BASE}/people/bulk_match",
            headers=self._headers(key),
            json={"details": [{"id": i} for i in ids], "reveal_personal_emails": False},
        )
        resp.raise_for_status()
        data = resp.json()
        matches = data.get("matches") or data.get("people") or []
        attempts.append({"endpoint": "people/bulk_match", "matches": len(matches)})
        # Merge match data back onto the search people by id (match order can vary).
        by_id = {m.get("id"): m for m in matches if isinstance(m, dict) and m.get("id")}
        merged: list[dict[str, Any]] = []
        for person in people:
            match = by_id.get(person.get("id"))
            if match:
                combined = {**person, **{k: v for k, v in match.items() if v}}
                merged.append(combined)
            else:
                merged.append(person)
        return merged

    @staticmethod
    def _to_contacts(people: list[dict[str, Any]], *, domain: str) -> list[Contact]:
        contacts: list[Contact] = []
        for person in people:
            if not isinstance(person, dict):
                continue
            full_name = (
                person.get("name")
                or " ".join(
                    p
                    for p in [
                        str(person.get("first_name") or "").strip(),
                        str(person.get("last_name") or "").strip(),
                    ]
                    if p
                )
            ).strip()
            email = person.get("email")
            if _is_locked_email(email):
                email = None
            org = person.get("organization") or {}
            source_url = (
                person.get("linkedin_url")
                or (f"https://{domain}" if domain else "")
                or org.get("website_url")
                or "https://www.apollo.io"
            )
            contacts.append(
                Contact(
                    full_name=full_name,
                    role=str(person.get("title") or person.get("headline") or ""),
                    linkedin_url=str(person.get("linkedin_url") or ""),
                    email=email,
                    email_status=normalize_apollo_email_status(
                        person.get("email_status")
                    ),
                    confidence=0.9 if email else 0.3,
                    source_url=str(source_url),
                    extra={
                        "provider": "apollo",
                        "apollo_id": person.get("id"),
                        "organization": org.get("name")
                        or person.get("organization_name"),
                        "city": person.get("city"),
                        "country": person.get("country"),
                        "seniority": person.get("seniority"),
                    },
                )
            )
        return contacts
