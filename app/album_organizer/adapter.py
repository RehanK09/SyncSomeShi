"""Rate-limited, circuit-breaker-guarded Google Photos adapter (real gpmc + fake test adapter)."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Protocol

from app.config import Config
from app.gphotos import _get_gpmc_client_cls, load_auth_data

from .db import OrganizerDB

log = logging.getLogger("organizer.adapter")


class AdapterAuthError(RuntimeError):
    """Raised when Google auth fails, expires, or requests a challenge."""


class AdapterRateLimitError(RuntimeError):
    """Raised when daily budget is exhausted or HTTP 429/unusual traffic occurs."""


class AdapterUnsupportedHashError(RuntimeError):
    """Raised when Google Photos rejects a hash lookup with HTTP 400 (e.g. transcoded video)."""


class GooglePhotosAdapter(Protocol):
    def find_by_hash(self, sha1_hex: str) -> str | None: ...
    def find_candidates_by_name(self, norm_name: str) -> list[dict]: ...
    def add_to_album(self, album_id: str, media_keys: list[str]) -> bool: ...
    def create_album(self, album_name: str, media_keys: list[str]) -> str: ...
    def ensure_seed_media_key(self, seed_path: str) -> str: ...
    def sync_cache(self) -> int: ...
    def is_trashed(self, media_key: str) -> bool: ...


class BudgetGuard:
    """Persistent daily network call counter + circuit breaker."""

    def __init__(self, db: OrganizerDB, cfg: Config):
        self.db = db
        self.cfg = cfg
        self._lock = threading.Lock()

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d")

    def used_today(self) -> int:
        day = self.db.get_kv("budget_day", "")
        if day != self._today():
            return 0
        return int(self.db.get_kv("budget_used", "0") or 0)

    def remaining(self) -> int:
        limit = int(self.cfg.get("album_organizer", "daily_budget", default=200) or 200)
        return max(0, limit - self.used_today())

    def consume(self, n: int = 1) -> None:
        with self._lock:
            today = self._today()
            if self.db.get_kv("budget_day", "") != today:
                self.db.set_kv("budget_day", today)
                self.db.set_kv("budget_used", "0")
            used = int(self.db.get_kv("budget_used", "0") or 0)
            limit = int(self.cfg.get("album_organizer", "daily_budget", default=200) or 200)
            if used + n > limit:
                raise AdapterRateLimitError(f"Daily request budget exhausted ({used}/{limit})")
            self.db.set_kv("budget_used", str(used + n))


class RealGpmcAdapter:
    """Wraps gpmc.Client safely behind BudgetGuard and explicit circuit-breaker errors."""

    def __init__(self, cfg: Config, db: OrganizerDB):
        self.cfg = cfg
        self.db = db
        self.budget = BudgetGuard(db, cfg)
        self._client = None
        self._lock = threading.Lock()

    def _get_client(self):
        with self._lock:
            if self._client is not None:
                return self._client
            auth = load_auth_data(self.cfg)
            cls = _get_gpmc_client_cls(self.cfg)
            self._client = cls(auth_data=auth, log_level="WARNING")
            return self._client

    def _check_exc(self, exc: Exception, is_hash_lookup: bool = False) -> None:
        msg = str(exc).lower()
        if any(tok in msg for tok in ("401", "403", "unauthorized", "auth", "token", "login", "captcha", "challenge")):
            raise AdapterAuthError(f"Google auth/challenge signal: {exc}") from exc
        if any(tok in msg for tok in ("429", "rate", "quota", "too many", "unusual")):
            raise AdapterRateLimitError(f"Google rate limit signal: {exc}") from exc
        if is_hash_lookup and "400" in msg and "bad request" in msg:
            raise AdapterUnsupportedHashError(f"Hash lookup rejected (400 Bad Request): {exc}") from exc

    def _gpmc_db_path(self) -> Path | None:
        c = self._get_client()
        p = getattr(c, "db_path", None)
        if p and Path(p).is_file():
            return Path(p)
        # gpmc stores sqlite db next to auth/working dir by email
        for cand in (Path("storage.db"), Path("gpmc.db")):
            if cand.is_file():
                return cand
        return None

    def find_by_hash(self, sha1_hex: str) -> str | None:
        if not sha1_hex:
            return None
        self.budget.consume(1)
        try:
            c = self._get_client()
            return c.get_media_key_by_hash(bytes.fromhex(sha1_hex))
        except (AdapterAuthError, AdapterRateLimitError):
            raise
        except Exception as e:
            self._check_exc(e, is_hash_lookup=True)
            raise

    def find_candidates_by_name(self, norm_name: str) -> list[dict]:
        """Search local gpmc remote_media SQLite cache only (zero network calls)."""
        dbp = self._gpmc_db_path()
        if not dbp or not norm_name:
            return []
        stem = norm_name.lower()
        out: list[dict] = []
        try:
            with sqlite3.connect(str(dbp)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT media_key, file_name, size_bytes, utc_timestamp, width, height, trash_timestamp, collection_id
                    FROM remote_media
                    WHERE LOWER(file_name) LIKE ? AND COALESCE(trash_timestamp, 0) = 0
                    LIMIT 10
                    """,
                    (f"{stem}%",),
                ).fetchall()
                for r in rows:
                    out.append(dict(r))
        except Exception as e:
            log.debug("remote_media cache lookup skipped: %s", e)
        return out

    def is_trashed(self, media_key: str) -> bool:
        dbp = self._gpmc_db_path()
        if not dbp or not media_key:
            return False
        try:
            with sqlite3.connect(str(dbp)) as conn:
                row = conn.execute(
                    "SELECT trash_timestamp FROM remote_media WHERE media_key=?",
                    (media_key,),
                ).fetchone()
                return bool(row and row[0])
        except Exception:
            return False

    def sync_cache(self) -> int:
        self.budget.consume(1)
        try:
            c = self._get_client()
            c.update_cache(show_progress=False)
            return 1
        except Exception as e:
            self._check_exc(e)
            raise

    def add_to_album(self, album_id: str, media_keys: list[str]) -> bool:
        if not album_id or not media_keys:
            return False
        self.budget.consume(1)
        try:
            c = self._get_client()
            c.api.add_media_to_album(album_id, media_keys)
            return True
        except Exception as e:
            self._check_exc(e)
            raise

    def create_album(self, album_name: str, media_keys: list[str]) -> str:
        if not album_name:
            return ""
        self.budget.consume(1)
        try:
            c = self._get_client()
            return str(c.api.create_album(album_name, media_keys or []) or "")
        except Exception as e:
            self._check_exc(e)
            raise

    def ensure_seed_media_key(self, seed_path: str) -> str:
        """Return cached/cloud media_key for the placeholder seed image (uploads once if missing)."""
        if not seed_path:
            return ""
        import hashlib
        p = Path(seed_path)
        if not p.is_file():
            return ""
        sha1 = hashlib.sha1(p.read_bytes()).hexdigest()
        cache_key = f"seed_mk:{sha1}"
        cached = self.db.get_kv(cache_key, "")
        if cached:
            return cached
        try:
            mk = self.find_by_hash(sha1) or ""
        except AdapterUnsupportedHashError:
            mk = ""
        if mk:
            self.db.set_kv(cache_key, mk)
            return mk
        self.budget.consume(1)
        try:
            c = self._get_client()
            res = c.upload(target=str(p), show_progress=False, force_upload=False)
            if isinstance(res, dict):
                mk = str(next(iter(res.values()), "") or "")
            if mk:
                self.db.set_kv(cache_key, mk)
            return mk
        except Exception as e:
            self._check_exc(e)
            raise


