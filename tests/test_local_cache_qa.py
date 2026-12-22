"""Isolated persistence checks for the annotator's local SQLite cache."""
import tempfile
import unittest
from pathlib import Path

from annotator_agent.local_cache import LocalAgentCache


def manifest(assignment_id):
    return {
        "assignment_id": assignment_id,
        "catalog_version": "qa-v1",
        "lease_generation": 1,
        "total_count": 1,
        "items": [{"file_id": assignment_id * 10, "ordinal": 1,
                   "relative_path": f"image-{assignment_id}.jpg", "size": 12}],
    }


class LocalCacheQATests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "cache.sqlite3"
        self.cache = LocalAgentCache(self.db_path)

    def test_manifest_and_state_survive_reopen(self):
        self.cache.save_manifest(manifest(1))
        self.cache.mark_downloaded(1, 10, "sha256-test")
        self.cache.mark_annotated(1, 10)
        self.cache.mark_submitted(1, 10)
        reopened = LocalAgentCache(self.db_path)
        self.assertEqual(reopened.get_pending_download_items(1), [])
        with reopened._get_connection() as conn:
            row = conn.execute("SELECT local_state, local_hash, submitted_at FROM local_items WHERE assignment_id=1 AND file_id=10").fetchone()
        self.assertEqual(row[0], "SUBMITTED")
        self.assertEqual(row[1], "sha256-test")
        self.assertIsNotNone(row[2])

    def test_clear_one_assignment_keeps_another(self):
        self.cache.save_manifest(manifest(1))
        self.cache.save_manifest(manifest(2))
        self.cache.clear_local_cache(1)
        with self.cache._get_connection() as conn:
            ids = [row[0] for row in conn.execute("SELECT assignment_id FROM cached_manifests ORDER BY assignment_id")]
            item_ids = [row[0] for row in conn.execute("SELECT assignment_id FROM local_items ORDER BY assignment_id")]
        self.assertEqual(ids, [2])
        self.assertEqual(item_ids, [2])
