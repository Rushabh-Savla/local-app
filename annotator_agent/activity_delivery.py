"""Versioned delivery adapter: immutable original events are never rewritten."""

import json
import uuid
from contextlib import closing

from annotator_agent.revisions import encode


class ActivityDelivery:
    def __init__(self, agent):
        self.agent = agent

    def device(self, context):
        journal = self.agent.journal
        with closing(journal.connection()) as conn, conn:
            row = conn.execute("SELECT * FROM enrolled_devices WHERE scope=?", (context.scope,)).fetchone()
            if row and row["token"]:
                return row["device_identifier"], row["token"]
            identifier = row["device_identifier"] if row else f"local-{self.agent.activity.device_id}-{context.scope[:12]}"
        response = self.agent.client.enroll_device(identifier, session=context.session)
        self.agent.ensure_context(context)
        if response.get("device_identifier") != identifier or not response.get("token"):
            raise ValueError("Invalid device enrollment response")
        with closing(journal.connection()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO enrolled_devices VALUES (?,?,?)", (context.scope, identifier, response["token"]))
        return identifier, response["token"]

    def prepare(self, context, events, identifier):
        outgoing = []
        with closing(self.agent.journal.connection()) as conn, conn:
            for event in events:
                row = conn.execute("SELECT * FROM activity_wire WHERE source_event_id=? AND scope=?", (event["event_id"], context.scope)).fetchone()
                if row:
                    if row["state"] == "pending":
                        outgoing.append(json.loads(row["payload"]))
                    continue
                reason = None
                if event.get("event_type") not in {"JSON_CREATED", "JSON_UPDATED", "JSON_MODIFIED"}:
                    reason = "Local lifecycle event retained; no matching activity-ingest event type"
                elif type(event.get("lease_generation")) is not int or event["lease_generation"] <= 0:
                    reason = "Historical ownership generation missing; explicit reconciliation required"
                elif event.get("annotator_id") != context.user_id:
                    reason = "Event identity differs from authenticated user"
                if reason:
                    conn.execute("INSERT INTO activity_wire VALUES (?,?,NULL,'held',NULL,?)", (event["event_id"], context.scope, reason))
                    continue
                project = event.get("project_id")
                try:
                    project = str(uuid.UUID(str(project))) if project else None
                except ValueError:
                    conn.execute("INSERT INTO activity_wire VALUES (?,?,NULL,'held',NULL,?)",
                                 (event["event_id"], context.scope, "Legacy project identity cannot be verified"))
                    continue
                stream_key = (context.scope, event["assignment_id"], event["image_id"], event["lease_generation"])
                blocked = conn.execute("SELECT 1 FROM activity_stream_blocks WHERE scope=? AND assignment_id=? AND file_id=? AND generation=?", stream_key).fetchone()
                if blocked:
                    conn.execute("INSERT INTO activity_wire VALUES (?,?,NULL,'held',NULL,?)",
                                 (event["event_id"], context.scope, "Activity stream requires explicit version reconciliation"))
                    continue
                previous = conn.execute("SELECT version FROM activity_streams WHERE scope=? AND assignment_id=? AND file_id=? AND generation=?", stream_key).fetchone()
                version = (previous[0] if previous else 0) + 1
                wire = {"event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "local-activity-v2:" + event["event_id"])),
                        "event_type": "JSON_CREATED" if version == 1 else "JSON_MODIFIED",
                        "annotator_id": context.user_id, "device_id": identifier, "project_id": project,
                        "assignment_id": event["assignment_id"], "image_id": event["image_id"],
                        "lease_generation": event["lease_generation"], "annotation_version": version,
                        "file_checksum": event["checksum"], "annotation_metadata": event.get("annotation_metadata", {}),
                        "event_timestamp": event["event_timestamp"]}
                raw = encode(wire)
                if len(raw.encode("utf-8")) > 500 * 1024:
                    conn.execute("INSERT INTO activity_wire VALUES (?,?,?,'held',NULL,?)",
                                 (event["event_id"], context.scope, raw, "Metadata exceeds activity HTTP limit"))
                    continue
                conn.execute("INSERT INTO activity_wire VALUES (?,?,?,'pending',NULL,NULL)", (event["event_id"], context.scope, raw))
                conn.execute("INSERT OR REPLACE INTO activity_streams VALUES (?,?,?,?,?)", (*stream_key, version))
                outgoing.append(wire)
        batches = []
        for wire in outgoing:
            if not batches or len(batches[-1]) >= 50 or len(encode({"events": batches[-1] + [wire]}).encode("utf-8")) > 500 * 1024:
                batches.append([])
            batches[-1].append(wire)
        return batches

    def apply(self, scope, sent, response):
        results = response.get("results")
        if not isinstance(results, list):
            raise ValueError("Activity per-event results missing")
        sent_ids = {event["event_id"] for event in sent}
        seen = set()
        duplicates = {r.get("event_id") for r in results if isinstance(r, dict)
                      and sum(isinstance(other, dict) and other.get("event_id") == r.get("event_id") for other in results) > 1}
        with closing(self.agent.journal.connection()) as conn, conn:
            rows = conn.execute("SELECT source_event_id,payload FROM activity_wire WHERE scope=? AND state='pending'", (scope,)).fetchall()
            original = {json.loads(row["payload"])["event_id"]: row["source_event_id"] for row in rows}
            for result in results:
                if not isinstance(result, dict):
                    continue
                eid = result.get("event_id")
                status = result.get("status")
                if eid not in sent_ids or eid not in original or eid in duplicates or status not in {"accepted", "duplicate", "rejected"}:
                    continue
                seen.add(eid)
                conn.execute("UPDATE activity_wire SET state=?,receipt=?,reason=? WHERE scope=? AND source_event_id=?",
                             ("rejected" if status == "rejected" else "delivered", encode(result), result.get("reason"), scope, original[eid]))
                # Delivery markers change; original event payload/bytes remain untouched.
                if status in {"accepted", "duplicate"}:
                    conn.execute("UPDATE activity_events SET acknowledged_at=datetime('now') WHERE scope=? AND event_id=?", (scope, original[eid]))
                else:
                    conn.execute("UPDATE activity_events SET rejected_reason=? WHERE scope=? AND event_id=?", (result.get("reason") or "rejected", scope, original[eid]))
                    payload = next(event for event in sent if event["event_id"] == eid)
                    conn.execute("INSERT OR REPLACE INTO activity_stream_blocks VALUES (?,?,?,?,?)",
                                 (scope, payload["assignment_id"], payload["image_id"], payload["lease_generation"], result.get("reason")))
        return seen == sent_ids

    def deliver_once(self):
        context = self.agent.operation_context()
        events = self.agent.activity.pending(context.scope)
        if not events:
            return
        identifier, token = self.device(context)
        for batch in self.prepare(context, events, identifier):
            self.agent.ensure_context(context)
            try:
                response = self.agent.client.sync_annotation_activity(batch, **context.session, device_token=token)
            except Exception as exc:
                if getattr(getattr(exc, "response", None), "status_code", None) == 403:
                    with closing(self.agent.journal.connection()) as conn, conn:
                        conn.execute("UPDATE enrolled_devices SET token=NULL WHERE scope=?", (context.scope,))
                raise
            if not self.apply(context.scope, batch, response):
                raise ValueError("Incomplete activity receipt; missing events remain pending")
            self.agent.ensure_context(context)
