"""Google Photos Unlimited Auto-Backup powered by gpmc (installed in D:\\Apps\\gpmc_lib).

Design mirrors engine.py:
  * zero threads / zero observers / zero network activity when disabled or stopped
  * event-driven (watchdog) + initial scan when enabled
  * respects Ghost Mode (CPU limit) and Game Mode / Stop Everything
  * local SQLite deduplication DB in data/gphotos.db + remote hash check in gpmc
  * adds uploaded media directly into existing /album/<ID> without creating duplicate albums
"""
from __future__ import annotations

import hashlib
import heapq
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import psutil

from . import stats, winutil
from .config import DATA_DIR, Config, Routes, resolve_path

log = logging.getLogger("gphotos")

TMP_PREFIX = ".ss_"
MAX_TRIES = 8

SUPPORTED_MEDIA_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif",
    ".heic", ".heif", ".bmp", ".tif", ".tiff",
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi",
}

_ALBUM_URL_RE = re.compile(r"/album/([A-Za-z0-9_-]+)")
_GPMC_IMPORT_LOCK = threading.Lock()


def _ensure_gpmc_path(cfg: Config) -> None:
    lib_dir = cfg.get("google_photos", "lib_dir", default=r"D:\Apps\gpmc_lib") or r"D:\Apps\gpmc_lib"
    lib_path = resolve_path(lib_dir)
    if os.path.isdir(lib_path) and lib_path not in sys.path:
        sys.path.insert(0, lib_path)


def _get_gpmc_client_cls(cfg: Config):
    """Import gpmc.Client safely even when called from a background thread."""
    _ensure_gpmc_path(cfg)
    with _GPMC_IMPORT_LOCK:
        if "gpmc.client" in sys.modules:
            from gpmc import Client
            return Client
        if threading.current_thread() is threading.main_thread():
            from gpmc import Client
            return Client
        # gpmc.client executes signal.signal(SIGINT, SIG_DFL) on import, which raises ValueError off main thread
        orig_signal = signal.signal

        def _safe_signal(sig, handler):
            try:
                return orig_signal(sig, handler)
            except ValueError:
                return None

        signal.signal = _safe_signal
        try:
            from gpmc import Client
            return Client
        finally:
            signal.signal = orig_signal


def _candidate_gotohp_configs(cfg: Config) -> list[str]:
    out: list[str] = []
    custom = cfg.get("google_photos", "gotohp_config", default="")
    if custom:
        out.append(resolve_path(custom))
    out.append(r"")
    appdata = os.environ.get("APPDATA")
    if appdata:
        out.append(os.path.join(appdata, "gotohp", "gotohp.config"))
    # Deduplicate preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for p in out:
        np = os.path.normcase(os.path.abspath(p))
        if np not in seen:
            seen.add(np)
            uniq.append(p)
    return uniq


