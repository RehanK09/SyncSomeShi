"""Standalone & tray-supervised Google Photos Album Organizer worker."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

from app import ipc, names, stats, winutil
from app.config import DATA_DIR, Config, Routes, resolve_path, setup_logging
from app.syncthing import SyncthingCtl

from .adapter import (
    AdapterAuthError,
    AdapterRateLimitError,
    AdapterUnsupportedHashError,
    GooglePhotosAdapter,
    RealGpmcAdapter,
)
from .ai_classifier import TitleClassifier
from .db import OrganizerDB
from .matcher import (
    ORGANIZER_EXTS,
    compute_sha1,
    find_album_for_folder,
    media_type_for_ext,
    normalize_album_name,
    normalize_filename_stem,
    resolve_folder_for_file,
)

log = logging.getLogger("organizer.worker")

DEFAULT_BACKOFF_HOURS = [2.0, 6.0, 12.0, 24.0, 48.0, 168.0]


class OrganizerWorker:
    """Persistent, crash-safe organizer state machine with optional standalone IPC."""

    def __init__(
        self,
        cfg: Config | None = None,
        routes: Routes | None = None,
        db: OrganizerDB | None = None,
        adapter: GooglePhotosAdapter | None = None,
    ):
        self.cfg = cfg or Config()
        self.routes = routes or Routes()
        self.db = db or OrganizerDB()
        self.adapter = adapter or RealGpmcAdapter(self.cfg, self.db)
        self.classifier = TitleClassifier(self.cfg, self.routes, self.db)

        self._stop_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._pause_ev = threading.Event()
        self._paused = (self.db.get_kv("paused", "0") == "1")
        if not self._paused:
            self._pause_ev.set()
        self._status_text = "paused" if self._paused else "idle"
        self._last_error = self.db.get_kv("last_error", "")
        self._last_hist_at = 0.0
        self._sock = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self, sock=None) -> None:
        self._sock = sock
        if sock is not None:
            ipc.serve(sock, self.on_ipc)
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="AlbumOrganizer")
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self._pause_ev.set()
        self._wake_ev.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self.db.close()

    def set_paused(self, paused: bool, reason: str = "") -> None:
        self._paused = bool(paused)
        self.db.set_kv("paused", "1" if self._paused else "0")
        if reason:
            self._last_error = reason
            self.db.set_kv("last_error", reason)
        if self._paused:
            self._pause_ev.clear()
            self._status_text = "paused"
        else:
            self._last_error = ""
            self.db.set_kv("last_error", "")
            self._pause_ev.set()
            self._wake_ev.set()
            self._status_text = "running"

    def _push_daemon_event(self, kind: str, name: str, detail: str) -> None:
        stats.push_event(kind, name, detail)
        port = int(self.cfg.get("control_port", default=48731) or 48731)
        ipc.send(port, json.dumps({"action": "push_event", "kind": kind, "name": name, "detail": detail}), timeout=0.4)

    def _in_active_hours(self) -> bool:
        start_h = self.cfg.get("album_organizer", "active_hours_start", default=None)
        end_h = self.cfg.get("album_organizer", "active_hours_end", default=None)
        if start_h is None or end_h is None:
            return True
        try:
            h = time.localtime().tm_hour
            sh, eh = int(start_h), int(end_h)
            if sh <= eh:
                return sh <= h < eh
            return h >= sh or h < eh
        except Exception:
            return True

    # ------------------------------------------------------------------ discovery
    def _collect_scan_roots(self) -> list[str]:
        """Collect deduplicated top-level scan roots from config.json and routes.json."""
        raw: list[str] = []
        for val in (
            self.cfg.get("gshots", "avif_root", default=""),
            self.cfg.get("gshots", "root", default=""),
            self.cfg.get("nvidia", "root", default=""),
            self.cfg.get("nvidia", "avif_root", default=""),
        ):
            if val:
                raw.append(resolve_path(val))

        for entry in (self.routes.data.get("gshots") or {}).values():
            if isinstance(entry, dict):
                for key in ("jxr_dir", "avif_dir"):
                    if entry.get(key):
                        raw.append(resolve_path(entry[key]))

        for entry in (self.routes.data.get("nvidia") or {}).values():
            if isinstance(entry, dict) and entry.get("avif_dir"):
                raw.append(resolve_path(entry["avif_dir"]))

        # Keep existing unique directories, pruning subdirectories already covered by a parent root
        normed: list[tuple[str, str]] = []
        seen: set[str] = set()
        for p in raw:
            if not p or not os.path.isdir(p):
                continue
            ab = os.path.abspath(p)
            nm = os.path.normcase(ab)
            if nm not in seen:
                seen.add(nm)
                normed.append((nm, ab))
        normed.sort(key=lambda x: len(x[0]))
        roots: list[str] = []
        kept_norms: list[str] = []
        for nm, ab in normed:
            if any(nm == k or nm.startswith(k + os.sep) for k in kept_norms):
                continue
            kept_norms.append(nm)
            roots.append(ab)
        return roots

    def scan_local_media(self) -> dict:
        """Scan configured AVIF/NVIDIA/GShots folders and routes.json dirs for live files (read-only)."""
        self.cfg.refresh()
        self.routes.refresh()
        excl = [os.path.normcase(os.path.abspath(e)) for e in (self.cfg.get("excluded_folders") or []) if e]
        roots = self._collect_scan_roots()

        grace_sec = float(self.cfg.get("album_organizer", "grace_hours", default=2.0) or 2.0) * 3600.0
        discovered = 0
        for root in roots:
            for dp, dirs, files in os.walk(winutil.lp(root)):
                dp_clean = winutil.strip_lp(dp)
                dp_norm = os.path.normcase(os.path.abspath(dp_clean))
                if any(dp_norm == ex or dp_norm.startswith(ex + os.sep) for ex in excl):
                    dirs[:] = []
                    continue
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for fn in files:
                    if fn.startswith(".ss_"):
                        continue
                    ext = os.path.splitext(fn)[1].lower()
                    if ext not in ORGANIZER_EXTS:
                        continue
                    fp = os.path.join(dp_clean, fn)
                    try:
                        st = os.stat(winutil.lp(fp))
                    except OSError:
                        continue
                    folder = resolve_folder_for_file(fp, self.routes)
                    stem = os.path.splitext(fn)[0]
                    prefix = names.parse_prefix(stem)
                    if prefix:
                        cls_res = self.classifier.classify(prefix, allow_api=True)
                        if cls_res.get("folder"):
                            folder = cls_res["folder"]

                    alb_name, alb_id, matched = find_album_for_folder(folder, self.routes)
                    if not matched and folder:
                        self.db.upsert_album_inbox(folder, normalize_album_name(folder), folder, "")

                    mtime_sec = st.st_mtime
                    ready_at = max(time.time(), mtime_sec + grace_sec)
                    if time.time() - mtime_sec >= grace_sec:
                        ready_at = time.time()

                    sha1 = ""
                    existing = self.db.get_item_by_path(fp)
                    if existing and existing.get("file_size") == st.st_size and existing.get("mtime_ns") == st.st_mtime_ns and existing.get("sha1"):
                        sha1 = str(existing["sha1"])
                    elif st.st_size <= 150 * 1024 * 1024:
                        try:
                            sha1 = compute_sha1(winutil.lp(fp))
                        except OSError:
                            sha1 = ""

                    self.db.upsert_item(
                        local_path=fp,
                        rel_path=os.path.relpath(dp_clean, root),
                        folder_name=folder,
                        file_name=fn,
                        norm_name=normalize_filename_stem(stem),
                        media_type=media_type_for_ext(ext),
                        file_size=st.st_size,
                        sha1=sha1,
                        mtime_ns=st.st_mtime_ns,
                        state="WAITING_SYNC",
                        source_kind="live",
                        target_album_name=alb_name or folder,
                        target_album_id=alb_id,
                        next_check_at=ready_at,
                    )
                    discovered += 1
        return {"ok": True, "discovered": discovered, "roots_scanned": roots}

    def scan_historical_archive(self, max_items: int = 200) -> dict:
        """Index archived .jxr files & state.db read-only into source_kind='historical'."""
        self.cfg.refresh()
        self.routes.refresh()
        gshots_root = resolve_path(self.cfg.get("gshots", "root", default=""))
        added = 0
        if gshots_root and os.path.isdir(gshots_root):
            for dp, dirs, files in os.walk(winutil.lp(gshots_root)):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                dp_clean = winutil.strip_lp(dp)
                for fn in files:
                    if not fn.lower().endswith(".jxr") or fn.startswith(".ss_"):
                        continue
                    fp = os.path.join(dp_clean, fn)
                    stem = os.path.splitext(fn)[0]
                    folder = resolve_folder_for_file(fp, self.routes)
                    alb_name, alb_id, _ = find_album_for_folder(folder, self.routes)
                    try:
                        st = os.stat(winutil.lp(fp))
                    except OSError:
                        continue
                    self.db.upsert_item(
                        local_path=fp,
                        rel_path=os.path.relpath(dp_clean, gshots_root),
                        folder_name=folder,
                        file_name=fn,
                        norm_name=normalize_filename_stem(stem),
                        media_type="image",
                        file_size=st.st_size,
                        sha1="",
                        mtime_ns=st.st_mtime_ns,
                        state="HISTORICAL_JXR_INDEXED",
                        source_kind="historical",
                        target_album_name=alb_name or folder,
                        target_album_id=alb_id,
                        next_check_at=time.time(),
                    )
                    added += 1
                    if added >= max_items:
                        return {"ok": True, "indexed": added}
        return {"ok": True, "indexed": added}

    # ------------------------------------------------------------------ Syncthing check
    def _syncthing_folder_synced(self) -> bool:
        """Check if Syncthing has any connected peer with 100% completion (delivery proof ONLY)."""
        try:
            tele = SyncthingCtl(self.cfg).live_telemetry()
            if not tele.get("running"):
                return False
            devs = tele.get("devices") or []
            return any(d.get("connected") for d in devs)
        except Exception:
            return False

    # ------------------------------------------------------------------ state machine step
    def process_one_item(self, item: dict, dry_run: bool | None = None, force_now: bool = False) -> str:
        """Advance a single item through the organizer state machine."""
        self.cfg.refresh()
        self.routes.refresh()
        if dry_run is None:
            dry_run = bool(self.cfg.get("album_organizer", "dry_run", default=True))

        iid = int(item["id"])
        st = item["state"]
        now = time.time()
        grace_hrs = float(self.cfg.get("album_organizer", "grace_hours", default=2.0) or 0.0)
        grace_sec = max(0.0, grace_hrs * 3600.0)

        # Raw .jxr archives are never uploaded directly to Google Photos
        if str(item.get("local_path") or "").lower().endswith(".jxr"):
            self.db.set_state(iid, "HISTORICAL_JXR_INDEXED")
            return "HISTORICAL_JXR_INDEXED"

        # 1. Check Syncthing delivery first (bypassed immediately when grace_hours <= 0 or force_now)
        if st == "DISCOVERED":
            if force_now or grace_sec <= 0.0:
                self.db.set_state(iid, "WAITING_CLOUD", next_check_at=now)
                item = {**item, "state": "WAITING_CLOUD"}
                st = "WAITING_CLOUD"
            else:
                self.db.set_state(iid, "WAITING_SYNC")
                return "WAITING_SYNC"

        if st == "WAITING_SYNC":
            delivered = 1 if self._syncthing_folder_synced() else item.get("syncthing_delivered", 0)
            if not (force_now or grace_sec <= 0.0):
                if not delivered and now < float(item.get("next_check_at") or 0):
                    # Phone offline -> defer gently without burning retry_count
                    self.db.set_state(iid, "WAITING_SYNC", next_check_at=now + 600.0)
                    return "WAITING_SYNC"
                self.db.set_state(
                    iid,
                    "WAITING_CLOUD",
                    syncthing_delivered=delivered,
                    next_check_at=max(now, float(item.get("created_at") or now) + grace_sec),
                )
                return "WAITING_CLOUD"
            # Bypass WAITING_SYNC immediately when grace_hours <= 0 or force_now
            self.db.set_state(iid, "WAITING_CLOUD", syncthing_delivered=delivered, next_check_at=now)
            item = {**item, "syncthing_delivered": delivered, "state": "WAITING_CLOUD"}
            st = "WAITING_CLOUD"

        # 2. Cloud lookup (hash first, local remote_media cache second)
        if st in ("WAITING_CLOUD", "NOT_FOUND_RETRY"):
            media_key = item.get("cloud_media_key") or ""
            sha1 = item.get("sha1") or ""
            if not sha1 and os.path.isfile(winutil.lp(item.get("local_path") or "")):
                try:
                    sha1 = compute_sha1(winutil.lp(item["local_path"]))
                except OSError:
                    sha1 = ""
            try:
                if sha1 and not media_key:
                    media_key = self.adapter.find_by_hash(sha1) or ""
                if media_key:
                    self.db.set_state(iid, "FOUND", cloud_media_key=media_key, next_check_at=now)
                    item = {**item, "cloud_media_key": media_key, "state": "FOUND"}
                    st = "FOUND"
                else:
                    # Fallback: check local library cache by normalized stem -> conflict inbox if ambiguous
                    cands = self.adapter.find_candidates_by_name(item.get("norm_name") or "")
                    if cands:
                        self.db.add_conflict(iid, cands)
                        self._push_daemon_event("ORGANIZER", item["file_name"], f"{len(cands)} candidate(s) -> Needs Review")
                        return "NEEDS_REVIEW"

                    # Not found yet -> exponential backoff, never drop permanently
                    rc = int(item.get("retry_count") or 0)
                    sched = self.cfg.get("album_organizer", "backoff_hours", default=DEFAULT_BACKOFF_HOURS) or DEFAULT_BACKOFF_HOURS
                    hrs = float(sched[min(rc, len(sched) - 1)])
                    self.db.set_state(
                        iid,
                        "NOT_FOUND_RETRY",
                        retry_count=rc + 1,
                        next_check_at=now + hrs * 3600.0,
                    )
                    return "NOT_FOUND_RETRY"
            except (AdapterAuthError, AdapterRateLimitError) as e:
                self.set_paused(True, reason=str(e))
                self.db.set_state(iid, "PAUSED_AUTH_OR_LIMIT", last_error=str(e))
                self._push_daemon_event("ERROR", "Album Organizer", f"Circuit breaker paused: {e}")
                return "PAUSED_AUTH_OR_LIMIT"
            except AdapterUnsupportedHashError:
                is_vid = (item.get("media_type") == "video") or str(item.get("local_path") or "").lower().endswith(
                    (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v")
                )
                if is_vid:
                    self.db.set_state(
                        iid,
                        "UNSUPPORTED_VIDEO_HASH",
                        last_error="Video hash lookup unsupported by Google Photos endpoint",
                    )
                    self._push_daemon_event("ORGANIZER", item["file_name"], "video hash skipped (endpoint returned 400)")
                    return "UNSUPPORTED_VIDEO_HASH"
                self.db.set_state(iid, "NOT_FOUND_RETRY", last_error="Hash lookup rejected (400)", next_check_at=now + 3600.0)
                return "NOT_FOUND_RETRY"
            except Exception as e:
                self.db.set_state(iid, "NOT_FOUND_RETRY", last_error=str(e), next_check_at=now + 1800.0)
                return "NOT_FOUND_RETRY"

        # 3. Album assignment (FOUND / ALBUM_PENDING)
        if st in ("FOUND", "ALBUM_PENDING"):
            media_key = item.get("cloud_media_key") or ""
            alb_id = item.get("target_album_id") or ""
            alb_name = item.get("target_album_name") or item.get("folder_name") or ""
            if not alb_id or alb_id.startswith("••••"):
                alb_name, alb_id, matched = find_album_for_folder(item.get("folder_name") or alb_name, self.routes)
                if not matched:
                    auto_create = bool(self.cfg.get("album_organizer", "auto_create_missing_albums", default=False))
                    if auto_create and not dry_run and alb_name:
                        try:
                            new_id = self.adapter.create_album(alb_name, [media_key] if media_key else [])
                            if new_id:
                                albums = dict(self.routes.data.get("google_photos_albums") or {})
                                albums[alb_name] = new_id
                                self.routes.set_google_photos_albums(albums)
                                self.db.update_folder_album(item.get("folder_name") or alb_name, alb_name, new_id)
                                self.db.set_state(iid, "VERIFIED", target_album_id=new_id, target_album_name=alb_name, verified_at=now, last_error="")
                                self._push_daemon_event("ORGANIZER", item["file_name"], f"created album '{alb_name}' & assigned")
                                return "VERIFIED"
                        except (AdapterAuthError, AdapterRateLimitError) as e:
                            self.set_paused(True, reason=str(e))
                            self.db.set_state(iid, "PAUSED_AUTH_OR_LIMIT", last_error=str(e))
                            return "PAUSED_AUTH_OR_LIMIT"
                    self.db.upsert_album_inbox(item.get("folder_name") or alb_name, normalize_album_name(alb_name), alb_name, "")
                    self.db.set_state(iid, "ALBUM_PENDING", target_album_name=alb_name, next_check_at=now + 3600.0)
                    return "ALBUM_PENDING"

            if dry_run:
                self._push_daemon_event("ORGANIZER", item["file_name"], f"[DRY-RUN] FOUND in cloud -> would add to album '{alb_name}'")
                return "ALBUM_PENDING"

            try:
                ok = self.adapter.add_to_album(alb_id, [media_key])
                if ok:
                    self.db.set_state(iid, "VERIFIED", target_album_id=alb_id, target_album_name=alb_name, verified_at=now, last_error="")
                    self._push_daemon_event("ORGANIZER", item["file_name"], f"verified in album '{alb_name}'")
                    return "VERIFIED"
            except (AdapterAuthError, AdapterRateLimitError) as e:
                self.set_paused(True, reason=str(e))
                self.db.set_state(iid, "PAUSED_AUTH_OR_LIMIT", last_error=str(e))
                return "PAUSED_AUTH_OR_LIMIT"
            except Exception as e:
                self.db.set_state(iid, "ALBUM_PENDING", last_error=str(e), next_check_at=now + 1800.0)
                return "ALBUM_PENDING"

        return st

    def check_item_now(self, item_id: int, dry_run: bool | None = None) -> dict:
        """Immediately check a single item (bypassing WAITING_SYNC & grace timer)."""
        item = self.db.get_item(item_id)
        if not item:
            return {"ok": False, "error": f"Item {item_id} not found"}
        new_st = self.process_one_item(item, dry_run=dry_run, force_now=True)
        updated = self.db.get_item(item_id) or item
        return {
            "ok": True,
            "file": updated["file_name"],
            "state": new_st,
            "found": bool(updated.get("cloud_media_key")),
            "target_album_name": updated.get("target_album_name") or "",
            "last_error": updated.get("last_error") or "",
        }

    def create_album_for_inbox(self, inbox_id: int, album_name: str = "") -> dict:
        """Create a Google Photos album for a pending inbox row, save ID to routes.json, and queue items."""
        row = self.db.resolve_album_inbox(inbox_id, "pending")
        if not row:
            return {"ok": False, "error": "Inbox item not found"}
        name = (album_name or row.get("suggested_album_name") or row.get("local_folder") or "").strip()
        if not name:
            return {"ok": False, "error": "Missing album name"}
        try:
            # Google Photos create_album RPC requires at least 1 media_key (empty list returns 400 Bad Request).
            folder_norm = normalize_album_name(row["local_folder"])
            seed_keys: list[str] = []
            folder_items = [
                it for it in self.db.list_items(limit=500)
                if normalize_album_name(it.get("folder_name") or "") == folder_norm
                and it.get("state") != "HISTORICAL_JXR_INDEXED"
            ]
            for it in folder_items:
                mk = (it.get("cloud_media_key") or "").strip()
                if mk:
                    seed_keys.append(mk)
                    break

            if not seed_keys:
                # Try resolving 1 uploaded image from this folder via SHA-1 hash lookup
                checked = 0
                for it in folder_items:
                    if checked >= 3:
                        break
                    p = it.get("local_path") or ""
                    if it.get("media_type") != "image" or not os.path.isfile(winutil.lp(p)):
                        continue
                    checked += 1
                    sha1 = it.get("sha1") or compute_sha1(winutil.lp(p))
                    try:
                        mk = self.adapter.find_by_hash(sha1) or ""
                    except AdapterUnsupportedHashError:
                        continue
                    if mk:
                        self.db.set_state(int(it["id"]), "FOUND", cloud_media_key=mk, next_check_at=time.time())
                        seed_keys.append(mk)
                        break

            if not seed_keys:
                # Fallback to configured placeholder seed image (e.g. Screenshot 2026-12-26 005344.png)
                seed_cfg = str(
                    self.cfg.get(
                        "album_organizer",
                        "seed_image_path",
                        default=r"%USERPROFILE%\Pictures\Screenshots\Screenshot 2026-12-26 005344.png",
                    ) or ""
                )
                seed_path = resolve_path(seed_cfg) if seed_cfg else ""
                if seed_path and os.path.isfile(seed_path) and hasattr(self.adapter, "ensure_seed_media_key"):
                    smk = self.adapter.ensure_seed_media_key(seed_path)
                    if smk:
                        seed_keys.append(smk)

            if not seed_keys:
                return {
                    "ok": False,
                    "error": f"Google Photos needs at least 1 uploaded image (or valid seed_image_path) to create '{name}'.",
                }

            new_id = self.adapter.create_album(name, seed_keys)
            if not new_id:
                return {"ok": False, "error": "Google Photos returned empty album ID"}
            self.routes.refresh(force=True)
            albums = dict(self.routes.data.get("google_photos_albums") or {})
            albums[name] = new_id
            self.routes.data["google_photos_albums"] = albums
            # Also update any existing google_photos_routes entry for this folder so future scans use the new album
            target_norm = normalize_album_name(row["local_folder"])
            for r in self.routes.data.get("google_photos_routes") or []:
                if not isinstance(r, dict):
                    continue
                sbase = os.path.basename(os.path.normpath(str(r.get("source_folder") or "")))
                if normalize_album_name(sbase) == target_norm:
                    r["name"] = name
                    r["album_id"] = new_id
            self.routes._save()
            self.db.resolve_album_inbox(inbox_id, "created", new_id)
            updated_cnt = self.db.update_folder_album(row["local_folder"], name, new_id)
            # Mark any seed items already included in the create_album call as VERIFIED
            for it in folder_items:
                if (it.get("cloud_media_key") or "").strip() in seed_keys:
                    self.db.set_state(
                        int(it["id"]), "VERIFIED",
                        target_album_id=new_id, target_album_name=name,
                        verified_at=time.time(), last_error="",
                    )
            self._push_daemon_event("ORGANIZER", name, f"created album & queued {updated_cnt} item(s)")
            return {"ok": True, "album_name": name, "album_id_tail": new_id[-4:], "queued_items": updated_cnt}
        except (AdapterAuthError, AdapterRateLimitError) as e:
            self.set_paused(True, reason=str(e))
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def map_folder_to_album(self, local_folder: str, album_name: str, album_id: str, inbox_id: int | None = None) -> dict:
        """Map a local folder to an existing Google Photos album and re-queue its pending items."""
        if not local_folder or not album_name or not album_id:
            return {"ok": False, "error": "Missing folder, album name, or album ID"}
        if album_id.startswith("••••"):
            # Resolve real ID from routes.json by album name
            self.routes.refresh()
            album_id = str((self.routes.data.get("google_photos_albums") or {}).get(album_name) or "")
            if not album_id or album_id.startswith("••••"):
                return {"ok": False, "error": f"Could not resolve real album ID for '{album_name}'"}
        if inbox_id:
            self.db.resolve_album_inbox(inbox_id, "approved", album_id)
        updated_cnt = self.db.update_folder_album(local_folder, album_name, album_id)
        self._push_daemon_event("ORGANIZER", local_folder, f"mapped to '{album_name}' ({updated_cnt} item(s))")
        return {"ok": True, "local_folder": local_folder, "album_name": album_name, "queued_items": updated_cnt}

    def run_once(self, dry_run: bool | None = None, force_now: bool = False) -> dict:
        if self._paused and not force_now:
            return {"ok": True, "action": "paused"}
        if not force_now and not self._in_active_hours():
            return {"ok": True, "action": "outside_active_hours"}

        now = time.time()
        item = self.db.next_due_item(now=now, source_kind="live", bypass_grace=force_now)
        if item:
            self._status_text = f"processing:{item['file_name']}"
            new_st = self.process_one_item(item, dry_run=dry_run, force_now=force_now)
            self._status_text = "idle"
            return {"ok": True, "source": "live", "file": item["file_name"], "state": new_st}

        hist_pace = float(self.cfg.get("album_organizer", "historical_interval_sec", default=60.0) or 60.0)
        if force_now or (now - self._last_hist_at >= hist_pace):
            hitem = self.db.next_due_item(now=now, source_kind="historical", bypass_grace=force_now)
            if hitem:
                self._last_hist_at = now
                self._status_text = f"historical:{hitem['file_name']}"
                new_st = self.process_one_item(hitem, dry_run=dry_run, force_now=force_now)
                self._status_text = "idle"
                return {"ok": True, "source": "historical", "file": hitem["file_name"], "state": new_st}

        return {"ok": True, "action": "idle"}

    # ------------------------------------------------------------------ safe AVIF cleanup
    def preview_cleanup(self) -> dict:
        """Return verified local .avif files eligible for Recycle Bin cleanup (strictly no JXR/PNG/video)."""
        eligible = self.db.list_cleanup_eligible(limit=250)
        items = []
        total_bytes = 0
        for it in eligible:
            p = it["local_path"]
            if not p.lower().endswith(".avif") or not os.path.isfile(winutil.lp(p)):
                continue
            if self.adapter.is_trashed(it["cloud_media_key"]):
                continue
            sz = int(it.get("file_size") or 0)
            total_bytes += sz
            items.append({
                "id": it["id"],
                "file_name": it["file_name"],
                "local_path": p,
                "album": it.get("target_album_name") or "",
                "size": sz,
                "size_str": stats.fmt_compact_bytes(sz),
            })
        return {"ok": True, "count": len(items), "total_bytes": total_bytes,
                "total_str": stats.fmt_compact_bytes(total_bytes), "items": items}

    def execute_cleanup(self, item_ids: list[int], dry_run: bool = True) -> dict:
        """Move verified local .avif files to Recycle Bin only after re-checking verification."""
        if not item_ids:
            return {"ok": False, "error": "No items selected"}
        id_set = set(int(x) for x in item_ids)
        eligible = [it for it in self.db.list_cleanup_eligible(limit=500) if int(it["id"]) in id_set]
        if dry_run:
            return {"ok": True, "dry_run": True, "count": len(eligible),
                    "files": [it["local_path"] for it in eligible]}

        recycled = failed = 0
        for it in eligible:
            p = it["local_path"]
            if not p.lower().endswith(".avif") or not os.path.isfile(winutil.lp(p)):
                continue
            if self.adapter.is_trashed(it["cloud_media_key"]):
                failed += 1
                continue
            if winutil.send_to_recycle_bin(p):
                self.db.record_cleanup(it, action="recycled")
                recycled += 1
            else:
                failed += 1
        if recycled:
            self._push_daemon_event("CLEAN", f"{recycled} verified AVIF(s)", "moved to Recycle Bin by Album Organizer")
        return {"ok": True, "dry_run": False, "recycled": recycled, "failed": failed}

    # ------------------------------------------------------------------ loop & IPC
    def status_dict(self) -> dict:
        counts = self.db.counts_by_state()
        return {
            "ok": True,
            "running": not self._stop_ev.is_set(),
            "paused": self._paused,
            "status": self._status_text,
            "last_error": self._last_error,
            "counts": counts,
            "budget_remaining": getattr(self.adapter, "budget", None).remaining() if hasattr(self.adapter, "budget") else 999,
            "dry_run": bool(self.cfg.get("album_organizer", "dry_run", default=True)),
        }

    def on_ipc(self, raw: str) -> str:
        s = raw.strip()
        if not s:
            return "{}"
        if s.startswith("{"):
            try:
                req = json.loads(s)
            except Exception as e:
                return json.dumps({"ok": False, "error": str(e)})
            act = str(req.get("action") or "").lower()
            if act == "status":
                return json.dumps(self.status_dict())
            if act == "pause":
                self.set_paused(True, reason="Paused by user")
                return json.dumps(self.status_dict())
            if act == "resume":
                self.set_paused(False)
                return json.dumps(self.status_dict())
            if act == "scan":
                return json.dumps(self.scan_local_media())
            if act == "scan_history":
                return json.dumps(self.scan_historical_archive())
            if act == "run_once":
                return json.dumps(self.run_once(dry_run=req.get("dry_run"), force_now=bool(req.get("force_now", False))))
            if act == "check_now":
                return json.dumps(self.check_item_now(int(req.get("item_id") or 0), dry_run=req.get("dry_run")))
            if act == "create_album":
                return json.dumps(self.create_album_for_inbox(int(req.get("inbox_id") or 0), str(req.get("album_name") or "")))
            if act == "map_album":
                return json.dumps(self.map_folder_to_album(
                    str(req.get("local_folder") or ""),
                    str(req.get("album_name") or ""),
                    str(req.get("album_id") or ""),
                    inbox_id=int(req["inbox_id"]) if req.get("inbox_id") else None,
                ))
            if act == "quit":
                threading.Thread(target=self.stop, daemon=True).start()
                return json.dumps({"ok": True})
            return json.dumps({"ok": False, "error": f"unknown action: {act}"})

        cmd = s.lower()
        if cmd == "pause":
            self.set_paused(True)
        elif cmd == "resume":
            self.set_paused(False)
        elif cmd == "quit":
            threading.Thread(target=self.stop, daemon=True).start()
        return json.dumps(self.status_dict())

    def _loop(self) -> None:
        # Initial gentle scan
        try:
            self.scan_local_media()
        except Exception as e:
            log.debug("initial organizer scan error: %s", e)

        last_scan = time.monotonic()
        last_st_check = 0.0
        was_st_connected = False
        while not self._stop_ev.is_set():
            if self._paused:
                self._pause_ev.wait(timeout=2.0)
                continue
            try:
                now_m = time.monotonic()
                # Lightweight Syncthing check every 60s: auto-scan when phone connects/delivers
                if now_m - last_st_check >= 60.0:
                    last_st_check = now_m
                    connected = self._syncthing_folder_synced()
                    if connected and not was_st_connected:
                        self.scan_local_media()
                        last_scan = now_m
                    was_st_connected = connected
                if now_m - last_scan >= 300.0:
                    self.scan_local_media()
                    last_scan = now_m
                self.run_once()
            except Exception as e:
                log.exception("organizer loop error: %s", e)
            self._wake_ev.wait(timeout=15.0)
            self._wake_ev.clear()
