"""SQLite persistence state store for deduplication, cursors, and checkpoints."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from grh.models import EntityProfile, IntelItem


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class StateStore:
    """SQLite state store under data/state/crawl_state.sqlite."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS items (
                    item_id TEXT PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    url TEXT NOT NULL,
                    author_handle TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    raw_text TEXT NOT NULL,
                    parent_id TEXT,
                    thread_root_id TEXT,
                    hop_depth INTEGER NOT NULL DEFAULT 0,
                    score REAL,
                    domains_json TEXT NOT NULL DEFAULT '[]',
                    payload_json TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS entities (
                    entity_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    handle TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    discovered_from TEXT NOT NULL DEFAULT '',
                    high_value_reason TEXT NOT NULL DEFAULT '',
                    domains_json TEXT NOT NULL DEFAULT '[]',
                    max_score REAL NOT NULL DEFAULT 0.0,
                    last_crawled_at TEXT,
                    last_item_id TEXT,
                    max_depth_crawled INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS crawled_threads (
                    thread_id TEXT PRIMARY KEY,
                    seed_url TEXT NOT NULL,
                    author_handle TEXT NOT NULL DEFAULT '',
                    max_depth_crawled INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'collected',
                    max_score REAL NOT NULL DEFAULT 0.0,
                    candidate_handles_json TEXT NOT NULL DEFAULT '[]',
                    last_crawled_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    slug TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    max_hops INTEGER NOT NULL DEFAULT 2,
                    requests_used INTEGER NOT NULL DEFAULT 0,
                    checkpoint_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS sync_records (
                    sync_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_type TEXT NOT NULL,
                    target TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    synced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pulled_files (
                    remote_id TEXT PRIMARY KEY,
                    remote_name TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    pulled_at TEXT NOT NULL
                );
                """
            )
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(entities)").fetchall()
            }
            if "max_depth_crawled" not in cols:
                conn.execute(
                    "ALTER TABLE entities ADD COLUMN max_depth_crawled INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "UPDATE entities SET max_depth_crawled = 1 WHERE max_depth_crawled = 0 AND last_crawled_at IS NOT NULL"
                )

    def has_item(self, item_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM items WHERE item_id = ?", (item_id,)).fetchone()
            return row is not None

    def upsert_item(self, item: IntelItem) -> None:
        now = utc_now_iso()
        score_val = item.score_result.score if item.score_result else None
        domains_json = json.dumps(
            item.score_result.domains if item.score_result else [], ensure_ascii=False
        )
        payload_json = item.model_dump_json()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO items (
                    item_id, source_type, platform, url, author_handle, created_at,
                    raw_text, parent_id, thread_root_id, hop_depth, score, domains_json,
                    payload_json, first_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                    score = COALESCE(excluded.score, items.score),
                    domains_json = CASE
                        WHEN excluded.domains_json != '[]' THEN excluded.domains_json
                        ELSE items.domains_json
                    END,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    item.item_id,
                    item.source_type,
                    item.platform,
                    item.url,
                    item.author_handle,
                    item.created_at,
                    item.raw_text,
                    item.parent_id,
                    item.thread_root_id,
                    item.hop_depth,
                    score_val,
                    domains_json,
                    payload_json,
                    now,
                    now,
                ),
            )

    def get_entity(self, entity_id: str) -> EntityProfile | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE entity_id = ?", (entity_id,)
            ).fetchone()
            if not row:
                return None
            return EntityProfile(
                entity_id=row["entity_id"],
                platform=row["platform"],
                handle=row["handle"],
                display_name=row["display_name"],
                discovered_from=row["discovered_from"],
                high_value_reason=row["high_value_reason"],
                domains=json.loads(row["domains_json"] or "[]"),
                max_score=float(row["max_score"] or 0.0),
                last_crawled_at=row["last_crawled_at"],
                last_item_id=row["last_item_id"],
                max_depth_crawled=int(row["max_depth_crawled"] or 0),
            )

    def should_incremental_crawl(
        self, entity_id: str, within_days: int = 7, now: datetime | None = None
    ) -> tuple[bool, str | None]:
        """Return (use_incremental_cursor, last_item_id) when crawled within window."""
        entity = self.get_entity(entity_id)
        if not entity or not entity.last_crawled_at:
            return False, None
        last_dt = _parse_iso(entity.last_crawled_at)
        if not last_dt:
            return False, entity.last_item_id
        current = now or datetime.now(timezone.utc)
        is_recent = (current - last_dt) <= timedelta(days=within_days)
        return (is_recent and bool(entity.last_item_id)), entity.last_item_id

    def upsert_entity(self, entity: EntityProfile) -> None:
        now = utc_now_iso()
        existing = self.get_entity(entity.entity_id)
        merged_domains = sorted(set((existing.domains if existing else []) + entity.domains))
        max_score = max(entity.max_score, existing.max_score if existing else 0.0)
        last_item_id = _pick_newer_item_id(
            entity.last_item_id, existing.last_item_id if existing else None
        )
        last_crawled_at = entity.last_crawled_at or (
            existing.last_crawled_at if existing else None
        )
        display_name = entity.display_name or (existing.display_name if existing else "")
        discovered_from = (
            existing.discovered_from if existing and existing.discovered_from else entity.discovered_from
        )
        high_value_reason = entity.high_value_reason or (
            existing.high_value_reason if existing else ""
        )
        max_depth_crawled = max(
            entity.max_depth_crawled, existing.max_depth_crawled if existing else 0
        )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO entities (
                    entity_id, platform, handle, display_name, discovered_from,
                    high_value_reason, domains_json, max_score, last_crawled_at,
                    last_item_id, max_depth_crawled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    discovered_from = excluded.discovered_from,
                    high_value_reason = excluded.high_value_reason,
                    domains_json = excluded.domains_json,
                    max_score = excluded.max_score,
                    last_crawled_at = excluded.last_crawled_at,
                    last_item_id = excluded.last_item_id,
                    max_depth_crawled = MAX(entities.max_depth_crawled, excluded.max_depth_crawled),
                    updated_at = excluded.updated_at
                """,
                (
                    entity.entity_id,
                    entity.platform,
                    entity.handle,
                    display_name,
                    discovered_from,
                    high_value_reason,
                    json.dumps(merged_domains, ensure_ascii=False),
                    max_score,
                    last_crawled_at,
                    last_item_id,
                    max_depth_crawled,
                    now,
                ),
            )

    def list_entities(self) -> list[EntityProfile]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entities ORDER BY max_score DESC, updated_at DESC"
            ).fetchall()
            return [
                EntityProfile(
                    entity_id=row["entity_id"],
                    platform=row["platform"],
                    handle=row["handle"],
                    display_name=row["display_name"],
                    discovered_from=row["discovered_from"],
                    high_value_reason=row["high_value_reason"],
                    domains=json.loads(row["domains_json"] or "[]"),
                    max_score=float(row["max_score"] or 0.0),
                    last_crawled_at=row["last_crawled_at"],
                    last_item_id=row["last_item_id"],
                    max_depth_crawled=int(row["max_depth_crawled"] or 0),
                )
                for row in rows
            ]

    def is_entity_fresh_for_depth(
        self,
        entity_id: str,
        required_depth: int,
        within_days: int = 7,
        now: datetime | None = None,
    ) -> tuple[bool, EntityProfile | None]:
        """Return (True, entity) if entity was already crawled >= required_depth within cooldown."""
        entity = self.get_entity(entity_id)
        if not entity or not entity.last_crawled_at:
            return False, entity
        last_dt = _parse_iso(entity.last_crawled_at)
        if not last_dt:
            return False, entity
        current = now or datetime.now(timezone.utc)
        is_recent = (current - last_dt) <= timedelta(days=within_days)
        return (is_recent and entity.max_depth_crawled >= required_depth), entity

    def upsert_crawled_thread(
        self,
        thread_id: str,
        seed_url: str,
        author_handle: str,
        max_depth_crawled: int,
        status: str,
        max_score: float,
        candidate_handles: list[str],
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO crawled_threads (
                    thread_id, seed_url, author_handle, max_depth_crawled,
                    status, max_score, candidate_handles_json, last_crawled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    seed_url = excluded.seed_url,
                    author_handle = CASE
                        WHEN excluded.author_handle != '' THEN excluded.author_handle
                        ELSE crawled_threads.author_handle
                    END,
                    max_depth_crawled = MAX(crawled_threads.max_depth_crawled, excluded.max_depth_crawled),
                    status = excluded.status,
                    max_score = MAX(crawled_threads.max_score, excluded.max_score),
                    candidate_handles_json = CASE
                        WHEN excluded.candidate_handles_json != '[]' THEN excluded.candidate_handles_json
                        ELSE crawled_threads.candidate_handles_json
                    END,
                    last_crawled_at = excluded.last_crawled_at
                """,
                (
                    thread_id,
                    seed_url,
                    author_handle,
                    max_depth_crawled,
                    status,
                    max_score,
                    json.dumps(candidate_handles, ensure_ascii=False),
                    now,
                ),
            )

    def get_crawled_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawled_threads WHERE thread_id = ?", (thread_id,)
            ).fetchone()
            if not row:
                return None
            return {
                "thread_id": row["thread_id"],
                "seed_url": row["seed_url"],
                "author_handle": row["author_handle"],
                "max_depth_crawled": int(row["max_depth_crawled"] or 0),
                "status": row["status"],
                "max_score": float(row["max_score"] or 0.0),
                "candidate_handles": json.loads(row["candidate_handles_json"] or "[]"),
                "last_crawled_at": row["last_crawled_at"],
            }

    def is_thread_fresh_for_depth(
        self,
        thread_id: str,
        required_depth: int,
        within_days: int = 7,
        now: datetime | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Return (True, rec) if thread was already crawled >= required_depth within cooldown."""
        rec = self.get_crawled_thread(thread_id)
        if not rec or not rec.get("last_crawled_at"):
            return False, rec
        last_dt = _parse_iso(rec["last_crawled_at"])
        if not last_dt:
            return False, rec
        current = now or datetime.now(timezone.utc)
        is_recent = (current - last_dt) <= timedelta(days=within_days)
        return (is_recent and int(rec["max_depth_crawled"]) >= required_depth), rec

    def get_items_by_thread(self, thread_id: str) -> list[IntelItem]:
        norm_id = thread_id if thread_id.startswith("x:") else f"x:{thread_id}"
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM items
                WHERE thread_root_id = ? OR item_id = ?
                ORDER BY CASE WHEN item_id = ? THEN 0 ELSE 1 END, COALESCE(score, 0) DESC
                """,
                (norm_id, norm_id, norm_id),
            ).fetchall()
            return [IntelItem.model_validate_json(r["payload_json"]) for r in rows]

    def get_items_by_author(
        self, handle: str, min_score: float = 0.0
    ) -> list[IntelItem]:
        clean = handle.lstrip("@").strip()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM items
                WHERE LOWER(author_handle) = LOWER(?) AND COALESCE(score, 0.0) >= ?
                ORDER BY COALESCE(score, 0.0) DESC
                """,
                (clean, min_score),
            ).fetchall()
            return [IntelItem.model_validate_json(r["payload_json"]) for r in rows]

    def create_run(self, run_id: str, slug: str, max_hops: int = 2) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, slug, status, started_at, max_hops, requests_used, checkpoint_json
                ) VALUES (?, ?, 'running', ?, ?, 0, '{}')
                """,
                (run_id, slug, now, max_hops),
            )

    def save_run_checkpoint(
        self,
        run_id: str,
        requests_used: int,
        checkpoint: dict[str, Any],
        status: str = "running",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?, requests_used = ?, checkpoint_json = ?
                WHERE run_id = ?
                """,
                (status, requests_used, json.dumps(checkpoint, ensure_ascii=False), run_id),
            )

    def finish_run(
        self,
        run_id: str,
        status: str,
        requests_used: int,
        checkpoint: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?, finished_at = ?, requests_used = ?,
                    checkpoint_json = COALESCE(?, checkpoint_json)
                WHERE run_id = ?
                """,
                (
                    status,
                    now,
                    requests_used,
                    json.dumps(checkpoint, ensure_ascii=False) if checkpoint is not None else None,
                    run_id,
                ),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            return {
                "run_id": row["run_id"],
                "slug": row["slug"],
                "status": row["status"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "max_hops": row["max_hops"],
                "requests_used": row["requests_used"],
                "checkpoint": json.loads(row["checkpoint_json"] or "{}"),
            }

    def record_sync(
        self, sync_type: str, target: str, status: str, details: dict[str, Any] | None = None
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_records (sync_type, target, status, details_json, synced_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    sync_type,
                    target,
                    status,
                    json.dumps(details or {}, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )

    def is_pulled(self, remote_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM pulled_files WHERE remote_id = ?", (remote_id,)
            ).fetchone()
            return row is not None

    def record_pull(self, remote_id: str, remote_name: str, local_path: Path) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO pulled_files (remote_id, remote_name, local_path, pulled_at)
                VALUES (?, ?, ?, ?)
                """,
                (remote_id, remote_name, str(local_path), utc_now_iso()),
            )


def _pick_newer_item_id(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    a_num = a.split(":")[-1]
    b_num = b.split(":")[-1]
    if a_num.isdigit() and b_num.isdigit():
        return a if int(a_num) >= int(b_num) else b
    return a
