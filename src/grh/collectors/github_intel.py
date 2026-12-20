"""Phase 1 skeleton for GitHub Issues / PRs / Discussions collector."""

from __future__ import annotations

import re
from typing import Any

from grh.collectors.base import (
    BaseCollector,
    CollectionResult,
    CollectorNotImplementedError,
)

GITHUB_INTEL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/[^/]+/[^/]+/(?:issues|pull|discussions)/\d+",
    re.IGNORECASE,
)


class GitHubIntelCollector(BaseCollector):
    """Reserved Phase 2 collector interface for GitHub Issues / PRs / Discussions."""

    name = "github_intel"

    def can_handle(self, target: str) -> bool:
        return bool(GITHUB_INTEL_RE.match(target.strip()))

    async def collect(self, target: str, **kwargs: Any) -> CollectionResult:
        raise CollectorNotImplementedError(
            "GitHubIntelCollector is reserved as a Phase 1 standard interface skeleton; "
            "implement GraphQL/REST issue & PR comment thread ingestion in Phase 2."
        )
