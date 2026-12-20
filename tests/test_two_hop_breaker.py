"""Tests for 2-Hop orchestrator, Gate 0 filter, incremental cursor, hard stop, and 429 breaker."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from grh.collectors.base import RateLimitError
from grh.collectors.x_cdp import TwoHopOrchestrator
from grh.config import AppConfig, PathsConfig, PKMConfig, ScoringConfig, XCDPConfig
from grh.models import EngagementMetrics, EntityProfile, IntelItem
from grh.scoring.llm_scorer import LLMScorer
from grh.state import StateStore


def _make_item(
    tid: str,
    handle: str,
    text: str,
    *,
    parent_id: str | None = None,
    parent_handle: str | None = None,
    parent_text: str | None = None,
    thread_root_id: str | None = None,
    is_retweet: bool = False,
) -> IntelItem:
    return IntelItem(
        item_id=f"x:{tid}",
        source_type="x_reply" if parent_id else "x_post",
        platform="x",
        url=f"https://x.com/{handle}/status/{tid}",
        author_handle=handle,
        author_name=handle,
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_text=text,
        parent_id=f"x:{parent_id}" if parent_id and not parent_id.startswith("x:") else parent_id,
        parent_author_handle=parent_handle,
        parent_text=parent_text,
        thread_root_id=f"x:{thread_root_id}" if thread_root_id else f"x:{tid}",
        is_retweet=is_retweet,
        metrics=EngagementMetrics(likes=5),
    )


class FakeXFetcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.tweet_details: dict[str, list[IntelItem]] = {}
        self.user_tweets: dict[str, list[IntelItem]] = {}
        self.user_replies: dict[str, list[IntelItem]] = {}
        self.raise_429_on: set[str] = set()

    async def fetch_tweet_detail(self, tweet_url: str, max_replies: int):
        self.calls.append(("TweetDetail", tweet_url))
        for pat in self.raise_429_on:
            if pat in tweet_url:
                raise RateLimitError("429 simulated", url=tweet_url)
        return self.tweet_details.get(tweet_url, [])[: max_replies + 1], 1

    async def fetch_user_tweets(self, handle: str, max_tweets: int, since_id: str | None = None):
        self.calls.append(("UserTweets", f"{handle}:{since_id}"))
        if handle in self.raise_429_on:
            raise RateLimitError("429 simulated", url=f"https://x.com/{handle}")
        return self.user_tweets.get(handle, [])[:max_tweets], 1

    async def fetch_user_replies(self, handle: str, max_replies: int, since_id: str | None = None):
        self.calls.append(("UserTweetsAndReplies", f"{handle}:{since_id}"))
        if handle in self.raise_429_on:
            raise RateLimitError("429 simulated", url=f"https://x.com/{handle}/with_replies")
        return self.user_replies.get(handle, [])[:max_replies], 1


def _build_test_cfg(tmp_path: Path, **x_overrides) -> AppConfig:
    repo_root = Path(__file__).resolve().parents[1]
    return AppConfig(
        repo_root=repo_root,
        paths=PathsConfig(
            data_dir=str(tmp_path / "data"),
            state_db=str(tmp_path / "data" / "state.sqlite"),
            staging_dir=str(tmp_path / "data" / "staging"),
            entities_dir=str(tmp_path / "data" / "entities"),
            glossary_path=str(repo_root / "presets" / "quant_infra" / "synonym_glossary.yaml"),
        ),
        pkm=PKMConfig(root=str(tmp_path / "pkm")),
        x_cdp=XCDPConfig(**x_overrides),
        scoring=ScoringConfig(provider="none"),
    )


@pytest.mark.asyncio
async def test_gate0_skips_irrelevant_seed_without_expansion(tmp_path: Path) -> None:
    cfg = _build_test_cfg(tmp_path)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed = "https://x.com/random_user/status/101"
    fetcher.tweet_details[seed] = [
        _make_item("101", "random_user", "Just had coffee and watched a football match today!"),
        _make_item("102", "friend", "Nice weather outside!", parent_id="101", thread_root_id="101"),
    ]

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)
    res = await orch.collect_batch([seed], slug="irrelevant_test", max_hops=2)

    assert len(res.threads) == 1
    assert res.threads[0].status == "skipped_irrelevant"
    assert res.threads[0].candidate_handles == []
    assert res.entities == []
    assert fetcher.calls == [("TweetDetail", seed)]


@pytest.mark.asyncio
async def test_two_hop_hard_stop_and_candidate_limits(tmp_path: Path) -> None:
    cfg = _build_test_cfg(tmp_path, hop0_max_candidates_per_tweet=2, hop0_max_candidates_per_batch=3)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed = "https://x.com/root_quant/status/500"
    # Rich technical seed + 3 high-value commenters -> capped at 2 commenters + root_quant = 3 batch cap
    fetcher.tweet_details[seed] = [
        _make_item(
            "500",
            "root_quant",
            "Orderbook L2/L3 adverse selection and queue position decay on Polymarket CLOB at 150ms latency.",
        ),
        _make_item(
            "501",
            "c_alpha",
            "Your queue position assumption fails when Binance UM OFI spikes > 5 bps and toxic flow hits stale quotes within 20ms.",
            parent_id="500",
            thread_root_id="500",
        ),
        _make_item(
            "502",
            "c_beta",
            "We benchmarked Rust Tokio lock-free SPSC ring buffer and WebSocket multi-path coalescing cutting p99 latency by 45ms.",
            parent_id="500",
            thread_root_id="500",
        ),
        _make_item(
            "503",
            "c_gamma",
            "Also check funding rate basis carry slippage and walk-forward OOS backtest accounting parity across venues.",
            parent_id="500",
            thread_root_id="500",
        ),
    ]

    # Hop 1 timelines for selected candidates
    for idx, handle in enumerate(["c_alpha", "c_beta", "root_quant"], start=1):
        rt = _make_item(f"70{idx}", handle, "RT @someone: pure retweet", is_retweet=True)
        high_post = _make_item(
            f"80{idx}",
            handle,
            "Deep dive on adverse selection, VPIN toxicity, orderbook queue position, Rust lock-free ring buffer, "
            "Polymarket CLOB replay parity, and WebSocket p99 latency optimization across 5 venues (12ms vs 180ms).",
            parent_id=f"90{idx}",
            parent_handle="ext_op",
            parent_text="How do you measure live adverse selection vs backtest fill assumptions?",
        )
        fetcher.user_tweets[handle] = [rt]
        fetcher.user_replies[handle] = [high_post]

        # Hop 2 external parent threads (score >= 8.0 triggers Hop 2)
        h2_url = f"https://x.com/ext_op/status/90{idx}"
        fetcher.tweet_details[h2_url] = [
            _make_item(f"90{idx}", "ext_op", "How do you measure live adverse selection vs backtest fill assumptions?"),
            _make_item(
                f"95{idx}",
                "new_hop2_stranger",
                "Check L3 MBO queue priority, toxic flow adverse selection, Rust zero-copy SBE parsing, and clock skew.",
                parent_id=f"90{idx}",
                thread_root_id=f"90{idx}",
            ),
        ]

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)
    res = await orch.collect_batch([seed], slug="micro_test", max_hops=2)

    # Batch cap of 3 respected (no c_gamma)
    assert len(res.entities) <= 3
    assert "x:c_gamma" not in {e.entity_id for e in res.entities}

    # Retweets skipped in Hop 1
    assert all(not it.is_retweet for it in res.items)

    # Upstream parent_text preserved in Hop 1 reply
    hop1_items = [it for e in res.entities for it in e.items]
    assert any("How do you measure live adverse selection" in (it.parent_text or "") for it in hop1_items)

    # Depth == 2 hard stop: Hop 2 threads exist, emit ZERO candidate_handles, and never crawl new_hop2_stranger
    hop2_threads = [t for t in res.threads if t.hop_depth == 2]
    assert len(hop2_threads) >= 1
    assert all(t.candidate_handles == [] for t in hop2_threads)
    assert not any("new_hop2_stranger" in call[1] for call in fetcher.calls)


@pytest.mark.asyncio
async def test_incremental_7day_cursor_and_429_checkpoint(tmp_path: Path) -> None:
    cfg = _build_test_cfg(tmp_path, hop1_incremental_days=7)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    # Pre-seed an entity crawled 2 days ago with last_item_id=x:600
    recent_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    state.upsert_entity(
        EntityProfile(
            entity_id="x:recent_quant",
            handle="recent_quant",
            last_crawled_at=recent_ts,
            last_item_id="x:600",
        )
    )
    use_inc, cursor = state.should_incremental_crawl("x:recent_quant", within_days=7)
    assert use_inc is True and cursor == "x:600"

    # Profile seed triggers Hop 1 with since_id=x:600, then triggers 429 on second entity
    fetcher.user_tweets["recent_quant"] = [
        _make_item("599", "recent_quant", "Old post before cursor on adverse selection & OFI."),
        _make_item("605", "recent_quant", "New post on Polymarket CLOB adverse selection and queue position latency 10ms."),
    ]
    fetcher.user_replies["recent_quant"] = []
    fetcher.raise_429_on.add("blocked_quant")

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)
    res = await orch.collect_batch(
        ["https://x.com/recent_quant", "https://x.com/blocked_quant"],
        slug="inc_429",
        max_hops=1,
    )

    assert res.rate_limited is True
    assert any(c[1] == "recent_quant:x:600" for c in fetcher.calls)
    kept_ids = {it.item_id for it in res.items}
    assert "x:605" in kept_ids
    assert "x:599" not in kept_ids  # Filtered by incremental cursor


@pytest.mark.asyncio
async def test_global_max_requests_per_run_breaker(tmp_path: Path) -> None:
    cfg = _build_test_cfg(tmp_path, max_requests_per_run=1)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed1 = "https://x.com/a/status/10"
    seed2 = "https://x.com/b/status/20"
    fetcher.tweet_details[seed1] = [
        _make_item("10", "a", "Orderbook OFI adverse selection queue position latency.")
    ]
    fetcher.tweet_details[seed2] = [
        _make_item("20", "b", "Funding rate carry trade.")
    ]

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)
    res = await orch.collect_batch([seed1, seed2], slug="budget_cap", max_hops=2)

    assert res.requests_used == 1
    assert len(fetcher.calls) == 1
    assert any("max_requests_per_run" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_same_author_different_tweet_skips_author_hop1_and_expands_new_commenters(
    tmp_path: Path,
) -> None:
    cfg = _build_test_cfg(tmp_path, entity_skip_days=7, thread_skip_days=7)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed_a = "https://x.com/repeat_author/status/1000"
    seed_b = "https://x.com/repeat_author/status/2000"

    fetcher.tweet_details[seed_a] = [
        _make_item("1000", "repeat_author", "Orderbook L2 OFI and adverse selection study."),
        _make_item(
            "1001",
            "old_commenter",
            "Queue position and slippage decay on Polymarket CLOB.",
            parent_id="1000",
            thread_root_id="1000",
        ),
    ]
    fetcher.tweet_details[seed_b] = [
        _make_item("2000", "repeat_author", "Second post on Rust zero-copy ring buffer and SBE latency."),
        _make_item(
            "2001",
            "new_dev",
            "Check false sharing, cache line padding, and WebSocket multi-path coalescing p99 latency.",
            parent_id="2000",
            thread_root_id="2000",
        ),
    ]
    for h in ("repeat_author", "old_commenter", "new_dev"):
        fetcher.user_tweets[h] = [
            _make_item(f"70_{h}", h, f"{h} post on orderbook adverse selection and Rust lock-free latency.")
        ]
        fetcher.user_replies[h] = []

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)

    # Run 1: crawls seed_a + Hop 1 for repeat_author & old_commenter
    await orch.collect_batch([seed_a], slug="run_a", max_hops=1)
    assert any(c[0] == "UserTweets" and c[1].startswith("repeat_author:") for c in fetcher.calls)

    fetcher.calls.clear()

    # Run 2: DIFFERENT post seed_b by SAME repeat_author -> skips repeat_author Hop 1, crawls new_dev Hop 1!
    res_b = await orch.collect_batch([seed_b], slug="run_b", max_hops=1)
    assert ("TweetDetail", seed_b) in fetcher.calls
    assert any(c[0] == "UserTweets" and c[1].startswith("new_dev:") for c in fetcher.calls)
    assert not any(
        c[0] in {"UserTweets", "UserTweetsAndReplies"} and c[1].startswith("repeat_author:")
        for c in fetcher.calls
    )
    assert any("Skipped Hop 1 for @repeat_author" in w for w in res_b.warnings)


@pytest.mark.asyncio
async def test_same_tweet_same_depth_skips_completely_and_force_overrides(
    tmp_path: Path,
) -> None:
    cfg = _build_test_cfg(tmp_path, entity_skip_days=7, thread_skip_days=7)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed = "https://x.com/alpha_op/status/3000"
    fetcher.tweet_details[seed] = [
        _make_item("3000", "alpha_op", "Polymarket CLOB queue position and adverse selection toxicity.")
    ]
    fetcher.user_tweets["alpha_op"] = [
        _make_item("3001", "alpha_op", "Walk-forward OOS backtest accounting closure and funding carry.")
    ]
    fetcher.user_replies["alpha_op"] = []

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)

    await orch.collect_batch([seed], slug="first", max_hops=1)
    assert len(fetcher.calls) == 3

    fetcher.calls.clear()
    res_skip = await orch.collect_batch([seed], slug="second_dup", max_hops=1)
    assert fetcher.calls == []
    assert any("Skipped Hop 0" in w for w in res_skip.warnings)
    assert len(res_skip.threads) == 1

    # force=True bypasses both thread and entity cache
    res_force = await orch.collect_batch([seed], slug="third_force", max_hops=1, force=True)
    assert len(fetcher.calls) == 3
    assert res_force.requests_used == 3


@pytest.mark.asyncio
async def test_depth_upgrade_1_to_2_reuses_cached_hop0_hop1_and_runs_only_hop2(
    tmp_path: Path,
) -> None:
    cfg = _build_test_cfg(tmp_path, entity_skip_days=7, thread_skip_days=7)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed = "https://x.com/deep_op/status/4000"
    h2_url = "https://x.com/ext_h2/status/4900"

    fetcher.tweet_details[seed] = [
        _make_item("4000", "deep_op", "Orderbook L2/L3 adverse selection and queue position decay at 150ms.")
    ]
    fetcher.user_tweets["deep_op"] = []
    fetcher.user_replies["deep_op"] = [
        _make_item(
            "4100",
            "deep_op",
            "Deep analysis on adverse selection, VPIN toxicity, orderbook queue position, Rust lock-free ring buffer, "
            "Polymarket CLOB replay parity, and WebSocket p99 latency optimization (12ms vs 180ms).",
            parent_id="4900",
            parent_handle="ext_h2",
            parent_text="How do you measure live adverse selection vs backtest fill assumptions?",
        )
    ]
    fetcher.tweet_details[h2_url] = [
        _make_item("4900", "ext_h2", "How do you measure live adverse selection vs backtest fill assumptions?"),
        _make_item(
            "4901",
            "h2_commenter",
            "Check L3 MBO queue priority, toxic flow adverse selection, and Rust zero-copy SBE parsing.",
            parent_id="4900",
            thread_root_id="4900",
        ),
    ]

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)

    # Run 1 at max_hops=1
    res1 = await orch.collect_batch([seed], slug="hop1_first", max_hops=1)
    assert not any(t.hop_depth == 2 for t in res1.threads)

    fetcher.calls.clear()

    # Run 2 upgrades exact same seed from max_hops=1 -> max_hops=2
    res2 = await orch.collect_batch([seed], slug="hop2_upgrade", max_hops=2)
    assert ("TweetDetail", seed) not in fetcher.calls
    assert not any(c[0] in {"UserTweets", "UserTweetsAndReplies"} for c in fetcher.calls)
    assert fetcher.calls == [("TweetDetail", h2_url)]
    assert any(t.hop_depth == 2 for t in res2.threads)
    assert any("Reused cached Hop 0" in w for w in res2.warnings)

    fetcher.calls.clear()

    # Run 3 at max_hops=2 skips completely (0 requests)
    res3 = await orch.collect_batch([seed], slug="hop2_repeat", max_hops=2)
    assert fetcher.calls == []
    assert any("Skipped Hop 0" in w for w in res3.warnings)


@pytest.mark.asyncio
async def test_seed_authors_prioritized_over_early_commenters_at_batch_cap(
    tmp_path: Path,
) -> None:
    cfg = _build_test_cfg(
        tmp_path,
        hop0_max_candidates_per_tweet=3,
        hop0_max_candidates_per_batch=3,
    )
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)
    fetcher = FakeXFetcher()

    seed_1 = "https://x.com/author_one/status/5100"
    seed_2 = "https://x.com/author_two/status/5200"

    fetcher.tweet_details[seed_1] = [
        _make_item("5100", "author_one", "Orderbook L2/L3 adverse selection and Polymarket CLOB queue position."),
        _make_item(
            "5101",
            "c1",
            "Adverse selection VPIN toxicity, orderbook queue position, Rust lock-free SPSC, Polymarket CLOB latency 12ms vs 180ms.",
            parent_id="5100",
            thread_root_id="5100",
        ),
        _make_item(
            "5102",
            "c2",
            "Orderbook OFI queue position decay on Binance UM and Polymarket CLOB p99 fill latency.",
            parent_id="5100",
            thread_root_id="5100",
        ),
        _make_item(
            "5103",
            "c3",
            "Slippage impact, maker taker queue priority, and WebSocket multi-path coalescing benchmark.",
            parent_id="5100",
            thread_root_id="5100",
        ),
    ]
    fetcher.tweet_details[seed_2] = [
        _make_item("5200", "author_two", "Walk-forward OOS backtest accounting parity and TWAP execution on PrivateLink."),
        _make_item(
            "5201",
            "c4",
            "Walk-forward backtest parity and WebSocket p99 cancel latency across PrivateLink.",
            parent_id="5200",
            thread_root_id="5200",
        ),
    ]

    for h in ("author_one", "author_two", "c1", "c2", "c3", "c4"):
        fetcher.user_tweets[h] = [
            _make_item(f"700_{h}", h, f"{h} Orderbook adverse selection VPIN Polymarket CLOB latency benchmark.")
        ]
        fetcher.user_replies[h] = []

    orch = TwoHopOrchestrator(cfg, state, scorer, fetcher=fetcher)
    res = await orch.collect_batch([seed_1, seed_2], slug="priority_cap_test", max_hops=1)

    entity_ids = {e.entity_id for e in res.entities}
    assert len(res.entities) == 3
    assert "x:author_one" in entity_ids
    assert "x:author_two" in entity_ids
    assert len(entity_ids & {"x:c1", "x:c2", "x:c3", "x:c4"}) == 1

    rec_1 = state.get_crawled_thread("x:5100")
    rec_2 = state.get_crawled_thread("x:5200")
    assert rec_1 is not None and rec_1["candidate_handles"][0] == "author_one"
    assert len(rec_1["candidate_handles"]) == 4
    assert rec_2 is not None and rec_2["candidate_handles"][0] == "author_two"
    assert len(rec_2["candidate_handles"]) == 2

