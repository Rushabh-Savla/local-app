"""Daily check and handoff records for X-AnyLabeling review work."""

import hashlib
import json
from contextlib import closing
from datetime import datetime

from annotator_agent.activity import REWORK_WORKFLOWS, mapped_images

ACCEPTED = {"SUBMITTED", "PENDING_VALIDATION", "VALIDATED", "REANNOTATION_SUBMITTED", "FINALIZED"}


def review_day():
    return datetime.now().astimezone().date().isoformat()


def annotation_signature(content):
    """Hash labels independently of the check mark and editor metadata."""
    if not isinstance(content, dict):
        return None
    if not isinstance(content.get("shapes"), list):
        return None
    labels = []
    for shape in content["shapes"]:
        if not isinstance(shape, dict):
            return None
        points = shape.get("points")
        if not isinstance(points, list) or any(
            not isinstance(point, list) or len(point) != 2
            or any(type(coordinate) not in (int, float) for coordinate in point)
            for point in points
        ):
            return None
        normalized = {
            key: value for key, value in shape.items()
            if key not in {"score", "locked", "points", "flags"}
            and value is not None and value is not False and value not in ("", [], {})
        }
        normalized["shape_type"] = shape.get("shape_type", "polygon")
        if normalized["shape_type"] == "rectangle" and points:
            xs, ys = zip(*points)
            points = [[min(xs), min(ys)], [max(xs), max(ys)]]
        normalized["points"] = [[float(x), float(y)] for x, y in points]
        flags = shape.get("flags")
        normalized["flags"] = {key: value for key, value in flags.items() if value} if isinstance(flags, dict) else {}
        labels.append(json.dumps(normalized, sort_keys=True, ensure_ascii=False))
    flags = content.get("flags")
    image_flags = {key: value for key, value in flags.items() if value} if isinstance(flags, dict) else {}
    signature = [sorted(labels), image_flags]
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()


