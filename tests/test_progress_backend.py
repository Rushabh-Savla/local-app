"""Real migrated backend tests; only enabled inside the disposable test runner."""

import hashlib
import json
import os
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

BACKEND = os.getenv("ANNOTATION_DISPOSABLE_BACKEND")
if not BACKEND:
    pytest.skip("Run scripts/test_progress_backend.sh for disposable PostgreSQL integration", allow_module_level=True)

sys.path.insert(0, str(Path(BACKEND) / "tests"))
from test_cross_device_progress import system  # noqa: E402,F401 -- disposable backend fixture
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.annotation.models import Assignment, AssignmentItem, AnnotationSubmission, FirstSubmission
from app.auth import users_router
from app.annotation_activity import router as activity_router

from annotator_agent.agent import AnnotatorAgent
from annotator_agent.activity_delivery import ActivityDelivery


@pytest.fixture
def workstation(system, tmp_path):
    s = system
    s.app.include_router(users_router.router)
    s.app.include_router(activity_router.router)
    devices = []

    def create(name, user=None):
        root = tmp_path / name
        with patch("annotator_agent.agent.ram_root_dir", return_value=root / "ram"):
            agent = AnnotatorAgent(server_url="http://testserver", local_root=str(root))
        agent.client._client.close()
        agent.client._client = s.login(user) if user else s.login()
        me = agent.client._client.get("/api/v1/auth/me").json()
        agent.login(me["username"], "disposable-test-password")
        agent.list_assignments()
        agent.sync_manifest_rework(s.aid)
        devices.append(agent)
        return agent

    yield create
    for agent in devices:
        agent.client._client.close()


def seed_images(s, count=200):
    directory = s.tmp / "cache" / f"assignment_{s.aid}" / "images"
    for i in range(count):
        (directory / f"{i}.jpg").write_bytes(b"fixture")


def label(agent, s, index=0, *, rework=False, description="A"):
    path = agent.workspace_for(s.aid, rework=rework) / f"{index}.json"
    data = {"imagePath": f"{index}.jpg", "checked": True, "description": description,
            "flags": {}, "shapes": [{"label": "car", "shape_type": "rectangle", "points": [[0, 0], [10, 10]]}]}
    raw = json.dumps(data, indent=2).encode()
    path.write_bytes(raw)
    return path, raw


def test_two_workstations_200_of_2000_relogin_dates_and_web(system, workstation):
    s = system
    seed_images(s)
    a = workstation("one")
    assert a.fetch_batch(s.aid, limit=200) == 200
    sources = [label(a, s, i) for i in range(200)]
    result = a.sync_annotations(s.aid, 1, checked_only=True)
    assert result["submitted_now"] == 200 and result["errors"] == 0
    assert all(path.read_bytes() == raw for path, raw in sources)
    operations = a.journal.operations(a.activity_scope, s.aid)
    assert len(operations) == 200 and {op["state"] for op in operations} == {"stored_exact"}
    with closing(a.journal.connection()) as conn:
        assert conn.execute("SELECT count(DISTINCT client_revision_id) FROM revision_operations").fetchone()[0] == 200
    b = workstation("two")
    p = b.progress_for(s.aid)
    assert (p["assigned_current_count"], p["lifetime_submitted_count"], p["original_remaining_count"]) == (2000, 200, 1800)
    with s.login() as web:
        assert web.get(f"/api/v1/annotation/assignments/{s.aid}").json()["progress"] == p
    for _ in range(2):
        me = b.client.get_me()
        before = b.activity_scope
        b.login(me["username"], "disposable-test-password")
        b.refresh_assignment(s.aid)
        assert b.activity_scope == before and b.progress_for(s.aid) == p
    with patch("annotator_agent.review.review_day", return_value="2099-01-01"):
        assert b.review.summary(b.activity_scope, s.aid)["submitted"] == 0
        assert b.progress_for(s.aid)["lifetime_submitted_count"] == 200
    with Session(s.engine) as db:
        facts = db.scalars(select(FirstSubmission).where(FirstSubmission.assignment_id == s.aid)).all()
        for fact in facts:
            fact.submitted_at = datetime.now(timezone.utc) - timedelta(days=1)
        db.commit()
    assert b.refresh_assignment(s.aid)["progress"]["lifetime_submitted_count"] == 200


