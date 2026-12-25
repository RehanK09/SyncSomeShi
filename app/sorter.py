"""OPTIONAL GShots sorter.

Delete this file (or set "gshots": {"sort": false} in config.json) and the app simply stops
moving files; everything else keeps working. The engine imports this lazily.

It only ever *moves* (rename on the same drive = no data is read or written) and never copies
JXR/PNG to another drive unless YOU point a route's jxr_dir at one.

Every move is recorded in data/undo_log.json so you can undo the last batch from the tray.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

from . import winutil

log = logging.getLogger("sorter")

# Shared undo log — written alongside state.db
_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_UNDO_LOG = _DATA_DIR / "undo_log.json"
_MAX_BATCHES = 20  # keep last 20 batches in history

# Current batch accumulates moves until engine is stopped/flushed
_current_batch_id: str = ""
_current_batch: list[dict] = []


def new_batch() -> str:
    """Start a fresh undo batch. Called when the engine starts."""
    global _current_batch_id, _current_batch
    _current_batch_id = str(uuid.uuid4())[:8]
    _current_batch = []
    return _current_batch_id


def flush_batch() -> None:
    """Persist the current batch to undo_log.json."""
    global _current_batch
    if not _current_batch:
        return
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        existing: list = []
        if _UNDO_LOG.is_file():
            existing = json.loads(_UNDO_LOG.read_text(encoding="utf-8"))
        existing.append({
            "batch_id": _current_batch_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ops": list(_current_batch),
        })
        # Keep only last N batches
        existing = existing[-_MAX_BATCHES:]
        _UNDO_LOG.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("Could not write undo log: %s", e)
    _current_batch = []


def _record(op: str, src: str, dst: str) -> None:
    _current_batch.append({
        "op": op,
        "src": src,
        "dst": dst,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def _unique(path: str) -> str:
    base, ext = os.path.splitext(path)
    n = 2
    while winutil.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"


def move_into(src: str, dest_dir: str) -> str:
    """Move src into dest_dir (created if missing). Returns the new path.

    Raises OSError if the file is locked (caller retries later)."""
    winutil.makedirs(dest_dir)
    dst = os.path.join(dest_dir, os.path.basename(src))
    if winutil.same_dir(os.path.dirname(src), dest_dir):
        return src
    if winutil.exists(dst):
        dst = _unique(dst)
    st = os.stat(winutil.lp(src))
    if os.stat(winutil.lp(dest_dir)).st_dev == st.st_dev:
        os.rename(winutil.lp(src), winutil.lp(dst))
    else:  # user routed to another drive: copy + delete, keep timestamps
        shutil.copyfile(winutil.lp(src), winutil.lp(dst))
        winutil.apply_times(dst, st)
        os.remove(winutil.lp(src))
    _record("move", src, dst)
    log.info("moved %s -> %s", os.path.basename(src), dest_dir)
    return dst

