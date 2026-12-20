"""One-shot X -> Google Drive orchestration, isolated CDP lifecycle, and compact digest formatting."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from grh.collectors.x_cdp import check_cdp_status
from grh.config import AppConfig, GrabConfig
from grh.models import IntelItem

AI_NOTE_RE = re.compile(
    r"(?:^|[\s|/,:;])(ai|ml|llm|rag|agent|paper|eval|model)|模型|论文|智能体",
    re.IGNORECASE,
)
INFRA_NOTE_RE = re.compile(
    r"(?:^|[\s|/,:;])(infra|rust|systems|kernel|colo|feed|fpga|nic|db)|低延迟|系统|内核|网卡|存储",
    re.IGNORECASE,
)
QUANT_NOTE_RE = re.compile(
    r"(?:^|[\s|/,:;])(quant|mm|maker|market[\s._-]*mak\w*|pm|polymarket)|做市|量化|预测市场",
    re.IGNORECASE,
)


def _sanitize_slug_part(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")
    return cleaned or "target"


def infer_category_and_slug(
    handle: str,
    note: str = "",
    category: str = "auto",
    slug: str = "auto",
    grab_cfg: GrabConfig | None = None,
) -> tuple[str, str]:
    """Deterministically infer Watchlist category and batch slug from note/tag."""
    h_part = _sanitize_slug_part(handle.lstrip("@"))
    note_str = (note or "").strip()

    default_cat = grab_cfg.default_category if grab_cfg else "research"
    default_prefix = _sanitize_slug_part(grab_cfg.default_slug_prefix) if grab_cfg else "ref"
    rules = grab_cfg.category_rules if grab_cfg else []

    cat_norm = (category or "auto").strip()
    if cat_norm.lower() == "auto" or not cat_norm:
        if rules:
            resolved_cat = default_cat
            prefix = default_prefix
            for rule in rules:
                if re.search(rule.pattern, note_str, re.IGNORECASE):
                    resolved_cat = rule.category
                    prefix = _sanitize_slug_part(rule.slug_prefix)
                    break
        elif AI_NOTE_RE.search(note_str):
            resolved_cat = "ai_research"
            prefix = "ai_ref"
        elif INFRA_NOTE_RE.search(note_str):
            resolved_cat = "systems_infra"
            prefix = "infra_ref"
        elif QUANT_NOTE_RE.search(note_str):
            resolved_cat = "quant_research"
            prefix = "quant_ref"
        else:
            resolved_cat = default_cat
            prefix = default_prefix
    else:
        resolved_cat = cat_norm
        low = resolved_cat.lower()
        matched_prefix: str | None = None
        for rule in rules:
            rule_prefix = _sanitize_slug_part(rule.slug_prefix)
            if rule.category.lower() == low or rule_prefix == low:
                matched_prefix = rule_prefix
                break
        if matched_prefix:
            prefix = matched_prefix
        elif "ai" in low or "ml" in low or "llm" in low:
            prefix = "ai_ref"
        elif "infra" in low or "system" in low:
            prefix = "infra_ref"
        elif "quant" in low or "market" in low or low == "mm":
            prefix = "quant_ref"
        else:
            prefix = default_prefix

    slug_norm = (slug or "auto").strip()
    if slug_norm.lower() == "auto" or not slug_norm:
        resolved_slug = f"{prefix}_{h_part}"
    else:
        resolved_slug = _sanitize_slug_part(slug_norm)

    return resolved_cat, resolved_slug


def _is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) == 0


def _find_browser_executable() -> Path | None:
    if os.name == "nt":
        env = os.environ
        prog_files = env.get("ProgramFiles", r"C:\Program Files")
        prog_x86 = env.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = env.get("LOCALAPPDATA", "")

        candidates = [
            Path(prog_files) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe" if local_app else None,
            Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(prog_files) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if local_app else None,
        ]
        for cand in candidates:
            if cand and cand.exists():
                return cand
        return None

    mac_candidates = [
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    ]
    for cand in mac_candidates:
        if cand.exists():
            return cand

    for binary in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(binary)
        if found:
            return Path(found)
    return None


def _resolve_profile_dir(configured_dir: str = "") -> Path:
    custom = configured_dir.strip()
    if custom:
        profile = Path(custom).expanduser()
        profile.mkdir(parents=True, exist_ok=True)
        return profile
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
        profile = base / "grh-cdp-profile"
    else:
        profile = Path.home() / ".grh" / "cdp-profile"
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def _probe_cdp_http(endpoint: str) -> bool:
    try:
        resp = httpx.get(
            f"{endpoint.rstrip('/')}/json/version",
            timeout=1.5,
            trust_env=False,
        )
        return resp.status_code == 200 and bool(resp.json().get("webSocketDebuggerUrl"))
    except Exception:
        return False


class ManagedCdpSession:
    """Ensure isolated CDP browser is active during grab, cleaning up ONLY our own spawned PID."""

    def __init__(self, cfg: AppConfig, *, startup_timeout_sec: float = 15.0) -> None:
        self.cfg = cfg
        self.startup_timeout_sec = startup_timeout_sec
        self.endpoint = cfg.x_cdp.cdp_endpoint.strip().rstrip("/")
        self.owned_proc: subprocess.Popen[bytes] | None = None
        self.keep_open_for_login: bool = False
        self.status_info: dict[str, Any] = {}
        self.warnings: list[str] = []

    def __enter__(self) -> ManagedCdpSession:
        parsed = urlparse(self.endpoint)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 9223

        status = asyncio.run(check_cdp_status(self.endpoint))
        if status.get("reachable"):
            self.status_info = status
            if not status.get("logged_in"):
                self.keep_open_for_login = True
            return self

        target_port = port
        if _is_port_in_use(host, port):
            # Port occupied without CDP (e.g. main Chrome on 9222); scan upward to stay isolated.
            chosen: int | None = None
            for cand_port in range(port + 1, port + 11):
                cand_endpoint = f"http://{host}:{cand_port}"
                if _probe_cdp_http(cand_endpoint):
                    self.endpoint = cand_endpoint
                    self.cfg.x_cdp.cdp_endpoint = cand_endpoint
                    self.status_info = asyncio.run(check_cdp_status(cand_endpoint))
                    if not self.status_info.get("logged_in"):
                        self.keep_open_for_login = True
                    return self
                if not _is_port_in_use(host, cand_port):
                    chosen = cand_port
                    break
            if chosen is None:
                raise RuntimeError(
                    f"Ports {port}..{port + 10} are all occupied without an isolated CDP endpoint."
                )
            self.warnings.append(
                f"Port {port} occupied without CDP; launched isolated browser on port {chosen}."
            )
            target_port = chosen
            self.endpoint = f"http://{host}:{target_port}"
            self.cfg.x_cdp.cdp_endpoint = self.endpoint

        browser_exe = _find_browser_executable()
        if browser_exe is None:
            raise RuntimeError("Could not locate Chrome or Edge executable for isolated CDP launch.")

        profile_dir = _resolve_profile_dir(self.cfg.x_cdp.cdp_profile_dir)
        cmd = [
            str(browser_exe),
            f"--remote-debugging-port={target_port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "https://x.com/home",
        ]
        creationflags = 0
        if os.name == "nt" and hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        self.owned_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        deadline = time.monotonic() + self.startup_timeout_sec
        ready = False
        while time.monotonic() < deadline:
            if _probe_cdp_http(self.endpoint):
                ready = True
                break
            if self.owned_proc.poll() is not None:
                break
            time.sleep(0.5)

        if not ready:
            self._terminate_owned()
            raise RuntimeError(f"Timed out waiting for isolated CDP endpoint {self.endpoint}")

        self.status_info = asyncio.run(check_cdp_status(self.endpoint))
        if not self.status_info.get("logged_in"):
            self.keep_open_for_login = True
        return self

    def _terminate_owned(self) -> None:
        proc = self.owned_proc
        if proc is None:
            return
        self.owned_proc = None
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=4.0)
        except Exception:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                except Exception:
                    pass
            else:
                try:
                    proc.kill()
                except Exception:
                    pass

    def __exit__(self, *_args: object) -> None:
        if self.owned_proc is not None and not self.keep_open_for_login:
            self._terminate_owned()


def collect_unique_external_links(items: list[IntelItem], limit: int = 8) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it.metadata, dict):
            continue
        exp = it.metadata.get("expanded_urls")
        if not isinstance(exp, list):
            continue
        for raw in exp:
            u = str(raw).strip()
            if u and u not in seen:
                seen.add(u)
                links.append(u)
                if len(links) >= limit:
                    return links
    return links


def build_top_signals(items: list[IntelItem], limit: int = 6) -> list[dict[str, Any]]:
    def _rank_key(it: IntelItem) -> tuple[float, int, str]:
        sc = it.score_result.score if it.score_result else 0.0
        eng = it.metrics.likes + it.metrics.bookmarks * 2 + it.metrics.reposts
        return (sc, eng, it.created_at or "")

    ranked = sorted(items, key=_rank_key, reverse=True)[:limit]
    out: list[dict[str, Any]] = []
    for it in ranked:
        snippet = " ".join((it.raw_text or "").split())
        if len(snippet) > 110:
            snippet = snippet[:107].rstrip() + "..."
        out.append(
            {
                "date": (it.created_at or "-")[:10],
                "type": it.source_type,
                "score": round(it.score_result.score if it.score_result else 0.0, 2),
                "url": it.url,
                "snippet": snippet,
            }
        )
    return out


def format_grab_digest(payload: dict[str, Any], as_json: bool = False) -> str:
    """Render an ultra-compact <=40-line digest for low-token agent/user feedback."""
    if as_json:
        return json.dumps(payload, ensure_ascii=False)

    lines: list[str] = [
        "=== GRH_GRAB_DIGEST ===",
        f"status: {payload.get('status', 'OK')} | handle: @{payload.get('handle', '')} "
        f"| display_name: {payload.get('display_name') or '-'} "
        f"| category: {payload.get('category', '-')} | slug: {payload.get('slug', '-')}",
        f"note: {payload.get('note') or '-'}",
    ]

    if payload.get("x_batch_remote"):
        lines.append(f"x_batch_remote: {payload['x_batch_remote']}")
    if payload.get("dossier_remote"):
        lines.append(f"dossier_remote: {payload['dossier_remote']}")
    if payload.get("github_batch_remote"):
        lines.append(f"github_batch_remote: {payload['github_batch_remote']}")

    counts = payload.get("counts") or {}
    if counts:
        lines.append(
            "counts: "
            f"items={counts.get('items', 0)} posts={counts.get('posts', 0)} "
            f"replies={counts.get('replies', 0)} threads={counts.get('threads', 0)} "
            f"media={counts.get('media_downloaded', 0)}/{counts.get('media_total', 0)}"
            f"(fail={counts.get('media_failed', 0)}) reqs={counts.get('requests_used', 0)} "
            f"remote_objs={counts.get('remote_objects', '-')} remote_bytes={counts.get('remote_bytes', '-')}"
        )

    local_paths = payload.get("local_paths") or {}
    if local_paths:
        lp_parts = [f"{k}={v}" for k, v in local_paths.items() if v]
        if lp_parts:
            lines.append("local_paths: " + " | ".join(lp_parts))

    ext_links = payload.get("external_links") or []
    if ext_links:
        lines.append(f"external_links ({len(ext_links)}):")
        for link in ext_links[:8]:
            lines.append(f"  - {link}")

    gh_sum = payload.get("github_summary") or {}
    if gh_sum.get("gh_user"):
        lines.append(
            f"github_summary: user={gh_sum['gh_user']} | company={gh_sum.get('company') or '-'} "
            f"| non_fork={gh_sum.get('non_fork_count', 0)}"
        )
        for repo in (gh_sum.get("top_repos") or [])[:6]:
            desc = " ".join(str(repo.get("description") or "-").split())
            if len(desc) > 55:
                desc = desc[:52].rstrip() + "..."
            lines.append(
                f"  - {repo.get('name')} ({repo.get('language', '-')}, {repo.get('stars', 0)}*): {desc}"
            )

    top_sigs = payload.get("top_signals") or []
    if top_sigs:
        lines.append(f"top_signals ({len(top_sigs)}):")
        for sig in top_sigs[:6]:
            lines.append(
                f"  - [{sig.get('date')}|{sig.get('type')}|{sig.get('score')}] {sig.get('snippet')}"
            )

    warnings = payload.get("warnings") or []
    if warnings:
        joined_w = "; ".join(str(w) for w in warnings[:4])
        if len(joined_w) > 200:
            joined_w = joined_w[:197].rstrip() + "..."
        lines.append(f"warnings: {joined_w}")

    lines.append("=== END_GRH_GRAB_DIGEST ===")
    return "\n".join(lines)
