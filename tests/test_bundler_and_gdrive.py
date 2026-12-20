"""Tests for BatchCompiler (>250KB splitting, dossiers, CSV) and GDrivePublisher (HTML/GDoc, rclone)."""

from __future__ import annotations

import csv
from pathlib import Path

from grh.bundler.compiler import BatchCompiler, split_markdown_by_size
from grh.config import AppConfig, BundlerConfig, GDriveConfig, PathsConfig, PKMConfig
from grh.models import EntityProfile, IntelItem, IntelThread, PKMDocument, PKMMatch, ScoreResult
from grh.publisher.gdrive import (
    GDrivePublisher,
    RcloneResult,
    html_to_markdown,
    parse_rclone_version,
    render_markdown_to_gdoc_html,
)
from grh.state import StateStore


def _cfg(tmp_path: Path, **gdrive_overrides) -> AppConfig:
    repo_root = Path(__file__).resolve().parents[1]
    return AppConfig(
        repo_root=repo_root,
        paths=PathsConfig(
            data_dir=str(tmp_path / "data"),
            state_db=str(tmp_path / "data" / "state.sqlite"),
            staging_dir=str(tmp_path / "data" / "staging"),
            entities_dir=str(tmp_path / "data" / "entities"),
            glossary_path=str(repo_root / "config" / "synonym_glossary.example.yaml"),
        ),
        pkm=PKMConfig(root=str(tmp_path / "pkm")),
        bundler=BundlerConfig(max_bundle_bytes=250_000, catalog_dir=str(tmp_path / "data" / "staging" / "catalog")),
        gdrive=GDriveConfig(rclone_binary="rclone", **gdrive_overrides),
    )


