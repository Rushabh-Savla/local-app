"""Manifest-scoped annotation monitoring, version history and durable delivery."""

import hashlib
import json
import logging
import math
import sqlite3
import stat
import threading
import time
import uuid
import zlib
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
except ImportError:
    Observer = None
    FileSystemEventHandler = object


class SidecarEvents(FileSystemEventHandler):
    def __init__(self, service):
        self.service = service

    def on_moved(self, event):
        if not event.is_directory:
            self.service.capture_completed(Path(event.dest_path))

    def on_closed(self, event):
        if not event.is_directory:
            self.service.capture_completed(Path(event.src_path))


logger = logging.getLogger(__name__)
BATCH_SIZE = 50
REWORK_WORKFLOWS = {"REJECTED", "REANNOTATION_IN_PROGRESS"}
MINIMUM_SHAPE_POINTS = {
    "point": 1, "line": 2, "linestrip": 2, "rectangle": 2, "circle": 2,
    "polygon": 3, "rotation": 4, "quadrilateral": 4, "cuboid": 8,
}


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat()


def json_metadata(content, task_type, image_path=None):
    """Validate X-AnyLabeling object annotations for the workstation's supported task."""
    try:
        data = json.loads(content)
    except (ValueError, UnicodeError):
        return None, False
    shapes = data.get("shapes") if isinstance(data, dict) else None
    if not isinstance(shapes, list):
        return None, False
    image_path_value = data.get("imagePath")
    if image_path_value is not None and (
        not isinstance(image_path_value, str) or (
            image_path is not None
            and Path(image_path_value.replace("\\", "/")).name != Path(image_path).name
        )
    ):
        return len(shapes), False
    valid = (
        task_type == "xanylabeling" and bool(shapes)
        and all(
            isinstance(shape, dict) and isinstance(shape.get("label"), str)
            and bool(shape["label"].strip()) and isinstance(shape.get("points"), list)
            and isinstance(shape.get("shape_type", ""), str)
            and len(shape["points"]) >= MINIMUM_SHAPE_POINTS.get(shape.get("shape_type"), 1)
            and all(
                isinstance(point, list) and len(point) == 2
                and all(
                    type(coordinate) in (int, float)
                    and (type(coordinate) is int or math.isfinite(coordinate))
                    for coordinate in point
                )
                for point in shape["points"]
            )
            for shape in shapes
        )
    )
    return len(shapes), valid


def manifest_workflow(item):
    state = str(item.get("item_state") or "").upper()
    if item.get("reviewer_approved") is True or state in {"VALIDATED", "APPROVED"}:
        return "VALIDATED"
    if state == "REJECTED" or (state == "ANNOTATING" and item.get("rejection_reason")):
        return "REJECTED"
    if state in {"VERIFIED_COMPLETE", "COMPLETED", "DUMPED"}:
        return "FINALIZED"
    if state in {"BACKGROUND_DECLARED", "BACKGROUND_REVIEW", "PENDING_VALIDATION"}:
        return "PENDING_VALIDATION"
    if state in {"UPLOAD_PENDING", "SUBMITTED", "RE_SUBMITTED", "REANNOTATION_SUBMITTED"}:
        return "SUBMITTED"
    if state == "REANNOTATION_IN_PROGRESS":
        return "REANNOTATION_IN_PROGRESS"
    if state in {"PENDING", "DOWNLOADING", "ANNOTATING", "FAILED"}:
        return "NOT_STARTED"
    return "UNKNOWN"


def mapped_images(root, items):
    """Yield an allocated image and adjacent sidecar, using unambiguous flat bundle paths."""
    paths = [Path(item["relative_path"]) for item in items]
    image_names = Counter(path.name.casefold() for path in paths)
    sidecars = Counter(path.with_suffix(".json").as_posix().casefold() for path in paths)
    flat_sidecars = Counter(path.with_suffix(".json").name.casefold() for path in paths)
    resolved_root = root.resolve()
    for item, path in zip(items, paths):
        if path.is_absolute() or ".." in path.parts:
            continue
        image = root / path
        flattened = not image.is_file() and image_names[path.name.casefold()] == 1
        if flattened:
            image = root / path.name
        if not image.is_file() or not image.resolve().is_relative_to(resolved_root):
            continue
        sidecar = image.with_suffix(".json")
        relative = sidecar.relative_to(root)
        count = (flat_sidecars[relative.name.casefold()] if flattened
                 else sidecars[relative.as_posix().casefold()])
        if count == 1 and not sidecar.is_symlink():
            yield item, image, sidecar


