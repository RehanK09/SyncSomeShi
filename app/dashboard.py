"""On-demand ultra-lightweight web dashboard for SyncSomeShi (stdlib ThreadingHTTPServer).

Runs ONLY while the dashboard is open; unloads cleanly when closed or stopped.
Serves 127.0.0.1:<dashboard_port> (default 48732) with per-session CSRF & Host/Origin checks.
"""
from __future__ import annotations

import base64
import copy
import csv
import datetime
import io
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from app import ipc, stats, winutil
from app.config import APP_DIR, CONFIG_FILE, DATA_DIR, ROUTES_FILE, Config, Routes, _atomic_write, resolve_path
from app.engine import Engine
from app.gphotos import fetch_albums, load_auth_data, parse_album_id
from app.hotspot import HotspotManager
from app.syncthing import SyncthingCtl

UI_HTML = Path(__file__).resolve().parent / "dashboard_ui.html"
_MASK = "••••••••••••"
_MASK_ALBUM_PREFIX = "••••••••"
SESSION_TOKEN = secrets.token_urlsafe(32)


def _mask_album_id(aid: str) -> str:
    aid = (aid or "").strip()
    if not aid:
        return ""
    if len(aid) <= 4:
        return _MASK_ALBUM_PREFIX + aid
    return _MASK_ALBUM_PREFIX + aid[-4:]


def _is_masked_album(val: str) -> bool:
    return (val or "").strip().startswith(_MASK_ALBUM_PREFIX)


def _port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.35):
            return True
    except OSError:
        return False


