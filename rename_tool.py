"""Rename unidentified screenshot files so the sorter can recognise them.

The Game Bar / Nvidia naming pattern the sorter expects:
    <App Name> MM_DD_YYYY H_MM_SS AM/PM.<ext>

If you have screenshots named generically (e.g. Screenshot_001.jxr) inside a
Minecraft folder, run this tool, pick the game name from your routes.json,
preview the renames, confirm, and done — the sorter will treat them exactly the
same as if the Game Bar had captured them with that name.

Usage:
    python rename_tool.py               <- GUI (default)
    python rename_tool.py --cli         <- interactive console
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

try:
    from app.config import CONFIG_FILE, ROUTES_FILE
    from app import names as _names
except ImportError:
    CONFIG_FILE = APP_DIR / "config.json"
    ROUTES_FILE = APP_DIR / "routes.json"
    _names = None

LOG_DIR = APP_DIR / "data"
LOG_FILE = LOG_DIR / "rename_tool.log"
SUPPORTED_EXTS = {".jxr", ".png", ".avif"}

# Game Bar timestamp format embedded in renamed files so the sorter can parse them
_TS_FMT = "%#m_%#d_%Y %#I_%M_%S %p" if os.name == "nt" else "%-m_%-d_%Y %-I_%M_%S %p"


def setup_log() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("rename_tool")
    if not logger.handlers:
        h = logging.FileHandler(LOG_FILE, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
    return logger


log = setup_log()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def load_routes_games() -> list[str]:
    """Return all game/app names from routes.json gshots section + patterns."""
    games: list[str] = []
    if not ROUTES_FILE.is_file():
        return games
    try:
        raw = json.loads(ROUTES_FILE.read_text(encoding="utf-8"))
        games += list(raw.get("gshots", {}).keys())
        for p in raw.get("patterns", []):
            folder = p.get("folder") or p.get("contains")
            if folder and folder not in games:
                games.append(folder)
    except Exception:
        pass
    return sorted(games, key=str.lower)


def _file_ts(path: str) -> datetime.datetime:
    """Best guess at a creation time for a file."""
    try:
        st = os.stat(path)
        birth = getattr(st, "st_birthtime", None) or st.st_ctime
        return datetime.datetime.fromtimestamp(birth)
    except OSError:
        return datetime.datetime.now()


def already_named(stem: str) -> bool:
    """True if the stem already matches the Game Bar <Name> <timestamp> pattern."""
    if _names:
        return _names.parse_prefix(stem) is not None
    return bool(re.search(
        r"\s+\d{1,2}[_.]\d{1,2}[_.]\d{4}\s+\d{1,2}[_.]\d{2}[_.]\d{2}(\s*[AaPp][Mm])?\s*$",
        stem,
    ))


def build_new_name(game: str, old_stem: str, dt: datetime.datetime, ext: str) -> str:
    """Construct the renamed stem: '<game> M_D_YYYY H_MM_SS AM'."""
    ts = dt.strftime(_TS_FMT)
    return f"{game} {ts}{ext}"


def plan_renames(folder: str, game: str, recursive: bool = False) -> list[dict]:
    """Return list of planned rename records (dry-run safe)."""
    folder = os.path.abspath(folder)
    results = []

    walker = os.walk(folder) if recursive else [(folder, [], os.listdir(folder))]
    for dirpath, _, filenames in walker:
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in SUPPORTED_EXTS:
                continue
            src = os.path.join(dirpath, fname)
            stem = os.path.splitext(fname)[0]

            # skip files that already carry a recognisable game name + timestamp
            if already_named(stem):
                results.append({
                    "src": src, "dst": src, "action": "skip",
                    "reason": "already has Game Bar timestamp in name",
                })
                continue

            dt = _file_ts(src)
            new_name = build_new_name(game, stem, dt, ext)
            dst = os.path.join(dirpath, new_name)

            collision = os.path.exists(dst) and not os.path.samefile(src, dst)
            results.append({
                "src": src,
                "dst": dst,
                "action": "rename" if not collision else "conflict",
                "reason": "collision — target already exists" if collision else "",
                "dt": dt,
            })
    return results


def apply_renames(plan: list[dict]) -> dict:
    stats = {"renamed": 0, "skipped": 0, "errors": 0}
    for item in plan:
        if item["action"] != "rename":
            stats["skipped"] += 1
            continue
        src, dst = item["src"], item["dst"]
        try:
            # Preserve timestamps
            st = os.stat(src)
            os.rename(src, dst)
            # Restore mtime/atime (os.rename on NTFS preserves them already, belt+braces)
            os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
            log.info("RENAMED  %s  ->  %s", os.path.basename(src), os.path.basename(dst))
            stats["renamed"] += 1
        except OSError as e:
            log.error("ERROR renaming %s: %s", src, e)
            stats["errors"] += 1
    return stats


# ---------------------------------------------------------------------------
# CLI interactive mode
# ---------------------------------------------------------------------------

def _split_paths(raw: str) -> list[str]:
    """Split a string that may contain multiple Windows paths glued together
    (e.g. from dragging multiple folders into CMD).
    Splits on boundaries like 'C:\\' or 'D:\\' appearing mid-string."""
    raw = raw.strip().strip('"')
    # Split on drive-letter boundaries appearing after non-whitespace
    parts = re.split(r'(?<=[^\s:])(?=[A-Za-z]:\\)', raw)
    out = []
    for p in parts:
        p = p.strip().strip('"')
        if p:
            out.append(p)
    return out if out else [raw]


def _pick_game_interactive(games: list[str], folder_name: str) -> str | None:
    """Show game picker; return chosen game name or None if user wants to exit."""
    # Auto-detect from folder name
    games_lower = {g.lower(): g for g in games}
    auto = games_lower.get(folder_name.lower())
    if auto:
        print(f"\n  [AUTO-DETECTED from folder name] → '{auto}'")
        ans = input("  Use this? (Y/N, default Y, 0=exit): ").strip()
        if ans == "0":
            return None
        if ans.upper() != "N":
            return auto

    if games:
        print(f"\nKnown games/apps from routes.json ({len(games)} entries):")
        for i, g in enumerate(games, 1):
            print(f"  [{i:2d}] {g}")
        print("  [  0] Exit / cancel")
    sel = input("\nEnter number to pick, or type a game name (0=exit): ").strip()
    if sel == "0" or sel == "":
        return None
    if sel.isdigit():
        idx = int(sel) - 1
        if 0 <= idx < len(games):
            return games[idx]
        print("[ERROR] Invalid number.")
        return None
    return sel


def run_cli():
    games = load_routes_games()
    print("=" * 64)
    print("    SyncSomeShi — Rename Files for Sorter Recognition")
    print("=" * 64)
    print("Renames screenshot files so the sorter can identify them.")
    print("Type 0 at any prompt to exit/cancel.\n")

    while True:
        # ── pick folder(s) ──────────────────────────────────────────
        raw = input("Enter folder path(s) — drag & drop one or more (0=exit): ").strip()
        if raw == "0" or not raw:
            print("Goodbye.")
            break
        folders = _split_paths(raw)
        valid_folders = []
        for f in folders:
            f = f.strip('"').strip()
            if os.path.isdir(f):
                valid_folders.append(os.path.abspath(f))
            else:
                print(f"  [SKIP] Not a valid folder: {f!r}")
        if not valid_folders:
            print("[ERROR] No valid folders found. Try again.\n")
            continue

        for folder in valid_folders:
            folder_name = os.path.basename(folder.rstrip("/\\"))
            print(f"\n{'─'*64}")
            print(f"  Folder: {folder}")

            # ── pick game ───────────────────────────────────────────
            game = _pick_game_interactive(games, folder_name)
            if game is None:
                print("[SKIP] No game selected for this folder.")
                continue
            if not game.strip():
                print("[SKIP] Empty game name — skipping.")
                continue

            recursive_ans = input("\nInclude subfolders? (Y/N, default N, 0=cancel): ").strip()
            if recursive_ans == "0":
                print("[SKIP] Cancelled for this folder.")
                continue
            recursive = recursive_ans.upper() == "Y"

            # ── plan + preview ──────────────────────────────────────
            print(f"\nScanning '{folder}' for '{game}'...")
            plan = plan_renames(folder, game, recursive=recursive)
            renames_list = [p for p in plan if p["action"] == "rename"]
            skips = [p for p in plan if p["action"] == "skip"]
            conflicts = [p for p in plan if p["action"] == "conflict"]

            print(f"\n{'='*64}")
            print(f"PREVIEW  ({len(renames_list)} to rename, {len(skips)} already OK, {len(conflicts)} conflict(s))")
            print(f"{'='*64}")
            for item in renames_list[:20]:
                print(f"  {os.path.basename(item['src'])}")
                print(f"      -> {os.path.basename(item['dst'])}")
            if len(renames_list) > 20:
                print(f"  ... and {len(renames_list) - 20} more")
            if conflicts:
                print("\n[CONFLICTS — will be skipped]:")
                for c in conflicts:
                    print(f"  {os.path.basename(c['src'])} (target already exists)")

            if not renames_list:
                print("\n[OK] Nothing to rename.")
                # still offer "apply another rule?" below
            else:
                confirm = input(f"\n>>> Confirm rename of {len(renames_list)} file(s)? (Y/N/0=cancel): ").strip().upper()
                if confirm == "0" or confirm == "N":
                    print("[CANCELLED] No files renamed.")
                else:
                    stats = apply_renames(plan)
                    print(f"\n[DONE] Renamed: {stats['renamed']}  Skipped: {stats['skipped']}  Errors: {stats['errors']}")
                    print(f"Log: {LOG_FILE}")

            # ── apply another rule to same folder? ──────────────────
            again_rule = input("\nApply a DIFFERENT game name to same folder? (Y/N/0=exit): ").strip().upper()
            if again_rule == "Y":
                while True:
                    game2 = _pick_game_interactive(games, folder_name)
                    if game2 is None:
                        break
                    r2_ans = input("Include subfolders? (Y/N, default N): ").strip()
                    r2 = r2_ans.upper() == "Y"
                    plan2 = plan_renames(folder, game2, recursive=r2)
                    rn2 = [p for p in plan2 if p["action"] == "rename"]
                    sk2 = [p for p in plan2 if p["action"] == "skip"]
                    cf2 = [p for p in plan2 if p["action"] == "conflict"]
                    print(f"\nPREVIEW  ({len(rn2)} to rename, {len(sk2)} already OK, {len(cf2)} conflict(s))")
                    for item in rn2[:15]:
                        print(f"  {os.path.basename(item['src'])} -> {os.path.basename(item['dst'])}")
                    if not rn2:
                        print("[OK] Nothing to rename with this name.")
                    else:
                        c2 = input(f"Confirm rename of {len(rn2)} file(s)? (Y/N): ").strip().upper()
                        if c2 == "Y":
                            s2 = apply_renames(plan2)
                            print(f"[DONE] Renamed: {s2['renamed']}  Errors: {s2['errors']}")
                    cont = input("Apply yet another rule to this folder? (Y/N): ").strip().upper()
                    if cont != "Y":
                        break

        # ── loop back ───────────────────────────────────────────────
        again = input("\n\nRename files in ANOTHER folder? (Y/N/0=exit): ").strip().upper()
        if again != "Y" and again != "":
            print("\nGoodbye. Press any key to close.")
            break
        print()


# ---------------------------------------------------------------------------
# GUI mode
# ---------------------------------------------------------------------------

def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    games = load_routes_games()

    root = tk.Tk()
    root.title("SyncSomeShi — Rename Files for Sorter")
    root.geometry("680x560")
    root.minsize(600, 480)

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass

    main = ttk.Frame(root, padding=14)
    main.pack(fill="both", expand=True)

    # -- Folder --
    ttk.Label(main, text="Folder containing screenshots to rename:", font=("Segoe UI", 9, "bold")).pack(anchor="w")
    folder_var = tk.StringVar()
    f_row = ttk.Frame(main)
    f_row.pack(fill="x", pady=(3, 10))
    ttk.Entry(f_row, textvariable=folder_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
    ttk.Button(f_row, text="Browse...",
               command=lambda: folder_var.set(filedialog.askdirectory() or folder_var.get())).pack(side="right")

    # -- Game name --
    ttk.Label(main, text="Game / App name to embed:", font=("Segoe UI", 9, "bold")).pack(anchor="w")
    game_var = tk.StringVar()
    g_row = ttk.Frame(main)
    g_row.pack(fill="x", pady=(3, 10))
    game_entry = ttk.Entry(g_row, textvariable=game_var)
    game_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    if games:
        combo_var = tk.StringVar(value="— pick from routes.json —")
        combo = ttk.Combobox(g_row, textvariable=combo_var, values=games, state="readonly", width=30)
        combo.pack(side="right")
        combo.bind("<<ComboboxSelected>>", lambda e: game_var.set(combo_var.get()))

    # -- Options --
    opt = ttk.Frame(main)
    opt.pack(fill="x", pady=(0, 10))
    recursive_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(opt, text="Include subfolders (recursive)", variable=recursive_var).pack(anchor="w")

    # -- Log / preview area --
    ttk.Label(main, text="Preview / Log:").pack(anchor="w")
    log_txt = tk.Text(main, height=12, font=("Consolas", 8), wrap="none")
    sb = ttk.Scrollbar(main, command=log_txt.yview)
    log_txt.configure(yscrollcommand=sb.set)
    log_txt.pack(side="left", fill="both", expand=True, pady=(2, 10))
    sb.pack(side="right", fill="y", pady=(2, 10))

    _plan: list[dict] = []

    def log_msg(msg: str, tag: str = ""):
        log_txt.insert("end", msg + "\n", tag)
        log_txt.see("end")
        root.update_idletasks()

    log_txt.tag_config("ok", foreground="green")
    log_txt.tag_config("skip", foreground="#888")
    log_txt.tag_config("conflict", foreground="#c00")
    log_txt.tag_config("head", font=("Consolas", 8, "bold"))

    def do_preview():
        nonlocal _plan
        folder = folder_var.get().strip()
        game = game_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showwarning("No folder", "Please select a valid folder first.")
            return
        if not game:
            messagebox.showwarning("No game", "Please enter or pick a game/app name.")
            return
        log_txt.delete("1.0", "end")
        log_msg(f"Scanning: {folder}", "head")
        log_msg(f"Game name: {game}", "head")
        _plan = plan_renames(folder, game, recursive=recursive_var.get())
        renames = [p for p in _plan if p["action"] == "rename"]
        skips   = [p for p in _plan if p["action"] == "skip"]
        confs   = [p for p in _plan if p["action"] == "conflict"]
        log_msg(f"\n{len(renames)} to rename, {len(skips)} already OK, {len(confs)} conflict(s)\n", "head")
        for item in renames:
            log_msg(f"  {os.path.basename(item['src'])}", "")
            log_msg(f"    -> {os.path.basename(item['dst'])}", "ok")
        for item in confs:
            log_msg(f"  CONFLICT: {os.path.basename(item['src'])} (target exists)", "conflict")
        for item in skips:
            log_msg(f"  SKIP: {os.path.basename(item['src'])}", "skip")
        apply_btn.config(state="normal" if renames else "disabled")

    def do_apply():
        renames = [p for p in _plan if p["action"] == "rename"]
        if not renames:
            messagebox.showinfo("Nothing to do", "No files to rename.")
            return
        if not messagebox.askyesno("Confirm", f"Rename {len(renames)} file(s)?"):
            return
        stats = apply_renames(_plan)
        log_msg(f"\n[DONE] Renamed: {stats['renamed']}  Skipped: {stats['skipped']}  Errors: {stats['errors']}", "head")
        messagebox.showinfo("Done", f"Renamed {stats['renamed']} file(s).\nLog saved to:\n{LOG_FILE}")
        apply_btn.config(state="disabled")

    btn_row = ttk.Frame(main)
    btn_row.pack(fill="x")
    apply_btn = ttk.Button(btn_row, text="Apply Renames", command=do_apply, state="disabled")
    apply_btn.pack(side="right", padx=(4, 0))
    ttk.Button(btn_row, text="Preview (dry-run)", command=do_preview).pack(side="right")
    ttk.Button(btn_row, text="Open Log", command=lambda: os.startfile(str(LOG_FILE)) if LOG_FILE.exists() else None).pack(side="left")

    root.mainloop()


# ---------------------------------------------------------------------------
# entry
# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description="Rename screenshots for SyncSomeShi sorter compatibility")
    p.add_argument("--cli", action="store_true", help="Interactive console mode")
    p.add_argument("--folder", help="Folder to rename files in (CLI mode)")
    p.add_argument("--game", help="Game/app name to embed (CLI mode)")
    p.add_argument("--recursive", action="store_true", help="Include subfolders")
    p.add_argument("--dry-run", action="store_true", help="Preview only, do not rename")
    args = p.parse_args()

    if args.folder and args.game:
        plan = plan_renames(args.folder, args.game, recursive=args.recursive)
        renames = [item for item in plan if item["action"] == "rename"]
        print(f"Found {len(renames)} file(s) to rename.")
        for item in renames:
            print(f"  {os.path.basename(item['src'])}  ->  {os.path.basename(item['dst'])}")
        if args.dry_run:
            print("[DRY-RUN] No files renamed.")
            return
        confirm = input(f"Rename {len(renames)} file(s)? (Y/N): ").strip().upper()
        if confirm == "Y":
            stats = apply_renames(plan)
            print(f"Done: {stats}")
    elif args.cli:
        run_cli()
    else:
        run_gui()


if __name__ == "__main__":
    main()
