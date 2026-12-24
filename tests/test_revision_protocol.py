import copy
import hashlib
import json
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from annotator_agent.agent import AnnotatorAgent, _prepare_submission_task_types
from annotator_agent.activity_delivery import ActivityDelivery
from annotator_agent.local_cache import LocalAgentCache
from annotator_agent.revisions import RevisionJournal
from annotator_agent.storage import SsdArchiveStore


@pytest.fixture
def agent(tmp_path):
    with patch("annotator_agent.agent.ram_root_dir", return_value=tmp_path / "ram"):
        agent = AnnotatorAgent(server_url="https://fixture.invalid", local_root=str(tmp_path))
    agent.client.token = "fixture.eyJ1aWQiOjEwfQ.fixture"
    agent._save_token(agent.client.token, "owner")
    yield agent
    agent.client._client.close()


def progress(**overrides):
    return dict(assigned_current_count=2000, lifetime_submitted_count=200,
                submitted_ever_current_count=200, original_remaining_count=1800,
                rework_remaining_count=0, history_unknown_count=0, history_coverage="complete",
                status_inconsistent=False, work_available=True, **overrides)


def item():
    return dict(file_id=1, relative_path="frame.jpg", ordinal=1, size=5, item_state="ANNOTATING",
                queue="original", work_round_id="52:3:original", latest_revision_id=None)


def manifest(items=None, scope="remaining_work"):
    items = [item()] if items is None else items
    return dict(assignment_id=52, annotator_id=10, project_id=None, lease_generation=3,
                catalog_version="v1", items=items, total_count=len(items), returned_count=len(items),
                scope=scope, complete=True, progress=progress())


def receipt(op, **changes):
    frozen = json.loads(op["item"])
    value = dict(operation_id=op["operation_id"], client_revision_id=op["client_revision_id"],
                 assignment_id=op["assignment_id"], file_id=op["file_id"], ownership_generation=op["generation"],
                 work_round_id=frozen["work_round_id"], status="stored_exact", server_revision_id=123,
                 stored_payload_sha256=frozen["submitted_payload_sha256"], persisted_at="2026-12-24T12:00:00+00:00")
    value.update(changes)
    return value


def freeze(agent, source=b'{"shapes": []}'):
    return agent.journal.freeze(agent.operation_context(), 52, 3, item(), source, json.loads(source))


def test_older_ssd_receipt_preserves_newer_revision_and_all_file_bytes(tmp_path):
    store = SsdArchiveStore(tmp_path / "state.db", tmp_path / "archive")
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"image")
    _, old_json, old = store.commit_passed_pair("scope", 52, 1, image.name, image, {"shapes": [], "description": "A"})
    old_bytes = old_json.read_bytes()
    _, sidecar, new = store.commit_passed_pair("scope", 52, 1, image.name, image, {"shapes": [], "description": "B"})
    before = sidecar.read_bytes()
    store.mark_submitted("scope", 52, 1, old)
    row = store.get_passed_pairs("scope", 52)[1]
    assert sidecar.read_bytes() == before
    assert row["revision_hash"] == new and row["submitted_at"] is None
    store.mark_submitted("scope", 52, 1, new)
    assert sidecar.read_bytes() == before
    assert store.get_passed_pairs("scope", 52)[1]["submitted_revision_hash"] == new
    assert old_json.read_bytes() == old_bytes
    with closing(store._connect()) as conn:
        metadata = conn.execute("SELECT record FROM ssd_pair_metadata_history WHERE revision_hash=?", (old,)).fetchone()[0]
    assert json.loads(metadata)["revision_hash"] == old
    assert Path(json.loads(metadata)["json_path"]).read_bytes() == old_bytes


