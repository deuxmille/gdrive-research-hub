"""Compile lossless batch bundles, auto-split >250KB, update entity dossiers and CSV registry."""

from __future__ import annotations

import csv
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grh.config import AppConfig
from grh.models import (
    BatchManifest,
    EntityProfile,
    IntelItem,
    IntelThread,
    MediaAsset,
    PKMMatch,
)
from grh.pkm_bridge.guard import sanitize_filename
from grh.state import StateStore

ITEM_MARKER_RE = re.compile(r"<!--\s*item_id:([^\s>]+)\s*-->")


def _split_oversized_block(block: str, max_bytes: int) -> list[str]:
    """Split a single oversized section by paragraph or line while staying <= max_bytes."""
    paragraphs = block.split("\n\n")
    chunks: list[str] = []
    current = ""

    def _flush() -> None:
        nonlocal current
        if current:
            chunks.append(current)
            current = ""

    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate.encode("utf-8")) <= max_bytes:
            current = candidate
            continue
        _flush()
        if len(para.encode("utf-8")) <= max_bytes:
            current = para
            continue
        # Line-level fallback
        line_buf = ""
        for line in para.splitlines():
            cand_line = f"{line_buf}\n{line}" if line_buf else line
            if len(cand_line.encode("utf-8")) <= max_bytes:
                line_buf = cand_line
            else:
                if line_buf:
                    chunks.append(line_buf)
                line_buf = line
        if line_buf:
            current = line_buf

    _flush()
    return chunks


def split_markdown_by_size(
    md_text: str, max_bytes: int, doc_label: str = "Document"
) -> list[str]:
    """Split Markdown along ## / ### heading boundaries so each part <= max_bytes UTF-8."""
    if len(md_text.encode("utf-8")) <= max_bytes:
        return [md_text]

    # Split at H2 or H3 boundaries preserving headings
    sections = re.split(r"(?=^#{2,3}\s+)", md_text, flags=re.MULTILINE)
    sections = [s for s in sections if s]

    header_reserve = 256
    effective_limit = max(2048, max_bytes - header_reserve)

    expanded_sections: list[str] = []
    for sec in sections:
        if len(sec.encode("utf-8")) <= effective_limit:
            expanded_sections.append(sec)
        else:
            expanded_sections.extend(_split_oversized_block(sec, effective_limit))

    raw_parts: list[str] = []
    buf = ""
    for sec in expanded_sections:
        candidate = f"{buf}\n{sec}" if buf else sec
        if len(candidate.encode("utf-8")) <= effective_limit:
            buf = candidate
        else:
            if buf:
                raw_parts.append(buf)
            buf = sec
    if buf:
        raw_parts.append(buf)

    total = len(raw_parts)
    if total <= 1:
        return [md_text]

    formatted: list[str] = []
    for idx, body in enumerate(raw_parts, start=1):
        banner = f"> **{doc_label} — Part {idx} / {total}**\n\n"
        formatted.append(banner + body.lstrip())
    return formatted


def _media_kind_label(asset: MediaAsset) -> str:
    if asset.from_quoted:
        return "引用原帖配图"
    mapping = {
        "photo": "正文配图",
        "video_thumb": "视频缩略图",
        "animated_gif_thumb": "动图缩略图",
        "article_image": "文章配图",
        "card_image": "链接卡片配图",
    }
    return mapping.get(asset.kind, "正文配图")


def _stage_media_assets(
    items: list[IntelItem],
    target_media_dir: Path,
    remote_media_prefix: str,
) -> list[Path]:
    """Copy lossless downloaded media files into `target_media_dir` and annotate paths."""
    staged: dict[str, Path] = {}
    prefix_clean = remote_media_prefix.rstrip("/")

    for item in items:
        safe_item_id = sanitize_filename(item.item_id)
        for is_parent, asset_list in ((False, item.media), (True, item.parent_media)):
            for idx, asset in enumerate(asset_list, start=1):
                if asset.download_status != "downloaded" or not asset.local_path:
                    continue
                src_path = Path(asset.local_path)
                if not src_path.is_file():
                    continue
                tag = "p" if is_parent else ("q" if asset.from_quoted else "")
                ext = src_path.suffix.lower() or ".bin"
                safe_kind = sanitize_filename(asset.kind)
                filename = f"{safe_item_id}_{tag}{idx:02d}_{safe_kind}{ext}"
                target_media_dir.mkdir(parents=True, exist_ok=True)
                dst_path = target_media_dir / filename
                if not dst_path.exists() or dst_path.stat().st_size != src_path.stat().st_size:
                    shutil.copy2(src_path, dst_path)
                asset.batch_rel_path = f"media/{filename}"
                asset.gdrive_path = f"{prefix_clean}/{filename}"
                staged[str(dst_path)] = dst_path

    return sorted(staged.values(), key=lambda p: p.name)


