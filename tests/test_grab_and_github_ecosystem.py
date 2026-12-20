"""Unit tests for one-shot X->GDrive grab helpers, URL expansion, and GitHub ecosystem builder."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from grh.bundler.compiler import _format_item_block
from grh.collectors.github_ecosystem import (
    build_github_ecosystem_corpus,
    detect_github_owner,
)
from grh.collectors.x_cdp import (
    _extract_expanded_urls,
    _merge_intel_item,
    parse_tweet_node,
)
from grh.config import GrabCategoryRule, GrabConfig, load_config
from grh.grab import _resolve_profile_dir, format_grab_digest, infer_category_and_slug
from grh.models import EngagementMetrics, IntelItem, ScoreResult


def _make_item(
    item_id: str,
    author: str,
    text: str,
    *,
    expanded_urls: list[str] | None = None,
    card_url: str = "",
    score: float = 4.0,
) -> IntelItem:
    meta: dict[str, object] = {}
    if expanded_urls:
        meta["expanded_urls"] = expanded_urls
    if card_url:
        meta["card_url"] = card_url
    return IntelItem(
        item_id=item_id,
        source_type="x_post",
        platform="x",
        url=f"https://x.com/{author}/status/{item_id.split(':')[-1]}",
        author_handle=author,
        author_name=author,
        created_at="2026-12-19T12:00:00+00:00",
        raw_text=text,
        metrics=EngagementMetrics(likes=5, bookmarks=2),
        score_result=ScoreResult(item_id=item_id, score=score, domains=["ai_research"]),
        metadata=meta,
    )


def test_infer_category_and_slug_across_notes_and_overrides() -> None:
    assert infer_category_and_slug("alice_research", "LLM eval papers") == (
        "ai_research",
        "ai_ref_alice_research",
    )
    assert infer_category_and_slug("@bob_systems", "Rust 低延迟 infra") == (
        "systems_infra",
        "infra_ref_bob_systems",
    )
    assert infer_category_and_slug("carol_quant", "量化研究") == (
        "quant_research",
        "quant_ref_carol_quant",
    )
    assert infer_category_and_slug("dave_general", "general reading") == (
        "research",
        "ref_dave_general",
    )
    assert infer_category_and_slug(
        "alice_research", "LLM eval", category="custom_cat", slug="my_custom-slug"
    ) == ("custom_cat", "my_custom_slug")


def test_extract_merge_and_render_expanded_urls_preserves_raw_text() -> None:
    node = {
        "__typename": "Tweet",
        "rest_id": "777001",
        "core": {
            "user_results": {
                "result": {
                    "rest_id": "u1",
                    "core": {"screen_name": "alice_research", "name": "Alice"},
                }
            }
        },
        "legacy": {
            "id_str": "777001",
            "full_text": "check https://t.co/abc123 and https://t.co/xpost",
            "conversation_id_str": "777001",
            "entities": {
                "urls": [
                    {
                        "url": "https://t.co/abc123",
                        "expanded_url": "https://github.com/alice-dev/rag_bench",
                    },
                    {
                        "url": "https://t.co/xpost",
                        "expanded_url": "https://x.com/alice_research/status/123",
                    },
                ]
            },
        },
        "details": {
            "entities": {
                "urls": [
                    {
                        "url": "https://t.co/det1",
                        "expanded_url": "https://research.example.org/evals/",
                    }
                ]
            }
        },
        "note_tweet": {
            "note_tweet_results": {
                "result": {
                    "text": "long note https://t.co/note1",
                    "entity_set": {
                        "urls": [
                            {
                                "url": "https://t.co/note1",
                                "expanded_url": "https://github.com/alice-dev/hybrid_index",
                            }
                        ]
                    },
                }
            }
        },
        "card": {
            "legacy": {
                "binding_values": [
                    {"key": "title", "value": {"string_value": "GitHub - alice-dev/rag_bench"}},
                    {"key": "card_url", "value": {"string_value": "https://t.co/abc123"}},
                    {"key": "vanity_url", "value": {"string_value": "https://github.com/alice-dev/rag_bench"}},
                ]
            }
        },
    }

    expanded, card_title, card_url = _extract_expanded_urls(node)
    assert expanded == [
        "https://github.com/alice-dev/rag_bench",
        "https://research.example.org/evals/",
        "https://github.com/alice-dev/hybrid_index",
    ]
    assert card_title == "GitHub - alice-dev/rag_bench"
    assert card_url == "https://t.co/abc123"

    item = parse_tweet_node(node)
    assert item is not None
    assert item.raw_text == "long note https://t.co/note1"
    assert item.metadata["expanded_urls"] == expanded

    incoming = _make_item(
        "x:777001",
        "alice_research",
        "short",
        expanded_urls=["https://github.com/alice-dev/reranker"],
    )
    _merge_intel_item(item, incoming)
    assert "https://github.com/alice-dev/reranker" in item.metadata["expanded_urls"]
    assert item.raw_text == "long note https://t.co/note1"

    rendered = _format_item_block(item)
    assert "**External Links**:" in rendered
    assert "https://github.com/alice-dev/rag_bench" in rendered
    assert "**Card Title**: GitHub - alice-dev/rag_bench" in rendered


def test_detect_github_owner_filters_non_author_and_reserved() -> None:
    items = [
        _make_item(
            "x:1",
            "OtherGuy",
            "Check https://github.com/SomeoneElse/bot",
            expanded_urls=["https://github.com/SomeoneElse/bot"],
        ),
        _make_item(
            "x:2",
            "alice_research",
            "Explore https://t.co/1 and https://t.co/2",
            expanded_urls=[
                "https://github.com/trending",
                "https://github.com/features/actions",
                "https://github.com/alice-dev/rag_bench",
            ],
        ),
        _make_item(
            "x:3",
            "alice_research",
            "Index repo https://github.com/alice-dev/hybrid_index",
        ),
        _make_item(
            "x:4",
            "alice_research",
            "Also look at https://github.com/OtherOrg/lib",
        ),
    ]
    assert detect_github_owner(items, "alice_research") == "alice-dev"
    assert detect_github_owner(items, "NoLinksUser") is None


def test_build_github_ecosystem_corpus_uses_raw_and_enforces_cap(tmp_path: Path) -> None:
    raw_requests: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://api.github.com/users/alice-dev":
            return httpx.Response(
                200,
                json={
                    "login": "alice-dev",
                    "name": "Alice",
                    "company": "Example Lab",
                    "public_repos": 2,
                    "followers": 36,
                    "following": 24,
                },
            )
        if url.startswith("https://api.github.com/users/alice-dev/repos"):
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "hybrid_index",
                        "language": "Rust",
                        "stargazers_count": 12,
                        "forks_count": 1,
                        "fork": False,
                        "default_branch": "main",
                        "updated_at": "2026-12-10T10:00:00Z",
                        "description": "Hybrid BM25 and dense retrieval",
                        "html_url": "https://github.com/alice-dev/hybrid_index",
                    },
                    {
                        "name": "forked_tokio",
                        "language": "Rust",
                        "stargazers_count": 0,
                        "forks_count": 0,
                        "fork": True,
                        "default_branch": "master",
                        "updated_at": "2026-12-01T00:00:00Z",
                        "description": "Forked",
                        "html_url": "https://github.com/alice-dev/forked_tokio",
                    },
                ],
            )
        if url == "https://api.github.com/repos/alice-dev/hybrid_index/git/trees/main?recursive=1":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"type": "blob", "path": "README.md"},
                        {"type": "blob", "path": "Cargo.toml"},
                        {"type": "blob", "path": "Cargo.lock"},
                        {"type": "blob", "path": "config.toml.example"},
                        {"type": "blob", "path": "specs/big_spec.md"},
                    ]
                },
            )
        if url.startswith("https://raw.githubusercontent.com/alice-dev/hybrid_index/main/"):
            raw_requests.append(url)
            if url.endswith("README.md"):
                return httpx.Response(200, text="# Hybrid Index\nFast BM25 + vector fusion.")
            if url.endswith("Cargo.toml"):
                return httpx.Response(200, text='[package]\nname = "hybrid_index"')
            if url.endswith("config.toml.example"):
                return httpx.Response(200, text="top_k = 10")
            if url.endswith("specs/big_spec.md"):
                return httpx.Response(200, text="X" * 10_000)
        return httpx.Response(404)

    out_file = tmp_path / "corpus.md"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = build_github_ecosystem_corpus(
            "alice-dev",
            out_file,
            x_handle="alice_research",
            display_name="Alice",
            max_total_bytes=4_000,
            client=client,
        )

    assert res["written"] is True
    assert res["gh_user"] == "alice-dev"
    assert res["non_fork_count"] == 1
    assert out_file.exists()
    assert out_file.stat().st_size <= 4_000
    text = out_file.read_text(encoding="utf-8")
    assert "Hybrid Index" in text
    assert "forked_tokio" not in text
    assert "Byte cap" in "; ".join(res["warnings"])
    assert all("Cargo.lock" not in u for u in raw_requests)

    # Graceful 403 handling
    def rate_limited_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "API rate limit exceeded"})

    with httpx.Client(transport=httpx.MockTransport(rate_limited_handler)) as client403:
        res403 = build_github_ecosystem_corpus(
            "alice-dev", tmp_path / "should_not_exist.md", x_handle="alice_research", client=client403
        )
    assert res403["written"] is False
    assert "403" in res403["warning"]


def test_format_grab_digest_is_compact_and_valid_json() -> None:
    payload = {
        "status": "OK",
        "handle": "alice_research",
        "display_name": "Alice",
        "category": "ai_research",
        "slug": "ai_ref_alice_research",
        "note": "AI eval | GitHub alice-dev",
        "x_batch_remote": "gdrive:Research_Cloud/05_Intel_Batches/2026-12-19_ai_ref_alice_research",
        "dossier_remote": "gdrive:Research_Cloud/06_Entity_Dossiers/x_alice_research.docx",
        "github_batch_remote": "gdrive:Research_Cloud/05_Intel_Batches/2026-12-19_ai_ref_alice_research_github",
        "counts": {
            "items": 121,
            "posts": 55,
            "replies": 66,
            "threads": 1,
            "media_total": 104,
            "media_downloaded": 104,
            "media_failed": 0,
            "requests_used": 12,
            "remote_objects": 106,
            "remote_bytes": 15334017,
        },
        "external_links": [f"https://example.com/{i}" for i in range(8)],
        "github_summary": {
            "gh_user": "alice-dev",
            "company": "Example Lab",
            "non_fork_count": 12,
            "top_repos": [
                {"name": f"repo_{i}", "language": "Rust", "stars": i * 10, "description": "Search infra"}
                for i in range(6)
            ],
        },
        "top_signals": [
            {"date": "2026-12-18", "type": "x_post", "score": 8.0, "snippet": f"Signal {i}"}
            for i in range(6)
        ],
        "local_paths": {
            "manifest": "data/staging/batch_manifest.md",
            "dossier": "data/entities/x_alice_research.md",
            "github_corpus": "data/staging/gh.md",
        },
        "warnings": ["sample warning"],
    }
    digest = format_grab_digest(payload, as_json=False)
    lines = digest.splitlines()
    assert lines[0] == "=== GRH_GRAB_DIGEST ==="
    assert lines[-1] == "=== END_GRH_GRAB_DIGEST ==="
    assert len(lines) <= 45

    raw_json = format_grab_digest(payload, as_json=True)
    parsed = json.loads(raw_json)
    assert parsed["handle"] == "alice_research"
    assert parsed["counts"]["items"] == 121


def test_infer_category_and_slug_with_declarative_grab_rules() -> None:
    grab_cfg = GrabConfig(
        default_category="general_notes",
        default_slug_prefix="gen_ref",
        category_rules=[
            GrabCategoryRule(
                pattern=r"\b(hardware|fpga|asic|gpu)\b",
                category="hardware_bench",
                slug_prefix="hw_ref",
            ),
            GrabCategoryRule(
                pattern=r"\b(bio|protein|genomics)\b",
                category="bio_eval",
                slug_prefix="bio_ref",
            ),
        ],
    )
    assert infer_category_and_slug("alice_hw", "FPGA latency bench", grab_cfg=grab_cfg) == (
        "hardware_bench",
        "hw_ref_alice_hw",
    )
    assert infer_category_and_slug("@bob_bio", "protein folding", grab_cfg=grab_cfg) == (
        "bio_eval",
        "bio_ref_bob_bio",
    )
    assert infer_category_and_slug("carol_misc", "reading list", grab_cfg=grab_cfg) == (
        "general_notes",
        "gen_ref_carol_misc",
    )
    assert infer_category_and_slug(
        "alice_hw", "reading list", category="hardware_bench", grab_cfg=grab_cfg
    ) == ("hardware_bench", "hw_ref_alice_hw")
    assert infer_category_and_slug(
        "dave_bio", "protein folding", slug="custom-batch", grab_cfg=grab_cfg
    ) == ("bio_eval", "custom_batch")


def test_resolve_profile_dir_and_config_env_override(tmp_path: Path, monkeypatch) -> None:
    custom_dir = tmp_path / "custom-profile"
    assert not custom_dir.exists()
    resolved = _resolve_profile_dir(str(custom_dir))
    assert resolved == custom_dir
    assert custom_dir.is_dir()

    monkeypatch.setenv("CDP_PROFILE_DIR", str(custom_dir))
    monkeypatch.delenv("GRH_CONFIG", raising=False)
    cfg = load_config(repo_root=tmp_path)
    assert cfg.x_cdp.cdp_profile_dir == str(custom_dir)