def _launch_app_window(url: str, app_mode: bool = True, cfg: Config | None = None) -> None:
    """Open dashboard in chosen app-style browser (no toolbar), falling back to default browser."""
    if not app_mode:
        webbrowser.open(url)
        return

    choice = str((cfg.get("ui", "app_browser", default="auto") if cfg else "auto") or "auto").lower()
    if choice == "default":
        webbrowser.open(url)
        return

    ungoogled_cfg = (cfg.get("ui", "ungoogled_chrome_exe", default="") if cfg else "") or \
        r"D:\Apps\Chrome_ungoogled-chromium_158.0.8127.88-1.1_windows_x64\chrome.exe"

    edge_cands = [
        shutil.which("msedge.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    chrome_cands = [
        shutil.which("chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    firefox_cands = [
        shutil.which("firefox.exe"),
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
        r"C:\Program Files\Firefox Developer Edition\firefox.exe",
    ]
    ungoogled_cands = [resolve_path(ungoogled_cfg)]

    if os.name == "nt":
        if choice == "firefox":
            for exe in firefox_cands:
                if exe and os.path.isfile(exe):
                    try:
                        subprocess.Popen([exe, "-new-window", url],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        return
                    except OSError:
                        continue
        elif choice == "ungoogled":
            order = ungoogled_cands + edge_cands + chrome_cands
        elif choice == "chrome":
            order = chrome_cands + ungoogled_cands + edge_cands
        elif choice == "edge":
            order = edge_cands + chrome_cands + ungoogled_cands
        else:  # auto
            order = edge_cands + ungoogled_cands + chrome_cands

        for exe in order:
            if exe and os.path.isfile(exe):
                try:
                    subprocess.Popen([exe, f"--app={url}"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                except OSError:
                    continue
    webbrowser.open(url)


def _disk_stats() -> list[dict]:
    out = []
    seen = set()
    for c in ("C:\\", "D:\\"):
        if c in seen or not os.path.exists(c):
            continue
        seen.add(c)
        try:
            du = shutil.disk_usage(c)
            out.append({
                "drive": c[:2],
                "free_gb": round(du.free / (1024 ** 3), 1),
                "total_gb": round(du.total / (1024 ** 3), 1),
                "used_pct": round((du.used / du.total) * 100, 1) if du.total else 0.0,
            })
        except OSError:
            pass
    return out


def _summarize_diff(old: dict, new: dict, prefix: str = "") -> list[str]:
    changes: list[str] = []
    keys = list(dict.fromkeys(list(old.keys()) + list(new.keys())))
    for k in keys:
        if k == "_readme":
            continue
        path = f"{prefix}.{k}" if prefix else k
        ov = old.get(k)
        nv = new.get(k)
        if ov == nv:
            continue
        if isinstance(ov, dict) and isinstance(nv, dict) and len(ov) < 25 and len(nv) < 25:
            changes.extend(_summarize_diff(ov, nv, path))
        elif "auth_data" in path or "gotohp_config" in path or "gemini_api_key" in path:
            changes.append(f"{path} updated")
        else:
            changes.append(f"{path}")
    return changes[:15]


class DashboardState:
    def __init__(self):
        self.cfg = Config()
        self.routes = Routes()
        self.httpd: ThreadingHTTPServer | None = None
        self.port = int(self.cfg.get("dashboard_port", default=48732))
        self.lock = threading.Lock()
        self.started_at = time.monotonic()
        self.last_seen = time.monotonic()
        self.saw_client = False
        self.closing_at: float | None = None
        self._stopping = False
        self._st_prev: dict[str, tuple[float, int, int]] = {}  # id -> (ts, in_b, out_b)
        self.manual_queued = 0
        self.hotspot = HotspotManager(self.cfg)

    def touch(self, is_client: bool = True) -> None:
        with self.lock:
            now = time.monotonic()
            self.last_seen = now
            self.closing_at = None
            if is_client:
                self.saw_client = True

    def mark_closing(self) -> None:
        with self.lock:
            self.closing_at = time.monotonic() + 3.5

    def trigger_shutdown(self) -> None:
        with self.lock:
            if self._stopping:
                return
            self._stopping = True
        try:
            self.hotspot.stop()
        except Exception:
            pass
        httpd = self.httpd
        if httpd is not None:
            threading.Thread(target=httpd.shutdown, daemon=True).start()


STATE = DashboardState()


def _daemon_ipc(payload: dict | str, timeout: float = 3.0) -> dict | None:
    port = int(STATE.cfg.get("control_port", default=48731))
    msg = json.dumps(payload) if isinstance(payload, dict) else payload
    raw = ipc.send(port, msg, timeout=timeout)
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            return None
    return {"raw": raw}


def _failed_uploads_list() -> list[dict]:
    dbp = DATA_DIR / "gphotos.db"
    if not dbp.is_file():
        return []
    try:
        with sqlite3.connect(str(dbp)) as conn:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='failed'"
            ).fetchone()
            if not has_tbl:
                return []
            rows = conn.execute(
                "SELECT file_path, album_id, error, tries, failed_at FROM failed ORDER BY failed_at DESC LIMIT 100"
            ).fetchall()
            out = []
            for fp, aid, err, tries, fat in rows:
                out.append({
                    "file_path": fp,
                    "filename": os.path.basename(fp),
                    "album_masked": _mask_album_id(aid),
                    "error": err,
                    "tries": tries,
                    "ts": datetime.datetime.fromtimestamp(fat).strftime("%Y-%m-%d %H:%M:%S"),
                })
            return out
    except Exception:
        return []


def _collect_live_stats() -> dict:
    STATE.cfg.refresh()
    STATE.routes.refresh()
    ipc_data = _daemon_ipc({"action": "state"}, timeout=1.5)
    sys_cpu = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    st_summary = stats.get_stats()
    disks = _disk_stats()
    pause_st = stats.load_pause_state()

    cfg_flags = {
        "syncthing_enabled": bool(STATE.cfg.get("syncthing", "enabled", default=True)),
        "keep_alive": bool(STATE.cfg.get("syncthing", "keep_alive", default=False)),
        "converter_enabled": bool(STATE.cfg.get("converter", "enabled", default=True)),
        "ghost_mode": bool(STATE.cfg.get("ghost_mode", "enabled", default=True)),
        "gshots_enabled": bool(STATE.cfg.get("gshots", "enabled", default=True)),
        "gshots_sort": bool(STATE.cfg.get("gshots", "sort", default=True)),
        "nvidia_enabled": bool(STATE.cfg.get("nvidia", "enabled", default=False)),
        "png_cleanup": bool(STATE.cfg.get("png_cleanup", "enabled", default=False)),
        "png_mode": str(STATE.cfg.get("png_cleanup", "mode", default="recycle")),
        "google_photos": bool(STATE.cfg.get("google_photos", "enabled", default=False)),
        "oled_mode": bool(STATE.cfg.get("ui", "oled_mode", default=False)),
        "dynamic_bg": bool(STATE.cfg.get("ui", "dynamic_bg", default=False)),
        "dark_tray_menu": bool(STATE.cfg.get("ui", "dark_tray_menu", default=True)),
        "hotspot_wait_minutes": float(STATE.cfg.get("ui", "hotspot_wait_minutes", default=2.5) or 2.5),
        "hotspot_auto_off_on_internet": bool(STATE.cfg.get("ui", "hotspot_auto_off_on_internet", default=True)),
    }
    hotspot_st = STATE.hotspot.get_status(refresh=False)

    if ipc_data and ipc_data.get("daemon_running"):
        return {
            **ipc_data,
            "system": {"cpu": round(sys_cpu, 1), "ram_used_gb": round(vm.used / (1024 ** 3), 1),
                       "ram_total_gb": round(vm.total / (1024 ** 3), 1), "ram_pct": round(vm.percent, 1)},
            "disks": disks,
            "flags": cfg_flags,
            "hotspot": hotspot_st,
        }

    failed_cnt = len(_failed_uploads_list())
    return {
        "daemon_running": False,
        "mode": "offline",
        "pause": pause_st,
        "syncthing": {"running": False, "paused": pause_st["global_paused"] or pause_st["modules"]["syncthing"], "cpu": 0.0, "rss": 0},
        "converter": {"running": False, "paused": pause_st["global_paused"] or pause_st["modules"]["converter"],
                      "png_paused": pause_st["global_paused"] or pause_st["modules"]["png_cleanup"],
                      "queued": STATE.manual_queued, "active": 1 if STATE.manual_queued else 0, "converted": 0, "error": "", "cpu": 0.0, "rss": 0},
        "gphotos": {"running": False, "paused": pause_st["global_paused"] or pause_st["modules"]["gphotos"],
                    "queued": 0, "uploaded": 0, "skipped": 0, "failed_count": failed_cnt, "error": ""},
        "app": {"cpu": 0.0, "rss": 0},
        "stats": st_summary,
        "feed": stats.recent_events(50),
        "system": {"cpu": round(sys_cpu, 1), "ram_used_gb": round(vm.used / (1024 ** 3), 1),
                   "ram_total_gb": round(vm.total / (1024 ** 3), 1), "ram_pct": round(vm.percent, 1)},
        "disks": disks,
        "flags": cfg_flags,
        "hotspot": hotspot_st,
    }


def _clean_preview(exts: tuple[str, ...]) -> dict:
    STATE.cfg.refresh()
    root = resolve_path(STATE.cfg.get("gshots", "root"))
    excl = [os.path.normcase(os.path.abspath(e)) for e in (STATE.cfg.get("excluded_folders") or []) if e]
    ext_set = {e.lower() for e in exts}
    count = 0
    total_bytes = 0
    samples: list[str] = []
    if os.path.isdir(root):
        for dp, dirs, files in os.walk(winutil.lp(root)):
            dp_norm = os.path.normcase(os.path.abspath(winutil.strip_lp(dp)))
            if any(dp_norm.startswith(e + os.sep) or dp_norm == e for e in excl):
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.startswith(".ss_"):
                    continue
                if os.path.splitext(f)[1].lower() in ext_set:
                    count += 1
                    full = os.path.join(dp, f)
                    if len(samples) < 15:
                        try:
                            samples.append(os.path.relpath(winutil.strip_lp(full), root))
                        except ValueError:
                            samples.append(f)
                    try:
                        total_bytes += os.stat(winutil.lp(full)).st_size
                    except OSError:
                        pass
    return {
        "root": root,
        "count": count,
        "bytes": total_bytes,
        "size_str": stats.fmt_compact_bytes(total_bytes),
        "samples": samples,
    }


def _read_history(query: str = "", kind: str = "all", limit: int = 250) -> list[dict]:
    items: list[dict] = []
    q = query.strip().lower()
    kind = kind.strip().lower()

    log_path = DATA_DIR / "syncsomeshi.log"
    if log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
            for line in lines:
                parts = line.split(None, 3)
                if len(parts) < 4:
                    continue
                ts = f"{parts[0]} {parts[1]}"
                lvl = parts[2]
                rest = parts[3]
                if ":" in rest:
                    src, msg = rest.split(":", 1)
                    src, msg = src.strip(), msg.strip()
                else:
                    src, msg = "app", rest
                cat = "other"
                ml = msg.lower()
                if lvl == "ERROR" or "failed" in ml or "error" in ml:
                    cat = "error"
                elif "converted" in ml:
                    cat = "convert"
                elif "moved" in ml or "undo" in ml:
                    cat = "move"
                elif "png" in ml or "cleanup" in ml:
                    cat = "png"
                elif "google photos" in ml or "uploaded" in ml:
                    cat = "gpics"
                elif "syncthing" in src or "syncthing" in ml:
                    cat = "syncthing"
                items.append({"ts": ts, "kind": cat, "source": src, "message": msg})
        except OSError:
            pass

    gp_db = DATA_DIR / "gphotos.db"
    if gp_db.is_file():
        try:
            with sqlite3.connect(str(gp_db)) as conn:
                rows = conn.execute(
                    "SELECT file_path, album_id, file_size, uploaded_at FROM uploaded ORDER BY uploaded_at DESC LIMIT 120"
                ).fetchall()
                for fpath, aid, fsz, uat in rows:
                    ts = datetime.datetime.fromtimestamp(uat).strftime("%Y-%m-%d %H:%M:%S")
                    name = os.path.basename(fpath)
                    msg = f"{name} ({stats.fmt_compact_bytes(fsz)}) -> album {_mask_album_id(aid) if aid else '[Library]'}"
                    items.append({"ts": ts, "kind": "gpics", "source": "gphotos.db", "message": msg})
        except Exception:
            pass

    for fname, tag in [("reorganize_log.log", "move"), ("rename_tool.log", "move")]:
        p = DATA_DIR / fname
        if p.is_file():
            try:
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]:
                    if not line.strip():
                        continue
                    items.append({"ts": line[:19], "kind": tag, "source": fname, "message": line[20:].strip()})
            except OSError:
                pass

    items.sort(key=lambda x: x["ts"], reverse=True)
    out = []
    for it in items:
        if kind != "all" and it["kind"] != kind:
            continue
        if q and q not in it["message"].lower() and q not in it["source"].lower() and q not in it["ts"].lower():
            continue
        out.append(it)
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ validation
def _validate_config(cfg: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    for sec, key, label in [
        ("gshots", "root", "GShots root folder"),
        ("nvidia", "root", "NVIDIA root folder"),
    ]:
        s = cfg.get(sec, {})
        if isinstance(s, dict) and s.get("enabled") and s.get(key):
            p = resolve_path(s[key])
            if not os.path.isdir(p):
                warnings.append(f"{label} does not exist: {p}")
    st = cfg.get("syncthing", {})
    if isinstance(st, dict) and st.get("enabled") and st.get("exe"):
        if not os.path.isfile(resolve_path(st["exe"])):
            warnings.append(f"Syncthing executable not found: {st['exe']}")
    cv = cfg.get("converter", {})
    if isinstance(cv, dict) and cv.get("enabled") and cv.get("exe"):
        if not os.path.isfile(resolve_path(cv["exe"])):
            warnings.append(f"Converter executable not found: {cv['exe']}")
    return errors, warnings


def _validate_routes(routes: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    seen_contains: set[str] = set()
    for p in routes.get("patterns", []):
        if not isinstance(p, dict):
            continue
        c = (p.get("contains") or "").strip().lower()
        if c:
            if c in seen_contains:
                warnings.append(f"Duplicate pattern contains rule: '{p.get('contains')}'")
            seen_contains.add(c)

    seen_gp: dict[str, str] = {}
    gp_entries: list[tuple[str, bool]] = []
    for r in routes.get("google_photos_routes", []):
        if not isinstance(r, dict):
            continue
        src = (r.get("source_folder") or "").strip()
        if src:
            norm = os.path.normcase(os.path.abspath(resolve_path(src)))
            if norm in seen_gp:
                warnings.append(f"Duplicate Google Photos source folder: {src}")
            seen_gp[norm] = src
            if r.get("enabled", True) and not os.path.isdir(resolve_path(src)):
                warnings.append(f"Google Photos folder does not exist: {src}")
            gp_entries.append((norm, bool(r.get("recursive", True))))

        aid = (r.get("album_id") or "").strip()
        if aid and not _is_masked_album(aid):
            parsed, err = parse_album_id(aid)
            if err:
                errors.append(f"Invalid Album ID on '{r.get('name') or src}': {err}")
            elif parsed and len(parsed) < 10:
                warnings.append(f"Album ID '{parsed}' on '{r.get('name') or src}' looks unusually short.")

    # Overlapping recursive GPics watch folders check
    for i, (p1, rec1) in enumerate(gp_entries):
        if not rec1:
            continue
        for j, (p2, _rec2) in enumerate(gp_entries):
            if i != j and p2.startswith(p1 + os.sep):
                warnings.append(f"Overlapping recursive GPics folders: '{p1}' contains '{p2}'")

    return errors, warnings


# --------------------------------------------------------------- backup/restore
def _backup_dir() -> Path:
    STATE.cfg.refresh()
    d = resolve_path(STATE.cfg.get("ui", "backup_dir", default=r"D:\Apps\SyncSomeShi-backups"))
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _prune_backups(bdir: Path, keep: int) -> None:
    if keep <= 0:
        return
    zips = sorted(bdir.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True)
    for old in zips[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def create_backup_zip(
    include_db: bool = False,
    include_changes: bool = False,
    include_credentials: bool = False,
    prefix: str = "SyncSomeShi_backup",
) -> Path:
    bdir = _backup_dir()
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    zpath = bdir / f"{prefix}_{ts}.zip"

    STATE.cfg.refresh()
    cfg_snap = copy.deepcopy(STATE.cfg.data)
    if not include_credentials:
        gp = cfg_snap.get("google_photos")
        if isinstance(gp, dict):
            gp["auth_data"] = ""
            gp["gotohp_config"] = ""

    manifest = {
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "includes_credentials": bool(include_credentials),
        "includes_gphotos_db": bool(include_db),
        "includes_changes": bool(include_changes),
    }

    tmp_zip = Path(str(zpath) + ".tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        zf.writestr("config.json", json.dumps(cfg_snap, indent=2, ensure_ascii=False) + "\n")
        if ROUTES_FILE.is_file():
            zf.write(ROUTES_FILE, "routes.json")
        if include_db and (DATA_DIR / "gphotos.db").is_file():
            zf.write(DATA_DIR / "gphotos.db", "data/gphotos.db")
        if include_changes and (DATA_DIR / "config_changes.json").is_file():
            zf.write(DATA_DIR / "config_changes.json", "data/config_changes.json")
    os.replace(tmp_zip, zpath)
    keep = int(STATE.cfg.get("ui", "backup_keep_count", default=20) or 20)
    _prune_backups(bdir, keep)
    return zpath


def _maybe_auto_daily_backup() -> None:
    try:
        st = stats.get_stats()
        last_ts = float(st.get("last_auto_backup_ts", 0.0) or 0.0)
        if time.time() - last_ts >= 86400:
            create_backup_zip(include_db=False, include_changes=True, include_credentials=False,
                              prefix="SyncSomeShi_daily")
            stats.set_last_auto_backup_ts(time.time())
    except Exception:
        pass


def _inspect_zip_bytes(raw: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        names = set(zf.namelist())
        if "config.json" not in names or "routes.json" not in names:
            raise ValueError("Backup zip must contain config.json and routes.json")
        cfg_obj = json.loads(zf.read("config.json").decode("utf-8"))
        rt_obj = json.loads(zf.read("routes.json").decode("utf-8"))
        if not isinstance(cfg_obj, dict) or not isinstance(rt_obj, dict):
            raise ValueError("Invalid JSON structure inside backup zip")
        manifest = {}
        if "manifest.json" in names:
            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            except Exception:
                manifest = {}
        STATE.cfg.refresh()
        STATE.routes.refresh(force=True)
        cfg_diff = _summarize_diff(STATE.cfg.data, cfg_obj)
        rt_diff = _summarize_diff(STATE.routes.data, rt_obj)
        return {
            "manifest": manifest,
            "has_db": "data/gphotos.db" in names,
            "has_changes": "data/config_changes.json" in names,
            "config_diff": cfg_diff,
            "routes_diff": rt_diff,
            "_cfg": cfg_obj,
            "_routes": rt_obj,
            "_db_bytes": zf.read("data/gphotos.db") if "data/gphotos.db" in names else None,
            "_chg_bytes": zf.read("data/config_changes.json") if "data/config_changes.json" in names else None,
        }


# ------------------------------------------------------------ Manual Workbench helpers
def _inspect_manual_file(path: str) -> dict:
    from app import names as _names
    full = os.path.abspath(winutil.strip_lp(path))
    name = os.path.basename(full)
    stem, ext = os.path.splitext(name)
    ext_l = ext.lower()
    folder = os.path.dirname(full)
    try:
        st = os.stat(winutil.lp(full))
        sz = st.st_size
    except OSError:
        sz = 0
    prefix = _names.parse_prefix(stem)
    avif_same = os.path.isfile(winutil.lp(os.path.join(folder, stem + ".avif")))
    return {
        "path": full,
        "name": name,
        "ext": ext_l,
        "folder": folder,
        "size": sz,
        "size_str": stats.fmt_compact_bytes(sz),
        "detected_game": prefix or "",
        "avif_exists": avif_same,
        "resolved": os.path.isfile(winutil.lp(full)),
    }


def _resolve_dropped_files(req_items: list[dict]) -> list[dict]:
    """Resolve browser-dropped {name, size, data_b64?} to on-disk paths or stage in data/_manual_stage."""
    STATE.cfg.refresh()
    roots = [
        resolve_path(STATE.cfg.get("gshots", "root")),
        resolve_path(STATE.cfg.get("gshots", "avif_root") or r"D:\(D)Games\GShots"),
        resolve_path(STATE.cfg.get("nvidia", "root")),
        os.path.expandvars(r"%USERPROFILE%\Pictures\ss"),
    ]
    wanted: dict[tuple[str, int], str] = {}
    for it in req_items:
        n = str(it.get("name") or "").lower()
        sz = int(it.get("size") or -1)
        if n:
            wanted[(n, sz)] = ""

    for r in roots:
        if not r or not os.path.isdir(r):
            continue
        for dp, dirs, files in os.walk(winutil.lp(r)):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                fn_l = fn.lower()
                fp = os.path.join(winutil.strip_lp(dp), fn)
                for (wn, wsz), cur in list(wanted.items()):
                    if cur or fn_l != wn:
                        continue
                    try:
                        if wsz < 0 or os.stat(winutil.lp(fp)).st_size == wsz:
                            wanted[(wn, wsz)] = fp
                    except OSError:
                        pass

    stage_dir = DATA_DIR / "_manual_stage"
    out: list[dict] = []
    for it in req_items:
        name = os.path.basename(str(it.get("name") or ""))
        sz = int(it.get("size") or -1)
        hit = wanted.get((name.lower(), sz), "")
        if not hit and it.get("data_b64"):
            try:
                stage_dir.mkdir(parents=True, exist_ok=True)
                staged = stage_dir / name
                staged.write_bytes(base64.b64decode(it["data_b64"]))
                hit = str(staged)
            except Exception:
                hit = ""
        if hit and os.path.isfile(winutil.lp(hit)):
            info = _inspect_manual_file(hit)
            info["staged"] = str(stage_dir) in hit
            out.append(info)
        else:
            out.append({
                "path": "",
                "name": name,
                "ext": os.path.splitext(name)[1].lower(),
                "folder": "(Not found in Captures/GShots/NVIDIA/ss — use Browse Files to pick exact path)",
                "size": max(0, sz),
                "size_str": stats.fmt_compact_bytes(max(0, sz)),
                "detected_game": "",
                "avif_exists": False,
                "resolved": False,
            })
    return out


def _report_event(kind: str, name: str, detail: str, record_conversion: bool = False, saved_bytes: int = 0) -> None:
    """Push event to local stats AND daemon IPC so live feed reflects manual operations immediately."""
    if record_conversion:
        stats.record_conversion(saved_bytes)
    stats.push_event(kind, name, detail)
    _daemon_ipc({
        "action": "push_event",
        "kind": kind,
        "name": name,
        "detail": detail,
        "record_conversion": record_conversion,
        "saved_bytes": saved_bytes,
    }, timeout=0.6)


def _set_manual_queue(count: int) -> None:
    STATE.manual_queued = max(0, count)
    _daemon_ipc({"action": "manual_queue", "count": STATE.manual_queued}, timeout=0.6)


def _run_manual_convert(paths: list[str], custom_out: str = "") -> dict:
    import hashlib
    STATE.cfg.refresh()
    exe = resolve_path(STATE.cfg.get("converter", "exe", default=r"JxrTools\jxr_to_avif.exe"))
    if not os.path.isfile(exe):
        return {"ok": False, "error": f"Converter exe not found: {exe}"}
    args = list(STATE.cfg.get("converter", "args", default=[]))
    jxr_paths = [p for p in paths if p and os.path.isfile(winutil.lp(p))]
    if not jxr_paths:
        return {"ok": False, "error": "No valid files selected"}

    def _worker():
        _set_manual_queue(len(jxr_paths))
        st_db = DATA_DIR / "state.db"
        conn = None
        if st_db.parent.exists():
            try:
                conn = sqlite3.connect(str(st_db))
                conn.execute("CREATE TABLE IF NOT EXISTS done(key TEXT PRIMARY KEY, avif TEXT, ts REAL)")
            except Exception:
                conn = None
        try:
            remaining = len(jxr_paths)
            for src in jxr_paths:
                bn = os.path.basename(src)
                if not src.lower().endswith(".jxr"):
                    _report_event("SKIP", bn, "manual convert skipped (not .jxr)")
                    remaining -= 1
                    _set_manual_queue(remaining)
                    continue
                dst_dir = resolve_path(custom_out) if custom_out else os.path.dirname(src)
                winutil.makedirs(dst_dir)
                stem = os.path.splitext(bn)[0]
                dst = os.path.join(dst_dir, stem + ".avif")
                if winutil.exists(dst) and os.stat(winutil.lp(dst)).st_size > 0:
                    _report_event("SKIP", bn, f"already exists -> {os.path.basename(dst)}")
                    remaining -= 1
                    _set_manual_queue(remaining)
                    continue

                st = os.stat(winutil.lp(src))
                tmp = os.path.join(dst_dir, ".ss_" + hashlib.sha1(stem.encode("utf-8")).hexdigest()[:10] + ".avif")
                winutil.remove_quiet(tmp)
                cmd = [exe, *args, winutil.arg_path(src), winutil.arg_path(tmp)]
                p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                                   creationflags=winutil.process_flags(True), timeout=300)
                if p.returncode == 0 and winutil.exists(tmp) and os.stat(winutil.lp(tmp)).st_size > 0:
                    winutil.apply_times(tmp, st)
                    avif_sz = os.stat(winutil.lp(tmp)).st_size
                    winutil.replace(tmp, dst)
                    if conn:
                        key = f"{bn.lower()}|{st.st_size}"
                        conn.execute("INSERT OR REPLACE INTO done VALUES(?,?,?)", (key, dst, time.time()))
                        conn.commit()
                    _report_event("CONVERT", bn, f"manual -> {os.path.basename(dst)}",
                                  record_conversion=True, saved_bytes=max(0, st.st_size - avif_sz))
                else:
                    winutil.remove_quiet(tmp)
                    _report_event("ERROR", bn, f"manual convert failed (rc={p.returncode})")
                remaining -= 1
                _set_manual_queue(remaining)
        finally:
            _set_manual_queue(0)
            if conn:
                conn.close()

    _set_manual_queue(len(jxr_paths))
    _report_event("QUEUE", f"{len(jxr_paths)} file(s)", "queued for manual conversion")
    threading.Thread(target=_worker, daemon=True, name="manual-conv").start()
    return {"ok": True, "queued": len(jxr_paths), "async": True}


def _run_manual_rename(paths: list[str], game: str, dry_run: bool = True) -> dict:
    if not game:
        return {"ok": False, "error": "Enter or select a game/app name first"}
    import rename_tool as _rt
    plan: list[dict] = []
    for p in paths:
        if not p or not os.path.isfile(winutil.lp(p)):
            continue
        ext = os.path.splitext(p)[1].lower()
        if ext not in _rt.SUPPORTED_EXTS:
            continue
        stem = os.path.splitext(os.path.basename(p))[0]
        if _rt.already_named(stem):
            plan.append({"src": p, "dst": p, "action": "skip", "reason": "already has timestamp"})
            continue
        dt = _rt._file_ts(p)
        new_name = _rt.build_new_name(game, stem, dt, ext)
        dst = os.path.join(os.path.dirname(p), new_name)
        collision = os.path.exists(dst) and not os.path.samefile(p, dst)
        plan.append({
            "src": p,
            "dst": dst,
            "action": "conflict" if collision else "rename",
            "reason": "target already exists" if collision else "",
        })
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "plan": [
                {"src_name": os.path.basename(x["src"]), "dst_name": os.path.basename(x["dst"]),
                 "src": x["src"], "dst": x["dst"], "action": x["action"], "reason": x["reason"]}
                for x in plan
            ],
        }
    stats_res = _rt.apply_renames(plan)
    if stats_res.get("renamed"):
        _report_event("MOVE", f"{stats_res['renamed']} file(s)", f"manual rename -> {game}")
    return {"ok": True, "dry_run": False, **stats_res,
            "renamed_paths": [x["dst"] for x in plan if x["action"] == "rename"]}


def _run_manual_reorganize(scope: str, dry_run: bool = True) -> dict:
    import reorganize as _reorg
    STATE.routes.refresh(force=True)
    c_root, d_root = _reorg.get_configured_roots()
    targets: list[tuple[str, str]] = []
    if scope in ("c", "both") and os.path.isdir(c_root):
        targets.append(("C: Captures", c_root))
    if scope in ("d", "both") and os.path.isdir(d_root):
        targets.append(("D: GShots", d_root))

    planned: list[tuple[str, str, str, str]] = []
    for _lbl, folder in targets:
        planned.extend(_reorg.scan_for_reorganization(folder, STATE.routes))

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "count": len(planned),
            "moves": [
                {"file": os.path.basename(s), "from": o, "to": n}
                for s, _d, o, n in planned[:100]
            ],
        }
    ok, err = _reorg.execute_reorganization(planned)
    for lbl, folder in targets:
        _reorg._log_batch(lbl, folder, ok, err)
    if ok:
        _report_event("MOVE", f"{ok} file(s)", f"applied routes.json rules ({scope})")
    return {"ok": True, "dry_run": False, "moved": ok, "errors": err}


# ----------------------------------------------------------------- HTTP Handler
class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _valid_local_origin(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        allowed_hosts = {f"127.0.0.1:{STATE.port}", f"localhost:{STATE.port}", "127.0.0.1", "localhost"}
        if host and host not in allowed_hosts and not host.startswith("127.0.0.1:") and not host.startswith("localhost:"):
            return False
        for hdr in ("Origin", "Referer"):
            val = (self.headers.get(hdr) or "").strip()
            if val:
                u = urllib.parse.urlparse(val)
                if u.hostname not in ("127.0.0.1", "localhost"):
                    return False
        return True

    def _has_token(self, qs: dict) -> bool:
        hdr_tok = (self.headers.get("X-SSS-Token") or "").strip()
        qs_tok = (qs.get("token") or [""])[0].strip()
        return secrets.compare_digest(hdr_tok or qs_tok, SESSION_TOKEN)

    def _send_json(self, data: dict | list, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass

    def _send_bytes(self, data: bytes, ctype: str, disposition: str = "") -> None:
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(min(length, 32 * 1024 * 1024)) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        if not self._valid_local_origin():
            self._send_json({"error": "Forbidden host/origin"}, 403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            STATE.touch()
            if not UI_HTML.is_file():
                self._send_json({"error": "dashboard_ui.html missing"}, 500)
                return
            html = UI_HTML.read_text(encoding="utf-8").replace("__SSS_TOKEN__", SESSION_TOKEN)
            self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/stats":
            STATE.touch()
            self._send_json(_collect_live_stats())
            return

        if path == "/api/heartbeat":
            STATE.touch()
            self._send_json({"ok": True})
            return

        if path == "/api/clean_preview":
            STATE.touch()
            raw_exts = (qs.get("exts") or [".png"])[0]
            exts = tuple(e.strip().lower() for e in raw_exts.split(",") if e.strip())
            self._send_json(_clean_preview(exts))
            return

        if path == "/api/history":
            STATE.touch()
            q = (qs.get("q") or [""])[0]
            kind = (qs.get("kind") or ["all"])[0]
            fmt = (qs.get("format") or ["json"])[0].lower()
            items = _read_history(q, kind)
            if fmt == "csv":
                if not self._has_token(qs):
                    self._send_json({"error": "Missing or invalid session token"}, 403)
                    return
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["Timestamp", "Category", "Source", "Message"])
                for it in items:
                    w.writerow([it["ts"], it["kind"], it["source"], it["message"]])
                self._send_bytes(buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                 'attachment; filename="syncsomeshi_history.csv"')
                return
            self._send_json({"items": items})
            return

        if path == "/api/failed":
            STATE.touch()
            self._send_json({"items": _failed_uploads_list()})
            return

        if path == "/api/hotspot":
            STATE.touch()
            self._send_json(STATE.hotspot.get_status(refresh=True))
            return

        if path == "/api/syncthing_live":
            STATE.touch()
            STATE.cfg.refresh()
            info = SyncthingCtl(STATE.cfg).live_telemetry()
            now = time.monotonic()
            with STATE.lock:
                tot_in_bps = 0.0
                tot_out_bps = 0.0
                for d in info.get("devices") or []:
                    did = d["id"]
                    prev = STATE._st_prev.get(did)
                    in_bps = out_bps = 0.0
                    if prev:
                        dt = now - prev[0]
                        if 0.2 <= dt <= 60.0:
                            in_bps = max(0.0, (d["in_bytes"] - prev[1]) / dt)
                            out_bps = max(0.0, (d["out_bytes"] - prev[2]) / dt)
                    STATE._st_prev[did] = (now, d["in_bytes"], d["out_bytes"])
                    d["in_bps"] = round(in_bps, 1)
                    d["out_bps"] = round(out_bps, 1)
                    d["in_str"] = stats.fmt_compact_bytes(d["in_bytes"])
                    d["out_str"] = stats.fmt_compact_bytes(d["out_bytes"])
                    tot_in_bps += in_bps
                    tot_out_bps += out_bps
                info["total_in_bps"] = round(tot_in_bps, 1)
                info["total_out_bps"] = round(tot_out_bps, 1)
            self._send_json(info)
            return

        if path == "/api/records":
            if not self._has_token(qs):
                self._send_json({"error": "Missing session token"}, 403)
                return
            STATE.touch()
            kind = (qs.get("kind") or ["done"])[0].lower()
            q = (qs.get("q") or [""])[0].strip().lower()
            rows: list[dict] = []
            if kind == "done":
                st_db = DATA_DIR / "state.db"
                if st_db.is_file():
                    with sqlite3.connect(str(st_db)) as conn:
                        for key, avif, ts in conn.execute(
                            "SELECT key, avif, ts FROM done ORDER BY ts DESC LIMIT 600"
                        ).fetchall():
                            name = key.rsplit("|", 1)[0]
                            if q and q not in name.lower() and q not in (avif or "").lower():
                                continue
                            rows.append({
                                "id": key,
                                "name": name,
                                "detail": avif or "",
                                "ts": datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "",
                            })
                            if len(rows) >= 200:
                                break
            elif kind == "gpics":
                gp_db = DATA_DIR / "gphotos.db"
                if gp_db.is_file():
                    with sqlite3.connect(str(gp_db)) as conn:
                        for sha1, aid, fp, fsz, uat in conn.execute(
                            "SELECT sha1, album_id, file_path, file_size, uploaded_at FROM uploaded ORDER BY uploaded_at DESC LIMIT 600"
                        ).fetchall():
                            name = os.path.basename(fp)
                            if q and q not in name.lower() and q not in fp.lower():
                                continue
                            rows.append({
                                "id": f"{sha1}|{aid}",
                                "name": name,
                                "detail": f"{stats.fmt_compact_bytes(fsz)} · album {_mask_album_id(aid) if aid else '[Library]'}",
                                "ts": datetime.datetime.fromtimestamp(uat).strftime("%Y-%m-%d %H:%M:%S") if uat else "",
                            })
                            if len(rows) >= 200:
                                break
            elif kind == "undo":
                up = DATA_DIR / "undo_log.json"
                if up.is_file():
                    try:
                        batches = json.loads(up.read_text(encoding="utf-8"))
                        for b in reversed(batches):
                            bid = b.get("batch_id", "")
                            ops = b.get("ops") or b.get("moves") or []
                            sample = ", ".join(os.path.basename(o.get("dst", "")) for o in ops[:3])
                            if q and q not in bid.lower() and q not in sample.lower():
                                continue
                            rows.append({
                                "id": bid,
                                "name": f"Batch {bid} ({len(ops)} move(s))",
                                "detail": sample + (f" +{len(ops)-3} more" if len(ops) > 3 else ""),
                                "ts": b.get("ts", ""),
                            })
                    except Exception:
                        pass
            self._send_json({"items": rows})
            return

        if path == "/api/config":
            STATE.touch()
            reveal = (qs.get("reveal") or ["0"])[0] == "1"
            if reveal and not self._has_token(qs):
                self._send_json({"error": "Missing session token"}, 403)
                return
            STATE.cfg.refresh()
            cfg_copy = copy.deepcopy(STATE.cfg.data)
            auth_resolved = load_auth_data(STATE.cfg)
            auth_ok = bool(auth_resolved)
            gp = cfg_copy.setdefault("google_photos", {})
            ao = cfg_copy.setdefault("album_organizer", {})
            if not reveal:
                if gp.get("auth_data"):
                    gp["auth_data"] = _MASK
                if gp.get("gotohp_config"):
                    gp["gotohp_config"] = _MASK
                if ao.get("gemini_api_key"):
                    ao["gemini_api_key"] = _MASK
            self._send_json({
                "config": cfg_copy,
                "masked": not reveal,
                "auth_configured": auth_ok,
                "auth_hint": ("config.json override" if (STATE.cfg.get("google_photos", "auth_data") or "").strip()
                              else ("gotohp.config detected" if auth_ok else "no credentials detected")),
            })
            return

        if path == "/api/organizer/state":
            STATE.touch()
            STATE.cfg.refresh()
            odb = None
            try:
                from app.album_organizer.db import OrganizerDB
                odb = OrganizerDB()
                org_port = int(STATE.cfg.get("album_organizer", "organizer_port", default=48733) or 48733)
                raw_st = ipc.send(org_port, json.dumps({"action": "status"}), timeout=0.45)
                try:
                    worker_st = json.loads(raw_st) if raw_st else {"ok": True, "running": False, "paused": False, "status": "stopped"}
                except Exception:
                    worker_st = {"ok": False, "running": False, "paused": False, "status": "error"}
                q_state = (qs.get("state") or [""])[0]
                STATE.routes.refresh()
                raw_albs = STATE.routes.data.get("google_photos_albums") or {}
                cached_albums = [
                    {"name": k, "masked_id": _mask_album_id(v)}
                    for k, v in sorted(raw_albs.items())
                    if v and not str(v).startswith("••••")
                ]
                self._send_json({
                    "ok": True,
                    "worker": worker_st,
                    "counts": odb.counts_by_state(),
                    "items": odb.list_items(state=q_state, limit=100),
                    "conflicts": odb.list_conflicts("open"),
                    "titles": odb.list_ai_titles("pending"),
                    "albums": odb.list_album_inbox("pending"),
                    "folder_mappings": odb.list_folder_summary(),
                    "cached_albums": cached_albums,
                    "settings": {
                        "grace_hours": float(STATE.cfg.get("album_organizer", "grace_hours", default=2.0) or 0.0),
                        "daily_budget": int(STATE.cfg.get("album_organizer", "daily_budget", default=200) or 200),
                        "auto_create_missing_albums": bool(STATE.cfg.get("album_organizer", "auto_create_missing_albums", default=False)),
                        "dry_run": bool(STATE.cfg.get("album_organizer", "dry_run", default=True)),
                        "cleanup_enabled": bool(STATE.cfg.get("album_organizer", "cleanup_enabled", default=False)),
                    },
                    "dry_run": bool(STATE.cfg.get("album_organizer", "dry_run", default=True)),
                    "cleanup_enabled": bool(STATE.cfg.get("album_organizer", "cleanup_enabled", default=False)),
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            finally:
                if odb is not None:
                    odb.close()
            return

        if path == "/api/routes":
            STATE.touch()
            reveal = (qs.get("reveal") or ["0"])[0] == "1"
            if reveal and not self._has_token(qs):
                self._send_json({"error": "Missing session token"}, 403)
                return
            STATE.routes.refresh(force=True)
            rt = copy.deepcopy(STATE.routes.data)
            if not reveal:
                for r in rt.get("google_photos_routes", []):
                    if isinstance(r, dict) and r.get("album_id"):
                        parsed_id, _ = parse_album_id(r["album_id"])
                        r["album_id"] = _mask_album_id(parsed_id or r["album_id"])
                albums = rt.get("google_photos_albums")
                if isinstance(albums, dict):
                    rt["google_photos_albums"] = {k: _mask_album_id(v) for k, v in albums.items()}
            self._send_json({"routes": rt, "masked": not reveal})
            return

        if path == "/api/album_id_copy":
            if not self._has_token(qs):
                self._send_json({"error": "Missing session token"}, 403)
                return
            STATE.touch()
            STATE.routes.refresh(force=True)
            idx = int((qs.get("idx") or ["-1"])[0])
            lst = STATE.routes.data.get("google_photos_routes", [])
            if 0 <= idx < len(lst):
                raw_aid = lst[idx].get("album_id", "")
                parsed_id, _ = parse_album_id(raw_aid)
                self._send_json({"ok": True, "album_id": parsed_id or raw_aid})
            else:
                self._send_json({"ok": False, "error": "Invalid route index"}, 404)
            return

        if path == "/api/changes":
            STATE.touch()
            self._send_json({
                "changes": stats.get_config_changes(),
                "has_config_bak": Path(str(CONFIG_FILE) + ".bak").is_file(),
                "has_routes_bak": Path(str(ROUTES_FILE) + ".bak").is_file(),
            })
            return

        if path == "/api/backups":
            STATE.touch()
            bdir = _backup_dir()
            items = []
            for zp in sorted(bdir.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
                st = zp.stat()
                items.append({
                    "name": zp.name,
                    "size_str": stats.fmt_compact_bytes(st.st_size),
                    "ts": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                })
            self._send_json({"dir": str(bdir), "items": items})
            return

        if path == "/api/backup_download":
            if not self._has_token(qs):
                self._send_json({"error": "Missing session token"}, 403)
                return
            fname = os.path.basename((qs.get("file") or [""])[0])
            if not fname.endswith(".zip"):
                self._send_json({"error": "Invalid filename"}, 400)
                return
            zp = _backup_dir() / fname
            if not zp.is_file():
                self._send_json({"error": "Backup not found"}, 404)
                return
            self._send_bytes(zp.read_bytes(), "application/zip", f'attachment; filename="{fname}"')
            return

        self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        if not self._valid_local_origin():
            self._send_json({"error": "Forbidden host/origin"}, 403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not self._has_token(qs):
            self._send_json({"ok": False, "error": "Missing or invalid session token"}, 403)
            return

        if path == "/api/closing":
            STATE.mark_closing()
            self._send_json({"ok": True})
            return

        if path == "/api/shutdown":
            self._send_json({"ok": True})
            STATE.trigger_shutdown()
            return

        STATE.touch()
        try:
            body = self._read_json_body()
        except Exception as e:
            self._send_json({"ok": False, "error": f"Invalid JSON: {e}"}, 400)
            return

        if path == "/api/control":
            action = str(body.get("action") or "").lower()
            if action in ("start", "stop", "toggle", "game-on", "game-off"):
                port = int(STATE.cfg.get("control_port", default=48731))
                res = ipc.send(port, action, timeout=3.0)
                if not res and action == "start":
                    pyw = shutil.which("pythonw.exe") or sys.executable
                    subprocess.Popen([pyw, str(APP_ROOT / "SyncSomeShi.pyw"), "--start"], cwd=str(APP_ROOT))
                    self._send_json({"ok": True, "started_daemon": True})
                    return
                self._send_json({"ok": bool(res), "result": res})
                return

            if action == "pause_global":
                paused = bool(body.get("paused", False))
                resp = _daemon_ipc({"action": "pause_global", "paused": paused})
                if resp is None:
                    cur = stats.load_pause_state()
                    cur["global_paused"] = paused
                    resp = {"ok": True, "pause": stats.save_pause_state(cur)}
                self._send_json(resp)
                return

            if action == "pause_module":
                mod = str(body.get("module") or "")
                paused = bool(body.get("paused", False))
                resp = _daemon_ipc({"action": "pause_module", "module": mod, "paused": paused})
                if resp is None:
                    cur = stats.load_pause_state()
                    if mod in cur["modules"]:
                        cur["modules"][mod] = paused
                    resp = {"ok": True, "pause": stats.save_pause_state(cur)}
                self._send_json(resp)
                return

            if action == "retry_failed":
                fp = body.get("file_path") or None
                resp = _daemon_ipc({"action": "retry_failed", "file_path": fp})
                if resp is None:
                    self._send_json({"ok": False, "error": "Start SyncSomeShi daemon to retry uploads"})
                    return
                self._send_json(resp)
                return

            if action == "set_cfg":
                keys = body.get("keys") or []
                value = body.get("value")
                resp = _daemon_ipc({"action": "set_cfg", "keys": keys, "value": value})
                if resp is None and isinstance(keys, list) and keys:
                    STATE.cfg.set(*keys, value=value)
                    resp = {"ok": True}
                self._send_json(resp or {"ok": False})
                return

            if action == "clean":
                exts = tuple(body.get("exts") or [".png"])
                mode = str(body.get("mode") or "delete")
                resp = _daemon_ipc({"action": "clean", "exts": list(exts), "mode": mode}, timeout=30.0)
                if resp is None:
                    eng = Engine(STATE.cfg, STATE.routes)
                    res = eng.clean_capture_files(exts=exts, mode=mode)
                    resp = {"ok": True, **res}
                self._send_json(resp)
                return

            if action == "rescan":
                resp = _daemon_ipc({"action": "rescan"})
                self._send_json(resp or {"ok": False, "error": "Daemon not running"})
                return

            self._send_json({"ok": False, "error": f"Unknown control action: {action}"}, 400)
            return

        if path == "/api/open_default":
            url = f"http://127.0.0.1:{STATE.port}/"
            webbrowser.open(url)
            self._send_json({"ok": True, "url": url})
            return

        if path == "/api/hotspot":
            act = str(body.get("action") or "toggle").lower()
            if act == "on":
                res = STATE.hotspot.turn_on()
            elif act == "off":
                res = STATE.hotspot.turn_off()
            elif act == "cancel":
                res = STATE.hotspot.cancel_wait()
            else:
                res = STATE.hotspot.toggle()
            self._send_json({"ok": True, **res})
            return

        if path == "/api/records_delete":
            kind = str(body.get("kind") or "").lower()
            ids = list(body.get("ids") or [])
            sub_action = str(body.get("sub_action") or "delete").lower()
            if not ids:
                self._send_json({"ok": False, "error": "No items selected"}, 400)
                return
            deleted = 0
            if kind == "done":
                resp = _daemon_ipc({"action": "forget_done", "keys": ids})
                if resp and resp.get("ok"):
                    deleted = int(resp.get("deleted", 0))
                else:
                    st_db = DATA_DIR / "state.db"
                    if st_db.is_file():
                        with sqlite3.connect(str(st_db)) as conn:
                            for k in ids:
                                cur = conn.execute("DELETE FROM done WHERE key=?", (k,))
                                deleted += cur.rowcount or 0
                            conn.commit()
                stats.push_event("CLEAN", f"{deleted} cache record(s)", "forgot converted cache")
            elif kind == "gpics":
                gp_db = DATA_DIR / "gphotos.db"
                if gp_db.is_file():
                    with sqlite3.connect(str(gp_db)) as conn:
                        for item_id in ids:
                            if "|" in item_id:
                                sha1, aid = item_id.split("|", 1)
                                cur = conn.execute("DELETE FROM uploaded WHERE sha1=? AND album_id=?", (sha1, aid))
                                conn.execute("DELETE FROM file_cache WHERE sha1=? AND album_id=?", (sha1, aid))
                                deleted += cur.rowcount or 0
                        conn.commit()
            elif kind == "undo":
                up = DATA_DIR / "undo_log.json"
                if up.is_file():
                    batches = json.loads(up.read_text(encoding="utf-8"))
                    id_set = set(ids)
                    kept = []
                    for b in batches:
                        if b.get("batch_id") in id_set:
                            if sub_action == "undo":
                                for m in reversed(b.get("ops") or b.get("moves") or []):
                                    src, dst = m.get("src"), m.get("dst")
                                    if src and dst and os.path.isfile(dst) and not os.path.isfile(src):
                                        os.makedirs(os.path.dirname(src), exist_ok=True)
                                        os.replace(dst, src)
                            deleted += 1
                        else:
                            kept.append(b)
                    _atomic_write(up, json.dumps(kept, indent=2, ensure_ascii=False) + "\n")
            elif kind == "textlog":
                # Delete exact log lines matching selected signatures
                targets = set(ids)
                for fname in ("syncsomeshi.log", "rename_tool.log", "reorganize_log.log"):
                    lp_file = DATA_DIR / fname
                    if not lp_file.is_file():
                        continue
                    try:
                        lines = lp_file.read_text(encoding="utf-8", errors="replace").splitlines()
                        new_lines = []
                        for ln in lines:
                            if any(t in ln for t in targets):
                                deleted += 1
                            else:
                                new_lines.append(ln)
                        if len(new_lines) != len(lines):
                            lp_file.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
                    except OSError:
                        pass
            self._send_json({"ok": True, "deleted": deleted})
            return

        if path == "/api/manual_pick":
            mode = str(body.get("mode") or "files")
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                picked: list[str] = []
                if mode == "folder":
                    d = filedialog.askdirectory(title="Select folder for SyncSomeShi Workbench", parent=root)
                    if d:
                        for fn in sorted(os.listdir(d)):
                            fp = os.path.join(d, fn)
                            if os.path.isfile(fp) and os.path.splitext(fn)[1].lower() in (".jxr", ".png", ".avif"):
                                picked.append(fp)
                else:
                    fs = filedialog.askopenfilenames(
                        title="Select screenshot files",
                        filetypes=[("Screenshots", "*.jxr *.png *.avif"), ("All files", "*.*")],
                        parent=root,
                    )
                    picked = list(fs)
                root.destroy()
                self._send_json({"ok": True, "items": [_inspect_manual_file(p) for p in picked]})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/manual_resolve":
            req_items = body.get("items") or []
            resolved = _resolve_dropped_files(req_items)
            self._send_json({"ok": True, "items": resolved})
            return

        if path == "/api/manual_convert":
            paths = list(body.get("paths") or [])
            custom_out = (body.get("out_dir") or "").strip()
            res = _run_manual_convert(paths, custom_out)
            self._send_json(res)
            return

        if path == "/api/manual_rename":
            paths = list(body.get("paths") or [])
            game = (body.get("game") or "").strip()
            dry_run = bool(body.get("dry_run", True))
            res = _run_manual_rename(paths, game, dry_run=dry_run)
            self._send_json(res)
            return

        if path == "/api/manual_apply_routes":
            scope = str(body.get("scope") or "c")
            dry_run = bool(body.get("dry_run", True))
            res = _run_manual_reorganize(scope, dry_run=dry_run)
            self._send_json(res)
            return

        if path == "/api/config":
            new_cfg = body.get("config")
            if not isinstance(new_cfg, dict):
                self._send_json({"ok": False, "error": "Missing config object"}, 400)
                return
            STATE.cfg.refresh()
            old_cfg = copy.deepcopy(STATE.cfg.data)
            merged = copy.deepcopy(new_cfg)
            gp_new = merged.get("google_photos")
            gp_old = old_cfg.get("google_photos", {})
            if isinstance(gp_new, dict):
                if gp_new.get("auth_data") == _MASK:
                    gp_new["auth_data"] = gp_old.get("auth_data", "")
                if gp_new.get("gotohp_config") == _MASK:
                    gp_new["gotohp_config"] = gp_old.get("gotohp_config", "")
            ao_new = merged.get("album_organizer")
            ao_old = old_cfg.get("album_organizer", {})
            if isinstance(ao_new, dict) and ao_new.get("gemini_api_key") == _MASK:
                ao_new["gemini_api_key"] = ao_old.get("gemini_api_key", "")

            errs, warns = _validate_config(merged)
            if errs:
                self._send_json({"ok": False, "errors": errs, "error": "; ".join(errs)}, 400)
                return
            if warns and not body.get("force"):
                self._send_json({"ok": False, "needs_confirm": True, "warnings": warns})
                return

            bak_path = Path(str(CONFIG_FILE) + ".bak")
            if CONFIG_FILE.is_file():
                _atomic_write(bak_path, CONFIG_FILE.read_text(encoding="utf-8"))
            _atomic_write(CONFIG_FILE, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
            STATE.cfg.load()
            diff = _summarize_diff(old_cfg, merged)
            summary = ", ".join(diff) if diff else "saved config.json"
            stats.record_config_change("config.json", summary, bak_path.name)
            _daemon_ipc({"action": "reload", "rescan": True})
            self._send_json({"ok": True, "summary": summary, "warnings": warns})
            return

        if path == "/api/organizer/action":
            act = str(body.get("action") or "").lower()
            STATE.cfg.refresh()
            org_port = int(STATE.cfg.get("album_organizer", "organizer_port", default=48733) or 48733)
            try:
                if act in ("pause", "resume", "scan", "scan_history", "run_once", "check_now", "create_album", "map_album"):
                    ipc_payload = {
                        "action": act,
                        "dry_run": body.get("dry_run"),
                        "force_now": True if act == "run_once" else bool(body.get("force_now", False)),
                        "item_id": body.get("item_id"),
                        "inbox_id": body.get("inbox_id"),
                        "album_name": body.get("album_name"),
                        "local_folder": body.get("local_folder"),
                        "album_id": body.get("album_id"),
                    }
                    raw_st = ipc.send(org_port, json.dumps(ipc_payload), timeout=120.0)
                    if raw_st:
                        try:
                            self._send_json(json.loads(raw_st))
                        except Exception as je:
                            self._send_json({"ok": False, "error": f"Invalid worker response: {je}"}, 500)
                        return
                    from app.album_organizer.worker import OrganizerWorker
                    w = OrganizerWorker(cfg=STATE.cfg, routes=STATE.routes)
                    try:
                        if act == "scan":
                            res = w.scan_local_media()
                        elif act == "scan_history":
                            res = w.scan_historical_archive()
                        elif act == "run_once":
                            res = w.run_once(dry_run=body.get("dry_run"), force_now=True)
                        elif act == "check_now":
                            res = w.check_item_now(int(body.get("item_id") or 0), dry_run=body.get("dry_run"))
                        elif act == "create_album":
                            res = w.create_album_for_inbox(int(body.get("inbox_id") or 0), str(body.get("album_name") or ""))
                        elif act == "map_album":
                            alb_name = str(body.get("album_name") or "")
                            alb_id = str(body.get("album_id") or "")
                            if not alb_id and alb_name:
                                STATE.routes.refresh()
                                alb_id = str((STATE.routes.data.get("google_photos_albums") or {}).get(alb_name) or "")
                            res = w.map_folder_to_album(
                                str(body.get("local_folder") or ""),
                                alb_name,
                                alb_id,
                                inbox_id=int(body["inbox_id"]) if body.get("inbox_id") else None,
                            )
                        elif act == "pause":
                            w.set_paused(True, "Paused from dashboard")
                            res = w.status_dict()
                        else:
                            w.set_paused(False)
                            res = w.status_dict()
                        self._send_json(res)
                    finally:
                        w.db.close()
                    return

                if act == "save_settings":
                    STATE.cfg.refresh()
                    ao = STATE.cfg.data.setdefault("album_organizer", {})
                    for key in ("grace_hours", "daily_budget", "auto_create_missing_albums", "dry_run", "cleanup_enabled"):
                        if key in body:
                            ao[key] = body[key]
                    STATE.cfg.save()
                    self._send_json({"ok": True, "settings": {
                        "grace_hours": float(ao.get("grace_hours", 2.0) or 0.0),
                        "daily_budget": int(ao.get("daily_budget", 200) or 200),
                        "auto_create_missing_albums": bool(ao.get("auto_create_missing_albums", False)),
                        "dry_run": bool(ao.get("dry_run", True)),
                        "cleanup_enabled": bool(ao.get("cleanup_enabled", False)),
                    }})
                    return

                from app.album_organizer.db import OrganizerDB
                odb = OrganizerDB()
                try:
                    if act == "decide_title":
                        nt = str(body.get("norm_title") or "")
                        st = str(body.get("decision") or "approved")
                        folder = str(body.get("folder") or "").strip()
                        ok = odb.set_ai_title_decision(nt, st, folder)
                        if ok and st == "approved" and folder and body.get("save_rule", True):
                            cached = odb.get_ai_title(nt) or {}
                            try:
                                rule = json.loads(cached.get("suggested_rule_json") or "{}")
                            except Exception:
                                rule = {}
                            rule["folder"] = folder
                            rule.setdefault("enabled", True)
                            rule.setdefault("contains", cached.get("raw_title") or folder)
                            STATE.routes.refresh(force=True)
                            pats = list(STATE.routes.data.get("patterns") or [])
                            pats.append(rule)
                            STATE.routes.data["patterns"] = pats
                            STATE.routes._save()
                            _daemon_ipc({"action": "reload", "rescan": False})
                        self._send_json({"ok": ok})
                        return

                    if act == "resolve_conflict":
                        cid = int(body.get("conflict_id") or 0)
                        mk = str(body.get("media_key") or "")
                        st = str(body.get("status") or "resolved")
                        self._send_json({"ok": odb.resolve_conflict(cid, mk, st)})
                        return

                    if act == "resolve_album":
                        aid_in = int(body.get("inbox_id") or 0)
                        st = str(body.get("status") or "approved")
                        alb_id = str(body.get("album_id") or "")
                        row = odb.resolve_album_inbox(aid_in, st, alb_id)
                        self._send_json({"ok": bool(row), "row": row})
                        return

                    if act in ("cleanup_preview", "cleanup_execute"):
                        from app.album_organizer.worker import OrganizerWorker
                        w = OrganizerWorker(cfg=STATE.cfg, routes=STATE.routes, db=odb)
                        if act == "cleanup_preview":
                            self._send_json(w.preview_cleanup())
                        else:
                            if not STATE.cfg.get("album_organizer", "cleanup_enabled", default=False) and not body.get("force"):
                                self._send_json({"ok": False, "error": "Enable cleanup_enabled in Organizer Settings first"}, 400)
                                return
                            ids = list(body.get("item_ids") or [])
                            dry = bool(body.get("dry_run", True))
                            self._send_json(w.execute_cleanup(ids, dry_run=dry))
                        return
                finally:
                    odb.close()
                self._send_json({"ok": False, "error": f"Unknown organizer action: {act}"}, 400)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/routes":
            new_routes = body.get("routes")
            if not isinstance(new_routes, dict):
                self._send_json({"ok": False, "error": "Missing routes object"}, 400)
                return
            STATE.routes.refresh(force=True)
            old_routes = copy.deepcopy(STATE.routes.data)
            merged_rt = copy.deepcopy(new_routes)

            # Preserve real album IDs when UI saves while masked
            old_gp_by_src = {}
            for r in old_routes.get("google_photos_routes", []):
                if isinstance(r, dict) and r.get("source_folder"):
                    old_gp_by_src[r["source_folder"]] = r.get("album_id", "")
            old_gp_list = old_routes.get("google_photos_routes", [])
            for idx, r in enumerate(merged_rt.get("google_photos_routes", [])):
                if isinstance(r, dict) and _is_masked_album(r.get("album_id", "")):
                    if r.get("source_folder") in old_gp_by_src:
                        r["album_id"] = old_gp_by_src[r["source_folder"]]
                    elif idx < len(old_gp_list):
                        r["album_id"] = old_gp_list[idx].get("album_id", "")

            if isinstance(merged_rt.get("google_photos_albums"), dict):
                old_alb = old_routes.get("google_photos_albums", {})
                for k, v in list(merged_rt["google_photos_albums"].items()):
                    if _is_masked_album(str(v)) and k in old_alb:
                        merged_rt["google_photos_albums"][k] = old_alb[k]

            errs, warns = _validate_routes(merged_rt)
            if errs:
                self._send_json({"ok": False, "errors": errs, "error": "; ".join(errs)}, 400)
                return
            if warns and not body.get("force"):
                self._send_json({"ok": False, "needs_confirm": True, "warnings": warns})
                return

            bak_path = Path(str(ROUTES_FILE) + ".bak")
            if ROUTES_FILE.is_file():
                _atomic_write(bak_path, ROUTES_FILE.read_text(encoding="utf-8"))
            _atomic_write(ROUTES_FILE, json.dumps(merged_rt, indent=2, ensure_ascii=False) + "\n")
            STATE.routes.refresh(force=True)
            diff = _summarize_diff(old_routes, merged_rt)
            summary = ", ".join(diff) if diff else "saved routes.json"
            stats.record_config_change("routes.json", summary, bak_path.name)
            _daemon_ipc({"action": "reload", "rescan": True})
            self._send_json({"ok": True, "summary": summary, "warnings": warns})
            return

        if path == "/api/scan_albums":
            try:
                STATE.cfg.refresh()
                albums = fetch_albums(STATE.cfg)
                bak_path = Path(str(ROUTES_FILE) + ".bak")
                if ROUTES_FILE.is_file():
                    _atomic_write(bak_path, ROUTES_FILE.read_text(encoding="utf-8"))
                STATE.routes.set_google_photos_albums(albums)
                stats.record_config_change("routes.json", f"fetched {len(albums)} Google Photos albums", bak_path.name)
                _daemon_ipc({"action": "reload", "rescan": False})
                reveal = bool(body.get("reveal", False))
                out_albums = albums if reveal else {k: _mask_album_id(v) for k, v in albums.items()}
                self._send_json({"ok": True, "albums": out_albums, "masked": not reveal})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/backup":
            try:
                zp = create_backup_zip(
                    include_db=bool(body.get("include_db", False)),
                    include_changes=bool(body.get("include_changes", False)),
                    include_credentials=bool(body.get("include_credentials", False)),
                )
                self._send_json({
                    "ok": True,
                    "filename": zp.name,
                    "path": str(zp),
                    "download_url": f"/api/backup_download?file={urllib.parse.quote(zp.name)}&token={urllib.parse.quote(SESSION_TOKEN)}",
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/restore_preview":
            try:
                if body.get("zip_b64"):
                    raw = base64.b64decode(body["zip_b64"])
                elif body.get("file"):
                    zp = _backup_dir() / os.path.basename(str(body["file"]))
                    raw = zp.read_bytes()
                else:
                    self._send_json({"ok": False, "error": "No backup file specified"}, 400)
                    return
                info = _inspect_zip_bytes(raw)
                self._send_json({
                    "ok": True,
                    "manifest": info["manifest"],
                    "has_db": info["has_db"],
                    "has_changes": info["has_changes"],
                    "config_diff": info["config_diff"],
                    "routes_diff": info["routes_diff"],
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            return

        if path == "/api/restore_apply":
            try:
                if body.get("zip_b64"):
                    raw = base64.b64decode(body["zip_b64"])
                elif body.get("file"):
                    zp = _backup_dir() / os.path.basename(str(body["file"]))
                    raw = zp.read_bytes()
                else:
                    self._send_json({"ok": False, "error": "No backup file specified"}, 400)
                    return
                info = _inspect_zip_bytes(raw)
                # Automatic pre-restore backup first
                pre_zip = create_backup_zip(include_db=True, include_changes=True, include_credentials=False,
                                            prefix="pre_restore")
                new_cfg = info["_cfg"]
                STATE.cfg.refresh()
                # Preserve existing credentials if backup excluded them
                gp_new = new_cfg.setdefault("google_photos", {})
                gp_old = STATE.cfg.data.get("google_photos", {})
                if not gp_new.get("auth_data") and gp_old.get("auth_data"):
                    gp_new["auth_data"] = gp_old["auth_data"]
                if not gp_new.get("gotohp_config") and gp_old.get("gotohp_config"):
                    gp_new["gotohp_config"] = gp_old["gotohp_config"]

                _atomic_write(CONFIG_FILE, json.dumps(new_cfg, indent=2, ensure_ascii=False) + "\n")
                _atomic_write(ROUTES_FILE, json.dumps(info["_routes"], indent=2, ensure_ascii=False) + "\n")
                if body.get("restore_db") and info["_db_bytes"]:
                    tmp_db = DATA_DIR / "gphotos.db.tmp"
                    tmp_db.write_bytes(info["_db_bytes"])
                    os.replace(tmp_db, DATA_DIR / "gphotos.db")
                if body.get("restore_changes") and info["_chg_bytes"]:
                    tmp_chg = DATA_DIR / "config_changes.json.tmp"
                    tmp_chg.write_bytes(info["_chg_bytes"])
                    os.replace(tmp_chg, DATA_DIR / "config_changes.json")

                STATE.cfg.load()
                STATE.routes.refresh(force=True)
                stats.record_config_change("config.json + routes.json",
                                           f"restored backup (pre-restore: {pre_zip.name})", pre_zip.name)
                _daemon_ipc({"action": "reload", "rescan": True})
                self._send_json({"ok": True, "pre_restore": pre_zip.name})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            return

        if path == "/api/revert":
            target = str(body.get("file") or "")
            if target == "config.json":
                bak = Path(str(CONFIG_FILE) + ".bak")
                if not bak.is_file():
                    self._send_json({"ok": False, "error": "No config.json.bak found"}, 404)
                    return
                _atomic_write(CONFIG_FILE, bak.read_text(encoding="utf-8"))
                STATE.cfg.load()
                stats.record_config_change("config.json", "reverted from config.json.bak", bak.name)
                _daemon_ipc({"action": "reload", "rescan": True})
                self._send_json({"ok": True})
                return
            if target == "routes.json":
                bak = Path(str(ROUTES_FILE) + ".bak")
                if not bak.is_file():
                    self._send_json({"ok": False, "error": "No routes.json.bak found"}, 404)
                    return
                _atomic_write(ROUTES_FILE, bak.read_text(encoding="utf-8"))
                STATE.routes.refresh(force=True)
                stats.record_config_change("routes.json", "reverted from routes.json.bak", bak.name)
                _daemon_ipc({"action": "reload", "rescan": True})
                self._send_json({"ok": True})
                return
            self._send_json({"ok": False, "error": "Unknown target file"}, 400)
            return

        self._send_json({"error": "not found"}, 404)


def _watchdog_loop() -> None:
    """Unload dashboard server cleanly when browser window closes (or after 3m lost heartbeat)."""
    while not STATE._stopping:
        time.sleep(1.0)
        with STATE.lock:
            now = time.monotonic()
            if STATE.closing_at is not None and now >= STATE.closing_at:
                break
            if STATE.saw_client and (now - STATE.last_seen) > 180.0:
                break
            if not STATE.saw_client and (now - STATE.started_at) > 60.0:
                break
    STATE.trigger_shutdown()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    no_browser = "--no-browser" in argv
    app_mode = "--browser-only" not in argv
    STATE.cfg.refresh()
    port = int(STATE.cfg.get("dashboard_port", default=48732))
    STATE.port = port
    url = f"http://127.0.0.1:{port}/"

    if _port_listening(port):
        if not no_browser:
            _launch_app_window(url, app_mode=app_mode, cfg=STATE.cfg)
        return 0

    stats.cap_data_logs()
    threading.Thread(target=_maybe_auto_daily_backup, name="dash-daily-bak", daemon=True).start()
    psutil.cpu_percent(interval=None)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler)
    httpd.daemon_threads = True
    STATE.httpd = httpd

    threading.Thread(target=_watchdog_loop, name="dash-watchdog", daemon=True).start()
    if not no_browser:
        threading.Timer(0.25, lambda: _launch_app_window(url, app_mode=app_mode, cfg=STATE.cfg)).start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        STATE.trigger_shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