class AnnotationActivityStore:
    def __init__(self, cache):
        self.cache = cache
        from annotator_agent.revisions import RevisionJournal
        self.revisions = RevisionJournal(cache)
        self._ensure_schema()

    def _ensure_schema(self):
        with closing(self.connection()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS activity_device (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    device_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS activity_assignments (
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    project_id INTEGER NOT NULL,
                    annotator_id INTEGER NOT NULL,
                    task_type TEXT NOT NULL,
                    assignment_status TEXT NOT NULL,
                    lease_generation INTEGER NOT NULL,
                    total_count INTEGER NOT NULL,
                    PRIMARY KEY(scope, assignment_id)
                );
                CREATE TABLE IF NOT EXISTS activity_images (
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    json_filename TEXT,
                    version INTEGER NOT NULL DEFAULT 0,
                    first_created_at TEXT,
                    last_modified_at TEXT,
                    checksum TEXT,
                    file_size INTEGER,
                    shape_count INTEGER,
                    present INTEGER NOT NULL DEFAULT 0,
                    ready INTEGER NOT NULL DEFAULT 0,
                    last_json_event TEXT,
                    allocated INTEGER NOT NULL DEFAULT 1,
                    workflow TEXT NOT NULL DEFAULT 'NOT_STARTED',
                    rework_round INTEGER NOT NULL DEFAULT 0,
                    rejection_reason TEXT,
                    PRIMARY KEY(scope, assignment_id, image_id)
                );
                CREATE TABLE IF NOT EXISTS activity_versions (
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY(scope, assignment_id, image_id, version)
                );
                CREATE TABLE IF NOT EXISTS activity_submitted_copies (
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    checksum TEXT NOT NULL,
                    content BLOB NOT NULL,
                    submitted_at TEXT,
                    PRIMARY KEY(scope, assignment_id, image_id, version, checksum)
                );
                CREATE TABLE IF NOT EXISTS activity_events (
                    event_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    assignment_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    acknowledged_at TEXT,
                    rejected_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS activity_delivery
                    ON activity_events(scope, acknowledged_at, rejected_reason);
                CREATE INDEX IF NOT EXISTS activity_assignment_events
                    ON activity_events(scope, assignment_id, image_id, event_type);
            """)
            conn.execute("INSERT OR IGNORE INTO activity_device VALUES (1, ?)", (str(uuid.uuid4()),))
            self.device_id = conn.execute("SELECT device_id FROM activity_device").fetchone()[0]

    def connection(self):
        conn = self.cache._get_connection()
        conn.row_factory = sqlite3.Row
        return conn

    def register(self, scope, manifest):
        project_id = manifest.get("project_id") or manifest.get("dataset_id")
        annotator_id = manifest.get("annotator_id")
        if not scope or not annotator_id:
            return
        assignment_id = manifest["assignment_id"]
        with closing(self.connection()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO activity_assignments VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (scope, assignment_id, project_id or "", annotator_id,
                          str(manifest.get("task_type") or "xanylabeling").lower(),
                          manifest.get("assignment_status") or "IN_PROGRESS",
                          manifest["lease_generation"], manifest.get("assigned_current_count", manifest["total_count"])))
            if manifest.get("scope") == "full_current_membership" and manifest.get("complete") is True:
                conn.execute("UPDATE activity_images SET allocated=0 WHERE scope=? AND assignment_id=?",
                             (scope, assignment_id))
            for item in manifest.get("items", []):
                workflow = manifest_workflow(item)
                conn.execute("""
                    INSERT INTO activity_images(scope, assignment_id, image_id, relative_path, workflow, rework_round,
                                                rejection_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope, assignment_id, image_id) DO UPDATE SET
                        allocated=1, relative_path=excluded.relative_path,
                        rejection_reason=excluded.rejection_reason,
                        rework_round=activity_images.rework_round + (excluded.workflow='REJECTED'
                            AND activity_images.workflow NOT IN ('REJECTED', 'REANNOTATION_IN_PROGRESS')),
                        workflow=CASE
                            WHEN excluded.workflow='REJECTED' AND activity_images.workflow='REANNOTATION_IN_PROGRESS'
                                THEN activity_images.workflow
                            WHEN activity_images.workflow='REANNOTATION_SUBMITTED'
                                AND excluded.workflow IN ('SUBMITTED', 'PENDING_VALIDATION', 'NOT_STARTED')
                                THEN activity_images.workflow
                            WHEN excluded.workflow='NOT_STARTED'
                                AND activity_images.workflow IN ('SUBMITTED', 'PENDING_VALIDATION', 'VALIDATED',
                                                                 'REJECTED', 'REANNOTATION_IN_PROGRESS')
                                THEN activity_images.workflow
                            ELSE excluded.workflow END
                """, (scope, assignment_id, item["file_id"], item["relative_path"], workflow, int(workflow == "REJECTED"),
                      item.get("rejection_reason")))

    def assignments(self, scope):
        try:
            with closing(self.connection()) as conn:
                return [dict(row) for row in conn.execute(
                    "SELECT * FROM activity_assignments WHERE scope=? ORDER BY assignment_id DESC", (scope,)
                )]
        except sqlite3.OperationalError:
            self._ensure_schema()
            with closing(self.connection()) as conn:
                return [dict(row) for row in conn.execute(
                    "SELECT * FROM activity_assignments WHERE scope=? ORDER BY assignment_id DESC", (scope,)
                )]

    def items(self, scope, assignment_id):
        with closing(self.connection()) as conn:
            return [dict(row) for row in conn.execute("""
                SELECT image_id AS file_id, relative_path, present, workflow, rework_round, rejection_reason FROM activity_images
                WHERE scope=? AND assignment_id=?
            """, (scope, assignment_id))]

    def _event(self, conn, assignment, item, event_type, timestamp):
        event_id = str(uuid.uuid4())
        payload = {
            "event_id": event_id, "event_type": event_type,
            "device_id": self.device_id, "image_id": item["image_id"],
            "project_id": assignment["project_id"] or None, "annotator_id": assignment["annotator_id"],
            "lease_generation": assignment["lease_generation"],
            "annotation_metadata": item.get("annotation_metadata", {}),
            "assignment_id": assignment["assignment_id"], "task_type": assignment["task_type"],
            "annotation_version": item["version"], "checksum": item["checksum"],
            "event_timestamp": timestamp, "json_filename": item["json_filename"] or Path(item["relative_path"]).with_suffix(".json").name,
            "file_size": item["file_size"], "shape_count": item["shape_count"],
        }
        encoded = json.dumps(payload)
        key = assignment["scope"], assignment["assignment_id"], item["image_id"]
        conn.execute("""
            INSERT INTO activity_events(event_id, scope, assignment_id, image_id, event_type, occurred_at, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (event_id, *key, event_type, timestamp, encoded))
        if event_type in {"JSON_CREATED", "JSON_UPDATED"}:
            conn.execute("INSERT INTO activity_versions VALUES (?, ?, ?, ?, ?)", (*key, item["version"], encoded))

    def observe(self, scope, assignment_id, image_id, filename, content, modified_at=None, baseline=False, generation="current"):
        return self.observe_batch(scope, assignment_id, [(image_id, filename, content, modified_at, baseline, generation)])[0]

    def observe_batch(self, scope, assignment_id, observations):
        if not observations:
            return []
        with closing(self.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            assignment = conn.execute(
                "SELECT * FROM activity_assignments WHERE scope=? AND assignment_id=?", (scope, assignment_id)
            ).fetchone()
            if assignment is None:
                return [0] * len(observations)
            return [self._observe(conn, assignment, *observation) for observation in observations]

    def _observe(self, conn, assignment, image_id, filename, content, modified_at, baseline, generation="current"):
        if generation != "current":
            assignment = {**dict(assignment), "lease_generation": generation}
        key = assignment["scope"], assignment["assignment_id"], image_id
        row = conn.execute("""
            SELECT * FROM activity_images WHERE scope=? AND assignment_id=? AND image_id=?
        """, key).fetchone()
        if row is None:
            return 0
        item = dict(row)
        timestamp = utc_timestamp()
        if content is not None:
            from annotator_agent.revisions import retain_source
            retain_source(conn, assignment["scope"], assignment["assignment_id"], image_id, content)
            try:
                parsed = json.loads(content)
                item["annotation_metadata"] = {"shapes": parsed.get("shapes", []), "flags": parsed.get("flags", {})} if isinstance(parsed, dict) else {}
            except (ValueError, UnicodeError):
                item["annotation_metadata"] = {}
        if content is None:
            if item["present"]:
                conn.execute("""
                    UPDATE activity_images SET present=0, ready=0, last_json_event='JSON_DELETED'
                    WHERE scope=? AND assignment_id=? AND image_id=?
                """, key)
                self._event(conn, assignment, item, "JSON_DELETED", timestamp)
            return item["version"]
        checksum = hashlib.sha256(content).hexdigest()
        if baseline or (item["present"] and item["checksum"] == checksum):
            if baseline and (not item["present"] or item["checksum"] == checksum):
                shape_count, ready = json_metadata(content, assignment["task_type"], item["relative_path"])
                conn.execute("""
                    UPDATE activity_images SET present=1, checksum=?, json_filename=?,
                    file_size=?, shape_count=?, ready=?
                    WHERE scope=? AND assignment_id=? AND image_id=?
                """, (checksum, filename, len(content), shape_count, int(ready), *key))
            return item["version"]

        event_type = "JSON_UPDATED" if item["present"] else "JSON_CREATED"
        shape_count, ready = json_metadata(content, assignment["task_type"], item["relative_path"])
        in_rework = item["workflow"] == "REJECTED" and checksum != item["checksum"]
        workflow = "REANNOTATION_IN_PROGRESS" if in_rework else item["workflow"]
        item.update(version=item["version"] + 1, checksum=checksum,
                    json_filename=filename, file_size=len(content), shape_count=shape_count)
        modified_at = modified_at or timestamp
        conn.execute("""
            UPDATE activity_images SET version=?, checksum=?, json_filename=?, file_size=?, shape_count=?,
                present=1, ready=?, last_json_event=?, first_created_at=COALESCE(first_created_at, ?), last_modified_at=?, workflow=?
            WHERE scope=? AND assignment_id=? AND image_id=?
        """, (item["version"], checksum, filename, len(content), shape_count, int(ready), event_type,
              modified_at, modified_at, workflow, *key))
        self._event(conn, assignment, item, event_type, timestamp)
        if in_rework:
            self._event(conn, assignment, item, "REANNOTATION_IN_PROGRESS", timestamp)
        if ready:
            self._event(conn, assignment, item, "ANNOTATION_READY", timestamp)
        return item["version"]

    def archive_submission(self, scope, assignment_id, image_id, filename, content):
        # Capture the exact bytes before submitting, even if the editor saves again during the request.
        checksum = hashlib.sha256(content).hexdigest()
        with closing(self.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            assignment = conn.execute(
                "SELECT * FROM activity_assignments WHERE scope=? AND assignment_id=?", (scope, assignment_id)
            ).fetchone()
            if assignment is None:
                return 0, 0
            version = self._observe(conn, assignment, image_id, filename, content, None, False)
            item = conn.execute("""
                SELECT rework_round FROM activity_images WHERE scope=? AND assignment_id=? AND image_id=?
            """, (scope, assignment_id, image_id)).fetchone()
            if item is None:
                return version, 0
            conn.execute("""
                INSERT OR IGNORE INTO activity_submitted_copies(scope, assignment_id, image_id, version, checksum, content)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                         (scope, assignment_id, image_id, version, checksum, zlib.compress(content)))
            return version, item["rework_round"]

    def submitted(self, scope, assignment_id, image_id, version=0, checksum=None):
        key = scope, assignment_id, image_id
        with closing(self.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            assignment = conn.execute(
                "SELECT * FROM activity_assignments WHERE scope=? AND assignment_id=?", key[:2]
            ).fetchone()
            row = conn.execute("""
                SELECT * FROM activity_images WHERE scope=? AND assignment_id=? AND image_id=?
            """, key).fetchone()
            if assignment is None or row is None:
                return
            item = dict(row)
            timestamp = utc_timestamp()
            if checksum is not None:
                conn.execute("""
                    UPDATE activity_submitted_copies SET submitted_at=COALESCE(submitted_at, ?)
                    WHERE scope=? AND assignment_id=? AND image_id=? AND version=? AND checksum=?
                """, (timestamp, *key, version, checksum))
            if item["workflow"] in {"SUBMITTED", "REANNOTATION_SUBMITTED", "PENDING_VALIDATION", "VALIDATED"}:
                return
            state = "REANNOTATION_SUBMITTED" if item["rework_round"] else "SUBMITTED"
            conn.execute("UPDATE activity_images SET workflow=? WHERE scope=? AND assignment_id=? AND image_id=?",
                         (state, *key))
            item.update(version=version, checksum=checksum)
            if checksum is None:
                item.update(file_size=None, shape_count=None)
            else:
                archived = conn.execute("""
                    SELECT content FROM activity_submitted_copies
                    WHERE scope=? AND assignment_id=? AND image_id=? AND version=? AND checksum=?
                """, (*key, version, checksum)).fetchone()
                if archived:
                    content = zlib.decompress(archived["content"])
                    count, _ = json_metadata(content, assignment["task_type"], item["relative_path"])
                    item.update(file_size=len(content), shape_count=count)
            self._event(conn, assignment, item, state, timestamp)

    def restore_content(self, scope, assignment_id, image_id):
        with closing(self.connection()) as conn:
            result = conn.execute("""
                SELECT content FROM activity_submitted_copies
                WHERE scope=? AND assignment_id=? AND image_id=? AND submitted_at IS NOT NULL
                ORDER BY version DESC, rowid DESC LIMIT 1
            """, (scope, assignment_id, image_id)).fetchone()
            return zlib.decompress(result["content"]) if result else None

    def workspace_cleaned(self, scope, assignment_id, *, rework=False):
        with closing(self.connection()) as conn, conn:
            conn.execute("""
                UPDATE activity_images SET present=0, ready=0, last_json_event=NULL
                WHERE scope=? AND assignment_id=?
                  AND (workflow IN ('REJECTED', 'REANNOTATION_IN_PROGRESS'))=?
            """,
                         (scope, assignment_id, rework))

    def pending(self, scope):
        with closing(self.connection()) as conn:
            return [json.loads(row[0]) for row in conn.execute("""
                SELECT payload FROM activity_events
                WHERE scope=? AND acknowledged_at IS NULL AND rejected_reason IS NULL
                  AND NOT EXISTS (SELECT 1 FROM activity_wire w WHERE w.source_event_id=activity_events.event_id
                                  AND w.state IN ('held','rejected','delivered')) ORDER BY rowid LIMIT ?
            """, (scope, BATCH_SIZE))]

    def apply_receipt(self, scope, sent, receipt):
        sent_ids = {event["event_id"] for event in sent}
        received = sent_ids.intersection(receipt["acknowledged_event_ids"])
        rejected = {key: value for key, value in receipt.get("rejected_event_ids", {}).items()
                    if key in sent_ids - received}
        with closing(self.connection()) as conn, conn:
            conn.executemany("UPDATE activity_events SET acknowledged_at=? WHERE scope=? AND event_id=?",
                             [(receipt["received_at"], scope, event_id) for event_id in received])
            conn.executemany("""
                UPDATE activity_events SET rejected_reason=? WHERE scope=? AND event_id=? AND acknowledged_at IS NULL
            """, [(reason, scope, event_id) for event_id, reason in rejected.items()])
        return len(received) + len(rejected) == len(sent_ids)

    def dashboard(self, scope, assignment_id):
        with closing(self.connection()) as conn:
            rows = [dict(row) for row in conn.execute("""
                WITH totals AS (
                    SELECT image_id,
                        SUM(event_type='JSON_CREATED') AS created, SUM(event_type='JSON_UPDATED') AS updated,
                        SUM(acknowledged_at IS NULL AND rejected_reason IS NULL) AS pending,
                        SUM(rejected_reason IS NOT NULL) AS errors,
                        MAX(acknowledged_at) AS last_sync, MAX(CASE WHEN event_type IN
                            ('JSON_CREATED', 'JSON_UPDATED', 'JSON_DELETED') THEN occurred_at END) AS last_activity,
                        MAX(occurred_at) AS last_event
                    FROM activity_events WHERE scope=? AND assignment_id=? GROUP BY image_id
                )
                SELECT i.*, t.created, t.updated, t.pending, t.errors, t.last_activity, t.last_sync, t.last_event
                FROM activity_images i LEFT JOIN totals t USING(image_id)
                WHERE i.scope=? AND i.assignment_id=? AND i.allocated=1 ORDER BY i.relative_path
            """, (scope, assignment_id, scope, assignment_id))]
        for row in rows:
            row["json_status"] = (
                "ANNOTATION_READY" if row["present"] and row["ready"]
                else row["last_json_event"] or ("IN_PROGRESS" if row["present"] else "NOT_STARTED")
            )
            row["sync_status"] = (
                "REJECTED" if row["errors"] else "PENDING" if row["pending"]
                else "SYNCED" if row["last_sync"] else "—"
            )
        return rows


class AnnotationActivityService:
    def __init__(self, agent):
        self.agent = agent
        self.store = agent.activity
        self.stop_event = threading.Event()
        self.workspace_lock = threading.RLock()
        self.observed = {}
        self.settling = {}
        self.status = ""
        self.threads = []
        self.observer = None
        self.watches = {}
        self.sidecar_keys = {}
        self.handler = SidecarEvents(self)

    def start(self):
        if self.threads:
            return
        if Observer is not None:
            try:
                self.observer = Observer()
                self.observer.start()
            except OSError:
                self.observer = None
                logger.info("Native annotation watches are unavailable. Using filesystem polling.")
        for name, target in (("monitor", self._monitor), ("delivery", self._deliver), ("review", self._review)):
            thread = threading.Thread(name=f"annotation-{name}", target=target, daemon=True)
            self.threads.append(thread)
            thread.start()

    def stop(self):
        self.stop_event.set()
        if self.observer:
            self.observer.stop()

    def flush_observations(self):
        """Observe settled files at session exit, including the editor's last save."""
        self.stop_event.wait(1.1)

    def _monitor(self):
        while not self.stop_event.is_set():
            try:
                self.scan()
            except Exception:
                logger.exception("Annotation activity scan failed")
            self.stop_event.wait(0.5)

    @staticmethod
    def _signature(path):
        try:
            properties = path.stat()
            if not stat.S_ISREG(properties.st_mode):
                return None
            return (properties.st_dev, properties.st_ino, properties.st_mtime_ns,
                    properties.st_ctime_ns, properties.st_size)
        except (FileNotFoundError, NotADirectoryError):
            return None

    def capture_completed(self, path):
        """Capture an atomic replacement or a write-close reported by the OS."""
        if self.stop_event.is_set():
            return
        try:
            with self.workspace_lock:
                key = self.sidecar_keys.get(path)
                if key is None or key[0] != self.agent.activity_scope or path.is_symlink():
                    return
                signature = self._signature(path)
                if signature is None or self.observed.get(key) == signature:
                    return
                content = path.read_bytes()
                if signature != self._signature(path):
                    return
                scope, aid, image_id, _ = key
                modified_at = datetime.fromtimestamp(signature[2] / 1e9, timezone.utc).isoformat()
                bindings = self.agent.journal.workspace_generations(scope, aid)
                candidates = [(len(Path(root).parts), generation) for (root, fid), generation in bindings.items()
                              if fid == image_id and path.is_relative_to(Path(root))]
                generation = max(candidates)[1] if candidates else None
                self.store.observe(scope, aid, image_id, path.name, content, modified_at, generation=generation)
                self.observed[key] = signature
                self.settling.pop(key, None)
        except OSError:
            # The reconciliation scan will revisit a file that disappears during the callback.
            pass
        except Exception:
            logger.exception("Could not record completed annotation write")

    def _refresh_watches(self, keys):
        self.sidecar_keys = {key[3]: key for key in keys}
        if not self.observer or self.stop_event.is_set():
            return
        directories = {key[3].parent for key in keys}
        for directory in self.watches.keys() - directories:
            self.observer.unschedule(self.watches.pop(directory))
        for directory in directories - self.watches.keys():
            try:
                self.watches[directory] = self.observer.schedule(self.handler, str(directory), recursive=False)
            except OSError:
                # Polling continues if the directory disappears or native watches are exhausted.
                pass

    def scan(self):
        scope = self.agent.activity_scope
        if not scope or not self.agent.client.token:
            self._refresh_watches(set())
            return
        seen = set()
        with self.workspace_lock:
            for assignment in self.store.assignments(scope):
                aid = assignment["assignment_id"]
                items = self.store.items(scope, aid)
                image_paths = []
                bindings = self.agent.journal.workspace_generations(scope, aid)
                for rework in (False, True):
                    for root in self.agent.workspaces_for(aid, scope, rework=rework):
                        if root.is_dir():
                            image_paths.extend((*entry, bindings.get((str(root), entry[0]["file_id"])))
                                               for entry in mapped_images(root, items))
                observations = []
                for item, _, path, generation in image_paths:
                    key = scope, aid, item["file_id"], path
                    seen.add(key)
                    signature = self._signature(path)
                    if key in self.observed and self.observed[key] == signature:
                        self.settling.pop(key, None)
                        continue
                    if signature is None and key not in self.observed and not item["present"]:
                        continue
                    timer = time.monotonic()
                    previous = self.settling.get(key)
                    if previous is None or previous[0] != signature:
                        self.settling[key] = signature, timer
                        continue
                    if timer - previous[1] < (1.0 if signature is None else 0.4):
                        continue
                    content = None
                    modified_at = None
                    if signature is not None:
                        try:
                            content = path.read_bytes()
                        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                            continue
                        if signature != self._signature(path):
                            continue
                        modified_at = datetime.fromtimestamp(signature[2] / 1e9, timezone.utc).isoformat()
                    elif self._signature(path) is not None:
                        continue
                    observations.append((key, signature, (item["file_id"], path.name, content, modified_at, False, generation)))
                if observations:
                    self.store.observe_batch(scope, aid, [observation for _, _, observation in observations])
                    for key, signature, _ in observations:
                        self.observed[key] = signature
                        self.settling.pop(key, None)
        with self.workspace_lock:
            self.observed = {key: value for key, value in self.observed.items() if key in seen}
            self.settling = {key: value for key, value in self.settling.items() if key in seen}
        self._refresh_watches(seen)

    def _deliver(self):
        retries = 0
        session = None
        while not self.stop_event.is_set():
            token = self.agent.client.token
            scope = self.agent.activity_scope
            base_url = self.agent.client.base_url
            if session != (scope, token, base_url):
                session = scope, token, base_url
                retries = 0
                self.status = ""
            wait = 1
            if token and scope and not self.agent.client.requires_login:
                try:
                    from annotator_agent.activity_delivery import ActivityDelivery
                    ActivityDelivery(self.agent).deliver_once()
                    retries = 0
                    self.status = self.agent.journal.delivery_status(scope)
                except Exception as exc:
                    if not self.agent.client.requires_login:
                        retries += 1
                        wait = min(60, 2 ** min(retries, 6))
                        self.status = f"Activity sync retrying ({type(exc).__name__})"
                        logger.warning("Annotation activity delivery will retry: %s", type(exc).__name__)
            if self.agent.client.requires_login:
                self.status = "Activity sync paused. Sign in again."
            self.stop_event.wait(wait)

    def _review(self):
        while not self.stop_event.wait(30):
            if not self.agent.client.token or self.agent.client.requires_login:
                continue
            scope = self.agent.activity_scope
            for assignment in self.store.assignments(scope):
                if self.stop_event.is_set() or scope != self.agent.activity_scope:
                    break
                try:
                    self.agent.sync_manifest_rework(assignment["assignment_id"])
                except Exception as exc:
                    logger.debug("Could not refresh annotation review: %s", type(exc).__name__)
                    break
