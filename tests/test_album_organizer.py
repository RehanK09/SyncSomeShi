"""Isolated tests for app.album_organizer using FakeGpmcAdapter (never touches real Google accounts)."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from app.album_organizer.adapter import FakeGpmcAdapter
from app.album_organizer.ai_classifier import TitleClassifier, is_local_browser_title
from app.album_organizer.db import OrganizerDB
from app.album_organizer.matcher import compute_sha1, find_album_for_folder, normalize_album_name
from app.album_organizer.worker import OrganizerWorker
from app.config import Config, Routes


class TestAlbumOrganizer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = OrganizerDB(self.root / "organizer.db")
        self.cfg = Config()
        self.cfg.data["album_organizer"] = {
            **self.cfg.data.get("album_organizer", {}),
            "enabled": True,
            "dry_run": False,
            "cleanup_enabled": False,
            "grace_hours": 0.0,
        }
        self.routes = Routes()
        self.routes.data = {
            "patterns": [{"enabled": True, "contains": "Minecraft", "folder": "Minecraft"}],
            "gshots": {"Minecraft": {"jxr_dir": "", "avif_dir": ""}},
            "nvidia": {},
            "google_photos_albums": {"Dark Souls Remastered": "alb_ds_1", "Minecraft": "alb_mc_1"},
            "google_photos_routes": [],
        }
        self.adapter = FakeGpmcAdapter()
        self.worker = OrganizerWorker(cfg=self.cfg, routes=self.routes, db=self.db, adapter=self.adapter)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_semantic_album_match(self):
        self.assertEqual(normalize_album_name("DARK SOULS™_ REMASTERED"), "dark souls remastered")
        name, aid, ok = find_album_for_folder("DARK SOULS™_ REMASTERED", self.routes)
        self.assertTrue(ok)
        self.assertEqual(aid, "alb_ds_1")
        self.assertEqual(name, "Dark Souls Remastered")

    def test_hash_match_to_verified_and_dry_run_cleanup(self):
        f = self.root / "Minecraft 12_25_2026 10_00_00 PM.avif"
        f.write_bytes(b"fake-avif-content-123")
        sha1 = compute_sha1(f)
        self.adapter.hash_map[sha1] = "mk_mc_99"

        iid = self.db.upsert_item(
            local_path=str(f),
            rel_path=".",
            folder_name="Minecraft",
            file_name=f.name,
            norm_name="Minecraft 12_25_2026 10_00_00 PM",
            media_type="image",
            file_size=f.stat().st_size,
            sha1=sha1,
            mtime_ns=f.stat().st_mtime_ns,
            state="WAITING_CLOUD",
            target_album_name="Minecraft",
            target_album_id="alb_mc_1",
            next_check_at=0.0,
        )
        res = self.worker.run_once(dry_run=False)
        self.assertEqual(res["state"], "VERIFIED")
        self.assertIn("mk_mc_99", self.adapter.albums.get("alb_mc_1", set()))

        prev = self.worker.preview_cleanup()
        self.assertEqual(prev["count"], 1)
        dry = self.worker.execute_cleanup([iid], dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertTrue(f.is_file())

    def test_conflict_quarantine_and_manual_resolution(self):
        f = self.root / "Screenshot_001.avif"
        f.write_bytes(b"unmatched-hash")
        self.adapter.name_map["Screenshot_001"] = [
            {"media_key": "mk_1", "file_name": "Screenshot_001.avif"},
            {"media_key": "mk_2", "file_name": "Screenshot_001.png"},
        ]
        self.db.upsert_item(
            local_path=str(f),
            rel_path=".",
            folder_name="Minecraft",
            file_name=f.name,
            norm_name="Screenshot_001",
            media_type="image",
            file_size=f.stat().st_size,
            sha1="0" * 40,
            mtime_ns=f.stat().st_mtime_ns,
            state="WAITING_CLOUD",
            target_album_name="Minecraft",
            target_album_id="alb_mc_1",
            next_check_at=0.0,
        )
        res = self.worker.run_once(dry_run=False)
        self.assertEqual(res["state"], "NEEDS_REVIEW")
        confs = self.db.list_conflicts("open")
        self.assertEqual(len(confs), 1)
        self.assertTrue(self.db.resolve_conflict(confs[0]["id"], "mk_2", "resolved"))
        res2 = self.worker.run_once(dry_run=False)
        self.assertEqual(res2["state"], "VERIFIED")

    def test_circuit_breaker_on_auth_error(self):
        self.adapter.fail_auth = True
        self.db.upsert_item(
            local_path=str(self.root / "a.avif"),
            rel_path=".",
            folder_name="Minecraft",
            file_name="a.avif",
            norm_name="a",
            media_type="image",
            file_size=10,
            sha1="1" * 40,
            mtime_ns=1,
            state="WAITING_CLOUD",
            target_album_name="Minecraft",
            target_album_id="alb_mc_1",
            next_check_at=0.0,
        )
        res = self.worker.run_once(dry_run=False)
        self.assertEqual(res["state"], "PAUSED_AUTH_OR_LIMIT")
        self.assertTrue(self.worker._paused)

    def test_ai_privacy_and_cache_override(self):
        self.assertEqual(is_local_browser_title("secret search — Firefox Developer Edition"), "Firefox Developer Edition")
        cls = TitleClassifier(self.cfg, self.routes, self.db)
        r_br = cls.classify("my private query — Firefox Developer Edition", allow_api=True)
        self.assertEqual(r_br["source"], "local_browser")
        self.assertEqual(r_br["folder"], "Firefox Developer Edition")

        self.db.upsert_ai_title(
            norm_title="gtm_tae - vlc media player",
            raw_title="GTM_TAE - VLC media player",
            suggested_folder="VLC Media Player",
            suggested_rule={"contains": "VLC media player", "folder": "VLC Media Player"},
            confidence=0.95,
            reason="media player",
            status="approved",
            user_folder="VLC",
        )
        r_ov = cls.classify("GTM_TAE - VLC media player", allow_api=False)
        self.assertEqual(r_ov["folder"], "VLC")


if __name__ == "__main__":
    unittest.main()
