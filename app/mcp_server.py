from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth.api_keys import AuthError, authenticate_bearer
from app.config import get_settings
from app.normalize.schema import (
    ContactEnrichRequest,
    LinkedInProfileRequest,
    ScrapeRequest,
    SearchRequest,
)
from app.providers.errors import ProviderEndpointError, ProviderSelectionError
from app.providers.scrapingdog_profile import LinkedInProfileValidationError
from app.services.search import SearchService

_service: SearchService | None = None


def bind_search_service(service: SearchService) -> None:
    global _service
    _service = service


def _svc() -> SearchService:
    if _service is None:
        raise RuntimeError("Search service is not bound to MCP")
    return _service


def _selection_error(exc: ProviderSelectionError) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "no_allowed_providers",
        "code": exc.code,
        "message": str(exc),
        "capability": exc.capability,
        "status": 400,
    }


def _mcp_transport_security() -> TransportSecuritySettings:
    """Allow localhost plus PUBLIC_BASE_URL host (Caddy terminates TLS)."""
    hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    origins = [
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    ]
    public = (get_settings().public_base_url or "").strip()
    if public:
        parsed = urlparse(public if "://" in public else f"https://{public}")
        host = (parsed.hostname or "").strip().lower()
        if host:
            hosts.extend([host, f"{host}:*"])
            scheme = parsed.scheme or "https"
            origins.extend([f"{scheme}://{host}", f"{scheme}://{host}:*"])
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def create_mcp() -> FastMCP:
    """Fresh FastMCP instance (session manager can only .run() once per instance)."""
    server = FastMCP(
        "ai-multi-search",
        instructions=(
            "Multi-provider internet search. Use search for free-text intents, "
            "or search_web/search_person/search_company for explicit capability routing. "
            "Use linkedin_profile when you already have a LinkedIn vanity id or URL and "
            "need the full Scrapingdog Profile JSON (no SERP fallback). "
            "Use contact_enrich to get decision-maker contacts and verified emails "
            "for a company (by name and/or domain). Pass ai_search=true only when "
            "structured providers are insufficient and an AI web-search fallback is OK."
        ),
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=_mcp_transport_security(),
    )

    @server.tool()
    async def search(
        query: str,
        limit: int = 10,
        language: str | None = None,
        country: str | None = None,
        structured: bool | None = None,
        enrich: bool = False,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> dict[str, Any]:
        """Search the internet. Intent is classified automatically (LLM then heuristics).

        structured: null=auto (on for person/company), true/false to force.
        enrich: engage research fan-out for company_search (default false).
        providers: optional allow-list of provider names (from /v1/capabilities).
        max_cost: optional max provider cost (intersected with providers).
        """
        try:
            resp = await _svc().search(
                SearchRequest(
                    query=query,
                    limit=limit,
                    language=language,
                    country=country,
                    structured=structured,
                    enrich=enrich,
                    providers=providers,
                    max_cost=max_cost,
                ),
                api_key_hint="mcp",
            )
        except ProviderSelectionError as exc:
            return _selection_error(exc)
        return resp.model_dump(mode="json")

    @server.tool()
    async def search_web(
        query: str,
        limit: int = 10,
        language: str | None = None,
        country: str | None = None,
        structured: bool | None = None,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> dict[str, Any]:
        """Explicit web search (skips LLM intent classification).

        providers/max_cost optionally restrict which providers may be called.
        """
        try:
            resp = await _svc().search(
                SearchRequest(
                    query=query,
                    type="web_search",
                    limit=limit,
                    language=language,
                    country=country,
                    structured=structured,
                    providers=providers,
                    max_cost=max_cost,
                ),
                api_key_hint="mcp",
            )
        except ProviderSelectionError as exc:
            return _selection_error(exc)
        return resp.model_dump(mode="json")

    @server.tool()
    async def search_person(
        query: str,
        limit: int = 10,
        structured: bool | None = None,
    ) -> dict[str, Any]:
        """Search for a person (structured entity extraction on by default)."""
        resp = await _svc().search(
            SearchRequest(
                query=query,
                type="person_search",
                limit=limit,
                structured=structured,
            ),
            api_key_hint="mcp",
        )
        return resp.model_dump(mode="json")

    @server.tool()
    async def search_company(
        query: str,
        limit: int = 10,
        structured: bool | None = None,
        enrich: bool = False,
    ) -> dict[str, Any]:
        """Search for a company/organization (structured entity extraction on by default).

        enrich: sequential engage-research facets (culture/hiring/funding/vendors/initiatives).
        """
        resp = await _svc().search(
            SearchRequest(
                query=query,
                type="company_search",
                limit=limit,
                structured=structured,
                enrich=enrich,
            ),
            api_key_hint="mcp",
        )
        return resp.model_dump(mode="json")

    @server.tool()
    async def scrape(
        url: str,
        formats: list[str] | None = None,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> dict[str, Any]:
        """Scrape a single public URL into markdown/text.

        On failure returns ok=false plus failure={code, message, reasons[]} —
        each reason has provider, outcome, code (http_403 / http_402 / cooldown_…),
        and the upstream message. Check failure before treating empty
        scrape_results as a soft miss.
        providers/max_cost optionally restrict which scrape providers may be called.
        """
        try:
            resp = await _svc().scrape(
                ScrapeRequest(  # type: ignore[arg-type]
                    url=url,
                    formats=formats or ["markdown"],
                    providers=providers,
                    max_cost=max_cost,
                ),
                api_key_hint="mcp",
            )
        except ProviderSelectionError as exc:
            return _selection_error(exc)
        return resp.model_dump(mode="json")

    @server.tool()
    async def search_and_scrape(
        query: str,
        limit: int = 10,
        language: str | None = None,
        country: str | None = None,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> dict[str, Any]:
        """Search the web, then scrape the top result URLs (composite capability).

        providers/max_cost apply to both phases, so the filtered web_search and
        scrape chains must each leave at least one allowed provider.
        """
        try:
            resp = await _svc().search(
                SearchRequest(
                    query=query,
                    type="search_and_scrape",
                    scrape=True,
                    limit=limit,
                    language=language,
                    country=country,
                    providers=providers,
                    max_cost=max_cost,
                ),
                api_key_hint="mcp",
            )
        except ProviderSelectionError as exc:
            return _selection_error(exc)
        return resp.model_dump(mode="json")

    @server.tool()
    async def linkedin_profile(
        type: str,
        id: str | None = None,
        url: str | None = None,
        premium: bool | None = None,
    ) -> dict[str, Any]:
        """Fetch full LinkedIn person/company JSON via Scrapingdog Profile API only.

        type: "person" or "company". Provide exactly one of id (vanity slug) or url.
        No SERP / Firecrawl / fallback. Free-text names are rejected.
        """
        if type not in {"person", "company"}:
            return {
                "error": "invalid_type",
                "message": 'type must be "person" or "company"',
            }
        try:
            resp = await _svc().linkedin_profile(
                LinkedInProfileRequest(type=type, id=id, url=url, premium=premium),  # type: ignore[arg-type]
                api_key_hint="mcp",
            )
            return resp.model_dump(mode="json")
        except LinkedInProfileValidationError as exc:
            return {"error": "validation_error", "message": str(exc), "status": 400}
        except ProviderEndpointError as exc:
            return {"error": "provider_error", "message": str(exc)}

    @server.tool()
    async def contact_enrich(
        name: str | None = None,
        domain: str | None = None,
        target_role: str | None = None,
        person_name: str | None = None,
        limit: int = 10,
        ai_search: bool = False,
        goal: str = "any_contact",
    ) -> dict[str, Any]:
        """Find decision-maker contacts (+ verified email) for a company.

        Provide at least one of name or domain. target_role narrows the people
        (e.g. "Head of Marketing"). Returns contacts[] with full_name, role,
        linkedin_url, email, email_status (valid|catch_all|invalid|unknown),
        confidence and source_url. Key-gated chain (Apollo → Hunter →
        Dropcontact; Firecrawl Contact only when enabled); set ai_search=true
        to also try Perplexity web-search last. On failure returns ok=false +
        failure{code,message}.
        """
        resp = await _svc().contact_enrich(
            ContactEnrichRequest(
                name=name,
                domain=domain,
                target_role=target_role,
                person_name=person_name,
                limit=limit,
                ai_search=ai_search,
                goal=goal,
            ),
            api_key_hint="mcp",
        )
        return resp.model_dump(mode="json")

    @server.tool()
    async def list_capabilities() -> dict[str, Any]:
        """List currently available search capabilities and providers."""
        return (await _svc().capabilities()).model_dump(mode="json")

    @server.tool()
    async def get_usage() -> dict[str, Any]:
        """Provider call counters and OpenRouter Jev cost totals (Redis-backed)."""
        return await _svc().usage_snapshot()

    return server


def _header_map(scope: Scope) -> dict[str, str]:
    return {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, v in (scope.get("headers") or [])
    }


async def _send_json(send: Send, status: int, payload: dict[str, str], *, extra_headers: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class _RequireApiKey:
    """Fail-closed Bearer check for the MCP mount."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = _header_map(scope)
            try:
                authenticate_bearer(headers.get("authorization"))
            except AuthError as exc:
                extra: list[tuple[bytes, bytes]] = []
                if exc.status_code == 401:
                    extra.append((b"www-authenticate", b"Bearer"))
                await _send_json(
                    send,
                    exc.status_code,
                    {"error": "unauthorized" if exc.status_code == 401 else "misconfigured", "message": exc.detail},
                    extra_headers=extra,
                )
                return
        await self.app(scope, receive, send)


class _RejectBareMcpGet:
    """Reject session-less GET (SSE) so clients do not hang on an empty stream.

    Streamable HTTP uses GET for an established session's event stream. A bare
    GET without ``Mcp-Session-Id`` previously returned 200 + endless empty SSE.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("method") == "GET":
            headers = _header_map(scope)
            session = headers.get("mcp-session-id") or headers.get("x-mcp-session-id")
            if not session:
                await _send_json(
                    send,
                    405,
                    {
                        "error": "mcp_sse_requires_session",
                        "message": (
                            "GET /mcp opens an SSE stream only with an active "
                            "Mcp-Session-Id. Initialize via POST first."
                        ),
                    },
                    extra_headers=[(b"allow", b"POST, DELETE")],
                )
                return
        await self.app(scope, receive, send)


def mcp_asgi_app(mcp: FastMCP) -> ASGIApp:
    """HTTP mount without nested lifespan (parent FastAPI owns session_manager.run())."""
    # Initialize session manager via FastMCP helper, then remount routes without lifespan.
    wrapped = mcp.streamable_http_app()
    inner = Starlette(routes=list(wrapped.routes), middleware=list(wrapped.user_middleware))
    return _RequireApiKey(_RejectBareMcpGet(inner))
