from __future__ import annotations

from typing import Any

from app.config import Settings, get_settings
from app.enrich.contact_normalize import (
    apex_domain,
    confidence_from_percent,
    normalize_hunter_status,
)
from app.normalize.schema import Contact
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.http_util import get_http_client

_BASE = "https://api.hunter.io/v2"


class HunterContactProvider(BaseProvider):
    """Decision-maker contacts via Hunter.io Domain Search.

    Domain Search returns public professional emails for a domain with a
    position, confidence score and (when available) an email verification
    status. Needs a domain; a name-only request without a resolvable domain is
    skipped (continue the chain). Good verification / fallback provider.
    """

    name = "hunter"
    capability = "contact_enrich"
    priority = 20
    cost = 30

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return bool(self.settings.hunter_api_key.strip())

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        extra = request.extra or {}
        domain = apex_domain(extra.get("domain"))
        target_role = (extra.get("target_role") or "").strip().lower()
        limit = max(1, int(extra.get("limit") or request.limit or 10))

        if not domain:
            return ProviderResponse(
                results=[],
                raw={
                    "provider": self.name,
                    "contacts": [],
                    "cost_usd": 0.0,
                    "endpoint": "domain-search",
                    "endpoint_attempts": [
                        {
                            "endpoint": "domain-search",
                            "skipped": True,
                            "reason": "no_domain",
                        }
                    ],
                },
            )

        params: dict[str, Any] = {
            "domain": domain,
            "api_key": self.settings.hunter_api_key.strip(),
            "limit": min(limit, 100),
        }
        async with get_http_client() as client:
            resp = await client.get(f"{_BASE}/domain-search", params=params)
            resp.raise_for_status()
            data = resp.json()

        emails = ((data or {}).get("data") or {}).get("emails") or []
        contacts = self._to_contacts(emails, domain=domain, target_role=target_role)
        contacts = contacts[:limit]
        cost_usd = round(self.settings.hunter_cost_per_request_usd, 6)
        return ProviderResponse(
            results=[],
            raw={
                "provider": self.name,
                "contacts": [c.model_dump() for c in contacts],
                "cost_usd": cost_usd,
                "resolved_domain": domain,
                "endpoint": "domain-search",
                "endpoint_attempts": [
                    {"endpoint": "domain-search", "emails": len(emails)}
                ],
            },
        )

    @staticmethod
    def _role_matches(position: str, target_role: str) -> bool:
        """Token-based role match: any word from target_role found in position."""
        if not target_role:
            return True
        pos_lower = position.lower()
        tokens = [t for t in target_role.replace("-", " ").split() if len(t) > 2]
        return bool(tokens) and any(tok in pos_lower for tok in tokens)

    @staticmethod
    def _to_contacts(
        emails: list[dict[str, Any]], *, domain: str, target_role: str
    ) -> list[Contact]:
        contacts: list[Contact] = []
        for item in emails:
            if not isinstance(item, dict):
                continue
            position = str(item.get("position") or "")
            if not HunterContactProvider._role_matches(position, target_role):
                continue
            full_name = " ".join(
                p
                for p in [
                    str(item.get("first_name") or "").strip(),
                    str(item.get("last_name") or "").strip(),
                ]
                if p
            ).strip()
            sources = item.get("sources") or []
            source_url = ""
            if sources and isinstance(sources[0], dict):
                source_url = str(sources[0].get("uri") or "")
            if not source_url:
                source_url = str(item.get("linkedin") or "") or f"https://{domain}"
            verification = item.get("verification") or {}
            status = verification.get("status") if isinstance(verification, dict) else None
            contacts.append(
                Contact(
                    full_name=full_name,
                    role=position,
                    linkedin_url=str(item.get("linkedin") or ""),
                    email=item.get("value"),
                    email_status=normalize_hunter_status(status or item.get("type")),
                    confidence=confidence_from_percent(item.get("confidence")),
                    source_url=source_url,
                    extra={
                        "provider": "hunter",
                        "department": item.get("department"),
                        "seniority": item.get("seniority"),
                        "verification_status": status,
                    },
                )
            )
        return contacts
