"""Tests for unified cloud+local search and GRH_CLOUD_OVERVIEW.md generation."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from grh.cli import app
from grh.config import AppConfig, BundlerConfig, GDriveConfig, PKMConfig, PathsConfig
from grh.local_overview import build_local_overview_markdown, build_unified_search_docs
from grh.models import EntityProfile, IntelItem, PKMDocument, ScoreResult
from grh.pkm_bridge.matcher import PKMMatcher
from grh.state import StateStore


def _build_fixture_profile(tmp_path: Path) -> tuple[AppConfig, Path]:
    repo_root = Path(__file__).resolve().parents[1]
    data_dir = tmp_path / "profile" / "data"
    pkm_root = tmp_path / "pkm"
    (pkm_root / "05_Resources").mkdir(parents=True, exist_ok=True)

    cfg = AppConfig(
        repo_root=repo_root,
        paths=PathsConfig(
            data_dir=str(data_dir),
            state_db=str(data_dir / "state" / "crawl_state.sqlite"),
            staging_dir=str(data_dir / "staging"),
            entities_dir=str(data_dir / "entities"),
            glossary_path=str(repo_root / "config" / "synonym_glossary.example.yaml"),
            taxonomy_path=str(repo_root / "config" / "cloud_taxonomy.example.yaml"),
            watchlist_path=str(tmp_path / "profile" / "config" / "watchlist.yaml"),
            cloud_cache_dir=str(data_dir / "cloud_cache"),
        ),
        pkm=PKMConfig(root=str(pkm_root)),
        bundler=BundlerConfig(
            max_bundle_bytes=250_000,
            catalog_dir=str(data_dir / "staging" / "catalog"),
        ),
        gdrive=GDriveConfig(cloud_root="Demo_Cloud"),
    )

    # 1. Seed cloud_catalog_index.json
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    catalog_doc = PKMDocument(
        rel_path="01_Research/retrieval/hybrid_bm25_eval.md",
        category="01_Research",
        title="Hybrid BM25 Evaluation Notes",
        tags=["rag", "bm25"],
        headings=["# Hybrid BM25 Evaluation Notes"],
        summary="Dense and sparse hybrid retrieval benchmark with latency numbers.",
    )
    (state_dir / "cloud_catalog_index.json").write_text(
        json.dumps([catalog_doc.model_dump()], ensure_ascii=False),
        encoding="utf-8",
    )

    # 2. Seed SQLite state with an entity + high-score item + low-score item
    store = StateStore(cfg.state_db_path)
    store.upsert_entity(
        EntityProfile(
            entity_id="x:alice_sys",
            platform="x",
            handle="alice_sys",
            display_name="Alice Systems",
            domains=["systems"],
            max_score=9.4,
        )
    )
    store.upsert_item(
        IntelItem(
            item_id="x:9001",
            source_type="x_post",
            platform="x",
            url="https://x.com/alice_sys/status/9001",
            author_handle="alice_sys",
            author_name="Alice Systems",
            created_at="2026-12-20T10:00:00Z",
            raw_text="Lock-free ringbuffer benchmark dropped tail latency p99 from 420us to 18us under bursts.",
            score_result=ScoreResult(item_id="x:9001", score=9.4, domains=["systems"], reason="benchmark"),
        )
    )
    store.upsert_item(
        IntelItem(
            item_id="x:9002",
            source_type="x_post",
            platform="x",
            url="https://x.com/alice_sys/status/9002",
            author_handle="alice_sys",
            created_at="2026-12-20T11:00:00Z",
            raw_text="gm everyone nice coffee today",
            score_result=ScoreResult(item_id="x:9002", score=1.5, domains=[], reason="noise"),
        )
    )

    # 3. Seed entity dossier markdown
    entities_dir = data_dir / "entities"
    entities_dir.mkdir(parents=True, exist_ok=True)
    (entities_dir / "x_alice_sys.md").write_text(
        "# Entity Dossier: @alice_sys (Alice Systems)\n\nFocuses on lock-free ringbuffer and tail latency.",
        encoding="utf-8",
    )

    # 4. Seed one legacy manifest-only batch + one JSON-backed batch
    legacy_dir = data_dir / "staging" / "2026-12-19_legacy_batch"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "00_BATCH_BUNDLE.md").write_text("# Legacy Bundle\n", encoding="utf-8")
    (legacy_dir / "batch_manifest.md").write_text(
        "# Batch Manifest: `2026-12-19_legacy_batch`\n\n"
        "- **Slug**: `legacy_batch`\n"
        "- **Created At (UTC)**: `2026-12-19T12:00:00+00:00`\n\n"
        "| Metric | Value |\n|---|---|\n"
        "| `items` | 42 |\n"
        "| `entities` | 2 |\n"
        "| `media_total` | 7 |\n\n"
        "## Seeds\n\n- `https://x.com/alice_sys`\n",
        encoding="utf-8",
    )

    json_dir = data_dir / "staging" / "2026-12-20_modern_batch"
    json_dir.mkdir(parents=True, exist_ok=True)
    (json_dir / "00_BATCH_BUNDLE.md").write_text("# Modern Bundle\n", encoding="utf-8")
    (json_dir / "batch_manifest.md").write_text(
        "# Batch Manifest: `2026-12-20_modern_batch`\n\n- **Slug**: `modern_batch`\n",
        encoding="utf-8",
    )
    (json_dir / "raw_batch.json").write_text(
        json.dumps(
            {
                "slug": "modern_batch",
                "created_at": "2026-12-20T15:00:00+00:00",
                "seeds": ["https://x.com/alice_sys/status/9001"],
                "items": [{"item_id": "x:9001", "raw_text": "ringbuffer tail latency"}],
                "entities": [{"handle": "alice_sys"}],
            }
        ),
        encoding="utf-8",
    )

    # 5. Seed watchlist & config YAML for CLI test
    wl_path = Path(cfg.paths.watchlist_path)
    wl_path.parent.mkdir(parents=True, exist_ok=True)
    wl_path.write_text(
        "authors:\n  - handle: alice_sys\n    category: infra\n    priority: high\n",
        encoding="utf-8",
    )
    cfg_yaml = tmp_path / "profile" / "config" / "config.yaml"
    cfg_yaml.write_text(
        f"paths:\n"
        f"  data_dir: {data_dir.as_posix()}\n"
        f"  state_db: {(data_dir / 'state' / 'crawl_state.sqlite').as_posix()}\n"
        f"  staging_dir: {(data_dir / 'staging').as_posix()}\n"
        f"  entities_dir: {(data_dir / 'entities').as_posix()}\n"
        f"  glossary_path: {(repo_root / 'config' / 'synonym_glossary.example.yaml').as_posix()}\n"
        f"  taxonomy_path: {(repo_root / 'config' / 'cloud_taxonomy.example.yaml').as_posix()}\n"
        f"  watchlist_path: {wl_path.as_posix()}\n"
        f"  cloud_cache_dir: {(data_dir / 'cloud_cache').as_posix()}\n"
        f"pkm:\n  root: {pkm_root.as_posix()}\n"
        f"bundler:\n  catalog_dir: {(data_dir / 'staging' / 'catalog').as_posix()}\n"
        f"gdrive:\n  cloud_root: Demo_Cloud\n",
        encoding="utf-8",
    )
    return cfg, cfg_yaml


def test_unified_search_merges_catalog_and_intel_scopes(tmp_path: Path) -> None:
    cfg, _ = _build_fixture_profile(tmp_path)

    all_docs = build_unified_search_docs(cfg, scope="all", min_item_score=5.0)
    sources = {d.frontmatter.get("grh_source") for d in all_docs}
    assert sources == {"catalog", "batch", "dossier", "intel_item"}
    # Low-score noise item (1.5) must be excluded at min_item_score=5.0
    assert all(d.frontmatter.get("item_id") != "x:9002" for d in all_docs)

    matcher = PKMMatcher(cfg, all_docs)
    hit_intel = matcher.match_query("lock-free ringbuffer tail latency", top_k=5)
    assert any(m.document.frontmatter.get("grh_source") == "intel_item" for m in hit_intel)

    hit_catalog = matcher.match_query("hybrid bm25 retrieval", top_k=5)
    assert any(m.document.frontmatter.get("grh_source") == "catalog" for m in hit_catalog)

    intel_only = build_unified_search_docs(cfg, scope="intel", min_item_score=5.0)
    assert all(d.frontmatter.get("grh_source") != "catalog" for d in intel_only)


def test_build_local_overview_markdown_and_cli_commands(tmp_path: Path) -> None:
    cfg, cfg_yaml = _build_fixture_profile(tmp_path)
    out_path, counts = build_local_overview_markdown(cfg)

    assert out_path.exists()
    assert counts["catalog_docs"] == 1
    assert counts["batches"] == 2
    assert counts["dossiers"] == 1
    assert counts["sqlite_items"] == 2
    assert counts["high8_items"] == 1
    assert counts["watchlist_authors"] == 1

    text = out_path.read_text(encoding="utf-8")
    assert "2026-12-19_legacy_batch" in text
    assert "| `2026-12-19_legacy_batch` | 2026-12-19 | 42 | 7 |" in text
    assert "2026-12-20_modern_batch" in text
    assert "`@alice_sys`" in text
    assert "`01_Research`" in text

    runner = CliRunner()
    res_search = runner.invoke(
        app,
        ["cloud", "search", "ringbuffer", "--scope", "intel", "--config", str(cfg_yaml)],
    )
    assert res_search.exit_code == 0, res_search.stdout
    assert "intel_item" in res_search.stdout

    custom_out = tmp_path / "custom_overview.md"
    res_ov = runner.invoke(
        app,
        ["cloud", "overview", "--output", str(custom_out), "--config", str(cfg_yaml)],
    )
    assert res_ov.exit_code == 0, res_ov.stdout
    assert custom_out.exists()


def test_double_underscore_handle_and_multiline_display_name(tmp_path: Path) -> None:
    cfg, _ = _build_fixture_profile(tmp_path)

    # Add an entity whose handle has consecutive underscores (`alice__sys`),
    # stored under a sanitized filename (`x_alice_sys.md`) with a multiline display name.
    store = StateStore(cfg.state_db_path)
    store.upsert_entity(
        EntityProfile(
            entity_id="x:alice__sys",
            platform="x",
            handle="alice__sys",
            display_name="Alice\nSystems | HFT",
            domains=["microstructure"],
            max_score=9.2,
        )
    )
    store.upsert_item(
        IntelItem(
            item_id="x:9101",
            source_type="x_post",
            platform="x",
            url="https://x.com/alice__sys/status/9101",
            author_handle="alice__sys",
            author_name="Alice\nSystems | HFT",
            created_at="2026-12-20T12:00:00Z",
            raw_text="Markout calibration excluding self quotes prevents adverse selection bias.",
            score_result=ScoreResult(item_id="x:9101", score=9.2, domains=["microstructure"], reason="markout"),
        )
    )
    store.upsert_item(
        IntelItem(
            item_id="x:9102",
            source_type="x_reply",
            platform="x",
            url="https://x.com/alice__sys/status/9102",
            author_handle="alice__sys",
            author_name="Alice\nSystems | HFT",
            created_at="2026-12-20T12:15:00Z",
            raw_text="Pending cancels must count toward peak exposure caps.",
            score_result=ScoreResult(item_id="x:9102", score=6.5, domains=["microstructure"], reason="risk"),
        )
    )

    dossier_path = cfg.entities_dir_path / "x_alice_sys.md"
    dossier_path.write_text(
        "---\n"
        "entity_id: x:alice__sys\n"
        "platform: x\n"
        "handle: alice__sys\n"
        "display_name: Alice Systems\n"
        "---\n\n"
        "# Entity Dossier: @alice__sys\n\n"
        "Microstructure markout notes.\n",
        encoding="utf-8",
    )

    wl_path = Path(cfg.paths.watchlist_path)
    wl_path.write_text(
        wl_path.read_text(encoding="utf-8")
        + "  - handle: alice__sys\n    category: market_making\n    priority: high\n",
        encoding="utf-8",
    )

    intel_docs = build_unified_search_docs(cfg, scope="intel", min_item_score=5.0)
    dossier_docs = [
        d for d in intel_docs
        if d.frontmatter.get("grh_source") == "dossier"
        and d.rel_path.endswith("x_alice_sys.docx")
    ]
    assert len(dossier_docs) == 1
    assert dossier_docs[0].frontmatter.get("handle") == "alice__sys"
    assert "alice__sys" in dossier_docs[0].tags

    out_path, _ = build_local_overview_markdown(cfg)
    lines = out_path.read_text(encoding="utf-8").splitlines()
    matching_rows = [ln for ln in lines if "`@alice__sys`" in ln]
    assert len(matching_rows) == 1
    row = matching_rows[0]
    assert r"Alice Systems \| HFT" in row
    assert "`market_making`" in row
    assert "| 2 (1/1) | 9.2 | 1 |" in row
    assert "\n" not in row
