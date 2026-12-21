"""Typer CLI entry point for gdrive-research-hub."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from grh.bundler.compiler import BatchCompiler
from grh.cloud_library import (
    audit_staged_privacy,
    load_cloud_taxonomy,
    materialize_stage_and_catalog,
    plan_cloud_stage,
)
from grh.collectors.base import CollectionResult, CollectorNotImplementedError, CollectorRouter
from grh.collectors.doc_local import DocLocalCollector
from grh.collectors.forum_thread import ForumThreadCollector
from grh.collectors.github_ecosystem import (
    build_github_ecosystem_corpus,
    detect_github_owner,
)
from grh.collectors.github_intel import GitHubIntelCollector
from grh.collectors.media import MediaDownloader
from grh.collectors.web_article import WebArticleCollector
from grh.collectors.x_cdp import (
    STATUS_URL_RE,
    TwoHopOrchestrator,
    XCDPCollector,
    check_cdp_status,
)
from grh.config import AppConfig, load_config, resolve_rclone_binary, resolve_rclone_config
from grh.grab import (
    ManagedCdpSession,
    build_top_signals,
    collect_unique_external_links,
    format_grab_digest,
    infer_category_and_slug,
)
from grh.local_overview import build_local_overview_markdown, build_unified_search_docs
from grh.models import EntityProfile, IntelItem, IntelThread, PKMDocument
from grh.pkm_bridge.guard import assert_read_only_pkm_path
from grh.pkm_bridge.indexer import PKMIndexer
from grh.pkm_bridge.matcher import PKMMatcher
from grh.publisher.gdrive import GDrivePublisher
from grh.scoring.llm_scorer import LLMScorer, check_llm_connectivity
from grh.scoring.rule_filter import filter_item, flatten_glossary_terms, load_glossary
from grh.state import StateStore
from grh.watchlist import (
    load_watchlist,
    normalize_x_handle,
    remove_watchlist_handles,
    upsert_watchlist_entries,
)

app = typer.Typer(
    name="grh",
    help="Zero-API-cost personal research hub: curate local PKM & multi-source intel into Google Docs + original media on Google Drive for Gemini App & NotebookLM.",
    no_args_is_help=True,
)
watchlist_app = typer.Typer(
    help="Manage curated X watchlist and run incremental refreshes.",
    no_args_is_help=True,
)
cloud_app = typer.Typer(
    help="Manage cloud-first research library sync, search, and on-demand fetch.",
    no_args_is_help=True,
)
app.add_typer(watchlist_app, name="watchlist")
app.add_typer(cloud_app, name="cloud")
console = Console()


def _load_seeds(urls: list[str], extra_urls: list[str], input_file: Optional[Path]) -> list[str]:
    seeds: list[str] = []
    for raw in list(urls) + list(extra_urls):
        cleaned = raw.strip()
        if cleaned and cleaned not in seeds:
            seeds.append(cleaned)
    if input_file:
        if not input_file.exists():
            raise typer.BadParameter(f"Seed input file not found: {input_file}")
        for line in input_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped not in seeds:
                seeds.append(stripped)
    return seeds


@app.command()
def doctor(
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Check Python deps, rclone connectivity, CDP 9222 login status, PKM boundary, and LLM API."""
    cfg = load_config(config_file)
    state = StateStore(cfg.state_db_path)
    pub = GDrivePublisher(cfg, state=state)

    table = Table(title="gdrive-research-hub Doctor Report")
    table.add_column("Check", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Detail")

    # 1. Core Python dependencies
    dep_ok = True
    dep_detail = "typer, pydantic, yaml, httpx, playwright, trafilatura, pypdf, markdown-it-py, bs4"
    try:
        import bs4  # noqa: F401
        import httpx  # noqa: F401
        import markdown_it  # noqa: F401
        import playwright  # noqa: F401
        import pypdf  # noqa: F401
        import trafilatura  # noqa: F401
    except Exception as exc:
        dep_ok = False
        dep_detail = f"Missing import: {exc}"
    table.add_row("Python Dependencies", "OK" if dep_ok else "FAIL", dep_detail)

    # 2. PKM Read-Only Boundary & Cloud Catalog Cache
    pkm_root = cfg.pkm_root_path
    cloud_cache_idx = PKMIndexer(cfg).cloud_index_cache_path
    try:
        res_dir = assert_read_only_pkm_path(
            pkm_root / cfg.pkm.resources_subdir,
            pkm_root,
            allowed_subdirs=(cfg.pkm.resources_subdir,),
        )
        inbox_dir = pkm_root / cfg.pkm.inbox_subdir
        if res_dir.exists():
            pkm_status = "OK"
            pkm_detail = f"resources={res_dir} (exists=True), inbox={inbox_dir} (exists={inbox_dir.exists()})"
        elif cloud_cache_idx.exists():
            pkm_status = "INFO"
            pkm_detail = f"Cloud-First mode (local {cfg.pkm.resources_subdir} retired; inbox={inbox_dir})"
        else:
            pkm_status = "WARN"
            pkm_detail = f"resources={res_dir} (exists=False), inbox={inbox_dir} (exists={inbox_dir.exists()})"
    except Exception as exc:
        pkm_status = "FAIL"
        pkm_detail = str(exc)
    table.add_row("PKM Read-Only Boundary", pkm_status, pkm_detail)

    cloud_count = 0
    if cloud_cache_idx.exists():
        try:
            cloud_count = len(json.loads(cloud_cache_idx.read_text(encoding="utf-8")))
        except Exception:
            cloud_count = 0
    tax_exists = cfg.taxonomy_file_path.exists()
    table.add_row(
        "Cloud Catalog Cache",
        "OK" if (cloud_count > 0 and tax_exists) else "WARN",
        f"taxonomy={cfg.taxonomy_file_path.name} (exists={tax_exists}), cached_docs={cloud_count}",
    )

    # 3. rclone binary & remote check
    caps = pub.probe_rclone_capabilities()
    rc_bin = resolve_rclone_binary(cfg)
    rc_cfg = resolve_rclone_config(cfg)
    rc_ok = bool(rc_bin) and caps.remote_configured
    rc_detail = (
        f"bin={caps.binary_path or 'not found'}, ver={caps.version_str}, "
        f"md_import={caps.supports_md_import}, config={'set' if rc_cfg else 'default/unset'}, "
        f"remote={cfg.gdrive.remote}:{cfg.gdrive.cloud_root} (found={caps.remote_configured}, remotes={caps.remotes})"
    )
    table.add_row("rclone & GDrive Remote", "OK" if rc_ok else "WARN", rc_detail)

    # 4. CDP status & X auth_token presence
    cdp_info = asyncio.run(check_cdp_status(cfg.x_cdp.cdp_endpoint))
    cdp_status = "OK" if (cdp_info["reachable"] and cdp_info["logged_in"]) else "WARN"
    cdp_ep = cdp_info.get("endpoint", cfg.x_cdp.cdp_endpoint)
    table.add_row(
        "CDP Browser",
        cdp_status,
        f"endpoint={cdp_ep}, reachable={cdp_info['reachable']}, "
        f"logged_in={cdp_info['logged_in']}, {cdp_info.get('detail', '')}",
    )

    # 5. LLM Scorer API connectivity
    llm_info = asyncio.run(check_llm_connectivity(cfg))
    table.add_row(
        "LLM Scorer API",
        "OK" if llm_info["ok"] else "WARN",
        f"provider={llm_info['mode']}, model={cfg.scoring.model}, {llm_info['detail']}",
    )

    console.print(table)


@cloud_app.command("sync")
def cloud_sync(
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan, DLP-audit, and preview legacy migration without writing to Drive."),
    skip_migrate: bool = typer.Option(False, "--skip-migrate", help="Skip legacy folder migration on Drive."),
    skip_catalog: bool = typer.Option(False, "--skip-catalog", help="Skip uploading master_catalog and taxonomy_map GDocs."),
    stage_dir: Optional[Path] = typer.Option(None, "--stage-dir", help="Override local staging directory (defaults to gdrive.stage_dir in config)."),
    keep_stage: bool = typer.Option(False, "--keep-stage", help="Keep local staging directory after upload."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Curate local PKM corpus, run DLP scan, migrate legacy Drive folders, and sync cloud research library."""
    cfg = load_config(config_file)
    taxonomy = load_cloud_taxonomy(cfg.taxonomy_file_path)
    plan = plan_cloud_stage(cfg.pkm_root_path, taxonomy)

    findings = audit_staged_privacy(plan.entries)
    if findings:
        console.print(f"[red]DLP ABORT: {len(findings)} privacy/secret finding(s) detected![/red]")
        ftab = Table(title="DLP Findings (Matched Text Redacted)")
        ftab.add_column("Cloud Target Path", style="red")
        ftab.add_column("Rule")
        ftab.add_column("Line", justify="right")
        for f in findings[:50]:
            ftab.add_row(f.cloud_rel_path, f.rule, str(f.line_no))
        console.print(ftab)
        raise typer.Exit(code=2)

    console.print(
        f"[green]Stage plan & DLP audit passed:[/green] {plan.total_files} files "
        f"({plan.total_md_files} .md), {plan.total_bytes / 1_048_576:.2f} MB, 0 DLP findings."
    )
    summary_table = Table(title=f"{cfg.gdrive.cloud_root} Staging Plan")
    summary_table.add_column("Cloud Domain", style="cyan")
    summary_table.add_column("Files", justify="right")
    summary_table.add_column("Markdown", justify="right")
    summary_table.add_column("Size (MB)", justify="right")
    for dom, stats in plan.domain_stats.items():
        summary_table.add_row(
            f"{dom}/",
            str(stats["files"]),
            str(stats["md_files"]),
            f"{stats['bytes'] / 1_048_576:.2f}",
        )
    console.print(summary_table)
    if plan.excluded_counts:
        console.print(f"  Excluded counts: {plan.excluded_counts}")

    state = StateStore(cfg.state_db_path)
    pub = GDrivePublisher(cfg, state=state)

    if dry_run:
        if not skip_migrate:
            mig = pub.migrate_legacy_cloud_layout(
                dry_run=True,
                migrations=taxonomy.legacy_migrations,
                remove_if_empty=taxonomy.legacy_remove_if_empty,
            )
            console.print(f"[yellow]Dry-run migration plan:[/yellow] {mig['actions']}")
        console.print("[yellow]Dry-run complete:[/yellow] no files staged or written to Drive.")
        return

    resolved_stage = (stage_dir or cfg.stage_dir_path).resolve()
    probe_parent = resolved_stage if resolved_stage.exists() else resolved_stage.parent
    while not probe_parent.exists() and probe_parent.parent != probe_parent:
        probe_parent = probe_parent.parent
    free_bytes = shutil.disk_usage(probe_parent).free
    if free_bytes < max(2 * plan.total_bytes, 500_000_000):
        raise RuntimeError(
            f"Insufficient free space on staging drive '{probe_parent}': {free_bytes / 1_048_576:.1f} MB free."
        )

    if not skip_migrate:
        mig = pub.migrate_legacy_cloud_layout(
            dry_run=False,
            migrations=taxonomy.legacy_migrations,
            remove_if_empty=taxonomy.legacy_remove_if_empty,
        )
        console.print(f"[green]Legacy Drive migration actions:[/green] {mig['actions']}")

    pub.ensure_cloud_layout()
    mat = materialize_stage_and_catalog(plan, resolved_stage, cfg, taxonomy)
    console.print(
        f"[green]Materialized local stage:[/green] {mat['stage_dir']} "
        f"({len(mat['docs'])} indexed notes)"
    )

    try:
        for dom in taxonomy.managed_sync_domains:
            dom_dir = Path(mat["stage_dir"]) / dom
            if not dom_dir.exists():
                continue
            console.print(f"[cyan]Syncing domain {dom}/ -> {pub.remote_root()}/{dom}...[/cyan]")
            pub.sync_cloud_domain(dom_dir, dom, dry_run=False)

        if not skip_catalog:
            cat_parts = pub.upload_markdown_as_gdoc(mat["master_catalog_path"], cfg.gdrive.index_dir)
            tax_parts = pub.upload_markdown_as_gdoc(mat["taxonomy_map_path"], cfg.gdrive.index_dir)
            pub.dedupe_folder(cfg.gdrive.index_dir)
            console.print(
                f"[green]Uploaded 00_Index GDocs:[/green] {', '.join(cat_parts + tax_parts)}"
            )

        # Post-upload verification per managed domain
        verify_table = Table(title="Post-Upload Cloud Verification")
        verify_table.add_column("Domain", style="cyan")
        verify_table.add_column("Local Staged", justify="right")
        verify_table.add_column("Remote Files", justify="right")
        verify_table.add_column("Status", style="bold")
        mismatch = False
        for dom in taxonomy.managed_sync_domains:
            expected_cnt = plan.domain_stats.get(dom, {}).get("files", 0)
            if expected_cnt == 0 and not (Path(mat["stage_dir"]) / dom).exists():
                continue
            remote_stats = pub.count_remote_domain_files(dom)
            ok = remote_stats["count"] == expected_cnt
            if not ok:
                mismatch = True
            verify_table.add_row(
                f"{dom}/",
                str(expected_cnt),
                str(remote_stats["count"]),
                "OK" if ok else "MISMATCH",
            )
        console.print(verify_table)
        if mismatch:
            console.print("[red]Post-upload file count mismatch detected![/red]")
            raise typer.Exit(code=1)

        state.record_sync(
            "cloud_sync",
            pub.remote_root(),
            "success",
            {
                "total_files": plan.total_files,
                "total_md_files": plan.total_md_files,
                "total_bytes": plan.total_bytes,
                "domains": plan.domain_stats,
            },
        )
        console.print("[green]cloud sync finished and verified 100%.[/green]")
    finally:
        if not keep_stage and Path(mat["stage_dir"]).exists():
            shutil.rmtree(mat["stage_dir"], ignore_errors=True)


@cloud_app.command("tree")
def cloud_tree(
    subpath: str = typer.Argument("", help="Optional subpath inside the configured cloud root."),
    max_depth: int = typer.Option(2, "--max-depth", min=1, max=6, help="Recursion depth."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """List directory tree inside the configured cloud root."""
    cfg = load_config(config_file)
    pub = GDrivePublisher(cfg)
    entries = pub.list_cloud_tree(subpath=subpath, max_depth=max_depth)
    table = Table(title=f"{cfg.gdrive.cloud_root} Tree ({subpath or '/'})")
    table.add_column("Path", style="cyan")
    table.add_column("Type")
    table.add_column("Size", justify="right")
    for e in sorted(entries, key=lambda x: str(x.get("Path") or x.get("Name") or "")):
        is_dir = bool(e.get("IsDir"))
        p = str(e.get("Path") or e.get("Name") or "")
        sz = "-" if is_dir else (
            "GDoc/Sheet" if int(e.get("Size") or 0) < 0 else f"{int(e.get('Size') or 0) / 1024:.1f} KB"
        )
        table.add_row(f"{p}/" if is_dir else p, "dir" if is_dir else "file", sz)
    console.print(table)


@cloud_app.command("search")
def cloud_search(
    query: str = typer.Argument(..., help="Bilingual EN/ZH search query."),
    top_k: int = typer.Option(10, "--top-k", min=1, max=50, help="Number of results to show."),
    scope: str = typer.Option(
        "all",
        "--scope",
        help="Search scope: all (catalog + local intel/dossiers/SQLite), catalog, or intel.",
    ),
    min_score: float = typer.Option(
        5.0,
        "--min-score",
        min=0.0,
        max=10.0,
        help="Minimum SQLite item score included when scope includes intel.",
    ),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Search Cloud Catalog + local intel batches, entity dossiers, and SQLite items with bilingual BM25."""
    cfg = load_config(config_file)
    try:
        docs = build_unified_search_docs(cfg, scope=scope, min_item_score=min_score)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    if not docs:
        console.print("[yellow]No indexed documents found for the requested scope.[/yellow]")
        return

    matcher = PKMMatcher(cfg, docs)
    matches = matcher.match_query(query, top_k=top_k)
    if not matches:
        console.print("[yellow]No matching documents found.[/yellow]")
        return

    table = Table(title=f"Unified Search Results for '{query}' (scope={scope})")
    table.add_column("Score", justify="right", style="green")
    table.add_column("Source", style="magenta")
    table.add_column("Cloud / Local Path", style="cyan")
    table.add_column("Title")
    table.add_column("Matched Terms")
    for m in matches:
        src = str(m.document.frontmatter.get("grh_source") or "catalog")
        table.add_row(
            f"{m.score:.2f}",
            src,
            m.document.rel_path,
            m.document.title[:65],
            ", ".join(m.matched_terms[:6]),
        )
    console.print(table)
    top_src = str(matches[0].document.frontmatter.get("grh_source") or "catalog")
    if top_src == "catalog":
        console.print(
            f'Fetch any cloud doc on demand with: [cyan]grh cloud fetch "{matches[0].document.rel_path}"[/cyan]'
        )
    elif matches[0].document.frontmatter.get("local_path"):
        console.print(
            f"Top local Markdown: [cyan]{matches[0].document.frontmatter['local_path']}[/cyan]"
        )
    elif matches[0].document.frontmatter.get("url"):
        console.print(
            f"Top item URL: [cyan]{matches[0].document.frontmatter['url']}[/cyan]"
        )


@cloud_app.command("overview")
def cloud_overview(
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Output Markdown path (defaults to <data_dir>/GRH_CLOUD_OVERVIEW.md).",
    ),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Generate a unified local Markdown overview dashboard of cloud catalog, batches, and dossiers."""
    cfg = load_config(config_file)
    out_path, counts = build_local_overview_markdown(cfg, output_path=output)
    table = Table(title=f"GRH Local Overview Generated: {out_path.name}")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", justify="right", style="green")
    for k, v in counts.items():
        table.add_row(k, str(v))
    console.print(table)
    console.print(f"[green]Overview written:[/green] {out_path}")


@cloud_app.command("fetch")
def cloud_fetch(
    remote_path: str = typer.Argument(..., help="Path relative to the configured cloud root."),
    dest: Optional[Path] = typer.Option(None, "--dest", help="Optional local target directory (defaults to data/cloud_cache/...)."),
    export_format: str = typer.Option("md", "--format", help="Export format if remote target is a native Google Doc."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Download a file or directory on-demand from Google Drive to local cache."""
    cfg = load_config(config_file)
    pub = GDrivePublisher(cfg)
    res = pub.fetch_cloud_path(remote_path, dest_dir=dest, export_format=export_format)
    console.print(
        f"[green]Fetched from cloud:[/green] {res['remote_path']} -> {res['local_path']}"
    )


@app.command("sync-pkm")
def sync_pkm(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview cloud sync without writing to Drive."),
    md_only: bool = typer.Option(False, "--md-only", help="[Deprecated] Retained for CLI compatibility."),
    skip_catalog_upload: bool = typer.Option(False, "--skip-catalog-upload", help="Skip uploading 00_Index GDocs."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """[Deprecated alias] Use `grh cloud sync` instead."""
    console.print("[yellow]`sync-pkm` is deprecated; delegating to `grh cloud sync`.[/yellow]")
    cloud_sync(
        dry_run=dry_run,
        skip_migrate=False,
        skip_catalog=skip_catalog_upload,
        stage_dir=None,
        keep_stage=False,
        config_file=config_file,
    )


def _finalize_and_publish_batch(
    *,
    cfg: AppConfig,
    state: StateStore,
    slug: str,
    seeds: list[str],
    all_threads: list[IntelThread],
    final_items: list[IntelItem],
    all_entities: list[EntityProfile],
    hop_stats: dict[str, object],
    all_warnings: list[str],
    baseline: str | None = None,
    download_media: bool = True,
    no_upload: bool = False,
) -> dict[str, object]:
    """Download lossless media, match PKM read-only, compile bundle, and publish to Drive."""
    media_stats = {"total": 0, "downloaded": 0, "cached": 0, "failed": 0}
    if download_media and cfg.x_cdp.download_media:
        media_targets: list[IntelItem] = list(final_items)
        seen_objs = {id(it) for it in media_targets}
        for th in all_threads:
            for th_it in [th.root_item] + list(th.items):
                if id(th_it) not in seen_objs:
                    media_targets.append(th_it)
                    seen_objs.add(id(th_it))
        if media_targets:
            media_stats = asyncio.run(MediaDownloader(cfg).download_items_media(media_targets))
            for it in media_targets:
                if it.media or it.parent_media:
                    state.upsert_item(it)

    # PKM Pre-matching (read-only)
    pkm_matches = []
    try:
        indexer = PKMIndexer(cfg)
        pkm_docs = indexer.load_cached_or_scan()
        query_corpus = "\n".join(
            [slug.replace("_", " ").replace("-", " ")]
            + [it.title for it in final_items if it.title]
            + [it.raw_text[:800] for it in final_items[:12]]
        )
        matcher = PKMMatcher(cfg, pkm_docs)
        pkm_matches = matcher.match_query(
            query_corpus, top_k=cfg.pkm.top_k_matches, baseline_rel_path=baseline
        )
    except Exception as exc:
        all_warnings.append(f"PKM matching skipped/failed: {exc}")

    compiler = BatchCompiler(cfg, state)
    compiled = compiler.compile_batch(
        slug=slug,
        seeds=seeds,
        threads=all_threads,
        items=final_items,
        entities=all_entities,
        pkm_matches=pkm_matches,
        hop_stats=hop_stats,
        warnings=all_warnings,
    )

    console.print(f"[green]Batch compiled locally:[/green] {compiled['batch_dir']}")
    console.print(f"  Bundle files : {[p.name for p in compiled['bundle_files']]}")
    if media_stats["total"] > 0 or compiled.get("media_files"):
        console.print(
            f"  Media files  : {len(compiled.get('media_files', []))} lossless assets "
            f"(downloaded={media_stats['downloaded']}, cached={media_stats['cached']}, failed={media_stats['failed']})"
        )
    console.print(
        f"  Items kept   : {len(final_items)} | Entities: {len(all_entities)} | PKM matches: {len(pkm_matches)}"
    )

    compiled["media_stats"] = media_stats
    if not no_upload:
        pub = GDrivePublisher(cfg, state=state)
        pub_res = pub.publish_batch(compiled)
        compiled["publish_result"] = pub_res
        console.print(
            f"[green]Uploaded to Google Drive:[/green] {pub_res['remote_dir']} "
            f"(media={pub_res.get('media_uploaded', 0)})"
        )
    else:
        console.print("[yellow]--no-upload set:[/yellow] skipped Google Drive projection.")

    try:
        overview_path, _ = build_local_overview_markdown(cfg)
        compiled["overview_path"] = str(overview_path)
    except Exception as exc:
        all_warnings.append(f"Local overview refresh skipped: {exc}")
        console.print(f"[yellow]Local overview refresh skipped:[/yellow] {exc}")

    return compiled


@app.command()
def ingest(
    slug: str = typer.Option(..., "--slug", help="Topic slug for this batch."),
    urls: list[str] = typer.Option([], "--urls", help="Seed URLs or local file paths."),
    extra_urls: list[str] = typer.Argument(None, help="Additional seed URLs/paths after --urls."),
    input_file: Optional[Path] = typer.Option(None, "--input-file", help="Text file with one seed per line."),
    baseline: Optional[str] = typer.Option(None, "--baseline", help="Relative path under 05_Resources to pin inline."),
    max_hops: int = typer.Option(2, "--max-hops", min=0, max=2, help="Max X expansion hops (0..2)."),
    dry_run_hop0: bool = typer.Option(False, "--dry-run-hop0", help="Stop after Hop 0 Gate evaluation."),
    force: bool = typer.Option(False, "--force", help="Bypass SQLite thread/entity cache and re-crawl from scratch."),
    refresh_entities: bool = typer.Option(False, "--refresh-entities", help="Force incremental since_id refresh on cached entities."),
    no_upload: bool = typer.Option(False, "--no-upload", help="Compile locally without uploading to Google Drive."),
    no_llm: bool = typer.Option(True, "--no-llm/--use-llm", help="Use deterministic rule scoring (default: True); pass --use-llm to enable LLM API scoring."),
    download_media: bool = typer.Option(True, "--download-media/--no-media", help="Download lossless original media for kept items."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Ingest mixed X URLs, web articles, and local PDF/MD files into PKM-linked Drive bundles."""
    cfg = load_config(config_file)
    seeds = _load_seeds(urls, extra_urls or [], input_file)
    if not seeds:
        raise typer.BadParameter("Provide at least one seed via --urls or --input-file.")

    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=no_llm)
    glossary_terms = flatten_glossary_terms(load_glossary(cfg.glossary_path))

    x_collector = XCDPCollector(cfg, state=state, scorer=scorer)
    router = CollectorRouter(
        [
            DocLocalCollector(),
            x_collector,
            GitHubIntelCollector(),
            ForumThreadCollector(),
            WebArticleCollector(cdp_endpoint=cfg.x_cdp.cdp_endpoint),
        ]
    )

    x_seeds: list[str] = []
    other_seeds: list[tuple[str, object]] = []
    for seed in seeds:
        col = router.resolve(seed)
        if col.name == "x_cdp":
            x_seeds.append(seed)
        else:
            other_seeds.append((seed, col))

    all_threads: list[IntelThread] = []
    all_items: list[IntelItem] = []
    all_entities: list[EntityProfile] = []
    all_warnings: list[str] = []
    total_requests = 0

    async def _run_pipeline() -> None:
        nonlocal total_requests
        if x_seeds:
            x_res: CollectionResult = await x_collector.orchestrator.collect_batch(
                seeds=x_seeds,
                slug=slug,
                max_hops=max_hops,
                dry_run_hop0=dry_run_hop0,
                force=force,
                refresh_entities=refresh_entities,
            )
            all_threads.extend(x_res.threads)
            all_items.extend(x_res.items)
            all_entities.extend(x_res.entities)
            all_warnings.extend(x_res.warnings)
            total_requests += x_res.requests_used

        for seed, col in other_seeds:
            try:
                res: CollectionResult = await col.collect(seed)  # type: ignore[attr-defined]
                total_requests += res.requests_used
                all_warnings.extend(res.warnings)
                kept_non_x = []
                for it in res.items:
                    if filter_item(it, glossary_terms).passed or it.source_type in {"web_article", "local_doc"}:
                        kept_non_x.append(it)
                await scorer.score_items(kept_non_x)
                for it in kept_non_x:
                    state.upsert_item(it)
                for th in res.threads:
                    th.max_score = max(
                        (it.score_result.score if it.score_result else 0.0) for it in th.items
                    ) if th.items else 0.0
                    all_threads.append(th)
                all_items.extend(kept_non_x)
            except CollectorNotImplementedError as exc:
                all_warnings.append(f"Skipped Phase-2 source {seed}: {exc}")
            except Exception as exc:
                all_warnings.append(f"Failed collecting {seed}: {exc}")

    asyncio.run(_run_pipeline())

    # Deduplicate collected items preserving order
    dedup_items: dict[str, IntelItem] = {}
    for it in all_items:
        dedup_items[it.item_id] = it
    final_items = list(dedup_items.values())

    _finalize_and_publish_batch(
        cfg=cfg,
        state=state,
        slug=slug,
        seeds=seeds,
        all_threads=all_threads,
        final_items=final_items,
        all_entities=all_entities,
        hop_stats={
            "max_hops_requested": max_hops,
            "dry_run_hop0": dry_run_hop0,
            "requests_used": total_requests,
        },
        all_warnings=all_warnings,
        baseline=baseline,
        download_media=download_media,
        no_upload=no_upload,
    )


@watchlist_app.command("list")
def watchlist_list(
    category: Optional[str] = typer.Option(None, "--category", help="Filter by category."),
    show_all: bool = typer.Option(False, "--all", help="Include disabled entries."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """List curated X watchlist authors and their incremental crawl cursors."""
    cfg = load_config(config_file)
    wl = load_watchlist(cfg.watchlist_file_path)
    state = StateStore(cfg.state_db_path)

    entries = [
        e
        for e in wl.authors
        if (show_all or e.enabled)
        and (not category or e.category.lower() == category.strip().lower())
    ]
    if not entries:
        console.print(
            f"[yellow]No matching watchlist authors found in {cfg.watchlist_file_path}.[/yellow] "
            "Add handles with: [cyan]grh watchlist add @handle[/cyan]"
        )
        return

    table = Table(title=f"X Watchlist ({cfg.watchlist_file_path})")
    table.add_column("Handle", style="cyan")
    table.add_column("Category")
    table.add_column("Priority")
    table.add_column("Max Hops", justify="right")
    table.add_column("Replies")
    table.add_column("Enabled")
    table.add_column("Last Crawled")
    table.add_column("Last Item ID")
    table.add_column("Note")

    for e in entries:
        ent = state.get_entity(f"x:{e.handle.lower()}")
        table.add_row(
            f"@{e.handle}",
            e.category,
            e.priority,
            str(e.max_hops),
            "yes" if e.include_replies else "no",
            "yes" if e.enabled else "no",
            (ent.last_crawled_at[:19] if ent and ent.last_crawled_at else "-"),
            (ent.last_item_id if ent and ent.last_item_id else "-"),
            e.note or "-",
        )
    console.print(table)


@watchlist_app.command("add")
def watchlist_add(
    targets: list[str] = typer.Argument(..., help="X handles or profile/tweet URLs."),
    category: str = typer.Option("research", "--category", help="Topic category tag."),
    priority: str = typer.Option("high", "--priority", help="Priority: high | normal | low."),
    max_hops: int = typer.Option(1, "--max-hops", min=1, max=2, help="Default hops (1 or 2)."),
    no_replies: bool = typer.Option(False, "--no-replies", help="Skip /with_replies timeline for added handles."),
    note: str = typer.Option("", "--note", help="Short note describing why this author is watched."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Add or update X authors in the curated watchlist."""
    prio_norm = priority.strip().lower()
    if prio_norm not in {"high", "normal", "low"}:
        raise typer.BadParameter("--priority must be one of: high, normal, low")

    cfg = load_config(config_file)
    try:
        _wl, added, updated = upsert_watchlist_entries(
            cfg.watchlist_file_path,
            targets,
            category=category.strip() or "research",
            priority=prio_norm,  # type: ignore[arg-type]
            max_hops=max_hops,
            include_replies=not no_replies,
            note=note.strip(),
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    console.print(f"[green]Watchlist saved:[/green] {cfg.watchlist_file_path}")
    if added:
        console.print(f"  Added  : {', '.join('@' + h for h in added)}")
    if updated:
        console.print(f"  Updated: {', '.join('@' + h for h in updated)}")


@watchlist_app.command("remove")
def watchlist_remove(
    targets: list[str] = typer.Argument(..., help="X handles or URLs to remove."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Remove authors from the curated watchlist."""
    cfg = load_config(config_file)
    try:
        _wl, removed = remove_watchlist_handles(cfg.watchlist_file_path, targets)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    if removed:
        console.print(f"[green]Removed from watchlist:[/green] {', '.join('@' + h for h in removed)}")
    else:
        console.print("[yellow]No matching handles found in watchlist.[/yellow]")


@watchlist_app.command("refresh")
def watchlist_refresh(
    slug: str = typer.Option("watchlist_refresh", "--slug", help="Batch slug for refreshed items."),
    category: Optional[str] = typer.Option(None, "--category", help="Only refresh authors in this category."),
    priority: Optional[str] = typer.Option(None, "--priority", help="Only refresh authors with this priority."),
    max_hops: int = typer.Option(1, "--max-hops", min=1, max=2, help="Refresh depth (1=timelines, 2=+high-score threads)."),
    max_tweets: int = typer.Option(30, "--max-tweets", min=1, max=200, help="Max posts fetched per author."),
    max_replies: int = typer.Option(40, "--max-replies", min=0, max=200, help="Max replies fetched per author."),
    min_keep_score: float = typer.Option(0.0, "--min-keep-score", min=0.0, max=10.0, help="Min score to keep non-spam posts (default 0.0 keeps all VIP posts/charts)."),
    no_llm: bool = typer.Option(True, "--no-llm/--use-llm", help="Use deterministic rule scoring (default: True); pass --use-llm to enable LLM API."),
    download_media: bool = typer.Option(True, "--download-media/--no-media", help="Download lossless original media."),
    no_upload: bool = typer.Option(False, "--no-upload", help="Compile locally without uploading to Google Drive."),
    force: bool = typer.Option(False, "--force", help="Ignore since_id cursors and re-crawl full author windows."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Incrementally refresh posts & lossless media for curated X VIP authors."""
    cfg = load_config(config_file)
    wl = load_watchlist(cfg.watchlist_file_path)
    selected = [
        e
        for e in wl.authors
        if e.enabled
        and (not category or e.category.lower() == category.strip().lower())
        and (not priority or e.priority.lower() == priority.strip().lower())
    ]
    if not selected:
        console.print(f"[yellow]No enabled watchlist authors matched in {cfg.watchlist_file_path}.[/yellow]")
        return

    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=no_llm)
    orch = TwoHopOrchestrator(cfg=cfg, state=state, scorer=scorer)

    seeds = [f"https://x.com/{e.handle}" for e in selected]
    include_replies_map = {e.handle.lower(): (e.include_replies and max_replies > 0) for e in selected}

    res: CollectionResult = asyncio.run(
        orch.collect_batch(
            seeds=seeds,
            slug=slug,
            max_hops=max_hops,
            force=force,
            refresh_entities=not force,
            min_keep_score_override=min_keep_score,
            max_candidates_override=max(cfg.x_cdp.hop0_max_candidates_per_batch, len(selected)),
            include_replies_by_handle=include_replies_map,
            max_tweets_override=max_tweets,
            max_replies_override=max_replies,
        )
    )

    if not res.items:
        console.print("[yellow]No new items since last cursor.[/yellow]")
        return

    _finalize_and_publish_batch(
        cfg=cfg,
        state=state,
        slug=slug,
        seeds=seeds,
        all_threads=res.threads,
        final_items=res.items,
        all_entities=res.entities,
        hop_stats={
            "max_hops_requested": max_hops,
            "watchlist_authors": len(selected),
            "requests_used": res.requests_used,
            "refresh_entities": not force,
        },
        all_warnings=res.warnings,
        download_media=download_media,
        no_upload=no_upload,
    )


@app.command()
def pull(
    remote_file: Optional[str] = typer.Option(None, "--remote-file", help="Specific remote doc name in 08_Gemini_Workspace."),
    source_batch: Optional[str] = typer.Option(None, "--source-batch", help="Tag source_batch in YAML frontmatter."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview files to pull without writing to 01_Inbox."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """Export finalized reports from 08_Gemini_Workspace/ to `${PKM_ROOT}/01_Inbox/` without overwriting."""
    cfg = load_config(config_file)
    state = StateStore(cfg.state_db_path)
    pub = GDrivePublisher(cfg, state=state)

    pulled = pub.pull_gemini_workspace(
        remote_file=remote_file, source_batch=source_batch, dry_run=dry_run
    )
    if not pulled:
        console.print(f"[yellow]No new finalized files found in {cfg.gdrive.gemini_workspace_dir}/.[/yellow]")
        return

    for item in pulled:
        console.print(f"[green]Pulled:[/green] {item['remote_name']} -> {item['local_path']}")


@app.command()
def grab(
    target: str = typer.Argument(..., help="X handle, profile URL, or status URL."),
    note: str = typer.Option("", "--note", "-n", help="Short note / tag (e.g. 'MM参考人')."),
    category: str = typer.Option("auto", "--category", "-c", help="Watchlist category or 'auto'."),
    slug: str = typer.Option("auto", "--slug", "-s", help="Batch slug or 'auto'."),
    max_hops: int = typer.Option(2, "--max-hops", min=0, max=2, help="Max X expansion hops (0..2)."),
    max_tweets: int = typer.Option(150, "--max-tweets", min=1, max=200, help="Max posts fetched per author."),
    max_replies: int = typer.Option(180, "--max-replies", min=0, max=200, help="Max replies fetched per author."),
    github: str = typer.Option("auto", "--github", help="Auto-detect and archive GitHub ecosystem: auto | off."),
    force: bool = typer.Option(False, "--force", help="Bypass incremental cursor and re-crawl full timeline."),
    no_watchlist: bool = typer.Option(False, "--no-watchlist", help="Do not add/update config/watchlist.yaml."),
    no_upload: bool = typer.Option(False, "--no-upload", help="Compile locally without uploading to Google Drive."),
    download_media: bool = typer.Option(True, "--download-media/--no-media", help="Download lossless original media."),
    json_digest: bool = typer.Option(False, "--json-digest", help="Print compact JSON digest instead of text block."),
    config_file: Optional[Path] = typer.Option(None, "--config", help="Optional YAML config path."),
) -> None:
    """One-shot X -> lossless media + optional GitHub ecosystem -> Google Drive with compact digest."""
    github_mode = github.strip().lower()
    if github_mode not in {"auto", "off"}:
        raise typer.BadParameter("--github must be 'auto' or 'off'")

    try:
        handle = normalize_x_handle(target)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    cfg = load_config(config_file)
    state = StateStore(cfg.state_db_path)
    scorer = LLMScorer(cfg, no_llm=True)

    cleaned_target = target.strip()
    is_status = bool(STATUS_URL_RE.match(cleaned_target))
    seed_url = cleaned_target if is_status else f"https://x.com/{handle}"
    note_clean = note.strip()

    resolved_category, resolved_slug = infer_category_and_slug(
        handle,
        note=note_clean,
        category=category,
        slug=slug,
        grab_cfg=cfg.grab,
    )

    if not no_watchlist:
        upsert_watchlist_entries(
            cfg.watchlist_file_path,
            [handle],
            category=resolved_category,
            priority="high",
            max_hops=max(1, max_hops),
            include_replies=max_replies > 0,
            note=note_clean,
        )

    with ManagedCdpSession(cfg) as cdp_sess:
        if not cdp_sess.status_info.get("logged_in"):
            login_digest = format_grab_digest(
                {
                    "status": "NEED_X_LOGIN",
                    "handle": handle,
                    "category": resolved_category,
                    "slug": resolved_slug,
                    "note": note_clean,
                    "warnings": cdp_sess.warnings
                    + [
                        f"Please sign into x.com in the isolated CDP browser window ({cdp_sess.endpoint})."
                    ],
                },
                as_json=json_digest,
            )
            typer.echo(login_digest)
            raise typer.Exit(code=2)

        orch = TwoHopOrchestrator(cfg=cfg, state=state, scorer=scorer)
        res = asyncio.run(
            orch.collect_batch(
                seeds=[seed_url],
                slug=resolved_slug,
                max_hops=max_hops,
                force=force,
                refresh_entities=not force,
                min_keep_score_override=0.0,
                include_replies_by_handle={handle.lower(): max_replies > 0},
                max_tweets_override=max_tweets,
                max_replies_override=max_replies,
            )
        )
        all_warnings = list(cdp_sess.warnings) + list(res.warnings)

    if not res.items:
        existing_ent = state.get_entity(f"x:{handle.lower()}")
        no_new_digest = format_grab_digest(
            {
                "status": "NO_NEW_ITEMS",
                "handle": handle,
                "display_name": existing_ent.display_name if existing_ent else "",
                "category": resolved_category,
                "slug": resolved_slug,
                "note": note_clean,
                "counts": {"items": 0, "requests_used": res.requests_used},
                "warnings": all_warnings
                + ["No new items since last cursor; pass --force to re-crawl."],
            },
            as_json=json_digest,
        )
        typer.echo(no_new_digest)
        return

    compiled = _finalize_and_publish_batch(
        cfg=cfg,
        state=state,
        slug=resolved_slug,
        seeds=[seed_url],
        all_threads=res.threads,
        final_items=res.items,
        all_entities=res.entities,
        hop_stats={
            "max_hops_requested": max_hops,
            "requests_used": res.requests_used,
            "refresh_entities": not force,
        },
        all_warnings=all_warnings,
        download_media=download_media,
        no_upload=no_upload,
    )

    display_name = ""
    for ent in res.entities:
        if ent.handle.lower() == handle.lower() and ent.display_name:
            display_name = ent.display_name
            break
    if not display_name:
        for it in res.items:
            if (it.author_handle or "").lower() == handle.lower() and it.author_name:
                display_name = it.author_name
                break

    remote_objects: int | str = "-"
    remote_bytes: int | str = "-"
    x_batch_remote = ""
    dossier_remote = ""
    if not no_upload:
        pub_res = compiled.get("publish_result") or {}
        x_batch_remote = str(pub_res.get("remote_dir") or "")
        entity_files = compiled.get("entity_files") or []
        if entity_files:
            ep_stem = Path(entity_files[0]).stem
            dossier_remote = (
                f"{cfg.gdrive.remote}:{cfg.gdrive.cloud_root}/{cfg.gdrive.dossiers_dir}/{ep_stem}.docx"
            )
        try:
            pub = GDrivePublisher(cfg, state=state)
            stats = pub.get_remote_size_stats(f"{cfg.gdrive.batches_dir}/{compiled['batch_id']}")
            remote_objects = stats["count"]
            remote_bytes = stats["bytes"]
        except Exception as exc:
            all_warnings.append(f"Remote size verify skipped: {exc}")

    github_batch_remote = ""
    gh_summary: dict[str, Any] = {}
    gh_corpus_local = ""
    if github_mode == "auto":
        gh_owner = detect_github_owner(res.items, handle)
        if gh_owner:
            gh_corpus_path = cfg.staging_dir_path / f"{handle.lower()}_github_{gh_owner.lower()}_corpus.md"
            gh_res = build_github_ecosystem_corpus(
                gh_owner,
                gh_corpus_path,
                x_handle=handle,
                display_name=display_name,
            )
            if gh_res.get("written"):
                gh_corpus_local = str(gh_corpus_path)
                gh_summary = {
                    "gh_user": gh_res.get("gh_user", gh_owner),
                    "company": gh_res.get("company", "-"),
                    "non_fork_count": gh_res.get("non_fork_count", 0),
                    "top_repos": gh_res.get("top_repos", []),
                }
                all_warnings.extend(gh_res.get("warnings") or [])
                try:
                    gh_col = asyncio.run(DocLocalCollector().collect(str(gh_corpus_path)))
                    asyncio.run(scorer.score_items(gh_col.items))
                    for git_it in gh_col.items:
                        state.upsert_item(git_it)
                    gh_compiled = _finalize_and_publish_batch(
                        cfg=cfg,
                        state=state,
                        slug=f"{resolved_slug}_github",
                        seeds=[str(gh_corpus_path)],
                        all_threads=gh_col.threads,
                        final_items=gh_col.items,
                        all_entities=[],
                        hop_stats={"max_hops_requested": 0, "requests_used": 1},
                        all_warnings=list(gh_res.get("warnings") or []),
                        download_media=False,
                        no_upload=no_upload,
                    )
                    if not no_upload:
                        gh_pub_res = gh_compiled.get("publish_result") or {}
                        github_batch_remote = str(gh_pub_res.get("remote_dir") or "")
                except Exception as exc:
                    all_warnings.append(f"GitHub corpus publish failed: {exc}")

                if not no_watchlist:
                    try:
                        wl = load_watchlist(cfg.watchlist_file_path)
                        cur_note = note_clean
                        for entry in wl.authors:
                            if entry.handle.lower() == handle.lower() and entry.note:
                                cur_note = entry.note
                                break
                        if gh_owner.lower() not in cur_note.lower():
                            enriched_note = (
                                f"{cur_note} | GitHub {gh_owner}" if cur_note else f"GitHub {gh_owner}"
                            )
                            upsert_watchlist_entries(
                                cfg.watchlist_file_path,
                                [handle],
                                category=resolved_category,
                                priority="high",
                                max_hops=max(1, max_hops),
                                include_replies=max_replies > 0,
                                note=enriched_note,
                            )
                            note_clean = enriched_note
                    except Exception as exc:
                        all_warnings.append(f"Watchlist GitHub note update skipped: {exc}")
            elif gh_res.get("warning"):
                all_warnings.append(str(gh_res["warning"]))

    media_stats = compiled.get("media_stats") or {}
    manifest_obj = compiled.get("manifest")
    counts_dict = manifest_obj.counts if manifest_obj else {}
    posts_cnt = sum(1 for it in res.items if it.source_type != "x_reply")
    replies_cnt = sum(1 for it in res.items if it.source_type == "x_reply")
    entity_files = compiled.get("entity_files") or []

    digest_payload: dict[str, Any] = {
        "status": "OK",
        "handle": handle,
        "display_name": display_name,
        "category": resolved_category,
        "slug": resolved_slug,
        "note": note_clean,
        "x_batch_remote": x_batch_remote,
        "dossier_remote": dossier_remote,
        "github_batch_remote": github_batch_remote,
        "counts": {
            "items": len(res.items),
            "posts": posts_cnt,
            "replies": replies_cnt,
            "threads": len(res.threads),
            "media_total": counts_dict.get("media_total", media_stats.get("total", 0)),
            "media_downloaded": len(compiled.get("media_files") or []),
            "media_failed": media_stats.get("failed", 0),
            "requests_used": res.requests_used,
            "remote_objects": remote_objects,
            "remote_bytes": remote_bytes,
        },
        "external_links": collect_unique_external_links(res.items, limit=8),
        "github_summary": gh_summary,
        "top_signals": build_top_signals(res.items, limit=6),
        "local_paths": {
            "manifest": str(compiled.get("manifest_path") or ""),
            "dossier": str(entity_files[0]) if entity_files else "",
            "github_corpus": gh_corpus_local,
        },
        "warnings": all_warnings,
    }
    typer.echo(format_grab_digest(digest_payload, as_json=json_digest))
