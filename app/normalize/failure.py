"""Summarize provider-chain failures for API / MCP / logs."""

from __future__ import annotations

import re
from typing import Any, Literal

from app.normalize.schema import FailureReason, RequestFailure

_HTTP_CODE_RE = re.compile(
    r"(?:Client error '|HTTP[ /]|status[= ]|')(?P<code>[45]\d{2})\b"
    r"|(?P<code2>\b[45]\d{2})\s+(?:Forbidden|Payment Required|Unauthorized|Too Many|Not Found)",
    re.I,
)
_COOLDOWN_RE = re.compile(r"^cooldown:(?P<reason>\S+)")


def classify_attempt_error(outcome: str, error: str | None) -> str:
    """Map a provider attempt into a stable machine-readable code."""
    err = (error or "").strip()
    if outcome == "ok":
        return "ok"
    if outcome == "empty":
        return "empty_result"
    if outcome == "skipped_cooldown":
        m = _COOLDOWN_RE.match(err)
        if m:
            return f"cooldown_{m.group('reason')}"
        return "cooldown"
    if not err:
        return "provider_error"
    m = _HTTP_CODE_RE.search(err)
    if m:
        code = m.group("code") or m.group("code2")
        return f"http_{code}"
    low = err.lower()
    if "timeout" in low or "timed out" in low:
        return "timeout"
    if "dns resolution failed" in low or "dns_unresolved" in low:
        return "dns_unresolved"
    if "ssrf" in low or "url blocked" in low:
        return "blocked_url"
    if "insufficient credits" in low or "payment required" in low or "quota" in low:
        return "quota"
    if "rate limit" in low:
        return "rate_limit"
    if "not configured" in low or "no_api_key" in low:
        return "not_configured"
    return "provider_error"


def failure_reasons_from_attempts(
    attempts: list[dict[str, Any]] | None,
) -> list[FailureReason]:
    reasons: list[FailureReason] = []
    for item in attempts or []:
        outcome = str(item.get("outcome") or "error")
        if outcome == "ok":
            continue
        err = item.get("error")
        err_s = str(err)[:500] if err is not None else None
        reasons.append(
            FailureReason(
                provider=str(item.get("provider") or "unknown"),
                outcome=outcome,  # type: ignore[arg-type]
                code=classify_attempt_error(outcome, err_s),
                message=err_s,
                cooldown_remaining_seconds=item.get("cooldown_remaining_seconds"),
                latency_ms=float(item.get("latency_ms") or 0.0),
            )
        )
    return reasons


def summarize_provider_attempts(
    attempts: list[dict[str, Any]] | None,
    *,
    capability: str = "scrape",
) -> RequestFailure | None:
    """Build a top-level failure object when the chain produced no usable result.

    Returns None when there is nothing to report (no attempts / no failures).
    """
    reasons = failure_reasons_from_attempts(attempts)
    if not reasons:
        return None

    codes = [r.code for r in reasons]
    if all(c.startswith("cooldown") for c in codes):
        top: Literal[
            "all_providers_failed",
            "all_providers_cooldown",
            "empty_result",
            "no_providers",
        ] = "all_providers_cooldown"
    elif all(c == "empty_result" for c in codes):
        top = "empty_result"
    else:
        top = "all_providers_failed"

    parts: list[str] = []
    for r in reasons:
        bit = f"{r.provider}:{r.code}"
        if r.cooldown_remaining_seconds:
            bit += f"(cooldown {int(r.cooldown_remaining_seconds)}s)"
        if r.message and r.code not in {r.message, f"cooldown:{r.message}"}:
            # Keep message short in the one-liner.
            short = r.message.replace("\n", " ")[:160]
            bit += f" — {short}"
        parts.append(bit)

    message = f"{capability} failed: " + "; ".join(parts)
    return RequestFailure(code=top, message=message, reasons=reasons)


def format_failure_for_log(failure: RequestFailure | None) -> str:
    if failure is None:
        return ""
    bits = [f"{r.provider}:{r.code}" for r in failure.reasons]
    return f"{failure.code} [{', '.join(bits)}]"
