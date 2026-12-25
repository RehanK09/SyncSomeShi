"""Safe, low-overhead Windows Mobile Hotspot controller using official WinRT APIs."""
from __future__ import annotations

import logging
import subprocess
import threading
import time

from . import stats, winutil
from .config import Config

log = logging.getLogger("app.hotspot")

# Single-quoted PowerShell snippet (no inner double quotes) executed only on demand / during active wait.
_PS_BASE = (
    "[Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] | Out-Null; "
    "[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null; "
    "$ip = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile(); "
    "$lvl = if ($ip) { $ip.GetNetworkConnectivityLevel().ToString() } else { 'None' }; "
    "$p = $ip; "
    "if (-not $p) { "
    "  $all = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles(); "
    "  foreach ($c in $all) { if ($c) { $p = $c; break } } "
    "} "
)

_PS_STATUS = _PS_BASE + (
    "if ($p) { "
    "  $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p); "
    "  Write-Output ($m.TetheringOperationalState.ToString() + '|' + $lvl) "
    "} else { Write-Output ('Unavailable|' + $lvl) }"
)

_PS_START = _PS_BASE + (
    "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -like 'IAsyncOperation*' })[0]; "
    "if ($p) { "
    "  $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p); "
    "  $cur = $m.TetheringOperationalState.ToString(); "
    "  if ($cur -eq 'Off') { "
    "    $op = $m.StartTetheringAsync(); "
    "    $t = $asTask.MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]).Invoke($null, @($op)); "
    "    $r = $t.GetAwaiter().GetResult(); "
    "    Write-Output ($r.Status.ToString() + '|' + $m.TetheringOperationalState.ToString() + '|' + $lvl) "
    "  } else { Write-Output ('Already|' + $cur + '|' + $lvl) } "
    "} else { Write-Output ('NoProfile|Unavailable|' + $lvl) }"
)

_PS_STOP = _PS_BASE + (
    "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -like 'IAsyncOperation*' })[0]; "
    "if ($p) { "
    "  $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p); "
    "  $cur = $m.TetheringOperationalState.ToString(); "
    "  if ($cur -eq 'On' -or $cur -eq 'InTransition') { "
    "    $op = $m.StopTetheringAsync(); "
    "    $t = $asTask.MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]).Invoke($null, @($op)); "
    "    $r = $t.GetAwaiter().GetResult(); "
    "    Write-Output ($r.Status.ToString() + '|' + $m.TetheringOperationalState.ToString() + '|' + $lvl) "
    "  } else { Write-Output ('Already|' + $cur + '|' + $lvl) } "
    "} else { Write-Output ('NoProfile|Unavailable|' + $lvl) }"
)


def _run_ps(script: str, timeout: float = 8.0) -> str:
    p = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        creationflags=winutil.process_flags(True), timeout=timeout,
    )
    return (p.stdout or "").strip().splitlines()[-1] if (p.stdout or "").strip() else ""


