"""Tests for PKM read-only guardrails, Inbox non-overwriting write, YAML indexing, and bilingual matching."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from grh.config import AppConfig, BundlerConfig, PathsConfig, PKMConfig
from grh.pkm_bridge.guard import (
    PKMBoundaryViolationError,
    assert_allowed_pkm_write_path,
    assert_read_only_pkm_path,
    safe_inbox_write,
)
from grh.pkm_bridge.indexer import PKMIndexer
from grh.pkm_bridge.matcher import PKMMatcher


def _setup_mock_pkm(tmp_path: Path) -> Path:
    pkm = tmp_path / "pkm"
    for d in ("00_Meta", "01_Inbox", "02_Daily", "05_Resources/research", "05_Resources/notes", ".git"):
        (pkm / d).mkdir(parents=True, exist_ok=True)
    return pkm


def test_pkm_guard_blocks_read_only_writes_and_traversal(tmp_path: Path) -> None:
    pkm = _setup_mock_pkm(tmp_path)

    for forbidden in (
        pkm / "05_Resources" / "note.md",
        pkm / "00_Meta" / "config.md",
        pkm / "02_Daily" / "2026-12-20.md",
        pkm / ".git" / "HEAD",
        pkm / "01_Inbox" / ".." / "05_Resources" / "escape.md",
        pkm / "01_Inbox",
        tmp_path / "outside.md",
    ):
        with pytest.raises(PKMBoundaryViolationError):
            assert_allowed_pkm_write_path(forbidden, pkm)

    with pytest.raises(PKMBoundaryViolationError):
        assert_read_only_pkm_path(pkm / "00_Meta" / "secret.md", pkm)

    allowed = assert_allowed_pkm_write_path(pkm / "01_Inbox" / "report.md", pkm)
    assert allowed.parent == (pkm / "01_Inbox").resolve()


def test_safe_inbox_write_never_overwrites_on_collision(tmp_path: Path) -> None:
    pkm = _setup_mock_pkm(tmp_path)
    ts = datetime(2026, 12, 20, 10, 30, 45)

    p1 = safe_inbox_write(pkm, "Synthesis_Report.md", "v1 content", now=ts)
    p2 = safe_inbox_write(pkm, "Synthesis_Report.md", "v2 content", now=ts)
    p3 = safe_inbox_write(pkm, "Synthesis_Report.md", "v3 content", now=ts)

    assert p1.name == "Synthesis_Report.md"
    assert p2.name == "Synthesis_Report_20261220_103045.md"
    assert p3.name == "Synthesis_Report_20261220_103045_2.md"
    assert p1.read_text(encoding="utf-8") == "v1 content"
    assert p2.read_text(encoding="utf-8") == "v2 content"
    assert p3.read_text(encoding="utf-8") == "v3 content"


def test_indexer_parses_obsidian_hashtags_read_only_and_bilingual_match(tmp_path: Path) -> None:
    pkm = _setup_mock_pkm(tmp_path)
    repo_root = Path(__file__).resolve().parents[1]

    # Verify default general glossary and bundled quant preset glossary
    default_glossary = yaml.safe_load(
        (repo_root / "config" / "synonym_glossary.example.yaml").read_text(encoding="utf-8")
    )
    assert len(default_glossary["groups"]) >= 15
    preset_glossary = yaml.safe_load(
        (repo_root / "presets" / "quant_infra" / "synonym_glossary.yaml").read_text(encoding="utf-8")
    )
    assert len(preset_glossary["groups"]) >= 30

    note1 = pkm / "05_Resources" / "research" / "混合检索与重排评测.md"
    note1_content = """---
type: synthesis
topic: rag_retrieval
relevance: high
tags: [#resource, #检索增强生成, #混合检索, #消融实验]
---

# 混合检索与语义重排基准实证

当采用倒排索引配合重排模型时，长文档召回率与精确率在消融实验中显著提升。
"""
    note1.write_text(note1_content, encoding="utf-8")

    note2 = pkm / "05_Resources" / "notes" / "casual_notes.md"
    note2.write_text("# 周末随笔\n\n周末去公园散步记录。\n", encoding="utf-8")

    before_hash = hashlib.sha256(note1.read_bytes()).hexdigest()
    before_mtime = note1.stat().st_mtime

    cfg = AppConfig(
        repo_root=repo_root,
        paths=PathsConfig(
            data_dir=str(tmp_path / "data"),
            state_db=str(tmp_path / "data" / "state.sqlite"),
            staging_dir=str(tmp_path / "data" / "staging"),
            entities_dir=str(tmp_path / "data" / "entities"),
            glossary_path=str(repo_root / "config" / "synonym_glossary.example.yaml"),
        ),
        pkm=PKMConfig(root=str(pkm)),
        bundler=BundlerConfig(catalog_dir=str(tmp_path / "data" / "staging" / "catalog")),
    )
    indexer = PKMIndexer(cfg)
    docs, counts = indexer.scan(write_outputs=True)

    # Zero modification to PKM source
    assert hashlib.sha256(note1.read_bytes()).hexdigest() == before_hash
    assert note1.stat().st_mtime == before_mtime
    assert len(docs) == 2
    assert counts["research"] == 1

    # Obsidian hashtags parsed cleanly
    doc1 = next(d for d in docs if "混合检索" in d.rel_path)
    assert "混合检索" in doc1.tags
    assert "消融实验" in doc1.tags

    # English query retrieves Chinese note via synonym glossary
    matcher = PKMMatcher(cfg, docs)
    matches = matcher.match_query(
        "hybrid search reranker ablation recall precision",
        top_k=5,
        baseline_rel_path="notes/casual_notes.md",
    )
    assert matches[0].is_baseline is True
    assert "周末去公园散步记录" in (matches[0].inline_full_text or "")
    assert any("混合检索与重排评测.md" in m.document.rel_path for m in matches)
