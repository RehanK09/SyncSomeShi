"""Cached, privacy-safe Gemini title classifier (deterministic rules first, AI last)."""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request

from app import names
from app.config import Config, Routes

from .db import OrganizerDB

log = logging.getLogger("organizer.ai")

PROMPT_VERSION = "v1"
_LOCAL_BROWSER_KEYWORDS = (
    "firefox developer edition",
    "mozilla firefox",
    "google chrome",
    "brave",
    "microsoft edge",
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s]+")


def sanitize_title_for_ai(raw_title: str) -> str:
    """Strip any accidental emails or local paths before sending a title to Gemini."""
    s = _PATH_RE.sub("<path>", raw_title or "")
    s = _EMAIL_RE.sub("<email>", s)
    return " ".join(s.split())[:180]


def is_local_browser_title(title: str) -> str | None:
    """Resolve browser tab titles 100% locally so search queries never leave the PC."""
    low = (title or "").lower()
    for kw in _LOCAL_BROWSER_KEYWORDS:
        if kw in low:
            # Canonical clean name
            if "firefox developer" in kw:
                return "Firefox Developer Edition"
            if "firefox" in kw:
                return "Firefox"
            if "chrome" in kw:
                return "Google Chrome"
            if "brave" in kw:
                return "Brave"
            if "edge" in kw:
                return "Microsoft Edge"
    return None


class TitleClassifier:
    """Deterministic-first title classifier backed by OrganizerDB.ai_title_cache."""

    def __init__(self, cfg: Config, routes: Routes, db: OrganizerDB):
        self.cfg = cfg
        self.routes = routes
        self.db = db

    def _ai_used_today(self) -> int:
        day = time.strftime("%Y-%m-%d")
        if self.db.get_kv("ai_budget_day", "") != day:
            return 0
        return int(self.db.get_kv("ai_budget_used", "0") or 0)

    def _consume_ai_budget(self) -> bool:
        day = time.strftime("%Y-%m-%d")
        if self.db.get_kv("ai_budget_day", "") != day:
            self.db.set_kv("ai_budget_day", day)
            self.db.set_kv("ai_budget_used", "0")
        used = int(self.db.get_kv("ai_budget_used", "0") or 0)
        limit = int(self.cfg.get("album_organizer", "ai_daily_budget", default=30) or 30)
        if used >= limit:
            return False
        self.db.set_kv("ai_budget_used", str(used + 1))
        return True

    def classify(self, raw_title: str, allow_api: bool = True) -> dict:
        """Resolve a window/filename prefix -> {folder, source, needs_review, confidence, reason}."""
        title = (raw_title or "").strip()
        if not title:
            return {"folder": "_", "source": "fallback", "needs_review": False, "confidence": 1.0, "reason": "empty"}

        # 1. Local browser privacy rule (never sent to Gemini)
        br = is_local_browser_title(title)
        if br:
            return {"folder": br, "source": "local_browser", "needs_review": False, "confidence": 1.0, "reason": "browser rule"}

        # 2. Deterministic routes.json patterns & existing gshots keys
        self.routes.refresh()
        pat = self.routes.find_pattern(title)
        if pat:
            return {
                "folder": names.safe_folder(pat.get("folder") or title),
                "source": "routes_pattern",
                "needs_review": False,
                "confidence": 1.0,
                "reason": "matched routes.json pattern",
            }
        if title in (self.routes.data.get("gshots") or {}):
            return {"folder": names.safe_folder(title), "source": "routes_gshots", "needs_review": False, "confidence": 1.0, "reason": "known gshots key"}

        # 3. Persistent AI cache (user overrides win forever)
        norm_key = " ".join(title.lower().split())
        cached = self.db.get_ai_title(norm_key)
        if cached:
            st = cached.get("status")
            if st in ("approved", "keep_raw"):
                chosen = cached.get("user_folder") or cached.get("suggested_folder") or title
                if st == "keep_raw":
                    chosen = names.safe_folder(title)
                return {
                    "folder": chosen,
                    "source": f"cache_{st}",
                    "needs_review": False,
                    "confidence": float(cached.get("confidence") or 1.0),
                    "reason": cached.get("reason") or "cached decision",
                }
            if st == "pending":
                return {
                    "folder": names.safe_folder(title),
                    "source": "cache_pending",
                    "needs_review": True,
                    "confidence": float(cached.get("confidence") or 0.5),
                    "reason": "awaiting user approval in New Title Inbox",
                }

        # 4. Call Gemini API ONLY if enabled, key is present, budget remains, and title looks ambiguous
        api_key = str(self.cfg.get("album_organizer", "gemini_api_key", default="") or "").strip()
        if not allow_api or not api_key or not self._consume_ai_budget():
            return {
                "folder": names.safe_folder(title),
                "source": "deterministic_fallback",
                "needs_review": False,
                "confidence": 0.6,
                "reason": "AI skipped (disabled, no key, or daily budget reached)",
            }

        return self._query_gemini(title, norm_key, api_key)

    def _query_gemini(self, raw_title: str, norm_key: str, api_key: str) -> dict:
        model = str(self.cfg.get("album_organizer", "gemini_model", default="gemini-2.5-flash-lite") or "gemini-2.5-flash-lite")
        known_folders = sorted(list((self.routes.data.get("gshots") or {}).keys()))[:40]
        clean_title = sanitize_title_for_ai(raw_title)

        prompt = (
            "You normalize Windows screenshot window titles into clean canonical game or app folder names.\n"
            f"Known folders sample: {json.dumps(known_folders, ensure_ascii=False)}\n"
            f"Raw title: {json.dumps(clean_title, ensure_ascii=False)}\n"
            'Return ONLY valid JSON: {"canonical_name": "...", "contains_rule": "...", "confidence": 0.0, "reason": "..."}'
        )
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }).encode("utf-8")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            txt = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(txt)
            sug = names.safe_folder(str(parsed.get("canonical_name") or raw_title))
            rule_txt = str(parsed.get("contains_rule") or sug)
            conf = float(parsed.get("confidence") or 0.7)
            reason = str(parsed.get("reason") or "Gemini suggestion")
            self.db.upsert_ai_title(
                norm_title=norm_key,
                raw_title=clean_title,
                suggested_folder=sug,
                suggested_rule={"enabled": True, "contains": rule_txt, "folder": sug},
                confidence=conf,
                reason=reason,
                status="pending",
                model=model,
                prompt_version=PROMPT_VERSION,
            )
            return {"folder": names.safe_folder(raw_title), "source": "gemini_queued", "needs_review": True, "confidence": conf, "reason": reason}
        except (urllib.error.URLError, KeyError, ValueError, TimeoutError) as e:
            log.warning("Gemini classify failed cleanly (fallback to raw): %s", e)
            return {"folder": names.safe_folder(raw_title), "source": "ai_error_fallback", "needs_review": False, "confidence": 0.5, "reason": str(e)}
