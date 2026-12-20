"""Curated X watchlist configuration and handle normalization."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from grh.collectors.x_cdp import PROFILE_URL_RE, RESERVED_X_HANDLES, STATUS_URL_RE
from grh.state import utc_now_iso

HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")


def normalize_x_handle(raw: str) -> str:
    """Normalize an X handle or profile/status URL into a bare validated handle."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Empty X handle or URL")

    if m := STATUS_URL_RE.match(cleaned):
        handle = m.group("handle")
    elif m := PROFILE_URL_RE.match(cleaned):
        handle = m.group("handle")
    elif re.match(r"^https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([^/?#]+)", cleaned, re.I):
        handle = re.match(
            r"^https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([^/?#]+)",
            cleaned,
            re.I,
        ).group(1)  # type: ignore[union-attr]
    else:
        handle = cleaned.lstrip("@").strip()

    handle = handle.lstrip("@").strip()
    if not HANDLE_RE.match(handle):
        raise ValueError(f"Invalid X handle: {raw!r}")
    if handle.lower() in RESERVED_X_HANDLES:
        raise ValueError(f"Reserved X route cannot be watched as a handle: {handle!r}")
    return handle


class WatchlistEntry(BaseModel):
    handle: str
    category: str = "research"
    priority: Literal["high", "normal", "low"] = "high"
    max_hops: int = Field(default=1, ge=1, le=2)
    include_replies: bool = True
    enabled: bool = True
    note: str = ""
    added_at: str = ""

    @field_validator("handle")
    @classmethod
    def _validate_handle(cls, value: str) -> str:
        return normalize_x_handle(value)


class WatchlistConfig(BaseModel):
    authors: list[WatchlistEntry] = Field(default_factory=list)


def load_watchlist(path: Path) -> WatchlistConfig:
    target = Path(path)
    if not target.exists():
        return WatchlistConfig()
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid watchlist YAML root in {target}; expected mapping.")
    return WatchlistConfig.model_validate(raw)


def save_watchlist(path: Path, wl: WatchlistConfig) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"authors": [entry.model_dump() for entry in wl.authors]}
    target.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def upsert_watchlist_entries(
    path: Path,
    raw_targets: list[str],
    *,
    category: str = "research",
    priority: Literal["high", "normal", "low"] = "high",
    max_hops: int = 1,
    include_replies: bool = True,
    note: str = "",
) -> tuple[WatchlistConfig, list[str], list[str]]:
    """Add or update watched X handles in `path`, returning `(wl, added, updated)`."""
    wl = load_watchlist(path)
    by_lower: dict[str, WatchlistEntry] = {e.handle.lower(): e for e in wl.authors}
    added: list[str] = []
    updated: list[str] = []
    now = utc_now_iso()

    for raw in raw_targets:
        handle = normalize_x_handle(raw)
        key = handle.lower()
        if key in by_lower:
            existing = by_lower[key]
            existing.handle = handle
            existing.category = category
            existing.priority = priority
            existing.max_hops = max_hops
            existing.include_replies = include_replies
            existing.enabled = True
            if note:
                existing.note = note
            if not existing.added_at:
                existing.added_at = now
            if handle not in updated:
                updated.append(handle)
        else:
            entry = WatchlistEntry(
                handle=handle,
                category=category,
                priority=priority,
                max_hops=max_hops,
                include_replies=include_replies,
                enabled=True,
                note=note,
                added_at=now,
            )
            wl.authors.append(entry)
            by_lower[key] = entry
            added.append(handle)

    save_watchlist(path, wl)
    return wl, added, updated


def remove_watchlist_handles(
    path: Path, raw_targets: list[str]
) -> tuple[WatchlistConfig, list[str]]:
    """Remove handles from `path` case-insensitively, returning `(wl, removed)`."""
    wl = load_watchlist(path)
    to_remove: set[str] = set()
    for raw in raw_targets:
        handle = normalize_x_handle(raw)
        to_remove.add(handle.lower())

    kept: list[WatchlistEntry] = []
    removed: list[str] = []
    for entry in wl.authors:
        if entry.handle.lower() in to_remove:
            removed.append(entry.handle)
        else:
            kept.append(entry)

    wl.authors = kept
    save_watchlist(path, wl)
    return wl, removed
