"""Deterministic GitHub ecosystem detection and lossless corpus builder for X authors."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from grh.models import IntelItem

GITHUB_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)"
    r"(?:/(?P<repo>[A-Za-z0-9._-]+))?",
    re.IGNORECASE,
)

GITHUB_RESERVED_OWNERS = {
    "features",
    "topics",
    "trending",
    "explore",
    "sponsors",
    "orgs",
    "settings",
    "marketplace",
    "login",
    "signup",
    "about",
    "pricing",
    "enterprise",
    "apps",
    "collections",
    "events",
    "security",
    "solutions",
    "customer-stories",
}

MAX_README_REPOS = 10
MAX_TREE_REPOS = 6


def detect_github_owner(items: list[IntelItem], author_handle: str) -> str | None:
    """Detect the dominant GitHub owner referenced by `author_handle` across X items."""
    target_author = author_handle.lstrip("@").strip().lower()
    if not target_author:
        return None

    counts: Counter[str] = Counter()
    canonical_case: dict[str, str] = {}
    first_seen_idx: dict[str, int] = {}
    seq = 0

    for item in items:
        if (item.author_handle or "").lstrip("@").strip().lower() != target_author:
            continue
        candidates: list[str] = []
        if isinstance(item.metadata, dict):
            exp = item.metadata.get("expanded_urls")
            if isinstance(exp, list):
                candidates.extend(str(u) for u in exp if u)
            card_u = item.metadata.get("card_url")
            if card_u:
                candidates.append(str(card_u))
        if item.raw_text:
            candidates.append(item.raw_text)

        item_owners_seen: set[str] = set()
        for text in candidates:
            for match in GITHUB_URL_RE.finditer(text):
                owner = match.group("owner").strip()
                owner_lower = owner.lower()
                if not owner or owner_lower in GITHUB_RESERVED_OWNERS:
                    continue
                if owner_lower not in canonical_case:
                    canonical_case[owner_lower] = owner
                    first_seen_idx[owner_lower] = seq
                    seq += 1
                if owner_lower not in item_owners_seen:
                    counts[owner_lower] += 1
                    item_owners_seen.add(owner_lower)

    if not counts:
        return None

    best_lower = min(
        counts.keys(),
        key=lambda k: (-counts[k], first_seen_idx[k]),
    )
    return canonical_case[best_lower]


def _select_top_tree_repos(non_fork_repos: list[dict[str, Any]], gh_user: str) -> list[dict[str, Any]]:
    gh_lower = gh_user.lower()
    candidates = [r for r in non_fork_repos if str(r.get("name") or "").lower() != gh_lower]
    if not candidates:
        candidates = list(non_fork_repos)

    by_stars = sorted(
        candidates,
        key=lambda r: (int(r.get("stargazers_count") or 0), str(r.get("updated_at") or "")),
        reverse=True,
    )
    by_recent = sorted(
        candidates,
        key=lambda r: (str(r.get("updated_at") or ""), int(r.get("stargazers_count") or 0)),
        reverse=True,
    )

    chosen: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for bucket in (by_stars[:3], by_recent):
        for r in bucket:
            name = str(r.get("name") or "")
            if name and name not in seen_names:
                chosen.append(r)
                seen_names.add(name)
            if len(chosen) >= MAX_TREE_REPOS:
                return chosen
    return chosen


def _fetch_json(client: httpx.Client, url: str) -> Any:
    resp = client.get(
        url,
        headers={
            "User-Agent": "gdrive-research-hub",
            "Accept": "application/vnd.github+json",
        },
    )
    resp.raise_for_status()
    return resp.json()


def _fetch_raw_text(
    client: httpx.Client, gh_user: str, repo: str, branch: str, rel_path: str
) -> str | None:
    url = f"https://raw.githubusercontent.com/{gh_user}/{repo}/{branch}/{rel_path}"
    resp = client.get(url, headers={"User-Agent": "gdrive-research-hub"})
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.text


def _is_interesting_config_or_spec(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    lower = norm.lower()
    if lower.endswith("cargo.lock") or lower.endswith(".lock"):
        return False
    fname = lower.rsplit("/", 1)[-1]
    if norm in {"Cargo.toml", "pyproject.toml", "strategy_config.toml.example"}:
        return True
    if fname.endswith(".toml.example"):
        return True
    if lower.startswith("specs/") and lower.endswith(".md"):
        return True
    return False


def build_github_ecosystem_corpus(
    gh_user: str,
    out_path: Path,
    x_handle: str,
    display_name: str = "",
    max_total_bytes: int = 250_000,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch GitHub profile, repo inventory, READMEs, trees, and specs under a strict byte cap."""
    owns_client = client is None
    active_client = client or httpx.Client(timeout=25.0, follow_redirects=True)
    warnings: list[str] = []

    try:
        try:
            user_info = _fetch_json(active_client, f"https://api.github.com/users/{gh_user}")
            repos_raw = _fetch_json(
                active_client,
                f"https://api.github.com/users/{gh_user}/repos?per_page=100&sort=updated",
            )
        except Exception as exc:
            return {
                "written": False,
                "gh_user": gh_user,
                "warning": f"GitHub API fetch failed for {gh_user}: {exc}",
            }

        if not isinstance(user_info, dict) or not isinstance(repos_raw, list):
            return {
                "written": False,
                "gh_user": gh_user,
                "warning": f"Unexpected GitHub API payload for {gh_user}",
            }

        non_fork_repos = [
            r for r in repos_raw if isinstance(r, dict) and not bool(r.get("fork"))
        ]
        non_fork_repos.sort(
            key=lambda r: (str(r.get("updated_at") or ""), int(r.get("stargazers_count") or 0)),
            reverse=True,
        )
        branch_by_repo = {
            str(r.get("name")): str(r.get("default_branch") or "main")
            for r in non_fork_repos
            if r.get("name")
        }

        top_repos_summary = [
            {
                "name": str(r.get("name") or ""),
                "language": str(r.get("language") or "-"),
                "stars": int(r.get("stargazers_count") or 0),
                "updated_at": str(r.get("updated_at") or "")[:10],
                "description": str(r.get("description") or "-"),
                "url": str(r.get("html_url") or f"https://github.com/{gh_user}/{r.get('name')}"),
            }
            for r in non_fork_repos[:6]
        ]

        header_lines: list[str] = [
            f"# `@{x_handle}`"
            + (f" (`{display_name}`)" if display_name else "")
            + f" GitHub 生态档案 (`github.com/{gh_user}`)",
            "",
            "## 1. GitHub 账号画像与非 Fork 仓库台账",
            "",
            f"- **GitHub Login**: `{user_info.get('login') or gh_user}` (https://github.com/{gh_user})",
            f"- **Display Name**: `{user_info.get('name') or '-'}`",
            f"- **Company**: `{user_info.get('company') or '-'}`",
            f"- **Bio**: `{user_info.get('bio') or '-'}`",
            f"- **Public Repos**: `{user_info.get('public_repos', len(repos_raw))}` | "
            f"**Non-Fork Repos**: `{len(non_fork_repos)}` | "
            f"**Followers**: `{user_info.get('followers', 0)}` | "
            f"**Following**: `{user_info.get('following', 0)}`",
            f"- **Created**: `{user_info.get('created_at') or '-'}` | **Updated**: `{user_info.get('updated_at') or '-'}`",
            "",
            "| Repository | Language | Stars | Forks | Default Branch | Updated At | Description | URL |",
            "|---|---|---:|---:|---|---|---|---|",
        ]
        for r in non_fork_repos:
            desc = str(r.get("description") or "-").replace("|", "\\|").replace("\n", " ")
            r_name = str(r.get("name") or "")
            r_url = str(r.get("html_url") or f"https://github.com/{gh_user}/{r_name}")
            header_lines.append(
                f"| `{r_name}` | {r.get('language') or '-'} | {int(r.get('stargazers_count') or 0)} | "
                f"{int(r.get('forks_count') or 0)} | `{r.get('default_branch') or 'main'}` | "
                f"`{str(r.get('updated_at') or '')[:10]}` | {desc} | {r_url} |"
            )

        sections: list[str] = ["\n".join(header_lines)]
        used_bytes = len(sections[0].encode("utf-8"))

        def _append_section(block: str) -> bool:
            nonlocal used_bytes
            block_bytes = len(("\n\n" + block).encode("utf-8"))
            if used_bytes + block_bytes > max_total_bytes:
                return False
            sections.append(block)
            used_bytes += block_bytes
            return True

        tree_repos = _select_top_tree_repos(non_fork_repos, gh_user)
        trees_by_repo: dict[str, list[str]] = {}
        for r in tree_repos:
            r_name = str(r.get("name") or "")
            branch = branch_by_repo.get(r_name, "main")
            try:
                tree_data = _fetch_json(
                    active_client,
                    f"https://api.github.com/repos/{gh_user}/{r_name}/git/trees/{branch}?recursive=1",
                )
                if isinstance(tree_data, dict) and isinstance(tree_data.get("tree"), list):
                    trees_by_repo[r_name] = [
                        str(entry["path"])
                        for entry in tree_data["tree"]
                        if isinstance(entry, dict) and entry.get("type") == "blob" and entry.get("path")
                    ]
            except Exception as exc:
                warnings.append(f"Tree fetch skipped for {r_name}: {exc}")

        readme_candidates = [
            r for r in non_fork_repos if r.get("name")
        ][:MAX_README_REPOS]
        if readme_candidates:
            _append_section("## 2. 核心仓库 README")
            for idx, r in enumerate(readme_candidates, start=1):
                r_name = str(r["name"])
                branch = branch_by_repo.get(r_name, "main")
                readme_txt: str | None = None
                for cand in ("README.md", "readme.md", "README.MD"):
                    try:
                        readme_txt = _fetch_raw_text(active_client, gh_user, r_name, branch, cand)
                        if readme_txt is not None:
                            break
                    except Exception as exc:
                        warnings.append(f"README fetch failed for {r_name}/{cand}: {exc}")
                        break
                if readme_txt:
                    block = (
                        f"### 2.{idx} `{gh_user}/{r_name}` (`{branch}`)\n\n"
                        f"- **Repo URL**: https://github.com/{gh_user}/{r_name}\n\n"
                        f"{readme_txt.strip()}"
                    )
                    if not _append_section(block):
                        warnings.append(f"Byte cap ({max_total_bytes}) reached before README of {r_name}.")
                        break

        if trees_by_repo:
            _append_section("## 3. 核心仓库文件树、配置示例与 Specs")
            for r_name, paths in trees_by_repo.items():
                tree_preview = "\n".join(paths[:200])
                if len(paths) > 200:
                    tree_preview += f"\n... ({len(paths) - 200} more files)"
                tree_block = (
                    f"### 3.Tree `{r_name}` ({len(paths)} files)\n\n"
                    f"```text\n{tree_preview}\n```"
                )
                if not _append_section(tree_block):
                    warnings.append(f"Byte cap reached before tree of {r_name}.")
                    break

                branch = branch_by_repo.get(r_name, "main")
                extra_files = sorted(p for p in paths if _is_interesting_config_or_spec(p))
                for rel_path in extra_files:
                    try:
                        txt = _fetch_raw_text(active_client, gh_user, r_name, branch, rel_path)
                    except Exception as exc:
                        warnings.append(f"Raw fetch failed for {r_name}/{rel_path}: {exc}")
                        continue
                    if txt is None:
                        continue
                    ext = Path(rel_path).suffix.lstrip(".") or "text"
                    if rel_path.lower().endswith(".md"):
                        file_block = f"#### `{r_name}/{rel_path}`\n\n{txt.strip()}"
                    else:
                        file_block = f"#### `{r_name}/{rel_path}`\n\n```{ext}\n{txt.strip()}\n```"
                    if not _append_section(file_block):
                        warnings.append(f"Byte cap reached; skipped `{r_name}/{rel_path}`.")
                        break

        final_text = "\n\n".join(sections).rstrip() + "\n"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(final_text, encoding="utf-8")
        size_bytes = out_path.stat().st_size

        return {
            "written": True,
            "gh_user": str(user_info.get("login") or gh_user),
            "company": str(user_info.get("company") or "-"),
            "public_repos": int(user_info.get("public_repos") or len(repos_raw)),
            "non_fork_count": len(non_fork_repos),
            "top_repos": top_repos_summary,
            "out_path": str(out_path),
            "size_bytes": size_bytes,
            "warnings": warnings,
        }
    finally:
        if owns_client:
            active_client.close()
