"""Phase 1 skeleton for Reddit / HackerNews nested comment tree collector."""

from __future__ import annotations

import re
from typing import Any

from grh.collectors.base import (
    BaseCollector,
    CollectionResult,
    CollectorNotImplementedError,
)

FORUM_THREAD_RE = re.compile(
    r"^https?://(?:(?:www|old)\.)?(?:reddit\.com/r/[^/]+/comments/|news\.ycombinator\.com/item\?id=)",
    re.IGNORECASE,
)


class ForumThreadCollector(BaseCollector):
    """Reserved Phase 2 collector interface for Reddit / HackerNews comment trees."""

    name = "forum_thread"

    def can_handle(self, target: str) -> bool:
        return bool(FORUM_THREAD_RE.match(target.strip()))

    async def collect(self, target: str, **kwargs: Any) -> CollectionResult:
        raise CollectorNotImplementedError(
            "ForumThreadCollector is reserved as a Phase 1 standard interface skeleton; "
            "implement Reddit JSON / HN Algolia comment tree traversal in Phase 2."
        )
