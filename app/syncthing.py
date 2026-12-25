"""Start/stop Syncthing cleanly and measure its resource use."""
from __future__ import annotations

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

    def procs(self) -> list[psutil.Process]:
        out = []
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").lower() in _NAMES:
                out.append(p)
        return out

    def running(self) -> bool:
        return bool(self.procs())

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
