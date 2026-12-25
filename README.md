<div align="center">
  <h1>gdrive-research-hub (<code>grh</code>)</h1>
  <p><strong>Zero-API-cost personal research hub: curate local PKM notes and multi-source intel into lossless Google Docs + original media on Google Drive for Gemini App and NotebookLM co-research.</strong></p>
  <p>
    <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md"><strong>简体中文</strong></a>
  </p>
  <p>
    <a href="https://github.com/deuxmille/gdrive-research-hub/actions/workflows/ci.yml"><img src="https://github.com/deuxmille/gdrive-research-hub/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-248a3d.svg" alt="MIT License" /></a>
    <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab.svg" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/Default_API_Cost-%240-0071e3.svg" alt="Zero API Cost" />
    <a href="https://afdian.com/a/deuxmille"><img src="https://img.shields.io/badge/Afdian_%E7%88%B1%E5%8F%91%E7%94%B5-deuxmille-946ce6.svg" alt="Afdian" /></a>
  </p>
</div>

*Named `grh` — a quiet nod to the Grand Riemann Hypothesis: unifying scattered research signals into one structured cloud workspace.*

---

## Why `grh`?

Most AI knowledge-base projects either charge per-token API fees to run RAG over your notes or leave messy raw `.md` files in cloud folders where Gemini App and NotebookLM struggle to cite them reliably.

`grh` bridges the gap between **local-first PKM (Obsidian / Markdown)** and **subscription cloud reasoning (Gemini App / Deep Research / NotebookLM)**:

1. **Zero API Cost by Default (`--no-llm`)** — Deterministic noise filtering, bilingual (`EN <-> ZH`) BM25 + synonym-glossary matching, and batch compilation run 100% locally. Heavy cross-document synthesis stays inside your existing Gemini App / NotebookLM subscription. Optional structured JSON LLM scoring (`--use-llm`) is available for OpenAI-compatible or Gemini endpoints.
2. **HTML -> Native Google Docs + Auto-Splitting** — Uses `rclone` to render Markdown (YAML frontmatter, GFM tables, code blocks) into clean HTML and import it as native Google Docs (`00_Index/`, `05_Intel_Batches/`, `06_Entity_Dossiers/`). Documents exceeding Google Docs conversion limits (default `900 KB`) are automatically split into navigable `_part1..N` volumes.
3. **Dual-Track Lossless Media** — Extracts original high-resolution images (`name=orig` on X, zero re-encoding/resizing) and delivers them on two tracks: clear inline previews inside Google Docs for human reading, plus raw untouched binaries inside a sibling `media/` folder for multimodal AI inspection.
4. **Strict Read-Only PKM + DLP Gate + Non-Overwriting Pull** — Your vault's `05_Resources`, `00_Meta`, and `02_Daily` directories are strictly read-only. Before anything leaves disk, `grh cloud sync` enforces a declarative `forbidden_sources` guard and scans staged files for secrets/keys. Finished cloud reports flow back exclusively into `01_Inbox/` via exclusive creation (`open("x")`) with timestamped collision suffixes.
5. **Domain-Agnostic with Pluggable Presets** — Ships with a general AI / systems / data-methods glossary (`config/synonym_glossary.example.yaml`) and declarative 9-domain taxonomy (`config/cloud_taxonomy.example.yaml`). Drop in domain packs under `presets/` (e.g., `presets/quant_infra/`).

---

## Architecture

```text
Multi-Source Collectors (doc_local [pypdf/md/txt] | web_article | github_ecosystem | optional x_cdp + media)
    │
    ▼  Canonical Schema: IntelItem + MediaAsset / IntelThread / EntityProfile (zero lossy compression)
Deterministic Rule Filter & Optional JSON Scorer (scoring/rule_filter.py -> --no-llm default)
    │
    ▼  Read-Only PKM Bridge (pkm_bridge/guard.py + indexer.py + bilingual BM25 matcher.py)
Batch Compiler & Entity Dossiers (bundler/compiler.py: >250KB auto-split + media/ + source_registry.csv)
    │
    ▼  DLP Gate & rclone Publisher (cloud_library.py + publisher/gdrive.py: HTML->GDoc + raw media/)
Google Drive (`${RCLONE_REMOTE}:Research_Cloud/`)
    ├── 00_Index/              # master_catalog (split GDocs) + taxonomy_map + source_registry (GSheet)
    ├── 01_Research/           # Core research notes curated from local PKM
    ├── 02_Engineering/        # Engineering specs, benchmarks, architecture notes
    ├── 03_Case_Studies/       # Deep-dive analyses & forensics reports
    ├── 04_External_Library/   # External clippings & curated references
    ├── 05_Intel_Batches/      # <YYYY-MM-DD>_<slug>/00_BATCH_BUNDLE(_partN) + batch_manifest + media/
    ├── 06_Entity_Dossiers/    # Incremental per-author dossiers + media/
    ├── 07_Archive/            # Historical reports & archived sessions
    └── 08_Gemini_Workspace/   # Reports produced in Gemini App -> `grh pull` -> 01_Inbox/
```

---

## Quickstart

### Requirements

