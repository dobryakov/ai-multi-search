from __future__ import annotations

import hashlib
import logging
from typing import Any

from app.config import Settings, get_settings
from app.providers.cooldown import ProviderCooldownout, get_provider_cooldown

logger = logging.getLogger(__name__)


def serper_key_id(key: str) -> str:
    """Stable short id for logs/Redis — never the full secret."""
    key = key.strip()
    if len(key) >= 8:
        return f"serper:{key[-8:]}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    return f"serper:{digest}"


def serper_key_cooldown_name(key: str) -> str:
    return f"serper_key:{serper_key_id(key)}"


class SerperKeyPool:
    """Ordered Serper API keys with per-key cooldown."""

    def __init__(
        self,
        settings: Settings | None = None,
        cooldown: ProviderCooldownout | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.cooldown = cooldown or get_provider_cooldown()

    def keys(self) -> list[str]:
        return self.settings.resolved_serper_keys()

    async def available_keys(self) -> list[str]:
        out: list[str] = []
        for key in self.keys():
            if await self.cooldown.is_active(serper_key_cooldown_name(key)):
                continue
            out.append(key)
        return out

    async def mark_cooldown(self, key: str, reason: str, seconds: int | None = None) -> int:
        name = serper_key_cooldown_name(key)
        ttl = await self.cooldown.mark(name, reason, seconds=seconds)
        logger.info(
            "Serper key cooldown key_id=%s ttl=%ss reason=%s",
            serper_key_id(key),
            ttl,
            reason,
        )
        return ttl

    async def key_status(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for key in self.keys():
            kid = serper_key_id(key)
            info = await self.cooldown.get(serper_key_cooldown_name(key))
            rows.append(
                {
                    "key_id": kid,
                    "cooldown": bool(info),
                    "remaining_seconds": (info or {}).get("remaining_seconds"),
                    "reason": (info or {}).get("reason"),
                }
            )
        return rows
