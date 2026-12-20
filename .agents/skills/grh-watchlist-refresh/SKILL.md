---
name: grh-watchlist-refresh
description: >-
  Use this skill when the user asks to refresh, check updates for, add, remove,
  or periodically sync curated X watchlist authors, or run an incremental
  lossless-media push to Google Drive for Gemini App or NotebookLM analysis.
---

# X Watchlist Incremental Refresh (`gdrive-research-hub`)

Deterministic, zero-API-cost (`--no-llm`), lossless-media workflow to maintain a curated X author watchlist and incrementally sync new posts, replies, and original (`name=orig`) images to Google Drive for Gemini App and NotebookLM co-research.

> **Guardrails**: Always collect via deterministic Python Playwright `connect_over_cdp` on the isolated external Chrome/Edge profile (`scripts/start_browser_cdp.ps1`). Never print or persist browser cookies or `.env` secrets, and never truncate or re-encode original text or images.

---

## Step 1: Inspect or Manage the Watchlist (`config/watchlist.yaml`)

1. List watched authors and their SQLite incremental cursors (`last_crawled_at`, `last_item_id`):
   ```powershell
   uv run grh watchlist list
   ```
   Optional filters: `--category ai_research` or `--all` (include disabled entries).
2. Add or update authors (accepts `@handle`, bare handle, profile URL, or tweet URL):
   ```powershell
   uv run grh watchlist add @alice_research @bob_systems --category ai_research --priority high --note "Benchmarks & infra"
   ```
3. Remove authors when no longer needed:
   ```powershell
   uv run grh watchlist remove @alice_research
   ```

---

## Step 2: Pre-Flight Environment & CDP Check

1. Run `doctor`:
   ```powershell
   uv run grh doctor
   ```
2. Verify:
   - `PKM Read-Only Boundary` = `OK`
   - `rclone & GDrive Remote` = `OK`
   - `CDP Browser`: if `reachable=False`, start the isolated external CDP browser:
     ```powershell
     .\scripts\start_browser_cdp.ps1
     ```
     Then re-run `uv run grh doctor`. If `logged_in=False`, pause and ask the user to sign in inside the opened browser window.

---

## Step 3: Run Incremental Zero-LLM Lossless Refresh

```powershell
# Standard incremental refresh (Hop 1: author posts + /with_replies)
uv run grh watchlist refresh --no-llm --max-hops 1

# Optional filters / deeper Hop-2 expansion on >=8.0 signal parent threads
uv run grh watchlist refresh --category ai_research --max-hops 2 --no-llm

# Local dry check without uploading to Google Drive
uv run grh watchlist refresh --no-llm --no-upload
```

---

## Step 4: Verify Outputs & Report

1. Confirm whether new items were found:
   - If `No new items since last cursor.` is printed, report that all watched authors are already up to date with 0 empty batches uploaded.
   - Otherwise, verify in CLI output and `data/staging/<YYYY-MM-DD>_<slug>/`:
     - `00_BATCH_BUNDLE*.md` and `batch_manifest.md`
     - `media/` contains downloaded lossless PNG/JPG/WEBP originals (`failed == 0` ideally)
     - Uploaded targets under `gdrive:Research_Cloud/`:
       - `05_Intel_Batches/<batch_id>/` (native Google Docs with inline previews + `media/` originals)
       - `06_Entity_Dossiers/` (updated per-author cumulative Google Docs + `media/`)
2. Summarize batch ID, new items count per author, lossless media count, warnings (if any), and the Google Drive path ready for Gemini App / NotebookLM.
