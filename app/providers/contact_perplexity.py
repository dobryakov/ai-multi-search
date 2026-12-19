"""Last-resort contact_enrich via OpenRouter Perplexity (sonar web search).

Not a structured data API — an LLM with live web search that returns free text.
We force STRICT JSON, cap confidence, and leave source_url empty (citations go
in ``extra``) because annotations are not per-contact provenance.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.enrich.contact_normalize import apex_domain
from app.normalize.schema import Contact
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse
from app.structure.extractor import _chat_url, _parse_json_content

logger = logging.getLogger(__name__)

# Soft trust ceiling: not an email-verify provider; attribution can be stale.
_CONFIDENCE_CAP = 0.55

_SYSTEM = """You search the web for the real, current decision-makers \
(Founder/CEO/CTO/Managing Director/etc.) of the given company.
Return ONLY people you can verify exist and lead this specific company — \
if unsure or nothing found, return an empty list. Never invent a name, \
role, LinkedIn URL, or email.
Return email ONLY when you found a public address you are confident about; \
otherwise null. Never guess emails from name patterns.
When person_name is provided, prioritize that exact person and never assign \
another person's email to them.
Return STRICT JSON only (no markdown):
{"contacts":[{"full_name":str,"role":str,"linkedin_url":str|null,\
"email":str|null,"confidence":float}]}
confidence is 0..1 for how sure you are this person currently holds that role \
at this company."""


class PerplexityContactProvider(BaseProvider):
    """Decision-maker names via Perplexity sonar-pro-search on OpenRouter.

    Opt-in only: ``ContactEnrichRequest.ai_search=True``. Runs last in the
    contact_enrich chain (high priority/cost). Uses the shared OpenRouter key.
    """

    name = "perplexity_contact"
    capability = "contact_enrich"
    priority = 50
    cost = 500
    requires_ai_search = True

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return bool(
            self.settings.llm_configured()
            and (self.settings.perplexity_contact_model or "").strip()
        )

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        extra = request.extra or {}
        name = (request.query or extra.get("name") or "").strip()
        domain = apex_domain(extra.get("domain"))
        target_role = (extra.get("target_role") or "").strip()
        person_name = (extra.get("person_name") or "").strip()
        limit = max(1, int(extra.get("limit") or request.limit or 10))

        user_payload = {
            "company_name": name or None,
            "domain": domain or None,
            "target_role": target_role or None,
            "person_name": person_name or None,
            "limit": limit,
        }
        model = self.settings.perplexity_contact_model.strip()
        api_key = self.settings.resolved_llm_api_key()
        # Perplexity rejects response_format.type=json_object (only json_schema|text).
        # Rely on the STRICT JSON system prompt + _parse_json_content.
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            "temperature": 0.1,
            "max_tokens": 1200,
        }
        endpoint_attempts: list[dict[str, Any]] = [
            {"endpoint": "chat/completions", "model": model}
        ]

        timeout = float(self.settings.perplexity_contact_timeout_seconds)
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            resp = await client.post(
                _chat_url(self.settings),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": self.settings.public_base_url,
                    "X-Title": self.settings.app_name,
                },
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()

        message = ((data.get("choices") or [{}])[0].get("message") or {})
        content = message.get("content") or ""
        citations = _extract_citations(message, data)
        usage_raw = data.get("usage") or {}
        cost_usd = float(usage_raw.get("cost") or 0.0)

        contacts: list[Contact] = []
        parse_error: str | None = None
        try:
            parsed = _parse_json_content(content if isinstance(content, str) else "")
            raw_list = parsed.get("contacts") if isinstance(parsed, dict) else None
            if isinstance(raw_list, list):
                contacts = [
                    c
                    for item in raw_list
                    if (c := _to_contact(item, citations=citations)) is not None
                ][:limit]
        except (ValueError, json.JSONDecodeError) as exc:
            parse_error = str(exc)[:200]
            logger.warning("perplexity_contact JSON parse failed: %s", parse_error)

        return ProviderResponse(
            results=[],
            raw={
                "provider": self.name,
                "contacts": [c.model_dump() for c in contacts],
                "cost_usd": round(cost_usd, 6),
                "resolved_domain": domain or None,
                "endpoint": "chat/completions",
                "endpoint_attempts": endpoint_attempts,
                "model": data.get("model") or model,
                "openrouter_id": data.get("id"),
                "citations": citations,
                "parse_error": parse_error,
            },
        )


def _extract_citations(message: dict[str, Any], data: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect url_citation annotations (and optional top-level citations)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(url: str, title: str = "") -> None:
        u = (url or "").strip()
        if not u or u in seen:
            return
        seen.add(u)
        item: dict[str, Any] = {"url": u}
        if title:
            item["title"] = title
        out.append(item)

    annotations = message.get("annotations") or []
    if isinstance(annotations, list):
        for ann in annotations:
            if not isinstance(ann, dict):
                continue
            if ann.get("type") == "url_citation":
                cite = ann.get("url_citation") or {}
                if isinstance(cite, dict):
                    _add(str(cite.get("url") or ""), str(cite.get("title") or ""))
            url = ann.get("url")
            if isinstance(url, str):
                _add(url, str(ann.get("title") or ""))

    # Some Perplexity responses also expose a flat citations list.
    for key in ("citations", "search_results"):
        block = data.get(key) or message.get(key)
        if isinstance(block, list):
            for item in block:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, dict):
                    _add(str(item.get("url") or ""), str(item.get("title") or ""))
    return out


def _to_contact(item: Any, *, citations: list[dict[str, Any]]) -> Contact | None:
    if not isinstance(item, dict):
        return None
    full_name = str(item.get("full_name") or "").strip()
    if not full_name:
        return None
    role = str(item.get("role") or "").strip()
    linkedin = item.get("linkedin_url")
    linkedin_url = str(linkedin).strip() if linkedin else ""
    email_raw = item.get("email")
    email = str(email_raw).strip() if email_raw else None
    if email and ("@" not in email or " " in email):
        email = None
    try:
        conf = float(item.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    conf = max(0.0, min(conf, _CONFIDENCE_CAP))

    return Contact(
        full_name=full_name,
        role=role,
        linkedin_url=linkedin_url,
        email=email,
        email_status="unknown",
        confidence=conf,
        # No honest per-contact URL from annotations (indexes are unused).
        source_url="",
        extra={
            "provider": "perplexity_contact",
            "source_url_precision": "none",
            "citations": citations,
        },
    )
