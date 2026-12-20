"""Bilingual EN <-> ZH BM25 + glossary-expanded retriever over read-only PKM index."""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

import yaml

from grh.config import AppConfig
from grh.models import PKMDocument, PKMMatch
from grh.pkm_bridge.guard import assert_read_only_pkm_path
from grh.pkm_bridge.indexer import _read_text_resilient

ASCII_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_\-\.]{1,}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
CLOUD_DOMAIN_PREFIXES: tuple[str, ...] = (
    "00_Index/",
    "01_Research/",
    "02_Engineering/",
    "03_Guru_Forensics/",
    "04_External_Library/",
    "05_Intel_Batches/",
    "06_Entity_Dossiers/",
    "07_Archive/",
    "08_Gemini_Workspace/",
)


def tokenize_mixed(text: str) -> list[str]:
    """Tokenize mixed English identifiers and Chinese n-grams without external models."""
    lower = text.lower()
    tokens: list[str] = ASCII_WORD_RE.findall(lower)
    for run in CJK_RUN_RE.findall(lower):
        if len(run) <= 4:
            tokens.append(run)
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])
        for i in range(len(run) - 2):
            tokens.append(run[i : i + 3])
    return tokens


class GlossaryIndex:
    """Bidirectional synonym expander loaded from config/synonym_glossary.yaml."""

    def __init__(self, glossary_path: Path | None) -> None:
        self.groups: list[dict] = []
        self.term_to_group_terms: dict[str, set[str]] = {}
        if glossary_path and Path(glossary_path).exists():
            data = yaml.safe_load(Path(glossary_path).read_text(encoding="utf-8")) or {}
            raw_groups = data.get("groups", [])
            if isinstance(raw_groups, list):
                self.groups = raw_groups

        for grp in self.groups:
            terms = [str(t).strip().lower() for t in grp.get("terms", []) if str(t).strip()]
            term_set = set(terms)
            for term in terms:
                existing = self.term_to_group_terms.setdefault(term, set())
                existing.update(term_set)

    def expand_query(self, query_text: str) -> tuple[list[str], list[str]]:
        """Return (expanded_query_tokens, matched_synonym_terms)."""
        q_lower = query_text.lower()
        base_tokens = tokenize_mixed(q_lower)
        expanded_terms: list[str] = []
        matched_phrases: list[str] = []

        for term, peers in self.term_to_group_terms.items():
            if len(term) >= 2 and term in q_lower:
                matched_phrases.append(term)
                for peer in peers:
                    expanded_terms.extend(tokenize_mixed(peer))

        combined = base_tokens + expanded_terms
        return combined, sorted(set(matched_phrases))


