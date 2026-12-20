"""Canonical data schemas for gdrive-research-hub."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

SourceType = Literal[
    "x_post",
    "x_reply",
    "x_article",
    "web_article",
    "local_doc",
    "github_issue",
    "forum_thread",
]


class EngagementMetrics(BaseModel):
    likes: int = 0
    replies: int = 0
    reposts: int = 0
    bookmarks: int = 0
    views: int = 0


class ScoreResult(BaseModel):
    item_id: str
    score: float = Field(ge=0.0, le=10.0)
    domains: list[str] = Field(default_factory=list)
    reason: str = ""
    is_high_value_author: bool = False
    author_signal_reason: str = ""
    scored_by: str = "rule"


class MediaAsset(BaseModel):
    """Lossless media attachment metadata & download/projection lineage."""

    media_id: str = ""
    kind: Literal["photo", "video_thumb", "animated_gif_thumb", "article_image", "card_image"] = "photo"
    source_url: str
    orig_url: str
    alt_text: str = ""
    width: int = 0
    height: int = 0
    mime_type: str = ""
    sha256: str = ""
    size_bytes: int = 0
    local_path: str = ""
    batch_rel_path: str = ""
    gdrive_path: str = ""
    from_quoted: bool = False
    download_status: Literal["pending", "downloaded", "failed"] = "pending"
    download_error: str = ""


class IntelItem(BaseModel):
    """Canonical intelligence item preserving 100% lossless raw text and hierarchy."""

    item_id: str
    source_type: SourceType
    platform: str
    url: str
    author_handle: str = ""
    author_name: str = ""
    author_id: str = ""
    created_at: str = ""
    title: str = ""
    raw_text: str
    parent_id: str | None = None
    parent_author_handle: str | None = None
    parent_text: str | None = None
    quoted_id: str | None = None
    quoted_author_handle: str | None = None
    quoted_text: str | None = None
    thread_root_id: str | None = None
    is_retweet: bool = False
    hop_depth: int = Field(default=0, ge=0, le=2)
    metrics: EngagementMetrics = Field(default_factory=EngagementMetrics)
    media: list[MediaAsset] = Field(default_factory=list)
    parent_media: list[MediaAsset] = Field(default_factory=list)
    score_result: ScoreResult | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class IntelThread(BaseModel):
    seed_url: str
    root_item: IntelItem
    items: list[IntelItem] = Field(default_factory=list)
    hop_depth: int = Field(default=0, ge=0, le=2)
    status: Literal["collected", "skipped_irrelevant", "rate_limited", "error"] = "collected"
    max_score: float = 0.0
    candidate_handles: list[str] = Field(default_factory=list)


class EntityProfile(BaseModel):
    entity_id: str
    platform: str = "x"
    handle: str
    display_name: str = ""
    discovered_from: str = ""
    high_value_reason: str = ""
    domains: list[str] = Field(default_factory=list)
    max_score: float = 0.0
    last_crawled_at: str | None = None
    last_item_id: str | None = None
    max_depth_crawled: int = 0
    items: list[IntelItem] = Field(default_factory=list)


class PKMDocument(BaseModel):
    rel_path: str
    category: str
    title: str
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    headings: list[str] = Field(default_factory=list)
    summary: str = ""
    mtime: float = 0.0
    size_bytes: int = 0


class PKMMatch(BaseModel):
    document: PKMDocument
    score: float = 0.0
    matched_terms: list[str] = Field(default_factory=list)
    gdrive_mirror_path: str = ""
    is_baseline: bool = False
    inline_full_text: str | None = None


class BatchManifest(BaseModel):
    batch_id: str
    slug: str
    created_at: str
    seeds: list[str] = Field(default_factory=list)
    hop_stats: dict[str, Any] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    pkm_matches: list[dict[str, Any]] = Field(default_factory=list)
    entities: list[dict[str, Any]] = Field(default_factory=list)
    bundle_files: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
