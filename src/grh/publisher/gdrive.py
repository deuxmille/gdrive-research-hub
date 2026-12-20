"""Google Drive publisher wrapping rclone with native GDoc/GSheet conversion & safe pull."""

from __future__ import annotations

import base64
import html as html_lib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from bs4 import BeautifulSoup, NavigableString, Tag
from markdown_it import MarkdownIt

from grh.bundler.compiler import split_markdown_by_size
from grh.config import AppConfig, resolve_rclone_binary, resolve_rclone_config
from grh.pkm_bridge.guard import safe_inbox_write
from grh.pkm_bridge.indexer import parse_frontmatter
from grh.state import StateStore

VERSION_RE = re.compile(r"rclone\s+v?(\d+)\.(\d+)\.(\d+)")
MD_PARSER = MarkdownIt("commonmark").enable(["table", "strikethrough"])

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />
<title>{title}</title>
<style>
  body {{ font-family: Arial, "Microsoft YaHei", sans-serif; line-height: 1.55; color: #1f2328; max-width: 960px; margin: 24px auto; }}
  h1, h2, h3, h4 {{ color: #111827; margin-top: 1.2em; }}
  table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
  th, td {{ border: 1px solid #d0d7de; padding: 6px 10px; text-align: left; vertical-align: top; }}
  th {{ background-color: #f6f8fa; font-weight: 600; }}
  pre {{ background-color: #f6f8fa; border: 1px solid #d0d7de; border-radius: 4px; padding: 10px; overflow-x: auto; }}
  code {{ font-family: Consolas, "Courier New", monospace; font-size: 0.92em; }}
  blockquote {{ border-left: 4px solid #0969da; margin: 10px 0; padding: 4px 12px; color: #57606a; background: #f8fafc; }}
  pre.yaml-frontmatter {{ background-color: #eef2ff; border-color: #c7d2fe; }}
  img {{ max-width: 100%; height: auto; border: 1px solid #d0d7de; border-radius: 4px; margin: 8px 0; display: block; }}
  .media-fallback {{ background-color: #fff8c5; border: 1px solid #d4a72c; border-radius: 4px; padding: 8px 12px; margin: 8px 0; font-size: 0.92em; color: #4d2d00; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


@dataclass
class RcloneResult:
    returncode: int
    stdout: str
    stderr: str
    command: list[str]


@dataclass
class RcloneCapabilities:
    binary_path: str
    version_str: str
    version_tuple: tuple[int, int, int]
    supports_md_import: bool
    supports_md_export: bool
    has_config: bool
    remote_configured: bool
    remotes: list[str]


def parse_rclone_version(output: str) -> tuple[str, tuple[int, int, int]]:
    m = VERSION_RE.search(output)
    if not m:
        return "unknown", (0, 0, 0)
    vt = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return f"v{vt[0]}.{vt[1]}.{vt[2]}", vt


def _encode_supplementary_unicode_entities(html_text: str) -> str:
    """Encode 4-byte supplementary Unicode (e.g. emojis) as numeric HTML entities for GDoc import."""
    return "".join(
        f"&#x{ord(ch):X};" if ord(ch) > 0xFFFF else ch for ch in html_text
    )


def _guess_image_mime(path: Path, data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "application/octet-stream"


def _rewrite_local_images_for_gdoc(
    html_body: str,
    asset_base_dir: Path,
    *,
    embed_images: bool,
    max_inline_image_bytes: int,
    max_html_bytes: int,
) -> str:
    soup = BeautifulSoup(html_body, "html.parser")
    base_resolved = asset_base_dir.resolve()
    running_bytes = len(html_body.encode("utf-8"))

    for img in soup.find_all("img"):
        src = str(img.get("src") or "").strip()
        if not src or src.lower().startswith(("http://", "https://", "data:")):
            continue

        fallback_div = soup.new_tag("div", attrs={"class": "media-fallback"})
        try:
            candidate = (base_resolved / src).resolve()
            is_safe = candidate.is_relative_to(base_resolved)
        except Exception:
            is_safe = False
            candidate = base_resolved

        if not is_safe:
            fallback_div.string = f"[Blocked unsafe image path: {src}]"
            img.replace_with(fallback_div)
            continue

        if not candidate.is_file():
            fallback_div.string = (
                f"[Lossless Media Stored Externally] {Path(src).name} "
                "— 原图保存在同级 media/ 文件夹，请直接在 Google Drive 中查看原图。"
            )
            img.replace_with(fallback_div)
            continue

        raw_bytes = candidate.read_bytes()
        if not embed_images:
            fallback_div.string = (
                f"[Lossless Media Stored Externally] {candidate.name} "
                f"({len(raw_bytes) / 1024:.1f} KB) — 原图保存在同级 media/ 文件夹。"
            )
            img.replace_with(fallback_div)
            continue

        mime = _guess_image_mime(candidate, raw_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        if (
            len(raw_bytes) <= max_inline_image_bytes
            and (running_bytes + len(b64)) <= max_html_bytes
        ):
            img["src"] = f"data:{mime};base64,{b64}"
            running_bytes += len(b64)
        else:
            fallback_div.string = (
                f"[Lossless Media Stored Externally] {candidate.name} "
                f"({len(raw_bytes) / 1_048_576:.2f} MB) — 超出单图内嵌上限，无损原图已存同级 media/ 文件夹。"
            )
            img.replace_with(fallback_div)

    return str(soup)


def render_markdown_to_gdoc_html(
    md_text: str,
    title: str = "GRH Research Document",
    *,
    asset_base_dir: Path | None = None,
    embed_images: bool = False,
    max_inline_image_bytes: int = 1_500_000,
    max_html_bytes: int = 6_000_000,
) -> str:
    """Render Markdown (including YAML frontmatter & GFM tables) to clean HTML for GDoc import."""
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", md_text, re.DOTALL)
    parts: list[str] = []
    body_md = md_text
    if match:
        yaml_block = match.group(1).strip()
        body_md = md_text[match.end() :]
        escaped_yaml = html_lib.escape(yaml_block)
        parts.append(
            f'<pre class="yaml-frontmatter"><code class="language-yaml">---\n{escaped_yaml}\n---</code></pre>'
        )

    rendered_body = MD_PARSER.render(body_md)
    if asset_base_dir is not None and (embed_images or "<img" in rendered_body):
        rendered_body = _rewrite_local_images_for_gdoc(
            rendered_body,
            asset_base_dir,
            embed_images=embed_images,
            max_inline_image_bytes=max_inline_image_bytes,
            max_html_bytes=max_html_bytes,
        )
    parts.append(rendered_body)
    rendered = HTML_TEMPLATE.format(title=html_lib.escape(title), body="\n".join(parts))
    return _encode_supplementary_unicode_entities(rendered)


def html_to_markdown(html_text: str) -> str:
    """Convert exported Google Docs HTML back into clean Markdown."""
    soup = BeautifulSoup(html_text, "html.parser")
    root = soup.body or soup
    lines: list[str] = []

    def _inline(node: Any) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        name = node.name.lower()
        if name == "br":
            return "\n"
        inner = "".join(_inline(c) for c in node.children)
        if name in {"strong", "b"}:
            return f"**{inner.strip()}**" if inner.strip() else ""
        if name in {"em", "i"}:
            return f"*{inner.strip()}*" if inner.strip() else ""
        if name == "code" and (not node.parent or node.parent.name != "pre"):
            return f"`{inner}`"
        if name == "a":
            href = node.get("href", "")
            return f"[{inner.strip()}]({href})" if href else inner
        return inner

    def _walk(node: Any) -> None:
        if isinstance(node, NavigableString):
            txt = str(node).strip()
            if txt:
                lines.append(txt)
            return
        if not isinstance(node, Tag):
            return
        name = node.name.lower()
        if name in {"style", "script", "head"}:
            return
        if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            lvl = int(name[1])
            lines.append(f"\n{'#' * lvl} {''.join(_inline(c) for c in node.children).strip()}\n")
            return
        if name == "p":
            txt = "".join(_inline(c) for c in node.children).strip()
            if txt:
                lines.append(f"{txt}\n")
            return
        if name == "pre":
            code_txt = node.get_text()
            lines.append(f"\n```\n{code_txt.rstrip()}\n```\n")
            return
        if name == "blockquote":
            txt = node.get_text("\n", strip=True)
            for qline in txt.splitlines():
                lines.append(f"> {qline}")
            lines.append("")
            return
        if name in {"ul", "ol"}:
            for idx, li in enumerate(node.find_all("li", recursive=False), start=1):
                prefix = f"{idx}." if name == "ol" else "-"
                lines.append(f"{prefix} {''.join(_inline(c) for c in li.children).strip()}")
            lines.append("")
            return
        if name == "table":
            rows = node.find_all("tr")
            if rows:
                md_rows: list[list[str]] = []
                for tr in rows:
                    cells = [
                        c.get_text(" ", strip=True).replace("|", "/")
                        for c in tr.find_all(["th", "td"])
                    ]
                    if cells:
                        md_rows.append(cells)
                if md_rows:
                    cols = max(len(r) for r in md_rows)
                    padded = [r + [""] * (cols - len(r)) for r in md_rows]
                    lines.append("| " + " | ".join(padded[0]) + " |")
                    lines.append("| " + " | ".join(["---"] * cols) + " |")
                    for r in padded[1:]:
                        lines.append("| " + " | ".join(r) + " |")
                    lines.append("")
            return

        for child in node.children:
            _walk(child)

    _walk(root)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


def _default_runner(cmd: list[str], env: dict[str, str] | None = None) -> RcloneResult:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return RcloneResult(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        command=cmd,
    )


class GDrivePublisher:
    """Google Drive Cloud Projection & Inbox Pull manager backed by rclone."""

    def __init__(
        self,
        cfg: AppConfig,
        state: StateStore | None = None,
        runner: Callable[[list[str], dict[str, str] | None], RcloneResult] | None = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.runner = runner or _default_runner

    def _binary_str(self) -> str:
        bin_path = resolve_rclone_binary(self.cfg)
        if bin_path is None:
            raise FileNotFoundError(
                "rclone binary not found in config, PATH, or ~/tools/rclone/rclone.exe"
            )
        return str(bin_path)

    def _base_cmd(self, subargs: list[str]) -> list[str]:
        cmd = [self._binary_str()]
        if rclone_cfg := resolve_rclone_config(self.cfg):
            cmd.extend(["--config", str(rclone_cfg)])
        cmd.extend(subargs)
        return cmd

    def _run(self, subargs: list[str]) -> RcloneResult:
        cmd = self._base_cmd(subargs)
        env = os.environ.copy()
        res = self.runner(cmd, env)
        if res.returncode != 0:
            raise RuntimeError(
                f"rclone failed (exit={res.returncode}): {' '.join(cmd)}\n{res.stderr.strip()}"
            )
        return res

    def remote_root(self) -> str:
        return f"{self.cfg.gdrive.remote}:{self.cfg.gdrive.cloud_root}"

    def probe_rclone_capabilities(self) -> RcloneCapabilities:
        bin_path = resolve_rclone_binary(self.cfg)
        if bin_path is None:
            return RcloneCapabilities(
                binary_path="",
                version_str="not_found",
                version_tuple=(0, 0, 0),
                supports_md_import=False,
                supports_md_export=False,
                has_config=False,
                remote_configured=False,
                remotes=[],
            )

        ver_res = self.runner([str(bin_path), "version"], os.environ.copy())
        ver_str, ver_tuple = parse_rclone_version(ver_res.stdout)
        # rclone >= 1.68 introduced Drive Markdown import/export support
        supports_md = ver_tuple >= (1, 68, 0)

        cfg_path = resolve_rclone_config(self.cfg)
        remotes_cmd = [str(bin_path), "listremotes"]
        if cfg_path:
            remotes_cmd.extend(["--config", str(cfg_path)])
        rem_res = self.runner(remotes_cmd, os.environ.copy())
        remotes = [
            ln.strip().rstrip(":")
            for ln in rem_res.stdout.splitlines()
            if ln.strip()
        ]
        target_remote = self.cfg.gdrive.remote.rstrip(":")
        has_cfg = bool(cfg_path and cfg_path.exists()) or bool(remotes)

        return RcloneCapabilities(
            binary_path=str(bin_path),
            version_str=ver_str,
            version_tuple=ver_tuple,
            supports_md_import=supports_md,
            supports_md_export=supports_md,
            has_config=has_cfg,
            remote_configured=target_remote in remotes,
            remotes=remotes,
        )

    def canonical_domains(self) -> tuple[str, ...]:
        return (
            self.cfg.gdrive.index_dir,
            "01_Research",
            "02_Engineering",
            "03_Guru_Forensics",
            "04_External_Library",
            self.cfg.gdrive.batches_dir,
            self.cfg.gdrive.dossiers_dir,
            "07_Archive",
            self.cfg.gdrive.gemini_workspace_dir,
        )

    def ensure_cloud_layout(self) -> None:
        root = self.remote_root()
        for folder in self.canonical_domains():
            self._run(["mkdir", f"{root}/{folder}"])

    def migrate_legacy_cloud_layout(
        self,
        dry_run: bool = False,
        migrations: dict[str, str] | None = None,
        remove_if_empty: list[str] | None = None,
    ) -> dict[str, Any]:
        """Migrate legacy cloud root folders server-side before ensuring new layout."""
        root = self.remote_root()
        mig_map = (
            dict(migrations)
            if migrations is not None
            else {
                "00_Catalog": self.cfg.gdrive.index_dir,
                "02_Topic_Batches": self.cfg.gdrive.batches_dir,
                "03_Entity_Dossiers": self.cfg.gdrive.dossiers_dir,
                "04_Gemini_Workspace": self.cfg.gdrive.gemini_workspace_dir,
            }
        )
        empty_candidates = (
            list(remove_if_empty) if remove_if_empty is not None else ["01_PKM_Mirror"]
        )

        try:
            ls_res = self._run(["lsjson", "--dirs-only", root])
            entries = json.loads(ls_res.stdout or "[]")
        except RuntimeError:
            entries = []

        existing_dirs = {
            str(e.get("Name"))
            for e in entries
            if isinstance(e, dict) and e.get("IsDir") and e.get("Name")
        }

        actions: list[dict[str, str]] = []
        for old_name, new_name in mig_map.items():
            if old_name not in existing_dirs:
                continue
            if new_name not in existing_dirs:
                actions.append({"action": "moveto", "src": old_name, "dst": new_name})
                if not dry_run:
                    self._run(["moveto", f"{root}/{old_name}", f"{root}/{new_name}"])
                existing_dirs.discard(old_name)
                existing_dirs.add(new_name)
            else:
                actions.append({"action": "merge_move", "src": old_name, "dst": new_name})
                if not dry_run:
                    self._run(["move", f"{root}/{old_name}", f"{root}/{new_name}"])
                    self._run(["rmdir", f"{root}/{old_name}"])
                existing_dirs.discard(old_name)

        for rem_name in empty_candidates:
            if rem_name not in existing_dirs:
                continue
            rem_res = self._run(["lsjson", f"{root}/{rem_name}"])
            rem_items = json.loads(rem_res.stdout or "[]")
            if isinstance(rem_items, list) and len(rem_items) > 0:
                raise RuntimeError(
                    f"Legacy folder '{rem_name}' is not empty ({len(rem_items)} items); aborting rmdir."
                )
            actions.append({"action": "rmdir_empty", "src": rem_name, "dst": ""})
            if not dry_run:
                self._run(["rmdir", f"{root}/{rem_name}"])
            existing_dirs.discard(rem_name)

        if self.cfg.gdrive.index_dir in existing_dirs:
            actions.append({"action": "dedupe_newest", "src": self.cfg.gdrive.index_dir, "dst": ""})
            if not dry_run:
                self.dedupe_folder(self.cfg.gdrive.index_dir)

        return {"existing_dirs": sorted(existing_dirs), "actions": actions}

    def dedupe_folder(self, remote_subdir: str, dry_run: bool = False) -> RcloneResult:
        """Remove duplicate filenames in a Google Drive folder keeping the newest revision."""
        clean_sub = remote_subdir.strip("/")
        target = f"{self.remote_root()}/{clean_sub}" if clean_sub else self.remote_root()
        args = ["dedupe", "--dedupe-mode", "newest", target]
        if dry_run:
            args.append("--dry-run")
        return self._run(args)

    def sync_cloud_domain(
        self, local_domain_dir: Path, domain_name: str, dry_run: bool = False
    ) -> RcloneResult:
        """Sync one staged cloud domain folder cleanly to `<cloud_root>/<domain_name>`."""
        local_src = Path(local_domain_dir).resolve()
        if not local_src.exists():
            raise FileNotFoundError(f"Staged domain directory not found: {local_src}")
        clean_dom = domain_name.strip("/")
        remote_dst = f"{self.remote_root()}/{clean_dom}"
        args = [
            "sync",
            str(local_src),
            remote_dst,
            "--transfers",
            "4",
            "--checkers",
            "8",
            "--tpslimit",
            "8",
            "--tpslimit-burst",
            "10",
            "--fast-list",
            "--retries",
            "5",
            "--low-level-retries",
            "10",
        ]
        if dry_run:
            args.append("--dry-run")
        res = self._run(args)
        if self.state and not dry_run:
            self.state.record_sync("cloud_domain_sync", remote_dst, "success", {"domain": clean_dom})
        return res

    def list_cloud_tree(self, subpath: str = "", max_depth: int = 2) -> list[dict[str, Any]]:
        """List cloud root entries recursively up to max_depth."""
        clean = self._sanitize_cloud_rel_path(subpath, allow_empty=True)
        target = f"{self.remote_root()}/{clean}" if clean else self.remote_root()
        res = self._run(["lsjson", "--recursive", "--max-depth", str(max_depth), target])
        data = json.loads(res.stdout or "[]")
        return data if isinstance(data, list) else []

    def get_remote_size_stats(self, subpath: str = "") -> dict[str, int]:
        """Return total file count and byte size under a cloud root path."""
        clean = self._sanitize_cloud_rel_path(subpath, allow_empty=True)
        target = f"{self.remote_root()}/{clean}" if clean else self.remote_root()
        res = self._run(["size", "--json", target])
        data = json.loads(res.stdout or "{}")
        return {
            "count": int(data.get("count", 0) or 0),
            "bytes": int(data.get("bytes", 0) or 0),
        }

    def count_remote_domain_files(self, domain_name: str) -> dict[str, int]:
        """Verify uploaded file count and total bytes via recursive files-only lsjson."""
        clean = self._sanitize_cloud_rel_path(domain_name)
        target = f"{self.remote_root()}/{clean}"
        res = self._run(["lsjson", "--recursive", "--files-only", "--fast-list", target])
        items = json.loads(res.stdout or "[]")
        if not isinstance(items, list):
            return {"count": 0, "bytes": 0}
        total_bytes = sum(
            int(it.get("Size") or 0)
            for it in items
            if isinstance(it, dict) and int(it.get("Size") or 0) > 0
        )
        return {"count": len(items), "bytes": total_bytes}

    @staticmethod
    def _sanitize_cloud_rel_path(remote_rel_path: str, *, allow_empty: bool = False) -> str:
        norm = remote_rel_path.replace("\\", "/").strip().strip("/")
        if not norm:
            if allow_empty:
                return ""
            raise ValueError("Cloud relative path must not be empty.")
        if ":" in norm or ".." in norm.split("/"):
            raise ValueError(f"Unsafe cloud relative path: {remote_rel_path!r}")
        return norm

    def fetch_cloud_path(
        self,
        remote_rel_path: str,
        dest_dir: Path | None = None,
        export_format: str = "md",
    ) -> dict[str, Any]:
        """Download a file or directory on-demand from cloud root to local cache."""
        clean = self._sanitize_cloud_rel_path(remote_rel_path)
        parts = clean.split("/")
        parent_rel = "/".join(parts[:-1])
        item_name = parts[-1]
        parent_remote = f"{self.remote_root()}/{parent_rel}" if parent_rel else self.remote_root()

        ls_res = self._run(["lsjson", parent_remote])
        entries = json.loads(ls_res.stdout or "[]")
        matched: dict[str, Any] | None = None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            ename = str(entry.get("Name") or "")
            if ename == item_name or (not entry.get("IsDir") and Path(ename).stem == Path(item_name).stem):
                matched = entry
                if ename == item_name:
                    break

        if matched is None:
            raise FileNotFoundError(
                f"Remote path not found in {self.cfg.gdrive.cloud_root}: {clean}"
            )

        if matched.get("IsDir"):
            out_dir = Path(dest_dir).resolve() if dest_dir else (self.cfg.cloud_cache_dir_path / clean)
            out_dir.mkdir(parents=True, exist_ok=True)
            self._run(["copy", f"{self.remote_root()}/{clean}", str(out_dir)])
            return {"remote_path": clean, "is_dir": True, "local_path": str(out_dir)}

        target_dir = (
            Path(dest_dir).resolve()
            if dest_dir
            else (
                self.cfg.cloud_cache_dir_path / parent_rel
                if parent_rel
                else self.cfg.cloud_cache_dir_path
            )
        )
        target_dir.mkdir(parents=True, exist_ok=True)

        actual_name = str(matched.get("Name") or item_name)
        is_gdoc = self._is_native_gdoc_entry(matched)
        if not is_gdoc:
            self._run(["copy", f"{parent_remote}/{actual_name}", str(target_dir)])
            local_file = target_dir / actual_name
        else:
            mime = str(matched.get("MimeType") or "").lower()
            stem = Path(actual_name).stem
            fmt = "csv" if "spreadsheet" in mime and export_format == "md" else export_format
            tmp_dir = Path(tempfile.mkdtemp(prefix="qih_fetch_"))
            try:
                try:
                    self._run(
                        [
                            "copy",
                            f"{parent_remote}/{stem}.{fmt}",
                            str(tmp_dir),
                            "--drive-export-formats",
                            fmt,
                        ]
                    )
                except RuntimeError:
                    if fmt != "md":
                        raise
                    self._run(
                        [
                            "copy",
                            f"{parent_remote}/{stem}.html",
                            str(tmp_dir),
                            "--drive-export-formats",
                            "html",
                        ]
                    )
                downloaded = self._locate_downloaded_file(tmp_dir, stem)
                if downloaded is None:
                    raise FileNotFoundError(f"Failed exporting remote native doc: {clean}")
                if downloaded.suffix.lower() in {".html", ".htm"} and export_format == "md":
                    md_text = html_to_markdown(downloaded.read_text(encoding="utf-8-sig", errors="replace"))
                    local_file = target_dir / f"{stem}.md"
                    local_file.write_text(md_text, encoding="utf-8")
                else:
                    local_file = target_dir / downloaded.name
                    shutil.copy2(downloaded, local_file)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        return {
            "remote_path": clean,
            "is_dir": False,
            "local_path": str(local_file),
            "size_bytes": local_file.stat().st_size if local_file.exists() else 0,
        }

    def sync_pkm_mirror(
        self, dry_run: bool = False, md_only: bool = False
    ) -> RcloneResult:
        """Legacy helper mirroring `${PKM_ROOT}/05_Resources` to `01_Research/`."""
        local_src = (self.cfg.pkm_root_path / self.cfg.pkm.resources_subdir).resolve()
        if not local_src.exists():
            raise FileNotFoundError(f"PKM resources path does not exist: {local_src}")

        remote_dst = f"{self.remote_root()}/01_Research"
        args = ["sync", str(local_src), remote_dst]
        for pattern in self.cfg.gdrive.pkm_excludes:
            args.extend(["--exclude", pattern])
        if self.cfg.gdrive.pkm_max_file_size:
            args.extend(["--max-size", self.cfg.gdrive.pkm_max_file_size])
        if md_only:
            args.extend(["--include", "*.md", "--exclude", "*"])
        if dry_run:
            args.append("--dry-run")

        res = self._run(args)
        if self.state and not dry_run:
            self.state.record_sync(
                "sync_pkm", remote_dst, "success", {"md_only": md_only}
            )
        return res

    def upload_markdown_as_gdoc(
        self,
        local_md: Path,
        remote_subdir: str,
        *,
        asset_base_dir: Path | None = None,
    ) -> list[str]:
        """Upload Markdown as native Google Doc, auto-chunking files > max_gdoc_markdown_bytes."""
        local_md = Path(local_md).resolve()
        if not local_md.exists():
            raise FileNotFoundError(f"Markdown file not found: {local_md}")

        remote_dir = f"{self.remote_root()}/{remote_subdir.strip('/')}"
        raw_text = local_md.read_text(encoding="utf-8")
        limit = self.cfg.gdrive.max_gdoc_markdown_bytes
        stem = local_md.stem
        uploaded_names: list[str] = []

        if len(raw_text.encode("utf-8")) <= limit:
            self._upload_single_markdown_gdoc(
                local_md, raw_text, stem, remote_dir, asset_base_dir=asset_base_dir
            )
            uploaded_names.append(stem)
            return uploaded_names

        # Oversized doc (e.g. 5.15MB pkm_master_catalog.md): split cleanly + write concise overview
        parts = split_markdown_by_size(
            raw_text, max_bytes=limit, doc_label=stem
        )
        part_names = [f"{stem}_part{i}" for i in range(1, len(parts) + 1)]
        overview_md = self._build_overview_markdown(stem, raw_text, part_names)

        tmp_dir = Path(tempfile.mkdtemp(prefix="qih_gdoc_parts_"))
        try:
            ov_path = tmp_dir / f"{stem}.md"
            ov_path.write_text(overview_md, encoding="utf-8")
            self._upload_single_markdown_gdoc(
                ov_path, overview_md, stem, remote_dir, asset_base_dir=asset_base_dir
            )
            uploaded_names.append(stem)

            for pname, pcontent in zip(part_names, parts):
                ppath = tmp_dir / f"{pname}.md"
                ppath.write_text(pcontent, encoding="utf-8")
                self._upload_single_markdown_gdoc(
                    ppath, pcontent, pname, remote_dir, asset_base_dir=asset_base_dir
                )
                uploaded_names.append(pname)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return uploaded_names

    def _build_overview_markdown(
        self, stem: str, full_text: str, part_names: list[str]
    ) -> str:
        # Preserve preamble and Category Summary table up to the full index section
        cutoff = full_text.find("## 全局笔记目录索引")
        head = full_text[:cutoff].strip() if cutoff != -1 else full_text[:12000].strip()
        lines = [
            head,
            "",
            "## 分卷索引（GDoc Size-Safe Part Index）",
            "",
            f"由于全量目录超过单份 Google Doc 安全转换上限，已自动切分为 **{len(part_names)}** 个分卷：",
            "",
        ]
        for idx, pname in enumerate(part_names, start=1):
            lines.append(f"- Part {idx}: `{pname}`")
        return "\n".join(lines) + "\n"

    def _upload_single_markdown_gdoc(
        self,
        source_path: Path,
        md_text: str,
        doc_title: str,
        remote_dir: str,
        *,
        asset_base_dir: Path | None = None,
    ) -> None:
        has_local_media = asset_base_dir is not None and "](media/" in md_text
        want_embed = bool(self.cfg.gdrive.embed_images_in_gdoc and has_local_media)
        mode = self.cfg.gdrive.gdoc_upload_mode.lower().strip()
        use_native_md = False
        if mode == "md" and not want_embed:
            caps = self.probe_rclone_capabilities()
            use_native_md = caps.supports_md_import

        if use_native_md:
            self._run(
                [
                    "copy",
                    str(source_path),
                    remote_dir,
                    "--drive-import-formats",
                    "md",
                    "--drive-export-formats",
                    "md",
                    "--drive-allow-import-name-change",
                ]
            )
            return

        # Default robust HTML -> Google Docs conversion preserving headings, tables, code, and optional inline images
        def _upload_html(embed: bool) -> None:
            html_content = render_markdown_to_gdoc_html(
                md_text,
                title=doc_title,
                asset_base_dir=asset_base_dir,
                embed_images=embed,
                max_inline_image_bytes=self.cfg.gdrive.max_inline_image_bytes,
                max_html_bytes=self.cfg.gdrive.max_gdoc_html_bytes,
            )
            tmp_dir = Path(tempfile.mkdtemp(prefix="qih_gdoc_html_"))
            try:
                html_file = tmp_dir / f"{doc_title}.html"
                html_file.write_text(html_content, encoding="utf-8-sig")
                self._run(
                    [
                        "copy",
                        str(html_file),
                        remote_dir,
                        "--drive-import-formats",
                        "html",
                        "--drive-export-formats",
                        "html",
                        "--drive-allow-import-name-change",
                    ]
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        try:
            _upload_html(want_embed)
        except RuntimeError:
            if not want_embed:
                raise
            _upload_html(False)

    def sync_media_dir(self, local_media_dir: Path, remote_subdir: str) -> int:
        """Sync lossless raw binary media files (PNG/JPG/WEBP) for a scoped batch."""
        local_media_dir = Path(local_media_dir)
        if not local_media_dir.exists():
            return 0
        files = [p for p in local_media_dir.iterdir() if p.is_file()]
        if not files:
            return 0
        remote_dir = f"{self.remote_root()}/{remote_subdir.strip('/')}"
        self._run(["mkdir", remote_dir])
        self._run(["sync", str(local_media_dir), remote_dir])
        return len(files)

    def copy_media_dir(self, local_media_dir: Path, remote_subdir: str) -> int:
        """Cumulatively copy lossless raw binary media files without deleting prior files."""
        local_media_dir = Path(local_media_dir)
        if not local_media_dir.exists():
            return 0
        files = [p for p in local_media_dir.iterdir() if p.is_file()]
        if not files:
            return 0
        remote_dir = f"{self.remote_root()}/{remote_subdir.strip('/')}"
        self._run(["mkdir", remote_dir])
        self._run(["copy", str(local_media_dir), remote_dir])
        return len(files)

    def sync_markdown_batch_dir(
        self,
        local_md_files: list[Path],
        batch_id: str,
        asset_base_dir: Path | None = None,
    ) -> list[str]:
        """Sync a single `05_Intel_Batches/<batch_id>` subdir cleanly to prevent duplicate GDocs."""
        clean_batch_id = batch_id.strip()
        if (
            not clean_batch_id
            or "/" in clean_batch_id
            or "\\" in clean_batch_id
            or ".." in clean_batch_id
            or clean_batch_id in {".", ""}
        ):
            raise ValueError(f"Unsafe batch_id for scoped rclone sync: {batch_id!r}")

        remote_dir = f"{self.remote_root()}/{self.cfg.gdrive.batches_dir}/{clean_batch_id}"
        limit = self.cfg.gdrive.max_gdoc_markdown_bytes

        raw_docs: list[tuple[str, str]] = []
        has_local_media = False
        for local_md in local_md_files:
            md_path = Path(local_md).resolve()
            if not md_path.exists():
                raise FileNotFoundError(f"Markdown file not found: {md_path}")
            raw_text = md_path.read_text(encoding="utf-8")
            if "](media/" in raw_text:
                has_local_media = True
            stem = md_path.stem

            if len(raw_text.encode("utf-8")) <= limit:
                raw_docs.append((stem, raw_text))
            else:
                parts = split_markdown_by_size(raw_text, max_bytes=limit, doc_label=stem)
                part_names = [f"{stem}_part{i}" for i in range(1, len(parts) + 1)]
                overview_md = self._build_overview_markdown(stem, raw_text, part_names)
                raw_docs.append((stem, overview_md))
                raw_docs.extend(zip(part_names, parts))

        want_embed = bool(
            self.cfg.gdrive.embed_images_in_gdoc and asset_base_dir is not None and has_local_media
        )
        mode = self.cfg.gdrive.gdoc_upload_mode.lower().strip()
        use_native_md = False
        if mode == "md" and not want_embed:
            caps = self.probe_rclone_capabilities()
            use_native_md = caps.supports_md_import
        fmt = "md" if use_native_md else "html"
        staged_names = [doc_title for doc_title, _ in raw_docs]

        def _stage_and_sync(embed_flag: bool) -> None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="qih_batch_sync_"))
            try:
                for doc_title, md_body in raw_docs:
                    if fmt == "md":
                        (tmp_dir / f"{doc_title}.md").write_text(md_body, encoding="utf-8")
                    else:
                        html_content = render_markdown_to_gdoc_html(
                            md_body,
                            title=doc_title,
                            asset_base_dir=asset_base_dir,
                            embed_images=embed_flag,
                            max_inline_image_bytes=self.cfg.gdrive.max_inline_image_bytes,
                            max_html_bytes=self.cfg.gdrive.max_gdoc_html_bytes,
                        )
                        (tmp_dir / f"{doc_title}.html").write_text(
                            html_content, encoding="utf-8-sig"
                        )

                self._run(["mkdir", remote_dir])
                self._run(
                    [
                        "sync",
                        str(tmp_dir),
                        remote_dir,
                        "--exclude",
                        "media/**",
                        "--drive-import-formats",
                        fmt,
                        "--drive-export-formats",
                        fmt,
                        "--drive-allow-import-name-change",
                    ]
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        try:
            _stage_and_sync(want_embed)
        except RuntimeError:
            if not want_embed or fmt != "html":
                raise
            _stage_and_sync(False)

        return staged_names

    def upload_csv_as_gsheet(self, local_csv: Path, remote_subdir: str) -> None:
        local_csv = Path(local_csv).resolve()
        if not local_csv.exists():
            raise FileNotFoundError(f"CSV file not found: {local_csv}")
        remote_dir = f"{self.remote_root()}/{remote_subdir.strip('/')}"
        self._run(
            [
                "copy",
                str(local_csv),
                remote_dir,
                "--drive-import-formats",
                "csv",
                "--drive-export-formats",
                "csv",
                "--drive-allow-import-name-change",
            ]
        )

    def publish_batch(self, compiled: dict[str, Any]) -> dict[str, Any]:
        self.ensure_cloud_layout()
        batch_id = compiled["batch_id"]
        batch_remote = f"{self.cfg.gdrive.batches_dir}/{batch_id}"
        batch_dir = (
            Path(compiled["batch_dir"])
            if compiled.get("batch_dir")
            else Path(compiled["manifest_path"]).parent
        )

        batch_sources = [Path(p) for p in compiled["bundle_files"]] + [
            Path(compiled["manifest_path"])
        ]
        uploaded = self.sync_markdown_batch_dir(
            batch_sources, batch_id, asset_base_dir=batch_dir
        )

        media_uploaded = 0
        if compiled.get("media_files") and compiled.get("media_dir"):
            media_uploaded = self.sync_media_dir(
                Path(compiled["media_dir"]), f"{batch_remote}/media"
            )

        dossiers_dir = self.cfg.gdrive.dossiers_dir
        for epath in compiled.get("entity_files", []):
            ep = Path(epath)
            self.upload_markdown_as_gdoc(
                ep, dossiers_dir, asset_base_dir=ep.parent
            )

        entity_media_uploaded = 0
        if compiled.get("entity_media_files") and compiled.get("entity_media_dir"):
            entity_media_uploaded = self.copy_media_dir(
                Path(compiled["entity_media_dir"]), f"{dossiers_dir}/media"
            )

        if reg_csv := compiled.get("registry_csv"):
            self.upload_csv_as_gsheet(Path(reg_csv), self.cfg.gdrive.index_dir)

        if self.state:
            self.state.record_sync(
                "publish_batch",
                f"{self.remote_root()}/{batch_remote}",
                "success",
                {
                    "uploaded_docs": uploaded,
                    "media_uploaded": media_uploaded,
                    "entity_media_uploaded": entity_media_uploaded,
                },
            )
        return {
            "remote_dir": f"{self.remote_root()}/{batch_remote}",
            "uploaded": uploaded,
            "media_uploaded": media_uploaded,
            "entity_media_uploaded": entity_media_uploaded,
        }

    def _is_native_gdoc_entry(self, entry: dict[str, Any]) -> bool:
        mime = str(entry.get("MimeType") or "").lower()
        if mime == "application/vnd.google-apps.document":
            return True
        size = entry.get("Size")
        if isinstance(size, int) and size >= 0:
            return False
        if size == -1:
            return True
        name = str(entry.get("Name") or "")
        return Path(name).suffix.lower() not in {".md", ".txt", ".markdown"}

    def pull_gemini_workspace(
        self,
        remote_file: str | None = None,
        source_batch: str | None = None,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        """Export finalized docs from `08_Gemini_Workspace/` into `${PKM_ROOT}/01_Inbox/` safely."""
        gw_dir = self.cfg.gdrive.gemini_workspace_dir
        workspace_remote = f"{self.remote_root()}/{gw_dir}"
        ls_res = self._run(["lsjson", workspace_remote])
        entries = json.loads(ls_res.stdout or "[]")
        if not isinstance(entries, list):
            return []

        targets: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("IsDir"):
                continue
            name = str(entry.get("Name") or "")
            rid = str(entry.get("ID") or entry.get("Path") or name)
            if remote_file:
                rf_stem = Path(remote_file).stem
                if remote_file not in {name, Path(name).stem} and rf_stem != Path(name).stem:
                    continue
            if not remote_file and self.state and self.state.is_pulled(rid):
                continue
            targets.append(entry)

        if not targets:
            return []

        caps = self.probe_rclone_capabilities()
        export_fmt = "md" if caps.supports_md_export else "html"
        pulled_reports: list[dict[str, Any]] = []

        if dry_run:
            for entry in targets:
                is_gdoc = self._is_native_gdoc_entry(entry)
                pulled_reports.append(
                    {
                        "remote_name": entry.get("Name"),
                        "remote_id": entry.get("ID") or entry.get("Name"),
                        "local_path": f"{self.cfg.pkm.root}/01_Inbox/{Path(str(entry.get('Name'))).stem}.md (dry-run)",
                        "export_format": export_fmt if is_gdoc else Path(str(entry.get("Name"))).suffix.lstrip(".") or "raw",
                    }
                )
            return pulled_reports

        tmp_dir = Path(tempfile.mkdtemp(prefix="qih_pull_"))
        try:
            for entry in targets:
                name = str(entry.get("Name") or "synthesis")
                stem = Path(name).stem
                rid = str(entry.get("ID") or entry.get("Path") or name)
                is_gdoc = self._is_native_gdoc_entry(entry)

                if not is_gdoc:
                    self._run(["copy", f"{workspace_remote}/{name}", str(tmp_dir)])
                else:
                    try:
                        self._run(
                            [
                                "copy",
                                f"{workspace_remote}/{stem}.{export_fmt}",
                                str(tmp_dir),
                                "--drive-export-formats",
                                export_fmt,
                            ]
                        )
                    except Exception:
                        if export_fmt == "html":
                            raise
                        # Fallback to HTML export with matching `.html` virtual remote path
                        self._run(
                            [
                                "copy",
                                f"{workspace_remote}/{stem}.html",
                                str(tmp_dir),
                                "--drive-export-formats",
                                "html",
                            ]
                        )

                # Locate downloaded file in tmp_dir
                downloaded = self._locate_downloaded_file(tmp_dir, stem)
                if downloaded is None:
                    continue

                if downloaded.suffix.lower() in {".html", ".htm"}:
                    md_body = html_to_markdown(downloaded.read_text(encoding="utf-8-sig", errors="replace"))
                else:
                    md_body = downloaded.read_text(encoding="utf-8-sig", errors="replace")

                final_md = self._ensure_inbox_frontmatter(
                    md_body, source_batch=source_batch or self.cfg.gdrive.gemini_workspace_dir
                )
                out_path = safe_inbox_write(
                    self.cfg.pkm_root_path,
                    f"{Path(name).stem}.md",
                    final_md,
                    inbox_subdir=self.cfg.pkm.inbox_subdir,
                )
                if self.state:
                    self.state.record_pull(rid, name, out_path)
                pulled_reports.append(
                    {
                        "remote_name": name,
                        "remote_id": rid,
                        "local_path": str(out_path),
                        "export_format": downloaded.suffix.lstrip("."),
                    }
                )
                # Clean downloaded file before next entry
                downloaded.unlink(missing_ok=True)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return pulled_reports

    def _locate_downloaded_file(self, tmp_dir: Path, expected_stem: str) -> Path | None:
        files = [p for p in tmp_dir.iterdir() if p.is_file()]
        for p in files:
            if p.stem == expected_stem:
                return p
        return files[0] if files else None

    def _ensure_inbox_frontmatter(self, md_text: str, source_batch: str) -> str:
        fm, body = parse_frontmatter(md_text)
        now_iso = datetime.now(timezone.utc).isoformat()
        merged = {
            "type": fm.get("type") or "intel_synthesis",
            "source_batch": fm.get("source_batch") or source_batch,
            "ingested_at": fm.get("ingested_at") or now_iso,
            "status": fm.get("status") or "inbox_review",
        }
        for k, v in fm.items():
            if k not in merged:
                merged[k] = v

        fm_lines = ["---"]
        for k, v in merged.items():
            fm_lines.append(f"{k}: {v}")
        fm_lines.append("---")
        return "\n".join(fm_lines) + "\n\n" + body.lstrip()