def test_lost_response_reconciles_identical_operation_and_retains_files(system, workstation):
    s = system
    a = workstation("lost")
    a.fetch_batch(s.aid, limit=1)
    path, raw = label(a, s)
    original = a.client.submit_revisions
    def lose(*args, **kwargs):
        original(*args, **kwargs)
        raise httpx.ReadTimeout("response lost after backend commit")
    with patch.object(a.client, "submit_revisions", side_effect=lose):
        assert a.sync_annotations(s.aid, 1, checked_only=True)["errors"] > 0
    pending = a.journal.operations(a.activity_scope, s.aid)[0]
    assert pending["state"] == "unknown"
    # Reconstruct the journal and agent from exactly the same independent ROOT.
    with patch("annotator_agent.agent.ram_root_dir", return_value=a.root / "ram"):
        restarted = AnnotatorAgent(server_url="http://testserver", local_root=str(a.root))
    restarted.client._client.close()
    restarted.client._client = s.login()
    assert restarted.activity_scope == a.activity_scope
    restarted.client._client.close()
    result = a.sync_annotations(s.aid, 1, checked_only=True)
    assert result["submitted_now"] == 1
    after = a.journal.operations(a.activity_scope, s.aid)[0]
    assert after["operation_id"] == pending["operation_id"] and after["item"] == pending["item"]
    assert path.read_bytes() == raw
    with Session(s.engine) as db:
        assert db.scalar(select(func.count()).select_from(AnnotationSubmission).where(AnnotationSubmission.assignment_id == s.aid)) == 1


def test_acknowledging_A_preserves_B_in_ram_ssd_and_revision_journal(system, workstation):
    s = system
    a = workstation("race")
    a.fetch_batch(s.aid, limit=1)
    path, raw_a = label(a, s)
    image = path.with_suffix(".jpg")
    a.ssd_archive.commit_passed_pair(a.activity_scope, s.aid, s.fids[0], "0.jpg", image, json.loads(raw_a))
    original = a.client.submit_revisions
    later = {}
    def edit_during_upload(*args, **kwargs):
        result = original(*args, **kwargs)
        _, raw_b = label(a, s, description="B unsent")
        _, saved, digest = a.ssd_archive.commit_passed_pair(a.activity_scope, s.aid, s.fids[0], "0.jpg", image, json.loads(raw_b))
        a.journal.capture_source(a.activity_scope, s.aid, s.fids[0], raw_b)
        later.update(raw=raw_b, saved=saved, digest=digest, saved_bytes=saved.read_bytes())
        return result
    with patch.object(a.client, "submit_revisions", side_effect=edit_during_upload):
        a.sync_annotations(s.aid, 1, checked_only=True)
    assert path.read_bytes() == later["raw"]
    assert later["saved"].read_bytes() == later["saved_bytes"]
    assert a.ssd_archive.get_passed_pairs(a.activity_scope, s.aid)[s.fids[0]]["submitted_at"] is None
    assert not a.journal.source_acknowledged(a.activity_scope, s.aid, s.fids[0], later["raw"])
    a.sync_manifest_rework(s.aid)
    assert any(row["file_id"] == s.fids[0] for row in a.activity.items(a.activity_scope, s.aid))


