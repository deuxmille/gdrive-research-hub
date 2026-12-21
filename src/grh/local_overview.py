"""Unified local+cloud search index and local Markdown overview dashboard."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grh.config import AppConfig
from grh.models import PKMDocument
from grh.pkm_bridge.indexer import PKMIndexer, _clean_summary, _read_text_resilient, parse_frontmatter
from grh.watchlist import load_watchlist

MANIFEST_SLUG_RE = re.compile(r"^\s*-\s*\*\*Slug\*\*:\s*`([^`]+)`", re.MULTILINE)
MANIFEST_CREATED_RE = re.compile(r"^\s*-\s*\*\*Created At \(UTC\)\*\*:\s*`([^`]+)`", re.MULTILINE)
MANIFEST_METRIC_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|\s*$", re.MULTILINE)
MANIFEST_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$", re.MULTILINE)


@dataclass(frozen=True)
class BatchSummary:
    batch_id: str
    slug: str
    created_at: str
    items_count: int
    entities_count: int
    media_count: int
    bundle_files: list[str] = field(default_factory=list)
    seeds: list[str] = field(default_factory=list)
    manifest_path: Path | None = None
    batch_dir: Path | None = None
    cloud_rel_dir: str = ""
    summary_text: str = ""


def _parse_int(raw: Any, default: int = 0) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _parse_manifest_seeds(manifest_text: str) -> list[str]:
    seeds: list[str] = []
    in_seeds = False
    for line in manifest_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_seeds = stripped.lower() == "## seeds"
            continue
        if in_seeds and stripped.startswith("- "):
            seed = stripped[2:].strip().strip("`")
            if seed:
                seeds.append(seed)
    return seeds


def _infer_date_prefix(batch_id: str) -> str:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})_", batch_id)
    return m.group(1) if m else ""


def scan_local_batches(cfg: AppConfig) -> list[BatchSummary]:
    """Scan local staging directories (supporting both raw_batch.json and manifest-only batches)."""
    staging = cfg.staging_dir_path
    if not staging.exists():
        return []

    batches_dir = cfg.gdrive.batches_dir.strip("/")
    summaries: list[BatchSummary] = []

    for entry in sorted(staging.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir() or entry.name == "catalog":
            continue

        batch_id = entry.name
        manifest_path = entry / "batch_manifest.md"
        raw_batch_path = entry / "raw_batch.json"
        bundles = sorted(p.name for p in entry.glob("00_BATCH_BUNDLE*.md"))
        media_dir = entry / "media"
        local_media_files = (
            sum(1 for p in media_dir.iterdir() if p.is_file())
            if media_dir.exists() and media_dir.is_dir()
            else 0
        )

        slug = batch_id
        created_at = _infer_date_prefix(batch_id)
        items_count = 0
        entities_count = 0
        media_count = local_media_files
        seeds: list[str] = []
        summary_parts: list[str] = []

        if manifest_path.exists():
            manifest_text = _read_text_resilient(manifest_path)
            if m_slug := MANIFEST_SLUG_RE.search(manifest_text):
                slug = m_slug.group(1).strip()
            if m_dt := MANIFEST_CREATED_RE.search(manifest_text):
                created_at = m_dt.group(1).strip()
            metrics = {
                m.group(1).strip(): m.group(2).strip()
                for m in MANIFEST_METRIC_RE.finditer(manifest_text)
            }
            items_count = _parse_int(metrics.get("items"), items_count)
            entities_count = _parse_int(metrics.get("entities"), entities_count)
            media_count = max(
                media_count,
                _parse_int(metrics.get("media_downloaded"), 0),
                _parse_int(metrics.get("media_total"), 0),
            )
            seeds = _parse_manifest_seeds(manifest_text)
            summary_parts.append(_clean_summary(manifest_text, limit=480))

        if raw_batch_path.exists():
            try:
                raw_data = json.loads(raw_batch_path.read_text(encoding="utf-8"))
                if isinstance(raw_data, dict):
                    raw_items = raw_data.get("items") or []
                    raw_entities = raw_data.get("entities") or []
                    raw_seeds = raw_data.get("seeds") or []
                    if raw_data.get("slug"):
                        slug = str(raw_data["slug"])
                    if raw_data.get("created_at"):
                        created_at = str(raw_data["created_at"])
                    if raw_items:
                        items_count = max(items_count, len(raw_items))
                    if raw_entities:
                        entities_count = max(entities_count, len(raw_entities))
                    if raw_seeds and not seeds:
                        seeds = [str(s) for s in raw_seeds]
                    snippets: list[str] = []
                    for it in raw_items[:6]:
                        if isinstance(it, dict) and it.get("raw_text"):
                            snippets.append(str(it["raw_text"])[:140])
                    if snippets:
                        summary_parts.append(" | ".join(snippets))
            except Exception:
                pass

        summaries.append(
            BatchSummary(
                batch_id=batch_id,
                slug=slug,
                created_at=created_at,
                items_count=items_count,
                entities_count=entities_count,
                media_count=media_count,
                bundle_files=bundles,
                seeds=seeds,
                manifest_path=manifest_path if manifest_path.exists() else None,
                batch_dir=entry,
                cloud_rel_dir=f"{batches_dir}/{batch_id}",
                summary_text=" ".join(summary_parts)[:900],
            )
        )

    return summaries


def load_catalog_documents(cfg: AppConfig) -> list[PKMDocument]:
    """Load cached cloud_catalog_index.json (falling back safely if absent)."""
    indexer = PKMIndexer(cfg)
    for cache_path in (indexer.cloud_index_cache_path, indexer.index_cache_path):
        if cache_path.exists():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, list) and raw:
                    docs: list[PKMDocument] = []
                    for item in raw:
                        doc = PKMDocument.model_validate(item)
                        fm = dict(doc.frontmatter)
                        fm.setdefault("grh_source", "catalog")
                        doc.frontmatter = fm
                        docs.append(doc)
                    return docs
            except Exception:
                continue

    if indexer.resources_dir.exists():
        docs, _ = indexer.scan(write_outputs=False)
        for doc in docs:
            doc.frontmatter = {**doc.frontmatter, "grh_source": "catalog"}
        return docs
    return []


def _query_sqlite_item_docs(cfg: AppConfig, *, min_item_score: float = 5.0) -> list[PKMDocument]:
    db_path = cfg.state_db_path
    if not db_path.exists():
        return []

    batches_dir = cfg.gdrive.batches_dir.strip("/")
    docs: list[PKMDocument] = []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT item_id, source_type, platform, url, author_handle, created_at,
                   raw_text, score, domains_json, updated_at
            FROM items
            WHERE COALESCE(score, 0.0) >= ? OR source_type IN ('local_doc', 'web_article')
            ORDER BY COALESCE(score, 0.0) DESC, created_at DESC
            """,
            (min_item_score,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    for r in rows:
        item_id = str(r["item_id"])
        source_type = str(r["source_type"] or "intel")
        handle = str(r["author_handle"] or "").lstrip("@").strip() or source_type
        created_at = str(r["created_at"] or "")[:10]
        raw_text = str(r["raw_text"] or "").strip()
        score = float(r["score"]) if r["score"] is not None else 0.0
        url = str(r["url"] or "")
        try:
            domains = json.loads(r["domains_json"] or "[]")
            if not isinstance(domains, list):
                domains = []
        except json.JSONDecodeError:
            domains = []

        first_line = raw_text.splitlines()[0].strip() if raw_text else item_id
        title = f"@{handle} [{created_at}|{source_type}|{score:.1f}] {first_line[:90]}"
        rel_path = f"{batches_dir}/_sqlite/{handle}/{item_id}"
        docs.append(
            PKMDocument(
                rel_path=rel_path,
                category=source_type,
                title=title,
                frontmatter={
                    "grh_source": "intel_item",
                    "item_id": item_id,
                    "author_handle": handle,
                    "score": f"{score:.2f}",
                    "url": url,
                    "created_at": created_at,
                },
                tags=[str(d) for d in domains] + [handle, source_type],
                headings=[title],
                summary=raw_text[:600],
            )
        )
    return docs


def _extract_dossier_handle(md_path: Path, fm: dict[str, Any]) -> str:
    raw = str(fm.get("handle") or "").strip().lstrip("@").strip()
    if raw:
        return raw
    return md_path.stem[2:] if md_path.stem.startswith("x_") else md_path.stem


def _load_local_dossier_docs(cfg: AppConfig) -> list[PKMDocument]:
    entities_dir = cfg.entities_dir_path
    if not entities_dir.exists():
        return []

    dossiers_dir = cfg.gdrive.dossiers_dir.strip("/")
    docs: list[PKMDocument] = []
    for md_path in sorted(entities_dir.glob("*.md")):
        text = _read_text_resilient(md_path)
        fm, body = parse_frontmatter(text)
        headings = [
            f"{m.group(1)} {m.group(2).strip()}"
            for m in MANIFEST_HEADING_RE.finditer(body)
        ][:16]
        title = md_path.stem
        for h in headings:
            if h.startswith("# "):
                title = h[2:].strip()
                break
        stat = md_path.stat()
        handle = _extract_dossier_handle(md_path, fm)
        docs.append(
            PKMDocument(
                rel_path=f"{dossiers_dir}/{md_path.stem}.docx",
                category="entity_dossier",
                title=title,
                frontmatter={
                    **{str(k): str(v) for k, v in fm.items()},
                    "grh_source": "dossier",
                    "local_path": md_path.as_posix(),
                    "handle": handle,
                },
                tags=["dossier", handle],
                headings=headings,
                summary=_clean_summary(body, limit=700),
                mtime=stat.st_mtime,
                size_bytes=stat.st_size,
            )
        )
    return docs


def _load_local_batch_docs(cfg: AppConfig) -> list[PKMDocument]:
    docs: list[PKMDocument] = []
    for batch in scan_local_batches(cfg):
        local_ref = (
            batch.manifest_path.as_posix()
            if batch.manifest_path is not None
            else (batch.batch_dir.as_posix() if batch.batch_dir is not None else "")
        )
        title = f"{batch.batch_id} ({batch.items_count} items, {batch.media_count} media)"
        docs.append(
            PKMDocument(
                rel_path=f"{batch.cloud_rel_dir}/batch_manifest.md",
                category="intel_batch",
                title=title,
                frontmatter={
                    "grh_source": "batch",
                    "batch_id": batch.batch_id,
                    "slug": batch.slug,
                    "local_path": local_ref,
                    "items_count": str(batch.items_count),
                    "media_count": str(batch.media_count),
                },
                tags=["intel_batch", batch.slug] + [s[:80] for s in batch.seeds[:4]],
                headings=[title] + batch.seeds[:6],
                summary=f"{batch.slug.replace('_', ' ')} {' '.join(batch.seeds)} {batch.summary_text}"[:800],
            )
        )
    return docs


def build_unified_search_docs(
    cfg: AppConfig,
    *,
    scope: str = "all",
    min_item_score: float = 5.0,
) -> list[PKMDocument]:
    """Build unified search corpus across cloud catalog, local batches, dossiers, and SQLite items."""
    norm_scope = scope.strip().lower()
    if norm_scope not in {"all", "catalog", "intel"}:
        raise ValueError(f"Unsupported search scope: {scope!r}. Expected 'all', 'catalog', or 'intel'.")

    docs: list[PKMDocument] = []
    if norm_scope in {"all", "catalog"}:
        docs.extend(load_catalog_documents(cfg))
    if norm_scope in {"all", "intel"}:
        docs.extend(_load_local_batch_docs(cfg))
        docs.extend(_load_local_dossier_docs(cfg))
        docs.extend(_query_sqlite_item_docs(cfg, min_item_score=min_item_score))
    return docs


def _rel_md_link(from_dir: Path, target: Path, label: str) -> str:
    try:
        rel = os.path.relpath(target, start=from_dir).replace("\\", "/")
        return f"[{label}]({rel})"
    except ValueError:
        return f"[{label}](file:///{target.as_posix()})"


def _load_sqlite_stats(cfg: AppConfig) -> dict[str, Any]:
    db_path = cfg.state_db_path
    stats: dict[str, Any] = {
        "total_items": 0,
        "x_posts": 0,
        "x_replies": 0,
        "high8_items": 0,
        "threads": 0,
        "entities_count": 0,
        "author_rows": {},
        "entity_meta": {},
    }
    if not db_path.exists():
        return stats

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        stats["total_items"] = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        stats["x_posts"] = conn.execute(
            "SELECT COUNT(*) FROM items WHERE source_type = 'x_post'"
        ).fetchone()[0]
        stats["x_replies"] = conn.execute(
            "SELECT COUNT(*) FROM items WHERE source_type = 'x_reply'"
        ).fetchone()[0]
        stats["high8_items"] = conn.execute(
            "SELECT COUNT(*) FROM items WHERE COALESCE(score, 0.0) >= 8.0"
        ).fetchone()[0]
        stats["threads"] = conn.execute("SELECT COUNT(*) FROM crawled_threads").fetchone()[0]
        stats["entities_count"] = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]

        for r in conn.execute(
            """
            SELECT LOWER(author_handle) AS h,
                   COUNT(*) AS total,
                   SUM(CASE WHEN source_type = 'x_post' THEN 1 ELSE 0 END) AS posts,
                   SUM(CASE WHEN source_type = 'x_reply' THEN 1 ELSE 0 END) AS replies,
                   MAX(COALESCE(score, 0.0)) AS max_score,
                   SUM(CASE WHEN COALESCE(score, 0.0) >= 8.0 THEN 1 ELSE 0 END) AS high8
            FROM items
            WHERE author_handle != ''
            GROUP BY LOWER(author_handle)
            """
        ):
            stats["author_rows"][str(r["h"])] = dict(r)

        for r in conn.execute(
            "SELECT handle, display_name, domains_json, max_score, last_crawled_at FROM entities"
        ):
            stats["entity_meta"][str(r["handle"]).lower()] = dict(r)
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    return stats