def _format_media_entries(assets: list[MediaAsset], header: str) -> list[str]:
    lines = ["", header, ""]
    for idx, asset in enumerate(assets, start=1):
        label = _media_kind_label(asset)
        meta_bits: list[str] = []
        if asset.width and asset.height:
            meta_bits.append(f"{asset.width}x{asset.height}")
        if asset.size_bytes:
            meta_bits.append(f"{asset.size_bytes / 1024:.1f} KB")
        if asset.sha256:
            meta_bits.append(f"sha256={asset.sha256[:12]}")
        meta_str = f" ({', '.join(meta_bits)})" if meta_bits else ""
        lines.append(f"- **[{label} #{idx}]**{meta_str}")
        if asset.alt_text:
            lines.append(f"  - Alt: {asset.alt_text}")
        lines.append(f"  - Orig URL: {asset.orig_url or asset.source_url}")
        if asset.gdrive_path:
            lines.append(f"  - Drive Lossless File: `{asset.gdrive_path}`")
        if asset.download_status == "downloaded" and asset.batch_rel_path:
            safe_alt = f"{label} {idx}".replace("[", "").replace("]", "")
            lines.append("")
            lines.append(f"![{safe_alt}]({asset.batch_rel_path})")
            lines.append("")
        elif asset.download_status != "downloaded":
            err = f" ({asset.download_error})" if asset.download_error else ""
            lines.append(f"  - Status: `{asset.download_status}`{err}")
    return lines


def _format_item_block(item: IntelItem, heading_level: str = "###") -> str:
    score_val = f"{item.score_result.score:.2f}" if item.score_result else "N/A"
    domains = ", ".join(item.score_result.domains) if item.score_result and item.score_result.domains else "-"
    reason = item.score_result.reason if item.score_result else ""
    m = item.metrics
    author_label = f"@{item.author_handle}" if item.author_handle else (item.author_name or item.platform)
    title_suffix = f" — {item.title}" if item.title else ""

    lines = [
        f"{heading_level} `{item.item_id}` ({item.source_type}) | {author_label}{title_suffix}",
        f"- **URL**: {item.url}",
        f"- **Timestamp**: `{item.created_at or 'unknown'}` | **Hop**: `{item.hop_depth}` | **Score**: `{score_val}` | **Domains**: `{domains}`",
        f"- **Metrics**: likes=`{m.likes}`, replies=`{m.replies}`, reposts=`{m.reposts}`, bookmarks=`{m.bookmarks}`, views=`{m.views}`",
    ]
    if reason:
        lines.append(f"- **Score Reason**: {reason}")
    if item.parent_id or item.parent_text:
        p_author = f"@{item.parent_author_handle}" if item.parent_author_handle else "upstream"
        p_id = item.parent_id or ""
        lines.append("")
        lines.append(f"> **回复上游 {p_author} (`{p_id}`)**:")
        for pline in (item.parent_text or "").splitlines() or ["(no parent text captured)"]:
            lines.append(f"> {pline}")
    if item.parent_media:
        lines.extend(_format_media_entries(item.parent_media, "**上游原帖配图（Parent Media）**:"))
    if item.quoted_id or item.quoted_text:
        q_author = f"@{item.quoted_author_handle}" if item.quoted_author_handle else "quoted"
        q_id = item.quoted_id or ""
        lines.append("")
        lines.append(f"> **引用原帖 {q_author} (`{q_id}`)**:")
        for qline in (item.quoted_text or "").splitlines() or [""]:
            lines.append(f"> {qline}")

    lines.extend(["", "**原文（Verbatim Raw Text）**:", "", item.raw_text, ""])
    if isinstance(item.metadata, dict):
        expanded_urls = item.metadata.get("expanded_urls")
        card_title = str(item.metadata.get("card_title") or "").strip()
        if isinstance(expanded_urls, list) and expanded_urls:
            lines.append(f"- **External Links**: {', '.join(str(u) for u in expanded_urls)}")
            if card_title:
                lines.append(f"- **Card Title**: {card_title}")
            lines.append("")
    if item.media:
        lines.extend(_format_media_entries(item.media, "**附图与原始媒体（Lossless Attached Media）**:"))
    video_urls = item.metadata.get("video_urls") if isinstance(item.metadata, dict) else None
    if isinstance(video_urls, list) and video_urls:
        lines.append(f"- **Video Stream URLs**: {', '.join(str(u) for u in video_urls)}")
        lines.append("")
    return "\n".join(lines)