class FakeGpmcAdapter:
    """In-memory fake Google Photos adapter for safe automated testing."""

    def __init__(self):
        self.hash_map: dict[str, str] = {}        # sha1_hex -> media_key
        self.name_map: dict[str, list[dict]] = {} # prefix -> candidates
        self.albums: dict[str, set[str]] = {}     # album_id -> set(media_key)
        self.trashed: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.fail_auth = False
        self.fail_rate = False

    def find_by_hash(self, sha1_hex: str) -> str | None:
        self.calls.append(("find_by_hash", sha1_hex))
        if self.fail_auth:
            raise AdapterAuthError("401 simulated auth error")
        if self.fail_rate:
            raise AdapterRateLimitError("429 simulated rate limit")
        return self.hash_map.get(sha1_hex)

    def find_candidates_by_name(self, norm_name: str) -> list[dict]:
        self.calls.append(("find_candidates_by_name", norm_name))
        out: list[dict] = []
        for k, vals in self.name_map.items():
            if norm_name.lower().startswith(k.lower()) or k.lower().startswith(norm_name.lower()):
                out.extend(vals)
        return out

    def add_to_album(self, album_id: str, media_keys: list[str]) -> bool:
        self.calls.append(("add_to_album", f"{album_id}:{len(media_keys)}"))
        if self.fail_auth:
            raise AdapterAuthError("401 simulated auth error")
        self.albums.setdefault(album_id, set()).update(media_keys)
        return True

    def create_album(self, album_name: str, media_keys: list[str]) -> str:
        self.calls.append(("create_album", album_name))
        aid = f"fake_album_{len(self.albums) + 1}"
        self.albums[aid] = set(media_keys or [])
        return aid

    def ensure_seed_media_key(self, seed_path: str) -> str:
        self.calls.append(("ensure_seed_media_key", seed_path))
        return "fake_seed_mk" if seed_path else ""

    def sync_cache(self) -> int:
        self.calls.append(("sync_cache", ""))
        return 1

    def is_trashed(self, media_key: str) -> bool:
        return media_key in self.trashed
