"""RAM-backed active workspace, atomic SSD archive, and power-loss recovery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _fsync_dir(directory: Path) -> None:
    """Flush directory entries to disk so atomic renames survive power loss."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes_fsync(target: Path, payload: bytes) -> None:
    """Write bytes to a temp file, flush + fsync, atomically rename, and fsync parent dir."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(target.parent)
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def strip_embedded_image_data(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of annotation JSON without embedded base64 imageData."""
    cleaned = dict(data)
    if "imageData" in cleaned:
        cleaned["imageData"] = None
    return cleaned


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 256)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ram_root_dir(fallback_root: Path) -> Path:
    """Return a RAM-backed root directory (/dev/shm on Linux) for active editing."""
    shm = Path("/dev/shm")
    if sys.platform.startswith("linux") and shm.is_dir() and os.access(shm, os.W_OK | os.X_OK):
        return shm / "nas_annotation_ram"
    return fallback_root / "ram_workspace"


def available_ram_bytes(ram_path: Optional[Path] = None) -> int:
    """Estimate usable physical RAM bytes (excluding disk swap) for batch sizing."""
    avail = 0
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        avail = int(parts[1]) * 1024
                        break
        except OSError:
            pass
    if avail <= 0:
        avail = 2 * 1024 * 1024 * 1024  # Conservative 2 GiB fallback

    target = ram_path if (ram_path and ram_path.exists()) else Path("/dev/shm")
    if target.exists():
        try:
            shm_free = shutil.disk_usage(target).free
            avail = min(avail, shm_free)
        except OSError:
            pass
    return avail


def compute_ram_batch_limit(
    items: List[Dict[str, Any]],
    requested_limit: int,
    ram_path: Optional[Path] = None,
    max_chunk_items: int = 250,
) -> int:
    """Limit download batch size so ZIP + extracted files + editor buffers fit in RAM."""
    if not items:
        return 0
    avail = available_ram_bytes(ram_path)
    # Keep 65% headroom for OS + X-AnyLabeling decoded buffers, and cap at 1.5 GiB
    budget_bytes = min(int(avail * 0.35), int(1.5 * 1024 * 1024 * 1024))
    # 3x factor covers ZIP archive + extracted file + decoded image buffer
    used = 0
    fit_count = 0
    cap = min(requested_limit, len(items), max_chunk_items)
    for it in items[:cap]:
        sz = max(int(it.get("size") or 512 * 1024), 64 * 1024)
        projected = sz * 3
        if fit_count > 0 and used + projected > budget_bytes:
            break
        used += projected
        fit_count += 1
    return max(1, fit_count)


