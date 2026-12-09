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


# Anymail Finder (via Firecrawl Alexandria): decision-maker status is
# valid|not_found|blacklisted; email-verify status is valid|risky|invalid.
_ANYMAIL_STATUS: dict[str, EmailStatus] = {
    "valid": "valid",
    "risky": "catch_all",
    "invalid": "invalid",
    "blacklisted": "invalid",
    "not_found": "unknown",
}


def normalize_anymailfinder_status(value: str | None) -> EmailStatus:
    if not value:
        return "unknown"
    return _ANYMAIL_STATUS.get(value.strip().lower(), "unknown")


# Map a free-text target role to an Anymail Finder decision_maker_category.
_ROLE_CATEGORY_RULES: list[tuple[tuple[str, ...], str]] = [
    (("ceo", "founder", "owner", "president", "managing director", "md"), "ceo"),
    (("market", "cmo", "brand", "growth", "demand"), "marketing"),
    (("sales", "revenue", "cro", "account executive", "business development", "bd"), "sales"),
    (("cto", "engineer", "developer", "architect"), "engineering"),
    (("it", "information technology", "cio", "infosec", "security"), "it"),
    (("finance", "cfo", "accounting", "controller"), "finance"),
    (("hr", "people", "talent", "recruit", "human resources"), "hr"),
    (("operations", "coo", "ops"), "operations"),
    (("buyer", "procurement", "purchasing", "sourcing"), "buyer"),
    (("logistics", "supply chain", "warehouse"), "logistics"),
]

# Valid built-in Anymail Finder categories.
_DECISION_CATEGORIES = {
    "ceo", "engineering", "finance", "hr", "it",
    "logistics", "marketing", "operations", "buyer", "sales",
}


def role_to_decision_categories(
    target_role: str | None, *, default: tuple[str, ...] = ("ceo", "marketing", "sales")
) -> list[str]:
    """Map a free-text role to Anymail Finder decision_maker_category values.

    Returns a default spread when no role is given or nothing matches.
    """
    role = (target_role or "").strip().lower()
    if not role:
        return list(default)
    if role in _DECISION_CATEGORIES:
        return [role]
    for needles, category in _ROLE_CATEGORY_RULES:
        if any(n in role for n in needles):
            return [category]
    return list(default)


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
