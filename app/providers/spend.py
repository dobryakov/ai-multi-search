from __future__ import annotations

from typing import Any


def _as_float(value: Any) -> float | None:
    if value is None or value is False:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def scrapingdog_credit_estimate(
    *,
    endpoint: str,
    profile_type: str | None = None,
    premium: bool = False,
) -> dict[str, Any]:
    """Documented Scrapingdog credit schedule (responses omit creditsUsed).

    https://www.scrapingdog.com/documentation/ — Google 5, Person Profile 50–100,
    Company Profile 10. We bill-estimate person as 100 when premium else 50.
    """
    endpoint = (endpoint or "").strip().lower()
    profile_type = (profile_type or "").strip().lower() or None
    if endpoint == "google":
        credits = 5.0
    elif endpoint == "profile" and profile_type == "company":
        credits = 10.0
    elif endpoint == "profile":
        credits = 100.0 if premium else 50.0
    else:
        return {}
    return {
        "credits": credits,
        "credits_estimated": True,
        "credits_hint": {
            "scrapingdog_credits": credits,
            "estimated": True,
            "endpoint": endpoint,
            "type": profile_type,
            "premium": bool(premium) if endpoint == "profile" else None,
        },
    }


def extract_provider_spend(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Pull known cost/credit fields from a provider raw payload.

    Returns only keys that have a value:
    - ``cost_usd``: billed/estimated USD when the provider exposes it
    - ``credits``: provider-native credits (Firecrawl, Scrapingdog estimate, …)
    - ``credits_estimated``: True when credits come from a published schedule
    - ``key_id``: Firecrawl key id used for the call, when present
    """
    if not isinstance(raw, dict) or not raw:
        return {}

    out: dict[str, Any] = {}

    cost = _as_float(raw.get("cost_usd"))
    if cost is not None:
        out["cost_usd"] = cost

    credits: float | None = None
    for key in ("credits", "creditsUsed", "credits_used", "creditsCost"):
        credits = _as_float(raw.get(key))
        if credits is not None:
            break

    hint = raw.get("credits_hint")
    estimated = bool(raw.get("credits_estimated"))
    if isinstance(hint, dict):
        if credits is None:
            for key in (
                "firecrawl_credits",
                "scrapingdog_credits",
                "credits",
                "creditsUsed",
                "creditsCost",
            ):
                credits = _as_float(hint.get(key))
                if credits is not None:
                    break
        estimated = estimated or bool(hint.get("estimated"))

    data = raw.get("data")
    if credits is None and isinstance(data, dict):
        credits = _as_float(data.get("creditsUsed"))
        meta = data.get("metadata")
        if credits is None and isinstance(meta, dict):
            credits = _as_float(meta.get("creditsUsed"))
            provider = meta.get("provider")
            if credits is None and isinstance(provider, dict):
                credits = _as_float(provider.get("creditsCost") or provider.get("creditsUsed"))

    meta = raw.get("metadata")
    if credits is None and isinstance(meta, dict):
        credits = _as_float(meta.get("creditsUsed"))

    endpoint_attempts = raw.get("endpoint_attempts")
    if credits is None and isinstance(endpoint_attempts, list):
        total = 0.0
        found = False
        for item in endpoint_attempts:
            if not isinstance(item, dict):
                continue
            if item.get("skipped"):
                continue
            part = _as_float(item.get("credits") or item.get("creditsCost") or item.get("creditsUsed"))
            if part is None:
                continue
            total += part
            found = True
            estimated = estimated or bool(item.get("credits_estimated") or item.get("estimated"))
        if found:
            credits = total

    if credits is not None:
        out["credits"] = credits
        if estimated:
            out["credits_estimated"] = True

    key_id = raw.get("firecrawl_key_id") or raw.get("key_id")
    if isinstance(key_id, str) and key_id.strip():
        out["key_id"] = key_id.strip()

    return out


def format_provider_spend(attempts: list[dict[str, Any]] | None) -> str:
    """Compact spend summary for request logs, empty when nothing known."""
    parts: list[str] = []
    for item in attempts or []:
        provider = str(item.get("provider") or "unknown")
        bits: list[str] = []
        credits = item.get("credits")
        cost_usd = item.get("cost_usd")
        key_id = item.get("key_id")
        if credits is not None:
            op = "~" if item.get("credits_estimated") else "="
            bits.append(f"credits{op}{credits}")
        if cost_usd is not None:
            bits.append(f"cost_usd={cost_usd}")
        if key_id:
            bits.append(f"key={key_id}")
        if bits:
            parts.append(f"{provider}:" + ",".join(bits))
    return ";".join(parts)