def test_partial_receipts_and_reviewer_rejection_on_fresh_device(system, workstation):
    s = system
    a = workstation("partial")
    a.fetch_batch(s.aid, limit=2)
    good, raw = label(a, s)
    bad = a.workspace_for(s.aid) / "1.json"
    bad.write_text('{"checked":true,"shapes":[{"label":"bad","points":"invalid"}]}')
    original_bad = bad.read_bytes()
    result = a.sync_annotations(s.aid, 1, checked_only=True)
    assert result["submitted_now"] == 1 and result["errors"] > 0
    assert good.read_bytes() == raw and bad.read_bytes() == original_bad
    label(a, s, index=1, description="fixed validation error")
    repaired = a.sync_annotations(s.aid, 1, checked_only=True)
    assert repaired["submitted_now"] == 1 and repaired["errors"] == 0
    assert repaired["retained_conflicts"] == 1
    with closing(a.journal.connection()) as conn:
        assert conn.execute("SELECT 1 FROM source_revisions WHERE source=?", (original_bad,)).fetchone()
    with Session(s.engine) as db:
        item = db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id == s.aid, AssignmentItem.file_id == s.fids[0]))
        item.item_state = "REJECTED"
        item.error = "Correct box"
        db.commit()
    b = workstation("fresh-rework")
    p = b.progress_for(s.aid)
    assert p["lifetime_submitted_count"] == 2 and p["rework_remaining_count"] == 1
    assert b.fetch_batch(s.aid, limit=1, rework=True) == 1
    returned = b.workspace_for(s.aid, rework=True) / "0.json"
    assert json.loads(returned.read_bytes())["description"] == "A"
    assert not json.loads(returned.read_bytes())["checked"]
    label(b, s, rework=True, description="corrected")
    assert b.sync_annotations(s.aid, 1, checked_only=True, rework=True)["submitted_now"] == 1
    assert b.progress_for(s.aid)["lifetime_submitted_count"] == 2
    previous_view = b.workspace_for(s.aid, rework=True)
    previous_bytes = (previous_view / "0.json").read_bytes()
    # A second correction has the same advertised work-round string but a new base.
    with Session(s.engine) as db:
        item = db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id == s.aid, AssignmentItem.file_id == s.fids[0]))
        item.item_state = "REJECTED"
        item.error = "One more correction"
        db.commit()
    assert b.fetch_batch(s.aid, limit=1, rework=True) == 1
    assert b.workspace_for(s.aid, rework=True) != previous_view
    assert (previous_view / "0.json").read_bytes() == previous_bytes
    assert json.loads((b.workspace_for(s.aid, rework=True) / "0.json").read_bytes())["description"] == "corrected"
    label(b, s, rework=True, description="second correction")
    assert b.sync_annotations(s.aid, 1, checked_only=True, rework=True)["submitted_now"] == 1
    assert b.progress_for(s.aid)["lifetime_submitted_count"] == 2


def test_advancing_downloads_full_empty_failed_manifests_and_stale_generation(system, workstation):
    s = system
    a = workstation("download")
    assert a.fetch_batch(s.aid, limit=2) == 2
    assert a.fetch_batch(s.aid, limit=2) == 2
    assert sorted(p.name for p in a.workspace_for(s.aid).glob("*.jpg")) == ["0.jpg", "1.jpg", "2.jpg", "3.jpg"]
    full = a.client.get_assignment_manifest(s.aid, include_completed=True)
    a._register_manifest(full, a.activity_scope)
    assert len(a.journal.items(a.activity_scope, s.aid)) == 2000
    before = a.progress_for(s.aid)
    with patch.object(a.client, "get_assignment", side_effect=httpx.ConnectError("offline")):
        with pytest.raises(httpx.ConnectError):
            a.refresh_assignment(s.aid)
    assert a.progress_for(s.aid) == before
    path, raw = label(a, s)
    with Session(s.engine) as db:
        assignment = db.get(Assignment, s.aid)
        assignment.lease_generation += 1
        db.commit()
    assert a.sync_annotations(s.aid, 1, checked_only=True)["errors"] > 0
    op = a.journal.operations(a.activity_scope, s.aid)[0]
    assert op["state"] == "ownership_conflict" and op["generation"] == 1
    assert path.read_bytes() == raw


def test_activity_real_enrollment_ingest_and_duplicate_receipt(system, workstation):
    s = system
    a = workstation("activity")
    a.fetch_batch(s.aid, limit=1)
    _, raw = label(a, s)
    a.activity.observe(a.activity_scope, s.aid, s.fids[0], "0.json", raw)
    delivery = ActivityDelivery(a)
    context = a.operation_context()
    identifier, device_token = delivery.device(context)
    batches = delivery.prepare(context, a.activity.pending(context.scope), identifier)
    assert batches and len(batches[0]) <= 50
    first = a.client.sync_annotation_activity(batches[0], **context.session, device_token=device_token)
    assert {row["status"] for row in first["results"]} == {"accepted"}
    duplicate = a.client.sync_annotation_activity(batches[0], **context.session, device_token=device_token)
    assert {row["status"] for row in duplicate["results"]} == {"duplicate"}
    assert delivery.apply(context.scope, batches[0], duplicate)
    assert not a.journal.operations(context.scope, s.aid)
    # External re-enrollment rotates the token. Retry keeps frozen wire bytes/IDs.
    a.client.enroll_device(identifier, session=context.session)
    _, changed = label(a, s, description="second save")
    a.activity.observe(a.activity_scope, s.aid, s.fids[0], "0.json", changed)
    # Starlette's runtime may use the httpx2 fork rather than host httpx.
    with pytest.raises(Exception) as failure:
        delivery.deliver_once()
    assert failure.value.response.status_code == 403
    with closing(a.journal.connection()) as conn:
        frozen_before = [r[0] for r in conn.execute("SELECT payload FROM activity_wire WHERE state='pending'")]
    delivery.deliver_once()
    with closing(a.journal.connection()) as conn:
        retained = [r[0] for r in conn.execute("SELECT payload FROM activity_wire WHERE state='delivered'")]
    assert all(raw in retained for raw in frozen_before)