@pytest.mark.parametrize("field,value", [
    ("operation_id", "other"), ("client_revision_id", "other"), ("assignment_id", 99),
    ("file_id", 2), ("ownership_generation", 4), ("work_round_id", "52:4:original"),
    ("stored_payload_sha256", "f" * 64), ("server_revision_id", None), ("persisted_at", None),
    ("status", "success"),
])
def test_mismatched_receipt_never_acknowledges(agent, field, value):
    op = freeze(agent)
    response = dict(protocol_version=2, results=[receipt(op, **{field: value})])
    assert agent.journal.apply_receipts(agent.activity_scope, [op], response) == []
    assert agent.journal.operations(agent.activity_scope, 52)[0]["state"] == "prepared"


def test_sources_payloads_and_operations_survive_restart_without_mutation(agent):
    source = b'{"shapes": [], "flags": {"task_type": false}}'
    outgoing = [{"annotation_json": json.loads(source)}]
    _prepare_submission_task_types(outgoing, "OBJECT_DETECTION")
    op = agent.journal.freeze(agent.operation_context(), 52, 3, item(), source, outgoing[0]["annotation_json"])
    frozen = json.loads(op["item"])
    assert frozen["submitted_payload_sha256"] == hashlib.sha256(frozen["annotation_utf8"].encode()).hexdigest()
    assert json.loads(frozen["annotation_utf8"])["flags"]["task_type"] == "OBJECT_DETECTION"
    reopened = RevisionJournal(agent.cache)
    assert reopened.freeze(agent.operation_context(), 52, 3, item(), source, outgoing[0]["annotation_json"])["item"] == op["item"]
    with closing(reopened.connection()) as conn:
        assert conn.execute("SELECT source FROM source_revisions").fetchone()[0] == source


def test_remaining_full_and_failed_snapshots_preserve_local_history(agent):
    m = manifest()
    agent._register_manifest(m, agent.activity_scope)
    m2 = manifest([])
    agent._register_manifest(m2, agent.activity_scope)
    assert len(agent.activity.items(agent.activity_scope, 52)) == 1
    assert not agent.journal.items(agent.activity_scope, 52, eligible_only=True)
    incomplete = manifest([], scope="full_current_membership")
    incomplete["complete"] = False
    with pytest.raises(ValueError):
        agent._register_manifest(incomplete, agent.activity_scope)
    assert agent.journal.items(agent.activity_scope, 52)[0]["_member"]
    agent._register_manifest(manifest([], scope="full_current_membership"), agent.activity_scope)
    assert not agent.journal.items(agent.activity_scope, 52)[0]["_member"]
    assert agent.progress_for(52)["lifetime_submitted_count"] == 200


def test_migration_preserves_ambiguous_rows_and_queued_bytes_on_reopen(tmp_path):
    cache = LocalAgentCache(tmp_path / "state.db")
    with closing(cache._get_connection()) as conn, conn:
        conn.execute("INSERT INTO sync_queue(assignment_id,file_id,payload,created_at) VALUES(52,1,?,1)", ('{"keep":"exact bytes"}',))
    for _ in range(2):
        journal = RevisionJournal(cache)
    with closing(journal.connection()) as conn:
        assert conn.execute("SELECT payload FROM sync_queue").fetchone()[0] == '{"keep":"exact bytes"}'
        assert conn.execute("SELECT count(*) FROM legacy_inventory WHERE source_table='sync_queue'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM scoped_progress").fetchone()[0] == 0


def test_context_switch_cannot_redirect_frozen_operation(agent):
    context = agent.operation_context()
    op = freeze(agent)
    agent.client.base_url = "https://another.invalid"
    agent.user_id = 20
    agent._save_token("fixture.eyJ1aWQiOjIwfQ.fixture", "other")
    agent.client.token = "fixture.eyJ1aWQiOjIwfQ.fixture"
    with pytest.raises(RuntimeError):
        agent.ensure_context(context)
    assert not agent.journal.operations(agent.activity_scope, 52)
    assert agent.journal.operations(context.scope, 52)[0]["item"] == op["item"]