def read_annotation(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None


class ReviewHandoff:
    def __init__(self, agent):
        self.agent = agent
        self.store = agent.activity
        with closing(self.store.connection()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS review_baselines (
                    scope TEXT NOT NULL, assignment_id INTEGER NOT NULL, image_id INTEGER NOT NULL,
                    label_hash TEXT, PRIMARY KEY(scope, assignment_id, image_id)
                );
                CREATE TABLE IF NOT EXISTS review_daily_images (
                    scope TEXT NOT NULL, assignment_id INTEGER NOT NULL, image_id INTEGER NOT NULL,
                    review_date TEXT NOT NULL, edited INTEGER, submitted_date TEXT,
                    PRIMARY KEY(scope, assignment_id, image_id, review_date)
                );
                CREATE INDEX IF NOT EXISTS review_daily_submissions
                    ON review_daily_images(scope, assignment_id, submitted_date, image_id);
            """)

    def capture_baselines(self, scope, aid, paths, *, replace=False):
        if not scope:
            return
        with closing(self.store.connection()) as conn, conn:
            existing = set() if replace else {
                row[0] for row in conn.execute(
                    "SELECT image_id FROM review_baselines WHERE scope=? AND assignment_id=?", (scope, aid)
                )
            }
            rows = [
                (scope, aid, item["file_id"], annotation_signature(
                    read_annotation(sidecar) if sidecar.is_file() else {"shapes": []}
                ))
                for item, _, sidecar in paths if item["file_id"] not in existing
            ]
            verb = "REPLACE" if replace else "IGNORE"
            conn.executemany(f"INSERT OR {verb} INTO review_baselines VALUES (?, ?, ?, ?)", rows)

    def has_existing_labels(self, scope, aid):
        blank = annotation_signature({"shapes": []})
        with closing(self.store.connection()) as conn:
            return conn.execute("""
                SELECT 1 FROM review_baselines
                WHERE scope=? AND assignment_id=? AND label_hash IS NOT NULL AND label_hash<>?
                LIMIT 1
            """, (scope, aid, blank)).fetchone() is not None

    def record(self, scope, aid, checked):
        """Keep one review per image per day and carry unsent checks across restarts."""
        if not scope or not checked:
            return
        with closing(self.store.connection()) as conn, conn:
            for image_id, content, day in checked:
                key = scope, aid, image_id
                baseline = conn.execute(
                    "SELECT label_hash FROM review_baselines WHERE scope=? AND assignment_id=? AND image_id=?", key
                ).fetchone()
                signature = annotation_signature(content)
                edited = int(baseline[0] != signature) if baseline and baseline[0] and signature else None
                conn.execute("""
                    INSERT INTO review_daily_images(scope, assignment_id, image_id, review_date, edited)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(scope, assignment_id, image_id, review_date)
                    DO UPDATE SET edited=excluded.edited
                    WHERE review_daily_images.submitted_date IS NULL
                """, (*key, day, edited))

    def acknowledge(self, scope, aid, image_ids):
        if not scope:
            return
        with closing(self.store.connection()) as conn, conn:
            for image_id in image_ids:
                conn.execute("""
                    UPDATE review_daily_images SET submitted_date=?
                    WHERE scope=? AND assignment_id=? AND image_id=? AND review_date=(
                        SELECT MAX(review_date) FROM review_daily_images
                        WHERE scope=? AND assignment_id=? AND image_id=?
                    ) AND submitted_date IS NULL
                """, (review_day(), scope, aid, image_id, scope, aid, image_id))

    @staticmethod
    def check_date(sidecar):
        return datetime.fromtimestamp(sidecar.stat().st_mtime).date().isoformat()

    def summary(self, scope, aid, today=None):
        day = today or review_day()
        with closing(self.store.connection()) as conn:
            reviewed, edited, unchanged = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(edited=1), 0), COALESCE(SUM(edited=0), 0)
                FROM review_daily_images WHERE scope=? AND assignment_id=? AND review_date=?
            """, (scope, aid, day)).fetchone()
            submitted = conn.execute("""
                SELECT COUNT(DISTINCT image_id) FROM review_daily_images
                WHERE scope=? AND assignment_id=? AND submitted_date=?
            """, (scope, aid, day)).fetchone()[0]
        if hasattr(self.agent, "journal"):
            exact = set()
            for operation in self.agent.journal.operations(scope, aid, {"stored_exact", "duplicate_exact"}):
                receipt = json.loads(operation["receipt"])
                when = datetime.fromisoformat(receipt["persisted_at"].replace("Z", "+00:00")).astimezone().date().isoformat()
                if when == day:
                    exact.add(operation["file_id"])
            submitted = len(exact)
        return dict(reviewed=reviewed, edited=edited, unchanged=unchanged, submitted=submitted)

    def inspect_workspace(self, scope, aid, *, rework=False):
        rows = self.store.dashboard(scope, aid)
        items = {
            row["image_id"]: row for row in rows
            if (row["workflow"] in REWORK_WORKFLOWS) == rework
        }
        allocated = [{"file_id": row["image_id"], "relative_path": row["relative_path"]} for row in items.values()]
        paths = list(mapped_images(self.agent.workspace_for(aid, scope, rework=rework), allocated))
        checked = []
        cleared = []
        for item, _, sidecar in paths:
            fid = item["file_id"]
            if sidecar.is_file() and self.agent.journal.workspace_acknowledged(
                scope, aid, fid, "rework" if rework else "original", sidecar.read_bytes(),
                self.agent.workspace_for(aid, scope, rework=rework)
            ):
                continue
            data = read_annotation(sidecar)
            if isinstance(data, dict) and data.get("checked") is True:
                try:
                    checked.append((fid, data, self.check_date(sidecar)))
                except OSError:
                    continue
            else:
                cleared.append((scope, aid, fid))
        if cleared:
            with closing(self.store.connection()) as conn, conn:
                conn.executemany("""
                    DELETE FROM review_daily_images
                    WHERE scope=? AND assignment_id=? AND image_id=? AND submitted_date IS NULL
                """, cleared)
        self.record(scope, aid, checked)
        progress = self.agent.progress_for(aid, scope)
        remaining = progress["rework_remaining_count" if rework else "original_remaining_count"] if progress else None
        local = sum(items[item["file_id"]]["workflow"] not in ACCEPTED for item, _, _ in paths)
        return {**self.summary(scope, aid), "ready": len(checked), "remaining": remaining,
                "local_remaining": local, "not_downloaded": max(0, remaining - local) if remaining is not None else None}

    def remove_submitted(self, scope, aid, mapped, accepted_hashes):
        """Release only server-acknowledged pairs from the editable batch."""
        # Legacy image-ID/hash cleanup has no exact operation receipt and cannot
        # coordinate with an external editor. Retain all workspace files.
        return []
