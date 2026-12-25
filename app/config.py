"""config.json (settings), routes.json (the editable folder map) and logging."""
from __future__ import annotations

import copy
import json
import logging
import logging.handlers
import os
import threading
from pathlib import Path

from . import names

APP_DIR = Path(os.environ.get("SSS_HOME") or Path(__file__).resolve().parent.parent)
DATA_DIR = APP_DIR / "data"
CONFIG_FILE = APP_DIR / "config.json"
ROUTES_FILE = APP_DIR / "routes.json"

log = logging.getLogger("config")

DEFAULTS: dict = {
    "syncthing": {
        "enabled": True,
        "keep_alive": False,
        "exe": r"%LOCALAPPDATA%\Programs\Syncthing\syncthing.exe",
        "home": "",
        "extra_args": [],
    },
    "converter": {
        "enabled": True,
        "exe": r"JxrTools\jxr_to_avif.exe",
        "args": [],
        "workers": 1,
        "low_priority": True,
        "settle_seconds": 2.0,
        "timeout_seconds": 600,
    },
    "ghost_mode": {
        "enabled": True,
        "max_cpu_percent": 85,
        "cooldown_seconds": 3.0,
    },
    "png_cleanup": {
        "enabled": False,
        "mode": "recycle",  # "recycle" or "delete"
        "delete_immediately_on_convert": True,
        "max_age_days": 7,
    },
    "google_photos": {
        "enabled": False,
        "lib_dir": r"D:\Apps\gpmc_lib",
        "gotohp_config": r"",
        "auth_data": "",
        "threads": 2,
        "settle_seconds": 3.0,
        "use_quota": False,
        "saver": False,
    },
    "excluded_folders": [],  # list of absolute paths — sorter/converter will completely skip these
    "gshots": {
        "enabled": True,
        "root": r"%USERPROFILE%\Videos\Captures",
        "sort": True,
        "sort_extensions": [".jxr", ".png"],
        "avif_root": "",
    },
    "nvidia": {
        "enabled": True,
        "root": r"%USERPROFILE%\Videos\NVIDIA",
        "avif_root": "",
    },
    "scan_existing_on_start": True,
    "start_on_launch": False,
    "notifications": True,
    "pause_when_running": [],
    "wifi_ssid": "MyPhoneHotspot",
    "control_port": 48731,
    "dashboard_port": 48732,
    "ui": {
        "oled_mode": False,
        "dynamic_bg": False,
        "dark_tray_menu": True,
        "app_browser": "auto",
        "ungoogled_chrome_exe": r"D:\Apps\Chrome_ungoogled-chromium_158.0.8127.88-1.1_windows_x64\chrome.exe",
        "hotspot_wait_minutes": 2.5,
        "hotspot_auto_off_on_internet": True,
        "backup_dir": r"D:\Apps\SyncSomeShi-backups",
        "backup_keep_count": 20,
    },
    "album_organizer": {
        "enabled": False,
        "dry_run": True,
        "cleanup_enabled": False,
        "grace_hours": 2.0,
        "backoff_hours": [2.0, 6.0, 12.0, 24.0, 48.0, 168.0],
        "historical_interval_sec": 60,
        "daily_budget": 200,
        "ai_daily_budget": 30,
        "gemini_api_key": "",
        "gemini_model": "gemini-2.5-flash-lite",
        "active_hours_start": None,
        "active_hours_end": None,
        "organizer_port": 48733,
        "seed_image_path": r"%USERPROFILE%\Pictures\Screenshots\Screenshot 2026-12-26 005344.png",
    },
}

ROUTES_README = [
    "Folder map and grouping rules. Edit freely while the app runs; changes apply live.",
    "patterns: Smart rules to group items (e.g. browser tabs, emulator builds) into one folder.",
    "  Example: {'contains': 'Firefox Developer Edition', 'folder': 'Firefox Developer Edition'}",
    "gshots: key = game name taken from the filename (everything before the date).",
    "  jxr_dir  = where that game's JXR/PNG are moved (only used when sorting is ON).",
    "  avif_dir = where its AVIF is written. '' = next to the JXR. A path (e.g. on D:) makes the",
    "             converter write the AVIF straight there - nothing is created on C: first.",
    "nvidia: key = sub-folder of the NVIDIA folder ('.' = the folder itself, '/' separators).",
    "  avif_dir = '' means next to the JXR, otherwise AVIFs for that folder go there.",
    "google_photos_albums: reference map of 'Album Name': 'album_id' (refresh via Tools -> Fetch Album IDs).",
    "google_photos_routes: folders backed up via gpmc when 'Google Photos Backup' is enabled.",
    "  - source_folder: folder path to watch (supports %USERPROFILE% etc.)",
    "  - album_id: Google Photos /album/<ID> media key or /album/<ID> URL (NOT a /share/ URL)",
    "  - recursive: true/false (subfolders go into the same single album_id)",
    "  - auto_create_album_from_folder: true/false (new subfolders auto-create matching albums & routes)",
    "  - enabled: true/false",
    "Existing files are NOT moved when you edit a route; only new files follow it.",
    "Use \\\\ or / in paths. Missing folders are created automatically.",
]


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _atomic_write(path: Path, text: str) -> None:
    tmp = Path(str(path) + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def resolve_path(p: str) -> str:
    """Expand env vars/~ ; relative paths are relative to the app folder."""
    p = os.path.expanduser(os.path.expandvars(str(p)))
    if os.name != "nt":
        p = p.replace("\\", "/")
    if not os.path.isabs(p):
        p = str(APP_DIR / p)
    return p


class Config:
    def __init__(self, path: Path = CONFIG_FILE):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._mtime = 0.0
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self) -> None:
        with self._lock:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.data = _merge(DEFAULTS, raw)
            except FileNotFoundError:
                self.data = copy.deepcopy(DEFAULTS)
                self.save()
            except ValueError as e:
                log.error("config.json is not valid JSON (%s) - keeping previous settings", e)
            try:
                self._mtime = self.path.stat().st_mtime
            except OSError:
                pass

    def refresh(self) -> None:
        try:
            m = self.path.stat().st_mtime
        except OSError:
            return
        if m != self._mtime:
            self.load()

    def save(self) -> None:
        with self._lock:
            _atomic_write(self.path, json.dumps(self.data, indent=2, ensure_ascii=False) + "\n")
            try:
                self._mtime = self.path.stat().st_mtime
            except OSError:
                pass

    def get(self, *keys, default=None):
        with self._lock:
            cur = self.data
            for k in keys:
                if not isinstance(cur, dict) or k not in cur:
                    return default
                cur = cur[k]
            return cur

    def set(self, *keys, value) -> None:
        with self._lock:
            cur = self.data
            for k in keys[:-1]:
                cur = cur.setdefault(k, {})
            cur[keys[-1]] = value
            self.save()


