"""Watch folders -> (optionally sort) -> convert JXR to AVIF.

Design for low overhead:
  * event driven (watchdog = ReadDirectoryChangesW on Windows), no polling loops
  * one sleeping worker thread that wakes only when a file is due
  * AVIF is written straight to its final folder (so a D: route never touches C:)
  * a tiny sqlite "done" list so deleted AVIFs / moved JXRs are never re-converted
"""
from __future__ import annotations

import hashlib
import heapq
import logging
import os
import sqlite3
import subprocess
import threading
import time

import psutil

from . import names, stats, winutil
from .config import DATA_DIR, Config, Routes, resolve_path

TMP_PREFIX = ".ss_"
MAX_TRIES = 12
log = logging.getLogger("engine")


class Requeue(Exception):
    def __init__(self, delay: float):
        super().__init__(delay)
        self.delay = delay


class Engine:
    def __init__(self, cfg: Config, routes: Routes, notify=None):
        self.cfg = cfg
        self.routes = routes
        self.notify = notify or (lambda title, msg: None)
        self.running = False
        self.converted_session = 0
        self.last_error = ""
        self.failed: set[str] = set()

        self._life = threading.RLock()
        self._cv = threading.Condition()
        self._heap: list[tuple[float, int, str]] = []
        self._meta: dict[str, dict] = {}
        self._inflight: set[str] = set()
        self._seq = 0
        self._stop = threading.Event()
        self._stop.set()
        self._paused = False
        self._png_paused = False
        self._resume_ev = threading.Event()
        self._resume_ev.set()
        self._threads: list[threading.Thread] = []
        self._observers: list = []
        self._procs: set[subprocess.Popen] = set()
        self._procs_lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._db_lock = threading.Lock()
        self._batch = 0
        self._sorter_state = None  # None=untried, False=unavailable, module=ready
        self._warned_exe = False

    # ------------------------------------------------------------------ life
    def start(self) -> None:
        with self._life:
            if self.running:
                return
            self.cfg.refresh()
            self._stop.clear()
            self._open_db()
            # Start a fresh undo batch
            try:
                from . import sorter as _sorter_mod
                _sorter_mod.new_batch()
            except Exception:
                pass
            for i in range(max(1, int(self.cfg.get("converter", "workers", default=1)))):
                t = threading.Thread(target=self._worker, name=f"worker-{i}", daemon=True)
                t.start()
                self._threads.append(t)
            self._rebuild_observers()
            if self.cfg.get("scan_existing_on_start", default=True):
                self.rescan()
            self.running = True
            log.info("engine started")

    def stop(self) -> None:
        with self._life:
            if not self.running:
                return
            self._stop.set()
            self._resume_ev.set()
            with self._cv:
                self._heap.clear()
                self._meta.clear()
                self._cv.notify_all()
            self._stop_observers()
            self._kill_procs()
            for t in self._threads:
                t.join(timeout=8)
            self._threads.clear()
            with self._db_lock:
                if self._db:
                    self._db.close()
                    self._db = None
            # Persist undo log for this session's moves
            try:
                from . import sorter as _sorter_mod
                _sorter_mod.flush_batch()
            except Exception:
                pass
            self.running = False
            log.info("engine stopped")

    def set_paused(self, paused: bool) -> None:
        paused = bool(paused)
        if self._paused == paused:
            return
        self._paused = paused
        if paused:
            self._resume_ev.clear()
            log.info("Converter paused (observers still enqueueing)")
        else:
            self._resume_ev.set()
            with self._cv:
                self._cv.notify_all()
            log.info("Converter resumed")
            if self.running:
                self.rescan()

    def set_png_paused(self, paused: bool) -> None:
        paused = bool(paused)
        if self._png_paused == paused:
            return
        self._png_paused = paused
        log.info("PNG Auto-Cleanup %s", "paused" if paused else "resumed")
        if not paused and self.running and self.cfg.get("png_cleanup", "enabled", default=False):
            self.rescan()

    def reconfigure(self, rescan: bool = False) -> None:
        """Apply module toggles live (rebuild watchers)."""
        with self._life:
            if not self.running:
                return
            self._rebuild_observers()
            if rescan:
                self.rescan()

    def status(self) -> dict:
        with self._cv:
            queued = len(self._meta) + len(self._inflight)
        with self._procs_lock:
            active = len(self._procs)
        return {"running": self.running, "paused": self._paused, "png_paused": self._png_paused,
                "queued": queued, "active": active,
                "converted": self.converted_session, "error": self.last_error}

    def proc_objects(self) -> list[psutil.Process]:
        out = []
        with self._procs_lock:
            pids = [p.pid for p in self._procs]
        for pid in pids:
            try:
                out.append(psutil.Process(pid))
            except psutil.Error:
                pass
        return out

    # -------------------------------------------------------------- watchers
    def _rebuild_observers(self) -> None:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        engine = self

        class Handler(FileSystemEventHandler):
            def __init__(self, module: str):
                self.module = module

            def on_created(self, event):
                if not event.is_directory:
                    engine.submit(event.src_path, self.module)

            def on_moved(self, event):
                if not event.is_directory:
                    engine.submit(event.dest_path, self.module)

        self._stop_observers()
        self.cfg.refresh()
        obs = Observer()
        n = 0
        gs_root = resolve_path(self.cfg.get("gshots", "root"))
        if self.cfg.get("gshots", "enabled") and os.path.isdir(gs_root):
            obs.schedule(Handler("gshots"), gs_root, recursive=False)
            n += 1
        elif self.cfg.get("gshots", "enabled"):
            log.warning("GShots folder not found: %s", gs_root)
        nv_root = resolve_path(self.cfg.get("nvidia", "root"))
        if self.cfg.get("nvidia", "enabled") and os.path.isdir(nv_root):
            obs.schedule(Handler("nvidia"), nv_root, recursive=True)
            n += 1
        elif self.cfg.get("nvidia", "enabled"):
            log.warning("NVIDIA folder not found: %s", nv_root)
        if n:
            obs.start()
            self._observers.append(obs)

    def _stop_observers(self) -> None:
        for o in self._observers:
            try:
                o.stop()
                o.join(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        self._observers.clear()

    # ----------------------------------------------------------------- queue
    def _is_excluded(self, path: str) -> bool:
        excl = [os.path.normcase(os.path.abspath(e))
                for e in (self.cfg.get("excluded_folders") or []) if e]
        if not excl:
            return False
        p_norm = os.path.normcase(os.path.abspath(winutil.strip_lp(path)))
        return any(p_norm.startswith(e + os.sep) or p_norm == e for e in excl)

    def _wanted(self, module: str, path: str, ext: str) -> bool:
        if self._is_excluded(path):
            return False
        if module == "nvidia":
            return ext == ".jxr" and bool(self.cfg.get("nvidia", "enabled"))
        if not self.cfg.get("gshots", "enabled"):
            return False
        if ext == ".jxr":
            return True
        if ext == ".png":
            in_root = winutil.same_dir(os.path.dirname(path), resolve_path(self.cfg.get("gshots", "root")))
            if in_root and (self.cfg.get("gshots", "sort") or self.cfg.get("png_cleanup", "enabled", default=False)):
                return True
        if self.cfg.get("gshots", "sort") and ext in [e.lower() for e in self.cfg.get("gshots", "sort_extensions", default=[])]:
            return winutil.same_dir(os.path.dirname(path), resolve_path(self.cfg.get("gshots", "root")))
        return False

    def submit(self, path: str, module: str, delay: float | None = None, existing: bool = False) -> None:
        base = os.path.basename(path)
        if base.startswith(TMP_PREFIX):
            return
        ext = os.path.splitext(base)[1].lower()
        if not self._wanted(module, path, ext):
            return
        if delay is None:
            delay = float(self.cfg.get("converter", "settle_seconds", default=2.0))
        with self._cv:
            if path in self._meta or path in self._inflight:
                return
            self._push(path, {"module": module, "tries": 0, "size": None, "existing": existing}, delay)

    def _push(self, path: str, meta: dict, delay: float) -> None:
        with self._cv:
            self._seq += 1
            self._meta[path] = meta
            heapq.heappush(self._heap, (time.monotonic() + delay, self._seq, path))
            self._cv.notify()

    def _next(self):
        while not self._stop.is_set():
            if self._paused:
                self._resume_ev.wait()
                continue
            with self._cv:
                if self._stop.is_set():
                    return None
                if self._paused:
                    continue
                if not self._heap:
                    self._cv.wait()
                    continue
                ready, _seq, path = self._heap[0]
                if path not in self._meta:
                    heapq.heappop(self._heap)
                    continue
                wait = ready - time.monotonic()
                if wait > 0:
                    self._cv.wait(wait)
                    continue
                heapq.heappop(self._heap)
                meta = self._meta.pop(path)
                self._inflight.add(path)
                return path, meta
        return None

    def _worker(self) -> None:
        while True:
            item = self._next()
            if item is None:
                return
            path, meta = item
            try:
                self._process(path, meta)
            except Requeue as rq:
                meta["tries"] += 1
                if meta["tries"] > MAX_TRIES:
                    log.warning("giving up on %s (still locked/changing)", path)
                elif not self._stop.is_set():
                    self._push(path, meta, rq.delay)
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{os.path.basename(path)}: {e}"
                log.exception("error processing %s", path)
            finally:
                with self._cv:
                    self._inflight.discard(path)
            self._after_item()

    def _after_item(self) -> None:
        with self._cv:
            idle = not self._meta and not self._inflight
            n, self._batch = (self._batch, 0) if idle else (0, self._batch)
        if idle and n:
            self.notify("Conversion finished", f"{n} file(s) converted to AVIF")

    # ------------------------------------------------------------ processing
    def _process(self, path: str, meta: dict) -> None:
        if self._stop.is_set():
            return
        try:
            st = os.stat(winutil.lp(path))
        except FileNotFoundError:
            return
        if not meta.get("existing"):
            if meta["size"] != st.st_size:  # first sight, or still growing
                meta["size"] = st.st_size
                raise Requeue(float(self.cfg.get("converter", "settle_seconds", default=2.0)))
        try:
            with open(winutil.lp(path), "rb"):
                pass
        except OSError:
            raise Requeue(3 + 2 * meta["tries"])
        self.cfg.refresh()
        if meta["module"] == "gshots":
            self._gshots(path, st)
        else:
            self._nvidia(path, st)

    def _sorter(self):
        if not self.cfg.get("gshots", "sort"):
            return None
        if self._sorter_state is None:
            try:
                from . import sorter
                self._sorter_state = sorter
            except ImportError:
                log.warning("sorter.py missing - sorting disabled")
                self._sorter_state = False
        return self._sorter_state or None

    def _verified_avif_exists(self, stem: str, candidate_dirs: list[str]) -> bool:
        for d in candidate_dirs:
            if not d:
                continue
            cand = os.path.join(d, stem + ".avif")
            try:
                if winutil.exists(cand) and os.stat(winutil.lp(cand)).st_size > 0:
                    return True
            except OSError:
                pass
        return False

    def _matching_jxr_done(self, stem: str, candidate_dirs: list[str]) -> bool:
        for d in candidate_dirs:
            if not d:
                continue
            cand = os.path.join(d, stem + ".jxr")
            if winutil.exists(cand) and self._done(cand):
                return True
        return False

    def _delete_png_now(self, png_path: str) -> bool:
        if self._png_paused:
            return False
        png_cfg = self.cfg.get("png_cleanup", default={})
        if not png_cfg.get("enabled", False):
            return False
        if not winutil.exists(png_path):
            return False
        try:
            sz = os.stat(winutil.lp(png_path)).st_size
        except OSError:
            sz = 0
        mode = str(png_cfg.get("mode", "recycle")).lower()
        ok, err = winutil.delete_file(png_path, mode=mode, retries=5)
        if ok:
            verb = "moved to Recycle Bin" if mode == "recycle" else "permanently deleted"
            stats.record_space_saved(sz)
            stats.push_event("PNG_DEL", os.path.basename(png_path), verb)
            log.info("PNG Cleanup: %s %s", verb, os.path.basename(png_path))
            return True
        stats.push_event("ERROR", os.path.basename(png_path), f"PNG delete failed: {err}", level="error")
        log.error("PNG Cleanup FAILED for %s (%s): %s", png_path, mode, err)
        self.last_error = f"PNG delete failed: {os.path.basename(png_path)} ({err})"
        self.notify("PNG Delete Failed", f"{os.path.basename(png_path)}: {err}")
        return False

    def _gshots(self, path: str, st: os.stat_result) -> None:
        root = resolve_path(self.cfg.get("gshots", "root"))
        avif_root = resolve_path(self.cfg.get("gshots", "avif_root")) if self.cfg.get("gshots", "avif_root") else ""
        orig_dir = os.path.dirname(winutil.strip_lp(path))
        stem, ext = os.path.splitext(os.path.basename(path))
        ext = ext.lower()
        prefix = names.parse_prefix(stem) or stem
        route = None

        # Check smart pattern rules first (e.g. browser tabs, emulator versions)
        pat = self.routes.find_pattern(prefix) or self.routes.find_pattern(stem)
        if pat:
            folder = names.safe_folder(pat.get("folder") or prefix)
            route = {
                "jxr_dir": pat.get("jxr_dir") or os.path.join(root, folder),
                "avif_dir": pat.get("avif_dir") or (os.path.join(avif_root, folder) if avif_root else ""),
            }
        elif prefix:
            folder = names.safe_folder(prefix)
            route = self.routes.gshots(
                prefix,
                default_jxr_dir=os.path.join(root, folder),
                default_avif_dir=os.path.join(avif_root, folder) if avif_root else "",
            )

        dest_dir = resolve_path(route["jxr_dir"]) if (route and route.get("jxr_dir")) else os.path.join(root, names.safe_folder(prefix))
        if route and route.get("avif_dir"):
            avif_dir = resolve_path(route["avif_dir"])
        elif avif_root:
            avif_dir = os.path.join(avif_root, names.safe_folder(prefix)) if prefix else avif_root
        else:
            avif_dir = dest_dir if (self.cfg.get("gshots", "sort") and winutil.same_dir(orig_dir, root)) else orig_dir

        if ext == ".png":
            # Close the race condition where .png is processed AFTER .jxr already converted
            if self.cfg.get("png_cleanup", "enabled", default=False):
                if (self._verified_avif_exists(stem, [avif_dir, dest_dir, orig_dir])
                        or self._matching_jxr_done(stem, [dest_dir, orig_dir])):
                    if self._delete_png_now(path):
                        return
            cur = path
            sorter = self._sorter()
            if (sorter and route and winutil.same_dir(orig_dir, root)
                    and ext in [e.lower() for e in self.cfg.get("gshots", "sort_extensions", default=[])]):
                try:
                    cur = sorter.move_into(path, dest_dir)
                    if cur != path:
                        stats.push_event("MOVE", os.path.basename(path), f"-> {os.path.basename(dest_dir)}")
                except OSError as e:
                    log.info("cannot move %s yet (%s)", os.path.basename(path), e)
                    raise Requeue(4)
            # Re-check in case .jxr finished converting while .png was settling/moving
            if self.cfg.get("png_cleanup", "enabled", default=False):
                if (self._verified_avif_exists(stem, [avif_dir, dest_dir, orig_dir, os.path.dirname(cur)])
                        or self._matching_jxr_done(stem, [dest_dir, orig_dir, os.path.dirname(cur)])):
                    self._delete_png_now(cur)
            return

        cur = path
        sorter = self._sorter()
        if (sorter and route and winutil.same_dir(orig_dir, root)
                and ext in [e.lower() for e in self.cfg.get("gshots", "sort_extensions", default=[])]):
            try:
                cur = sorter.move_into(path, dest_dir)
                if cur != path:
                    stats.push_event("MOVE", os.path.basename(path), f"-> {os.path.basename(dest_dir)}")
            except OSError as e:
                log.info("cannot move %s yet (%s)", os.path.basename(path), e)
                raise Requeue(4)
        if ext != ".jxr":
            return
        if not (route and route.get("avif_dir")) and not avif_root:
            avif_dir = os.path.dirname(cur)

        avif_path = self._convert(cur, avif_dir, os.stat(winutil.lp(cur)))
        if avif_path:
            try:
                if winutil.exists(avif_path) and os.stat(winutil.lp(avif_path)).st_size > 0:
                    self._cleanup_png(cur, extra_dirs=[orig_dir, dest_dir])
            except OSError:
                pass

    def _nvidia(self, path: str, st: os.stat_result) -> None:
        root = resolve_path(self.cfg.get("nvidia", "root"))
        avif_root = resolve_path(self.cfg.get("nvidia", "avif_root")) if self.cfg.get("nvidia", "avif_root") else ""
        rel = os.path.relpath(winutil.strip_lp(os.path.dirname(path)), root).replace("\\", "/")
        if rel.startswith(".."):
            rel = "."
        default_avif = os.path.normpath(os.path.join(avif_root, rel)) if avif_root else ""
        route = self.routes.nvidia(rel, default_avif)
        if route.get("avif_dir"):
            avif_dir = resolve_path(route["avif_dir"])
        else:
            avif_dir = os.path.dirname(path)
        avif_path = self._convert(path, avif_dir, st)
        if avif_path:
            try:
                if winutil.exists(avif_path) and os.stat(winutil.lp(avif_path)).st_size > 0:
                    self._cleanup_png(path)
            except OSError:
                pass

    # ------------------------------------------------------------- converter
    def _convert(self, src: str, dst_dir: str, st: os.stat_result) -> str | None:
        if not self.cfg.get("converter", "enabled", default=True):
            return None
        ghost = self.cfg.get("ghost_mode", default={})
        if ghost.get("enabled", True):
            max_cpu = float(ghost.get("max_cpu_percent", 85))
            cpu_now = psutil.cpu_percent(interval=None)
            if cpu_now > max_cpu:
                cooldown = float(ghost.get("cooldown_seconds", 3.0))
                log.info("Ghost mode: CPU high (%.1f%% > %.1f%%) - pausing converter for %.1fs", cpu_now, max_cpu, cooldown)
                raise Requeue(cooldown)

        key = f"{os.path.basename(src).lower()}|{st.st_size}"
        stem = os.path.splitext(os.path.basename(src))[0]
        dst = os.path.join(dst_dir, stem + ".avif")
        if self._db_has(key) or key in self.failed:
            if winutil.exists(dst):
                try:
                    if os.stat(winutil.lp(dst)).st_size > 0:
                        return dst
                except OSError:
                    pass
            return None
        if winutil.exists(dst):
            try:
                if os.stat(winutil.lp(dst)).st_size > 0:
                    self._db_add(key, dst)
                    return dst
            except OSError:
                pass
        exe = resolve_path(self.cfg.get("converter", "exe"))
        if not os.path.isfile(exe):
            self.last_error = f"converter not found: {exe}"
            if not self._warned_exe:
                self._warned_exe = True
                log.error(self.last_error)
                self.notify("Converter missing", exe)
            return None
        winutil.makedirs(dst_dir)
        tmp = os.path.join(dst_dir, TMP_PREFIX + hashlib.sha1(stem.encode("utf-8")).hexdigest()[:10] + ".avif")
        winutil.remove_quiet(tmp)
        if len(winutil.strip_lp(src)) > 250:
            log.warning("very long path (%d chars): %s", len(src), src)
        cmd = [exe, *self.cfg.get("converter", "args", default=[]), winutil.arg_path(src), winutil.arg_path(tmp)]
        t0 = time.time()
        timed_out = False
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             creationflags=winutil.process_flags(self.cfg.get("converter", "low_priority", default=True)))
        with self._procs_lock:
            self._procs.add(p)
        try:
            try:
                out, _ = p.communicate(timeout=float(self.cfg.get("converter", "timeout_seconds", default=600)))
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill_tree(p)
                out, _ = p.communicate()
        finally:
            with self._procs_lock:
                self._procs.discard(p)
        if self._stop.is_set():  # we were stopped mid-conversion; leave the JXR for next time
            winutil.remove_quiet(tmp)
            return None
        ok = p.returncode == 0 and winutil.exists(tmp) and os.stat(winutil.lp(tmp)).st_size > 0
        if not ok:
            winutil.remove_quiet(tmp)
            self.failed.add(key)
            tail = (out or b"").decode("utf-8", "replace").strip()[-300:]
            self.last_error = f"convert failed: {os.path.basename(src)}"
            log.error("convert failed rc=%s%s: %s | %s", p.returncode, " (timeout)" if timed_out else "", src, tail)
            return None
        winutil.apply_times(tmp, st)
        try:
            avif_size = os.stat(winutil.lp(tmp)).st_size
        except OSError:
            avif_size = 0
        winutil.replace(tmp, dst)
        self._db_add(key, dst)
        self.converted_session += 1
        saved = max(0, st.st_size - avif_size)
        stats.record_conversion(saved)
        stats.push_event("CONVERT", os.path.basename(src), f"-> {os.path.basename(dst)} ({time.time() - t0:.1f}s)")
        with self._cv:
            self._batch += 1
        log.info("converted %s -> %s (%.1fs)", os.path.basename(src), dst_dir, time.time() - t0)
        return dst

    def _cleanup_png(self, jxr_path: str, extra_dirs: list[str] | None = None) -> None:
        if not self.cfg.get("png_cleanup", "enabled", default=False):
            return
        stem = os.path.splitext(os.path.basename(jxr_path))[0]
        candidate_dirs = [os.path.dirname(winutil.strip_lp(jxr_path))]
        if extra_dirs:
            candidate_dirs.extend(extra_dirs)
        seen: set[str] = set()
        for d in candidate_dirs:
            if not d:
                continue
            nd = os.path.normcase(os.path.abspath(winutil.strip_lp(d)))
            if nd in seen:
                continue
            seen.add(nd)
            png_path = os.path.join(winutil.strip_lp(d), stem + ".png")
            if winutil.exists(png_path):
                self._delete_png_now(png_path)

    def clean_capture_files(self, exts: tuple[str, ...], mode: str = "delete", max_days: int | None = None) -> dict:
        """Delete files with extensions in `exts` under C: Captures root (respecting exclusions).

        Returns {"deleted": int, "failed": int, "errors": list[str]}.
        """
        root = resolve_path(self.cfg.get("gshots", "root"))
        if not os.path.isdir(root):
            return {"deleted": 0, "failed": 0, "errors": []}
        ext_set = {e.lower() for e in exts}
        cutoff = (time.time() - max_days * 86400) if max_days is not None else None
        deleted = 0
        failed = 0
        errors: list[str] = []

        for dirpath, dirs, files in os.walk(winutil.lp(root)):
            if self._is_excluded(dirpath):
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not d.startswith(".") and not self._is_excluded(os.path.join(dirpath, d))]
            for f in files:
                if f.startswith(TMP_PREFIX):
                    continue
                if os.path.splitext(f)[1].lower() not in ext_set:
                    continue
                p = os.path.join(dirpath, f)
                if cutoff is not None:
                    try:
                        if os.stat(winutil.lp(p)).st_mtime >= cutoff:
                            continue
                    except OSError:
                        continue
                try:
                    sz = os.stat(winutil.lp(p)).st_size
                except OSError:
                    sz = 0
                ok, err = winutil.delete_file(p, mode=mode, retries=4)
                if ok:
                    deleted += 1
                    stats.record_space_saved(sz)
                else:
                    failed += 1
                    errors.append(f"{f}: {err}")
                    log.error("Cleanup FAILED for %s (%s): %s", p, mode, err)

        verb = "recycled" if mode == "recycle" else "permanently deleted"
        if deleted or failed:
            stats.push_event("CLEAN", f"{deleted} file(s)", f"{verb} ({', '.join(sorted(ext_set))})")
            log.info("Capture Cleanup (%s): %s %d file(s), %d failed in %s",
                     ", ".join(sorted(ext_set)), verb, deleted, failed, root)
        return {"deleted": deleted, "failed": failed, "errors": errors}

    def clean_all_pngs(self, mode: str = "recycle", max_days: int | None = None) -> int:
        """Delete ALL PNGs from C: Captures root (and subfolders).
        mode = 'recycle' (safe, restorable) or 'delete' (permanent, no undo).
        max_days = None means ALL ages; otherwise only files older than max_days.
        """
        res = self.clean_capture_files(exts=(".png",), mode=mode, max_days=max_days)
        return res["deleted"]

    def clean_old_pngs(self, max_days: int | None = None) -> int:
        """Legacy wrapper — recycle PNGs older than max_age_days. Used by auto-cleanup toggle."""
        png_cfg = self.cfg.get("png_cleanup", default={})
        if max_days is None:
            max_days = int(png_cfg.get("max_age_days", 7))
        mode = str(png_cfg.get("mode", "recycle")).lower()
        return self.clean_all_pngs(mode=mode, max_days=max_days)

    @staticmethod
    def _kill_tree(p: subprocess.Popen) -> None:
        try:
            parent = psutil.Process(p.pid)
            for c in parent.children(recursive=True):
                c.kill()
            parent.kill()
        except psutil.Error:
            pass

    def _kill_procs(self) -> None:
        with self._procs_lock:
            procs = list(self._procs)
        for p in procs:
            self._kill_tree(p)

    # ------------------------------------------------------------------ scan
    def rescan(self) -> None:
        threading.Thread(target=self._scan, name="scan", daemon=True).start()

    def _done(self, path: str) -> bool:
        try:
            size = os.stat(winutil.lp(path)).st_size
        except OSError:
            return True
        return self._db_has(f"{os.path.basename(path).lower()}|{size}")

    def _scan(self) -> None:
        log.info("scan started")
        found = 0
        gs_root = resolve_path(self.cfg.get("gshots", "root"))
        if self.cfg.get("gshots", "enabled") and os.path.isdir(gs_root):
            try:
                with os.scandir(winutil.lp(gs_root)) as it:
                    for e in it:
                        if self._stop.is_set():
                            return
                        if e.is_file():
                            p = os.path.join(gs_root, e.name)
                            if e.name.lower().endswith(".jxr") and self._done(p):
                                continue
                            self.submit(p, "gshots", delay=0, existing=True)
            except OSError as ex:
                log.warning("scan of %s failed: %s", gs_root, ex)
            roots = [gs_root] + [resolve_path(d) for d in self.routes.gshots_jxr_dirs()]
            seen = set()
            for r in roots:
                key = os.path.normcase(os.path.abspath(r))
                if key in seen or not os.path.isdir(r) or self._is_excluded(r):
                    continue
                seen.add(key)
                png_on = bool(self.cfg.get("png_cleanup", "enabled", default=False))
                avif_root = resolve_path(self.cfg.get("gshots", "avif_root")) if self.cfg.get("gshots", "avif_root") else ""
                for dirpath, dirs, files in os.walk(winutil.lp(r)):
                    if self._is_excluded(dirpath):
                        dirs[:] = []
                        continue
                    dirs[:] = [d for d in dirs if not d.startswith(".") and not self._is_excluded(os.path.join(dirpath, d))]
                    if winutil.same_dir(dirpath, gs_root):
                        continue  # root files handled above
                    file_set = {f.lower() for f in files}
                    for f in files:
                        if self._stop.is_set():
                            return
                        fl = f.lower()
                        p = os.path.join(dirpath, f)
                        if fl.endswith(".jxr"):
                            if not self._done(p):
                                self.submit(p, "gshots", delay=0, existing=True)
                                found += 1
                            elif png_on:
                                self._cleanup_png(p)
                        elif png_on and fl.endswith(".png"):
                            stem = os.path.splitext(f)[0]
                            jxr_p = os.path.join(dirpath, stem + ".jxr")
                            avif_cands = [dirpath]
                            if avif_root:
                                avif_cands.append(os.path.join(avif_root, os.path.basename(dirpath)))
                            if ((stem + ".avif").lower() in file_set and self._verified_avif_exists(stem, [dirpath])) \
                                    or self._verified_avif_exists(stem, avif_cands) \
                                    or (winutil.exists(jxr_p) and self._done(jxr_p)):
                                self._delete_png_now(p)
        nv_root = resolve_path(self.cfg.get("nvidia", "root"))
        if self.cfg.get("nvidia", "enabled") and os.path.isdir(nv_root):
            for dirpath, dirs, files in os.walk(winutil.lp(nv_root)):
                if self._is_excluded(dirpath):
                    dirs[:] = []
                    continue
                dirs[:] = [d for d in dirs if not d.startswith(".") and not self._is_excluded(os.path.join(dirpath, d))]
                for f in files:
                    if self._stop.is_set():
                        return
                    if f.lower().endswith(".jxr"):
                        p = os.path.join(dirpath, f)
                        if not self._done(p):
                            self.submit(p, "nvidia", delay=0, existing=True)
                            found += 1
        log.info("scan finished (%d queued from sub-folders)", found)

    # -------------------------------------------------------------------- db
    def _open_db(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with self._db_lock:
            self._db = sqlite3.connect(str(DATA_DIR / "state.db"), check_same_thread=False)
            self._db.execute("CREATE TABLE IF NOT EXISTS done(key TEXT PRIMARY KEY, avif TEXT, ts REAL)")
            self._db.commit()

    def _db_has(self, key: str) -> bool:
        with self._db_lock:
            if not self._db:
                return False
            return self._db.execute("SELECT 1 FROM done WHERE key=?", (key,)).fetchone() is not None

    def _db_add(self, key: str, avif: str) -> None:
        with self._db_lock:
            if self._db:
                self._db.execute("INSERT OR REPLACE INTO done VALUES(?,?,?)", (key, avif, time.time()))
                self._db.commit()

    def forget_done_keys(self, keys: list[str]) -> int:
        if not keys:
            return 0
        deleted = 0
        with self._db_lock:
            if self._db:
                for k in keys:
                    cur = self._db.execute("DELETE FROM done WHERE key=?", (k,))
                    deleted += cur.rowcount or 0
                    self.failed.discard(k)
                self._db.commit()
        return deleted
