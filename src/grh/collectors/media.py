"""Lossless X media URL normalization and raw-byte downloader."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from grh.config import AppConfig
from grh.models import IntelItem, MediaAsset

LEGACY_SIZE_SUFFIX_RE = re.compile(r":(small|medium|large|orig|thumb)$", re.IGNORECASE)
IMAGE_EXT_IN_PATH_RE = re.compile(r"\.(png|jpe?g|webp|gif)$", re.IGNORECASE)
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

VIDEO_THUMB_PREFIXES = (
    "/ext_tw_video_thumb/",
    "/amplify_video_thumb/",
    "/tweet_video_thumb/",
)

EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def normalize_x_media_orig_url(raw_url: str) -> str:
    """Normalize pbs.twimg.com media URLs to lossless `name=orig` without transcoding format."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""

    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if host != "pbs.twimg.com":
        return cleaned

    path = LEGACY_SIZE_SUFFIX_RE.sub("", parts.path or "")
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    query_dict = dict(query_pairs)

    if path.startswith(VIDEO_THUMB_PREFIXES):
        if "name" in query_dict:
            query_dict["name"] = "orig"
            new_query = urlencode(query_dict)
            return urlunsplit((parts.scheme or "https", parts.netloc, path, new_query, ""))
        return urlunsplit((parts.scheme or "https", parts.netloc, path, parts.query, ""))

    if path.startswith("/media/") or path.startswith("/card_img/"):
        ext_match = IMAGE_EXT_IN_PATH_RE.search(path)
        if ext_match:
            ext_raw = ext_match.group(1).lower()
            fmt = "jpg" if ext_raw == "jpeg" else ext_raw
            path = path[: ext_match.start()]
            query_dict.setdefault("format", fmt)
        query_dict["name"] = "orig"
        new_query = urlencode(query_dict)
        return urlunsplit((parts.scheme or "https", parts.netloc, path, new_query, ""))

    return urlunsplit((parts.scheme or "https", parts.netloc, path, parts.query, ""))