def test_split_markdown_by_size_and_bundle_compiler(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    state = StateStore(cfg.state_db_path)

    # Create oversized corpus > 260 KB to trigger auto-splitting
    big_para = "Orderbook adverse selection and queue position latency telemetry. " * 250  # ~16 KB each
    items: list[IntelItem] = []
    for i in range(18):
        it = IntelItem(
            item_id=f"x:{9000 + i}",
            source_type="x_post",
            platform="x",
            url=f"https://x.com/quant_dev/status/{9000 + i}",
            author_handle="quant_dev",
            created_at="2026-12-20T00:00:00+00:00",
            raw_text=f"Section {i}: {big_para}",
            hop_depth=0,
            score_result=ScoreResult(item_id=f"x:{9000 + i}", score=8.5, domains=["microstructure"]),
        )
        items.append(it)
        state.upsert_item(it)

    ent = EntityProfile(
        entity_id="x:quant_dev",
        handle="quant_dev",
        display_name="Quant Dev",
        discovered_from="https://x.com/quant_dev/status/9000",
        high_value_reason="Low-latency microsecond queue analysis",
        domains=["microstructure"],
        max_score=8.5,
        last_item_id="x:9017",
        items=items[:2],
    )
    state.upsert_entity(ent)

    pkm_match = PKMMatch(
        document=PKMDocument(
            rel_path="research/demo.md",
            category="research",
            title="Demo PKM",
            tags=["hybrid search"],
            summary="Demo summary",
        ),
        score=88.0,
        matched_terms=["hybrid search"],
        gdrive_mirror_path="gdrive:Research_Cloud/01_Research/research/demo.md",
    )

    compiler = BatchCompiler(cfg, state)
    compiled = compiler.compile_batch(
        slug="big_split",
        seeds=["https://x.com/quant_dev/status/9000"],
        threads=[IntelThread(seed_url="https://x.com/quant_dev/status/9000", root_item=items[0], items=items, hop_depth=0, max_score=8.5)],
        items=items,
        entities=[ent],
        pkm_matches=[pkm_match],
        date_str="2026-12-20",
    )

    bundle_files = compiled["bundle_files"]
    assert len(bundle_files) >= 2
    assert bundle_files[0].name == "00_BATCH_BUNDLE_part1.md"
    for bf in bundle_files:
        assert bf.stat().st_size <= 250_000
    part1_text = bundle_files[0].read_text(encoding="utf-8")
    assert "## 第一部分：本地既有知识库关联导航（Related PKM Context）" in part1_text
    assert "gdrive:Research_Cloud/01_Research/research/demo.md" in part1_text

    # Incremental dossier deduplication on second compile
    compiler.compile_batch(
        slug="big_split_2",
        seeds=[],
        threads=[],
        items=items[:1],
        entities=[ent],
        pkm_matches=[],
        date_str="2026-12-20",
    )
    dossier_text = (cfg.entities_dir_path / "x_quant_dev.md").read_text(encoding="utf-8")
    assert dossier_text.count("<!-- item_id:x:9000 -->") == 1

    with compiled["registry_csv"].open("r", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["handle"] == "quant_dev"

    # Also verify split_markdown_by_size directly
    chunks = split_markdown_by_size("# Top\n\n## A\n" + ("x" * 12000) + "\n\n## B\n" + ("y" * 12000), max_bytes=15000)
    assert len(chunks) == 2


def test_render_markdown_to_gdoc_html_and_roundtrip() -> None:
    md = """---
type: intel_batch
topic: microstructure
---

# Quantitative Findings 🟢📉🚀

| Venue | Latency | Edge |
|---|---|---|
| Binance | 12ms | High 🟢 |

```rust
fn main() { println!("ok"); }
```

> Upstream quote context 🔴
"""
    rendered = render_markdown_to_gdoc_html(md, title="Findings")
    assert '<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />' in rendered
    assert "&#x1F7E2;" in rendered  # 🟢 encoded as numeric entity for GDoc UTF-8 safety
    assert '<pre class="yaml-frontmatter">' in rendered
    assert "<table>" in rendered and "<th>Venue</th>" in rendered
    assert "<h1>Quantitative Findings" in rendered
    assert "<blockquote" in rendered

    back_md = html_to_markdown(rendered)
    assert "# Quantitative Findings 🟢📉🚀" in back_md
    assert "| Binance | 12ms | High 🟢 |" in back_md


def test_gdrive_publisher_sync_chunked_upload_and_pull(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pkm" / "05_Resources").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pkm" / "01_Inbox").mkdir(parents=True, exist_ok=True)
    cfg = _cfg(tmp_path, max_gdoc_markdown_bytes=5000)
    state = StateStore(cfg.state_db_path)

    # Mock rclone executable resolution
    monkeypatch.setattr("grh.publisher.gdrive.resolve_rclone_binary", lambda _c: Path("C:/mock/rclone.exe"))
    commands_seen: list[list[str]] = []

    def fake_runner(cmd: list[str], env: dict[str, str] | None = None) -> RcloneResult:
        commands_seen.append(cmd)
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "version":
            return RcloneResult(0, "rclone v1.62.2\n- os/type: windows", "", cmd)
        if sub == "listremotes":
            return RcloneResult(0, "gdrive:\n", "", cmd)
        if sub == "lsjson":
            return RcloneResult(
                0,
                '[{"Name": "Gemini_Synthesis_Report", "ID": "doc_99", "IsDir": false}]',
                "",
                cmd,
            )
        if sub == "copy" and "--drive-export-formats" in cmd and not cmd[3].startswith("gdrive:"):
            dst_dir = Path(cmd[3])
            (dst_dir / "Gemini_Synthesis_Report.html").write_text(
                "<html><body><h1>Synthesis</h1><p>Queue toxicity findings.</p></body></html>",
                encoding="utf-8",
            )
        return RcloneResult(0, "", "", cmd)

    pub = GDrivePublisher(cfg, state=state, runner=fake_runner)

    # Old rclone version probe
    assert parse_rclone_version("rclone v1.62.2")[1] == (1, 62, 2)
    caps = pub.probe_rclone_capabilities()
    assert caps.supports_md_import is False
    assert caps.supports_md_export is False
    assert caps.remote_configured is True

    # Mandatory excludes + --max-size 20M on sync-pkm
    pub.sync_pkm_mirror(dry_run=True)
    sync_cmd = commands_seen[-1]
    assert "sync" in sync_cmd
    assert "--max-size" in sync_cmd and "20M" in sync_cmd
    for req_ex in (".git/**", ".obsidian/**", ".trash/**", "*.parquet", "*.sqlite", "*.zip"):
        assert req_ex in sync_cmd

    # Oversized markdown upload auto-chunks into overview + _part1..N HTML->GDoc uploads
    big_catalog = tmp_path / "pkm_master_catalog.md"
    big_catalog.write_text(
        "# PKM Master Catalog\n\n## 分类统计\n| cat | cnt |\n|---|---|\n| A | 200 |\n\n## 全局笔记目录索引\n"
        + "\n".join(f"### Cat {i}\n" + ("summary entry line text\n" * 60) for i in range(6)),
        encoding="utf-8",
    )
    uploaded_names = pub.upload_markdown_as_gdoc(big_catalog, "00_Index")
    assert "pkm_master_catalog" in uploaded_names
    assert "pkm_master_catalog_part1" in uploaded_names
    assert any("--drive-import-formats" in c and "html" in c and "--drive-export-formats" in c for c in commands_seen)

    csv_path = tmp_path / "source_registry.csv"
    csv_path.write_text("entity_id,handle\nx:1,demo\n", encoding="utf-8")
    pub.upload_csv_as_gsheet(csv_path, "00_Index")
    assert any(
        c[1] == "copy"
        and "--drive-import-formats" in c
        and "--drive-export-formats" in c
        and "csv" in c
        for c in commands_seen
    )

    # Pull from 08_Gemini_Workspace with HTML->MD fallback & safe_inbox_write collision guard
    (tmp_path / "pkm" / "01_Inbox" / "Gemini_Synthesis_Report.md").write_text("existing", encoding="utf-8")
    pulled = pub.pull_gemini_workspace(source_batch="2026-12-20_demo")
    assert len(pulled) == 1
    out_file = Path(pulled[0]["local_path"])
    assert out_file.exists()
    assert out_file.name.startswith("Gemini_Synthesis_Report_")  # Never overwrote existing file
    txt = out_file.read_text(encoding="utf-8")
    assert "type: intel_synthesis" in txt
    assert "source_batch: 2026-12-20_demo" in txt
    assert "status: inbox_review" in txt
    assert "Queue toxicity findings." in txt


def test_pull_virtual_extension_md_fallback_and_batch_sync(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pkm" / "05_Resources").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pkm" / "01_Inbox").mkdir(parents=True, exist_ok=True)
    cfg = _cfg(tmp_path)
    state = StateStore(cfg.state_db_path)
    monkeypatch.setattr("grh.publisher.gdrive.resolve_rclone_binary", lambda _c: Path("C:/mock/rclone.exe"))

    commands_seen: list[list[str]] = []

    def fake_runner(cmd: list[str], env: dict[str, str] | None = None) -> RcloneResult:
        commands_seen.append(cmd)
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "version":
            return RcloneResult(0, "rclone v1.75.2\n- os/type: windows", "", cmd)
        if sub == "listremotes":
            return RcloneResult(0, "gdrive:\n", "", cmd)
        if sub == "lsjson":
            return RcloneResult(
                0,
                (
                    '[{"Name": "gdoc_ok.docx", "ID": "id1", "Size": -1, "MimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "IsDir": false},'
                    '{"Name": "gdoc_fallback.docx", "ID": "id2", "Size": -1, "MimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "IsDir": false},'
                    '{"Name": "plain_notes.md", "ID": "id3", "Size": 512, "MimeType": "text/markdown", "IsDir": false}]'
                ),
                "",
                cmd,
            )
        if sub == "copy":
            src = cmd[2]
            dst_dir = Path(cmd[3])
            if src.endswith("/gdoc_ok.md"):
                assert "--drive-export-formats" in cmd and "md" in cmd
                (dst_dir / "gdoc_ok.md").write_text("# MD Export\n\n| A | B |\n|---|---|\n| 1 | 2 |\n", encoding="utf-8-sig")
                return RcloneResult(0, "", "", cmd)
            if src.endswith("/gdoc_fallback.md"):
                # Simulate failure on md export triggering html fallback
                return RcloneResult(3, "", "failed to export md", cmd)
            if src.endswith("/gdoc_fallback.html"):
                assert "--drive-export-formats" in cmd and "html" in cmd
                (dst_dir / "gdoc_fallback.html").write_text("<html><body><h1>Fallback OK</h1><p>Body</p></body></html>", encoding="utf-8")
                return RcloneResult(0, "", "", cmd)
            if src.endswith("/plain_notes.md"):
                assert "--drive-export-formats" not in cmd
                (dst_dir / "plain_notes.md").write_text("Plain uploaded markdown.", encoding="utf-8")
                return RcloneResult(0, "", "", cmd)
            raise AssertionError(f"Unexpected copy source: {src}")
        return RcloneResult(0, "", "", cmd)

    pub = GDrivePublisher(cfg, state=state, runner=fake_runner)

    # Test pull handling of native GDoc .docx->.md, .md->.html fallback, and regular Size>=0 .md
    pulled = pub.pull_gemini_workspace(source_batch="2026-12-20_test")
    assert len(pulled) == 3
    names = {Path(p["local_path"]).name for p in pulled}
    assert names == {"gdoc_ok.md", "gdoc_fallback.md", "plain_notes.md"}
    assert "Fallback OK" in (tmp_path / "pkm" / "01_Inbox" / "gdoc_fallback.md").read_text(encoding="utf-8")

    # Test publish_batch uses scoped rclone sync strictly on 05_Intel_Batches/<batch_id>
    bundle_md = tmp_path / "00_BATCH_BUNDLE.md"
    bundle_md.write_text("# Bundle\n\n🟢 Status", encoding="utf-8")
    manifest_md = tmp_path / "batch_manifest.md"
    manifest_md.write_text("# Manifest", encoding="utf-8")
    pub.publish_batch(
        {
            "batch_id": "2026-12-20_scoped",
            "bundle_files": [bundle_md],
            "manifest_path": manifest_md,
            "entity_files": [],
            "registry_csv": None,
        }
    )
    sync_cmds = [c for c in commands_seen if len(c) > 1 and c[1] == "sync"]
    assert len(sync_cmds) == 1
    sc = sync_cmds[0]
    assert sc[3].endswith("05_Intel_Batches/2026-12-20_scoped")
    assert "--drive-import-formats" in sc and "html" in sc
    assert "--drive-export-formats" in sc
    assert "--drive-allow-import-name-change" in sc
