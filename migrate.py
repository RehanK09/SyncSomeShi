"""One-time migration tool to transfer GShots files to D: drive while preserving folder hierarchy.

Can be run via GUI (double click) or CLI:
    python migrate.py
    python migrate.py --src "%USERPROFILE%\\Videos\\Captures" --dst "D:\\(D)Games\\GShots" --types avif --move
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

# Add project root to sys.path so app modules are accessible
APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

try:
    from app import winutil
    from app.config import CONFIG_FILE, ROUTES_FILE
except ImportError:
    winutil = None
    CONFIG_FILE = APP_DIR / "config.json"
    ROUTES_FILE = APP_DIR / "routes.json"


def get_default_paths() -> tuple[str, str]:
    src = r"%USERPROFILE%\Videos\Captures"
    dst = r"D:\(D)Games\GShots"
    if CONFIG_FILE.is_file():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            src = data.get("gshots", {}).get("root") or src
            dst = data.get("gshots", {}).get("avif_root") or dst
        except Exception:
            pass
    return src, dst


def migrate_files(
    src_root: str,
    dst_root: str,
    extensions: set[str],
    move: bool = True,
    update_routes: bool = True,
    progress_cb=None,
) -> dict:
    src_root = os.path.abspath(src_root)
    dst_root = os.path.abspath(dst_root)
    extensions = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions}

    stats = {"scanned": 0, "transferred": 0, "errors": 0, "folders_created": 0}
    if not os.path.isdir(src_root):
        raise FileNotFoundError(f"Source folder not found: {src_root}")

    os.makedirs(dst_root, exist_ok=True)
    game_folders_migrated = set()

    for dirpath, _, filenames in os.walk(src_root):
        rel_dir = os.path.relpath(dirpath, src_root)
        target_dir = dst_root if rel_dir == "." else os.path.join(dst_root, rel_dir)

        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in extensions:
                continue

            stats["scanned"] += 1
            src_file = os.path.join(dirpath, fname)
            dst_file = os.path.join(target_dir, fname)

            try:
                os.makedirs(target_dir, exist_ok=True)
                st = os.stat(src_file)

                if move:
                    if os.path.exists(dst_file):
                        # Avoid overwriting; rename duplicate
                        base, fext = os.path.splitext(dst_file)
                        n = 2
                        while os.path.exists(f"{base} ({n}){fext}"):
                            n += 1
                        dst_file = f"{base} ({n}){fext}"
                    shutil.move(src_file, dst_file)
                else:
                    shutil.copy2(src_file, dst_file)

                # Preserve timestamps
                if winutil:
                    winutil.apply_times(dst_file, st)

                stats["transferred"] += 1
                if rel_dir != ".":
                    game_folders_migrated.add(rel_dir.split(os.sep)[0])

                if progress_cb:
                    progress_cb(f"{'Moved' if move else 'Copied'}: {fname}")
            except Exception as e:
                stats["errors"] += 1
                if progress_cb:
                    progress_cb(f"Error ({fname}): {e}")

    # Optionally update routes.json so future conversions write directly to D:
    if update_routes and ROUTES_FILE.is_file() and (".avif" in extensions or ".jxr" in extensions):
        try:
            raw = json.loads(ROUTES_FILE.read_text(encoding="utf-8"))
            gshots_routes = raw.get("gshots", {})
            updated = 0
            for game_name, entry in gshots_routes.items():
                if isinstance(entry, dict):
                    # Point avif_dir to the corresponding D: folder
                    target_avif = os.path.join(dst_root, game_name)
                    if ".avif" in extensions and entry.get("avif_dir") != target_avif:
                        entry["avif_dir"] = target_avif
                        updated += 1
            if updated:
                ROUTES_FILE.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                if progress_cb:
                    progress_cb(f"Updated {updated} routes in routes.json to point to {dst_root}")
        except Exception as e:
            if progress_cb:
                progress_cb(f"Could not update routes.json: {e}")

    return stats


def launch_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    default_src, default_dst = get_default_paths()

    root = tk.Tk()
    root.title("SyncSomeShi - Migrate GShots to D: Drive")
    root.geometry("640x540")
    root.minsize(580, 480)

    # Styling
    style = ttk.Style()
    style.theme_use("clam")

    main_frame = ttk.Frame(root, padding="15")
    main_frame.pack(fill=tk.BOTH, expand=True)

    # Source Path
    ttk.Label(main_frame, text="Source Folder (C: Drive Captures):", font=("Segoe UI", 9, "bold")).pack(anchor=tk.W)
    src_var = tk.StringVar(value=default_src)
    src_entry_frame = ttk.Frame(main_frame)
    src_entry_frame.pack(fill=tk.X, pady=(2, 10))
    ttk.Entry(src_entry_frame, textvariable=src_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
    ttk.Button(src_entry_frame, text="Browse...", command=lambda: src_var.set(filedialog.askdirectory(initialdir=src_var.get()) or src_var.get())).pack(side=tk.RIGHT)

    # Destination Path
    ttk.Label(main_frame, text="Destination Folder (D: Drive):", font=("Segoe UI", 9, "bold")).pack(anchor=tk.W)
    dst_var = tk.StringVar(value=default_dst)
    dst_entry_frame = ttk.Frame(main_frame)
    dst_entry_frame.pack(fill=tk.X, pady=(2, 10))
    ttk.Entry(dst_entry_frame, textvariable=dst_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
    ttk.Button(dst_entry_frame, text="Browse...", command=lambda: dst_var.set(filedialog.askdirectory(initialdir=dst_var.get()) or dst_var.get())).pack(side=tk.RIGHT)

    # Select Extensions
    ext_frame = ttk.LabelFrame(main_frame, text="File Types to Migrate", padding="10")
    ext_frame.pack(fill=tk.X, pady=(0, 10))

    var_avif = tk.BooleanVar(value=True)
    var_jxr = tk.BooleanVar(value=False)
    var_png = tk.BooleanVar(value=False)

    ttk.Checkbutton(ext_frame, text=".avif (Converted AVIF images - Recommended to save space on C:)", variable=var_avif).pack(anchor=tk.W, pady=2)
    ttk.Checkbutton(ext_frame, text=".jxr  (Original HDR screenshots)", variable=var_jxr).pack(anchor=tk.W, pady=2)
    ttk.Checkbutton(ext_frame, text=".png  (Game Bar duplicate SDR screenshots)", variable=var_png).pack(anchor=tk.W, pady=2)

    # Move vs Copy
    opt_frame = ttk.LabelFrame(main_frame, text="Transfer Options", padding="10")
    opt_frame.pack(fill=tk.X, pady=(0, 10))

    move_var = tk.BooleanVar(value=True)
    update_routes_var = tk.BooleanVar(value=True)

    ttk.Radiobutton(opt_frame, text="MOVE files to D: (Frees space on C: drive - keeps timestamps)", variable=move_var, value=True).pack(anchor=tk.W, pady=2)
    ttk.Radiobutton(opt_frame, text="COPY files to D: (Keep files on C: drive)", variable=move_var, value=False).pack(anchor=tk.W, pady=2)
    ttk.Checkbutton(opt_frame, text="Update routes.json so future conversions write directly to D:", variable=update_routes_var).pack(anchor=tk.W, pady=(5, 2))

    # Log text
    ttk.Label(main_frame, text="Progress Log:").pack(anchor=tk.W)
    log_text = tk.Text(main_frame, height=8, wrap=tk.WORD, font=("Consolas", 8))
    log_text.pack(fill=tk.BOTH, expand=True, pady=(2, 10))

    def log_msg(msg: str):
        log_text.insert(tk.END, msg + "\n")
        log_text.see(tk.END)
        root.update_idletasks()

    # Progress bar and Action button
    btn_frame = ttk.Frame(main_frame)
    btn_frame.pack(fill=tk.X)

    def start_migration():
        exts = set()
        if var_avif.get():
            exts.add(".avif")
        if var_jxr.get():
            exts.add(".jxr")
        if var_png.get():
            exts.add(".png")

        if not exts:
            messagebox.showwarning("No types selected", "Please select at least one file type (.avif, .jxr, or .png).")
            return

        src = src_var.get().strip()
        dst = dst_var.get().strip()
        if not src or not dst:
            messagebox.showerror("Error", "Please specify both source and destination folders.")
            return

        log_text.delete("1.0", tk.END)
        log_msg(f"Starting migration from {src} to {dst}...")
        log_msg(f"Selected extensions: {', '.join(sorted(exts))}")
        log_msg(f"Action: {'MOVE' if move_var.get() else 'COPY'}")

        try:
            res = migrate_files(
                src_root=src,
                dst_root=dst,
                extensions=exts,
                move=move_var.get(),
                update_routes=update_routes_var.get(),
                progress_cb=log_msg,
            )
            summary = f"Finished!\nTransferred: {res['transferred']} file(s)\nErrors: {res['errors']}"
            log_msg("----------------------------------------")
            log_msg(summary)
            messagebox.showinfo("Migration Complete", summary)
        except Exception as e:
            log_msg(f"Fatal error: {e}")
            messagebox.showerror("Error", str(e))

    ttk.Button(btn_frame, text="Start Migration", command=start_migration).pack(side=tk.RIGHT, padx=5)
    ttk.Button(btn_frame, text="Close", command=root.destroy).pack(side=tk.RIGHT)

    root.mainloop()


def run_interactive():
    print("=" * 64)
    print("        SyncSomeShi - Migrate GShots to D: Drive")
    print("=" * 64)

    src_root, dst_root = get_default_paths()
    print(f"Source Folder (C: Captures): {src_root}")
    print(f"Destination Folder (D: Drive): {dst_root}")
    print("-" * 64)

    print("Choose what to migrate:")
    print("  [1] AVIF only (.avif) - Recommended to free space on C:")
    print("  [2] JXR only (.jxr)")
    print("  [3] Both AVIF and JXR (.avif + .jxr)")
    print("  [4] All files (.avif + .jxr + .png)")
    print("  [5] Launch Graphical Window (GUI)")
    print("  [6] Cancel / Exit")

    choice = input("\nEnter choice [1-6] (default: 1): ").strip()
    if choice == "5":
        launch_gui()
        return
    if choice == "6":
        print("Cancelled.")
        return

    ext_map = {
        "1": {".avif"},
        "2": {".jxr"},
        "3": {".avif", ".jxr"},
        "4": {".avif", ".jxr", ".png"},
    }
    exts = ext_map.get(choice, {".avif"})

    print("\nTransfer mode:")
    print("  [1] MOVE to D: (Frees space on C: - preserves timestamps)")
    print("  [2] COPY to D: (Keep files on C:)")
    m_choice = input("Enter choice [1-2] (default: 1): ").strip()
    move = m_choice != "2"

    print("\nScanning source folder...")
    match_count = 0
    for dirpath, _, filenames in os.walk(src_root):
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext in exts:
                match_count += 1

    if match_count == 0:
        print(f"\n[INFO] No matching files ({', '.join(sorted(exts))}) found in {src_root}.")
        return

    print("-" * 64)
    print(f"Summary of Transfer:")
    print(f"  Source:      {src_root}")
    print(f"  Destination: {dst_root}")
    print(f"  Files found: {match_count} file(s) matching ({', '.join(sorted(exts))})")
    print(f"  Action:      {'MOVE (frees space on C:)' if move else 'COPY'}")
    print("-" * 64)

    confirm = input(">>> CONFIRM: Are you sure you want to proceed? (Y/N): ").strip().upper()
    if confirm != "Y":
        print("\n[CANCELLED] Operation aborted. No files were modified.")
        return

    print("\nStarting migration...")
    res = migrate_files(
        src_root=src_root,
        dst_root=dst_root,
        extensions=exts,
        move=move,
        update_routes=True,
        progress_cb=lambda msg: print(f"  {msg}"),
    )
    print("-" * 64)
    print(f"[DONE] Transferred {res['transferred']} file(s). Errors: {res['errors']}")


def main():
    parser = argparse.ArgumentParser(description="Migrate GShots hierarchy to D: drive")
    parser.add_argument("--src", help="Source directory (e.g. %USERPROFILE%\\Videos\\Captures)")
    parser.add_argument("--dst", help="Destination directory (e.g. D:\\(D)Games\\GShots)")
    parser.add_argument("--types", default="avif", help="Comma-separated extensions: avif,jxr,png")
    parser.add_argument("--move", action="store_true", default=True, help="Move files instead of copying")
    parser.add_argument("--copy", dest="move", action="store_false", help="Copy files instead of moving")
    parser.add_argument("--no-routes-update", action="store_true", help="Do not update routes.json")
    parser.add_argument("--cli", action="store_true", help="Run in CLI mode without GUI")
    parser.add_argument("--interactive", action="store_true", help="Run in interactive console mode with Y/N confirmation")

    args = parser.parse_args()

    if args.interactive:
        run_interactive()
    elif args.cli or (args.src and args.dst):
        default_src, default_dst = get_default_paths()
        src = args.src or default_src
        dst = args.dst or default_dst
        exts = {e.strip() for e in args.types.split(",")}
        print(f"Migrating from '{src}' to '{dst}'...")
        res = migrate_files(
            src_root=src,
            dst_root=dst,
            extensions=exts,
            move=args.move,
            update_routes=not args.no_routes_update,
            progress_cb=print,
        )
        print("Done:", res)
    else:
        launch_gui()


if __name__ == "__main__":
    main()