def build_local_overview_markdown(
    cfg: AppConfig,
    *,
    output_path: Path | None = None,
) -> tuple[Path, dict[str, int]]:
    """Generate a single Obsidian-ready Markdown overview of the entire cloud + local grh hub."""
    out_path = (output_path or (cfg.data_dir_path / "GRH_CLOUD_OVERVIEW.md")).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    catalog_docs = load_catalog_documents(cfg)
    batches = scan_local_batches(cfg)
    sql = _load_sqlite_stats(cfg)

    watchlist_by_handle: dict[str, tuple[str, str]] = {}
    if cfg.watchlist_file_path.exists():
        try:
            wl = load_watchlist(cfg.watchlist_file_path)
            for a in wl.authors:
                watchlist_by_handle[a.handle.lower()] = (a.category, a.note)
        except Exception:
            pass

    entities_dir = cfg.entities_dir_path
    dossier_files = sorted(entities_dir.glob("*.md")) if entities_dir.exists() else []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cloud_uri = f"{cfg.gdrive.remote}:{cfg.gdrive.cloud_root}"

    # Domain breakdown of cloud catalog
    domain_counts: Counter[str] = Counter()
    subfolder_counts: Counter[str] = Counter()
    for doc in catalog_docs:
        parts = doc.rel_path.strip("/").split("/")
        top = parts[0] if parts else "_root"
        sub = "/".join(parts[:2]) if len(parts) >= 2 else top
        domain_counts[top] += 1
        subfolder_counts[sub] += 1

    lines: list[str] = [
        "---",
        f'title: "GRH Cloud & Local Intel Overview ({cfg.gdrive.cloud_root})"',
        f"generated_at: {now_iso}",
        f"cloud_root: {cloud_uri}",
        "tags: [grh, cloud-overview, index]",
        "---",
        "",
        f"# GRH Local & Cloud Overview (`{cloud_uri}`)",
        "",
        "> Auto-generated local dashboard bridging Google Drive native GDocs and local Markdown staging/entities. Open `data/` in Obsidian or any Markdown viewer to browse offline with clickable links.",
        "",
        "## 1. Hub Summary",
        "",
        "| Metric | Count | Backing Store |",
        "|---|---:|---|",
        f"| Synced Cloud Catalog Docs (`01_Research`–`07_Archive`) | {len(catalog_docs)} | `data/state/cloud_catalog_index.json` |",
        f"| Collected Intel Batches (`{cfg.gdrive.batches_dir}/`) | {len(batches)} | `data/staging/*` + GDrive GDocs |",
        f"| Entity Dossiers (`{cfg.gdrive.dossiers_dir}/`) | {len(dossier_files)} | `data/entities/*.md` + GDrive `.docx` |",
        f"| SQLite Indexed Items (Posts / Replies) | {sql['total_items']} ({sql['x_posts']} / {sql['x_replies']}) | `data/state/crawl_state.sqlite` |",
        f"| High-Signal Items (`score >= 8.0`) | {sql['high8_items']} | `data/state/crawl_state.sqlite` |",
        f"| Crawled Threads | {sql['threads']} | `data/state/crawl_state.sqlite` |",
        f"| Watchlist Authors | {len(watchlist_by_handle)} | `config/watchlist.yaml` |",
        "",
        f"## 2. Intel Batches (`{cfg.gdrive.batches_dir}/`)",
        "",
        "| Batch ID | Date | Items | Media | Bundles | Seeds / Topic | Local Links |",
        "|---|---|---:|---:|---:|---|---|",
    ]

    for b in batches:
        dt = (b.created_at or "")[:10] or "-"
        seeds_raw = "; ".join(b.seeds[:2]) if b.seeds else b.slug
        seeds_clean = re.sub(r"[\r\n]+", " ", seeds_raw).strip()
        if len(seeds_clean) > 64:
            seeds_clean = seeds_clean[:61] + "..."
        seeds_disp = seeds_clean.replace("|", "\\|")
        link_parts: list[str] = []
        if b.manifest_path:
            link_parts.append(_rel_md_link(out_path.parent, b.manifest_path, "manifest"))
        if b.batch_dir and b.bundle_files:
            link_parts.append(_rel_md_link(out_path.parent, b.batch_dir / b.bundle_files[0], "bundle"))
        links_str = " · ".join(link_parts) if link_parts else "-"
        lines.append(
            f"| `{b.batch_id}` | {dt} | {b.items_count} | {b.media_count} | {len(b.bundle_files)} | {seeds_disp} | {links_str} |"
        )

    lines.extend(
        [
            "",
            f"## 3. Entity Dossiers (`{cfg.gdrive.dossiers_dir}/`)",
            "",
            "| Handle | Display Name | Watchlist Category | Items (P/R) | Max Score | `>=8.0` | Local `.md` |",
            "|---|---|---|---:|---:|---:|---|",
        ]
    )

    dossier_rows: list[tuple[int, int, str, str]] = []
    for md_path in dossier_files:
        fm, _ = parse_frontmatter(_read_text_resilient(md_path))
        handle = _extract_dossier_handle(md_path, fm)
        h_low = handle.lower()
        ent_meta = sql["entity_meta"].get(h_low, {})
        a_stat = sql["author_rows"].get(h_low, {})
        disp_clean = re.sub(
            r"[\r\n]+", " ", str(ent_meta.get("display_name") or fm.get("display_name") or "-")
        ).strip() or "-"
        disp = disp_clean[:36].replace("|", "\\|")
        wl_cat = watchlist_by_handle.get(h_low, ("-", ""))[0]
        total = int(a_stat.get("total") or 0)
        posts = int(a_stat.get("posts") or 0)
        replies = int(a_stat.get("replies") or 0)
        max_sc = float(a_stat.get("max_score") or ent_meta.get("max_score") or 0.0)
        high8 = int(a_stat.get("high8") or 0)
        md_link = _rel_md_link(out_path.parent, md_path, md_path.name)
        row_md = (
            f"| `@{handle}` | {disp} | `{wl_cat}` | {total} ({posts}/{replies}) | {max_sc:.1f} | {high8} | {md_link} |"
        )
        dossier_rows.append((high8, total, h_low, row_md))

    dossier_rows.sort(key=lambda r: (-r[0], -r[1], r[2]))
    for _, _, _, row_md in dossier_rows:
        lines.append(row_md)

    lines.extend(
        [
            "",
            "## 4. Cloud Catalog Domains (`cloud_catalog_index.json`)",
            "",
            "| Domain | Docs | Top Subfolders |",
            "|---|---:|---|",
        ]
    )
    for dom, cnt in sorted(domain_counts.items()):
        subs = [
            f"`{k.split('/', 1)[1]}` ({v})"
            for k, v in subfolder_counts.most_common()
            if k.startswith(f"{dom}/")
        ][:5]
        lines.append(f"| `{dom}` | {cnt} | {', '.join(subs) if subs else '-'} |")

    lines.extend(
        [
            "",
            "## 5. Quick CLI Cheatsheet",
            "",
            "```powershell",
            '# Unified search across cloud catalog + local batches + dossiers + SQLite X items',
            'grh cloud search "<query>" --scope all',
            '# Search only newly grabbed X intel & dossiers',
            'grh cloud search "<query>" --scope intel',
            '# Refresh this local overview dashboard',
            'grh cloud overview',
            '# Browse live remote Google Drive tree or fetch a file on demand',
            'grh cloud tree 05_Intel_Batches --max-depth 1',
            'grh cloud fetch "<cloud_rel_path>"',
            '# Pull finished Gemini App reports from 08_Gemini_Workspace/ into local Inbox',
            'grh pull',
            "```",
            "",
        ]
    )

    out_path.write_text("\n".join(lines), encoding="utf-8")
    summary_counts = {
        "catalog_docs": len(catalog_docs),
        "batches": len(batches),
        "dossiers": len(dossier_files),
        "sqlite_items": int(sql["total_items"]),
        "high8_items": int(sql["high8_items"]),
        "watchlist_authors": len(watchlist_by_handle),
    }
    return out_path, summary_counts
