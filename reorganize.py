"""Apply latest routes.json rules (patterns & routes) to existing files.

Scans chosen locations (C: Captures, D: GShots, or both), determines the correct folder
for each screenshot based on the latest rules in routes.json, previews all planned moves,
and asks for confirmation (Y/N) before moving anything.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

try:
    from app import names, winutil
    from app.config import Config, Routes, resolve_path
except ImportError:
    winutil = None
    names = None
    Config = None
    Routes = None


def get_configured_roots() -> tuple[str, str]:
    c_root = r"%USERPROFILE%\Videos\Captures"
    d_root = r"D:\(D)Games\GShots"
    if Config:
        cfg = Config()
        c_root = resolve_path(cfg.get("gshots", "root", default=c_root))
        d_root = resolve_path(cfg.get("gshots", "avif_root", default=d_root)) or d_root
    return c_root, d_root


def get_target_folder_name(filename: str, routes: Routes) -> str | None:
    stem, _ = os.path.splitext(filename)
    prefix = names.parse_prefix(stem) if names else None
    if not prefix:
        prefix = stem

    # 1. Check patterns in routes.json first
    pat = routes.find_pattern(prefix) or routes.find_pattern(stem)
    if pat:
        return names.safe_folder(pat.get("folder") or prefix)

    # 2. Check explicit gshots routes
    routes.refresh()
    gshots_routes = routes.data.get("gshots", {})
    entry = gshots_routes.get(prefix)
    if isinstance(entry, dict) and entry.get("jxr_dir"):
        return os.path.basename(os.path.normpath(entry["jxr_dir"]))

    # 3. Default to safe folder of the prefix
    return names.safe_folder(prefix)


def scan_for_reorganization(root_dir: str, routes: Routes) -> list[tuple[str, str, str, str]]:
    """Scan root_dir and find all files that are not in their target rule folder.

    Returns list of (src_path, dst_path, old_folder_name, new_folder_name).
    """
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        return []

    valid_exts = {".jxr", ".avif", ".png"}
    planned_moves = []

    for dirpath, dirs, filenames in os.walk(root_dir):
        # Skip hidden folders
        dirs[:] = [d for d in dirs if not d.startswith(".")]

        rel_dir = os.path.relpath(dirpath, root_dir)
        current_folder = "" if rel_dir == "." else os.path.basename(dirpath)

        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in valid_exts:
                continue

            target_folder = get_target_folder_name(fname, routes)
            if not target_folder:
                continue

            # Compare current folder with target folder (case-insensitive)
            if current_folder.lower() != target_folder.lower():
                src_path = os.path.join(dirpath, fname)
                dst_dir = os.path.join(root_dir, target_folder)
                dst_path = os.path.join(dst_dir, fname)
                planned_moves.append((src_path, dst_path, current_folder or "[Root]", target_folder))

    return planned_moves


def execute_reorganization(planned_moves: list[tuple[str, str, str, str]]) -> tuple[int, int]:
    """Execute moves with unique name collision prevention and timestamp preservation."""
    success = 0
    errors = 0
    dirs_to_check_empty = set()

    for src_path, dst_path, _, _ in planned_moves:
        try:
            dst_dir = os.path.dirname(dst_path)
            os.makedirs(dst_dir, exist_ok=True)
            dirs_to_check_empty.add(os.path.dirname(src_path))

            st = os.stat(src_path)
            actual_dst = dst_path

            if os.path.exists(actual_dst) and not os.path.samefile(src_path, actual_dst):
                base, ext = os.path.splitext(actual_dst)
                n = 2
                while os.path.exists(f"{base} ({n}){ext}"):
                    n += 1
                actual_dst = f"{base} ({n}){ext}"

            # Instant NTFS rename on same drive
            if os.path.splitdrive(src_path)[0].lower() == os.path.splitdrive(actual_dst)[0].lower():
                os.replace(src_path, actual_dst)
            else:
                shutil.move(src_path, actual_dst)

            if winutil:
                winutil.apply_times(actual_dst, st)

            success += 1
        except Exception as e:
            errors += 1
            print(f"  [ERROR] {os.path.basename(src_path)}: {e}")

    # Clean up empty folders left behind
    for d in sorted(dirs_to_check_empty, key=len, reverse=True):
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except OSError:
            pass

    return success, errors


def _log_batch(label: str, root: str, moved: int, errors: int) -> None:
    """Append a batch record to data/reorganize_log.log."""
    import datetime as _dt
    log_dir = APP_DIR / "data"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "reorganize_log.log"
    ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts}  [{label}]  root={root}  moved={moved}  errors={errors}\n"
    try:
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def run_interactive():
    c_root, d_root = get_configured_roots()
    routes = Routes() if Routes else None
    if not routes:
        print("[ERROR] Could not load routes system.")
        input("\nPress Enter to exit...")
        return

    while True:
        print("=" * 64)
        print("      SyncSomeShi - Re-apply Latest Routes & Pattern Rules")
        print("=" * 64)
        print(f"C: Captures Folder: {c_root}")
        print(f"D: GShots Folder:   {d_root}")
        print("-" * 64)
        print("Select which location to scan and reorganize:")
        print("  [1] C: Drive Captures only (Recommended)")
        print("  [2] D: Drive GShots only")
        print("  [3] Both C: and D: drives")
        print("  [0] Exit")

        choice = input("\nEnter choice [1-3] (0=exit, default: 1): ").strip()
        if choice == "0":
            print("Exiting.")
            break

        targets = []
        if choice == "2":
            targets.append(("D: GShots", d_root))
        elif choice == "3":
            targets.append(("C: Captures", c_root))
            targets.append(("D: GShots", d_root))
        else:
            targets.append(("C: Captures", c_root))

        all_planned = []
        for label, folder in targets:
            if not os.path.isdir(folder):
                print(f"\n[SKIP] Folder not found for {label}: {folder}")
                continue
            print(f"\nScanning {label} ({folder}) against latest routes.json...")
            moves = scan_for_reorganization(folder, routes)
            print(f"  -> Found {len(moves)} file(s) that need to be reorganized.")
            all_planned.extend(moves)

        if not all_planned:
            print("\n[OK] Everything is already organized according to your latest rules!")
            print("No files need to be moved.")
            input("\nPress Enter to return to main menu...")
            continue

        # Preview top moves
        print("\n" + "=" * 64)
        print(f"PLANNED REORGANIZATION PREVIEW ({len(all_planned)} files to move):")
        print("=" * 64)
        for i, (src, dst, old_f, new_f) in enumerate(all_planned[:15]):
            fname = os.path.basename(src)
            print(f" {i+1:2d}. {fname[:40]}")
            print(f"     From: [{old_f}] -> To: [{new_f}]")
        if len(all_planned) > 15:
            print(f" ... and {len(all_planned) - 15} more file(s).")

        print("-" * 64)
        print("  [Y] Apply — move files now")
        print("  [D] Dry-run — show full list, don't move anything")
        print("  [N] Cancel — go back to main menu")
        confirm = input(f"\n>>> {len(all_planned)} file(s) pending. Y/D/N (0=exit): ").strip().upper()

        if confirm == "0":
            print("Exiting.")
            break

        if confirm == "D":
            print("\n[DRY-RUN] Full list of planned moves:")
            for i, (src, dst, old_f, new_f) in enumerate(all_planned):
                fname = os.path.basename(src)
                print(f"  {i+1:3d}. {fname[:45]}  [{old_f}] -> [{new_f}]")
            print(f"\n[DRY-RUN] {len(all_planned)} file(s) would be moved. Nothing changed.")
            input("\nPress Enter to return to main menu...")
            continue

        if confirm != "Y":
            print("\n[CANCELLED] No files were moved.")
            input("\nPress Enter to return to main menu...")
            continue

        print("\nApplying rules and moving files...")
        ok, err = execute_reorganization(all_planned)
        # Log the batch
        for label, folder in targets:
            _log_batch(label, folder, ok, err)
        print("-" * 64)
        print(f"[DONE] Successfully moved {ok} file(s) into their updated rule folders.")
        if err:
            print(f"[WARN] Encountered {err} error(s).")
        input("\nPress Enter to return to main menu...")


def main():
    parser = argparse.ArgumentParser(description="Reorganize files according to latest routes.json rules")
    parser.add_argument("--root", help="Specific root folder to reorganize")
    parser.add_argument("--dry-run", action="store_true", help="Print planned moves without moving")
    parser.add_argument("--yes", action="store_true", help="Automatically confirm without interactive prompt")
    args = parser.parse_args()

    routes = Routes()
    if args.root:
        moves = scan_for_reorganization(args.root, routes)
        print(f"Found {len(moves)} files to reorganize in {args.root}")
        if args.dry_run:
            for s, d, o, n in moves:
                print(f"{os.path.basename(s)}: [{o}] -> [{n}]")
            return
        if not args.yes:
            c = input(f"Move {len(moves)} files? (Y/N): ").strip().upper()
            if c != "Y":
                print("Cancelled.")
                return
        ok, err = execute_reorganization(moves)
        print(f"Moved {ok} files. Errors: {err}")
    else:
        run_interactive()


if __name__ == "__main__":
    main()

