"""Dedicated SQLite WAL database (data/organizer.db) with schema migrations."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from app.config import DATA_DIR

ORGANIZER_DB = DATA_DIR / "organizer.db"
SCHEMA_VERSION = 1

# Valid item lifecycle states
STATES = (
    "DISCOVERED",
    "WAITING_SYNC",
    "WAITING_CLOUD",
    "FOUND",
    "NEEDS_REVIEW",
    "ALBUM_PENDING",
    "VERIFIED",
    "NOT_FOUND_RETRY",
    "PAUSED_AUTH_OR_LIMIT",
    "FAILED",
    "HISTORICAL_JXR_INDEXED",
    "UNSUPPORTED_VIDEO_HASH",
)


class OrganizerDB:
    """Thread-safe SQLite WAL store for organizer queue, conflicts, AI cache, and cleanup logs."""

    def __init__(self, db_path: Path | str | None = None):
        self.path = Path(db_path) if db_path else ORGANIZER_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_version (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL
                )
            """)
            row = self._conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
            cur_v = int(row["version"]) if row else 0
            if cur_v < 1:
                self._migrate_v1()
                self._conn.execute("INSERT OR REPLACE INTO schema_version (id, version) VALUES (1, 1)")
                self._conn.commit()

    def _migrate_v1(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                local_path TEXT UNIQUE NOT NULL,
                rel_path TEXT NOT NULL DEFAULT '',
                folder_name TEXT NOT NULL DEFAULT '',
                file_name TEXT NOT NULL,
                norm_name TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'image',
                file_size INTEGER NOT NULL DEFAULT 0,
                sha1 TEXT NOT NULL DEFAULT '',
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'DISCOVERED',
                source_kind TEXT NOT NULL DEFAULT 'live',
                syncthing_delivered INTEGER NOT NULL DEFAULT 0,
                cloud_media_key TEXT NOT NULL DEFAULT '',
                target_album_name TEXT NOT NULL DEFAULT '',
                target_album_id TEXT NOT NULL DEFAULT '',
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_check_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                verified_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_items_state_next ON items(state, next_check_at);
            CREATE INDEX IF NOT EXISTS idx_items_sha1 ON items(sha1);
            CREATE INDEX IF NOT EXISTS idx_items_source_state ON items(source_kind, state);

            CREATE TABLE IF NOT EXISTS conflicts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL UNIQUE,
                candidates_json TEXT NOT NULL DEFAULT '[]',
                chosen_media_key TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at REAL NOT NULL,
                resolved_at REAL NOT NULL DEFAULT 0,
                FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS ai_title_cache (
                norm_title TEXT PRIMARY KEY,
                raw_title TEXT NOT NULL,
                suggested_folder TEXT NOT NULL DEFAULT '',
                suggested_rule_json TEXT NOT NULL DEFAULT '{}',
                confidence REAL NOT NULL DEFAULT 0.0,
                reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                user_folder TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                prompt_version TEXT NOT NULL DEFAULT 'v1',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS album_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                local_folder TEXT UNIQUE NOT NULL,
                normalized_name TEXT NOT NULL,
                suggested_album_name TEXT NOT NULL,
                matched_album_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cleanup_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                local_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                sha1 TEXT NOT NULL DEFAULT '',
                cloud_media_key TEXT NOT NULL DEFAULT '',
                album_id TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL DEFAULT 'recycled',
                ts REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            );
        """)

    # ------------------------------------------------------------------ items
    def upsert_item(
        self,
        *,
        local_path: str,
        rel_path: str,
        folder_name: str,
        file_name: str,
        norm_name: str,
        media_type: str,
        file_size: int,
        sha1: str,
        mtime_ns: int,
        state: str = "DISCOVERED",
        source_kind: str = "live",
        target_album_name: str = "",
        target_album_id: str = "",
        next_check_at: float = 0.0,
    ) -> int:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT id, state FROM items WHERE local_path = ?", (local_path,)).fetchone()
            if row:
                # Never regress a VERIFIED item unless file content/size changed
                self._conn.execute(
                    """
                    UPDATE items
                    SET rel_path=?, folder_name=?, file_name=?, norm_name=?, media_type=?,
                        file_size=?, sha1=CASE WHEN ?!='' THEN ? ELSE sha1 END, mtime_ns=?,
                        target_album_name=CASE WHEN ?!='' THEN ? ELSE target_album_name END,
                        target_album_id=CASE WHEN ?!='' THEN ? ELSE target_album_id END,
                        updated_at=?
                    WHERE id=?
                    """,
                    (rel_path, folder_name, file_name, norm_name, media_type,
                     file_size, sha1, sha1, mtime_ns,
                     target_album_name, target_album_name,
                     target_album_id, target_album_id,
                     now, row["id"]),
                )
                self._conn.commit()
                return int(row["id"])

            cur = self._conn.execute(
                """
                INSERT INTO items (
                    local_path, rel_path, folder_name, file_name, norm_name, media_type,
                    file_size, sha1, mtime_ns, state, source_kind,
                    target_album_name, target_album_id, next_check_at, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (local_path, rel_path, folder_name, file_name, norm_name, media_type,
                 file_size, sha1, mtime_ns, state, source_kind,
                 target_album_name, target_album_id, next_check_at, now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def set_state(
        self,
        item_id: int,
        state: str,
        *,
        syncthing_delivered: int | None = None,
        cloud_media_key: str | None = None,
        target_album_name: str | None = None,
        target_album_id: str | None = None,
        retry_count: int | None = None,
        next_check_at: float | None = None,
        last_error: str | None = None,
        verified_at: float | None = None,
    ) -> None:
        fields = ["state=?", "updated_at=?"]
        vals: list = [state, time.time()]
        opt = {
            "syncthing_delivered": syncthing_delivered,
            "cloud_media_key": cloud_media_key,
            "target_album_name": target_album_name,
            "target_album_id": target_album_id,
            "retry_count": retry_count,
            "next_check_at": next_check_at,
            "last_error": last_error,
            "verified_at": verified_at,
        }
        for col, v in opt.items():
            if v is not None:
                fields.append(f"{col}=?")
                vals.append(v)
        vals.append(item_id)
        with self._lock:
            self._conn.execute(f"UPDATE items SET {', '.join(fields)} WHERE id=?", vals)
            self._conn.commit()

    def get_item(self, item_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            return dict(row) if row else None

    def get_item_by_path(self, local_path: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM items WHERE local_path=?", (local_path,)).fetchone()
            return dict(row) if row else None

    def next_due_item(self, now: float | None = None, source_kind: str = "live", bypass_grace: bool = False) -> dict | None:
        ts = now if now is not None else time.time()
        with self._lock:
            if bypass_grace:
                row = self._conn.execute(
                    """
                    SELECT * FROM items
                    WHERE source_kind = ?
                      AND state IN ('DISCOVERED', 'WAITING_SYNC', 'WAITING_CLOUD', 'NOT_FOUND_RETRY', 'FOUND', 'ALBUM_PENDING')
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """,
                    (source_kind,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM items
                    WHERE source_kind = ?
                      AND state IN ('DISCOVERED', 'WAITING_SYNC', 'WAITING_CLOUD', 'NOT_FOUND_RETRY', 'FOUND', 'ALBUM_PENDING')
                      AND next_check_at <= ?
                    ORDER BY created_at ASC, id ASC
                    LIMIT 1
                    """,
                    (source_kind, ts),
                ).fetchone()
            return dict(row) if row else None

    def list_folder_summary(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT folder_name,
                       COUNT(*) AS total,
                       SUM(CASE WHEN state='VERIFIED' THEN 1 ELSE 0 END) AS verified,
                       SUM(CASE WHEN state IN ('WAITING_SYNC','WAITING_CLOUD','NOT_FOUND_RETRY','ALBUM_PENDING') THEN 1 ELSE 0 END) AS pending,
                       MAX(target_album_name) AS target_album_name,
                       MAX(target_album_id) AS target_album_id
                FROM items
                WHERE state != 'HISTORICAL_JXR_INDEXED'
                GROUP BY folder_name
                ORDER BY folder_name COLLATE NOCASE ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_folder_album(self, folder_name: str, album_name: str, album_id: str) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE items
                SET target_album_name=?, target_album_id=?,
                    next_check_at=CASE WHEN state IN ('ALBUM_PENDING','WAITING_SYNC','WAITING_CLOUD') THEN 0 ELSE next_check_at END,
                    updated_at=?
                WHERE LOWER(folder_name)=LOWER(?) AND state != 'VERIFIED'
                """,
                (album_name, album_id, now, folder_name),
            )
            self._conn.commit()
            return cur.rowcount or 0

    def cleanup_jxr_history(self) -> int:
        """Mark any raw .jxr rows as HISTORICAL_JXR_INDEXED so they never clog the active lookup queue."""
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE items
                SET state='HISTORICAL_JXR_INDEXED', source_kind='historical', updated_at=?
                WHERE LOWER(local_path) LIKE '%.jxr' AND state != 'HISTORICAL_JXR_INDEXED'
                """,
                (time.time(),),
            )
            self._conn.commit()
            return cur.rowcount or 0

    def list_items(self, state: str = "", limit: int = 120) -> list[dict]:
        with self._lock:
            if state:
                rows = self._conn.execute(
                    "SELECT * FROM items WHERE state=? ORDER BY updated_at DESC LIMIT ?",
                    (state, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM items ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def counts_by_state(self) -> dict[str, int]:
        with self._lock:
            out = {s: 0 for s in STATES}
            out["total"] = 0
            out["historical_backlog"] = 0
            for r in self._conn.execute("SELECT state, source_kind, COUNT(*) AS c FROM items GROUP BY state, source_kind"):
                st = r["state"]
                cnt = int(r["c"])
                out[st] = out.get(st, 0) + cnt
                out["total"] += cnt
                if r["source_kind"] == "historical" and st not in ("VERIFIED", "FAILED", "HISTORICAL_JXR_INDEXED"):
                    out["historical_backlog"] += cnt
            out["open_conflicts"] = int(
                self._conn.execute("SELECT COUNT(*) FROM conflicts WHERE status='open'").fetchone()[0]
            )
            out["pending_titles"] = int(
                self._conn.execute("SELECT COUNT(*) FROM ai_title_cache WHERE status='pending'").fetchone()[0]
            )
            out["pending_albums"] = int(
                self._conn.execute("SELECT COUNT(*) FROM album_inbox WHERE status='pending'").fetchone()[0]
            )
            return out

    # ------------------------------------------------------------------ conflicts
    def add_conflict(self, item_id: int, candidates: list[dict]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conflicts (item_id, candidates_json, status, created_at)
                VALUES (?, ?, 'open', ?)
                ON CONFLICT(item_id) DO UPDATE SET candidates_json=excluded.candidates_json, status='open'
                """,
                (item_id, json.dumps(candidates, ensure_ascii=False), now),
            )
            self._conn.execute("UPDATE items SET state='NEEDS_REVIEW', updated_at=? WHERE id=?", (now, item_id))
            self._conn.commit()

    def list_conflicts(self, status: str = "open") -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*, i.local_path, i.file_name, i.folder_name, i.target_album_name, i.target_album_id
                FROM conflicts c JOIN items i ON c.item_id = i.id
                WHERE c.status = ?
                ORDER BY c.created_at DESC LIMIT 100
                """,
                (status,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["candidates"] = json.loads(d.get("candidates_json") or "[]")
                except Exception:
                    d["candidates"] = []
                out.append(d)
            return out

    def resolve_conflict(self, conflict_id: int, chosen_media_key: str, status: str = "resolved") -> bool:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT item_id FROM conflicts WHERE id=?", (conflict_id,)).fetchone()
            if not row:
                return False
            self._conn.execute(
                "UPDATE conflicts SET chosen_media_key=?, status=?, resolved_at=? WHERE id=?",
                (chosen_media_key, status, now, conflict_id),
            )
            if status == "resolved" and chosen_media_key:
                self._conn.execute(
                    "UPDATE items SET cloud_media_key=?, state='ALBUM_PENDING', next_check_at=0, updated_at=? WHERE id=?",
                    (chosen_media_key, now, row["item_id"]),
                )
            elif status == "ignored":
                self._conn.execute("UPDATE items SET state='FAILED', last_error='ignored by user', updated_at=? WHERE id=?",
                                   (now, row["item_id"]))
            self._conn.commit()
            return True

    # ------------------------------------------------------------------ AI cache
    def get_ai_title(self, norm_title: str) -> dict | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM ai_title_cache WHERE norm_title=?", (norm_title,)).fetchone()
            return dict(r) if r else None

    def upsert_ai_title(
        self,
        *,
        norm_title: str,
        raw_title: str,
        suggested_folder: str,
        suggested_rule: dict,
        confidence: float,
        reason: str,
        status: str = "pending",
        user_folder: str = "",
        model: str = "",
        prompt_version: str = "v1",
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ai_title_cache (
                    norm_title, raw_title, suggested_folder, suggested_rule_json, confidence,
                    reason, status, user_folder, model, prompt_version, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(norm_title) DO UPDATE SET
                    suggested_folder=excluded.suggested_folder,
                    suggested_rule_json=excluded.suggested_rule_json,
                    confidence=excluded.confidence,
                    reason=excluded.reason,
                    model=excluded.model,
                    prompt_version=excluded.prompt_version,
                    updated_at=excluded.updated_at
                """,
                (norm_title, raw_title, suggested_folder, json.dumps(suggested_rule, ensure_ascii=False),
                 confidence, reason, status, user_folder, model, prompt_version, now, now),
            )
            self._conn.commit()

    def set_ai_title_decision(self, norm_title: str, status: str, user_folder: str = "") -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE ai_title_cache SET status=?, user_folder=?, updated_at=? WHERE norm_title=?",
                (status, user_folder, time.time(), norm_title),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_ai_titles(self, status: str = "pending") -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ai_title_cache WHERE status=? ORDER BY updated_at DESC LIMIT 100",
                (status,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------ album inbox
    def upsert_album_inbox(self, local_folder: str, normalized_name: str, suggested_name: str, matched_id: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO album_inbox (local_folder, normalized_name, suggested_album_name, matched_album_id, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(local_folder) DO NOTHING
                """,
                (local_folder, normalized_name, suggested_name, matched_id, time.time()),
            )
            self._conn.commit()

    def list_album_inbox(self, status: str = "pending") -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM album_inbox WHERE status=? ORDER BY created_at DESC LIMIT 100",
                (status,),
            ).fetchall()
            return [dict(r) for r in rows]

    def resolve_album_inbox(self, inbox_id: int, status: str, album_id: str = "") -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM album_inbox WHERE id=?", (inbox_id,)).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE album_inbox SET status=?, matched_album_id=CASE WHEN ?!='' THEN ? ELSE matched_album_id END WHERE id=?",
                (status, album_id, album_id, inbox_id),
            )
            self._conn.commit()
            return dict(self._conn.execute("SELECT * FROM album_inbox WHERE id=?", (inbox_id,)).fetchone())

    # ------------------------------------------------------------------ cleanup & kv
    def list_cleanup_eligible(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM items
                WHERE state='VERIFIED'
                  AND LOWER(local_path) LIKE '%.avif'
                  AND cloud_media_key != ''
                  AND target_album_id != ''
                ORDER BY verified_at ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_cleanup(self, item: dict, action: str = "recycled") -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cleanup_log (item_id, local_path, file_size, sha1, cloud_media_key, album_id, action, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (item["id"], item["local_path"], item.get("file_size", 0), item.get("sha1", ""),
                 item.get("cloud_media_key", ""), item.get("target_album_id", ""), action, time.time()),
            )
            self._conn.commit()

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock:
            r = self._conn.execute("SELECT value FROM kv_meta WHERE key=?", (key,)).fetchone()
            return str(r["value"]) if r else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO kv_meta (key, value) VALUES (?, ?)", (key, str(value)))
            self._conn.commit()
