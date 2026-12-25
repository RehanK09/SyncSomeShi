"""Start/stop Syncthing cleanly and measure its resource use."""
from __future__ import annotations

import json
import logging
import os
import ssl
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET

import psutil

from . import winutil
from .config import Config, resolve_path

log = logging.getLogger("syncthing")
_NAMES = {"syncthing.exe", "syncthing"}


class Meter:
    """CPU%/RSS for groups of processes. Keeps Process objects so cpu_percent works."""

    def __init__(self):
        self._cache: dict[int, psutil.Process] = {}
        self._ncpu = psutil.cpu_count() or 1

    def sample(self, procs: list[psutil.Process]) -> tuple[float, int]:
        cpu = 0.0
        rss = 0
        live = set()
        for p in procs:
            try:
                q = self._cache.get(p.pid)
                if q is None or q.create_time() != p.create_time():
                    q = self._cache[p.pid] = p
                    q.cpu_percent(None)
                cpu += q.cpu_percent(None)
                rss += q.memory_info().rss
                live.add(p.pid)
            except psutil.Error:
                continue
        for pid in [k for k in self._cache if k not in live and not psutil.pid_exists(k)]:
            self._cache.pop(pid, None)
        return cpu / self._ncpu, rss


class SyncthingCtl:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._last_start = 0.0

    def procs(self) -> list[psutil.Process]:
        out = []
        for p in psutil.process_iter(["name"]):
            try:
                if (p.info["name"] or "").lower() in _NAMES:
                    out.append(p)
            except psutil.Error:
                continue
        return out

    def running(self) -> bool:
        return bool(self.procs())

    def ensure_alive(self) -> str:
        """Restart Syncthing cleanly if not running (debounced to prevent duplicates)."""
        if self.running():
            return "running"
        now = time.monotonic()
        if now - self._last_start < 10.0:
            return "starting"
        self._last_start = now
        res = self.start()
        log.info("Syncthing keep-alive restarted syncthing.exe")
        return res

    # -- gui/api info from Syncthing's own config.xml ------------------------
    def _home(self) -> str:
        home = self.cfg.get("syncthing", "home")
        if home:
            return resolve_path(home)
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/state")
        return os.path.join(base, "Syncthing" if os.name == "nt" else "syncthing")

    def _gui(self) -> tuple[str, str, bool]:
        """(address, apikey, tls) - falls back to defaults if config.xml is unreadable."""
        try:
            gui = ET.parse(os.path.join(self._home(), "config.xml")).getroot().find("gui")
            addr = (gui.findtext("address") or "127.0.0.1:8384").strip()
            key = (gui.findtext("apikey") or "").strip()
            return addr, key, gui.get("tls", "false").lower() == "true"
        except Exception:  # noqa: BLE001
            return "127.0.0.1:8384", "", False

    def ui_url(self) -> str:
        addr, _key, tls = self._gui()
        return f"{'https' if tls else 'http'}://{addr}"

    # -- control --------------------------------------------------------------
    def start(self) -> str:
        if self.running():
            return "already running"
        exe = resolve_path(self.cfg.get("syncthing", "exe"))
        if not os.path.isfile(exe):
            raise FileNotFoundError(f"Syncthing not found: {exe}")
        cmd = [exe, "--no-browser", "--no-restart"]  # --no-restart: stop really means stop
        home = self.cfg.get("syncthing", "home")
        if home:
            cmd += ["--home", resolve_path(home)]
        cmd += list(self.cfg.get("syncthing", "extra_args", default=[]))
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=winutil.process_flags(low_priority=False))
        self._last_start = time.monotonic()
        log.info("syncthing started")
        return "started"

    def _api_shutdown(self) -> bool:
        addr, key, tls = self._gui()
        if not key:
            return False
        url = f"{'https' if tls else 'http'}://{addr}/rest/system/shutdown"
        req = urllib.request.Request(url, method="POST", headers={"X-API-Key": key})
        ctx = ssl._create_unverified_context() if tls else None  # loopback + self-signed cert
        try:
            urllib.request.urlopen(req, timeout=4, context=ctx).read()
            return True
        except Exception as e:  # noqa: BLE001
            log.info("graceful shutdown request failed: %s", e)
            return False

    def stop(self) -> None:
        procs = self.procs()
        if not procs:
            return
        if self._api_shutdown():
            _gone, procs = psutil.wait_procs(procs, timeout=10)
        for p in procs:
            try:
                for c in p.children(recursive=True):
                    c.terminate()
                p.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(procs, timeout=3)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        log.info("syncthing stopped")

    def _api_get(self, endpoint: str, timeout: float = 0.9):
        addr, key, tls = self._gui()
        if not key:
            return None
        url = f"{'https' if tls else 'http'}://{addr}{endpoint}"
        req = urllib.request.Request(url, headers={"X-API-Key": key})
        ctx = ssl._create_unverified_context() if tls else None
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    def live_telemetry(self) -> dict:
        """On-demand query of Syncthing devices, connection status, speeds & recent files.

        Only invoked while the dashboard UI is open and visible.
        """
        ui = self.ui_url()
        if not self.running():
            return {"api_ok": False, "running": False, "ui_url": ui, "uptime": 0, "devices": [], "recent_files": []}

        status = self._api_get("/rest/system/status")
        conns = self._api_get("/rest/system/connections")
        cfg = self._api_get("/rest/system/config")
        events = self._api_get("/rest/events?since=0&limit=35&timeout=0")

        if not isinstance(status, dict) or not isinstance(conns, dict):
            return {"api_ok": False, "running": True, "ui_url": ui, "uptime": 0, "devices": [], "recent_files": []}

        my_id = status.get("myID", "")
        uptime = int(status.get("uptime", 0) or 0)
        conn_map = conns.get("connections") or {}

        devices: list[dict] = []
        if isinstance(cfg, dict):
            for dev in cfg.get("devices") or []:
                did = dev.get("deviceID", "")
                if not did or did == my_id:
                    continue
                cinfo = conn_map.get(did) or {}
                devices.append({
                    "id": did,
                    "short_id": did[:7],
                    "name": dev.get("name") or did[:7],
                    "connected": bool(cinfo.get("connected", False)),
                    "paused": bool(dev.get("paused", False)),
                    "address": cinfo.get("address") or "",
                    "type": cinfo.get("type") or "",
                    "in_bytes": int(cinfo.get("inBytesTotal", 0) or 0),
                    "out_bytes": int(cinfo.get("outBytesTotal", 0) or 0),
                    "started_at": cinfo.get("startedAt") or "",
                })

        recent_files: list[dict] = []
        if isinstance(events, list):
            for ev in reversed(events):
                et = ev.get("type", "")
                if et in ("ItemStarted", "ItemFinished", "FolderCompletion"):
                    d = ev.get("data") or {}
                    item = d.get("item") or ""
                    if not item and et == "FolderCompletion":
                        continue
                    recent_files.append({
                        "type": et,
                        "time": str(ev.get("time", ""))[11:19],
                        "folder": d.get("folder") or "",
                        "item": item,
                        "action": d.get("action") or "",
                        "error": d.get("error") or "",
                    })
                    if len(recent_files) >= 12:
                        break

        tot = conns.get("total") or {}
        return {
            "api_ok": True,
            "running": True,
            "ui_url": ui,
            "uptime": uptime,
            "total_in_bytes": int(tot.get("inBytesTotal", 0) or 0),
            "total_out_bytes": int(tot.get("outBytesTotal", 0) or 0),
            "devices": devices,
            "recent_files": recent_files,
        }
