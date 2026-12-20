"""Multi-source intelligence collector plugins and router."""

from grh.collectors.base import (
    BaseCollector,
    CollectionResult,
    CollectorNotImplementedError,
    CollectorRouter,
    RateLimitError,
)
from grh.collectors.doc_local import DocLocalCollector
from grh.collectors.forum_thread import ForumThreadCollector
from grh.collectors.github_intel import GitHubIntelCollector
from grh.collectors.web_article import WebArticleCollector
from grh.collectors.x_cdp import PlaywrightXFetcher, TwoHopOrchestrator, XCDPCollector

__all__ = [
    "BaseCollector",
    "CollectionResult",
    "CollectorNotImplementedError",
    "CollectorRouter",
    "DocLocalCollector",
    "ForumThreadCollector",
    "GitHubIntelCollector",
    "PlaywrightXFetcher",
    "RateLimitError",
    "TwoHopOrchestrator",
    "WebArticleCollector",
    "XCDPCollector",
]
