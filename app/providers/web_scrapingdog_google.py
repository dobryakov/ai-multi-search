from __future__ import annotations

from app.config import Settings, get_settings
from app.providers.base import BaseProvider, ProviderRequest, ProviderResponse


class ScrapingdogGoogleProvider(BaseProvider):
    """Scrapingdog Google SERP (`/google`). Disabled: the hop is forbidden.

    ``available()`` is always False so the manager never calls the endpoint.
    LinkedIn Profile providers keep using the same Scrapingdog key.
    """

    name = "scrapingdog_google"
    capability = "web_search"
    priority = 100
    cost = 100

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def available(self) -> bool:
        return False

    async def run(self, request: ProviderRequest) -> ProviderResponse:
        raise RuntimeError("scrapingdog_google is disabled")
