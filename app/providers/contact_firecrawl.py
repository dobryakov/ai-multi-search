from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings, get_settings
from app.enrich.contact_normalize import (
    apex_domain,
    normalize_anymailfinder_status,
    role_to_decision_categories,
)
from app.normalize.schema import Contact
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.providers.errors import ProviderEndpointError
from app.providers.http_util import get_http_client

_PROVIDER = "anymailfinder"
_CAPABILITY = "people/decision-maker"


class FirecrawlContactProvider(BaseProvider):
    """Decision-maker contacts via Firecrawl Alexandria (Anymail Finder).

    Runs ``anymailfinder/people/decision-maker`` through Firecrawl's Alexandria
    execution endpoint (``POST {base}/v2/scrape`` with an ``alexandria`` body).
    Each call returns one verified decision maker for a role category; this
    provider issues up to a few calls (one per mapped category) to collect
    distinct contacts. Primary provider — with the same chain it falls back to
    Apollo/Hunter/Dropcontact on cooldown (402/429), terms (403) or no result.
    """

    name = "firecrawl_contact"
    capability = "contact_enrich"
    priority = 5
    cost = 55
    # Cap calls so cost stays bounded (each hit can be ~100 Firecrawl credits).
    max_calls = 3

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return bool(
            self.settings.firecrawl_contact_enrich_enabled
            and self.settings.resolved_firecrawl_contact_key()
        )

    def _url(self) -> str:
        base = (self.settings.firecrawl_base_url or "https://api.firecrawl.dev").rstrip(
            "/"
        )
        return f"{base}/v2/scrape"

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        extra = request.extra or {}
        name = (request.query or extra.get("name") or "").strip()
        domain = apex_domain(extra.get("domain"))
        target_role = (extra.get("target_role") or "").strip()
        limit = max(1, int(extra.get("limit") or request.limit or 10))

        categories = role_to_decision_categories(target_role)
        n_calls = min(len(categories), self.max_calls, limit)
        key = self.settings.resolved_firecrawl_contact_key()
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

        endpoint_attempts: list[dict[str, Any]] = []
        contacts: list[Contact] = []
        seen: set[str] = set()
        credits_total = 0.0

        async with get_http_client() as client:
            for category in categories[:n_calls]:
                options: dict[str, Any] = {"decision_maker_category": [category]}
                if domain:
                    options["domain"] = domain
                elif name:
                    options["company_name"] = name
                else:
                    break
                record, credits, attempt = await self._execute(
                    client, headers, options, category
                )
                endpoint_attempts.append(attempt)
                credits_total += credits
                contact = self._to_contact(record, domain=domain, category=category)
                if contact is None:
                    continue
                dedupe_key = (contact.email or contact.full_name or "").lower()
                if not dedupe_key or dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                contacts.append(contact)
                if len(contacts) >= limit:
                    break

        cost_usd = round(
            self.settings.firecrawl_contact_cost_per_contact_usd * len(contacts), 6
        )
        return ProviderResponse(
            results=[],
            raw={
                "provider": self.name,
                "contacts": [c.model_dump() for c in contacts],
                "cost_usd": cost_usd,
                "resolved_domain": domain,
                "endpoint": "alexandria:anymailfinder/people/decision-maker",
                "endpoint_attempts": endpoint_attempts,
                "credits_hint": {"firecrawl_credits": credits_total},
            },
        )

    async def _execute(
        self,
        client: Any,
        headers: dict[str, str],
        options: dict[str, Any],
        category: str,
    ) -> tuple[dict[str, Any] | None, float, dict[str, Any]]:
        body = {
            "alexandria": {
                "provider": _PROVIDER,
                "capability": _CAPABILITY,
                "options": options,
            }
        }
        try:
            resp = await client.post(self._url(), headers=headers, json=body)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code == 403:
                # Terms not accepted / Alexandria not enabled for the team.
                url = ""
                try:
                    payload = exc.response.json()
                    url = (payload.get("requiresAction") or {}).get("url") or ""
                except Exception:  # noqa: BLE001
                    pass
                raise ProviderEndpointError(
                    "firecrawl alexandria not available (HTTP 403: accept the "
                    "provider's third-party data terms or enable Alexandria"
                    + (f"; see {url}" if url else "")
                    + ")",
                    endpoint=_CAPABILITY,
                    endpoint_attempts=[
                        {
                            "endpoint": _CAPABILITY,
                            "status_code": 403,
                            "reason": "terms_or_not_enabled",
                        }
                    ],
                ) from exc
            raise
        data = resp.json() or {}
        items = (data.get("data") or {}).get("alexandria") or []
        item = items[0] if items else {}
        if item.get("error"):
            return None, 0.0, {
                "endpoint": _CAPABILITY,
                "category": category,
                "error": str(item["error"].get("code") or item["error"])[:200],
            }
        credits = float(item.get("creditsCost") or 0.0)
        record = item.get("data")
        if isinstance(record, list):
            record = record[0] if record else None
        return (record if isinstance(record, dict) else None), credits, {
            "endpoint": _CAPABILITY,
            "category": category,
            "credits": credits,
            "found": bool(record),
        }

    @staticmethod
    def _to_contact(
        record: dict[str, Any] | None, *, domain: str, category: str
    ) -> Contact | None:
        if not record:
            return None
        email = record.get("email") or record.get("valid_email")
        full_name = (
            record.get("person_full_name")
            or " ".join(
                p
                for p in [
                    str(record.get("person_first_name") or "").strip(),
                    str(record.get("person_last_name") or "").strip(),
                ]
                if p
            ).strip()
        )
        if not email and not full_name:
            return None
        status = normalize_anymailfinder_status(record.get("email_status"))
        linkedin = str(record.get("person_linkedin_url") or "")
        source_url = linkedin or (f"https://{domain}" if domain else "https://anymailfinder.com")
        return Contact(
            full_name=str(full_name or ""),
            role=str(record.get("person_job_title") or ""),
            linkedin_url=linkedin,
            email=email,
            email_status=status,
            confidence=0.9 if (email and status == "valid") else (0.5 if email else 0.2),
            source_url=source_url,
            extra={
                "provider": "firecrawl:anymailfinder",
                "decision_maker_category": record.get("decision_maker_category")
                or category,
                "mx_domain": record.get("mx_domain"),
            },
        )
