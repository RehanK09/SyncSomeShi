"""The tray app: one icon, no window. Left-click = start/stop, right-click = menu."""
from __future__ import annotations

import atexit
import logging
import sys
import threading
import webbrowser

import psutil
import pystray
from PIL import Image, ImageDraw

from . import ipc, winutil
from .config import APP_DIR, CONFIG_FILE, DATA_DIR, ROUTES_FILE, Config, Routes, resolve_path
from .engine import Engine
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
        self.st = SyncthingCtl(self.cfg)
        self.meter = Meter()
        self.icon: pystray.Icon | None = None
        self.mode = "stopped"  # stopped | running | game
        self._was_running = False
        self._auto_game = False
        self._op = threading.RLock()
        self._quit = threading.Event()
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

    # --------------------------------------------------------------- actions
    def _start_locked(self) -> None:
        self.cfg.refresh()
        errs = []
        if self.cfg.get("syncthing", "enabled"):
            try:
                self.st.start()
            except Exception as e:  # noqa: BLE001
                errs.append(str(e))
                log.error("syncthing: %s", e)
        self.engine.start()
        self.mode = "running"
        if errs:
            self.notify("SyncSomeShi", "; ".join(errs))
        else:
            self.notify("SyncSomeShi", "Syncing + converting started")

    def _stop_all(self) -> None:
        try:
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
        self.cfg.set(*keys, value=not self.cfg.get(*keys))
        if self.mode == "running":
            if keys[0] == "syncthing":
                self._bg(self._sync_syncthing_live)
            elif keys == ("gshots", "sort"):
                if self.cfg.get(*keys):
                    self.engine.rescan()
            else:
                self.engine.reconfigure(rescan=bool(self.cfg.get(*keys)))
        self.refresh_ui()

    def _sync_syncthing_live(self) -> None:
        with self._op:
            if self.cfg.get("syncthing", "enabled"):
                try:
                    self.st.start()
                except Exception as e:  # noqa: BLE001
                    self.notify("Syncthing", str(e))
            else:
                self.st.stop()
        self.refresh_ui()

    def on_command(self, cmd: str) -> str:
        cmd = cmd.strip().lower()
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

    def do_clean_pngs_now(self) -> None:
        """Immediately clean PNGs using current png_cleanup.mode setting — no big window."""
        import os
        import tkinter as tk
        from tkinter import messagebox
        root = resolve_path(self.cfg.get("gshots", "root"))
        perm = self.cfg.get("png_cleanup", "mode", default="recycle") == "delete"
        png_count = sum(1 for dp, _, fs in os.walk(root) for f in fs if f.lower().endswith(".png"))
        if png_count == 0:
            self.notify("PNG Cleanup", "No PNGs found in Captures folder.")
            return
        mode = "delete" if perm else "recycle"
        verb = "PERMANENTLY DELETE" if perm else "Move to Recycle Bin"
        msg = f"{verb} {png_count} PNG(s)?"
        if perm:
            msg += "\n\nThis cannot be undone."
        # small confirm dialog (no main window, just messagebox)
        _tmp = tk.Tk(); _tmp.withdraw(); _tmp.attributes("-topmost", True)
        ok = messagebox.askyesno("Confirm PNG Cleanup", msg,
                                  icon="warning" if perm else "question", parent=_tmp)
        _tmp.destroy()
        if not ok:
            return
        count = self.engine.clean_all_pngs(mode=mode, max_days=None)
        self.notify("PNG Cleanup", f"{count} PNG(s) {'permanently deleted' if perm else 'sent to Recycle Bin'}")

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
        moves = last.get("moves", [])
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
        """Stop the engine/converter/watchers but leave Syncthing running, then exit."""
        with self._op:
            try:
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
        if not self.cfg.get("converter", "enabled", default=True):
            return "● Running - Syncthing active · Converter paused"
        s = self.engine.status()
        work = f"converting ({s['queued']} queued)" if s["queued"] else "idle"
        return f"● Running - converter {work}"

    def resource_lines(self) -> tuple[str, str]:
        sp = self.st.procs()
        if sp:
            cpu, rss = self.meter.sample(sp)
            syn = f"Syncthing: {_mb(rss)} · {cpu:.1f}% CPU"
        else:
            syn = "Syncthing: off"
        if not self.cfg.get("converter", "enabled", default=True):
            conv = "Converter: paused (Syncthing only)"
        else:
            cp = self.engine.proc_objects()
            if cp:
                cpu, rss = self.meter.sample(cp)
                conv = f"Converter: {_mb(rss)} · {cpu:.0f}% CPU"
            else:
                conv = f"Converter: idle · {self.engine.converted_session} done this session"
        return syn, conv

    def tooltip(self) -> str:
        syn, conv = self.resource_lines() if self.mode == "running" else ("", "")
        head = {"running": "SyncSomeShi - running", "stopped": "SyncSomeShi - stopped",
                "game": "SyncSomeShi - game mode"}[self.mode]
        return (head + ("\n" + syn + "\n" + conv if syn else ""))[:127]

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
            M.SEPARATOR,
            I(lambda item: "Stop everything" if self.mode == "running" else "Start syncing + converting",
              lambda icon, item: self._bg(self.do_toggle), default=True,
              enabled=lambda item: self.mode != "game"),
            I("Game mode (stop everything, do nothing)",
              lambda icon, item: self._bg(self.do_game, self.mode != "game"),
              checked=lambda item: self.mode == "game"),
            M.SEPARATOR,
            I("Modules", M(
                I("Syncthing (file sync)", lambda icon, item: self.toggle_cfg("syncthing", "enabled"), checked=chk("syncthing", "enabled")),
                I("Converter (JXR -> AVIF)", lambda icon, item: self.toggle_cfg("converter", "enabled"), checked=chk("converter", "enabled")),
                I("Ghost Mode (CPU protection)", lambda icon, item: self.toggle_cfg("ghost_mode", "enabled"), checked=chk("ghost_mode", "enabled")),
                I("GShots (Captures) conversion", lambda icon, item: self.toggle_cfg("gshots", "enabled"), checked=chk("gshots", "enabled")),
                I("   sort GShots into game folders", lambda icon, item: self.toggle_cfg("gshots", "sort"),
                  checked=chk("gshots", "sort"), enabled=chk("gshots", "enabled")),
                I("NVIDIA folder conversion", lambda icon, item: self.toggle_cfg("nvidia", "enabled"), checked=chk("nvidia", "enabled")),
                I("PNG Auto-Cleanup (to Recycle Bin)", lambda icon, item: self.toggle_cfg("png_cleanup", "enabled"), checked=chk("png_cleanup", "enabled")),
                I("   ☑ Permanently Delete PNGs", lambda icon, item: self._toggle_png_mode(),
                  checked=lambda item: cfg.get("png_cleanup", "mode", default="recycle") == "delete",
                  enabled=chk("png_cleanup", "enabled")),
            )),
            I("Tools", M(
                I("Scan existing files now", lambda icon, item: self.engine.rescan(), enabled=lambda item: self.mode == "running"),
                I("Clean PNGs now (C: Captures)", lambda icon, item: self._bg(self.do_clean_pngs_now)),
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
        """Tooltip refresh + optional game auto-detect. Wakes rarely."""
        tick = 0
        while not self._quit.wait(5):
            tick += 1
            if self.mode == "running":
                self.refresh_ui()
            names = [n.lower() for n in (self.cfg.get("pause_when_running") or [])]
            if names and tick % 4 == 0:
                running = any((p.info["name"] or "").lower() in names for p in psutil.process_iter(["name"]))
                if running and self.mode == "running":
                    self.do_game(True, auto=True)
                elif not running and self.mode == "game" and self._auto_game:
                    self.do_game(False)

    def run(self, ipc_sock, initial: str | None) -> None:
        ipc.serve(ipc_sock, self.on_command)
        self.icon = pystray.Icon("SyncSomeShi", make_icon("stopped"), "SyncSomeShi - stopped", self.build_menu())

        def setup(icon):
            icon.visible = True
            threading.Thread(target=self._background, daemon=True).start()
            if initial:
                self.on_command(initial)
            elif self.cfg.get("start_on_launch"):
                self.on_command("start")

        self.icon.run(setup=setup)
