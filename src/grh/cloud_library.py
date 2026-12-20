"""Cloud-First 9-domain PKM curation, privacy/DLP audit, staging, and catalog builder."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel, Field

from grh.config import AppConfig
from grh.models import PKMDocument
from grh.pkm_bridge.guard import PKMBoundaryViolationError
from grh.pkm_bridge.indexer import (
    HEADING_RE,
    _clean_summary,
    _normalize_tags,
    _read_text_resilient,
    _stringify_frontmatter,
    parse_frontmatter,
)

DEFAULT_FORBIDDEN_SOURCE_ROOTS: tuple[str, ...] = (
    "00_Meta",
    "02_Daily",
    ".git",
    ".obsidian",
    ".trash",
)

DATA_EXTENSIONS: frozenset[str] = frozenset({".json", ".jsonl", ".csv", ".tsv", ".xml"})
TEXT_AUDIT_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".txt", ".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".py", ".toml", ".html"}
)

FORBIDDEN_SECRET_FILENAME_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "*rclone*.conf",
    "cookies.sqlite",
)

SECRET_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("sk_api_key", re.compile(r"\bsk-(?:proj|ant|live)-[A-Za-z0-9\-_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
)

ASSIGNMENT_SECRET_RE = re.compile(
    r"""(?i)\b(private_key|secret_key|mnemonic|refresh_token|client_secret)\b\s*[:=]\s*["']?([^\s"'`,;]{24,})["']?"""
)
PLACEHOLDER_SUBSTRINGS: tuple[str, ...] = (
    "<",
    ">",
    "your_",
    "xxx",
    "example",
    "dummy",
    "mock",
    "test",
    "...",
    "placeholder",
    "redacted",
    "****",
    "os.environ",
    "getenv",
    "config",
    ".json",
    ".pem",
    ".key",
    "(",
    ")",
    "${",
)


class TaxonomyRule(BaseModel):
    name: str
    source: str
    target: str
    files: list[str] | None = None
    exclude_globs: list[str] = Field(default_factory=list)


class CloudTaxonomy(BaseModel):
    cloud_domains: list[str] = Field(default_factory=list)
    managed_sync_domains: list[str] = Field(default_factory=list)
    forbidden_sources: list[str] = Field(default_factory=list)
    legacy_migrations: dict[str, str] = Field(default_factory=dict)
    legacy_remove_if_empty: list[str] = Field(default_factory=list)
    global_exclude_globs: list[str] = Field(default_factory=list)
    max_file_bytes: int = 20_000_000
    max_data_file_bytes: int = 5_000_000
    rules: list[TaxonomyRule] = Field(default_factory=list)


class StagedEntry(BaseModel):
    rule_name: str
    src_path: Path
    cloud_rel_path: str
    domain: str
    size_bytes: int
    mtime: float


class DLPFinding(BaseModel):
    cloud_rel_path: str
    rule: str
    line_no: int = 0


class StagePlan(BaseModel):
    entries: list[StagedEntry] = Field(default_factory=list)
    excluded_counts: dict[str, int] = Field(default_factory=dict)
    domain_stats: dict[str, dict[str, int]] = Field(default_factory=dict)
    total_files: int = 0
    total_md_files: int = 0
    total_bytes: int = 0


def load_cloud_taxonomy(path: Path) -> CloudTaxonomy:
    """Load declarative cloud taxonomy rules from YAML."""
    resolved = Path(path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Cloud taxonomy file not found: {resolved}")
    data = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    return CloudTaxonomy.model_validate(data)


def _segment_glob_to_regex(pat: str) -> str:
    return fnmatch.translate(pat).rstrip(r"\Z$").removeprefix(r"(?s:")


def _match_glob(rel_posix: str, pattern: str) -> bool:
    """Match a POSIX relative path against `.git/**`, `**/*private*`, `*.log`, or exact paths."""
    rel = rel_posix.strip("/")
    pat = pattern.strip("/")
    if not rel or not pat:
        return False

    if pat.endswith("/**"):
        prefix = pat[:-3].strip("/")
        if not prefix:
            return True
        if "*" in prefix or "?" in prefix or "[" in prefix:
            parts = rel.split("/")
            for i in range(1, len(parts) + 1):
                sub = "/".join(parts[:i])
                if fnmatch.fnmatchcase(sub, prefix):
                    return True
            return False
        return rel == prefix or rel.startswith(prefix + "/")

    if pat.startswith("**/"):
        inner = pat[3:]
        parts = rel.split("/")
        # Match either a single path segment (file or dir) or suffix subpath
        for idx in range(len(parts)):
            if fnmatch.fnmatchcase(parts[idx], inner):
                return True
            suffix = "/".join(parts[idx:])
            if fnmatch.fnmatchcase(suffix, inner):
                return True
        return False

    if "/" not in pat:
        return fnmatch.fnmatchcase(PurePosixPath(rel).name, pat) or fnmatch.fnmatchcase(rel, pat)

    return fnmatch.fnmatchcase(rel, pat)


def _matches_any_glob(rel_posix: str, patterns: list[str]) -> bool:
    return any(_match_glob(rel_posix, pat) for pat in patterns)


def _assert_not_forbidden_source(
    candidate: Path,
    pkm_root: Path,
    extra_forbidden: tuple[str, ...] | list[str] = (),
) -> Path:
    resolved_root = pkm_root.resolve()
    resolved = candidate.resolve()
    if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
        raise PKMBoundaryViolationError(
            f"Source path '{resolved}' escapes PKM root '{resolved_root}'."
        )
    all_forbidden = (*DEFAULT_FORBIDDEN_SOURCE_ROOTS, *extra_forbidden)
    for forbidden_rel in all_forbidden:
        clean_rel = forbidden_rel.strip().strip("/")
        if not clean_rel:
            continue
        forbidden_abs = (resolved_root / clean_rel).resolve()
        if resolved == forbidden_abs or resolved.is_relative_to(forbidden_abs):
            raise PKMBoundaryViolationError(
                f"Source path '{resolved}' enters forbidden directory '{clean_rel}'."
            )
    return resolved


def plan_cloud_stage(pkm_root: Path, taxonomy: CloudTaxonomy) -> StagePlan:
    """Plan deterministic read-only file mapping from local PKM into the 9 cloud domains."""
    root = Path(pkm_root).resolve()
    if not root.exists():
        raise FileNotFoundError(f"PKM root does not exist: {root}")

    entries: list[StagedEntry] = []
    seen_targets: dict[str, StagedEntry] = {}
    excluded_counts: Counter[str] = Counter()
    domain_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"files": 0, "md_files": 0, "bytes": 0}
    )

    extra_forbidden = tuple(taxonomy.forbidden_sources)
    for rule in taxonomy.rules:
        src_base = _assert_not_forbidden_source(root / rule.source, root, extra_forbidden)
        if not src_base.exists():
            excluded_counts["missing_source"] += 1
            continue

        target_prefix = rule.target.strip("/")
        domain = target_prefix.split("/")[0]

        if rule.files is not None:
            candidate_pairs: list[tuple[Path, str]] = []
            for rel_file in rule.files:
                clean_rel = Path(rel_file).as_posix().lstrip("/")
                cand = _assert_not_forbidden_source(src_base / clean_rel, root, extra_forbidden)
                if not cand.is_file():
                    excluded_counts["missing_source"] += 1
                    continue
                candidate_pairs.append((cand, clean_rel))
        else:
            candidate_pairs = []
            for dirpath, dirnames, filenames in os.walk(src_base, followlinks=False):
                current_dir = Path(dirpath)
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    sub_abs = (current_dir / dname).resolve()
                    try:
                        _assert_not_forbidden_source(sub_abs, root, extra_forbidden)
                    except PKMBoundaryViolationError:
                        excluded_counts["forbidden_dir"] += 1
                        continue
                    rel_dir = sub_abs.relative_to(src_base).as_posix()
                    if _matches_any_glob(f"{rel_dir}/__probe__", taxonomy.global_exclude_globs):
                        excluded_counts["global_exclude"] += 1
                        continue
                    if _matches_any_glob(f"{rel_dir}/__probe__", rule.exclude_globs):
                        excluded_counts["rule_exclude"] += 1
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    fpath = current_dir / fname
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    _assert_not_forbidden_source(fpath, root, extra_forbidden)
                    rel_file = fpath.relative_to(src_base).as_posix()
                    candidate_pairs.append((fpath, rel_file))

        for src_file, rel_file in candidate_pairs:
            full_rel_from_pkm = src_file.relative_to(root).as_posix()
            if _matches_any_glob(rel_file, taxonomy.global_exclude_globs) or _matches_any_glob(
                full_rel_from_pkm, taxonomy.global_exclude_globs
            ):
                excluded_counts["global_exclude"] += 1
                continue
            if _matches_any_glob(rel_file, rule.exclude_globs):
                excluded_counts["rule_exclude"] += 1
                continue

            stat = src_file.stat()
            size_bytes = stat.st_size
            ext = src_file.suffix.lower()
            if size_bytes > taxonomy.max_file_bytes:
                excluded_counts["size_limit"] += 1
                continue
            if ext in DATA_EXTENSIONS and size_bytes > taxonomy.max_data_file_bytes:
                excluded_counts["size_limit"] += 1
                continue

            cloud_rel = f"{target_prefix}/{rel_file}" if target_prefix else rel_file
            if cloud_rel in seen_targets:
                prior = seen_targets[cloud_rel]
                raise ValueError(
                    f"Cloud target path collision at '{cloud_rel}' between rule '{prior.rule_name}' and '{rule.name}'."
                )

            entry = StagedEntry(
                rule_name=rule.name,
                src_path=src_file.resolve(),
                cloud_rel_path=cloud_rel,
                domain=domain,
                size_bytes=size_bytes,
                mtime=stat.st_mtime,
            )
            seen_targets[cloud_rel] = entry
            entries.append(entry)

            ds = domain_stats[domain]
            ds["files"] += 1
            ds["bytes"] += size_bytes
            if ext == ".md":
                ds["md_files"] += 1

    entries.sort(key=lambda e: e.cloud_rel_path)
    total_md = sum(1 for e in entries if e.src_path.suffix.lower() == ".md")
    total_bytes = sum(e.size_bytes for e in entries)

    return StagePlan(
        entries=entries,
        excluded_counts=dict(sorted(excluded_counts.items())),
        domain_stats={k: domain_stats[k] for k in sorted(domain_stats)},
        total_files=len(entries),
        total_md_files=total_md,
        total_bytes=total_bytes,
    )


def audit_staged_privacy(entries: list[StagedEntry]) -> list[DLPFinding]:
    """Scan staged filenames and text content for secrets/keys without echoing matched values."""
    findings: list[DLPFinding] = []

    for entry in entries:
        fname_lower = entry.src_path.name.lower()
        for pat in FORBIDDEN_SECRET_FILENAME_GLOBS:
            if fnmatch.fnmatchcase(fname_lower, pat):
                findings.append(
                    DLPFinding(
                        cloud_rel_path=entry.cloud_rel_path,
                        rule=f"forbidden_filename:{pat}",
                        line_no=0,
                    )
                )
                break

        if entry.src_path.suffix.lower() not in TEXT_AUDIT_EXTENSIONS:
            continue

        text = _read_text_resilient(entry.src_path)
        for line_no, line in enumerate(text.splitlines(), start=1):
            for rule_name, regex in SECRET_REGEXES:
                if regex.search(line):
                    findings.append(
                        DLPFinding(
                            cloud_rel_path=entry.cloud_rel_path,
                            rule=rule_name,
                            line_no=line_no,
                        )
                    )
            for match in ASSIGNMENT_SECRET_RE.finditer(line):
                val = match.group(2).strip()
                val_low = val.lower()
                if any(ph in val_low for ph in PLACEHOLDER_SUBSTRINGS):
                    continue
                if len(set(val)) <= 3:
                    continue
                findings.append(
                    DLPFinding(
                        cloud_rel_path=entry.cloud_rel_path,
                        rule=f"secret_assignment:{match.group(1).lower()}",
                        line_no=line_no,
                    )
                )

    return findings


def _validate_safe_stage_dir(stage_dir: Path, pkm_root: Path, repo_root: Path) -> Path:
    resolved_stage = stage_dir.resolve()
    resolved_pkm = pkm_root.resolve()
    resolved_repo = repo_root.resolve()
    if resolved_stage in {resolved_pkm, resolved_repo} or resolved_stage.parent == resolved_stage:
        raise ValueError(f"Refusing unsafe stage_dir: {resolved_stage}")
    if resolved_stage.is_relative_to(resolved_pkm) or resolved_pkm.is_relative_to(resolved_stage):
        raise ValueError(f"stage_dir '{resolved_stage}' overlaps PKM root '{resolved_pkm}'")
    if resolved_stage == resolved_repo:
        raise ValueError(f"stage_dir cannot equal repo_root '{resolved_repo}'")
    return resolved_stage


def _build_master_catalog_markdown(
    docs: list[PKMDocument],
    plan: StagePlan,
    taxonomy: CloudTaxonomy,
    cloud_root_uri: str,
) -> str:
    cat_counts: Counter[str] = Counter(doc.category for doc in docs)
    lines: list[str] = [
        "# Research Cloud Master Catalog",
        "",
        f"- **Cloud Root**: `{cloud_root_uri}/`",
        f"- **Total Markdown Notes**: `{len(docs)}`",
        f"- **Total Synced Files (incl. charts/data)**: `{plan.total_files}` (`{plan.total_bytes / 1_048_576:.2f} MB`)",
        f"- **Categories**: `{len(cat_counts)}`",
        "",
        "## 分类统计（Category Summary）",
        "",
        "| 云端分类目录 | 笔记数量 |",
        "|---|---:|",
    ]
    for cat, cnt in sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| `{cat}` | {cnt} |")

    lines.extend(["", "## 全局笔记目录索引（Per-Category Index）", ""])
    current_cat: str | None = None
    for doc in docs:
        if doc.category != current_cat:
            current_cat = doc.category
            lines.append(f"### {current_cat}")
            lines.append("")
        tags_str = ", ".join(doc.tags[:8]) if doc.tags else "-"
        h_preview = " / ".join(h.lstrip("# ").strip() for h in doc.headings[:5]) or "-"
        yaml_keys = [
            f"{k}={v}"
            for k, v in doc.frontmatter.items()
            if k in {"type", "topic", "status", "priority", "ingested", "date_clipped"}
        ]
        yaml_str = "; ".join(yaml_keys) if yaml_keys else "-"
        lines.append(f"- **`{doc.rel_path}`** — {doc.title}")
        lines.append(f"  - Tags: `{tags_str}` | YAML: `{yaml_str}`")
        lines.append(f"  - Headings: {h_preview}")
        lines.append(f"  - Summary: {doc.summary}")

    return "\n".join(lines) + "\n"


def _build_taxonomy_map_markdown(plan: StagePlan, taxonomy: CloudTaxonomy, cloud_root_uri: str) -> str:
    cloud_root_name = cloud_root_uri.split(":", 1)[1] if ":" in cloud_root_uri else cloud_root_uri
    lines: list[str] = [
        "# Research Cloud Taxonomy Map",
        "",
        f"- **Cloud Root**: `{cloud_root_uri}/`",
        f"- **Canonical Domains (`{len(taxonomy.cloud_domains)}`)**: {', '.join(f'`{d}`' for d in taxonomy.cloud_domains)}",
        "",
        "## 1. 云端知识域统计（Managed Domains）",
        "",
        "| Cloud Domain | Files | Markdown | Size (MB) |",
        "|---|---:|---:|---:|",
    ]
    for dom in taxonomy.cloud_domains:
        stats = plan.domain_stats.get(dom)
        if stats:
            lines.append(
                f"| `{dom}/` | {stats['files']} | {stats['md_files']} | {stats['bytes'] / 1_048_576:.2f} |"
            )
        else:
            lines.append(f"| `{dom}/` | (stateful/index) | - | - |")

    lines.extend(
        [
            "",
            "## 2. 策展映射表（Local Source -> Cloud Target）",
            "",
            f"| Rule | Local Source (`PKM_ROOT`) | Cloud Target (`{cloud_root_name}/`) |",
            "|---|---|---|",
        ]
    )
    for r in taxonomy.rules:
        src_desc = f"{r.source} ({len(r.files)} explicit files)" if r.files else r.source
        lines.append(f"| `{r.name}` | `{src_desc}` | `{r.target}/` |")

    lines.extend(
        [
            "",
            "## 3. 旧目录服务端迁移对照（Legacy Migration）",
            "",
            "| Old Folder | Canonical Domain |",
            "|---|---|",
        ]
    )
    for old_name, new_name in taxonomy.legacy_migrations.items():
        lines.append(f"| `{old_name}/` | `{new_name}/` |")

    lines.extend(
        [
            "",
            "## 4. 按需检索与拉取 CLI（On-Demand Access）",
            "",
            "```powershell",
            "# 全量重构/增量同步云端知识库",
            "uv run grh cloud sync",
            "",
            "# 浏览云端目录树",
            "uv run grh cloud tree 01_Research --max-depth 2",
            "",
            "# 双语 BM25 + 同义词检索云端目录缓存",
            'uv run grh cloud search "hybrid search"',
            "",
            "# 按需拉取任意文件或目录至本地 data/cloud_cache/",
            'uv run grh cloud fetch "01_Research/core/..."',
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def materialize_stage_and_catalog(
    plan: StagePlan,
    stage_dir: Path,
    cfg: AppConfig,
    taxonomy: CloudTaxonomy,
) -> dict[str, Any]:
    """Copy staged files to `stage_dir`, build cloud catalog index + markdown docs + manifest."""
    safe_stage = _validate_safe_stage_dir(stage_dir, cfg.pkm_root_path, cfg.repo_root)
    if safe_stage.exists():
        shutil.rmtree(safe_stage)
    safe_stage.mkdir(parents=True, exist_ok=True)

    docs: list[PKMDocument] = []
    manifest_domains: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"file_count": 0, "total_bytes": 0, "files": []}
    )

    for entry in plan.entries:
        dst_file = safe_stage / entry.cloud_rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry.src_path, dst_file)

        md_info = manifest_domains[entry.domain]
        md_info["file_count"] += 1
        md_info["total_bytes"] += entry.size_bytes
        md_info["files"].append({"path": entry.cloud_rel_path, "size_bytes": entry.size_bytes})

        if entry.src_path.suffix.lower() == ".md":
            text = _read_text_resilient(entry.src_path)
            frontmatter, body = parse_frontmatter(text)
            headings = [
                f"{m.group(1)} {m.group(2).strip()}"
                for m in HEADING_RE.finditer(body)
            ][:20]
            title = str(frontmatter.get("title", "")).strip()
            if not title:
                for h in headings:
                    if h.startswith("# "):
                        title = h[2:].strip()
                        break
            if not title:
                title = entry.src_path.stem

            parts = entry.cloud_rel_path.split("/")
            category = "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
            docs.append(
                PKMDocument(
                    rel_path=entry.cloud_rel_path,
                    category=category,
                    title=title,
                    frontmatter=_stringify_frontmatter(frontmatter),
                    tags=_normalize_tags(frontmatter),
                    headings=headings,
                    summary=_clean_summary(body, limit=cfg.pkm.summary_chars),
                    mtime=entry.mtime,
                    size_bytes=entry.size_bytes,
                )
            )

    docs.sort(key=lambda d: d.rel_path)
    cloud_root_uri = f"{cfg.gdrive.remote}:{cfg.gdrive.cloud_root}"

    # 1. Cloud catalog JSON cache
    cloud_index_path = cfg.state_db_path.parent / "cloud_catalog_index.json"
    cloud_index_path.parent.mkdir(parents=True, exist_ok=True)
    cloud_index_path.write_text(
        json.dumps([d.model_dump() for d in docs], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2. Master catalog Markdown + Taxonomy Map + Verification Manifest
    cfg.catalog_dir_path.mkdir(parents=True, exist_ok=True)
    master_catalog_path = cfg.catalog_dir_path / "master_catalog.md"
    master_catalog_path.write_text(
        _build_master_catalog_markdown(docs, plan, taxonomy, cloud_root_uri),
        encoding="utf-8",
    )

    taxonomy_map_path = cfg.catalog_dir_path / "taxonomy_map.md"
    taxonomy_map_path.write_text(
        _build_taxonomy_map_markdown(plan, taxonomy, cloud_root_uri),
        encoding="utf-8",
    )

    manifest_path = cfg.catalog_dir_path / "cloud_stage_manifest.json"
    manifest_payload = {
        "cloud_root": cloud_root_uri,
        "total_files": plan.total_files,
        "total_md_files": plan.total_md_files,
        "total_bytes": plan.total_bytes,
        "excluded_counts": plan.excluded_counts,
        "domains": {k: manifest_domains[k] for k in sorted(manifest_domains)},
    }
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "stage_dir": safe_stage,
        "docs": docs,
        "cloud_index_path": cloud_index_path,
        "master_catalog_path": master_catalog_path,
        "taxonomy_map_path": taxonomy_map_path,
        "manifest_path": manifest_path,
    }