class Routes:
    """routes.json - the human-editable map that decides where files/AVIFs go."""

    def __init__(self, path: Path = ROUTES_FILE):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._mtime = 0.0
        self._bad = False
        self.data: dict = {
            "_readme": ROUTES_README,
            "patterns": [],
            "google_photos_albums": {},
            "google_photos_routes": [],
            "gshots": {},
            "nvidia": {},
        }
        self._idx: dict[str, dict[str, str]] = {"gshots": {}, "nvidia": {}}
        self.refresh(force=True)

    # -- file sync ---------------------------------------------------------
    def refresh(self, force: bool = False) -> None:
        with self._lock:
            try:
                m = self.path.stat().st_mtime
            except OSError:
                if force:
                    self._save()
                return
            if not force and m == self._mtime:
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("top level must be an object")
            except ValueError as e:
                if not self._bad:
                    log.error("routes.json is invalid (%s) - using last good copy; fix the file", e)
                self._bad = True
                self._mtime = m
                return
            self._bad = False
            raw.setdefault("_readme", ROUTES_README)
            raw.setdefault("patterns", [])
            raw.setdefault("google_photos_albums", {})
            raw.setdefault("google_photos_routes", [])
            raw.setdefault("gshots", {})
            raw.setdefault("nvidia", {})
            self.data = raw
            self._mtime = m
            self._reindex()

    def find_pattern(self, text: str) -> dict | None:
        with self._lock:
            self.refresh()
            patterns = self.data.get("patterns", [])
            return names.match_pattern(text, patterns)

    def _reindex(self) -> None:
        for sec in ("gshots", "nvidia"):
            self._idx[sec] = {k.lower(): k for k in self.data[sec]}

    def _save(self) -> None:
        if self._bad:
            return  # never overwrite a file the user is mid-edit on
        _atomic_write(self.path, json.dumps(self.data, indent=2, ensure_ascii=False) + "\n")
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    # -- lookups (auto-register unseen keys) -------------------------------
    def _entry(self, section: str, key: str, defaults: dict) -> dict:
        with self._lock:
            self.refresh()
            real = self._idx[section].get(key.lower())
            if real is None:
                self.data[section][key] = dict(defaults)
                self._reindex()
                self._save()
                log.info("new route [%s] %r", section, key)
                return dict(defaults)
            entry = self.data[section][real]
            if not isinstance(entry, dict):
                return dict(defaults)
            return {**defaults, **entry}

    def gshots(self, prefix: str, default_jxr_dir: str, default_avif_dir: str = "") -> dict:
        return self._entry("gshots", prefix, {"jxr_dir": default_jxr_dir, "avif_dir": default_avif_dir})

    def nvidia(self, rel: str, default_avif_dir: str = "") -> dict:
        return self._entry("nvidia", rel, {"avif_dir": default_avif_dir})

    def gshots_jxr_dirs(self) -> list[str]:
        with self._lock:
            self.refresh()
            return [e["jxr_dir"] for e in self.data["gshots"].values()
                    if isinstance(e, dict) and e.get("jxr_dir")]

    def google_photos_routes(self) -> list[dict]:
        with self._lock:
            self.refresh()
            routes = self.data.get("google_photos_routes", [])
            return copy.deepcopy(routes) if isinstance(routes, list) else []

    def set_google_photos_albums(self, albums: dict[str, str]) -> None:
        with self._lock:
            self.refresh()
            self.data["google_photos_albums"] = dict(albums)
            self._save()

    def has_gphotos_route_for(self, folder: str) -> bool:
        target = os.path.normcase(os.path.abspath(resolve_path(folder)))
        with self._lock:
            self.refresh()
            for r in self.data.get("google_photos_routes", []):
                if not isinstance(r, dict):
                    continue
                src = (r.get("source_folder") or "").strip()
                if src and os.path.normcase(os.path.abspath(resolve_path(src))) == target:
                    return True
        return False

    def upsert_gphotos_route(self, entry: dict) -> None:
        src = os.path.normcase(os.path.abspath(resolve_path(entry.get("source_folder", ""))))
        with self._lock:
            self.refresh()
            routes = self.data.setdefault("google_photos_routes", [])
            for i, r in enumerate(routes):
                if isinstance(r, dict) and r.get("source_folder"):
                    cur = os.path.normcase(os.path.abspath(resolve_path(r["source_folder"])))
                    if cur == src:
                        routes[i] = dict(entry)
                        self._save()
                        return
            routes.append(dict(entry))
            self._save()


def setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    h = logging.handlers.RotatingFileHandler(
        DATA_DIR / "syncsomeshi.log", maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
    root.addHandler(h)
