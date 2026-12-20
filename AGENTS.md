# AGENTS.md — `gdrive-research-hub` (`grh`) Engineering Guardrails

`gdrive-research-hub` (`grh`) is a local-first research ingestion, read-only PKM bridge, and Google Drive publisher for Gemini App & NotebookLM co-research (Python 3.11+ / `uv`).

All contributors and coding agents MUST adhere to these four engineering guardrails:

## 1. Strict Local PKM Read/Write Boundary

- Directories such as `05_Resources`, `00_Meta`, `02_Daily`, `.git`, and `.obsidian` inside `PKM_ROOT` are **strictly read-only**.
- Every read path check must go through `grh.pkm_bridge.guard.assert_read_only_pkm_path`.
- The **only** permitted write target inside `PKM_ROOT` is `${PKM_ROOT}/01_Inbox/` (configurable via `pkm.inbox_subdir`), invoked by `grh pull` via `safe_inbox_write` using exclusive file creation (`open("x")`) with automatic timestamp suffixes on name collisions. Overwriting existing notes is forbidden.
- Unit tests (`pytest`) MUST use `tmp_path` exclusively and never touch a real user vault.

## 2. Deterministic Collection (No Interactive Agent DOM Scraping)

- Web, local document, GitHub ecosystem, and optional X CDP collectors live in deterministic, testable Python modules under `src/grh/collectors/`.
- Optional X CDP collection connects strictly to an isolated local Chrome/Edge profile via `scripts/start_browser_cdp.ps1` and never prints, exports, or persists browser cookies or auth tokens.

## 3. Zero Lossy Compression of Raw Corpus

- External LLM APIs (`src/grh/scoring/llm_scorer.py`) are optional (`provider: none` by default) and strictly limited to structured JSON relevance scoring and tagging.
- Never use an LLM to rewrite, paraphrase, summarize, or truncate captured `raw_text`, `parent_text`, `quoted_text`, or original media assets.

## 4. Secrets Hygiene & Pre-Upload DLP Gate

- Never commit `.env`, `rclone.conf`, `config/config.yaml`, `config/watchlist.yaml`, `config/cloud_taxonomy.yaml`, `config/synonym_glossary.yaml`, or `data/`.
- `grh cloud sync` enforces `audit_staged_privacy()` before uploading and aborts with exit code 2 if potential credentials, private keys, or forbidden source paths are detected.
- Only permissive dependencies (MIT / BSD / Apache-2.0 / MPL-2.0) are permitted in `pyproject.toml`.