- Python **3.11+** (tested on **3.12**) and [`uv`](https://docs.astral.sh/uv/)
- [`rclone`](https://rclone.org/) configured with a Google Drive remote (keep `rclone.conf` **outside** this repository)
- Optional: Chrome or Edge for `web_article` fallback or optional `x_cdp` collection

### 1. Install

```bash
git clone https://github.com/deuxmille/gdrive-research-hub.git
cd gdrive-research-hub
uv sync
```

### 2. Configure Environment & Private Configs

Copy the templates (all real config files are `.gitignore`d):

```powershell
# PowerShell (macOS/Linux: use export instead of $env:)
$env:RCLONE_CONFIG = "/path/outside/repo/rclone.conf"
$env:RCLONE_REMOTE = "gdrive"
$env:PKM_ROOT      = "/path/to/your/obsidian-vault"
```

Customize your local rules:
- `config/config.yaml` (from `config/config.example.yaml`)
- `config/cloud_taxonomy.yaml` (from `config/cloud_taxonomy.example.yaml`)
- `config/synonym_glossary.yaml` (from `config/synonym_glossary.example.yaml`, or copy `presets/quant_infra/synonym_glossary.yaml`)
- `config/watchlist.yaml` (from `config/watchlist.example.yaml`)

### 3. Verify Setup (`doctor`)

```bash
uv run grh doctor
```

Checks Python dependencies, PKM read-only boundary, `rclone` connectivity, optional CDP browser endpoint, and optional LLM API reachability.

### 4. Curate, DLP-Audit & Sync Local PKM to Google Drive (`cloud`)

```bash
# Preview curation mapping, forbidden-path guards, DLP scan, and legacy migrations (no remote writes)
uv run grh cloud sync --dry-run

# Run full sync + auto-split master_catalog & taxonomy_map Google Docs
uv run grh cloud sync

# Browse cloud tree, search bilingual cached index, or fetch any note on demand
uv run grh cloud tree 01_Research --max-depth 2
uv run grh cloud search "hybrid search"
uv run grh cloud fetch "01_Research/core/my_note.md"
```

### 5. Ingest Multi-Source Research Batches (`ingest`)

```bash
uv run grh ingest \
  --slug rag_reranking_study \
  --urls "https://blog.example.com/hybrid-search" "./papers/retrieval_eval.pdf" \
  --baseline "research/retrieval_baseline.md" \
  --max-hops 1
```

Zero-LLM rule scoring and lossless media downloads are enabled by default. Use `--use-llm` to enable structured JSON scoring, `--no-media` to skip media downloads, `--no-upload` for local staging only, or `--dry-run-hop0` to preview Hop-0 gating.

### 6. Optional X Watchlist & One-Shot Archive (`watchlist` / `grab`)

First launch an isolated browser profile (only needed once per session login):

```powershell
.\scripts\start_browser_cdp.ps1
```

Then manage watched authors and run incremental zero-LLM refreshes:

```bash
uv run grh watchlist add @alice_research @bob_systems --category ai_research --priority high --note "Core benchmarks"
uv run grh watchlist list
uv run grh watchlist refresh --no-llm --max-hops 1

# One-shot archive (account + replies + Hop-2 context + lossless media + linked GitHub repos)
uv run grh grab https://x.com/alice_research --note "AI eval"
```

PowerShell shorthand:

```powershell
pwsh -NoProfile -File .\scripts\xgrab.ps1 https://x.com/alice_research "AI eval" --json-digest
```

### 7. Pull Finished Cloud Reports Safely Back to Local Inbox (`pull`)

```bash
# Preview new reports in 08_Gemini_Workspace/
uv run grh pull --dry-run

# Pull with YAML frontmatter into ${PKM_ROOT}/01_Inbox/ (never overwrites existing notes)
uv run grh pull --source-batch "2026-12-20_rag_reranking_study"
```

---

## Domain Presets

`grh` is domain-agnostic out of the box. See [`presets/quant_infra/`](presets/quant_infra/README.md) for a sample 42-group bilingual (`EN <-> ZH`) quantitative trading & low-latency systems glossary that can be plugged into `paths.glossary_path`.

---

## Testing

```bash
uv run pytest -v
```

All tests use isolated temporary directories (`tmp_path`) and synthetic fixtures—no real vault, browser session, or network credentials are required.

---

## Disclaimer & Compliance

- **Optional X/Twitter CDP Collector**: The `x_cdp`, `watchlist`, and `grab` commands automate collection through a user-owned, locally authenticated isolated Chrome/Edge profile solely for personal research archiving. Automated access may conflict with a platform's Terms of Service or trigger rate limits / account restrictions. You assume full responsibility for how you use this tool, complying with applicable laws and platform policies, and respecting third-party copyrights.
- **No Redistribution**: Do not redistribute scraped third-party posts, articles, or media.
- **No Warranty**: Provided "as is" under the MIT License without warranty of any kind.

---

## License

[MIT](LICENSE) — all runtime dependencies use permissive licenses (MIT, BSD, Apache-2.0, MPL-2.0). PDF extraction uses BSD-3-Clause `pypdf` (no GPL/AGPL dependencies).

---

## More Open-Source Projects by `deuxmille`

- **[`fotoshelf-core`](https://github.com/deuxmille/fotoshelf-core)** *(Rust, MIT)* — Pure-Rust, zero-network, copy-only photo & video organizer engine with SHA-256 dedup, 29,078 offline cities, and NTFS/APFS hardlinks.
- **[`grepos`](https://github.com/deuxmille/grepos)** *(Node.js, MIT)* — Zero-server `.mailbox/` workflow CLI, native Antigravity hooks, Sidecar auto-wakeup, and `ProgressGate` for multi-repo Gemini Desktop + Antigravity orchestration.

<!-- AFDIAN_SUPPORT:START:en -->
---

## Support & Creator (爱发电)

[![Afdian 爱发电](https://img.shields.io/badge/Afdian_%E7%88%B1%E5%8F%91%E7%94%B5-deuxmille-946ce6?style=for-the-badge)](https://afdian.com/a/deuxmille)

If you find this project helpful, you can support ongoing development ("buy me some token") via **Afdian (爱发电 · WeChat Pay / Alipay)**:

- **Afdian Creator Page (爱发电创作者主页)**: [https://afdian.com/a/deuxmille](https://afdian.com/a/deuxmille)
<!-- AFDIAN_SUPPORT:END:en -->