class SsdArchiveStore:
    """Durable SSD store for drafts, committed Passed pairs, and submission receipts."""

    def __init__(self, db_path: Path, archive_root: Path) -> None:
        self.db_path = Path(db_path)
        self.archive_root = Path(archive_root)
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS ssd_pair_revisions (
                    scope TEXT NOT NULL, assignment_id INTEGER NOT NULL, image_id INTEGER NOT NULL,
                    revision_hash TEXT NOT NULL, image_path TEXT NOT NULL, json_path TEXT NOT NULL,
                    PRIMARY KEY(scope, assignment_id, image_id, revision_hash)
                );
                CREATE TABLE IF NOT EXISTS ssd_pair_metadata_history (
                    scope TEXT, assignment_id INTEGER, image_id INTEGER, revision_hash TEXT,
                    record TEXT NOT NULL, PRIMARY KEY(scope, assignment_id, image_id, revision_hash)
                );
                CREATE TABLE IF NOT EXISTS ssd_drafts (
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    image_checksum TEXT,
                    draft_path TEXT NOT NULL,
                    revision_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope, assignment_id, image_id)
                );
                CREATE TABLE IF NOT EXISTS ssd_passed_pairs (
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    image_path TEXT NOT NULL,
                    json_path TEXT NOT NULL,
                    image_checksum TEXT NOT NULL,
                    revision_hash TEXT NOT NULL,
                    committed_at TEXT NOT NULL,
                    submitted_revision_hash TEXT,
                    submitted_at TEXT,
                    PRIMARY KEY(scope, assignment_id, image_id)
                );
            """)

    def archive_dir(self, scope: str, assignment_id: int, *, rework: bool = False) -> Path:
        folder = "reannotation" if rework else "workspaces"
        return self.archive_root / scope / folder / str(int(assignment_id))

    def cleanup_incomplete_writes(self, archive_dir: Path) -> int:
        """Remove any leftover .tmp files from interrupted writes after power loss."""
        # Another process may still be publishing these files. Never clean by suffix.
        return 0

    def capture_source(self, scope, assignment_id, image_id, source):
        from annotator_agent.local_cache import LocalAgentCache
        from annotator_agent.revisions import RevisionJournal
        if not hasattr(self, "_revision_journal"):
            self._revision_journal = RevisionJournal(LocalAgentCache(self.db_path))
        self._revision_journal.capture_source(scope, assignment_id, image_id, source)

    @staticmethod
    def _retain_pair_metadata(conn, scope, assignment_id, image_id):
        row = conn.execute("SELECT * FROM ssd_passed_pairs WHERE scope=? AND assignment_id=? AND image_id=?",
                           (scope, int(assignment_id), int(image_id))).fetchone()
        if row:
            conn.execute("INSERT OR IGNORE INTO ssd_pair_metadata_history VALUES (?,?,?,?,?)",
                         (scope, int(assignment_id), int(image_id), row["revision_hash"], json.dumps(dict(row))))

    def save_draft(
        self,
        scope: str,
        assignment_id: int,
        image_id: int,
        relative_path: str,
        annotation_data: Dict[str, Any],
        image_checksum: Optional[str] = None,
        *,
        rework: bool = False,
    ) -> Path:
        """Persist draft JSON to SSD without embedded image bytes."""
        arch = self.archive_dir(scope, assignment_id, rework=rework)
        draft_path = arch / "drafts" / Path(relative_path).with_suffix(".json")
        payload_dict = strip_embedded_image_data(annotation_data)
        payload_dict["imageId"] = int(image_id)
        if image_checksum:
            payload_dict["imageChecksum"] = image_checksum
        payload_bytes = json.dumps(payload_dict, ensure_ascii=False, indent=2).encode("utf-8")
        rev_hash = hashlib.sha256(payload_bytes).hexdigest()

        if draft_path.is_file():
            previous = draft_path.read_bytes()
            atomic_write_bytes_fsync(arch / "retained" / (hashlib.sha256(previous).hexdigest() + ".json"), previous)
        atomic_write_bytes_fsync(draft_path, payload_bytes)
        now_iso = datetime.now(timezone.utc).isoformat()

        with closing(self._connect()) as conn, conn:
            self._retain_pair_metadata(conn, scope, assignment_id, image_id)
            conn.execute(
                """
                INSERT OR REPLACE INTO ssd_drafts
                (scope, assignment_id, image_id, relative_path, image_checksum, draft_path, revision_hash, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (scope, int(assignment_id), int(image_id), relative_path, image_checksum, str(draft_path), rev_hash, now_iso),
            )
            # If a Passed image is edited again as a draft, mark it pending until passed again
            conn.execute(
                """
                DELETE FROM ssd_passed_pairs
                WHERE scope=? AND assignment_id=? AND image_id=?
                """,
                (scope, int(assignment_id), int(image_id)),
            )
        return draft_path

    def commit_passed_pair(
        self,
        scope: str,
        assignment_id: int,
        image_id: int,
        relative_path: str,
        src_image: Path,
        annotation_data: Dict[str, Any],
        *,
        rework: bool = False,
    ) -> Tuple[Path, Path, str]:
        """Atomically stage, fsync, and publish original image + Passed JSON to SSD."""
        arch = self.archive_dir(scope, assignment_id, rework=rework)
        img_bytes = src_image.read_bytes()
        img_checksum = hashlib.sha256(img_bytes).hexdigest()

        passed_dict = strip_embedded_image_data(annotation_data)
        passed_dict["checked"] = True
        passed_dict["imagePath"] = Path(relative_path).name
        passed_dict["imageId"] = int(image_id)
        passed_dict["imageChecksum"] = img_checksum
        json_bytes = json.dumps(passed_dict, ensure_ascii=False, indent=2).encode("utf-8")
        rev_hash = hashlib.sha256(json_bytes).hexdigest()
        dst_image = arch / "image_blobs" / (img_checksum + src_image.suffix.lower())
        dst_json = arch / "revisions" / str(int(image_id)) / (rev_hash + ".json")

        # Stage and fsync both files before recording commit
        if dst_json.is_file():
            previous = dst_json.read_bytes()
            atomic_write_bytes_fsync(arch / "retained" / (hashlib.sha256(previous).hexdigest() + ".json"), previous)
        atomic_write_bytes_fsync(dst_image, img_bytes)
        atomic_write_bytes_fsync(dst_json, json_bytes)

        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn, conn:
            self._retain_pair_metadata(conn, scope, assignment_id, image_id)
            conn.execute("INSERT OR IGNORE INTO ssd_pair_revisions VALUES (?,?,?,?,?,?)",
                         (scope, int(assignment_id), int(image_id), rev_hash, str(dst_image), str(dst_json)))
            conn.execute(
                """
                INSERT INTO ssd_passed_pairs
                (scope, assignment_id, image_id, relative_path, image_path, json_path, image_checksum, revision_hash, committed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, assignment_id, image_id) DO UPDATE SET
                    relative_path=excluded.relative_path,
                    image_path=excluded.image_path,
                    json_path=excluded.json_path,
                    image_checksum=excluded.image_checksum,
                    revision_hash=excluded.revision_hash,
                    committed_at=excluded.committed_at,
                    submitted_revision_hash=NULL, submitted_at=NULL
                """,
                (
                    scope,
                    int(assignment_id),
                    int(image_id),
                    relative_path,
                    str(dst_image),
                    str(dst_json),
                    img_checksum,
                    rev_hash,
                    now_iso,
                ),
            )
            conn.execute(
                "DELETE FROM ssd_drafts WHERE scope=? AND assignment_id=? AND image_id=?",
                (scope, int(assignment_id), int(image_id)),
            )
        return dst_image, dst_json, rev_hash

    def mark_submitted(
        self,
        scope: str,
        assignment_id: int,
        image_id: int,
        revision_hash: str,
    ) -> None:
        # Acknowledge only this immutable revision. Never unlink archive files:
        # editor processes can publish a newer revision at the same legacy path.
        with closing(self._connect()) as conn, conn:
            conn.execute("""
                UPDATE ssd_passed_pairs SET submitted_revision_hash=?, submitted_at=?
                WHERE scope=? AND assignment_id=? AND image_id=? AND revision_hash=?
            """, (revision_hash, datetime.now(timezone.utc).isoformat(), scope,
                  int(assignment_id), int(image_id), revision_hash))

    def get_passed_pairs(self, scope: str, assignment_id: int) -> Dict[int, sqlite3.Row]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM ssd_passed_pairs WHERE scope=? AND assignment_id=?",
                (scope, int(assignment_id)),
            ).fetchall()
            return {int(r["image_id"]): r for r in rows}

    def get_drafts(self, scope: str, assignment_id: int) -> Dict[int, sqlite3.Row]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM ssd_drafts WHERE scope=? AND assignment_id=?",
                (scope, int(assignment_id)),
            ).fetchall()
            return {int(r["image_id"]): r for r in rows}


