from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


class PoolState(str, Enum):
    """Explicit pool lifecycle states.

    DISABLED — feature off (PROXY_ENABLED is false). acquire() always None.
    EMPTY    — feature on, but no usable proxy loaded (file missing / all lines
               malformed). Treated like DISABLED at call sites: fail-open.
    READY    — at least one proxy parsed and usable.
    """

    DISABLED = "disabled"
    EMPTY = "empty"
    READY = "ready"


@dataclass(frozen=True)
class Proxy:
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def url(self) -> str:
        """httpx-compatible proxy URL. Credentials included only when present."""
        auth = ""
        if self.username:
            auth = self.username
            if self.password:
                auth += f":{self.password}"
            auth += "@"
        return f"http://{auth}{self.host}:{self.port}"

    def masked(self) -> str:
        """Stable key for logs / cooldown — never exposes credentials."""
        return f"{self.host}:{self.port}"

    @property
    def is_rotating(self) -> bool:
        """True for a provider-side rotating endpoint (Webshare `-rotate`).

        Such an endpoint already picks a fresh upstream IP per request, so it
        must never be quarantined: cooling down the single endpoint would just
        disable proxying wholesale. Detected by the documented `-rotate`
        username suffix (e.g. ``user-rotate``).
        """
        return bool(self.username) and self.username.lower().endswith("-rotate")


def parse_proxy_line(raw: str) -> Proxy | None:
    """Parse one proxy line. Returns None for blank/comment/malformed input.

    Never raises. Accepts, tolerantly:
      host:port
      host:port:user:pass            (Webshare download format)
      user:pass@host:port
      http://user:pass@host:port     (scheme stripped, always treated as http)
    """
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        _, line = line.split("://", 1)

    user: str | None = None
    pwd: str | None = None

    if "@" in line:
        creds, hostpart = line.rsplit("@", 1)
        if ":" in creds:
            user, pwd = creds.split(":", 1)
        else:
            user = creds or None
        fields = hostpart.split(":")
        if len(fields) < 2:
            return None
        host, port_s = fields[0], fields[1]
    else:
        fields = line.split(":")
        if len(fields) == 2:
            host, port_s = fields[0], fields[1]
        elif len(fields) >= 4:
            host, port_s, user = fields[0], fields[1], fields[2]
            pwd = ":".join(fields[3:])  # password may itself contain ':'
        else:
            return None

    try:
        port = int(port_s)
    except ValueError:
        return None
    if not host or not (0 < port < 65536):
        return None
    return Proxy(host=host, port=port, username=user or None, password=pwd or None)


class ProxyPool:
    """Round-robin pool of outbound proxies with per-proxy cooldown.

    State machine (explicit entry/process/exit per the project convention):

      LOAD    : read PROXY_LIST_FILE once, lazily → sets state READY|EMPTY|DISABLED.
                Any file/parse problem degrades to EMPTY, never an exception.
      SELECT  : acquire() rotates the cursor and returns the next proxy whose
                cooldown has expired; None when disabled/empty/all-cooling.
      COOLDOWN: mark_failed() quarantines one proxy for PROXY_COOLDOWN_SECONDS.
                It re-enters the rotation automatically once the TTL lapses.

    Cooldown is in-process (proxies are a process-local resource); it does not
    use Redis. Thread-safe for the sync selection path.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._proxies: list[Proxy] = []
        self._cooldown_until: dict[str, float] = {}
        self._cursor = 0
        self._state = PoolState.DISABLED
        self._loaded = False

    # --- LOAD -----------------------------------------------------------------
    def _load(self) -> None:
        if not self.settings.proxy_enabled:
            self._state = PoolState.DISABLED
            self._loaded = True
            logger.info("proxy pool disabled (PROXY_ENABLED=false)")
            return

        path = self.settings.proxy_list_file.strip()
        proxies: list[Proxy] = []
        bad = 0

        if not path:
            logger.warning("PROXY_ENABLED but PROXY_LIST_FILE empty; no proxies")
        elif not os.path.isfile(path):
            logger.warning("proxy list file not found: %s; running without proxies", path)
        else:
            try:
                with open(path, encoding="utf-8") as fh:
                    for raw in fh:
                        parsed = parse_proxy_line(raw)
                        if parsed is not None:
                            proxies.append(parsed)
                        elif raw.strip() and not raw.strip().startswith("#"):
                            bad += 1
            except OSError as exc:
                logger.warning("proxy list unreadable %s: %s; running without proxies", path, exc)

        self._proxies = proxies
        self._state = PoolState.READY if proxies else PoolState.EMPTY
        self._loaded = True
        if bad:
            logger.warning("proxy pool: skipped %d malformed line(s)", bad)
        logger.info("proxy pool loaded: %d proxy(ies), state=%s", len(proxies), self._state.value)

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if not self._loaded:
                self._load()

    # --- query ----------------------------------------------------------------
    @property
    def state(self) -> PoolState:
        self.ensure_loaded()
        return self._state

    def enabled(self) -> bool:
        return self.state == PoolState.READY

    # --- SELECT ---------------------------------------------------------------
    def acquire(self) -> Proxy | None:
        """Next usable proxy (round-robin), or None if none can serve now."""
        self.ensure_loaded()
        if self._state != PoolState.READY:
            return None
        now = time.time()
        with self._lock:
            n = len(self._proxies)
            for _ in range(n):
                proxy = self._proxies[self._cursor % n]
                self._cursor = (self._cursor + 1) % n
                if self._cooldown_until.get(proxy.masked(), 0.0) <= now:
                    return proxy
            return None  # every proxy is cooling down

    # --- COOLDOWN -------------------------------------------------------------
    def mark_failed(self, proxy: Proxy | None, reason: str = "") -> None:
        if proxy is None:
            return
        if proxy.is_rotating:
            # Provider rotates the upstream IP itself; quarantining the single
            # endpoint would disable proxying entirely. Skip cooldown.
            logger.debug("proxy %s is rotating; skip cooldown", proxy.masked())
            return
        ttl = max(0, int(self.settings.proxy_cooldown_seconds))
        if ttl <= 0:
            return
        with self._lock:
            self._cooldown_until[proxy.masked()] = time.time() + ttl
        logger.info("proxy %s cooldown %ss reason=%s", proxy.masked(), ttl, reason or "unknown")

    def status(self) -> dict:
        self.ensure_loaded()
        now = time.time()
        with self._lock:
            cooling = sum(1 for p in self._proxies if self._cooldown_until.get(p.masked(), 0.0) > now)
            total = len(self._proxies)
        return {
            "state": self._state.value,
            "total": total,
            "in_cooldown": cooling,
            "available": total - cooling,
        }

    def reset(self) -> None:
        """Force a reload on next use (tests / config reload)."""
        with self._lock:
            self._loaded = False
            self._proxies = []
            self._cooldown_until = {}
            self._cursor = 0
            self._state = PoolState.DISABLED


_pool: ProxyPool | None = None


def get_proxy_pool() -> ProxyPool:
    global _pool
    if _pool is None:
        _pool = ProxyPool()
    return _pool


def set_proxy_pool(pool: ProxyPool | None) -> None:
    global _pool
    _pool = pool
