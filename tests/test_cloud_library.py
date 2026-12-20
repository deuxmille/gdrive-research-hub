"""Tests for Cloud-First 9-domain curation, DLP audit, legacy Drive migration, and cloud catalog search."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from grh.cloud_library import (
    audit_staged_privacy,
    load_cloud_taxonomy,
    materialize_stage_and_catalog,
    plan_cloud_stage,
)
from grh.config import (
    AppConfig,
    BundlerConfig,
    GDriveConfig,
    PKMConfig,
    PathsConfig,
)
from grh.pkm_bridge.guard import PKMBoundaryViolationError
from grh.pkm_bridge.indexer import PKMIndexer
from grh.pkm_bridge.matcher import PKMMatcher
from grh.publisher.gdrive import GDrivePublisher, RcloneResult


def _cfg(tmp_path: Path, pkm_root: Path) -> AppConfig:
    repo_root = Path(__file__).resolve().parents[1]
    return AppConfig(
        repo_root=repo_root,
        paths=PathsConfig(
            data_dir=str(tmp_path / "data"),
            state_db=str(tmp_path / "data" / "state.sqlite"),
            staging_dir=str(tmp_path / "data" / "staging"),
            entities_dir=str(tmp_path / "data" / "entities"),
            glossary_path=str(repo_root / "config" / "synonym_glossary.example.yaml"),
            taxonomy_path=str(repo_root / "config" / "cloud_taxonomy.example.yaml"),
            cloud_cache_dir=str(tmp_path / "data" / "cloud_cache"),
        ),
        pkm=PKMConfig(root=str(pkm_root)),
        bundler=BundlerConfig(
            max_bundle_bytes=250_000,
            catalog_dir=str(tmp_path / "data" / "staging" / "catalog"),
        ),
        gdrive=GDriveConfig(
            rclone_binary="rclone",
            stage_dir=str(tmp_path / "stage_out"),
        ),
    )


def _write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_plan_cloud_stage_maps_domains_and_enforces_exclusions(tmp_path: Path) -> None:
    pkm = tmp_path / "mock_pkm"
    repo_root = Path(__file__).resolve().parents[1]
    taxonomy = load_cloud_taxonomy(repo_root / "config" / "cloud_taxonomy.example.yaml")

    # Included synthetic research & engineering sources
    _write_text(pkm / "05_Resources/research/2026-12-06_rag_eval.md", "# RAG Eval\n\nHybrid search study.")
    _write_text(pkm / "05_Resources/research/private/personal.md", "private note")
    _write_text(pkm / "05_Resources/research/drafts/wip.md", "wip draft")
    _write_text(pkm / "05_Resources/engineering/storage_spec.md", "# Storage Spec\n\nWAL notes.")
    _write_text(pkm / "05_Resources/case_studies/case_alpha.md", "# Case Alpha\n\nBenchmark teardown.")
    _write_text(pkm / "05_Resources/clippings/paper_note.md", "# Paper Note\n\nSummary.")
    _write_text(pkm / "05_Resources/archive/old_report.md", "# Old Report\n\nArchived.")

    # Strictly excluded defaults & forbidden directories
    _write_text(pkm / "00_Meta/bio.md", "private")
    _write_text(pkm / "02_Daily/2026-12-20.md", "diary")
    _write_text(pkm / "05_Resources/private/secret_notes.md", "personal")
    _write_text(pkm / "05_Resources/journal/entry.md", "journal")
    # >5MB data snapshot should be excluded
    _write_text(pkm / "05_Resources/research/big_dump.json", "{}" * 2_600_000)

    plan = plan_cloud_stage(pkm, taxonomy)
    cloud_paths = {e.cloud_rel_path for e in plan.entries}

    expected_present = {
        "01_Research/core/2026-12-06_rag_eval.md",
        "02_Engineering/notes/storage_spec.md",
        "03_Case_Studies/case_alpha.md",
        "04_External_Library/paper_note.md",
        "07_Archive/old_report.md",
    }
    assert cloud_paths == expected_present
    assert plan.excluded_counts.get("size_limit", 0) == 1
    assert audit_staged_privacy(plan.entries) == []

    # Rule pointing directly at a declarative forbidden_sources path must raise
    bad_taxonomy = load_cloud_taxonomy(
        _write_text(
            tmp_path / "bad_tax.yaml",
            "cloud_domains: [01_Research]\n"
            "forbidden_sources: [05_Resources/private]\n"
            "rules:\n"
            "  - name: bad_rule\n"
            "    source: 05_Resources/private\n"
            "    target: 01_Research/leaked\n",
        )
    )
    with pytest.raises(PKMBoundaryViolationError):
        plan_cloud_stage(pkm, bad_taxonomy)


def test_audit_staged_privacy_catches_real_tokens_and_allows_sha256(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    taxonomy = load_cloud_taxonomy(repo_root / "config" / "cloud_taxonomy.example.yaml")
    pkm = tmp_path / "pkm"

    # Build synthetic secret patterns at runtime so static source stays clean
    fake_pem = "-----BEGIN " + "RSA PRIVATE" + " KEY-----\nMIIEowIBAAKCAQE...\n"
    fake_gh = "ghp" + "_" + "a" * 32
    fake_google = "AIza" + "Sy" + "B" * 33

    clean_md = _write_text(
        pkm / "05_Resources/research/clean.md",
        "# Clean Research\n\nconfig_digest: `bb2cf07298f1a8d0b4f8c1d7e2b9a1234567890abcdef1234567890abcdef12`\nprivate_key = os.environ.get('MY_KEY')\n",
    )
    pem_md = _write_text(pkm / "05_Resources/research/leak_pem.md", fake_pem)
    tok_md = _write_text(
        pkm / "05_Resources/research/leak_tokens.md",
        f"{fake_gh}\n{fake_google}\n",
    )

    plan = plan_cloud_stage(pkm, taxonomy)
    findings = audit_staged_privacy(plan.entries)
    rules = {(Path(f.cloud_rel_path).name, f.rule) for f in findings}
    assert ("clean.md", "pem_private_key") not in rules
    assert all(Path(f.cloud_rel_path).name != "clean.md" for f in findings)
    assert ("leak_pem.md", "pem_private_key") in rules
    assert ("leak_tokens.md", "github_token") in rules
    assert ("leak_tokens.md", "google_api_key") in rules
    assert clean_md.exists() and pem_md.exists() and tok_md.exists()


def test_migrate_legacy_cloud_layout_and_refuse_nonempty_mirror(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path, tmp_path / "pkm")
    monkeypatch.setattr("grh.publisher.gdrive.resolve_rclone_binary", lambda _c: Path("C:/mock/rclone.exe"))

    commands_seen: list[list[str]] = []

    def fake_runner(cmd: list[str], env=None) -> RcloneResult:
        commands_seen.append(cmd)
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "lsjson" and "--dirs-only" in cmd:
            return RcloneResult(
                0,
                json.dumps(
                    [
                        {"Name": "00_Catalog", "IsDir": True},
                        {"Name": "01_PKM_Mirror", "IsDir": True},
                        {"Name": "02_Topic_Batches", "IsDir": True},
                        {"Name": "03_Entity_Dossiers", "IsDir": True},
                        {"Name": "04_Gemini_Workspace", "IsDir": True},
                    ]
                ),
                "",
                cmd,
            )
        if sub == "lsjson" and cmd[-1].endswith("01_PKM_Mirror"):
            return RcloneResult(0, "[]", "", cmd)
        return RcloneResult(0, "", "", cmd)

    pub = GDrivePublisher(cfg, runner=fake_runner)
    res = pub.migrate_legacy_cloud_layout(dry_run=False)
    action_pairs = [(a["action"], a["src"], a["dst"]) for a in res["actions"]]
    assert ("moveto", "00_Catalog", "00_Index") in action_pairs
    assert ("moveto", "02_Topic_Batches", "05_Intel_Batches") in action_pairs
    assert ("moveto", "03_Entity_Dossiers", "06_Entity_Dossiers") in action_pairs
    assert ("moveto", "04_Gemini_Workspace", "08_Gemini_Workspace") in action_pairs
    assert ("rmdir_empty", "01_PKM_Mirror", "") in action_pairs
    assert ("dedupe_newest", "00_Index", "") in action_pairs

    dedupe_cmds = [c for c in commands_seen if len(c) > 1 and c[1] == "dedupe"]
    assert len(dedupe_cmds) == 1
    assert "--dedupe-mode" in dedupe_cmds[0] and "newest" in dedupe_cmds[0]

    # Non-empty 01_PKM_Mirror must raise and NEVER delete
    def nonempty_runner(cmd: list[str], env=None) -> RcloneResult:
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "lsjson" and "--dirs-only" in cmd:
            return RcloneResult(0, '[{"Name": "01_PKM_Mirror", "IsDir": true}]', "", cmd)
        if sub == "lsjson" and cmd[-1].endswith("01_PKM_Mirror"):
            return RcloneResult(0, '[{"Name": "keep.md", "IsDir": false}]', "", cmd)
        return RcloneResult(0, "", "", cmd)

    pub_fail = GDrivePublisher(cfg, runner=nonempty_runner)
    with pytest.raises(RuntimeError, match="not empty"):
        pub_fail.migrate_legacy_cloud_layout(dry_run=False)


def test_cloud_catalog_matcher_works_without_local_pkm(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    taxonomy = load_cloud_taxonomy(repo_root / "config" / "cloud_taxonomy.example.yaml")
    pkm = tmp_path / "ephemeral_pkm"
    _write_text(
        pkm / "05_Resources/research/hybrid_retrieval.md",
        "---\ntags: [#rag_retrieval, #ai_research]\nrelevance: high\n---\n\n# Hybrid Search & Reranking\n\nBM25 + vector search ablation results.",
    )
    cfg = _cfg(tmp_path, pkm)
    plan = plan_cloud_stage(pkm, taxonomy)
    mat = materialize_stage_and_catalog(plan, Path(cfg.gdrive.stage_dir), cfg, taxonomy)

    assert Path(mat["cloud_index_path"]).exists()
    assert "## 全局笔记目录索引" in Path(mat["master_catalog_path"]).read_text(encoding="utf-8")
    assert "01_Research" in Path(mat["taxonomy_map_path"]).read_text(encoding="utf-8")

    # Simulate local PKM retired completely (05_Resources does not exist)
    (pkm / "05_Resources/research/hybrid_retrieval.md").unlink()
    (pkm / "05_Resources/research").rmdir()
    (pkm / "05_Resources").rmdir()

    indexer = PKMIndexer(cfg)
    docs = indexer.load_cached_or_scan()
    assert len(docs) == 1
    assert docs[0].rel_path == "01_Research/core/hybrid_retrieval.md"

    matcher = PKMMatcher(cfg, docs)
    matches = matcher.match_query("hybrid search reranker", top_k=5)
    assert len(matches) == 1
    assert matches[0].gdrive_mirror_path == "gdrive:Research_Cloud/01_Research/core/hybrid_retrieval.md"


def test_fetch_cloud_path_and_count_remote_domain_files(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path, tmp_path / "pkm")
    monkeypatch.setattr("grh.publisher.gdrive.resolve_rclone_binary", lambda _c: Path("C:/mock/rclone.exe"))

    def fake_runner(cmd: list[str], env=None) -> RcloneResult:
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "lsjson" and "--files-only" in cmd:
            return RcloneResult(
                0,
                json.dumps(
                    [
                        {"Name": "a.md", "Size": 120, "IsDir": False},
                        {"Name": "b.png", "Size": 880, "IsDir": False},
                    ]
                ),
                "",
                cmd,
            )
        if sub == "lsjson":
            return RcloneResult(
                0,
                json.dumps([{"Name": "README.md", "Size": 42, "IsDir": False}]),
                "",
                cmd,
            )
        if sub == "copy":
            dst = Path(cmd[3])
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "README.md").write_text("# Cloud README\n", encoding="utf-8")
            return RcloneResult(0, "", "", cmd)
        return RcloneResult(0, "", "", cmd)

    pub = GDrivePublisher(cfg, runner=fake_runner)
    stats = pub.count_remote_domain_files("01_Research")
    assert stats == {"count": 2, "bytes": 1000}

    res = pub.fetch_cloud_path("01_Research/core/README.md")
    fetched = Path(res["local_path"])
    assert fetched.exists()
    assert fetched.read_text(encoding="utf-8") == "# Cloud README\n"
