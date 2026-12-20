"""Collector base classes, shared errors, and automatic input router."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, Field

from grh.models import EntityProfile, IntelItem, IntelThread


class CollectorNotImplementedError(NotImplementedError):
    """Raised by Phase 2 skeleton collectors not yet implemented."""


class RateLimitError(RuntimeError):
    """Raised when an upstream platform signals HTTP 429 / rate limit."""

    def __init__(
        self,
        message: str = "Rate limit encountered (HTTP 429)",
        retry_after_sec: float | None = None,
        url: str = "",
    ) -> None:
        super().__init__(message)
        self.retry_after_sec = retry_after_sec
        self.url = url


class CollectionResult(BaseModel):
    seed: str
    collector_name: str
    threads: list[IntelThread] = Field(default_factory=list)
    items: list[IntelItem] = Field(default_factory=list)
    entities: list[EntityProfile] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    requests_used: int = 0
    rate_limited: bool = False


class BaseCollector(ABC):
    """Abstract base class for all intelligence source collectors."""

    name: str = "base"

    @abstractmethod
    def can_handle(self, target: str) -> bool:
        """Return True if this collector owns the given URL or filesystem path."""

    @abstractmethod
    async def collect(self, target: str, **kwargs: Any) -> CollectionResult:
        """Collect raw lossless items/threads from the target."""


class CollectorRouter:
    """Route heterogeneous URLs and local file paths to the matching collector."""

    def __init__(self, collectors: list[BaseCollector]) -> None:
        self.collectors = collectors

    def resolve(self, target: str) -> BaseCollector:
        cleaned = target.strip()
        for collector in self.collectors:
            if collector.can_handle(cleaned):
                return collector
        raise ValueError(f"No collector registered for input target: {target}")
