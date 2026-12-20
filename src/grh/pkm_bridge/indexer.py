"""Strictly read-only scanner & catalog builder for `${PKM_ROOT}/05_Resources`."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from grh.config import AppConfig
from grh.models import PKMDocument
from grh.pkm_bridge.guard import assert_read_only_pkm_path

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*$", re.MULTILINE)
FLOW_HASHTAG_RE = re.compile(r"(?<=[\[,])\s*(#[^\s,\]]+)")
BULLET_HASHTAG_RE = re.compile(r"^(\s*-\s+)(#[^\s#]+)\s*$", re.MULTILINE)
IMG_MD_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
WIKILINK_EMBED_RE = re.compile(r"!\[\[[^\]]*\]\]")
WHITESPACE_RE = re.compile(r"\s+")

SKIP_DIRS = {".git", ".obsidian", ".trash", "__pycache__"}


def _read_text_resilient(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _fallback_parse_yaml_lines(raw_yaml: str) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw_line in raw_yaml.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if current_list_key and re.match(r"^\s*-\s+", line):
            val = re.sub(r"^\s*-\s+", "", line).strip().strip("\"'")
            if isinstance(parsed.get(current_list_key), list):
                parsed[current_list_key].append(val)
            continue
        current_list_key = None
        if ":" in line:
            key, _, val = line.partition(":")
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if not val:
                parsed[key] = []
                current_list_key = key
            elif val.startswith("[") and val.endswith("]"):
                inner = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
                parsed[key] = inner
            else:
                parsed[key] = val.strip("\"'")
    return parsed


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter cleanly, handling Obsidian unquoted `#tag` lists."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    raw_yaml = match.group(1)
    body = text[match.end() :]

    sanitized_yaml = FLOW_HASHTAG_RE.sub(lambda m: f' "{m.group(1)}"', raw_yaml)
    sanitized_yaml = BULLET_HASHTAG_RE.sub(r'\1"\2"', sanitized_yaml)

    frontmatter: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(sanitized_yaml)
        if isinstance(loaded, dict):
            frontmatter = loaded
    except yaml.YAMLError:
        frontmatter = _fallback_parse_yaml_lines(sanitized_yaml)

    return frontmatter, body


def _normalize_tags(frontmatter: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    for key in ("tags", "triggers"):
        val = frontmatter.get(key)
        if isinstance(val, list):
            for item in val:
                s = str(item).strip().lstrip("#")
                if s and s not in tags:
                    tags.append(s)
        elif isinstance(val, str):
            for part in re.split(r"[,\s]+", val):
                s = part.strip().lstrip("#")
                if s and s not in tags:
                    tags.append(s)
    if topic := frontmatter.get("topic"):
        t = str(topic).strip().lstrip("#")
        if t and t not in tags:
            tags.append(t)
    return tags


def _clean_summary(body: str, limit: int = 500) -> str:
    no_imgs = WIKILINK_EMBED_RE.sub(" ", IMG_MD_RE.sub(" ", body))
    lines = [
        ln.strip()
        for ln in no_imgs.splitlines()
        if ln.strip() and not ln.strip().startswith("---")
    ]
    joined = WHITESPACE_RE.sub(" ", " ".join(lines)).strip()
    if len(joined) <= limit:
        return joined
    return joined[:limit].rstrip() + "..."


class PKMIndexer:
    """Read-only scanner for `${PKM_ROOT}/05_Resources`."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.pkm_root = cfg.pkm_root_path
        self.resources_subdir = cfg.pkm.resources_subdir
        self.resources_dir = assert_read_only_pkm_path(
            self.pkm_root / self.resources_subdir,
            self.pkm_root,
            allowed_subdirs=(self.resources_subdir,),
        )

    def scan(self, write_outputs: bool = True) -> tuple[list[PKMDocument], dict[str, int]]:
        if not self.resources_dir.exists():
            raise FileNotFoundError(f"PKM resources directory not found: {self.resources_dir}")

        docs: list[PKMDocument] = []
        category_counts: Counter[str] = Counter()

        for dirpath, dirnames, filenames in os.walk(self.resources_dir, followlinks=False):
            # Prune hidden/tooling directories in-place
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fname in sorted(filenames):
                if not fname.lower().endswith(".md"):
                    continue
                full_path = Path(dirpath) / fname
                verified = assert_read_only_pkm_path(
                    full_path,
                    self.pkm_root,
                    allowed_subdirs=(self.resources_subdir,),
                )
                rel_path = verified.relative_to(self.resources_dir).as_posix()
                parts = rel_path.split("/")
                category = parts[0] if len(parts) > 1 else "_root"

                text = _read_text_resilient(verified)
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
                    title = verified.stem

                stat = verified.stat()
                doc = PKMDocument(
                    rel_path=rel_path,
                    category=category,
                    title=title,
                    frontmatter=_stringify_frontmatter(frontmatter),
                    tags=_normalize_tags(frontmatter),
                    headings=headings,
                    summary=_clean_summary(body, limit=self.cfg.pkm.summary_chars),
                    mtime=stat.st_mtime,
                    size_bytes=stat.st_size,
                )
                docs.append(doc)
                category_counts[category] += 1

        docs.sort(key=lambda d: d.rel_path)
        counts_dict = dict(sorted(category_counts.items(), key=lambda kv: (-kv[1], kv[0])))

        if write_outputs:
            self._write_index_cache(docs)
            self._write_master_catalog(docs, counts_dict)

        return docs, counts_dict

    @property
    def index_cache_path(self) -> Path:
        return self.cfg.state_db_path.parent / "pkm_index.json"

    @property
    def cloud_index_cache_path(self) -> Path:
        return self.cfg.state_db_path.parent / "cloud_catalog_index.json"

    @property
    def catalog_path(self) -> Path:
        return self.cfg.catalog_dir_path / self.cfg.pkm.catalog_filename

    def load_cached_or_scan(self) -> list[PKMDocument]:
        for cache_path in (self.cloud_index_cache_path, self.index_cache_path):
            if cache_path.exists():
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, list) and raw:
                    return [PKMDocument.model_validate(item) for item in raw]
        docs, _ = self.scan(write_outputs=True)
        return docs

    def _write_index_cache(self, docs: list[PKMDocument]) -> Path:
        self.index_cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [doc.model_dump() for doc in docs]
        self.index_cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return self.index_cache_path

    def _write_master_catalog(
        self, docs: list[PKMDocument], counts: dict[str, int]
    ) -> Path:
        self.catalog_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = [
            f"# PKM Master Catalog (`{self.resources_subdir}`)",
            "",
            f"- **PKM Root (Read-Only Source)**: `{self.pkm_root.as_posix()}/{self.resources_subdir}`",
            f"- **Total Markdown Notes**: `{len(docs)}`",
            f"- **Categories**: `{len(counts)}`",
            "",
            "## 分类统计（Category Summary）",
            "",
            "| 分类目录 | 笔记数量 |",
            "|---|---:|",
        ]
        for cat, cnt in counts.items():
            lines.append(f"| `{cat}` | {cnt} |")

        lines.extend(["", "## 全局笔记目录索引（Per-Category Index）", ""])
        current_cat = None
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

        self.catalog_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self.catalog_path


def _stringify_frontmatter(fm: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in fm.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[str(k)] = v
        elif isinstance(v, list):
            out[str(k)] = [str(x) for x in v]
        else:
            out[str(k)] = str(v)
    return out
