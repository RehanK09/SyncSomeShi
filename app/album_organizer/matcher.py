"""Filename normalization, SHA-1 hashing, route matching, and semantic album matching."""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from pathlib import Path

from app import names
from app.config import Routes

IMAGE_EXTS = {".avif", ".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
ORGANIZER_EXTS = IMAGE_EXTS | VIDEO_EXTS

_COLLISION_RE = re.compile(r"\s*\(\d+\)\s*$")
_MULTI_WS_RE = re.compile(r"[\r\n\t]+|\s{2,}")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def media_type_for_ext(ext: str) -> str:
    e = ext.lower()
    if e in VIDEO_EXTS:
        return "video"
    if e in IMAGE_EXTS:
        return "image"
    return "other"


def normalize_filename_stem(stem: str) -> str:
    """Normalize Game Bar / NVIDIA filename stems for reliable matching without losing identity."""
    s = unicodedata.normalize("NFKC", stem or "")
    s = _MULTI_WS_RE.sub(" ", s).strip()
    s = _COLLISION_RE.sub("", s).strip()
    return s


def normalize_album_name(name: str) -> str:
    """Normalize folder/album names so 'DARK SOULS™_ REMASTERED' matches 'Dark Souls Remastered'."""
    s = (name or "").replace("™", "").replace("®", "").replace("©", "")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    s = _NON_ALNUM_RE.sub(" ", s.lower()).strip()
    return " ".join(s.split())


def compute_sha1(path: str | Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def resolve_folder_for_file(file_path: str, routes: Routes) -> str:
    """Resolve canonical local folder name using existing deterministic routes.json rules."""
    stem = os.path.splitext(os.path.basename(file_path))[0]
    norm_stem = normalize_filename_stem(stem)
    prefix = names.parse_prefix(norm_stem) or names.parse_prefix(stem)
    parent = os.path.basename(os.path.dirname(file_path))

    routes.refresh()
    pat = routes.find_pattern(prefix or norm_stem) or routes.find_pattern(stem)
    if pat:
        return names.safe_folder(pat.get("folder") or (prefix or parent))

    if prefix:
        gshots = routes.data.get("gshots", {})
        if prefix in gshots:
            jdir = gshots[prefix].get("jxr_dir") or gshots[prefix].get("avif_dir")
            if jdir:
                return os.path.basename(os.path.normpath(jdir))
            return names.safe_folder(prefix)

    return parent or names.safe_folder(prefix or norm_stem)


def _is_real_album_id(aid: str) -> bool:
    s = (aid or "").strip()
    return bool(s) and not s.startswith("••••")


def find_album_for_folder(folder_name: str, routes: Routes) -> tuple[str, str, bool]:
    """Return (album_name, album_id, exact_or_normalized_match) from routes.json."""
    routes.refresh()
    albums = {k: v for k, v in (routes.data.get("google_photos_albums") or {}).items() if _is_real_album_id(v)}
    if not folder_name:
        return "", "", False

    # 1. Exact key match
    if folder_name in albums:
        return folder_name, albums[folder_name], True

    # 2. Normalized semantic match (e.g. DARK SOULS™_ REMASTERED == Dark Souls Remastered)
    target_norm = normalize_album_name(folder_name)
    for k, aid in albums.items():
        if normalize_album_name(k) == target_norm:
            return k, aid, True

    # 3. Check google_photos_routes by name or matching source folder basename
    for r in routes.google_photos_routes():
        if not isinstance(r, dict):
            continue
        rname = str(r.get("name") or "")
        sbase = os.path.basename(os.path.normpath(str(r.get("source_folder") or "")))
        if normalize_album_name(rname) == target_norm or normalize_album_name(sbase) == target_norm:
            raw_aid = str(r.get("album_id") or "")
            if _is_real_album_id(raw_aid):
                return rname or folder_name, raw_aid, True
            # Fallback to real ID in google_photos_albums by route name
            if rname in albums:
                return rname, albums[rname], True

    return folder_name, "", False
