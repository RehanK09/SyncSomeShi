"""Lightweight persistent stats, crash-safe pause state, log capping, & activity ring buffer.

Stats persist in data/stats.json (seeded from existing SQLite DBs if missing).
Pause state persists atomically in data/state.json.
Activity events stay in a bounded 250-item deque (zero disk bloat).
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path

from .config import DATA_DIR

STATS_FILE = DATA_DIR / "stats.json"
STATE_FILE = DATA_DIR / "state.json"
CHANGES_FILE = DATA_DIR / "config_changes.json"

_LOCK = threading.RLock()
_LOADED = False
_STATS: dict = {
    "gpics_count": 0,
    "gpics_bytes": 0,
    "conversions_total": 0,
    "bytes_saved_total": 0,
    "last_auto_backup_ts": 0.0,
}

_PAUSE_DEFAULT = {
    "global_paused": False,
    "modules": {
        "syncthing": False,
        "converter": False,
        "gphotos": False,
        "png_cleanup": False,
    },
}

_FEED_LOCK = threading.Lock()
_FEED: deque[dict] = deque(maxlen=250)


def fmt_compact_bytes(n: int) -> str:
    """Format byte count as MB (< 1 GB) or GB (>= 1 GB)."""
    n = max(0, int(n or 0))
    if n < 1024 ** 3:
        mb = n / 1048576.0
        if 0 < mb < 10:
            return f"{mb:.1f} MB"
        return f"{mb:.0f} MB"
    return f"{n / 1073741824.0:.1f} GB"


def _atomic_json_write(path: Path, data: dict | list) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _seed_bytes_saved_from_state_db(conn: sqlite3.Connection) -> int:
    saved = 0
    try:
        rows = conn.execute("SELECT key, avif FROM done").fetchall()
        for key, avif in rows:
            try:
                jxr_sz = int(str(key).rsplit("|", 1)[1])
            except (ValueError, IndexError):
                continue
            if avif and os.path.isfile(avif):
                try:
                    avif_sz = os.path.getsize(avif)
                    if jxr_sz > avif_sz:
                        saved += (jxr_sz - avif_sz)
                except OSError:
                    pass
    except Exception:
        pass
    return saved


def _seed_from_dbs() -> dict:
    seeded = {
        "gpics_count": 0,
        "gpics_bytes": 0,
        "conversions_total": 0,
        "bytes_saved_total": 0,
        "last_auto_backup_ts": 0.0,
    }
    gp_db = DATA_DIR / "gphotos.db"
    if gp_db.is_file():
        try:
            with sqlite3.connect(str(gp_db)) as conn:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(file_size), 0) "
                    "FROM (SELECT sha1, MAX(file_size) AS file_size FROM uploaded GROUP BY sha1)"
                ).fetchone()
                if row:
                    seeded["gpics_count"] = int(row[0] or 0)
                    seeded["gpics_bytes"] = int(row[1] or 0)
        except Exception:
            pass
    st_db = DATA_DIR / "state.db"
    if st_db.is_file():
        try:
            with sqlite3.connect(str(st_db)) as conn:
                row = conn.execute("SELECT COUNT(*) FROM done").fetchone()
                if row:
                    seeded["conversions_total"] = int(row[0] or 0)
                seeded["bytes_saved_total"] = _seed_bytes_saved_from_state_db(conn)
        except Exception:
            pass
    return seeded


def _load_locked() -> None:
    global _LOADED, _STATS
    if _LOADED:
        return
    _LOADED = True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if STATS_FILE.is_file():
        try:
            raw = json.loads(STATS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _STATS["gpics_count"] = max(0, int(raw.get("gpics_count", 0) or 0))
                _STATS["gpics_bytes"] = max(0, int(raw.get("gpics_bytes", 0) or 0))
                _STATS["conversions_total"] = max(0, int(raw.get("conversions_total", 0) or 0))
                _STATS["bytes_saved_total"] = max(0, int(raw.get("bytes_saved_total", 0) or 0))
                _STATS["last_auto_backup_ts"] = float(raw.get("last_auto_backup_ts", 0.0) or 0.0)
                seeded = _seed_from_dbs()
                changed = False
                if seeded["gpics_count"] > _STATS["gpics_count"]:
                    _STATS["gpics_count"] = seeded["gpics_count"]
                    _STATS["gpics_bytes"] = max(_STATS["gpics_bytes"], seeded["gpics_bytes"])
                    changed = True
                if seeded["conversions_total"] > _STATS["conversions_total"]:
                    _STATS["conversions_total"] = seeded["conversions_total"]
                    changed = True
                if _STATS["bytes_saved_total"] == 0 and seeded["bytes_saved_total"] > 0:
                    _STATS["bytes_saved_total"] = seeded["bytes_saved_total"]
                    changed = True
                if changed:
                    _save_locked()
                return
        except Exception:
            pass
    _STATS = _seed_from_dbs()
    _save_locked()


def _save_locked() -> None:
    try:
        _atomic_json_write(STATS_FILE, _STATS)
    except OSError:
        pass


def get_stats() -> dict:
    with _LOCK:
        _load_locked()
        out = dict(_STATS)
        out["gpics_total_str"] = fmt_compact_bytes(out["gpics_bytes"])
        out["saved_total_str"] = fmt_compact_bytes(out["bytes_saved_total"])
        return out


def set_last_auto_backup_ts(ts: float) -> None:
    with _LOCK:
        _load_locked()
        _STATS["last_auto_backup_ts"] = float(ts)
        _save_locked()


def record_upload(file_size: int) -> None:
    with _LOCK:
        _load_locked()
        _STATS["gpics_count"] += 1
        _STATS["gpics_bytes"] += max(0, int(file_size or 0))
        _save_locked()


def record_conversion(bytes_saved: int = 0) -> None:
    with _LOCK:
        _load_locked()
        _STATS["conversions_total"] += 1
        if bytes_saved > 0:
            _STATS["bytes_saved_total"] += int(bytes_saved)
        _save_locked()


def record_space_saved(bytes_freed: int) -> None:
    if bytes_freed <= 0:
        return
    with _LOCK:
        _load_locked()
        _STATS["bytes_saved_total"] += int(bytes_freed)
        _save_locked()


# ----------------------------------------------------------------- pause state
def load_pause_state() -> dict:
    with _LOCK:
        state = copy.deepcopy(_PAUSE_DEFAULT)
        if STATE_FILE.is_file():
            try:
                raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state["global_paused"] = bool(raw.get("global_paused", False))
                    mods = raw.get("modules", {})
                    if isinstance(mods, dict):
                        for k in state["modules"]:
                            state["modules"][k] = bool(mods.get(k, False))
            except Exception:
                pass
        return state


def save_pause_state(state: dict) -> dict:
    with _LOCK:
        clean = copy.deepcopy(_PAUSE_DEFAULT)
        clean["global_paused"] = bool(state.get("global_paused", False))
        mods = state.get("modules", {})
        if isinstance(mods, dict):
            for k in clean["modules"]:
                clean["modules"][k] = bool(mods.get(k, False))
        try:
            _atomic_json_write(STATE_FILE, clean)
        except OSError:
            pass
        return clean


# ----------------------------------------------------------------- activity & logs
def push_event(action: str, filename: str, detail: str = "", level: str = "info") -> None:
    entry = {
        "ts": time.strftime("%H:%M:%S"),
        "epoch": time.time(),
        "action": action,
        "file": filename,
        "detail": detail,
        "level": level,
    }
    with _FEED_LOCK:
        _FEED.append(entry)


def recent_events(limit: int = 100) -> list[dict]:
    with _FEED_LOCK:
        items = list(_FEED)
    return items[-limit:]


def record_config_change(target_file: str, summary: str, snapshot_bak: str = "") -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        entries: list = []
        if CHANGES_FILE.is_file():
            try:
                raw = json.loads(CHANGES_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    entries = raw
            except Exception:
                entries = []
        entries.append({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "file": target_file,
            "summary": summary,
            "backup": snapshot_bak,
        })
        entries = entries[-40:]
        try:
            _atomic_json_write(CHANGES_FILE, entries)
        except OSError:
            pass


def get_config_changes(limit: int = 25) -> list[dict]:
    if not CHANGES_FILE.is_file():
        return []
    try:
        raw = json.loads(CHANGES_FILE.read_text(encoding="utf-8"))
        return list(reversed(raw[-limit:])) if isinstance(raw, list) else []
    except Exception:
        return []


def cap_data_logs(max_bytes: int = 512 * 1024) -> None:
    """Keep auxiliary log files in data/ capped safely so disk usage stays minimal."""
    for name in ("reorganize_log.log", "rename_tool.log"):
        p = DATA_DIR / name
        if not p.is_file():
            continue
        try:
            if p.stat().st_size <= max_bytes:
                continue
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            keep = "\n".join(lines[-800:]) + "\n"
            tmp = Path(str(p) + ".tmp")
            tmp.write_text(keep, encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            pass
