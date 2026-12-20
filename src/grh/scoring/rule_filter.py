"""Zero-token deterministic rule filter and fallback rule scorer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from grh.models import IntelItem, ScoreResult

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")
WHITESPACE_RE = re.compile(r"\s+")
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
ALPHA_NUM_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
TECHNICAL_METRIC_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:ms|us|µs|ns|bps|%|x|s|c|gb|mb|kb|qps|fps|tok/s|tokens/s|t/s)\b"
    r"|`[^`]+`"
    r"|\b(?:p99|p95|p50|rtt|throughput|latency|rust|tokio|sqlite|duckdb|parquet|bm25|rag|eval|ablation|wal)\b)",
    re.IGNORECASE,
)
QUANT_METRIC_RE = TECHNICAL_METRIC_RE

BOT_TRIGGER_RE = re.compile(
    r"@(?:grok|askperplexity|threadreaderapp|save_to_notion|readwise|remindme_ofthis)\b",
    re.IGNORECASE,
)

SPAM_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bgiveaway\b",
        r"\bairdrop\b",
        r"drop your wallet",
        r"\bdm me\b",
        r"join\s+(?:my|our)?\s*telegram",
        r"t\.me/[A-Za-z0-9_]+",
        r"\b100x\s+gem\b",
        r"follow\s*\+\s*rt",
        r"like\s*(?:and|&|\+)\s*rt",
        r"抽奖",
        r"喊单",
        r"私信领",
        r"免费带单",
        r"关注转发",
        r"评论区扣",
        r"加\s*(?:v|vx|微信)\s*领",
    )
]

FILLER_EXACT = {
    "gm",
    "gn",
    "lfg",
    "wagmi",
    "ngmi",
    "agreed",
    "agree",
    "this",
    "facts",
    "true",
    "nice",
    "awesome",
    "great",
    "great post",
    "great thread",
    "good thread",
    "thanks",
    "thank you",
    "ty",
    "bookmark",
    "bookmarked",
    "saved",
    "interesting",
    "100%",
    "same",
    "+1",
    "牛",
    "牛逼",
    "真牛",
    "厉害",
    "学到了",
    "学习了",
    "感谢分享",
    "谢谢分享",
    "收藏了",
    "mark",
    "马住",
    "蹲一个",
    "已收藏",
    "点赞",
}

FAILURE_CRITIQUE_MARKERS = (
    "fails when",
    "breaks down",
    "assumption",
    "bottleneck",
    "trade-off",
    "tradeoff",
    "ablation",
    "benchmark",
    "lookahead",
    "leakage",
    "adverse selection",
    "queue position",
    "slippage",
    "stale quote",
    "false sharing",
    "cache line",
    "backpressure",
    "reconcil",
    "race condition",
    "clock skew",
    "latency",
    "失效",
    "漏洞",
    "假设",
    "实测",
    "瓶颈",
    "消融",
    "滑点",
    "逆向选择",
    "队列",
    "微结构",
    "延迟",
    "对账",
    "重构",
    "压测",
)


def _compile_term_patterns(terms: list[str] | tuple[str, ...]) -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    for raw in terms:
        t = str(raw).strip().lower()
        if not t:
            continue
        if all(ord(ch) < 128 for ch in t):
            patterns.append(re.compile(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", re.IGNORECASE))
        else:
            patterns.append(re.compile(re.escape(t), re.IGNORECASE))
    return patterns


def _demotion_stats(
    text_lower: str,
    demote_terms: list[str] | tuple[str, ...] | None = None,
    core_terms: list[str] | tuple[str, ...] | None = None,
) -> tuple[int, int]:
    """Return (demote_hits, core_hits) for optional declarative off-topic demotion."""
    if not demote_terms:
        return 0, 0
    demote_hits = sum(1 for pat in _compile_term_patterns(demote_terms) if pat.search(text_lower))
    core_hits = (
        sum(1 for pat in _compile_term_patterns(core_terms) if pat.search(text_lower))
        if core_terms
        else 0
    )
    return demote_hits, core_hits


@dataclass(frozen=True)
class RuleFilterResult:
    passed: bool
    reason: str | None = None


def load_glossary_bundle(glossary_path: Path | None) -> dict[str, Any]:
    """Load glossary groups plus optional declarative off-topic demotion lists."""
    if not glossary_path or not Path(glossary_path).exists():
        return {"groups": [], "off_topic_demote_terms": [], "core_domain_terms": []}
    data = yaml.safe_load(Path(glossary_path).read_text(encoding="utf-8")) or {}
    groups = data.get("groups", [])
    demote = data.get("off_topic_demote_terms", [])
    core = data.get("core_domain_terms", [])
    return {
        "groups": groups if isinstance(groups, list) else [],
        "off_topic_demote_terms": demote if isinstance(demote, list) else [],
        "core_domain_terms": core if isinstance(core, list) else [],
    }


def load_glossary(glossary_path: Path | None) -> list[dict[str, Any]]:
    return load_glossary_bundle(glossary_path)["groups"]


def flatten_glossary_terms(glossary: list[dict[str, Any]]) -> set[str]:
    terms: set[str] = set()
    for grp in glossary:
        for t in grp.get("terms", []):
            norm = str(t).strip().lower()
            if norm:
                terms.add(norm)
    return terms


def _strip_noise_tokens(text: str) -> str:
    cleaned = URL_RE.sub(" ", text)
    cleaned = MENTION_RE.sub(" ", cleaned)
    return WHITESPACE_RE.sub(" ", cleaned).strip()


def filter_item(
    item: IntelItem,
    glossary_terms: set[str] | None = None,
    *,
    off_topic_demote_terms: list[str] | tuple[str, ...] | None = None,
    core_domain_terms: list[str] | tuple[str, ...] | None = None,
) -> RuleFilterResult:
    """Apply zero-token deterministic noise filtering without altering item.raw_text."""
    raw = item.raw_text or ""
    if item.is_retweet or raw.lstrip().startswith("RT @"):
        return RuleFilterResult(passed=False, reason="pure_retweet")

    has_media = bool(item.media)
    stripped_no_urls = URL_RE.sub(" ", raw).strip()
    meaningful = _strip_noise_tokens(raw)
    meaningful_lower = meaningful.lower()

    if BOT_TRIGGER_RE.search(stripped_no_urls) and len(meaningful) < 80:
        return RuleFilterResult(passed=False, reason="bot_trigger")

    for pattern in SPAM_PATTERNS:
        if pattern.search(raw):
            return RuleFilterResult(passed=False, reason="spam_shill")

    alnum_chars = ALPHA_NUM_RE.findall(meaningful)
    if not alnum_chars:
        if not has_media:
            return RuleFilterResult(passed=False, reason="empty_or_emoji_only")
        return RuleFilterResult(passed=True, reason=None)

    cjk_count = len(CJK_CHAR_RE.findall(meaningful))
    ascii_alnum = sum(1 for ch in alnum_chars if ord(ch) < 128)
    has_tech_metric = bool(TECHNICAL_METRIC_RE.search(raw))
    has_glossary_hit = False
    if glossary_terms:
        raw_lower = raw.lower()
        has_glossary_hit = any(term in raw_lower for term in glossary_terms)

    normalized_filler = meaningful_lower.strip(" .,!?:;~。，！？：；—-")
    if normalized_filler in FILLER_EXACT and not (has_glossary_hit or has_tech_metric or has_media):
        return RuleFilterResult(passed=False, reason="short_filler")

    is_too_short = (cjk_count < 10 and ascii_alnum < 18) and len(meaningful) < 28
    if is_too_short and not (has_glossary_hit or has_tech_metric or has_media):
        return RuleFilterResult(passed=False, reason="too_short_no_signal")

    demote_hits, core_hits = _demotion_stats(
        raw.lower(), off_topic_demote_terms, core_domain_terms
    )
    if demote_hits >= 3 and core_hits == 0:
        return RuleFilterResult(passed=False, reason="off_topic_demoted")

    return RuleFilterResult(passed=True, reason=None)


def rule_score_item(
    item: IntelItem,
    glossary: list[dict[str, Any]] | None = None,
    *,
    off_topic_demote_terms: list[str] | tuple[str, ...] | None = None,
    core_domain_terms: list[str] | tuple[str, ...] | None = None,
) -> ScoreResult:
    """Deterministic fallback scorer across the configured glossary domains."""
    alt_texts = [m.alt_text for m in item.media if m.alt_text]
    combined = "\n".join(
        part
        for part in (
            item.title,
            item.raw_text,
            item.parent_text or "",
            item.quoted_text or "",
            *alt_texts,
        )
        if part
    )
    combined_lower = combined.lower()
    raw_lower = (item.raw_text or "").lower()

    matched_domains: set[str] = set()
    matched_groups: list[str] = []
    for grp in glossary or []:
        grp_id = str(grp.get("id", ""))
        domain = str(grp.get("domain", "research"))
        terms = [str(t).strip().lower() for t in grp.get("terms", []) if str(t).strip()]
        if any(term in combined_lower for term in terms):
            matched_domains.add(domain)
            if grp_id:
                matched_groups.append(grp_id)

    # Base points from distinct glossary topic groups hit
    group_hits = len(matched_groups)
    score = 1.5 if group_hits == 0 else min(7.4, 2.6 + group_hits * 1.15)

    # Boost for direct hit in raw_text itself (not only parent context)
    direct_hits = 0
    for grp in glossary or []:
        terms = [str(t).strip().lower() for t in grp.get("terms", []) if str(t).strip()]
        if any(term in raw_lower for term in terms):
            direct_hits += 1
    if direct_hits >= 2:
        score += 0.7

    metric_hits = len(TECHNICAL_METRIC_RE.findall(item.raw_text or ""))
    if metric_hits >= 1:
        score += min(1.2, 0.45 * metric_hits)

    critique_hits = sum(1 for m in FAILURE_CRITIQUE_MARKERS if m in raw_lower)
    if critique_hits >= 1:
        score += min(1.4, 0.55 * critique_hits)

    raw_len = len(item.raw_text or "")
    if raw_len >= 1500:
        score += 1.2
    elif raw_len >= 600:
        score += 0.8
    elif raw_len >= 200:
        score += 0.4

    media_count = len(item.media)
    if media_count > 0:
        if group_hits >= 1 or metric_hits >= 1 or critique_hits >= 1:
            score += 0.7
        if item.hop_depth == 0:
            score = max(score, 5.0)

    final_score = round(max(0.0, min(10.0, score)), 2)
    is_high_val = final_score >= 7.0 or (critique_hits >= 2 and final_score >= 6.0)
    reason = (
        f"rule_score groups={','.join(matched_groups[:5]) or 'none'} "
        f"metrics={metric_hits} critiques={critique_hits}"
    )
    if media_count > 0:
        reason += f" media={media_count}"

    demote_hits, core_hits = _demotion_stats(
        combined_lower, off_topic_demote_terms, core_domain_terms
    )
    if demote_hits >= 2 and core_hits == 0:
        final_score = min(final_score, 2.5)
        is_high_val = False
        reason += " demoted=off_topic"

    author_reason = (
        "Technical critique/implementation depth detected via rule markers"
        if is_high_val
        else ""
    )

    return ScoreResult(
        item_id=item.item_id,
        score=final_score,
        domains=sorted(matched_domains),
        reason=reason,
        is_high_value_author=is_high_val,
        author_signal_reason=author_reason,
        scored_by="rule",
    )
