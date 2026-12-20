"""Local document collector supporting .md, .txt, and .pdf files."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from grh.collectors.base import BaseCollector, CollectionResult
from grh.models import IntelItem, IntelThread
from grh.pkm_bridge.indexer import _read_text_resilient, parse_frontmatter

SUPPORTED_LOCAL_EXTS = {".md", ".markdown", ".txt", ".pdf"}


def _resolve_local_path(target: str) -> Path:
    if target.lower().startswith("file://"):
        parsed = urlparse(target)
        path_str = unquote(parsed.path)
        if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        return Path(path_str)
    return Path(target)


def _extract_pdf_text(path: Path) -> tuple[str, dict[str, Any]]:
    """Extract per-page text and normalized metadata from a PDF using BSD-licensed pypdf."""
    meta: dict[str, Any] = {}
    pages: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        if reader.metadata:
            for key, value in reader.metadata.items():
                if not value:
                    continue
                clean_key = str(key).lstrip("/").strip().lower()
                if clean_key:
                    meta[clean_key] = str(value)
        meta["page_count"] = len(reader.pages)
        meta["parser"] = "pypdf"
        for idx, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()
            pages.append(f"<!-- Page {idx} -->\n{page_text}")
        return "\n\n".join(pages).strip(), meta
    except Exception as exc:
        raise RuntimeError(f"Failed to parse PDF '{path}': {exc}") from exc


class DocLocalCollector(BaseCollector):
    """Import local .md / .txt / .pdf documents into canonical IntelItem objects."""

    name = "doc_local"

    def can_handle(self, target: str) -> bool:
        lower = target.strip().lower()
        if lower.startswith(("http://", "https://")):
            return False
        path = _resolve_local_path(target.strip())
        if path.suffix.lower() in SUPPORTED_LOCAL_EXTS:
            return True
        return path.exists() and path.is_file() and path.suffix.lower() in SUPPORTED_LOCAL_EXTS

    async def collect(self, target: str, **kwargs: Any) -> CollectionResult:
        path = _resolve_local_path(target.strip()).resolve()
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"Local document not found: {path}")

        ext = path.suffix.lower()
        if ext not in SUPPORTED_LOCAL_EXTS:
            raise ValueError(f"Unsupported local file extension '{ext}' for {path}")

        metadata: dict[str, Any] = {
            "file_path": str(path),
            "extension": ext,
            "size_bytes": path.stat().st_size,
        }
        title = path.stem

        if ext == ".pdf":
            raw_text, pdf_meta = _extract_pdf_text(path)
            metadata.update(pdf_meta)
            if pdf_meta.get("title"):
                title = str(pdf_meta["title"]).strip() or title
        else:
            full_text = _read_text_resilient(path)
            fm, body = parse_frontmatter(full_text)
            if fm:
                metadata["frontmatter"] = fm
                if fm.get("title"):
                    title = str(fm["title"]).strip() or title
            for line in body.splitlines():
                stripped = line.strip()
                if stripped.startswith("# ") and title == path.stem:
                    title = stripped[2:].strip()
                    break
            raw_text = full_text

        digest = hashlib.sha256(f"{path}:{raw_text}".encode("utf-8", errors="ignore")).hexdigest()[:16]
        mtime_iso = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
        item_id = f"doc:{digest}"

        item = IntelItem(
            item_id=item_id,
            source_type="local_doc",
            platform="local_doc",
            url=path.as_uri(),
            author_handle=str(metadata.get("frontmatter", {}).get("author", "") or metadata.get("author", "")),
            author_name=str(metadata.get("frontmatter", {}).get("author", "") or metadata.get("author", "")),
            created_at=str(metadata.get("frontmatter", {}).get("date", "") or mtime_iso),
            title=title,
            raw_text=raw_text,
            thread_root_id=item_id,
            hop_depth=0,
            metadata=metadata,
        )
        thread = IntelThread(
            seed_url=str(path),
            root_item=item,
            items=[item],
            hop_depth=0,
            status="collected",
        )
        return CollectionResult(
            seed=target,
            collector_name=self.name,
            threads=[thread],
            items=[item],
            requests_used=1,
        )
