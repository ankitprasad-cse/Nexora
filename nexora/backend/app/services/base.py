"""Base service helper keeping settings and session dependencies explicit."""

from __future__ import annotations

from app.core.config import Settings, get_settings


class BaseService:
    """Shared base class for stateless or request-scoped Nexora services."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings: Settings = settings or get_settings()
