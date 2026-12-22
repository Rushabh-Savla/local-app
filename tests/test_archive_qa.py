"""Durability checks using temporary files only."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from annotator_agent.storage import SsdArchiveStore


class ArchiveQATests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = SsdArchiveStore(root / "state.sqlite3", root / "archive")
        self.root = root

    def test_draft_survives_store_reopen_without_embedded_image_data(self):
        path = self.store.save_draft("scope", 1, 10, "nested/frame.jpg",
                                     {"shapes": [{"label": "car"}], "imageData": "large-base64"})
        restored = SsdArchiveStore(self.root / "state.sqlite3", self.root / "archive")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsNone(data.get("imageData"))
        self.assertEqual(data["imageId"], 10)
        self.assertIn(10, restored.get_drafts("scope", 1))

    def test_passed_pair_has_matching_image_checksum_and_removes_draft(self):
        image = self.root / "frame.jpg"
        image.write_bytes(b"fixture image")
        self.store.save_draft("scope", 1, 10, "frame.jpg", {"shapes": []})
        dst_image, dst_json, _ = self.store.commit_passed_pair(
            "scope", 1, 10, "frame.jpg", image, {"shapes": []})
        data = json.loads(dst_json.read_text(encoding="utf-8"))
        self.assertEqual(data["imageChecksum"], hashlib.sha256(dst_image.read_bytes()).hexdigest())
        self.assertTrue(data["checked"])
        self.assertIn(10, self.store.get_passed_pairs("scope", 1))
        self.assertNotIn(10, self.store.get_drafts("scope", 1))
