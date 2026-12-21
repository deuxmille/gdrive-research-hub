"""Configuration loading and path resolution for gdrive-research-hub."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


def get_default_repo_root() -> Path:
    """Return the repository root directory containing pyproject.toml/config."""
    cwd = Path.cwd().resolve()
    if (cwd / "pyproject.toml").exists() and (cwd / "config").exists():
        return cwd
    return Path(__file__).resolve().parents[2]


class PathsConfig(BaseModel):
    data_dir: str = "data"
    state_db: str = "data/state/crawl_state.sqlite"
    staging_dir: str = "data/staging"
    entities_dir: str = "data/entities"
    media_dir: str = "data/media"
    glossary_path: str = "config/synonym_glossary.example.yaml"
    watchlist_path: str = "config/watchlist.yaml"
    taxonomy_path: str = "config/cloud_taxonomy.example.yaml"
    cloud_cache_dir: str = "data/cloud_cache"


class PKMConfig(BaseModel):
    root: str = "./vault"
    resources_subdir: str = "05_Resources"
    inbox_subdir: str = "01_Inbox"
    catalog_filename: str = "pkm_master_catalog.md"
    top_k_matches: int = 8
    summary_chars: int = 500
    relevance_field: str = "relevance"


class XCDPConfig(BaseModel):
    cdp_endpoint: str = "http://127.0.0.1:9222"
    cdp_profile_dir: str = ""
    hop0_max_replies: int = 200
    hop0_min_score_gate: float = 5.0
    hop0_max_candidates_per_tweet: int = 5
    hop0_max_candidates_per_batch: int = 12
    entity_skip_days: int = 7
    thread_skip_days: int = 7
    hop1_incremental_days: int = 7
    hop1_max_tweets: int = 50
    hop1_max_replies: int = 60
    hop1_min_keep_score: float = 6.0
    hop2_trigger_score: float = 8.0
    hop2_max_threads_per_author: int = 4
    hop2_max_replies_per_thread: int = 80
    max_hops: int = 2
    max_requests_per_run: int = 150
    min_delay_sec: float = 1.8
    max_delay_sec: float = 4.2
    backoff_base_sec: float = 30.0
    download_media: bool = True
    media_timeout_sec: float = 30.0
    media_max_concurrency: int = 4
    media_max_file_bytes: int = 25_000_000


class ScoringConfig(BaseModel):
    provider: str = "none"
    model: str = "gemini-2.5-flash"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    batch_size: int = 12
    timeout_sec: float = 45.0
    keep_min_score: float = 6.0
    high_value_score: float = 8.0
    system_prompt: str = ""


class BundlerConfig(BaseModel):
    max_bundle_bytes: int = 250_000
    catalog_dir: str = "data/staging/catalog"


class GDriveConfig(BaseModel):
    remote: str = "gdrive"
    cloud_root: str = "Research_Cloud"
    rclone_binary: str = ""
    rclone_config: str = ""
    index_dir: str = "00_Index"
    batches_dir: str = "05_Intel_Batches"
    dossiers_dir: str = "06_Entity_Dossiers"
    gemini_workspace_dir: str = "08_Gemini_Workspace"
    stage_dir: str = "data/cloud_stage"
    gdoc_upload_mode: str = "auto"  # auto | html | md
    max_gdoc_markdown_bytes: int = 900_000
    embed_images_in_gdoc: bool = True
    max_inline_image_bytes: int = 1_500_000
    max_gdoc_html_bytes: int = 6_000_000
    pkm_max_file_size: str = "20M"
    pkm_excludes: list[str] = Field(
        default_factory=lambda: [
            ".git/**",
            ".obsidian/**",
            ".trash/**",
            "*.parquet",
            "*.feather",
            "*.db",
            "*.sqlite",
            "*.sqlite3",
            "*.zip",
        ]
    )


class GrabCategoryRule(BaseModel):
    pattern: str
    category: str
    slug_prefix: str = "ref"


class GrabConfig(BaseModel):
    default_category: str = "research"
    default_slug_prefix: str = "ref"
    category_rules: list[GrabCategoryRule] = Field(default_factory=list)


class AppConfig(BaseModel):
    repo_root: Path = Field(default_factory=get_default_repo_root)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    pkm: PKMConfig = Field(default_factory=PKMConfig)
    x_cdp: XCDPConfig = Field(default_factory=XCDPConfig)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    bundler: BundlerConfig = Field(default_factory=BundlerConfig)
    gdrive: GDriveConfig = Field(default_factory=GDriveConfig)
    grab: GrabConfig = Field(default_factory=GrabConfig)

    def resolve_path(self, raw_path: str | Path) -> Path:
        p = Path(raw_path)
        return p if p.is_absolute() else (self.repo_root / p).resolve()

    @property
    def pkm_root_path(self) -> Path:
        return Path(self.pkm.root).resolve()

    @property
    def data_dir_path(self) -> Path:
        return self.resolve_path(self.paths.data_dir)

    @property
    def state_db_path(self) -> Path:
        return self.resolve_path(self.paths.state_db)

    @property
    def staging_dir_path(self) -> Path:
        return self.resolve_path(self.paths.staging_dir)

    @property
    def entities_dir_path(self) -> Path:
        return self.resolve_path(self.paths.entities_dir)

    @property
    def media_dir_path(self) -> Path:
        return self.resolve_path(self.paths.media_dir)

    @property
    def catalog_dir_path(self) -> Path:
        return self.resolve_path(self.bundler.catalog_dir)

    @property
    def glossary_path(self) -> Path:
        return self.resolve_path(self.paths.glossary_path)

    @property
    def watchlist_file_path(self) -> Path:
        return self.resolve_path(self.paths.watchlist_path)

    @property
    def taxonomy_file_path(self) -> Path:
        return self.resolve_path(self.paths.taxonomy_path)

    @property
    def cloud_cache_dir_path(self) -> Path:
        return self.resolve_path(self.paths.cloud_cache_dir)

    @property
    def stage_dir_path(self) -> Path:
        return self.resolve_path(self.gdrive.stage_dir)


def _load_env_file(repo_root: Path) -> None:
    env_override = os.environ.get("GRH_ENV_FILE", "").strip()
    if env_override:
        p = Path(env_override)
        if p.exists():
            load_dotenv(dotenv_path=p, override=False)
            return
    local_env = repo_root / ".env"
    if local_env.exists():
        load_dotenv(dotenv_path=local_env, override=False)


def load_config(config_path: str | Path | None = None, repo_root: Path | None = None) -> AppConfig:
    """Load AppConfig from YAML file and environment overrides."""
    root = (repo_root or get_default_repo_root()).resolve()
    _load_env_file(root)

    raw_data: dict[str, Any] = {}
    chosen_yaml: Path | None = None

    if config_path is not None:
        chosen_yaml = Path(config_path)
    else:
        env_cfg = os.environ.get("GRH_CONFIG", "").strip()
        if env_cfg:
            chosen_yaml = Path(env_cfg)
        elif (root / "config" / "config.yaml").exists():
            chosen_yaml = root / "config" / "config.yaml"
        elif (root / "config" / "config.example.yaml").exists():
            chosen_yaml = root / "config" / "config.example.yaml"

    if chosen_yaml and chosen_yaml.exists():
        loaded = yaml.safe_load(chosen_yaml.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            raw_data = loaded

    raw_data["repo_root"] = root
    cfg = AppConfig.model_validate(raw_data)

    raw_paths = raw_data.get("paths") if isinstance(raw_data.get("paths"), dict) else {}
    if not raw_paths.get("taxonomy_path") or raw_paths.get("taxonomy_path") == "config/cloud_taxonomy.example.yaml":
        local_tax = root / "config" / "cloud_taxonomy.yaml"
        if local_tax.exists():
            cfg.paths.taxonomy_path = "config/cloud_taxonomy.yaml"
    if not raw_paths.get("glossary_path") or raw_paths.get("glossary_path") == "config/synonym_glossary.example.yaml":
        local_gloss = root / "config" / "synonym_glossary.yaml"
        if local_gloss.exists():
            cfg.paths.glossary_path = "config/synonym_glossary.yaml"

    # Apply environment variable overrides without persisting secrets on disk.
    if env_pkm := os.environ.get("PKM_ROOT", "").strip():
        cfg.pkm.root = env_pkm
    if env_remote := os.environ.get("RCLONE_REMOTE", "").strip():
        cfg.gdrive.remote = env_remote
    if env_rclone_bin := os.environ.get("RCLONE_BINARY", "").strip():
        cfg.gdrive.rclone_binary = env_rclone_bin
    if env_rclone_cfg := os.environ.get("RCLONE_CONFIG", "").strip():
        cfg.gdrive.rclone_config = env_rclone_cfg
    if env_cdp := os.environ.get("CDP_ENDPOINT", "").strip():
        cfg.x_cdp.cdp_endpoint = env_cdp
    if env_cdp_profile := os.environ.get("CDP_PROFILE_DIR", "").strip():
        cfg.x_cdp.cdp_profile_dir = env_cdp_profile
    if env_provider := os.environ.get("LLM_PROVIDER", "").strip():
        cfg.scoring.provider = env_provider
    if env_key := os.environ.get("LLM_API_KEY", "").strip():
        cfg.scoring.api_key = env_key
    if env_base := os.environ.get("LLM_BASE_URL", "").strip():
        cfg.scoring.base_url = env_base
    if env_model := os.environ.get("LLM_MODEL", "").strip():
        cfg.scoring.model = env_model

    return cfg


def resolve_rclone_binary(cfg: AppConfig) -> Path | None:
    """Resolve the rclone executable from config, PATH, or user tools directory."""
    if cfg.gdrive.rclone_binary:
        explicit = Path(cfg.gdrive.rclone_binary)
        if explicit.exists():
            return explicit

    if on_path := shutil.which("rclone"):
        return Path(on_path)

    candidates = [
        Path.home() / "tools" / "rclone" / "rclone.exe",
        Path.home() / "tools" / "rclone" / "rclone",
        Path("C:/tools/rclone/rclone.exe"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def resolve_rclone_config(cfg: AppConfig) -> Path | None:
    """Resolve rclone config file path (explicit config/env only; never reads contents)."""
    raw = cfg.gdrive.rclone_config or os.environ.get("RCLONE_CONFIG", "").strip()
    if raw:
        p = Path(raw)
        if p.exists():
            return p
    return None
