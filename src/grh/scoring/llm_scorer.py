"""Lightweight structured JSON LLM scorer with deterministic rule fallback."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from grh.config import AppConfig
from grh.models import IntelItem, ScoreResult
from grh.scoring.rule_filter import load_glossary_bundle, rule_score_item

DEFAULT_ALLOWED_DOMAINS = {"ai_research", "systems_infra", "data_methods", "research", "engineering", "systems"}

SYSTEM_PROMPT = """You are a strict technical & research relevance classifier.
You MUST ONLY return valid JSON matching the requested schema. NEVER rewrite, summarize, or compress the original corpus.

Evaluate each item across the configured research domains (0 to 10 scale; >=6.0 keep, >=8.0 high-value signal):
1. AI & Applied Research (ai_research):
   Model architecture, inference optimization, retrieval/RAG, evaluation benchmarks, ablation studies, agent workflows.
2. Systems & Software Infrastructure (systems_infra):
   Rust / Python performance engineering, distributed systems, lock-free concurrency, storage engines, profiling, networking, security.
3. Data & Research Methods (data_methods):
   Experimental design, causal inference, time-series validation, data pipelines, information retrieval, knowledge graphs.

High-value author detection (`is_high_value_author`):
Ignore follower count completely. Flag `true` if the author/commenter identifies real failure boundaries,
exposes modeling or evaluation flaws, shares concrete engineering optimization details,
or asks sharp, non-trivial technical follow-up questions.

