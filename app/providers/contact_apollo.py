from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings, get_settings
from app.enrich.contact_normalize import (
    apex_domain,
    normalize_apollo_email_status,
)
from app.normalize.schema import Contact
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.errors import ProviderEndpointError
from app.providers.http_util import get_http_client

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
    """

    name = "apollo"
    capability = "contact_enrich"
    priority = 10
    cost = 60

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return bool(self.settings.apollo_api_key.strip())

    def _headers(self) -> dict[str, str]:
        return {
            "X-Api-Key": self.settings.apollo_api_key.strip(),
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
        }

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        extra = request.extra or {}
        name = (request.query or extra.get("name") or "").strip()
        domain = apex_domain(extra.get("domain"))
        target_role = (extra.get("target_role") or "").strip()
        limit = max(1, int(extra.get("limit") or request.limit or 10))

        endpoint_attempts: list[dict[str, Any]] = []
        try:
            async with get_http_client() as client:
                if not domain and name:
                    domain = await self._resolve_domain(
                        client, name, endpoint_attempts
                    )

                people, raw_search = await self._people_search(
                    client,
                    domain=domain,
                    name=name,
                    target_role=target_role,
                    limit=limit,
                )
                endpoint_attempts.append(
                    {"endpoint": "mixed_people/search", "people": len(people)}
                )

                matched = await self._reveal_emails(client, people, endpoint_attempts)
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            # 403 on these endpoints means the Apollo plan excludes them (Free
            # plan). Surface a clean, actionable skip; let the chain continue.
            # 401/402/429 re-raise so the normal cooldown logic engages.
            if status_code == 403:
                endpoint = str(exc.request.url).rsplit("/api/v1/", 1)[-1]
                raise ProviderEndpointError(
                    "apollo endpoint not available on current plan "
                    f"(HTTP 403 on {endpoint}); any paid Apollo plan includes "
                    "full API access",
                    endpoint=endpoint,
                    endpoint_attempts=[
                        {
                            "endpoint": endpoint,
                            "status_code": 403,
                            "reason": "plan_gated",
                        }
                    ],
                ) from exc
            raise

        contacts = self._to_contacts(matched or people, domain=domain)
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
                "resolved_domain": domain,
                "endpoint": "mixed_people/search",
                "endpoint_attempts": endpoint_attempts,
                "credits_hint": {"people": len(people), "emails_revealed": with_email},
            },
        )

    async def _resolve_domain(
        self, client: Any, name: str, attempts: list[dict[str, Any]]
    ) -> str:
        resp = await client.post(
            f"{_BASE}/mixed_companies/search",
            headers=self._headers(),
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
            f"{_BASE}/mixed_people/search", headers=self._headers(), json=body
        )
        resp.raise_for_status()
        data = resp.json()
        people = (data.get("people") or []) + (data.get("contacts") or [])
        return people[:limit], data

    async def _reveal_emails(
        self,
        client: Any,
        people: list[dict[str, Any]],
        attempts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        ids = [p.get("id") for p in people if p.get("id")]
        need_reveal = any(_is_locked_email(p.get("email")) for p in people)
        if not ids or not need_reveal:
            return people
        resp = await client.post(
            f"{_BASE}/people/bulk_match",
            headers=self._headers(),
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