def load_auth_data(cfg: Config) -> str:
    """Resolve Google Photos auth_data string from config.json or gotohp.config."""
    direct = (cfg.get("google_photos", "auth_data", default="") or "").strip()
    if direct and "androidId=" in direct:
        return direct

    for cfg_path in _candidate_gotohp_configs(cfg):
        if not os.path.isfile(cfg_path):
            continue
        try:
            text = Path(cfg_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # Raw auth_data file edge case
        stripped = text.strip()
        if stripped.startswith("androidId=") or (stripped.startswith("Email=") and "&androidId=" in stripped):
            return stripped

        sel_m = re.search(r"^\s*selected:\s*(.+)$", text, re.M)
        selected = sel_m.group(1).strip().strip('"').strip("'") if sel_m else ""

        candidates: list[str] = []
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("- "):
                item = s[2:].strip().strip('"').strip("'")
                if "androidId=" in item and ("Token=" in item or "Email=" in item):
                    candidates.append(item)
            elif "androidId=" in s and "=" in s and "Token=" in s:
                val = s.split("=", 1)[1].strip().strip('"').strip("'")
                if val.startswith("androidId=") or "androidId=" in val:
                    candidates.append(val)

        if selected:
            for cand in candidates:
                qs = urllib.parse.parse_qs(cand)
                email = (qs.get("Email") or [""])[0]
                if email.lower() == selected.lower():
                    return cand
        if candidates:
            return candidates[0]

    return ""


def parse_album_id(raw: str) -> tuple[str, str]:
    """Parse album_id from raw ID or /album/<ID> URL.

    Returns (album_id, warning_or_error). Rejects /share/ links cleanly.
    """
    val = (raw or "").strip()
    if not val or "PASTE_" in val.upper():
        return "", ""
    if "/share/" in val:
        return "", "URL is a /share/ link; please paste the /album/<ID> media key instead"
    m = _ALBUM_URL_RE.search(val)
    if m:
        return m.group(1), ""
    return val, ""


def _sha1_file(path: str) -> tuple[bytes, str]:
    h = hashlib.sha1()
    with open(winutil.lp(path), "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.digest(), h.hexdigest()


def fetch_albums(cfg: Config, max_pages: int = 25) -> dict[str, str]:
    """Fetch {album_title: album_id} from Google Photos using gpmc credentials."""
    auth = load_auth_data(cfg)
    if not auth:
        raise RuntimeError("No Google Photos auth_data found in config.json or gotohp.config")

    Client = _get_gpmc_client_cls(cfg)

    client = Client(auth_data=auth, log_level="WARNING")
    by_id: dict[str, str] = {}

    def _collect(resp: dict) -> str:
        root = resp.get("1", {}) if isinstance(resp, dict) else {}
        colls = root.get("3", [])
        if isinstance(colls, dict):
            colls = [colls]
        for d in colls:
            if not isinstance(d, dict):
                continue
            key = d.get("1", "")
            if isinstance(key, bytes):
                key = key.decode("utf-8", "replace")
            d2 = d.get("2", {}) if isinstance(d.get("2"), dict) else {}
            title = d2.get("5", "")
            if isinstance(title, bytes):
                title = title.decode("utf-8", "replace")
            if key:
                by_id[key] = (title or "(Untitled)").strip()
        rt = root.get("1") or ""
        if isinstance(rt, bytes):
            rt = rt.decode("utf-8", "replace")
        return rt

    resume = _collect(client.api.get_library_state(""))
    pages = 1
    while resume and pages < max_pages:
        resume = _collect(client.api.get_library_page_init(resume))
        pages += 1

    # Convert album_id -> title into readable title -> album_id map (preserve duplicates cleanly)
    out: dict[str, str] = {}
    title_counts: dict[str, int] = {}
    for title in by_id.values():
        title_counts[title] = title_counts.get(title, 0) + 1

    for aid, title in sorted(by_id.items(), key=lambda kv: (kv[1].lower(), kv[0])):
        label = f"{title} ({aid[:8]})" if title_counts.get(title, 0) > 1 else title
        out[label] = aid
    return out


class GPhotosBackup:
    """Event-driven Google Photos backup worker + folder watchers."""

    def __init__(self, cfg: Config, routes: Routes, notify=None):
        self.cfg = cfg
        self.routes = routes
        self.notify = notify or (lambda title, msg: None)
        self.running = False
        self.uploaded_session = 0
        self.skipped_session = 0
        self.last_error = ""

        self._life = threading.RLock()
        self._cv = threading.Condition()
        self._heap: list[tuple[float, int, tuple[str, str]]] = []
        self._meta: dict[tuple[str, str], dict] = {}
        self._inflight: set[tuple[str, str]] = set()
        self._seq = 0
        self._stop = threading.Event()
        self._stop.set()
        self._paused = False
        self._resume_ev = threading.Event()
        self._resume_ev.set()
        self._worker_thread: threading.Thread | None = None
        self._observers: list = []
        self._db: sqlite3.Connection | None = None
        self._db_lock = threading.Lock()
        self._client = None
        self._client_auth = ""
        self._client_lock = threading.Lock()
        self._auto_album_lock = threading.Lock()
        self._batch_uploaded = 0

    # ------------------------------------------------------------------ life
    def start(self) -> None:
        with self._life:
            if self.running:
                return
            self.cfg.refresh()
            if not self.cfg.get("google_photos", "enabled", default=False):
                return
            auth = load_auth_data(self.cfg)
            if not auth:
                self.last_error = "No gotohp.config / auth_data found"
                log.warning("Google Photos Backup enabled, but %s", self.last_error)
                self.notify("Google Photos", "No auth_data found in config.json or gotohp.config")
                return

            self._stop.clear()
            self._open_db()
            self._worker_thread = threading.Thread(target=self._worker, name="gphotos-worker", daemon=True)
            self._worker_thread.start()
            self._rebuild_observers()
            self.rescan()
            self.running = True
            log.info("Google Photos backup started")

    def stop(self) -> None:
        with self._life:
            if not self.running and self._worker_thread is None:
                return
            self._stop.set()
            self._resume_ev.set()
            with self._cv:
                self._heap.clear()
                self._meta.clear()
                self._cv.notify_all()
            self._stop_observers()
            if self._worker_thread is not None:
                self._worker_thread.join(timeout=8)
                self._worker_thread = None
            with self._db_lock:
                if self._db:
                    self._db.close()
                    self._db = None
            with self._client_lock:
                self._client = None
                self._client_auth = ""
            self.running = False
            log.info("Google Photos backup stopped")

    def set_paused(self, paused: bool) -> None:
        paused = bool(paused)
        if self._paused == paused:
            return
        self._paused = paused
        if paused:
            self._resume_ev.clear()
            log.info("Google Photos backup paused (watchers still enqueueing)")
        else:
            self._resume_ev.set()
            with self._cv:
                self._cv.notify_all()
            log.info("Google Photos backup resumed")
            if self.running:
                self.rescan()

    def reconfigure(self, rescan: bool = False) -> None:
        with self._life:
            if not self.running:
                return
            self._rebuild_observers()
            if rescan:
                self.rescan()

    def status(self) -> dict:
        with self._cv:
            queued = len(self._meta) + len(self._inflight)
        return {
            "running": self.running,
            "paused": self._paused,
            "queued": queued,
            "uploaded": self.uploaded_session,
            "skipped": self.skipped_session,
            "failed_count": self.failed_count(),
            "error": self.last_error,
        }

    # --------------------------------------------------------------- helpers
    def _active_routes(self) -> list[dict]:
        out = []
        for entry in self.routes.google_photos_routes():
            if not isinstance(entry, dict) or not entry.get("enabled", True):
                continue
            src = (entry.get("source_folder") or "").strip()
            if not src:
                continue
            full_src = os.path.abspath(resolve_path(src))
            album_id, err = parse_album_id(entry.get("album_id", ""))
            if err:
                log.warning("Google Photos route %s: %s", full_src, err)
            auto_sub = bool(entry.get("auto_create_album_from_folder", False))
            out.append({
                "name": entry.get("name") or os.path.basename(full_src),
                "source_folder": full_src,
                "album_id": album_id,
                "recursive": bool(entry.get("recursive", True)) or auto_sub,
                "auto_create_album_from_folder": auto_sub,
            })
        return out

    def _route_for_subfolder(self, sub_dir: str) -> dict | None:
        target = os.path.normcase(os.path.abspath(sub_dir))
        for entry in self.routes.google_photos_routes():
            if not isinstance(entry, dict):
                continue
            src = (entry.get("source_folder") or "").strip()
            if src and os.path.normcase(os.path.abspath(resolve_path(src))) == target:
                return entry
        return None

    def _is_excluded(self, path: str) -> bool:
        excl = [os.path.normcase(os.path.abspath(e))
                for e in (self.cfg.get("excluded_folders") or []) if e]
        if not excl:
            return False
        p_norm = os.path.normcase(os.path.abspath(path))
        return any(p_norm.startswith(e + os.sep) or p_norm == e for e in excl)

    def _wanted_file(self, path: str) -> bool:
        base = os.path.basename(path)
        if base.startswith(TMP_PREFIX):
            return False
        ext = os.path.splitext(base)[1].lower()
        if ext not in SUPPORTED_MEDIA_EXTS:
            return False
        if self._is_excluded(path):
            return False
        return True

    def _get_client(self):
        auth = load_auth_data(self.cfg)
        if not auth:
            raise RuntimeError("No Google Photos auth_data available")
        with self._client_lock:
            if self._client is not None and self._client_auth == auth:
                return self._client
            Client = _get_gpmc_client_cls(self.cfg)
            self._client = Client(auth_data=auth, log_level="WARNING")
            self._client_auth = auth
            return self._client

    # -------------------------------------------------------------- watchers
    def _rebuild_observers(self) -> None:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        backup = self

        class Handler(FileSystemEventHandler):
            def __init__(self, route_cfg: dict):
                self.route_cfg = route_cfg

            def on_created(self, event):
                if not event.is_directory:
                    backup.submit(event.src_path, self.route_cfg["album_id"], route_cfg=self.route_cfg)

            def on_moved(self, event):
                if not event.is_directory:
                    backup.submit(event.dest_path, self.route_cfg["album_id"], route_cfg=self.route_cfg)

        self._stop_observers()
        routes = self._active_routes()
        if not routes:
            log.info("Google Photos: no enabled routes in routes.json")
            return

        obs = Observer()
        scheduled = 0
        for r in routes:
            folder = r["source_folder"]
            if os.path.isdir(folder):
                obs.schedule(Handler(r), folder, recursive=r["recursive"])
                scheduled += 1
            else:
                log.warning("Google Photos folder not found: %s", folder)
        if scheduled:
            obs.start()
            self._observers.append(obs)

    def _stop_observers(self) -> None:
        for o in self._observers:
            try:
                o.stop()
                o.join(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        self._observers.clear()

    # ----------------------------------------------------------------- queue
    def submit(self, path: str, album_id: str, delay: float | None = None,
               existing: bool = False, route_cfg: dict | None = None) -> None:
        if self._stop.is_set() or not self._wanted_file(path):
            return
        if delay is None:
            delay = float(self.cfg.get("google_photos", "settle_seconds", default=3.0))
        norm = os.path.normcase(os.path.abspath(winutil.strip_lp(path)))
        auto_parent = route_cfg["source_folder"] if (route_cfg and route_cfg.get("auto_create_album_from_folder")) else ""
        key = (norm, album_id or "", auto_parent)
        with self._cv:
            if key in self._meta or key in self._inflight:
                return
            self._seq += 1
            self._meta[key] = {
                "path": os.path.abspath(winutil.strip_lp(path)),
                "album_id": album_id or "",
                "auto_parent": auto_parent,
                "tries": 0,
                "size": None,
                "existing": existing,
            }
            heapq.heappush(self._heap, (time.monotonic() + delay, self._seq, key))
            self._cv.notify()

    def rescan(self) -> None:
        threading.Thread(target=self._scan, name="gphotos-scan", daemon=True).start()

    def _scan(self) -> None:
        if self._stop.is_set():
            return
        routes = self._active_routes()
        queued = 0
        for r in routes:
            if self._stop.is_set():
                return
            folder = r["source_folder"]
            album_id = r["album_id"]
            if not os.path.isdir(folder):
                continue
            if r["recursive"]:
                walker = os.walk(winutil.lp(folder))
            else:
                try:
                    entries = [e.name for e in os.scandir(winutil.lp(folder)) if e.is_file()]
                except OSError:
                    entries = []
                walker = [(folder, [], entries)]
            for dirpath, dirs, files in walker:
                if self._stop.is_set():
                    return
                if self._is_excluded(dirpath):
                    dirs[:] = []
                    continue
                dirs[:] = [d for d in dirs if not d.startswith(".") and not self._is_excluded(os.path.join(dirpath, d))]
                for fname in files:
                    if self._stop.is_set():
                        return
                    fpath = os.path.join(dirpath, fname)
                    if self._wanted_file(fpath):
                        self.submit(fpath, album_id, delay=0, existing=True, route_cfg=r)
                        queued += 1
        log.info("Google Photos scan finished (%d media file(s) checked/queued)", queued)

    def _next(self):
        while not self._stop.is_set():
            if self._paused:
                self._resume_ev.wait()
                continue
            with self._cv:
                if self._stop.is_set():
                    return None
                if self._paused:
                    continue
                if not self._heap:
                    self._cv.wait()
                    continue
                ready, _seq, key = self._heap[0]
                if key not in self._meta:
                    heapq.heappop(self._heap)
                    continue
                wait = ready - time.monotonic()
                if wait > 0:
                    self._cv.wait(wait)
                    continue
                heapq.heappop(self._heap)
                meta = self._meta.pop(key)
                self._inflight.add(key)
                return key, meta
        return None

    def _requeue(self, key: tuple[str, str], meta: dict, delay: float) -> None:
        with self._cv:
            if key in self._meta:
                return
            self._seq += 1
            self._meta[key] = meta
            heapq.heappush(self._heap, (time.monotonic() + delay, self._seq, key))
            self._cv.notify()

    def _worker(self) -> None:
        while not self._stop.is_set():
            item = self._next()
            if item is None:
                return
            key, meta = item
            try:
                requeue_delay = self._process(meta)
                if requeue_delay is not None:
                    meta["tries"] += 1
                    if meta["tries"] > MAX_TRIES:
                        log.warning("Google Photos: giving up on %s", meta["path"])
                    elif not self._stop.is_set():
                        self._requeue(key, meta, requeue_delay)
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{os.path.basename(meta['path'])}: {e}"
                self._record_failed(meta["path"], meta.get("album_id", ""), str(e))
                stats.push_event("ERROR", os.path.basename(meta["path"]), f"GPics failed: {e}", level="error")
                log.exception("Google Photos upload error for %s", meta["path"])
            finally:
                with self._cv:
                    self._inflight.discard(key)
            self._after_item()

    def _after_item(self) -> None:
        with self._cv:
            idle = not self._meta and not self._inflight
            n, self._batch_uploaded = (self._batch_uploaded, 0) if idle else (0, self._batch_uploaded)
        if idle and n:
            self.notify("Google Photos Backup", f"Uploaded {n} file(s)")

    def _process(self, meta: dict) -> float | None:
        if self._stop.is_set():
            return None
        path = meta["path"]
        album_id = meta["album_id"]

        try:
            st = os.stat(winutil.lp(path))
        except OSError:
            return None

        if st.st_size == 0:
            if not meta.get("existing") and meta["tries"] < 3:
                return 2.0
            return None

        if not meta.get("existing"):
            if meta["size"] != st.st_size:
                meta["size"] = st.st_size
                return float(self.cfg.get("google_photos", "settle_seconds", default=3.0))

        # Resolve auto_create_album_from_folder when file sits inside a subfolder of auto_parent
        auto_parent = meta.get("auto_parent") or ""
        auto_sub_dir = ""
        auto_album_title = ""
        need_create_album = False
        if auto_parent:
            try:
                rel = os.path.relpath(os.path.dirname(path), auto_parent)
            except ValueError:
                rel = "."
            if rel not in (".", "") and not rel.startswith(".."):
                top_sub = rel.split(os.sep)[0]
                auto_sub_dir = os.path.join(auto_parent, top_sub)
                existing_route = self._route_for_subfolder(auto_sub_dir)
                if existing_route:
                    if not existing_route.get("enabled", True):
                        return None
                    album_id, _ = parse_album_id(existing_route.get("album_id", ""))
                else:
                    need_create_album = True
                    auto_album_title = top_sub

        # Fast cache check BEFORE hashing or Ghost Mode wait or touching network
        norm_path = os.path.normcase(os.path.abspath(path))
        if not need_create_album and self._cache_hit(norm_path, album_id, st.st_size, st.st_mtime_ns):
            self.skipped_session += 1
            return None

        # Respect Ghost Mode CPU limits before hashing/uploading
        self.cfg.refresh()
        ghost = self.cfg.get("ghost_mode", default={})
        if ghost.get("enabled", True):
            max_cpu = float(ghost.get("max_cpu_percent", 85))
            cpu_now = psutil.cpu_percent(interval=None)
            if cpu_now > max_cpu:
                cooldown = float(ghost.get("cooldown_seconds", 3.0))
                log.info("Google Photos Ghost mode: CPU %.1f%% > %.1f%%, delaying %.1fs", cpu_now, max_cpu, cooldown)
                return cooldown

        try:
            sha_bytes, sha_hex = _sha1_file(path)
        except OSError:
            return 3.0

        # Local dedup check by SHA-1 + target album_id
        if not need_create_album and self._already_in_album(sha_hex, album_id):
            self._record_file_cache(norm_path, album_id, st.st_size, st.st_mtime_ns, sha_hex)
            self.skipped_session += 1
            return None

        client = self._get_client()

        # If we already uploaded this exact hash to ANY album, skip upload and just add to target album_id
        media_key = self._known_media_key(sha_hex)
        was_uploaded_now = False
        if not media_key:
            use_quota = bool(self.cfg.get("google_photos", "use_quota", default=False))
            saver = bool(self.cfg.get("google_photos", "saver", default=False))
            remote_key = client.api.find_remote_media_by_hash(sha_bytes)
            if remote_key:
                media_key = remote_key
                log.info("Google Photos: already on server (hash match) -> %s", os.path.basename(path))
            else:
                res = client.upload(
                    {Path(path): {"hash": sha_bytes}},
                    album_name=None,
                    use_quota=use_quota,
                    saver=saver,
                    show_progress=False,
                    threads=1,
                    force_upload=True,
                )
                media_key = next(iter(res.values()), "") if res else ""
                was_uploaded_now = bool(media_key)

        if not media_key:
            raise RuntimeError("gpmc returned empty media_key")

        # Handle Auto-Album creation cleanly under lock so concurrent files never create duplicates
        added_via_create = False
        if need_create_album and auto_sub_dir and auto_album_title:
            with self._auto_album_lock:
                existing_route = self._route_for_subfolder(auto_sub_dir)
                if existing_route:
                    album_id, _ = parse_album_id(existing_route.get("album_id", ""))
                else:
                    album_id = client.api.create_album(album_name=auto_album_title, media_keys=[media_key])
                    added_via_create = True
                    self.routes.upsert_gphotos_route({
                        "name": auto_album_title,
                        "source_folder": auto_sub_dir,
                        "album_name": auto_album_title,
                        "album_id": album_id,
                        "recursive": True,
                        "enabled": True,
                        "auto_added": True,
                        "parent_folder": auto_parent,
                    })
                    albums_map = dict(self.routes.data.get("google_photos_albums") or {})
                    albums_map[auto_album_title] = album_id
                    self.routes.set_google_photos_albums(albums_map)
                    stats.push_event("ALBUM", auto_album_title, f"auto-created route -> {album_id[:12]}")
                    log.info("Google Photos auto-created album %r (%s) for folder %s", auto_album_title, album_id, auto_sub_dir)

        # Add directly to target /album/<ID> (never creates duplicate albums)
        if album_id and not added_via_create:
            client.api.add_media_to_album(album_media_key=album_id, media_keys=[media_key])

        self._record_uploaded(sha_hex, album_id, media_key, norm_path, st.st_size, st.st_mtime_ns)
        if was_uploaded_now:
            self.uploaded_session += 1
            stats.record_upload(st.st_size)
            stats.push_event("GPICS", os.path.basename(path), f"uploaded ({stats.fmt_compact_bytes(st.st_size)})")
            with self._cv:
                self._batch_uploaded += 1
            log.info("Google Photos uploaded %s -> album %s (%s)", os.path.basename(path), album_id or "[Library]", media_key[:12])
        else:
            self.skipped_session += 1
            if album_id:
                stats.push_event("GPICS", os.path.basename(path), "linked existing to album")
                log.info("Google Photos linked existing %s -> album %s", os.path.basename(path), album_id)
        return None

    # -------------------------------------------------------------------- db
    def _open_db(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with self._db_lock:
            self._db = sqlite3.connect(str(DATA_DIR / "gphotos.db"), check_same_thread=False)
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS uploaded (
                    sha1 TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    media_key TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    uploaded_at REAL NOT NULL,
                    PRIMARY KEY (sha1, album_id)
                )"""
            )
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS file_cache (
                    file_path TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    sha1 TEXT NOT NULL,
                    PRIMARY KEY (file_path, album_id)
                )"""
            )
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS failed (
                    file_path TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    error TEXT NOT NULL,
                    tries INTEGER NOT NULL DEFAULT 1,
                    failed_at REAL NOT NULL,
                    PRIMARY KEY (file_path, album_id)
                )"""
            )
            self._db.commit()

    def _cache_hit(self, file_path: str, album_id: str, file_size: int, mtime_ns: int) -> bool:
        with self._db_lock:
            if not self._db:
                return False
            row = self._db.execute(
                "SELECT 1 FROM file_cache WHERE file_path=? AND album_id=? AND file_size=? AND mtime_ns=?",
                (file_path, album_id, file_size, mtime_ns),
            ).fetchone()
            return row is not None

    def _already_in_album(self, sha1: str, album_id: str) -> bool:
        with self._db_lock:
            if not self._db:
                return False
            row = self._db.execute(
                "SELECT 1 FROM uploaded WHERE sha1=? AND album_id=?",
                (sha1, album_id),
            ).fetchone()
            return row is not None

    def _known_media_key(self, sha1: str) -> str:
        with self._db_lock:
            if not self._db:
                return ""
            row = self._db.execute(
                "SELECT media_key FROM uploaded WHERE sha1=? LIMIT 1",
                (sha1,),
            ).fetchone()
            return row[0] if row else ""

    def _record_file_cache(self, file_path: str, album_id: str, file_size: int, mtime_ns: int, sha1: str) -> None:
        with self._db_lock:
            if not self._db:
                return
            self._db.execute(
                "INSERT OR REPLACE INTO file_cache VALUES(?,?,?,?,?)",
                (file_path, album_id, file_size, mtime_ns, sha1),
            )
            self._db.commit()

    def _record_uploaded(self, sha1: str, album_id: str, media_key: str,
                         file_path: str, file_size: int, mtime_ns: int) -> None:
        with self._db_lock:
            if not self._db:
                return
            self._db.execute(
                "INSERT OR REPLACE INTO uploaded VALUES(?,?,?,?,?,?,?)",
                (sha1, album_id, media_key, file_path, file_size, mtime_ns, time.time()),
            )
            self._db.execute(
                "INSERT OR REPLACE INTO file_cache VALUES(?,?,?,?,?)",
                (file_path, album_id, file_size, mtime_ns, sha1),
            )
            self._db.execute(
                "DELETE FROM failed WHERE file_path=? AND album_id=?",
                (file_path, album_id or ""),
            )
            self._db.commit()

    def _record_failed(self, file_path: str, album_id: str, error: str) -> None:
        norm = os.path.normcase(os.path.abspath(winutil.strip_lp(file_path)))
        with self._db_lock:
            if not self._db:
                return
            self._db.execute(
                """INSERT INTO failed(file_path, album_id, error, tries, failed_at)
                   VALUES(?, ?, ?, 1, ?)
                   ON CONFLICT(file_path, album_id) DO UPDATE SET
                     error=excluded.error, tries=tries+1, failed_at=excluded.failed_at""",
                (norm, album_id or "", error[:300], time.time()),
            )
            self._db.commit()

    def failed_count(self) -> int:
        with self._db_lock:
            if self._db:
                row = self._db.execute("SELECT COUNT(*) FROM failed").fetchone()
                return int(row[0] or 0) if row else 0
        dbp = DATA_DIR / "gphotos.db"
        if not dbp.is_file():
            return 0
        try:
            with sqlite3.connect(str(dbp)) as conn:
                row = conn.execute("SELECT COUNT(*) FROM failed").fetchone()
                return int(row[0] or 0) if row else 0
        except Exception:
            return 0

    def retry_failed(self, file_path: str | None = None) -> int:
        """Clear failed rows and re-enqueue matching files when running."""
        rows: list[tuple[str, str]] = []
        with self._db_lock:
            if self._db:
                if file_path:
                    norm = os.path.normcase(os.path.abspath(winutil.strip_lp(file_path)))
                    rows = self._db.execute(
                        "SELECT file_path, album_id FROM failed WHERE file_path=?", (norm,)
                    ).fetchall()
                    self._db.execute("DELETE FROM failed WHERE file_path=?", (norm,))
                else:
                    rows = self._db.execute("SELECT file_path, album_id FROM failed").fetchall()
                    self._db.execute("DELETE FROM failed")
                self._db.commit()
        count = 0
        for fp, aid in rows:
            if os.path.isfile(winutil.lp(fp)):
                self.submit(fp, aid, delay=0, existing=True)
                count += 1
        return count
