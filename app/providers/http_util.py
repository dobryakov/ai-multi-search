from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

import httpx

from app.config import get_settings
from app.providers.proxy_pool import Proxy, get_proxy_pool


def get_http_client(*, use_proxy: bool = False) -> httpx.AsyncClient:
    """Create an httpx client.

    use_proxy=True routes this client through one proxy from the pool when the
    pool is READY. The chosen Proxy is attached as ``client._ams_proxy`` so a
    caller can report a failure via :func:`report_proxy_failure`. When proxying
    is off, the pool is empty, or every proxy is cooling down, the client runs
    directly — proxy support is always fail-open.
    """
    settings = get_settings()
    proxy_url: str | None = None
    chosen: Proxy | None = None
    if use_proxy:
        chosen = get_proxy_pool().acquire()
        if chosen is not None:
            proxy_url = chosen.url

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.http_timeout_seconds),
        follow_redirects=True,
        headers={"User-Agent": "ai-multi-search/0.1"},
        proxy=proxy_url,
    )
    # Stash for failure reporting; never logged/serialized with credentials.
    client._ams_proxy = chosen  # type: ignore[attr-defined]
    return client


def report_proxy_failure(client: httpx.AsyncClient, reason: str = "") -> None:
    """Put the proxy backing ``client`` (if any) into cooldown. Safe to always call."""
    proxy = getattr(client, "_ams_proxy", None)
    if proxy is not None:
        get_proxy_pool().mark_failed(proxy, reason=reason)


def public_url_block_reason(url: str) -> str | None:
    """Return why ``url`` must not be fetched, or None when it is a public host.

    ``dns`` means the hostname did not resolve. ``ssrf`` covers localhost,
    private/link-local/metadata targets, and non-http(s) URLs. DNS failure is
    distinct so scrape failover can stop instead of sending a dead host to a
    paid fetcher.
    """
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return "ssrf"
    if parsed.scheme not in {"http", "https"}:
        return "ssrf"
    host = parsed.hostname
    if not host:
        return "ssrf"
    lowered = host.lower()
    if lowered in {"localhost", "metadata.google.internal"}:
        return "ssrf"
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return "dns"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return "ssrf"
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
        ):
            return "ssrf"
    return None


def is_safe_public_url(url: str) -> bool:
    """Block obvious SSRF targets and hosts that do not resolve."""
    return public_url_block_reason(url) is None


def raise_if_unfetchable_scrape_url(url: str) -> None:
    """Raise before a scrape provider fetches ``url``."""
    reason = public_url_block_reason(url)
    if reason == "dns":
        raise ValueError("URL DNS resolution failed")
    if reason:
        raise ValueError("URL blocked by SSRF protection")