def infer_image_extension(content_type: str, url: str, data: bytes) -> tuple[str, str]:
    """Determine lossless `(ext, mime_type)` from magic bytes first, rejecting non-image payloads."""
    if len(data) < 4:
        raise ValueError("Empty or truncated media payload")

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"

    ct = (content_type or "").split(";")[0].strip().lower()
    sniff = data.lstrip()[:64].lower()
    if sniff.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<svg", b"{", b"[")):
        raise ValueError(f"Non-image payload received (content_type={ct or 'unknown'})")
    if ct in {"text/html", "application/json", "text/plain", "application/xml", "text/xml"}:
        raise ValueError(f"Non-image content-type received: {ct}")

    if ct in MIME_TO_EXT:
        ext = MIME_TO_EXT[ct]
        return ext, EXT_TO_MIME[ext]

    # URL fallback only when HTTP Content-Type indicates an image
    if ct.startswith("image/"):
        parts = urlsplit(url)
        q = dict(parse_qsl(parts.query))
        fmt = (q.get("format") or "").strip().lower()
        if fmt in {"png", "jpg", "jpeg", "webp", "gif"}:
            ext = ".jpg" if fmt == "jpeg" else f".{fmt}"
            return ext, EXT_TO_MIME[ext]
        ext_match = IMAGE_EXT_IN_PATH_RE.search(parts.path or "")
        if ext_match:
            ext_raw = ext_match.group(1).lower()
            ext = ".jpg" if ext_raw == "jpeg" else f".{ext_raw}"
            return ext, EXT_TO_MIME[ext]

    raise ValueError(f"Unrecognized or non-image media payload (content_type={ct or 'unknown'})")


def _safe_tweet_dir_name(item_id: str) -> str:
    cleaned = SAFE_ID_RE.sub("_", (item_id or "unknown").strip())
    return cleaned.strip("_.") or "unknown"


def _asset_stem(prefix: str, idx: int, kind: str, orig_url: str) -> str:
    url_hash8 = hashlib.sha256(orig_url.encode("utf-8")).hexdigest()[:8]
    safe_kind = SAFE_ID_RE.sub("_", kind or "photo").strip("_") or "photo"
    return f"{prefix}{idx:02d}_{safe_kind}_{url_hash8}"


class MediaDownloader:
    """Concurrent lossless media downloader with on-disk hash cache and URL fallback."""

    def __init__(
        self,
        cfg: AppConfig,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.transport = transport

    def _find_cached_file(self, item_dir: Path, stem: str, orig_url: str) -> tuple[Path, str, str, str, int] | None:
        if not item_dir.exists():
            return None
        for candidate in sorted(item_dir.glob(f"{stem}.*")):
            if not candidate.is_file():
                continue
            try:
                data = candidate.read_bytes()
            except OSError:
                continue
            if not data or len(data) > self.cfg.x_cdp.media_max_file_bytes:
                continue
            try:
                ext, mime = infer_image_extension(
                    EXT_TO_MIME.get(candidate.suffix.lower(), ""), orig_url, data
                )
            except ValueError:
                continue
            sha = hashlib.sha256(data).hexdigest()
            return candidate, ext, mime, sha, len(data)
        return None

    async def _fetch_raw_bytes(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        asset: MediaAsset,
    ) -> tuple[bytes, str, str]:
        urls_to_try = [asset.orig_url]
        if asset.source_url and asset.source_url != asset.orig_url:
            urls_to_try.append(asset.source_url)

        last_exc: Exception | None = None
        async with sem:
            for idx, target_url in enumerate(urls_to_try):
                try:
                    resp = await client.get(target_url)
                    if resp.status_code in {400, 403, 404} and idx + 1 < len(urls_to_try):
                        last_exc = RuntimeError(f"HTTP {resp.status_code} on {target_url}")
                        continue
                    resp.raise_for_status()
                    data = resp.content
                    if len(data) > self.cfg.x_cdp.media_max_file_bytes:
                        raise ValueError(
                            f"Media exceeds max_file_bytes ({len(data)} > {self.cfg.x_cdp.media_max_file_bytes})"
                        )
                    ct = resp.headers.get("content-type", "")
                    ext, mime = infer_image_extension(ct, target_url, data)
                    return data, ext, mime
                except Exception as exc:
                    last_exc = exc
                    if idx + 1 < len(urls_to_try):
                        continue
        assert last_exc is not None
        raise last_exc

    async def download_items_media(self, items: list[IntelItem]) -> dict[str, int]:
        """Download lossless original bytes for all media & parent_media across `items`."""
        slots: list[tuple[IntelItem, str, int, MediaAsset]] = []
        for item in items:
            for idx, asset in enumerate(item.media, start=1):
                prefix = "q" if asset.from_quoted else ""
                slots.append((item, prefix, idx, asset))
            for idx, asset in enumerate(item.parent_media, start=1):
                slots.append((item, "p", idx, asset))

        if not slots:
            return {"total": 0, "downloaded": 0, "cached": 0, "failed": 0}

        media_root = self.cfg.media_dir_path
        media_root.mkdir(parents=True, exist_ok=True)
        sem = asyncio.Semaphore(max(1, self.cfg.x_cdp.media_max_concurrency))

        # Deduplicate concurrent network downloads by orig_url
        in_flight: dict[str, asyncio.Task[tuple[Path, str, str, int]]] = {}
        stats = {"total": len(slots), "downloaded": 0, "cached": 0, "failed": 0}
        pending_slots: list[tuple[IntelItem, str, int, MediaAsset, str]] = []

        # Pass 1: resolve on-disk cache hits first without opening HTTP client if all cached
        cached_by_url: dict[str, tuple[Path, str, str, int]] = {}
        for item, prefix, idx, asset in slots:
            orig_url = asset.orig_url or normalize_x_media_orig_url(asset.source_url)
            if not orig_url:
                asset.download_status = "failed"
                asset.download_error = "Empty media URL"
                stats["failed"] += 1
                continue

            if orig_url in cached_by_url:
                c_path, c_mime, c_sha, c_size = cached_by_url[orig_url]
                self._apply_downloaded(asset, c_path, c_mime, c_sha, c_size)
                stats["cached"] += 1
                continue

            if asset.local_path:
                existing_path = Path(asset.local_path)
                if existing_path.is_file():
                    try:
                        existing_data = existing_path.read_bytes()
                        if 0 < len(existing_data) <= self.cfg.x_cdp.media_max_file_bytes:
                            _ext, e_mime = infer_image_extension(
                                EXT_TO_MIME.get(existing_path.suffix.lower(), ""),
                                orig_url,
                                existing_data,
                            )
                            e_sha = hashlib.sha256(existing_data).hexdigest()
                            cached_by_url[orig_url] = (
                                existing_path,
                                e_mime,
                                e_sha,
                                len(existing_data),
                            )
                            self._apply_downloaded(
                                asset, existing_path, e_mime, e_sha, len(existing_data)
                            )
                            stats["cached"] += 1
                            continue
                    except Exception:
                        pass

            item_dir = media_root / _safe_tweet_dir_name(item.item_id)
            stem = _asset_stem(prefix, idx, asset.kind, orig_url)
            hit = self._find_cached_file(item_dir, stem, orig_url)
            if hit is not None:
                c_path, _ext, c_mime, c_sha, c_size = hit
                cached_by_url[orig_url] = (c_path, c_mime, c_sha, c_size)
                self._apply_downloaded(asset, c_path, c_mime, c_sha, c_size)
                stats["cached"] += 1
                continue

            pending_slots.append((item, prefix, idx, asset, orig_url))

        if not pending_slots:
            return stats

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=self.cfg.x_cdp.media_timeout_sec,
            transport=self.transport,
        ) as client:

            async def _download_to_disk(
                target_dir: Path, stem: str, asset_obj: MediaAsset
            ) -> tuple[Path, str, str, int]:
                data, ext, mime = await self._fetch_raw_bytes(client, sem, asset_obj)
                target_dir.mkdir(parents=True, exist_ok=True)
                out_path = target_dir / f"{stem}{ext}"
                out_path.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                return out_path, mime, sha, len(data)

            # Launch one network task per unique pending orig_url
            slot_tasks: list[tuple[MediaAsset, str, asyncio.Task[tuple[Path, str, str, int]], bool]] = []
            for item, prefix, idx, asset, orig_url in pending_slots:
                is_primary = orig_url not in in_flight
                if is_primary:
                    item_dir = media_root / _safe_tweet_dir_name(item.item_id)
                    stem = _asset_stem(prefix, idx, asset.kind, orig_url)
                    in_flight[orig_url] = asyncio.create_task(
                        _download_to_disk(item_dir, stem, asset)
                    )
                slot_tasks.append((asset, orig_url, in_flight[orig_url], is_primary))

            for asset, _orig_url, task, is_primary in slot_tasks:
                try:
                    out_path, mime, sha, size_bytes = await task
                    self._apply_downloaded(asset, out_path, mime, sha, size_bytes)
                    if is_primary:
                        stats["downloaded"] += 1
                    else:
                        stats["cached"] += 1
                except Exception as exc:
                    asset.download_status = "failed"
                    asset.download_error = str(exc)[:300]
                    stats["failed"] += 1

        return stats

    @staticmethod
    def _apply_downloaded(
        asset: MediaAsset,
        local_path: Path,
        mime: str,
        sha: str,
        size_bytes: int,
    ) -> None:
        asset.local_path = str(local_path)
        asset.mime_type = mime
        asset.sha256 = sha
        asset.size_bytes = size_bytes
        asset.download_status = "downloaded"
        asset.download_error = ""
