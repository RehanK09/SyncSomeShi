"""The tray app: one icon, no window. Left-click = start/stop, right-click = menu."""
from __future__ import annotations

import atexit
import logging
import signal
import sys
import threading
import webbrowser

import psutil
import pystray
from PIL import Image, ImageDraw

from . import ipc, stats, winutil
from .config import APP_DIR, CONFIG_FILE, DATA_DIR, ROUTES_FILE, Config, Routes, resolve_path
from .engine import Engine
from .gphotos import GPhotosBackup, fetch_albums
from .syncthing import Meter, SyncthingCtl

log = logging.getLogger("app")

_COLORS = {"running": (46, 160, 67, 255), "stopped": (110, 118, 129, 255), "game": (219, 171, 9, 255)}


def make_icon(mode: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((3, 3, 61, 61), fill=_COLORS[mode])
    w = (255, 255, 255, 255)
    if mode == "running":
        d.polygon([(25, 17), (25, 47), (49, 32)], fill=w)
    elif mode == "stopped":
        d.rectangle((20, 20, 44, 44), fill=w)
    else:
        d.rectangle((21, 18, 29, 46), fill=w)
        d.rectangle((35, 18, 43, 46), fill=w)
    return img


def _mb(n: int) -> str:
    return f"{n / 1048576:.0f} MB"


class App:
    def __init__(self):
        self.cfg = Config()
        self.routes = Routes()
        self.engine = Engine(self.cfg, self.routes, self.notify)
        self.gphotos = GPhotosBackup(self.cfg, self.routes, self.notify)
        self.st = SyncthingCtl(self.cfg)
        self.meter = Meter()
        self.icon: pystray.Icon | None = None
        self.mode = "stopped"  # stopped | running | game
        self._was_running = False
        self._auto_game = False
        self._op = threading.RLock()
        self._quit = threading.Event()
        self._manual_queued = 0
        self.pause_state = stats.load_pause_state()
        self._apply_pause_workers_only()
        winutil.apply_dark_tray_menu(bool(self.cfg.get("ui", "dark_tray_menu", default=True)))
        atexit.register(self._stop_all)

    # ------------------------------------------------------------- plumbing
    def notify(self, title: str, msg: str) -> None:
        if self.icon and self.cfg.get("notifications", default=True):
            try:
                self.icon.notify(msg, title)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _bg(fn, *a) -> None:
        threading.Thread(target=fn, args=a, daemon=True).start()

    def refresh_ui(self) -> None:
        if not self.icon:
            return
        try:
            self.icon.icon = make_icon(self.mode)
            self.icon.title = self.tooltip()
            self.icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def _apply_pause_workers_only(self) -> None:
        gp = bool(self.pause_state.get("global_paused", False))
        mods = self.pause_state.get("modules", {})
        self.engine.set_paused(gp or bool(mods.get("converter", False)))
        self.engine.set_png_paused(gp or bool(mods.get("png_cleanup", False)))
        self.gphotos.set_paused(gp or bool(mods.get("gphotos", False)))

    def _is_syncthing_paused(self) -> bool:
        return bool(self.pause_state.get("global_paused", False) or
                    self.pause_state.get("modules", {}).get("syncthing", False))

    def set_global_paused(self, paused: bool) -> dict:
        with self._op:
            self.pause_state["global_paused"] = bool(paused)
            self.pause_state = stats.save_pause_state(self.pause_state)
            self._apply_pause_workers_only()
            if self.mode == "running":
                self._bg(self._sync_syncthing_live)
            stats.push_event("PAUSE" if paused else "RESUME", "All Modules",
                             "Global pause enabled" if paused else "Resumed")
        self.refresh_ui()
        return self.pause_state

    def set_module_paused(self, mod: str, paused: bool) -> dict:
        with self._op:
            if mod in self.pause_state.get("modules", {}):
                self.pause_state["modules"][mod] = bool(paused)
                self.pause_state = stats.save_pause_state(self.pause_state)
                self._apply_pause_workers_only()
                if mod == "syncthing" and self.mode == "running":
                    self._bg(self._sync_syncthing_live)
                stats.push_event("PAUSE" if paused else "RESUME", mod,
                                 f"{mod} {'paused' if paused else 'resumed'}")
        self.refresh_ui()
        return self.pause_state

    # --------------------------------------------------------------- actions
    def _start_locked(self) -> None:
        self.cfg.refresh()
        self.pause_state = stats.load_pause_state()
        self._apply_pause_workers_only()
        errs = []
        if self.cfg.get("syncthing", "enabled") and not self._is_syncthing_paused():
            try:
                self.st.start()
            except Exception as e:  # noqa: BLE001
                errs.append(str(e))
                log.error("syncthing: %s", e)
        self.engine.start()
        if self.cfg.get("google_photos", "enabled", default=False):
            self.gphotos.start()
        if self.cfg.get("album_organizer", "enabled", default=False):
            self._bg(self._sync_organizer_process, True)
        self.mode = "running"
        if errs:
            self.notify("SyncSomeShi", "; ".join(errs))
        elif self.pause_state.get("global_paused"):
            self.notify("SyncSomeShi", "Started (PAUSED — resume when ready)")
        else:
            self.notify("SyncSomeShi", "Syncing + converting started")

    def _sync_organizer_process(self, should_run: bool) -> None:
        import subprocess
        port = int(self.cfg.get("album_organizer", "organizer_port", default=48733) or 48733)
        if should_run:
            if not ipc.send(port, '{"action":"status"}', timeout=0.35):
                py = sys.executable
                if py.lower().endswith("python.exe"):
                    pw = py[:-10] + "pythonw.exe"
                    if __import__("os").path.isfile(pw):
                        py = pw
                try:
                    subprocess.Popen(
                        [py, "-m", "app.album_organizer", "--start"],
                        cwd=str(APP_DIR),
                        creationflags=winutil.process_flags(True),
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("Could not spawn Album Organizer: %s", e)
        else:
            ipc.send(port, '{"action":"quit"}', timeout=0.5)

    def _stop_all(self) -> None:
        try:
            self._sync_organizer_process(False)
            self.gphotos.stop()
            self.engine.stop()
            self.st.stop()
        except Exception:  # noqa: BLE001
            log.exception("stop failed")

    def do_start(self) -> str:
        with self._op:
            if self.mode == "game":
                self._was_running = True  # resume as soon as game mode ends
                return "game mode is on - will resume afterwards"
            if self.mode == "running":
                return "already running"
            self._start_locked()
        self.refresh_ui()
        return "started"

    def do_stop(self) -> str:
        with self._op:
            if self.mode == "game":
                self._was_running = False
                return "game mode stays on"
            self._stop_all()
            self.mode = "stopped"
            self.notify("SyncSomeShi", "Everything stopped - nothing running")
        self.refresh_ui()
        return "stopped"

    def do_toggle(self) -> str:
        return self.do_stop() if self.mode == "running" else self.do_start()

    def do_game(self, on: bool, auto: bool = False) -> str:
        with self._op:
            if on and self.mode != "game":
                self._was_running = self.mode == "running"
                self._auto_game = auto
                self._stop_all()
                self.mode = "game"
                self.notify("Game mode", "Syncthing + converter stopped. Nothing running.")
            elif not on and self.mode == "game":
                self._auto_game = False
                if self._was_running:
                    self._start_locked()
                else:
                    self.mode = "stopped"
        self.refresh_ui()
        return self.mode

    def do_quit(self) -> None:
        with self._op:
            self._stop_all()
            self.mode = "stopped"
        self._quit.set()
        if self.icon:
            self.icon.stop()

    def toggle_cfg(self, *keys) -> None:
        new_val = not self.cfg.get(*keys)
        self.cfg.set(*keys, value=new_val)
        if keys == ("google_photos", "enabled"):
            if not new_val:
                self._bg(self.gphotos.stop)
            elif self.mode == "running":
                self._bg(self.gphotos.start)
            elif self.mode == "game":
                self.notify("Google Photos Backup", "Enabled — paused while Game mode is active.")
            else:
                self.notify("Google Photos Backup", "Enabled — click Start syncing to begin.")
        elif keys == ("album_organizer", "enabled"):
            if not new_val:
                self._bg(self._sync_organizer_process, False)
            elif self.mode == "running":
                self._bg(self._sync_organizer_process, True)
            else:
                self.notify("Album Organizer", "Enabled — starts automatically with SyncSomeShi.")
        elif self.mode == "running":
            if keys[0] == "syncthing":
                self._bg(self._sync_syncthing_live)
            elif keys == ("gshots", "sort") or keys == ("png_cleanup", "enabled"):
                if new_val:
                    self.engine.rescan()
            else:
                self.engine.reconfigure(rescan=bool(new_val))
        self.refresh_ui()

    def _sync_syncthing_live(self) -> None:
        with self._op:
            if self.mode != "running":
                return
            if self.cfg.get("syncthing", "enabled") and not self._is_syncthing_paused():
                try:
                    if not self.st.running():
                        self.st.start()
                except Exception as e:  # noqa: BLE001
                    self.notify("Syncthing", str(e))
            else:
                self.st.stop()
        self.refresh_ui()

    def _daemon_state_json(self) -> str:
        import json as _json
        sp = self.st.procs()
        st_cpu, st_rss = self.meter.sample(sp) if sp else (0.0, 0)
        cp = self.engine.proc_objects()
        cv_cpu, cv_rss = self.meter.sample(cp) if cp else (0.0, 0)
        try:
            import os as _os
            me = [psutil.Process(_os.getpid())]
            app_cpu, app_rss = self.meter.sample(me)
        except Exception:
            app_cpu, app_rss = (0.0, 0)

        conv_st = self.engine.status()
        if self._manual_queued > 0:
            conv_st = {**conv_st, "queued": int(conv_st.get("queued", 0)) + self._manual_queued}
        return _json.dumps({
            "daemon_running": True,
            "mode": self.mode,
            "pause": self.pause_state,
            "syncthing": {
                "running": bool(sp),
                "paused": self._is_syncthing_paused(),
                "cpu": round(st_cpu, 1),
                "rss": st_rss,
            },
            "converter": {**conv_st, "cpu": round(cv_cpu, 1), "rss": cv_rss},
            "gphotos": self.gphotos.status(),
            "app": {"cpu": round(app_cpu, 1), "rss": app_rss},
            "stats": stats.get_stats(),
            "feed": stats.recent_events(120),
        })

    def _handle_json_cmd(self, raw: str) -> str:
        import json as _json
        try:
            req = _json.loads(raw)
        except Exception as e:
            return _json.dumps({"ok": False, "error": str(e)})
        action = str(req.get("action") or "").lower()

        if action == "state":
            return self._daemon_state_json()
        if action == "reload":
            self.cfg.refresh()
            self.routes.refresh(force=True)
            winutil.apply_dark_tray_menu(bool(self.cfg.get("ui", "dark_tray_menu", default=True)))
            if self.mode == "running":
                self._bg(self._sync_syncthing_live)
                self.engine.reconfigure(rescan=bool(req.get("rescan", False)))
                if self.cfg.get("google_photos", "enabled", default=False):
                    if not self.gphotos.running:
                        self._bg(self.gphotos.start)
                    else:
                        self.gphotos.reconfigure(rescan=bool(req.get("rescan", False)))
                else:
                    self._bg(self.gphotos.stop)
            self.refresh_ui()
            return _json.dumps({"ok": True})
        if action == "set_cfg":
            path = req.get("keys") or []
            if isinstance(path, list) and path:
                self.cfg.set(*path, value=req.get("value"))
                if tuple(path) == ("google_photos", "enabled"):
                    if not req.get("value"):
                        self._bg(self.gphotos.stop)
                    elif self.mode == "running":
                        self._bg(self.gphotos.start)
                elif self.mode == "running":
                    if path[0] == "syncthing":
                        self._bg(self._sync_syncthing_live)
                    elif tuple(path) in (("gshots", "sort"), ("png_cleanup", "enabled")) and req.get("value"):
                        self.engine.rescan()
                    else:
                        self.engine.reconfigure(rescan=bool(req.get("value")))
                self.refresh_ui()
            return _json.dumps({"ok": True})
        if action == "rescan":
            if self.mode == "running":
                self.engine.rescan()
                if self.cfg.get("google_photos", "enabled", default=False):
                    self.gphotos.rescan()
            return _json.dumps({"ok": True})
        if action == "clean":
            exts = tuple(req.get("exts") or [".png"])
            mode = str(req.get("mode") or "delete")
            res = self.engine.clean_capture_files(exts=exts, mode=mode)
            self.refresh_ui()
            return _json.dumps({"ok": True, **res})
        if action == "pause_global":
            st = self.set_global_paused(bool(req.get("paused", False)))
            return _json.dumps({"ok": True, "pause": st})
        if action == "pause_module":
            mod = str(req.get("module") or "")
            st = self.set_module_paused(mod, bool(req.get("paused", False)))
            return _json.dumps({"ok": True, "pause": st})
        if action == "retry_failed":
            fp = req.get("file_path") or None
            cnt = self.gphotos.retry_failed(fp)
            self.refresh_ui()
            return _json.dumps({"ok": True, "retried": cnt})
        if action == "forget_done":
            keys = list(req.get("keys") or [])
            cnt = self.engine.forget_done_keys(keys)
            return _json.dumps({"ok": True, "deleted": cnt})
        if action == "push_event":
            kind = str(req.get("kind") or "INFO")
            name = str(req.get("name") or "")
            detail = str(req.get("detail") or "")
            saved = int(req.get("saved_bytes") or 0)
            if req.get("record_conversion"):
                stats.record_conversion(saved)
            stats.push_event(kind, name, detail)
            return _json.dumps({"ok": True})
        if action == "manual_queue":
            self._manual_queued = max(0, int(req.get("count") or 0))
            self.refresh_ui()
            return _json.dumps({"ok": True, "queued": self._manual_queued})
        return _json.dumps({"ok": False, "error": f"unknown action: {action}"})

    def on_command(self, cmd: str) -> str:
        s = cmd.strip()
        if s.startswith("{"):
            return self._handle_json_cmd(s)
        cmd = s.lower()
        table = {
            "start": self.do_start, "stop": self.do_stop, "toggle": self.do_toggle,
            "game-on": lambda: self.do_game(True), "game-off": lambda: self.do_game(False),
        }
        if cmd in table:
            self._bg(table[cmd])
            return "ok"
        if cmd == "quit":
            self._bg(self.do_quit)
            return "ok"
        if cmd == "ping":
            self.notify("SyncSomeShi", "Already running - look for the tray icon")
            return "ok"
        return self.mode

    # ---------------------------------------------------------- status text
    def do_clean_pngs(self) -> None:
        count = self.engine.clean_old_pngs()
        self.notify("PNG Cleanup", f"{count} old PNG(s) moved to Recycle Bin" if count else "No old PNGs found to clean")

    def _clean_captures_prompt(self, exts: tuple[str, ...], title: str, mode: str) -> None:
        """Scan C: Captures for `exts`, show quick confirmation, then delete reliably."""
        import os
        import tkinter as tk
        from tkinter import messagebox

        root = resolve_path(self.cfg.get("gshots", "root"))
        ext_set = {e.lower() for e in exts}
        matches = 0
        if os.path.isdir(root):
            for dp, dirs, fs in os.walk(winutil.lp(root)):
                if self.engine._is_excluded(dp):
                    dirs[:] = []
                    continue
                dirs[:] = [d for d in dirs if not d.startswith(".") and not self.engine._is_excluded(os.path.join(dp, d))]
                for f in fs:
                    if not f.startswith(".ss_") and os.path.splitext(f)[1].lower() in ext_set:
                        matches += 1

        if matches == 0:
            self.notify(title, f"No matching files ({', '.join(sorted(ext_set))}) found in Captures.")
            return

        perm = (mode == "delete")
        verb = "PERMANENTLY DELETE" if perm else "Move to Recycle Bin"
        msg = f"{verb} {matches} file(s) ({', '.join(sorted(ext_set))}) from:\n{root}"
        if perm:
            msg += "\n\nThis cannot be undone."
        _tmp = tk.Tk()
        _tmp.withdraw()
        _tmp.attributes("-topmost", True)
        ok = messagebox.askyesno(f"Confirm — {title}", msg,
                                 icon="warning" if perm else "question", parent=_tmp)
        _tmp.destroy()
        if not ok:
            return

        res = self.engine.clean_capture_files(exts=exts, mode=mode, max_days=None)
        action_word = "permanently deleted" if perm else "sent to Recycle Bin"
        summary = f"{res['deleted']} file(s) {action_word}"
        if res["failed"]:
            summary += f" ({res['failed']} failed — check log)"
        self.notify(title, summary)
        self.refresh_ui()

    def do_clean_pngs_now(self) -> None:
        """Option A: Clean PNGs now (C: Captures) using current png_cleanup.mode setting."""
        mode = str(self.cfg.get("png_cleanup", "mode", default="recycle")).lower()
        self._clean_captures_prompt((".png",), "Clean PNGs (C: Captures)", mode=mode)

    def do_clean_avifs_now(self) -> None:
        """Option B: Permanently delete all AVIFs in C: Captures."""
        self._clean_captures_prompt((".avif",), "Clean AVIFs (C: Captures)", mode="delete")

    def do_clean_all_media_now(self) -> None:
        """Option C: Wipe all PNGs & AVIFs in C: Captures."""
        self._clean_captures_prompt((".png", ".avif"), "Clean ALL PNGs & AVIFs (C: Captures)", mode="delete")

    def do_fetch_gphotos_albums(self) -> None:
        """Fetch album names & /album/<ID> keys into routes.json -> google_photos_albums."""
        try:
            albums = fetch_albums(self.cfg)
            self.routes.set_google_photos_albums(albums)
            self.notify("Google Photos", f"Saved {len(albums)} album ID(s) to routes.json")
        except Exception as e:  # noqa: BLE001
            log.exception("fetch Google Photos albums failed")
            self.notify("Google Photos Error", str(e))

    def _toggle_png_mode(self) -> None:
        cur = self.cfg.get("png_cleanup", "mode", default="recycle")
        self.cfg.set("png_cleanup", "mode", value="delete" if cur == "recycle" else "recycle")
        self.refresh_ui()

    def do_undo_last_batch(self) -> None:
        """Reverse the last batch of sorter moves recorded in data/undo_log.json."""
        import json as _json
        import os as _os
        from pathlib import Path as _Path
        undo_path = DATA_DIR / "undo_log.json"
        if not undo_path.is_file():
            self.notify("Undo", "No undo log found.")
            return
        try:
            batches = _json.loads(undo_path.read_text(encoding="utf-8"))
        except Exception:
            self.notify("Undo", "Could not read undo log.")
            return
        if not batches:
            self.notify("Undo", "Undo log is empty — nothing to reverse.")
            return
        last = batches[-1]
        moves = last.get("ops") or last.get("moves") or []
        if not moves:
            self.notify("Undo", "Last batch had no moves to undo.")
            return
        ok = err = 0
        for m in reversed(moves):
            src, dst = m.get("src"), m.get("dst")
            if not (src and dst):
                continue
            try:
                if _os.path.isfile(dst) and not _os.path.isfile(src):
                    _os.makedirs(_os.path.dirname(src), exist_ok=True)
                    _os.replace(dst, src)
                    ok += 1
                    log.info("UNDO  %s  ->  %s", dst, src)
            except OSError as e:
                log.error("UNDO error: %s", e)
                err += 1
        # Remove the undone batch from log
        batches.pop()
        try:
            undo_path.write_text(_json.dumps(batches, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        self.notify("Undo", f"Reversed {ok} move(s)" + (f" — {err} error(s)" if err else ""))

    def do_manage_exclusions(self) -> None:
        """Small window to add/remove excluded folders from config."""
        import tkinter as tk
        from tkinter import filedialog, messagebox
        win = tk.Tk()
        win.title("Manage Excluded Folders")
        win.geometry("560x320")
        win.attributes("-topmost", True)
        try:
            win.iconbitmap(default="")
        except Exception:
            pass

        tk.Label(win, text="Folders excluded from sorting (files inside won't be moved):",
                 font=("Segoe UI", 9)).pack(anchor="w", padx=12, pady=(10, 2))

        lb = tk.Listbox(win, font=("Consolas", 8), selectmode=tk.SINGLE, height=10)
        lb.pack(fill="both", expand=True, padx=12, pady=4)

        excluded = list(self.cfg.get("excluded_folders", default=[]) or [])
        for f in excluded:
            lb.insert("end", f)

        def add_folder():
            d = filedialog.askdirectory(title="Select folder to exclude")
            if d and d not in excluded:
                excluded.append(d)
                lb.insert("end", d)

        def remove_selected():
            sel = lb.curselection()
            if not sel:
                return
            idx = sel[0]
            excluded.pop(idx)
            lb.delete(idx)

        def save_close():
            self.cfg.set("excluded_folders", value=excluded)
            self.notify("Exclusions", f"{len(excluded)} folder(s) excluded from sorting")
            win.destroy()

        btn_row = tk.Frame(win)
        btn_row.pack(fill="x", padx=12, pady=(4, 10))
        tk.Button(btn_row, text="Add folder...", command=add_folder, width=14).pack(side="left")
        tk.Button(btn_row, text="Remove selected", command=remove_selected, width=16).pack(side="left", padx=6)
        tk.Button(btn_row, text="Cancel", command=win.destroy, width=10).pack(side="right", padx=(4, 0))
        tk.Button(btn_row, text="Save & Close", command=save_close, width=14,
                  bg="#2ea043", fg="white", font=("Segoe UI", 9, "bold")).pack(side="right")
        win.mainloop()

    def do_open_dashboard(self) -> None:
        import subprocess
        port = int(self.cfg.get("dashboard_port", default=48732))
        if self._port_open(port):
            webbrowser.open(f"http://127.0.0.1:{port}/")
            return
        bat = APP_DIR / "Open_Dashboard.bat"
        if bat.is_file():
            subprocess.Popen(["cmd.exe", "/c", str(bat)], cwd=str(APP_DIR),
                             creationflags=winutil.process_flags(low_priority=False))
        else:
            subprocess.Popen([sys.executable, "-m", "app.dashboard"], cwd=str(APP_DIR),
                             creationflags=winutil.process_flags(low_priority=False))

    @staticmethod
    def _port_open(port: int) -> bool:
        import socket as _sock
        try:
            with _sock.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            return False

    def do_migrate(self) -> None:
        import subprocess
        migrate_bat = APP_DIR / "Migrate_GShots.bat"
        if migrate_bat.is_file():
            subprocess.Popen(["cmd.exe", "/c", "start", "", str(migrate_bat)])

    def do_reorganize(self) -> None:
        import subprocess
        reorganize_bat = APP_DIR / "Apply_Routes_Rules.bat"
        if reorganize_bat.is_file():
            subprocess.Popen(["cmd.exe", "/c", "start", "", str(reorganize_bat)])

    def do_rename_tool(self) -> None:
        import subprocess
        rename_bat = APP_DIR / "Rename_Files.bat"
        if rename_bat.is_file():
            subprocess.Popen(["cmd.exe", "/c", "start", "", str(rename_bat)])

    def do_quit_keep_syncthing(self) -> None:
        """Stop the engine/converter/watchers/gphotos but leave Syncthing running, then exit."""
        with self._op:
            try:
                self.gphotos.stop()
                self.engine.stop()
                # deliberately skip self.st.stop()
            except Exception:  # noqa: BLE001
                log.exception("stop-engine failed")
            self.mode = "stopped"
        self.notify("SyncSomeShi", "App exited — Syncthing is still running")
        self._quit.set()
        if self.icon:
            self.icon.stop()

    def status_line(self) -> str:
        if self.mode == "game":
            return "⏸ Game mode - everything paused"
        if self.mode == "stopped":
            return "○ Stopped - nothing running"
        if self.pause_state.get("global_paused"):
            return "⏸ PAUSED - workers sleeping"
        if not self.cfg.get("converter", "enabled", default=True):
            return "● Running - Syncthing active · Converter off"
        s = self.engine.status()
        if s.get("paused"):
            work = f"PAUSED ({s['queued']} queued)" if s["queued"] else "PAUSED"
        else:
            work = f"converting ({s['queued']} queued)" if s["queued"] else "idle"
        return f"● Running - converter {work}"

    def resource_lines(self) -> tuple[str, str]:
        sp = self.st.procs()
        if self._is_syncthing_paused() and self.mode == "running":
            syn = "Syncthing: PAUSED"
        elif sp:
            cpu, rss = self.meter.sample(sp)
            syn = f"Syncthing: {_mb(rss)} · {cpu:.1f}% CPU"
        else:
            syn = "Syncthing: off"
        if not self.cfg.get("converter", "enabled", default=True):
            conv = "Converter: disabled"
        elif self.engine._paused:
            conv = f"Converter: PAUSED ({self.engine.status()['queued']} queued)"
        else:
            cp = self.engine.proc_objects()
            if cp:
                cpu, rss = self.meter.sample(cp)
                conv = f"Converter: {_mb(rss)} · {cpu:.0f}% CPU"
            else:
                conv = f"Converter: idle · {self.engine.converted_session} done this session"
        return syn, conv

    def gphotos_line(self) -> str:
        if self.mode != "running" or not self.cfg.get("google_photos", "enabled", default=False):
            return "GPhotos: off"
        gs = self.gphotos.status()
        if gs.get("paused"):
            return f"GPhotos: PAUSED ({gs['queued']}q · {gs['uploaded']} done)"
        if not gs["running"]:
            return f"GPhotos: error ({gs['error']})" if gs["error"] else "GPhotos: off"
        if gs["queued"]:
            return f"GPhotos: uploading ({gs['queued']} queued · {gs['uploaded']} done)"
        return f"GPhotos: idle · {gs['uploaded']} uploaded"

    def tooltip(self) -> str:
        st_info = stats.get_stats()
        gp_part = f"GPics: pics:{st_info['gpics_count']} / {st_info['gpics_total_str']}"
        gp_paused = bool(self.pause_state.get("global_paused"))
        head = {
            "running": "SyncSomeShi - PAUSED" if gp_paused else "SyncSomeShi - running",
            "stopped": "SyncSomeShi - stopped (PAUSED)" if gp_paused else "SyncSomeShi - stopped",
            "game": "SyncSomeShi - game mode",
        }[self.mode]
        if self.mode != "running":
            return f"{head}\n{gp_part}"[:127]

        syn, _ = self.resource_lines()
        if self.engine._paused:
            conv_short = "PAUSED"
        elif not self.cfg.get("converter", "enabled", default=True):
            conv_short = "off"
        else:
            es = self.engine.status()
            conv_short = f"{es['queued']}q · {es['converted']}" if es["queued"] else f"idle · {es['converted']}"
        line3 = f"Conv: {conv_short} | {gp_part}"
        text = f"{head}\n{syn}\n{line3}"
        if len(text) > 127:
            syn_short = syn.replace("Syncthing:", "Sync:")
            text = f"{head}\n{syn_short}\n{line3}"
        return text[:127]

    # ----------------------------------------------------------------- menu
    def build_menu(self) -> pystray.Menu:
        M, I = pystray.Menu, pystray.MenuItem
        cfg = self.cfg

        def chk(*keys):
            return lambda item: bool(cfg.get(*keys))

        def opener(path):
            return lambda icon, item: winutil.open_path(path)

        return M(
            I(lambda item: self.status_line(), None, enabled=False),
            I(lambda item: self.resource_lines()[0], None, enabled=False),
            I(lambda item: self.resource_lines()[1], None, enabled=False),
            I(lambda item: self.gphotos_line(), None, enabled=False),
            M.SEPARATOR,
            I("Open Dashboard", lambda icon, item: self._bg(self.do_open_dashboard)),
            I(lambda item: "Resume all modules" if self.pause_state.get("global_paused") else "Pause all modules",
              lambda icon, item: self._bg(self.set_global_paused, not self.pause_state.get("global_paused")),
              checked=lambda item: bool(self.pause_state.get("global_paused"))),
            I(lambda item: "Stop everything" if self.mode == "running" else "Start syncing + converting",
              lambda icon, item: self._bg(self.do_toggle), default=True,
              enabled=lambda item: self.mode != "game"),
            I("Game mode (stop everything, do nothing)",
              lambda icon, item: self._bg(self.do_game, self.mode != "game"),
              checked=lambda item: self.mode == "game"),
            M.SEPARATOR,
            I("Modules", M(
                I("Syncthing (file sync)", lambda icon, item: self.toggle_cfg("syncthing", "enabled"), checked=chk("syncthing", "enabled")),
                I("   Keep Syncthing Alive", lambda icon, item: self.toggle_cfg("syncthing", "keep_alive"),
                  checked=chk("syncthing", "keep_alive"), enabled=chk("syncthing", "enabled")),
                I("Converter (JXR -> AVIF)", lambda icon, item: self.toggle_cfg("converter", "enabled"), checked=chk("converter", "enabled")),
                I("Ghost Mode (CPU protection)", lambda icon, item: self.toggle_cfg("ghost_mode", "enabled"), checked=chk("ghost_mode", "enabled")),
                I("GShots (Captures) conversion", lambda icon, item: self.toggle_cfg("gshots", "enabled"), checked=chk("gshots", "enabled")),
                I("   sort GShots into game folders", lambda icon, item: self.toggle_cfg("gshots", "sort"),
                  checked=chk("gshots", "sort"), enabled=chk("gshots", "enabled")),
                I("NVIDIA folder conversion", lambda icon, item: self.toggle_cfg("nvidia", "enabled"), checked=chk("nvidia", "enabled")),
                I(lambda item: ("PNG Auto-Cleanup (Permanent Delete)"
                                if cfg.get("png_cleanup", "mode", default="recycle") == "delete"
                                else "PNG Auto-Cleanup (to Recycle Bin)"),
                  lambda icon, item: self.toggle_cfg("png_cleanup", "enabled"), checked=chk("png_cleanup", "enabled")),
                I("   Permanently Delete PNGs", lambda icon, item: self._toggle_png_mode(),
                  checked=lambda item: cfg.get("png_cleanup", "mode", default="recycle") == "delete",
                  enabled=chk("png_cleanup", "enabled")),
                I("Google Photos Backup", lambda icon, item: self.toggle_cfg("google_photos", "enabled"),
                  checked=chk("google_photos", "enabled")),
                I("Album Organizer (Phone Uploads)", lambda icon, item: self.toggle_cfg("album_organizer", "enabled"),
                  checked=chk("album_organizer", "enabled")),
            )),
            I("Tools", M(
                I("Scan existing files now", lambda icon, item: (
                    self.engine.rescan(),
                    self.gphotos.rescan() if self.cfg.get("google_photos", "enabled", default=False) else None,
                ), enabled=lambda item: self.mode == "running"),
                I("Clean / Free Space (C: Captures)", M(
                    I("Clean PNGs now (C: Captures)", lambda icon, item: self._bg(self.do_clean_pngs_now)),
                    I("Clean AVIFs now (C: Captures)", lambda icon, item: self._bg(self.do_clean_avifs_now)),
                    I("Clean ALL PNGs & AVIFs now (C: Captures)", lambda icon, item: self._bg(self.do_clean_all_media_now)),
                )),
                I("Fetch Google Photos Album IDs -> routes.json", lambda icon, item: self._bg(self.do_fetch_gphotos_albums)),
                I("Undo last batch of moves", lambda icon, item: self._bg(self.do_undo_last_batch)),
                I("Apply latest routes.json rules...", lambda icon, item: self._bg(self.do_reorganize)),
                I("Rename files for sorter...", lambda icon, item: self._bg(self.do_rename_tool)),
                I("Manage excluded folders...", lambda icon, item: self._bg(self.do_manage_exclusions)),
                I("Migrate GShots to D: drive...", lambda icon, item: self._bg(self.do_migrate)),
            )),
            I("Open", M(
                I("Syncthing web UI", lambda icon, item: webbrowser.open(self.st.ui_url())),
                I("GShots folder", lambda icon, item: winutil.open_path(resolve_path(cfg.get("gshots", "root")))),
                I("NVIDIA folder", lambda icon, item: winutil.open_path(resolve_path(cfg.get("nvidia", "root")))),
                M.SEPARATOR,
                I("routes.json (folder map & rules)", opener(ROUTES_FILE)),
                I("config.json (settings)", opener(CONFIG_FILE)),
                I("Log file", opener(DATA_DIR / "syncsomeshi.log")),
                I("App folder", opener(APP_DIR)),
            )),
            M.SEPARATOR,
            I("Quit (stops everything)", lambda icon, item: self._bg(self.do_quit)),
            I("Quit — keep Syncthing running", lambda icon, item: self._bg(self.do_quit_keep_syncthing)),
        )

    # ------------------------------------------------------------------ run
    def _background(self) -> None:
        """Tooltip refresh, Syncthing keep-alive watchdog, and optional game auto-detect."""
        tick = 0
        while not self._quit.wait(5):
            tick += 1
            if self.mode == "running":
                # Keep Syncthing Alive watchdog (strictly disabled when paused, Game Mode, or Stopped)
                if (self.cfg.get("syncthing", "enabled") and self.cfg.get("syncthing", "keep_alive", default=False)
                        and not self._is_syncthing_paused()):
                    with self._op:
                        if (self.mode == "running" and self.cfg.get("syncthing", "enabled")
                                and self.cfg.get("syncthing", "keep_alive") and not self._is_syncthing_paused()):
                            try:
                                if not self.st.running():
                                    res = self.st.ensure_alive()
                                    if res == "started":
                                        stats.push_event("SYNCTHING", "syncthing.exe", "Keep-Alive restarted Syncthing")
                            except Exception as e:  # noqa: BLE001
                                log.error("keep-alive restart failed: %s", e)
                self.refresh_ui()
            names = [n.lower() for n in (self.cfg.get("pause_when_running") or [])]
            if names and tick % 4 == 0:
                running = False
                for p in psutil.process_iter(["name"]):
                    try:
                        if (p.info["name"] or "").lower() in names:
                            running = True
                            break
                    except psutil.Error:
                        continue
                if running and self.mode == "running":
                    self.do_game(True, auto=True)
                elif not running and self.mode == "game" and self._auto_game:
                    self.do_game(False)

    def run(self, ipc_sock, initial: str | None) -> None:
        ipc.serve(ipc_sock, self.on_command)

        def _sig_stop(_signum, _frame):
            self._bg(self.do_quit)

        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is not None:
                try:
                    signal.signal(sig, _sig_stop)
                except Exception:
                    pass

        self.icon = pystray.Icon("SyncSomeShi", make_icon("stopped"), "SyncSomeShi - stopped", self.build_menu())

        def setup(icon):
            icon.visible = True
            threading.Thread(target=self._background, daemon=True).start()
            if initial:
                self.on_command(initial)
            elif self.cfg.get("start_on_launch"):
                self.on_command("start")

        self.icon.run(setup=setup)