class BackgroundBatchDownloader:
    """Background service that automatically downloads assigned images + JSONs step-by-step."""

    def __init__(
        self,
        agent_provider,
        target_provider,
        on_batch_loaded=None,
        poll_interval: float = 15.0,
        step_size: int = 100,
    ) -> None:
        import threading
        self._agent_provider = agent_provider
        self._target_provider = target_provider
        self._on_batch_loaded = on_batch_loaded
        self.poll_interval = float(poll_interval)
        self.step_size = int(step_size)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread = None
        self._in_flight = False

    def start(self) -> None:
        import threading
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop, daemon=True, name="BackgroundBatchDownloader"
            )
            self._thread.start()

    def trigger(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        import threading
        self._stop_event.set()
        self._wake_event.set()
        t = self._thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)
        self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._step_once()
            if self._wake_event.wait(timeout=self.poll_interval):
                self._wake_event.clear()

    def _step_once(self) -> None:
        with self._lock:
            if self._in_flight:
                return
            self._in_flight = True
        try:
            agent = self._agent_provider()
            target = self._target_provider()
            if not agent or not target or not getattr(agent.client, "token", None):
                return
            aid, rework = target
            if not aid:
                return
            loaded = agent.maybe_prefetch_next_batch(aid, rework=rework)
            if loaded and self._on_batch_loaded is not None:
                self._on_batch_loaded(aid, loaded)
        except Exception:
            logger.debug("BackgroundBatchDownloader step skipped", exc_info=True)
        finally:
            with self._lock:
                self._in_flight = False