class BatchCompiler:
    """Compile lossless staging batches, entity dossiers, and source registry CSV."""

    def __init__(self, cfg: AppConfig, state: StateStore) -> None:
        self.cfg = cfg
        self.state = state

    def compile_batch(
        self,
        slug: str,
        seeds: list[str],
        threads: list[IntelThread],
        items: list[IntelItem],
        entities: list[EntityProfile],
        pkm_matches: list[PKMMatch],
        hop_stats: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
        date_str: str | None = None,
    ) -> dict[str, Any]:
        today = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        safe_slug = sanitize_filename(slug)
        batch_id = f"{today}_{safe_slug}"
        batch_dir = self.cfg.staging_dir_path / batch_id
        batch_dir.mkdir(parents=True, exist_ok=True)

        # 0. Stage lossless batch media before writing raw_batch.json and bundle Markdown
        media_dir = batch_dir / "media"
        remote_media_prefix = (
            f"{self.cfg.gdrive.remote}:{self.cfg.gdrive.cloud_root}/{self.cfg.gdrive.batches_dir}/{batch_id}/media"
        )
        items_to_stage: list[IntelItem] = list(items)
        seen_item_objs = {id(it) for it in items_to_stage}
        for th in threads:
            for th_it in [th.root_item] + list(th.items):
                if id(th_it) not in seen_item_objs:
                    items_to_stage.append(th_it)
                    seen_item_objs.add(id(th_it))
        batch_media_files = _stage_media_assets(
            items_to_stage, media_dir, remote_media_prefix=remote_media_prefix
        )

        # Compute media summary counts across unique items
        unique_items_by_id: dict[str, IntelItem] = {}
        for it in items_to_stage:
            unique_items_by_id.setdefault(it.item_id, it)
        media_total = 0
        media_downloaded = 0
        for it in unique_items_by_id.values():
            for asset in list(it.media) + list(it.parent_media):
                media_total += 1
                if asset.download_status == "downloaded" and asset.batch_rel_path:
                    media_downloaded += 1

        # 1. Lossless raw JSON cache
        raw_payload = {
            "batch_id": batch_id,
            "slug": slug,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "seeds": seeds,
            "hop_stats": hop_stats or {},
            "threads": [t.model_dump() for t in threads],
            "items": [it.model_dump() for it in items],
            "entities": [e.model_dump() for e in entities],
            "pkm_matches": [m.model_dump() for m in pkm_matches],
            "warnings": warnings or [],
        }
        raw_json_path = batch_dir / "raw_batch.json"
        raw_json_path.write_text(
            json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 2. Build 00_BATCH_BUNDLE Markdown (lossless corpus + Chapter 1 PKM Context)
        bundle_md = self._render_bundle_markdown(
            batch_id=batch_id,
            slug=slug,
            seeds=seeds,
            threads=threads,
            items=items,
            entities=entities,
            pkm_matches=pkm_matches,
        )
        parts = split_markdown_by_size(
            bundle_md,
            max_bytes=self.cfg.bundler.max_bundle_bytes,
            doc_label=f"Batch Bundle `{batch_id}`",
        )
        bundle_files: list[Path] = []
        if len(parts) == 1:
            p = batch_dir / "00_BATCH_BUNDLE.md"
            p.write_text(parts[0], encoding="utf-8")
            bundle_files.append(p)
        else:
            for idx, part_content in enumerate(parts, start=1):
                p = batch_dir / f"00_BATCH_BUNDLE_part{idx}.md"
                p.write_text(part_content, encoding="utf-8")
                bundle_files.append(p)

        # 3. Incrementally merge entity dossiers under data/entities/
        entity_files, entity_media_files = self._update_entity_dossiers(entities)

        # 4. Export global source_registry.csv
        registry_csv = self._export_source_registry()

        # 5. Write batch_manifest.md
        manifest = BatchManifest(
            batch_id=batch_id,
            slug=slug,
            created_at=datetime.now(timezone.utc).isoformat(),
            seeds=seeds,
            hop_stats=hop_stats or {},
            counts={
                "threads": len(threads),
                "items": len(items),
                "entities": len(entities),
                "pkm_matches": len(pkm_matches),
                "bundle_parts": len(bundle_files),
                "media_total": media_total,
                "media_downloaded": media_downloaded,
            },
            pkm_matches=[
                {
                    "rel_path": m.document.rel_path,
                    "gdrive_mirror_path": m.gdrive_mirror_path,
                    "score": m.score,
                    "is_baseline": m.is_baseline,
                }
                for m in pkm_matches
            ],
            entities=[
                {
                    "entity_id": e.entity_id,
                    "handle": e.handle,
                    "max_score": e.max_score,
                    "items_kept": len(e.items),
                    "domains": e.domains,
                }
                for e in entities
            ],
            bundle_files=[str(p) for p in bundle_files],
            warnings=warnings or [],
        )
        manifest_path = batch_dir / "batch_manifest.md"
        manifest_path.write_text(self._render_manifest_markdown(manifest), encoding="utf-8")

        return {
            "batch_id": batch_id,
            "batch_dir": batch_dir,
            "raw_json": raw_json_path,
            "bundle_files": bundle_files,
            "manifest_path": manifest_path,
            "media_dir": media_dir,
            "media_files": batch_media_files,
            "entity_files": entity_files,
            "entity_media_dir": self.cfg.entities_dir_path / "media",
            "entity_media_files": entity_media_files,
            "registry_csv": registry_csv,
            "manifest": manifest,
        }

    def _render_bundle_markdown(
        self,
        batch_id: str,
        slug: str,
        seeds: list[str],
        threads: list[IntelThread],
        items: list[IntelItem],
        entities: list[EntityProfile],
        pkm_matches: list[PKMMatch],
    ) -> str:
        lines: list[str] = [
            f"# Research Intel Batch Bundle: `{batch_id}`",
            "",
            f"- **Topic Slug**: `{slug}`",
            f"- **Generated At (UTC)**: `{datetime.now(timezone.utc).isoformat()}`",
            f"- **Seeds**: {len(seeds)}",
            f"- **Total Kept Items**: {len(items)} | **Entities**: {len(entities)}",
            "",
            "## 第一部分：本地既有知识库关联导航（Related PKM Context）",
            "",
        ]

        baselines = [m for m in pkm_matches if m.is_baseline]
        related = [m for m in pkm_matches if not m.is_baseline]

        for base in baselines:
            base_body = base.inline_full_text or ""
            fence = "`" * (max((len(m.group(0)) for m in re.finditer(r"`+", base_body)), default=3) + 1)
            lines.extend(
                [
                    f"### 基准对照笔记（Pinned Baseline）: `{base.document.rel_path}`",
                    f"- **Google Drive Mirror**: `{base.gdrive_mirror_path}`",
                    f"- **Title**: {base.document.title}",
                    "",
                    f"{fence}markdown",
                    base_body,
                    fence,
                    "",
                ]
            )

        if related:
            lines.extend(
                [
                    f"| 序号 | 关联度 | 知识库路径 | 云端位置 (`{self.cfg.gdrive.cloud_root}`) | 命中词 / 标签 | 核心摘要与 YAML 属性 |",
                    "|---:|---:|---|---|---|---|",
                ]
            )
            for idx, m in enumerate(related, start=1):
                doc = m.document
                tags_preview = ", ".join(doc.tags[:5]) if doc.tags else "-"
                terms_preview = ", ".join(m.matched_terms[:5]) if m.matched_terms else "-"
                rel_key = (self.cfg.pkm.relevance_field or "relevance").strip()
                meta_keys = {"type", "topic", "status", "priority"}
                if rel_key:
                    meta_keys.add(rel_key)
                yaml_bits = ", ".join(
                    f"{k}:{v}"
                    for k, v in doc.frontmatter.items()
                    if k in meta_keys
                )
                summary_clean = doc.summary.replace("|", "/").replace("\n", " ")[:220]
                lines.append(
                    f"| {idx} | {m.score:.2f} | `{doc.rel_path}` | `{m.gdrive_mirror_path}` | {terms_preview} / {tags_preview} | ({yaml_bits or '-'}) {summary_clean} |"
                )
            lines.append("")
        elif not baselines:
            lines.append("_未命中高相关性历史 PKM 笔记。_\n")

        # Chapter 2: Hop 0 Core Seeds & Discussions
        lines.extend(["## 第二部分：核心情报语料（Hop 0 种子与完整讨论）", ""])
        hop0_threads = [t for t in threads if t.hop_depth == 0]
        if not hop0_threads:
            hop0_standalone = [it for it in items if it.hop_depth == 0]
            if not hop0_standalone:
                lines.append("_本批次暂无通过规则/阈值筛选的 Hop 0 语料。_\n")
            for it in hop0_standalone:
                lines.append(_format_item_block(it, heading_level="###"))
        else:
            for idx, th in enumerate(hop0_threads, start=1):
                lines.append(
                    f"### Seed {idx}: `{th.seed_url}` (status=`{th.status}`, max_score=`{th.max_score:.2f}`)"
                )
                lines.append("")
                if th.status == "skipped_irrelevant":
                    lines.append(
                        f"- **Gate 0 截断**：主帖与评论最高分 `{th.max_score:.2f}` 低于阈值，已终止 1-Hop/2-Hop 扩展。保留根帖原文供审计："
                    )
                    lines.append("")
                    lines.append(_format_item_block(th.root_item, heading_level="####"))
                else:
                    for it in th.items:
                        lines.append(_format_item_block(it, heading_level="####"))

        # Chapter 3: Entity Deep Dives (Hop 1)
        lines.extend(["## 第三部分：跨渠道人物与 1-Hop 深挖语料（Entity Deep Dives）", ""])
        if not entities:
            lines.append("_本批次未触发 1-Hop 人物深挖。_\n")
        else:
            for ent in entities:
                domains_str = ", ".join(ent.domains) if ent.domains else "-"
                lines.extend(
                    [
                        f"### @{ent.handle} (`{ent.entity_id}`)",
                        f"- **Display Name**: {ent.display_name or '-'} | **Max Score**: `{ent.max_score:.2f}` | **Domains**: `{domains_str}`",
                        f"- **Discovered From**: {ent.discovered_from or '-'}",
                        f"- **High-Value Signal**: {ent.high_value_reason or '-'}",
                        f"- **Incremental Cursor (`last_item_id`)**: `{ent.last_item_id or '-'}`",
                        "",
                    ]
                )
                if not ent.items:
                    lines.append("_增量窗口内无新增达标条目 (`>= 6.0`)。_\n")
                for it in ent.items:
                    lines.append(_format_item_block(it, heading_level="####"))

        # Chapter 4: Hop 2 High-Signal Context Threads
        lines.extend(["## 第四部分：2-Hop 高分线索完整上下文（High-Signal Context Threads）", ""])
        hop2_threads = [t for t in threads if t.hop_depth == 2]
        if not hop2_threads:
            lines.append("_本批次未触发 2-Hop 上下文补全。_\n")
        else:
            for idx, th in enumerate(hop2_threads, start=1):
                lines.append(
                    f"### Hop-2 Thread {idx}: `{th.seed_url}` (max_score=`{th.max_score:.2f}`)"
                )
                lines.append("")
                for it in th.items:
                    lines.append(_format_item_block(it, heading_level="####"))

        return "\n".join(lines).rstrip() + "\n"

    def _update_entity_dossiers(self, entities: list[EntityProfile]) -> tuple[list[Path], list[Path]]:
        out_dir = self.cfg.entities_dir_path
        out_dir.mkdir(parents=True, exist_ok=True)
        entity_media_dir = out_dir / "media"
        remote_entity_media_prefix = (
            f"{self.cfg.gdrive.remote}:{self.cfg.gdrive.cloud_root}/{self.cfg.gdrive.dossiers_dir}/media"
        )
        written: list[Path] = []
        staged_media: dict[str, Path] = {}

        for ent in entities:
            safe_handle = sanitize_filename(ent.handle or ent.entity_id)
            dossier_path = out_dir / f"{ent.platform}_{safe_handle}.md"

            existing_ids: set[str] = set()
            existing_body_entries: list[str] = []
            if dossier_path.exists():
                existing_text = dossier_path.read_text(encoding="utf-8")
                existing_ids = set(ITEM_MARKER_RE.findall(existing_text))
                marker_idx = existing_text.find("## Collected Items")
                if marker_idx != -1:
                    existing_body_entries.append(
                        existing_text[marker_idx + len("## Collected Items") :].strip()
                    )

            cloned_items = [it.model_copy(deep=True) for it in ent.items]
            for mp in _stage_media_assets(
                cloned_items,
                entity_media_dir,
                remote_media_prefix=remote_entity_media_prefix,
            ):
                staged_media[str(mp)] = mp

            new_blocks: list[str] = []
            for it in cloned_items:
                if it.item_id in existing_ids:
                    continue
                existing_ids.add(it.item_id)
                new_blocks.append(f"<!-- item_id:{it.item_id} -->\n{_format_item_block(it, heading_level='###')}")

            header_lines = [
                "---",
                f"entity_id: {ent.entity_id}",
                f"platform: {ent.platform}",
                f"handle: {ent.handle}",
                f"display_name: {ent.display_name}",
                f"domains: {json.dumps(ent.domains, ensure_ascii=False)}",
                f"max_score: {ent.max_score:.2f}",
                f"last_item_id: {ent.last_item_id or ''}",
                f"updated_at: {datetime.now(timezone.utc).isoformat()}",
                "---",
                "",
                f"# Entity Dossier: @{ent.handle}",
                "",
                f"- **Discovered From**: {ent.discovered_from or '-'}",
                f"- **High-Value Reason**: {ent.high_value_reason or '-'}",
                f"- **Domains**: {', '.join(ent.domains) or '-'}",
                f"- **Max Score**: `{ent.max_score:.2f}` | **Total Logged Items**: `{len(existing_ids)}`",
                "",
                "## Collected Items",
                "",
            ]
            combined_entries = "\n\n".join(
                part for part in (new_blocks + existing_body_entries) if part
            )
            dossier_path.write_text(
                "\n".join(header_lines) + combined_entries + "\n", encoding="utf-8"
            )
            written.append(dossier_path)

        return written, sorted(staged_media.values(), key=lambda p: p.name)

    def _export_source_registry(self) -> Path:
        catalog_dir = self.cfg.catalog_dir_path
        catalog_dir.mkdir(parents=True, exist_ok=True)
        csv_path = catalog_dir / "source_registry.csv"
        entities = self.state.list_entities()

        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "entity_id",
                    "platform",
                    "handle",
                    "display_name",
                    "domains",
                    "max_score",
                    "discovered_from",
                    "high_value_reason",
                    "last_crawled_at",
                    "last_item_id",
                ]
            )
            for ent in entities:
                writer.writerow(
                    [
                        ent.entity_id,
                        ent.platform,
                        ent.handle,
                        ent.display_name,
                        ";".join(ent.domains),
                        f"{ent.max_score:.2f}",
                        ent.discovered_from,
                        ent.high_value_reason,
                        ent.last_crawled_at or "",
                        ent.last_item_id or "",
                    ]
                )
        return csv_path

    def _render_manifest_markdown(self, manifest: BatchManifest) -> str:
        lines = [
            f"# Batch Manifest: `{manifest.batch_id}`",
            "",
            f"- **Slug**: `{manifest.slug}`",
            f"- **Created At (UTC)**: `{manifest.created_at}`",
            f"- **Bundle Files**: {', '.join(Path(p).name for p in manifest.bundle_files)}",
            "",
            "## Counts & Hop Stats",
            "",
            "| Metric | Value |",
            "|---|---|",
        ]
        for k, v in manifest.counts.items():
            lines.append(f"| `{k}` | {v} |")
        for k, v in manifest.hop_stats.items():
            lines.append(f"| `hop:{k}` | {v} |")

        lines.extend(["", "## Seeds", ""])
        for s in manifest.seeds:
            lines.append(f"- `{s}`")

        lines.extend(["", "## Related PKM Notes", ""])
        for m in manifest.pkm_matches:
            tag = "BASELINE" if m.get("is_baseline") else f"score={m.get('score')}"
            lines.append(
                f"- `{m.get('rel_path')}` ({tag}) -> `{m.get('gdrive_mirror_path')}`"
            )

        if manifest.warnings:
            lines.extend(["", "## Warnings", ""])
            for w in manifest.warnings:
                lines.append(f"- {w}")

        return "\n".join(lines) + "\n"
