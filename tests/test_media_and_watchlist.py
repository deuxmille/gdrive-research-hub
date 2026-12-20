"""Tests for lossless media download, media-aware filter/scorer, GDrive dual-track projection, and watchlist."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

from grh.bundler.compiler import BatchCompiler
from grh.collectors.media import MediaDownloader
from grh.collectors.x_cdp import TwoHopOrchestrator
from grh.config import (
    AppConfig,
    BundlerConfig,
    GDriveConfig,
    PathsConfig,
    PKMConfig,
    ScoringConfig,
    XCDPConfig,
)
from grh.models import EngagementMetrics, EntityProfile, IntelItem, IntelThread, MediaAsset, ScoreResult
from grh.publisher.gdrive import GDrivePublisher, RcloneResult, render_markdown_to_gdoc_html
from grh.scoring.llm_scorer import LLMScorer
from grh.scoring.rule_filter import (
    filter_item,
    flatten_glossary_terms,
    load_glossary,
    rule_score_item,
)
from grh.state import StateStore
from grh.watchlist import (
    load_watchlist,
    normalize_x_handle,
    remove_watchlist_handles,
    upsert_watchlist_entries,
)

# Minimal valid PNG & JPEG magic payloads (exact raw bytes preserved bit-for-bit)
SAMPLE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
SAMPLE_JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _cfg(tmp_path: Path, **overrides) -> AppConfig:
    repo_root = Path(__file__).resolve().parents[1]
    return AppConfig(
        repo_root=repo_root,
        paths=PathsConfig(
            data_dir=str(tmp_path / "data"),
            state_db=str(tmp_path / "data" / "state.sqlite"),
            staging_dir=str(tmp_path / "data" / "staging"),
            entities_dir=str(tmp_path / "data" / "entities"),
            media_dir=str(tmp_path / "data" / "media"),
            glossary_path=str(repo_root / "config" / "synonym_glossary.example.yaml"),
            watchlist_path=str(tmp_path / "config" / "watchlist.yaml"),
        ),
        pkm=PKMConfig(root=str(tmp_path / "pkm")),
        x_cdp=XCDPConfig(**overrides.get("x_cdp", {})),
        scoring=ScoringConfig(provider="none"),
        bundler=BundlerConfig(
            max_bundle_bytes=250_000,
            catalog_dir=str(tmp_path / "data" / "staging" / "catalog"),
        ),
        gdrive=GDriveConfig(rclone_binary="rclone", **overrides.get("gdrive", {})),
    )


@pytest.mark.asyncio
async def test_media_downloader_lossless_bytes_cache_and_dedup(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if "Chart1" in str(req.url):
            return httpx.Response(200, content=SAMPLE_PNG, headers={"content-type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    downloader = MediaDownloader(cfg, transport=transport)

    url_orig = "https://pbs.twimg.com/media/Chart1?format=png&name=orig"
    item_parent = IntelItem(
        item_id="x:100",
        source_type="x_post",
        platform="x",
        url="https://x.com/a/status/100",
        raw_text="Parent chart",
        media=[MediaAsset(kind="photo", source_url=url_orig, orig_url=url_orig)],
    )
    item_reply = IntelItem(
        item_id="x:101",
        source_type="x_reply",
        platform="x",
        url="https://x.com/b/status/101",
        raw_text="Reply discussing parent chart",
        parent_id="x:100",
        parent_media=[MediaAsset(kind="photo", source_url=url_orig, orig_url=url_orig)],
    )

    stats1 = await downloader.download_items_media([item_parent, item_reply])
    assert stats1 == {"total": 2, "downloaded": 1, "cached": 1, "failed": 0}
    assert len(calls) == 1

    expected_sha = hashlib.sha256(SAMPLE_PNG).hexdigest()
    a1 = item_parent.media[0]
    a2 = item_reply.parent_media[0]
    assert a1.download_status == "downloaded"
    assert a1.sha256 == expected_sha
    assert a1.size_bytes == len(SAMPLE_PNG)
    assert Path(a1.local_path).read_bytes() == SAMPLE_PNG
    assert a2.local_path == a1.local_path
    assert a2.sha256 == expected_sha

    # Second run with fresh item objects hits disk cache -> 0 HTTP requests
    calls.clear()
    fresh_parent = IntelItem(
        item_id="x:100",
        source_type="x_post",
        platform="x",
        url="https://x.com/a/status/100",
        raw_text="Parent chart",
        media=[MediaAsset(kind="photo", source_url=url_orig, orig_url=url_orig)],
    )
    stats2 = await downloader.download_items_media([fresh_parent])
    assert stats2 == {"total": 1, "downloaded": 0, "cached": 1, "failed": 0}
    assert calls == []
    assert fresh_parent.media[0].sha256 == expected_sha


@pytest.mark.asyncio
async def test_media_downloader_404_fallback_and_html_rejection(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "name=orig" in u:
            return httpx.Response(404, text="not found")
        if "FallbackImg" in u:
            return httpx.Response(200, content=SAMPLE_JPG, headers={"content-type": "image/jpeg"})
        if "HtmlErr" in u:
            return httpx.Response(200, text="<html><body>Rate limited</body></html>", headers={"content-type": "text/html"})
        return httpx.Response(500)

    downloader = MediaDownloader(cfg, transport=httpx.MockTransport(handler))
    item = IntelItem(
        item_id="x:200",
        source_type="x_post",
        platform="x",
        url="https://x.com/a/status/200",
        raw_text="Test fallback and html rejection",
        media=[
            MediaAsset(
                kind="photo",
                source_url="https://pbs.twimg.com/media/FallbackImg?format=jpg&name=large",
                orig_url="https://pbs.twimg.com/media/FallbackImg?format=jpg&name=orig",
            ),
            MediaAsset(
                kind="photo",
                source_url="https://pbs.twimg.com/media/HtmlErr.png",
                orig_url="https://pbs.twimg.com/media/HtmlErr.png",
            ),
        ],
    )
    stats = await downloader.download_items_media([item])
    assert stats == {"total": 2, "downloaded": 1, "cached": 0, "failed": 1}
    assert item.media[0].download_status == "downloaded"
    assert item.media[0].mime_type == "image/jpeg"
    assert Path(item.media[0].local_path).read_bytes() == SAMPLE_JPG
    assert item.media[1].download_status == "failed"
    assert "Non-image" in item.media[1].download_error


def test_media_aware_filter_and_gate0_floor() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    glossary = load_glossary(repo_root / "config" / "synonym_glossary.example.yaml")
    glossary_terms = flatten_glossary_terms(glossary)

    img_asset = MediaAsset(
        kind="photo",
        source_url="https://pbs.twimg.com/media/X.png",
        orig_url="https://pbs.twimg.com/media/X?format=png&name=orig",
    )

    image_only = IntelItem(
        item_id="x:301",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="",
        hop_depth=0,
        media=[img_asset],
    )
    short_caption = IntelItem(
        item_id="x:302",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="看图",
        hop_depth=0,
        media=[img_asset],
    )
    assert filter_item(image_only, glossary_terms).passed is True
    assert filter_item(short_caption, glossary_terms).passed is True
    assert rule_score_item(image_only, glossary).score >= 5.0
    assert rule_score_item(short_caption, glossary).score >= 5.0

    # Uncurated Hop 1 off-topic meme image remains below Hop 1 keep threshold (6.0)
    hop1_meme = IntelItem(
        item_id="x:303",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="look at this cat",
        hop_depth=1,
        media=[img_asset],
    )
    assert filter_item(hop1_meme, glossary_terms).passed is True
    assert rule_score_item(hop1_meme, glossary).score < 6.0

    # Hop-0 media seed with critique/metric hits but 0 glossary group hits must still keep the 5.0 Gate-0 floor
    critique_media_hop0 = IntelItem(
        item_id="x:303b",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="Ai量化实盘第二十天，不能丢掉每一个没有被证伪的alpha",
        hop_depth=0,
        media=[img_asset],
    )
    assert filter_item(critique_media_hop0, glossary_terms).passed is True
    assert rule_score_item(critique_media_hop0, glossary).score >= 5.0

    # Pure RT and spam remain blocked even when carrying media
    rt_img = IntelItem(
        item_id="x:304",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="RT @someone: look",
        is_retweet=True,
        media=[img_asset],
    )
    spam_img = IntelItem(
        item_id="x:305",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="Free 100x gem giveaway! Drop your wallet!",
        media=[img_asset],
    )
    assert filter_item(rt_img, glossary_terms).passed is False
    assert filter_item(spam_img, glossary_terms).passed is False


def test_compiler_stages_lossless_media_and_gdrive_dual_track_upload(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    state = StateStore(cfg.state_db_path)

    src_img = tmp_path / "data" / "media" / "x_500" / "01_photo_abcd1234.png"
    src_img.parent.mkdir(parents=True, exist_ok=True)
    src_img.write_bytes(SAMPLE_PNG)
    sha = hashlib.sha256(SAMPLE_PNG).hexdigest()

    asset = MediaAsset(
        kind="photo",
        source_url="https://pbs.twimg.com/media/Chart.png",
        orig_url="https://pbs.twimg.com/media/Chart?format=png&name=orig",
        alt_text="Orderbook queue chart",
        width=1200,
        height=800,
        mime_type="image/png",
        sha256=sha,
        size_bytes=len(SAMPLE_PNG),
        local_path=str(src_img),
        download_status="downloaded",
    )
    item = IntelItem(
        item_id="x:500",
        source_type="x_post",
        platform="x",
        url="https://x.com/quant_dev/status/500",
        author_handle="quant_dev",
        raw_text="Queue position and adverse selection chart attached.",
        media=[asset],
        score_result=ScoreResult(item_id="x:500", score=8.5, domains=["microstructure"]),
    )
    ent = EntityProfile(
        entity_id="x:quant_dev",
        handle="quant_dev",
        max_score=8.5,
        items=[item],
    )

    compiler = BatchCompiler(cfg, state)
    compiled = compiler.compile_batch(
        slug="visual_test",
        seeds=[item.url],
        threads=[IntelThread(seed_url=item.url, root_item=item, items=[item], max_score=8.5)],
        items=[item],
        entities=[ent],
        pkm_matches=[],
        date_str="2026-12-20",
    )

    staged_files = compiled["media_files"]
    assert len(staged_files) == 1
    assert staged_files[0].read_bytes() == SAMPLE_PNG
    assert compiled["manifest"].counts["media_downloaded"] == 1
    bundle_text = compiled["bundle_files"][0].read_text(encoding="utf-8")
    assert "![正文配图 1](media/" in bundle_text
    assert "gdrive:Research_Cloud/05_Intel_Batches/2026-12-20_visual_test/media/" in bundle_text

    # Test inline base64, oversized image fallback, and path-traversal guard
    big_img = compiled["batch_dir"] / "media" / "oversized.png"
    big_img.write_bytes(SAMPLE_PNG + (b"\x00" * 5000))
    secret_file = tmp_path / "secret.png"
    secret_file.write_bytes(SAMPLE_PNG)

    html_out = render_markdown_to_gdoc_html(
        f"![ok](media/{staged_files[0].name})\n\n![big](media/oversized.png)\n\n![bad](../../../secret.png)",
        title="EmbedCheck",
        asset_base_dir=compiled["batch_dir"],
        embed_images=True,
        max_inline_image_bytes=1024,
        max_html_bytes=1_000_000,
    )
    assert "data:image/png;base64," in html_out
    assert "超出单图内嵌上限" in html_out
    assert "Blocked unsafe image path" in html_out
    big_img.unlink()

    # Test GDrive dual-track publish + HTML fallback retry when embedded HTML sync fails once
    monkeypatch.setattr("grh.publisher.gdrive.resolve_rclone_binary", lambda _c: Path("C:/mock/rclone.exe"))
    commands_seen: list[list[str]] = []
    bundle_sync_attempts = 0

    def fake_runner(cmd: list[str], env: dict[str, str] | None = None) -> RcloneResult:
        nonlocal bundle_sync_attempts
        commands_seen.append(cmd)
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "version":
            return RcloneResult(0, "rclone v1.75.2", "", cmd)
        if sub == "listremotes":
            return RcloneResult(0, "gdrive:\n", "", cmd)
        if sub == "sync" and "--drive-import-formats" in cmd:
            bundle_sync_attempts += 1
            staged_html = (Path(cmd[2]) / "00_BATCH_BUNDLE.html").read_text(encoding="utf-8-sig")
            if bundle_sync_attempts == 1:
                assert "data:image/png;base64," in staged_html
                return RcloneResult(1, "", "Simulated Drive HTML payload limit", cmd)
            # Retry without inline base64 falls back to external media/ callout
            assert "data:image/png;base64," not in staged_html
            assert "media-fallback" in staged_html
            return RcloneResult(0, "", "", cmd)
        return RcloneResult(0, "", "", cmd)

    pub = GDrivePublisher(cfg, state=state, runner=fake_runner)
    pub_res = pub.publish_batch(compiled)
    assert bundle_sync_attempts == 2
    assert pub_res["media_uploaded"] == 1
    assert pub_res["entity_media_uploaded"] == 1

    gdoc_syncs = [c for c in commands_seen if len(c) > 1 and c[1] == "sync" and "--drive-import-formats" in c]
    assert all("--exclude" in c and "media/**" in c for c in gdoc_syncs)

    raw_media_syncs = [
        c for c in commands_seen if len(c) > 3 and c[1] == "sync" and c[3].endswith("/media")
    ]
    assert len(raw_media_syncs) == 1
    assert "--drive-import-formats" not in raw_media_syncs[0]

    entity_media_copies = [
        c for c in commands_seen if len(c) > 3 and c[1] == "copy" and c[3].endswith("06_Entity_Dossiers/media")
    ]
    assert len(entity_media_copies) == 1
    assert "--drive-import-formats" not in entity_media_copies[0]


def test_watchlist_normalization_and_crud(tmp_path: Path) -> None:
    assert normalize_x_handle("@alice_research") == "alice_research"
    assert normalize_x_handle("https://x.com/bob_systems") == "bob_systems"
    assert normalize_x_handle("https://x.com/carol_data/status/2132075499816136989") == "carol_data"
    with pytest.raises(ValueError):
        normalize_x_handle("https://x.com/home")
    with pytest.raises(ValueError):
        normalize_x_handle("invalid handle!")

    wl_path = tmp_path / "config" / "watchlist.yaml"
    wl, added, updated = upsert_watchlist_entries(
        wl_path,
        ["@alice_research", "https://x.com/bob_systems"],
        category="ai_research",
        priority="high",
        note="Initial authors",
    )
    assert added == ["alice_research", "bob_systems"]
    assert updated == []
    assert len(wl.authors) == 2

    # Idempotent case-insensitive update preserves original added_at
    orig_added_at = wl.authors[0].added_at
    wl2, added2, updated2 = upsert_watchlist_entries(
        wl_path,
        ["Alice_Research", "https://x.com/carol_data/status/123"],
        category="systems_infra",
        priority="normal",
    )
    assert added2 == ["carol_data"]
    assert updated2 == ["Alice_Research"]
    assert len(wl2.authors) == 3
    assert wl2.authors[0].added_at == orig_added_at

    wl3, removed = remove_watchlist_handles(wl_path, ["@bob_systems"])
    assert removed == ["bob_systems"]
    assert [e.handle for e in load_watchlist(wl_path).authors] == ["Alice_Research", "carol_data"]


@pytest.mark.asyncio
async def test_watchlist_refresh_incremental_and_dynamic_cap(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, x_cdp={"hop0_max_candidates_per_batch": 12, "max_requests_per_run": 100})
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)

    class MockFetcher:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []
            self.tweets_by_handle: dict[str, list[IntelItem]] = {}

        async def fetch_tweet_detail(self, tweet_url: str, max_replies: int):
            return [], 1

        async def fetch_user_tweets(self, handle: str, max_tweets: int, since_id: str | None = None):
            self.calls.append(("UserTweets", f"{handle}:{since_id}"))
            return self.tweets_by_handle.get(handle, [])[:max_tweets], 1

        async def fetch_user_replies(self, handle: str, max_replies: int, since_id: str | None = None):
            self.calls.append(("UserTweetsAndReplies", f"{handle}:{since_id}"))
            return [], 1

    fetcher = MockFetcher()
    handles = [f"vip_{i:02d}" for i in range(14)]
    img = MediaAsset(
        kind="photo",
        source_url="https://pbs.twimg.com/media/VipChart.png",
        orig_url="https://pbs.twimg.com/media/VipChart?format=png&name=orig",
    )
    for idx, h in enumerate(handles, start=1):
        fetcher.tweets_by_handle[h] = [
            IntelItem(
                item_id=f"x:{1000 + idx}",
                source_type="x_post",
                platform="x",
                url=f"https://x.com/{h}/status/{1000 + idx}",
                author_handle=h,
                raw_text="图" if idx % 2 == 0 else "Short update",
                media=[img.model_copy()],
            )
        ]

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)
    seeds = [f"https://x.com/{h}" for h in handles]

    # Run 1: >12 candidate cap override keeps all 14 VIPs & min_keep_score=0.0 keeps short-caption charts
    res1 = await orch.collect_batch(
        seeds=seeds,
        slug="wl_run1",
        max_hops=1,
        refresh_entities=True,
        min_keep_score_override=0.0,
        max_candidates_override=len(handles),
    )
    assert len(res1.entities) == 14
    assert len(res1.items) == 14

    # Add newer tweet for vip_00 and verify Run 2 sends since_id cursor & returns only the new tweet
    fetcher.calls.clear()
    fetcher.tweets_by_handle["vip_00"].insert(
        0,
        IntelItem(
            item_id="x:9999",
            source_type="x_post",
            platform="x",
            url="https://x.com/vip_00/status/9999",
            author_handle="vip_00",
            raw_text="Brand new alpha insight",
        ),
    )
    res2 = await orch.collect_batch(
        seeds=seeds,
        slug="wl_run2",
        max_hops=1,
        refresh_entities=True,
        min_keep_score_override=0.0,
        max_candidates_override=len(handles),
    )
    assert any(c == ("UserTweets", "vip_00:x:1001") for c in fetcher.calls)
    assert [it.item_id for it in res2.items] == ["x:9999"]
