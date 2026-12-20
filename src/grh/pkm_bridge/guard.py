"""Strict read/write boundary guardrails for local PKM access."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path


class PKMBoundaryViolationError(PermissionError):
    """Raised whenever an operation attempts to read/write outside permitted PKM boundaries."""


INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MULTI_UNDERSCORE_RE = re.compile(r"_+")


def sanitize_filename(name: str) -> str:
    """Sanitize filename for Windows/POSIX safety while preserving readable Chinese/ASCII."""
    cleaned = INVALID_WIN_CHARS_RE.sub("_", name).strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = MULTI_UNDERSCORE_RE.sub("_", cleaned)
    return cleaned or "untitled"


def assert_read_only_pkm_path(
    target: Path | str,
    pkm_root: Path | str,
    allowed_subdirs: tuple[str, ...] = ("05_Resources",),
) -> Path:
    """Verify `target` resolves strictly inside an allowed read-only PKM subdir."""
    root = Path(pkm_root).resolve()
    raw_target = Path(target)
    candidate = raw_target if raw_target.is_absolute() else (root / raw_target)
    resolved = candidate.resolve()

    for sub in allowed_subdirs:
        base = (root / sub).resolve()
        if resolved == base or resolved.is_relative_to(base):
            return resolved

    raise PKMBoundaryViolationError(
        f"Read path '{resolved}' escapes allowed PKM read-only dirs {allowed_subdirs} under '{root}'."
    )


def assert_allowed_pkm_write_path(
    target: Path | str,
    pkm_root: Path | str,
    inbox_subdir: str = "01_Inbox",
) -> Path:
    """Verify `target` resolves strictly inside `${PKM_ROOT}/<inbox_subdir>/` (file only)."""
    root = Path(pkm_root).resolve()
    inbox_dir = (root / inbox_subdir).resolve()

    raw_target = Path(target)
    candidate = raw_target if raw_target.is_absolute() else (inbox_dir / raw_target)
    resolved = candidate.resolve()

    if resolved == inbox_dir or not resolved.is_relative_to(inbox_dir):
        raise PKMBoundaryViolationError(
            f"Write path '{resolved}' is forbidden. Only files inside '{inbox_dir}' may be written."
        )
    return resolved


def safe_inbox_write(
    pkm_root: Path | str,
    filename: str,
    content: str,
    now: datetime | None = None,
    inbox_subdir: str = "01_Inbox",
) -> Path:
    """Write a markdown note strictly inside `${PKM_ROOT}/<inbox_subdir>/` without overwriting."""
    root = Path(pkm_root).resolve()
    inbox_dir = (root / inbox_subdir).resolve()
    if not root.exists():
        raise PKMBoundaryViolationError(f"PKM_ROOT does not exist: '{root}'")

    inbox_dir.mkdir(parents=True, exist_ok=True)

    raw_name = Path(filename).name
    stem = sanitize_filename(Path(raw_name).stem)
    ext = Path(raw_name).suffix.lower() or ".md"
    if ext != ".md":
        ext = ".md"

    candidate = assert_allowed_pkm_write_path(
        inbox_dir / f"{stem}{ext}", root, inbox_subdir=inbox_subdir
    )
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")

    if candidate.exists():
        candidate = assert_allowed_pkm_write_path(
            inbox_dir / f"{stem}_{stamp}{ext}", root, inbox_subdir=inbox_subdir
        )

    counter = 2
    while candidate.exists():
        candidate = assert_allowed_pkm_write_path(
            inbox_dir / f"{stem}_{stamp}_{counter}{ext}", root, inbox_subdir=inbox_subdir
        )
        counter += 1

    # Exclusive creation ("x") prevents race/overwrite bugs under all circumstances.
    with candidate.open("x", encoding="utf-8") as fh:
        fh.write(content)
    return candidate