def test_mixed_activity_receipts_preserve_events_and_expected_version(agent):
    agent._register_manifest(manifest(), agent.activity_scope)
    original = []
    for index in range(3):
        event = dict(event_id=str(__import__('uuid').uuid4()), event_type="JSON_UPDATED", lease_generation=3,
                     annotator_id=10, project_id=None, assignment_id=52, image_id=1,
                     checksum=hashlib.sha256(str(index).encode()).hexdigest(), annotation_metadata={"shapes": [], "flags": {}},
                     event_timestamp="2026-12-24T12:00:00+00:00")
        original.append(copy.deepcopy(event))
    delivery = ActivityDelivery(agent)
    batch, = delivery.prepare(agent.operation_context(), original, "test-device")
    response = {"results": [dict(event_id=row["event_id"], status=status, reason="version_gap" if status == "rejected" else None,
                                 expected_version=2 if status == "rejected" else None)
                             for row, status in zip(batch, ["accepted", "duplicate", "rejected"])]}
    assert delivery.apply(agent.activity_scope, batch, response)
    with closing(agent.journal.connection()) as conn:
        rows = conn.execute("SELECT * FROM activity_wire ORDER BY rowid").fetchall()
    assert [row["state"] for row in rows] == ["delivered", "delivered", "rejected"]
    assert json.loads(rows[-1]["receipt"])["expected_version"] == 2
    assert "lease_generation" in original[0] and original[0]["event_type"] == "JSON_UPDATED"


def test_historical_event_without_generation_is_held_not_fabricated(agent):
    event = {"event_id": "old", "event_type": "JSON_UPDATED"}
    assert ActivityDelivery(agent).prepare(agent.operation_context(), [event], "device") == []
    with closing(agent.journal.connection()) as conn:
        assert conn.execute("SELECT state FROM activity_wire").fetchone()[0] == "held"


def test_activity_batches_are_bounded_and_adapted_payloads_are_frozen(agent):
    original = [dict(event_id=str(__import__('uuid').uuid4()), event_type="JSON_UPDATED", lease_generation=3,
                     annotator_id=10, project_id=None, assignment_id=52, image_id=1,
                     checksum=hashlib.sha256(str(i).encode()).hexdigest(), annotation_metadata={},
                     event_timestamp="2026-12-24T12:00:00+00:00") for i in range(120)]
    before = copy.deepcopy(original)
    delivery = ActivityDelivery(agent)
    batches = delivery.prepare(agent.operation_context(), original, "device")
    assert [len(batch) for batch in batches] == [50, 50, 20]
    assert [event["annotation_version"] for batch in batches for event in batch] == list(range(1, 121))
    assert delivery.prepare(agent.operation_context(), original, "device") == batches
    assert original == before


def test_aggregate_receipt_does_not_acknowledge_any_snapshot(agent):
    op = freeze(agent)
    with pytest.raises(ValueError):
        agent.journal.apply_receipts(agent.activity_scope, [op], {"submitted_count": 1, "validation_errors": []})
    assert agent.journal.operations(agent.activity_scope, 52)[0]["state"] == "prepared"


def test_retained_workspace_monitor_uses_original_generation_not_latest_manifest(agent):
    old = agent.workspace_for(52)
    old.mkdir(parents=True)
    (old / "frame.jpg").write_bytes(b"image")
    raw = b'{"shapes": [], "flags": {}, "description": "retained edit"}'
    (old / "frame.json").write_bytes(raw)
    agent.journal.register_workspace(agent.activity_scope, 52, "original", old)
    agent.journal.bind_workspace(agent.activity_scope, 52, 3, item(), old)
    fresh = old / "sessions" / "fresh"
    fresh.mkdir(parents=True)
    agent.journal.register_workspace(agent.activity_scope, 52, "original", fresh)
    changed = manifest()
    changed["lease_generation"] = 4
    agent._register_manifest(changed, agent.activity_scope)
    with patch("annotator_agent.activity.time.monotonic", return_value=1):
        agent.activity_service.scan()
    with patch("annotator_agent.activity.time.monotonic", return_value=2):
        agent.activity_service.scan()
    events = agent.activity.pending(agent.activity_scope)
    assert events and events[0]["lease_generation"] == 3
    assert events[0]["checksum"] == hashlib.sha256(raw).hexdigest()
    assert (old / "frame.json").read_bytes() == raw
