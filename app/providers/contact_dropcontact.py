from __future__ import annotations

import asyncio
from typing import Any

from app.config import Settings, get_settings
from app.enrich.contact_normalize import apex_domain
from app.normalize.schema import Contact
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.http_util import get_http_client

_BASE = "https://api.dropcontact.io"


class DropcontactContactProvider(BaseProvider):
    """EU/GDPR-friendly enrichment via Dropcontact (optional, key-gated).

    Dropcontact enriches *known* identities (name + company → verified email);
    it is not a decision-maker discovery API. When given candidate people
    (``request.extra['people']`` = list of {first_name,last_name}) it enriches
    them via the async batch endpoint. With only a company name/domain it has
    no identity to resolve and skips, letting the chain continue.
    """

    name = "dropcontact"
    capability = "contact_enrich"
    priority = 30
    cost = 40

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return bool(self.settings.dropcontact_api_key.strip())

    def _headers(self) -> dict[str, str]:
        return {
            "X-Access-Token": self.settings.dropcontact_api_key.strip(),
            "Content-Type": "application/json",
        }

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        extra = request.extra or {}
        domain = apex_domain(extra.get("domain"))
        name = (request.query or extra.get("name") or "").strip()
        people = extra.get("people") or []

        if not people:
            return ProviderResponse(
                results=[],
                raw={
                    "provider": self.name,
                    "contacts": [],
                    "cost_usd": 0.0,
                    "endpoint": "batch",
                    "endpoint_attempts": [
                        {
                            "endpoint": "batch",
                            "skipped": True,
                            "reason": "needs_person_identity",
                        }
                    ],
                },
            )

        rows = [
            {
                "first_name": p.get("first_name") or "",
                "last_name": p.get("last_name") or "",
                "company": name,
                "website": domain,
            }
            for p in people
            if isinstance(p, dict)
        ]
        endpoint_attempts: list[dict[str, Any]] = []
        async with get_http_client() as client:
            submit = await client.post(
                f"{_BASE}/batch",
                headers=self._headers(),
                json={"data": rows, "siren": False, "language": "en"},
            )
            submit.raise_for_status()
            request_id = (submit.json() or {}).get("request_id")
            endpoint_attempts.append({"endpoint": "batch", "request_id": request_id})
            results: list[dict[str, Any]] = []
            if request_id:
                results = await self._poll(client, request_id, endpoint_attempts)

        contacts = self._to_contacts(results, domain=domain)
        cost_usd = round(
            self.settings.dropcontact_cost_per_request_usd, 6
        )
        return ProviderResponse(
            results=[],
            raw={
                "provider": self.name,
                "contacts": [c.model_dump() for c in contacts],
                "cost_usd": cost_usd,
                "resolved_domain": domain,
                "endpoint": "batch",
                "endpoint_attempts": endpoint_attempts,
            },
        )

    async def _poll(
        self, client: Any, request_id: str, attempts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        for _ in range(6):
            await asyncio.sleep(1.0)
            resp = await client.get(
                f"{_BASE}/batch/{request_id}", headers=self._headers()
            )
            resp.raise_for_status()
            data = resp.json() or {}
            if data.get("success"):
                attempts.append({"endpoint": f"batch/{request_id}", "done": True})
                return data.get("data") or []
        attempts.append({"endpoint": f"batch/{request_id}", "done": False})
        return []

    @staticmethod
    def _to_contacts(rows: list[dict[str, Any]], *, domain: str) -> list[Contact]:
        contacts: list[Contact] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            emails = row.get("email") or []
            email_val = None
            email_status = "unknown"
            if isinstance(emails, list) and emails:
                first = emails[0]
                email_val = first.get("email") if isinstance(first, dict) else first
                qualification = (
                    first.get("qualification") if isinstance(first, dict) else ""
                )
                if qualification and "nominative@pro" in str(qualification).lower():
                    email_status = "valid"
            full_name = " ".join(
                p
                for p in [
                    str(row.get("first_name") or "").strip(),
                    str(row.get("last_name") or "").strip(),
                ]
                if p
            ).strip()
            contacts.append(
                Contact(
                    full_name=full_name,
                    role=str(row.get("job") or ""),
                    linkedin_url=str(row.get("linkedin") or ""),
                    email=email_val,
                    email_status=email_status,  # type: ignore[arg-type]
                    confidence=0.8 if email_val else 0.2,
                    source_url=str(row.get("linkedin") or "")
                    or (f"https://{domain}" if domain else "https://www.dropcontact.io"),
                    extra={"provider": "dropcontact", "company": row.get("company")},
                )
            )
        return contacts
