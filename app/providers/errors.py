from __future__ import annotations

from typing import Any


class ProviderSelectionError(RuntimeError):
    """Requested provider filters leave no available provider for a capability."""

    code = "no_allowed_providers"

    def __init__(
        self,
        capability: str,
        *,
        providers: list[str] | None = None,
        max_cost: int | None = None,
    ) -> None:
        self.capability = capability
        self.providers = providers
        self.max_cost = max_cost
        super().__init__(
            f"no_allowed_providers for {capability}: "
            f"no available provider matches providers={providers!r}, max_cost={max_cost!r}"
        )


class ProviderEndpointError(RuntimeError):
    """Provider failure that still carries endpoint attempt metadata for usage logs."""

    def __init__(
        self,
        message: str,
        *,
        endpoint: str | None = None,
        endpoint_attempts: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.endpoint = endpoint
        self.endpoint_attempts = endpoint_attempts or []
