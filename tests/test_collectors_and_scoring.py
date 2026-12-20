"""Tests for CollectorRouter, DocLocalCollector (pypdf), WebArticleCollector, rule_filter, and LLMScorer."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from grh.collectors.base import CollectorNotImplementedError, CollectorRouter
from grh.collectors.doc_local import DocLocalCollector
from grh.collectors.forum_thread import ForumThreadCollector
from grh.collectors.github_intel import GitHubIntelCollector
from grh.collectors.web_article import WebArticleCollector
from grh.collectors.x_cdp import XCDPCollector
from grh.config import AppConfig, PathsConfig, PKMConfig, ScoringConfig
from grh.models import IntelItem
from grh.scoring.llm_scorer import LLMScorer
from grh.scoring.rule_filter import (
    filter_item,
    flatten_glossary_terms,
    load_glossary,
    rule_score_item,
)
from grh.state import StateStore


def _write_minimal_two_page_pdf(path: Path, page_texts: list[str]) -> None:
    """Write a valid minimal PDF 1.4 file with plain ASCII Helvetica text streams (no external deps)."""
    def _esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font
    kids_refs = " ".join(f"{4 + i * 2} 0 R" for i in range(len(page_texts)))
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids_refs}] /Count {len(page_texts)} >>\nendobj\n".encode("ascii"))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for i, text in enumerate(page_texts):
        page_num = 4 + i * 2
        content_num = page_num + 1
        stream = f"BT /F1 12 Tf 72 720 Td ({_esc(text)}) Tj ET\n".encode("latin-1")
        objects.append(
            (
                f"{page_num} 0 obj\n"
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_num} 0 R >>\n"
                f"endobj\n"
            ).encode("ascii")
        )
        objects.append(
            f"{content_num} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(out))


def _cfg(tmp_path: Path, **scoring_overrides) -> AppConfig:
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
        scoring=ScoringConfig(**scoring_overrides),
    )


def test_collector_router_dispatches_all_source_types(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, provider="none")
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)

    router = CollectorRouter(
        [
            DocLocalCollector(),
            XCDPCollector(cfg, state=state, scorer=scorer),
            GitHubIntelCollector(),
            ForumThreadCollector(),
            WebArticleCollector(),
        ]
    )

    assert router.resolve(str(tmp_path / "paper.pdf")).name == "doc_local"
    assert router.resolve("notes/research.md").name == "doc_local"
    assert router.resolve("https://x.com/alice_research/status/12345").name == "x_cdp"
    assert router.resolve("https://github.com/org/repo/issues/42").name == "github_intel"
    assert router.resolve("https://news.ycombinator.com/item?id=123456").name == "forum_thread"
    assert router.resolve("https://www.reddit.com/r/MachineLearning/comments/abc/title").name == "forum_thread"
    assert router.resolve("https://example.substack.com/p/hybrid-search").name == "web_article"


@pytest.mark.asyncio
async def test_doc_local_collector_md_txt_and_pdf(tmp_path: Path) -> None:
    col = DocLocalCollector()

    md_path = tmp_path / "research.md"
    md_path.write_text("---\ntitle: Hybrid Retrieval Note\n---\n\nFull verbatim content here.", encoding="utf-8")
    res_md = await col.collect(str(md_path))
    assert res_md.items[0].title == "Hybrid Retrieval Note"
    assert "Full verbatim content here." in res_md.items[0].raw_text

    # Generate a minimal valid 2-page PDF without AGPL dependencies
    pdf_path = tmp_path / "retrieval_eval.pdf"
    _write_minimal_two_page_pdf(
        pdf_path,
        [
            "Page 1: Hybrid search combines BM25 and dense vectors.",
            "Page 2: Reranker latency is 12ms at p99.",
        ],
    )

    res_pdf = await col.collect(str(pdf_path))
    assert res_pdf.items[0].metadata["page_count"] == 2
    assert res_pdf.items[0].metadata["parser"] == "pypdf"
    assert "<!-- Page 1 -->" in res_pdf.items[0].raw_text
    assert "Hybrid search combines BM25" in res_pdf.items[0].raw_text
    assert "<!-- Page 2 -->" in res_pdf.items[0].raw_text
    assert "Reranker latency is 12ms" in res_pdf.items[0].raw_text


@pytest.mark.asyncio
async def test_web_article_httpx_and_playwright_fallback_and_skeletons(tmp_path: Path, monkeypatch) -> None:
    html_body = (
        "<html><head><title>Rust Ring Buffer Execution</title></head>"
        "<body><article><h1>Rust Ring Buffer Execution</h1>"
        "<p>" + ("Lock-free SPSC queues eliminate mutex contention in async pipelines. " * 8)
        + "</p></article></body></html>"
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=html_body))
    web_col = WebArticleCollector(transport=transport)
    res = await web_col.collect("https://blog.example.com/rust-ring-buffer")
    assert res.items[0].source_type == "web_article"
    assert "Lock-free SPSC queues" in res.items[0].raw_text

    # Simulate HTTP 403 triggering Playwright fallback
    blocked_transport = httpx.MockTransport(lambda req: httpx.Response(403, text="Forbidden"))

    async def fake_pw_fetch(url: str, cdp_endpoint: str | None = None) -> str:
        return html_body

    monkeypatch.setattr("grh.collectors.web_article._fetch_html_playwright", fake_pw_fetch)
    web_blocked = WebArticleCollector(transport=blocked_transport)
    res_pw = await web_blocked.collect("https://blog.example.com/protected")
    assert res_pw.items[0].metadata["used_playwright_fallback"] is True
    assert "Lock-free SPSC queues" in res_pw.items[0].raw_text

    # Phase 2 skeletons raise CollectorNotImplementedError
    with pytest.raises(CollectorNotImplementedError):
        await GitHubIntelCollector().collect("https://github.com/org/repo/issues/1")
    with pytest.raises(CollectorNotImplementedError):
        await ForumThreadCollector().collect("https://news.ycombinator.com/item?id=1")


def test_rule_filter_noise_vs_technical_signal(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    glossary = load_glossary(repo_root / "config" / "synonym_glossary.example.yaml")
    glossary_terms = flatten_glossary_terms(glossary)

    noise_samples = [
        IntelItem(item_id="x:1", source_type="x_reply", platform="x", url="u", raw_text="RT @someone: great post", is_retweet=True),
        IntelItem(item_id="x:2", source_type="x_reply", platform="x", url="u", raw_text="@grok summarize this"),
        IntelItem(item_id="x:3", source_type="x_reply", platform="x", url="u", raw_text="Free 100x gem giveaway! Drop your wallet!"),
        IntelItem(item_id="x:4", source_type="x_reply", platform="x", url="u", raw_text="🔥🔥🔥🚀🚀"),
        IntelItem(item_id="x:5", source_type="x_reply", platform="x", url="u", raw_text="牛逼"),
        IntelItem(item_id="x:6", source_type="x_reply", platform="x", url="u", raw_text="gm"),
    ]
    for sample in noise_samples:
        assert filter_item(sample, glossary_terms).passed is False

    # Short but technically dense reply MUST pass
    short_signal = IntelItem(
        item_id="x:7",
        source_type="x_reply",
        platform="x",
        url="u",
        raw_text="BM25 p99 is 15ms",
    )
    assert filter_item(short_signal, glossary_terms).passed is True

    # General AI/systems post MUST pass by default (no hardcoded demotion)
    ai_post = IntelItem(
        item_id="x:8",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text=(
            "Evaluating speculative decoding and KV cache quantization on a 30B model: "
            "259.2 tok/s throughput, 3354 t/s prefill, and ablation results showing 12ms p99 drop."
        ),
    )
    assert filter_item(ai_post, glossary_terms).passed is True
    assert rule_score_item(ai_post, glossary).score >= 6.0

    # Optional declarative demotion works when caller passes custom demote/core lists
    demote_terms = ["unboxing", "coupon", "flash sale"]
    core_terms = ["benchmark", "rag", "ablation"]
    promo_post = IntelItem(
        item_id="x:9",
        source_type="x_post",
        platform="x",
        url="u",
        raw_text="Watch my unboxing video with a coupon code for today's flash sale event! Very exciting deals.",
    )
    promo_filter = filter_item(
        promo_post,
        glossary_terms,
        off_topic_demote_terms=demote_terms,
        core_domain_terms=core_terms,
    )
    assert promo_filter.passed is False
    assert promo_filter.reason == "off_topic_demoted"
    promo_score = rule_score_item(
        promo_post,
        glossary,
        off_topic_demote_terms=demote_terms,
        core_domain_terms=core_terms,
    )
    assert promo_score.score <= 2.5
    assert "demoted=off_topic" in promo_score.reason


@pytest.mark.asyncio
async def test_llm_scorer_openai_gemini_and_fallback(tmp_path: Path) -> None:
    item = IntelItem(
        item_id="x:777",
        source_type="x_post",
        platform="x",
        url="https://x.com/u/status/777",
        raw_text="Exact verbatim text must never be compressed.",
    )

    # 1. OpenAI-compatible mock
    def oa_handler(req: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "results": [
                    {
                        "item_id": "x:777",
                        "score": 9.2,
                        "domains": ["ai_research", "systems_infra"],
                        "reason": "Direct retrieval latency benchmark",
                        "is_high_value_author": True,
                        "author_signal_reason": "Exposes bottleneck clearly",
                    }
                ]
            }
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    cfg_oa = _cfg(tmp_path, provider="openai_compatible", api_key="test-key")
    scorer_oa = LLMScorer(cfg_oa, transport=httpx.MockTransport(oa_handler))
    res_oa = await scorer_oa.score_items([item])
    assert res_oa[0].score == 9.2
    assert res_oa[0].scored_by == "llm:openai_compatible"
    assert res_oa[0].domains == ["ai_research", "systems_infra"]
    assert item.raw_text == "Exact verbatim text must never be compressed."

    # 2. Gemini mock
    def gem_handler(req: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "results": [
                    {
                        "item_id": "x:777",
                        "score": 8.4,
                        "domains": ["data_methods"],
                        "reason": "Strong OOS walk-forward critique",
                        "is_high_value_author": True,
                        "author_signal_reason": "Identifies leakage",
                    }
                ]
            }
        )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": content}]}}]},
        )

    cfg_gem = _cfg(tmp_path, provider="gemini", api_key="test-key", model="gemini-2.5-flash")
    scorer_gem = LLMScorer(cfg_gem, transport=httpx.MockTransport(gem_handler))
    res_gem = await scorer_gem.score_items([item])
    assert res_gem[0].score == 8.4
    assert res_gem[0].scored_by == "llm:gemini"

    # 3. Malformed response fallback to rule scorer without crashing
    bad_transport = httpx.MockTransport(lambda req: httpx.Response(500, text="Server error"))
    scorer_err = LLMScorer(cfg_oa, transport=bad_transport)
    res_fb = await scorer_err.score_items([item])
    assert res_fb[0].scored_by == "rule"