Return strictly JSON:
{
  "results": [
    {
      "item_id": "<exact item_id>",
      "score": <float 0.0..10.0>,
      "domains": ["<domain_name>"],
      "reason": "<brief 1-sentence justification>",
      "is_high_value_author": <true|false>,
      "author_signal_reason": "<brief reason if true else empty string>"
    }
  ]
}"""

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
ALLOWED_DOMAINS = DEFAULT_ALLOWED_DOMAINS


def _extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if fence := JSON_FENCE_RE.search(text):
        text = fence.group(1).strip()
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return {"results": parsed}
    if isinstance(parsed, dict):
        return parsed
    raise ValueError("LLM response JSON is not an object or list")


def _build_user_prompt(items: list[IntelItem]) -> str:
    payload_items = []
    for item in items:
        payload_items.append(
            {
                "item_id": item.item_id,
                "source_type": item.source_type,
                "author_handle": item.author_handle,
                "title": item.title,
                "parent_author_handle": item.parent_author_handle,
                "parent_text": item.parent_text,
                "quoted_text": item.quoted_text,
                "raw_text": item.raw_text,
            }
        )
    return (
        "Score the following items independently according to the 3 domains. "
        "Preserve exact `item_id` values.\n\n"
        + json.dumps({"items": payload_items}, ensure_ascii=False)
    )


class LLMScorer:
    """Batch structured JSON scorer supporting OpenAI-compatible, Gemini, and --no-llm modes."""

    def __init__(
        self,
        cfg: AppConfig,
        no_llm: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        bundle = load_glossary_bundle(cfg.glossary_path)
        self.glossary = bundle["groups"]
        self.off_topic_demote_terms = bundle["off_topic_demote_terms"]
        self.core_domain_terms = bundle["core_domain_terms"]
        glossary_domains = {
            str(g.get("domain", "")).strip() for g in self.glossary if g.get("domain")
        }
        self.allowed_domains = DEFAULT_ALLOWED_DOMAINS | glossary_domains
        self.system_prompt = (cfg.scoring.system_prompt or "").strip() or SYSTEM_PROMPT
        provider = cfg.scoring.provider.strip().lower()
        self.use_llm = (
            not no_llm
            and provider in {"openai_compatible", "gemini"}
            and bool(cfg.scoring.api_key.strip())
        )
        self.provider = provider
        self.transport = transport

    def _rule_score(self, item: IntelItem) -> ScoreResult:
        return rule_score_item(
            item,
            self.glossary,
            off_topic_demote_terms=self.off_topic_demote_terms,
            core_domain_terms=self.core_domain_terms,
        )

    async def score_items(self, items: list[IntelItem]) -> list[ScoreResult]:
        if not items:
            return []

        if not self.use_llm:
            results = [self._rule_score(item) for item in items]
            for item, res in zip(items, results):
                item.score_result = res
            return results

        batch_size = max(1, self.cfg.scoring.batch_size)
        scored_map: dict[str, ScoreResult] = {}

        async with httpx.AsyncClient(
            timeout=self.cfg.scoring.timeout_sec,
            transport=self.transport,
        ) as client:
            for idx in range(0, len(items), batch_size):
                batch = items[idx : idx + batch_size]
                try:
                    batch_scores = await self._score_batch_llm(client, batch)
                    for res in batch_scores:
                        scored_map[res.item_id] = res
                except Exception:
                    # Graceful fallback to rule scoring without losing items
                    for item in batch:
                        scored_map[item.item_id] = self._rule_score(item)

        final_results: list[ScoreResult] = []
        for item in items:
            res = scored_map.get(item.item_id) or self._rule_score(item)
            item.score_result = res
            final_results.append(res)
        return final_results

    async def _score_batch_llm(
        self, client: httpx.AsyncClient, batch: list[IntelItem]
    ) -> list[ScoreResult]:
        user_prompt = _build_user_prompt(batch)
        if self.provider == "gemini":
            raw_content = await self._call_gemini(client, user_prompt)
        else:
            raw_content = await self._call_openai_compatible(client, user_prompt)

        payload = _extract_json_payload(raw_content)
        entries = payload.get("results", [])
        if not isinstance(entries, list):
            raise ValueError("LLM JSON missing 'results' list")

        valid_ids = {item.item_id for item in batch}
        out: list[ScoreResult] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("item_id", "")).strip()
            if item_id not in valid_ids:
                continue
            raw_score = float(entry.get("score", 0.0))
            clamped_score = round(max(0.0, min(10.0, raw_score)), 2)
            raw_domains = entry.get("domains", [])
            domains = [
                str(d).strip()
                for d in (raw_domains if isinstance(raw_domains, list) else [])
                if str(d).strip() in self.allowed_domains
            ]
            out.append(
                ScoreResult(
                    item_id=item_id,
                    score=clamped_score,
                    domains=sorted(set(domains)),
                    reason=str(entry.get("reason", "")).strip(),
                    is_high_value_author=bool(entry.get("is_high_value_author", False)),
                    author_signal_reason=str(entry.get("author_signal_reason", "")).strip(),
                    scored_by=f"llm:{self.provider}",
                )
            )
        if not out:
            raise ValueError("LLM returned zero valid scored items")
        return out

    async def _call_openai_compatible(
        self, client: httpx.AsyncClient, user_prompt: str
    ) -> str:
        base_url = self.cfg.scoring.base_url.rstrip("/")
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.cfg.scoring.api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.cfg.scoring.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
        return str(data["choices"][0]["message"]["content"])

    async def _call_gemini(self, client: httpx.AsyncClient, user_prompt: str) -> str:
        base_url = self.cfg.scoring.base_url.rstrip("/")
        if "generativelanguage.googleapis.com" not in base_url:
            base_url = "https://generativelanguage.googleapis.com/v1beta"
        url = f"{base_url}/models/{self.cfg.scoring.model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.cfg.scoring.api_key,
        }
        body = {
            "systemInstruction": {"parts": [{"text": self.system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates", [])
        parts = candidates[0]["content"]["parts"]
        return str(parts[0]["text"])


async def check_llm_connectivity(
    cfg: AppConfig, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Check whether LLM API credentials are configured and endpoint is reachable."""
    provider = cfg.scoring.provider.strip().lower()
    if provider == "none":
        return {"ok": True, "mode": "rule_only", "detail": "LLM_PROVIDER=none"}
    if not cfg.scoring.api_key.strip():
        return {
            "ok": False,
            "mode": provider,
            "detail": "LLM_API_KEY not configured (will fall back to --no-llm rule scorer)",
        }

    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
            if provider == "gemini":
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models"
                    f"/{cfg.scoring.model}"
                )
                resp = await client.get(
                    url, headers={"x-goog-api-key": cfg.scoring.api_key}
                )
            else:
                url = f"{cfg.scoring.base_url.rstrip('/')}/models"
                resp = await client.get(
                    url, headers={"Authorization": f"Bearer {cfg.scoring.api_key}"}
                )
            if resp.status_code < 400:
                return {"ok": True, "mode": provider, "detail": f"HTTP {resp.status_code}"}
            return {"ok": False, "mode": provider, "detail": f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"ok": False, "mode": provider, "detail": type(exc).__name__}