class PKMMatcher:
    """Weighted BM25 retriever with bilingual synonym expansion & baseline pinning."""

    def __init__(self, cfg: AppConfig, docs: list[PKMDocument]) -> None:
        self.cfg = cfg
        self.docs = docs
        self.glossary = GlossaryIndex(cfg.glossary_path)
        self._doc_term_freqs: list[Counter[str]] = []
        self._doc_lengths: list[int] = []
        self._df: Counter[str] = Counter()
        self._avgdl: float = 1.0
        self._build_index()

    def _build_index(self) -> None:
        total_len = 0
        for doc in self.docs:
            # Weighted representation by repeating high-value metadata tokens
            tf: Counter[str] = Counter()
            tag_tokens = tokenize_mixed(" ".join(doc.tags))
            title_tokens = tokenize_mixed(doc.title + " " + " ".join(doc.headings))
            cat_tokens = tokenize_mixed(doc.category + " " + doc.rel_path)
            sum_tokens = tokenize_mixed(doc.summary)

            for tok in tag_tokens:
                tf[tok] += 3
            for tok in title_tokens:
                tf[tok] += 2
            for tok in cat_tokens:
                tf[tok] += 2
            for tok in sum_tokens:
                tf[tok] += 1

            doc_len = sum(tf.values()) or 1
            self._doc_term_freqs.append(tf)
            self._doc_lengths.append(doc_len)
            total_len += doc_len
            for tok in tf:
                self._df[tok] += 1

        self._avgdl = (total_len / len(self.docs)) if self.docs else 1.0

    def _cloud_uri(self, rel_path: str) -> str:
        cloud_root_uri = f"{self.cfg.gdrive.remote}:{self.cfg.gdrive.cloud_root}"
        norm = rel_path.lstrip("/")
        if norm.startswith(CLOUD_DOMAIN_PREFIXES):
            return f"{cloud_root_uri}/{norm}"
        return f"{cloud_root_uri}/01_Research/{norm}"

    def match_query(
        self,
        query_text: str,
        top_k: int | None = None,
        baseline_rel_path: str | None = None,
    ) -> list[PKMMatch]:
        limit = top_k if top_k is not None else self.cfg.pkm.top_k_matches
        matches: list[PKMMatch] = []
        baseline_doc_rel: str | None = None

        if baseline_rel_path:
            baseline_match = self._load_baseline_match(baseline_rel_path)
            matches.append(baseline_match)
            baseline_doc_rel = baseline_match.document.rel_path

        query_tokens, matched_phrases = self.glossary.expand_query(query_text)
        query_tf = Counter(query_tokens)
        n_docs = len(self.docs)

        scored: list[tuple[float, int, list[str]]] = []
        k1 = 1.5
        b = 0.75

        for idx, doc in enumerate(self.docs):
            if baseline_doc_rel and doc.rel_path == baseline_doc_rel:
                continue
            tf = self._doc_term_freqs[idx]
            dl = self._doc_lengths[idx]
            score = 0.0
            hits: list[str] = []

            for tok, q_weight in query_tf.items():
                freq = tf.get(tok, 0)
                if freq <= 0:
                    continue
                df = self._df.get(tok, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = freq + k1 * (1.0 - b + b * (dl / self._avgdl))
                score += min(q_weight, 3) * idf * (freq * (k1 + 1.0)) / denom
                if len(hits) < 12 and tok not in hits:
                    hits.append(tok)

            # Bonus for configurable relevance marker in frontmatter
            rel_key = (self.cfg.pkm.relevance_field or "relevance").strip()
            if score > 0 and rel_key and str(doc.frontmatter.get(rel_key, "")).lower() == "high":
                score *= 1.12

            if score > 0:
                scored.append((score, idx, hits))

        scored.sort(key=lambda row: row[0], reverse=True)
        for score, idx, hits in scored[:limit]:
            doc = self.docs[idx]
            matches.append(
                PKMMatch(
                    document=doc,
                    score=round(score, 4),
                    matched_terms=sorted(set(hits + matched_phrases[:6]))[:12],
                    gdrive_mirror_path=self._cloud_uri(doc.rel_path),
                    is_baseline=False,
                )
            )

        return matches

    def _load_baseline_match(self, baseline_rel_path: str) -> PKMMatch:
        raw_p = Path(baseline_rel_path)
        cache_dir = self.cfg.cloud_cache_dir_path.resolve()
        resolved: Path | None = None
        rel_posix: str = raw_p.as_posix().lstrip("/")

        if not raw_p.is_absolute():
            cache_candidate = (cache_dir / raw_p).resolve()
            if cache_candidate.is_relative_to(cache_dir) and cache_candidate.is_file():
                resolved = cache_candidate
                rel_posix = resolved.relative_to(cache_dir).as_posix()

        if resolved is None:
            resources_dir = assert_read_only_pkm_path(
                self.cfg.pkm_root_path / self.cfg.pkm.resources_subdir,
                self.cfg.pkm_root_path,
                allowed_subdirs=(self.cfg.pkm.resources_subdir,),
            )
            candidate = raw_p if raw_p.is_absolute() else (resources_dir / raw_p)
            resolved = assert_read_only_pkm_path(
                candidate,
                self.cfg.pkm_root_path,
                allowed_subdirs=(self.cfg.pkm.resources_subdir,),
            )
            if not resolved.exists():
                raise FileNotFoundError(f"Baseline PKM note not found: {resolved}")
            rel_posix = resolved.relative_to(resources_dir).as_posix()

        full_text = _read_text_resilient(resolved)
        existing_doc = next((d for d in self.docs if d.rel_path == rel_posix), None)
        if existing_doc is None:
            existing_doc = PKMDocument(
                rel_path=rel_posix,
                category=rel_posix.split("/")[0] if "/" in rel_posix else "_root",
                title=resolved.stem,
                summary=full_text[: self.cfg.pkm.summary_chars],
                size_bytes=resolved.stat().st_size,
            )

        return PKMMatch(
            document=existing_doc,
            score=999.0,
            matched_terms=["baseline"],
            gdrive_mirror_path=self._cloud_uri(rel_posix),
            is_baseline=True,
            inline_full_text=full_text,
        )