class HotspotManager:
    """Gentle Windows Mobile Hotspot controller with wait-for-connect & auto-off-on-internet."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.RLock()
        self._stop_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._waiting = False
        self._deadline = 0.0
        self._started_while_offline = False
        self._last_state = "off"
        self._raw_state = "Off"
        self._internet_level = "None"
        self._last_error = ""
        self._last_poll = 0.0
        self._thread = threading.Thread(target=self._loop, daemon=True, name="HotspotMgr")
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self._wake_ev.set()

    def _poll_once(self) -> tuple[str, str]:
        try:
            out = _run_ps(_PS_STATUS, timeout=6.0)
            parts = out.split("|")
            raw = parts[0] if parts else "Off"
            lvl = parts[1] if len(parts) > 1 else "None"
        except Exception as e:  # noqa: BLE001
            log.debug("hotspot status error: %s", e)
            return self._raw_state, self._internet_level

        with self._lock:
            self._raw_state = raw
            self._internet_level = lvl
            self._last_poll = time.time()
            if raw == "InTransition":
                self._last_state = "connecting"
            elif raw == "On":
                self._last_state = "on"
            elif raw == "Unavailable":
                self._last_state = "unavailable"
            else:
                self._last_state = "connecting" if self._waiting else "off"
        return raw, lvl

    def get_status(self, refresh: bool = True) -> dict:
        if refresh and (time.time() - self._last_poll > 2.0):
            self._poll_once()
        with self._lock:
            rem = max(0, int(self._deadline - time.time())) if self._waiting else 0
            st = "connecting" if (self._waiting and self._raw_state != "On") else self._last_state
            return {
                "state": st,
                "raw_state": self._raw_state,
                "internet_connected": self._internet_level == "InternetAccess",
                "internet_level": self._internet_level,
                "waiting": self._waiting,
                "remaining_sec": rem,
                "last_error": self._last_error,
            }

    def turn_on(self) -> dict:
        self.cfg.refresh()
        wait_min = float(self.cfg.get("ui", "hotspot_wait_minutes", default=2.5) or 2.5)
        wait_min = max(0.25, min(15.0, wait_min))
        raw, lvl = self._poll_once()
        with self._lock:
            self._last_error = ""
            self._waiting = True
            self._deadline = time.time() + wait_min * 60.0
            self._started_while_offline = (lvl != "InternetAccess")
            self._last_state = "connecting" if raw != "On" else "on"
        self._wake_ev.set()
        stats.push_event("HOTSPOT", "Mobile Hotspot", f"Requested ON (wait up to {wait_min:g} min)")
        return self.get_status(refresh=False)

    def turn_off(self) -> dict:
        with self._lock:
            self._waiting = False
            self._deadline = 0.0
            self._last_error = ""
            self._last_state = "turning_off"
        try:
            out = _run_ps(_PS_STOP, timeout=8.0)
            parts = out.split("|")
            if len(parts) >= 2:
                with self._lock:
                    self._raw_state = parts[1]
                    self._internet_level = parts[2] if len(parts) > 2 else self._internet_level
                    self._last_state = "off" if parts[1] == "Off" else ("connecting" if parts[1] == "InTransition" else "on")
            stats.push_event("HOTSPOT", "Mobile Hotspot", "Turned OFF")
        except Exception as e:  # noqa: BLE001
            with self._lock:
                self._last_error = str(e)
        return self.get_status(refresh=False)

    def cancel_wait(self) -> dict:
        with self._lock:
            self._waiting = False
            self._deadline = 0.0
            self._last_error = ""
        self._poll_once()
        stats.push_event("HOTSPOT", "Mobile Hotspot", "Wait cancelled")
        return self.get_status(refresh=False)

    def toggle(self) -> dict:
        st = self.get_status(refresh=True)
        if st["waiting"] or st["raw_state"] == "On":
            return self.turn_off()
        return self.turn_on()

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            with self._lock:
                waiting = self._waiting
                deadline = self._deadline
                raw = self._raw_state
                auto_off = bool(self.cfg.get("ui", "hotspot_auto_off_on_internet", default=True))
                started_offline = self._started_while_offline

            if not waiting and raw != "On":
                self._wake_ev.wait(timeout=15.0)
                self._wake_ev.clear()
                continue

            cur_raw, cur_lvl = self._poll_once()
            internet_now = (cur_lvl == "InternetAccess")

            # If internet newly connected (while hotspot was waiting/on), turn off hotspot cleanly
            if auto_off and internet_now and (started_offline or waiting):
                if cur_raw in ("On", "InTransition") or waiting:
                    self.turn_off()
                    stats.push_event("HOTSPOT", "Mobile Hotspot", "Internet connected — Hotspot turned OFF")
                self._wake_ev.wait(timeout=5.0)
                self._wake_ev.clear()
                continue

            if waiting:
                if cur_raw == "On":
                    with self._lock:
                        self._waiting = False
                        self._deadline = 0.0
                        self._last_state = "on"
                    stats.push_event("HOTSPOT", "Mobile Hotspot", "Hotspot is ON")
                elif time.time() >= deadline:
                    with self._lock:
                        self._waiting = False
                        self._deadline = 0.0
                        self._last_state = "off"
                        self._last_error = "Timed out waiting to connect"
                    stats.push_event("HOTSPOT", "Mobile Hotspot", "Wait timed out — forgotten")
                elif cur_raw != "InTransition":
                    # Gentle attempt to start hotspot (every ~5s, no harsh retry loops)
                    try:
                        out = _run_ps(_PS_START, timeout=8.0)
                        parts = out.split("|")
                        if len(parts) >= 2:
                            with self._lock:
                                self._raw_state = parts[1]
                                if parts[1] == "On":
                                    self._waiting = False
                                    self._deadline = 0.0
                                    self._last_state = "on"
                                    stats.push_event("HOTSPOT", "Mobile Hotspot", "Hotspot is ON")
                    except Exception as e:  # noqa: BLE001
                        log.debug("hotspot start attempt: %s", e)

            self._wake_ev.wait(timeout=5.0)
            self._wake_ev.clear()