def test_offline_operation_stale_base_is_a_conflict_not_a_new_revision(system, workstation):
    from test_cross_device_progress import payload, submit
    s = system
    a = workstation("stale-base")
    a.fetch_batch(s.aid, limit=1)
    path, raw = label(a, s)
    generation, original = a.journal.workspace_context(a.activity_scope, s.aid, s.fids[0], "original")
    operation = a.journal.freeze(a.operation_context(), s.aid, generation, original, raw, json.loads(raw))
    with s.login() as other_device:
        submit(other_device, payload(s, text=raw.decode() + "\n"))
    a.sync_annotations(s.aid, 1, checked_only=True)
    saved = a.journal.operations(a.activity_scope, s.aid)[0]
    assert saved["operation_id"] == operation["operation_id"] and saved["state"] == "revision_conflict"
    assert path.read_bytes() == raw
    with Session(s.engine) as db:
        assert db.scalar(select(func.count()).select_from(AnnotationSubmission).where(AnnotationSubmission.assignment_id == s.aid)) == 1


def test_empty_remaining_does_not_erase_unknown_history_or_local_edits(system, workstation):
    from sqlalchemy import update
    s = system
    a = workstation("empty-unknown")
    a.fetch_batch(s.aid, limit=1)
    path, raw = label(a, s)
    with Session(s.engine) as db:
        db.execute(update(AssignmentItem).where(AssignmentItem.assignment_id == s.aid).values(item_state="VERIFIED_COMPLETE"))
        db.commit()
    manifest = a.client.get_assignment_manifest(s.aid)
    assert manifest["items"] == []
    a._register_manifest(manifest, a.activity_scope)
    p = a.progress_for(s.aid)
    assert p["lifetime_submitted_count"] == 0 and p["history_unknown_count"] == 2000 and p["history_coverage"] == "partial"
    assert path.read_bytes() == raw
    assert not a.journal.source_acknowledged(a.activity_scope, s.aid, s.fids[0], raw)
    assert any(item["file_id"] == s.fids[0] for item in a.activity.items(a.activity_scope, s.aid))


def test_session_switch_during_response_records_only_original_scoped_receipt(system, workstation):
    s = system
    a = workstation("account-switch")
    a.fetch_batch(s.aid, limit=1)
    path, raw = label(a, s)
    old_scope = a.activity_scope
    original = a.client.submit_revisions
    def switch_after_persistence(*args, **kwargs):
        response = original(*args, **kwargs)
        with s.login(s.othername) as other:
            token = other.headers["Authorization"].split(" ", 1)[1]
        a.client.base_url = "http://other-server"
        a.client.token = token
        a._save_token(token, s.othername)
        return response
    with patch.object(a.client, "submit_revisions", side_effect=switch_after_persistence):
        with pytest.raises(RuntimeError, match="session changed"):
            a.sync_annotations(s.aid, 1, checked_only=True)
    assert a.activity_scope != old_scope
    assert a.journal.operations(old_scope, s.aid)[0]["state"] == "stored_exact"
    assert not a.journal.operations(a.activity_scope, s.aid)
    assert a.progress_for(s.aid) is None
    assert path.read_bytes() == raw


def test_bundle_preserves_existing_unsent_sidecar_without_inventing_a_base(system, workstation):
    s = system
    a = workstation("existing-sidecar")
    workspace = a.workspace_for(s.aid)
    workspace.mkdir(parents=True)
    path, original = label(a, s, description="pre-existing unsent work")
    assert a.fetch_batch(s.aid, limit=1) == 1
    assert path.read_bytes() == original
    assert a.sync_annotations(s.aid, 1, checked_only=True)["errors"] > 0
    assert not a.journal.operations(a.activity_scope, s.aid)
    assert path.read_bytes() == original
    incoming = a.batches_dir / "incoming" / a.activity_scope / str(s.aid) / str(s.fids[0])
    assert list(incoming.glob("*.json"))
