"""Cross-provider normalization helpers for the contact_enrich capability."""

from __future__ import annotations

from app.normalize.schema import EmailStatus

# Apollo people `email_status` values → our normalized status.
_APOLLO_EMAIL_STATUS: dict[str, EmailStatus] = {
    "verified": "valid",
    "valid": "valid",
    "likely to engage": "unknown",
    "guessed": "unknown",
    "extrapolated": "unknown",
    "unverified": "unknown",
    "pending_manual_fulfillment": "unknown",
    "unavailable": "unknown",
    "bounced": "invalid",
    "invalid": "invalid",
}

# Hunter verifier `result` / domain-search `verification.status` → normalized.
_HUNTER_RESULT: dict[str, EmailStatus] = {
    "deliverable": "valid",
    "valid": "valid",
    "undeliverable": "invalid",
    "invalid": "invalid",
    "risky": "unknown",
    "unknown": "unknown",
    "accept_all": "catch_all",
    "webmail": "unknown",
    "disposable": "invalid",
}


def normalize_apollo_email_status(value: str | None) -> EmailStatus:
    if not value:
        return "unknown"
    return _APOLLO_EMAIL_STATUS.get(value.strip().lower(), "unknown")


def normalize_hunter_status(value: str | None) -> EmailStatus:
    if not value:
        return "unknown"
    return _HUNTER_RESULT.get(value.strip().lower(), "unknown")


def apex_domain(domain_or_url: str | None) -> str:
    """Reduce a URL or host to a bare apex-ish domain (strip scheme/path/www)."""
    if not domain_or_url:
        return ""
    value = domain_or_url.strip().lower()
    for prefix in ("https://", "http://"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    value = value.split("/", 1)[0].split("?", 1)[0]
    if value.startswith("www."):
        value = value[4:]
    return value.strip()


def confidence_from_percent(value: object) -> float:
    """Hunter exposes 0..100 confidence; clamp to a 0..1 float."""
    try:
        pct = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if pct > 1.0:
        pct = pct / 100.0
    return round(max(0.0, min(1.0, pct)), 3)
