"""Durable, scoped revision journal. No receipt or migration deletes source data."""

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def retain_source(conn, scope, aid, fid, source):
    conn.execute("""INSERT OR IGNORE INTO source_revisions VALUES (?,?,?,?,?,?,?)""",
                 (str(uuid.uuid4()), scope, aid, fid, hashlib.sha256(source).hexdigest(), source, time.time()))


@dataclass(frozen=True)
class OperationContext:
    base_url: str
    user_id: int
    scope: str
    epoch: int
    token: str = field(repr=False)

    @property
    def session(self):
        return {"base_url": self.base_url, "token": self.token}


class RevisionJournal:
    def __init__(self, cache):
        self.cache = cache
        with closing(self.connection()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS client_migrations(version INTEGER PRIMARY KEY, applied_at REAL);
                CREATE TABLE IF NOT EXISTS legacy_inventory(
                    source_table TEXT, source_key TEXT, record TEXT NOT NULL,
                    PRIMARY KEY(source_table, source_key));
                CREATE TABLE IF NOT EXISTS scoped_manifests(
                    scope TEXT, assignment_id INTEGER, payload TEXT NOT NULL,
                    updated_at REAL NOT NULL, PRIMARY KEY(scope, assignment_id));
                CREATE TABLE IF NOT EXISTS scoped_items(
                    scope TEXT, assignment_id INTEGER, file_id INTEGER,
                    metadata TEXT NOT NULL, member INTEGER NOT NULL DEFAULT 1,
                    eligible INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope, assignment_id, file_id));
                CREATE TABLE IF NOT EXISTS source_revisions(
                    revision_id TEXT PRIMARY KEY, scope TEXT NOT NULL, assignment_id INTEGER,
                    file_id INTEGER, source_sha256 TEXT, source BLOB NOT NULL, created_at REAL,
                    UNIQUE(scope, assignment_id, file_id, source_sha256));
                CREATE TABLE IF NOT EXISTS revision_operations(
                    operation_id TEXT PRIMARY KEY, scope TEXT NOT NULL, assignment_id INTEGER,
                    file_id INTEGER, client_revision_id TEXT NOT NULL, generation INTEGER NOT NULL,
                    item TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'prepared', receipt TEXT,
                    created_at REAL, UNIQUE(scope, client_revision_id, generation, item));
                CREATE INDEX IF NOT EXISTS revision_pending ON revision_operations(scope, assignment_id, state);
                CREATE TABLE IF NOT EXISTS scoped_progress(
                    scope TEXT, assignment_id INTEGER, payload TEXT NOT NULL, updated_at REAL,
                    PRIMARY KEY(scope, assignment_id));
                CREATE TABLE IF NOT EXISTS activity_wire(
                    source_event_id TEXT PRIMARY KEY, scope TEXT NOT NULL, payload TEXT,
                    state TEXT NOT NULL, receipt TEXT, reason TEXT);
                CREATE TABLE IF NOT EXISTS enrolled_devices(
                    scope TEXT PRIMARY KEY, device_identifier TEXT NOT NULL, token TEXT);
                CREATE TABLE IF NOT EXISTS workspace_contexts(
                    scope TEXT, assignment_id INTEGER, file_id INTEGER, queue TEXT,
                    generation INTEGER NOT NULL, metadata TEXT NOT NULL,
                    PRIMARY KEY(scope, assignment_id, file_id, queue));
                CREATE TABLE IF NOT EXISTS activity_streams(
                    scope TEXT, assignment_id INTEGER, file_id INTEGER, generation INTEGER,
                    version INTEGER NOT NULL,
                    PRIMARY KEY(scope, assignment_id, file_id, generation));
                CREATE TABLE IF NOT EXISTS activity_stream_blocks(
                    scope TEXT, assignment_id INTEGER, file_id INTEGER, generation INTEGER, reason TEXT,
                    PRIMARY KEY(scope, assignment_id, file_id, generation));
                CREATE TABLE IF NOT EXISTS workspace_versions(
                    scope TEXT, assignment_id INTEGER, queue TEXT, path TEXT, active INTEGER,
                    PRIMARY KEY(scope, assignment_id, queue, path));
                CREATE TABLE IF NOT EXISTS workspace_bindings(
                    scope TEXT, assignment_id INTEGER, file_id INTEGER, queue TEXT, path TEXT,
                    generation INTEGER NOT NULL, metadata TEXT NOT NULL,
                    PRIMARY KEY(scope, assignment_id, file_id, queue, path));
            """)
            # Additive and restartable: retain every legacy row verbatim as evidence.
            # No unscoped row becomes authoritative merely because a user logs in.
            for table in ("cached_manifests", "local_items", "sync_queue"):
                rows = conn.execute(f"SELECT rowid AS legacy_rowid, * FROM {table}").fetchall()
                for row in rows:
                    conn.execute("INSERT OR IGNORE INTO legacy_inventory VALUES (?,?,?)",
                                 (table, str(row["legacy_rowid"]), encode(dict(row))))
            conn.execute("INSERT OR IGNORE INTO client_migrations VALUES (1,?)", (time.time(),))

    def capture_source(self, scope, aid, fid, source):
        with closing(self.connection()) as conn, conn:
            retain_source(conn, scope, aid, fid, source)

    def workspace_paths(self, scope, aid, queue, *, active_only=False):
        with closing(self.connection()) as conn:
            return [row[0] for row in conn.execute("SELECT path FROM workspace_versions WHERE scope=? AND assignment_id=? AND queue=?" +
                                                  (" AND active=1" if active_only else ""), (scope, aid, queue))]

    def workspace_generations(self, scope, aid):
        with closing(self.connection()) as conn:
            return {(row["path"], row["file_id"]): row["generation"] for row in conn.execute(
                "SELECT path,file_id,generation FROM workspace_bindings WHERE scope=? AND assignment_id=?", (scope, aid))}

    def register_workspace(self, scope, aid, queue, path):
        with closing(self.connection()) as conn, conn:
            conn.execute("UPDATE workspace_versions SET active=0 WHERE scope=? AND assignment_id=? AND queue=?", (scope, aid, queue))
            conn.execute("INSERT OR REPLACE INTO workspace_versions VALUES (?,?,?,?,1)", (scope, aid, queue, str(path)))

    def bind_workspace(self, scope, aid, generation, item, path=None):
        with closing(self.connection()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO workspace_contexts VALUES (?,?,?,?,?,?)",
                         (scope, aid, item["file_id"], item["queue"], generation, encode(item)))
            if path is not None:
                conn.execute("INSERT OR IGNORE INTO workspace_bindings VALUES (?,?,?,?,?,?,?)",
                             (scope, aid, item["file_id"], item["queue"], str(path), generation, encode(item)))

    def workspace_context(self, scope, aid, fid, queue, path=None):
        with closing(self.connection()) as conn:
            if path is None:
                active = self.workspace_paths(scope, aid, queue, active_only=True)
                path = active[0] if active else None
            if path is not None:
                row = conn.execute("SELECT generation,metadata FROM workspace_bindings WHERE scope=? AND assignment_id=? AND file_id=? AND queue=? AND path=?",
                                   (scope, aid, fid, queue, str(path))).fetchone()
                return (row["generation"], json.loads(row["metadata"])) if row else None
            row = conn.execute("SELECT * FROM workspace_contexts WHERE scope=? AND assignment_id=? AND file_id=? AND queue=?",
                               (scope, aid, fid, queue)).fetchone()
            return (row["generation"], json.loads(row["metadata"])) if row else None

    def workspace_acknowledged(self, scope, aid, fid, queue, source, path):
        context = self.workspace_context(scope, aid, fid, queue, path)
        if context is None:
            return False
        generation, metadata = context
        digest = hashlib.sha256(source).hexdigest()
        with closing(self.connection()) as conn:
            rows = conn.execute("""SELECT o.item FROM source_revisions r JOIN revision_operations o ON o.client_revision_id=r.revision_id
                WHERE r.scope=? AND r.assignment_id=? AND r.file_id=? AND r.source_sha256=? AND o.generation=?
                AND o.state IN ('stored_exact','duplicate_exact')""", (scope, aid, fid, digest, generation))
            return any((item := json.loads(row[0])).get("queue") == queue
                       and item.get("base_revision_id") == metadata.get("latest_revision_id")
                       and item.get("work_round_id") == metadata.get("work_round_id") for row in rows)

    def connection(self):
        conn = self.cache._get_connection()
        conn.row_factory = sqlite3.Row
        return conn

    def register_manifest(self, scope, manifest):
        if manifest.get("complete") is not True:
            raise ValueError("Incomplete manifest; previous membership and annotations retained")
        items = manifest.get("items")
        if not isinstance(items, list) or manifest.get("returned_count") != len(items):
            raise ValueError("Manifest row count is invalid")
        if len({item["file_id"] for item in items}) != len(items):
            raise ValueError("Duplicate manifest image IDs")
        if manifest.get("scope") not in {"remaining_work", "full_current_membership"}:
            raise ValueError("Manifest scope is unsupported; client requires the progress backend")
        if "progress" not in manifest:
            raise ValueError("Manifest progress missing")
        self.validate_progress(manifest["progress"])
        aid = manifest["assignment_id"]
        with closing(self.connection()) as conn, conn:
            if manifest["scope"] == "full_current_membership":
                conn.execute("UPDATE scoped_items SET member=0, eligible=0 WHERE scope=? AND assignment_id=?", (scope, aid))
            else:
                conn.execute("UPDATE scoped_items SET eligible=0 WHERE scope=? AND assignment_id=?", (scope, aid))
            for item in items:
                conn.execute("""INSERT INTO scoped_items VALUES (?,?,?,?,1,?)
                    ON CONFLICT(scope,assignment_id,file_id) DO UPDATE SET
                    metadata=excluded.metadata,member=1,eligible=excluded.eligible""",
                             (scope, aid, item["file_id"], encode(item), int(item.get("queue") in {"original", "rework"})))
            conn.execute("INSERT OR REPLACE INTO scoped_manifests VALUES (?,?,?,?)", (scope, aid, encode(manifest), time.time()))
            conn.execute("INSERT OR REPLACE INTO scoped_progress VALUES (?,?,?,?)",
                         (scope, aid, encode(manifest["progress"]), time.time()))

    def items(self, scope, aid, *, eligible_only=False):
        with closing(self.connection()) as conn:
            rows = conn.execute("SELECT * FROM scoped_items WHERE scope=? AND assignment_id=?" +
                                (" AND member=1 AND eligible=1" if eligible_only else ""), (scope, aid))
            return [{**json.loads(row["metadata"]), "_member": bool(row["member"]),
                     "_eligible": bool(row["eligible"])} for row in rows]

    @staticmethod
    def validate_progress(progress):
        required = ("assigned_current_count", "lifetime_submitted_count", "submitted_ever_current_count",
                    "original_remaining_count", "rework_remaining_count", "history_unknown_count")
        if any(type(progress.get(key)) is not int or progress[key] < 0 for key in required):
            raise ValueError("Progress counters unavailable; retaining last known values")
        if progress.get("history_coverage") not in {"complete", "partial"} or any(
            type(progress.get(key)) is not bool for key in ("status_inconsistent", "work_available")
        ):
            raise ValueError("Incomplete progress contract")

    def save_progress(self, scope, aid, progress):
        self.validate_progress(progress)
        with closing(self.connection()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO scoped_progress VALUES (?,?,?,?)", (scope, aid, encode(progress), time.time()))

    def progress(self, scope, aid):
        with closing(self.connection()) as conn:
            row = conn.execute("SELECT payload FROM scoped_progress WHERE scope=? AND assignment_id=?", (scope, aid)).fetchone()
            return json.loads(row[0]) if row else None

    def legacy_record_count(self):
        with closing(self.connection()) as conn:
            return conn.execute("SELECT count(*) FROM legacy_inventory").fetchone()[0]

    def delivery_status(self, scope):
        with closing(self.connection()) as conn:
            rows = conn.execute("SELECT state,count(*) FROM activity_wire WHERE scope=? AND state IN ('held','rejected') GROUP BY state", (scope,)).fetchall()
        return "; ".join(f"{count} activity events {state} for review" for state, count in rows)

    def freeze(self, context, aid, generation, item, source, outgoing):
        """Commit exact source and finalized outgoing bytes before any network send."""
        digest = hashlib.sha256(source).hexdigest()
        payload = encode(outgoing)
        if len(payload) > 8 * 1024 * 1024:
            raise ValueError("Annotation exceeds the exact-protocol character limit")
        with closing(self.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO source_revisions VALUES (?,?,?,?,?,?,?)",
                         (str(uuid.uuid4()), context.scope, aid, item["file_id"], digest, source, time.time()))
            revision = conn.execute("""SELECT revision_id FROM source_revisions WHERE
                scope=? AND assignment_id=? AND file_id=? AND source_sha256=?""",
                                    (context.scope, aid, item["file_id"], digest)).fetchone()[0]
            frozen = {"client_revision_id": revision, "file_id": item["file_id"], "queue": item["queue"],
                      "work_round_id": item["work_round_id"], "base_revision_id": item.get("latest_revision_id"),
                      "submitted_payload_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
                      "annotation_utf8": payload}
            # Identical source + context resumes its original operation, never a new ID.
            for row in conn.execute("SELECT * FROM revision_operations WHERE scope=? AND client_revision_id=? AND generation=?",
                                    (context.scope, revision, generation)):
                previous = json.loads(row["item"])
                if {k: v for k, v in previous.items() if k != "operation_id"} == frozen:
                    return dict(row)
            operation_id = str(uuid.uuid4())
            frozen["operation_id"] = operation_id
            conn.execute("INSERT INTO revision_operations(operation_id,scope,assignment_id,file_id,client_revision_id,generation,item,created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (operation_id, context.scope, aid, item["file_id"], revision, generation, encode(frozen), time.time()))
            return dict(conn.execute("SELECT * FROM revision_operations WHERE operation_id=?", (operation_id,)).fetchone())

    def operations(self, scope, aid, states=None):
        with closing(self.connection()) as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM revision_operations WHERE scope=? AND assignment_id=? ORDER BY created_at", (scope, aid))]
        return [row for row in rows if states is None or row["state"] in states]

    def unknown(self, scope, operation_id):
        with closing(self.connection()) as conn, conn:
            conn.execute("UPDATE revision_operations SET state='unknown' WHERE scope=? AND operation_id=? AND state IN ('prepared','unknown')", (scope, operation_id))

    def apply_receipts(self, scope, operations, response):
        if response.get("protocol_version") != 2 or not isinstance(response.get("results"), list):
            raise ValueError("Exact revision receipts missing; no annotations acknowledged")
        expected = {op["operation_id"]: op for op in operations if op["scope"] == scope}
        counts = {}
        for result in response["results"]:
            if isinstance(result, dict):
                oid = result.get("operation_id")
                counts[oid] = counts.get(oid, 0) + 1
        acknowledged = []
        with closing(self.connection()) as conn, conn:
            for result in response["results"]:
                if not isinstance(result, dict):
                    continue
                oid = result.get("operation_id")
                if oid not in expected or counts[oid] != 1:
                    continue
                op = expected[oid]
                item = json.loads(op["item"])
                identity = {"operation_id": oid, "client_revision_id": op["client_revision_id"],
                            "assignment_id": op["assignment_id"], "file_id": op["file_id"],
                            "ownership_generation": op["generation"], "work_round_id": item["work_round_id"]}
                if any(type(result.get(k)) is not type(v) or result[k] != v for k, v in identity.items()):
                    continue
                state = result.get("status")
                if state in {"stored_exact", "duplicate_exact"}:
                    if (result.get("stored_payload_sha256") != item["submitted_payload_sha256"]
                            or type(result.get("server_revision_id")) is not int
                            or result["server_revision_id"] <= 0 or not result.get("persisted_at")):
                        continue
                    try:
                        datetime.fromisoformat(result["persisted_at"].replace("Z", "+00:00"))
                    except (ValueError, TypeError, AttributeError):
                        continue
                    acknowledged.append(op)
                elif state not in {"revision_conflict", "ownership_conflict", "validation_rejected"}:
                    continue
                conn.execute("UPDATE revision_operations SET state=?,receipt=? WHERE scope=? AND operation_id=?",
                             (state, encode(result), scope, oid))
        return acknowledged

    def source_acknowledged(self, scope, aid, fid, source):
        digest = hashlib.sha256(source).hexdigest()
        with closing(self.connection()) as conn:
            return conn.execute("""SELECT 1 FROM source_revisions r JOIN revision_operations o
                ON o.client_revision_id=r.revision_id AND o.scope=r.scope
                WHERE r.scope=? AND r.assignment_id=? AND r.file_id=? AND r.source_sha256=?
                AND o.state IN ('stored_exact','duplicate_exact') LIMIT 1""", (scope, aid, fid, digest)).fetchone() is not None
