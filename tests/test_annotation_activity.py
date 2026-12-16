"""Integration tests against the companion Web App over real loopback HTTP."""

import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from annotator_agent.agent import AnnotatorAgent
from annotator_agent.xany_checkpoint import passed_prefix

WEB_APP = Path(os.environ.get(
    "ANNOTATION_WEB_APP", Path(__file__).resolve().parents[2] / "platform-test" / "web-app"
))

LABEL = {"imagePath": "frame.jpg", "shapes": [
    {"label": "car", "points": [[0, 0], [10, 10]], "shape_type": "rectangle"}
]}


def wait_for(check, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.08)
    raise AssertionError("Timed out waiting for annotation activity")


@unittest.skipUnless((WEB_APP / "controller" / "app" / "main.py").is_file(),
                     "Set ANNOTATION_WEB_APP to the companion Web App checkout")
class AnnotationActivityIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import uvicorn

        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.temp_path = Path(cls.temp.name)
        previous_db = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = os.environ.get(
            "ANNOTATION_TEST_DATABASE_URL", f"sqlite:///{cls.temp_path / 'web.sqlite3'}"
        )
        cls.cache_dir = cls.temp_path / "nas-cache"
        cache_override = patch.dict(os.environ, {"CONTROLLER_CACHE_DIR": str(cls.cache_dir)})
        cache_override.start()
        cls.addClassCleanup(cache_override.stop)
        if previous_db is None:
            cls.addClassCleanup(os.environ.pop, "DATABASE_URL", None)
        else:
            cls.addClassCleanup(os.environ.__setitem__, "DATABASE_URL", previous_db)
        sys.path.insert(0, str(WEB_APP))
        cls.addClassCleanup(sys.path.remove, str(WEB_APP))
        from controller.app.auth import hash_password
        from controller.app.database import Base, SessionLocal, engine
        from controller.app.main import app
        from controller.app.models import Assignment, AssignmentItem, Dataset, DatasetFile, User, activity_events

        cls.session = staticmethod(SessionLocal)
        cls.activity_events = activity_events
        cls.models = Assignment, AssignmentItem
        Base.metadata.create_all(engine)
        cls.addClassCleanup(engine.dispose)
        with SessionLocal.begin() as db:
            db.add_all([
                User(id=1, username="annotator", password_hash=hash_password("test-password"), role="ANNOTATOR"),
                User(id=2, username="other", password_hash=hash_password("test-password"), role="ANNOTATOR"),
                User(id=3, username="reviewer", password_hash=hash_password("test-password"), role="MANAGER"),
                Dataset(id=1, name="Road scenes", remote_name="test", remote_path="fixture"),
            ])
            db.flush()
            for aid in (1, 2, 3):
                user = 2 if aid == 3 else 1
                paths = ["frame.jpg", "empty.jpg", "untouched.jpg"] if aid == 1 else ["frame.jpg"]
                fixture_dir = cls.cache_dir / f"assignment_{aid}" / "images" / str(aid)
                fixture_dir.mkdir(parents=True)
                db.add(Assignment(id=aid, dataset_id=1, annotator_id=user, creator_id=1, directory_scope="",
                                  requested_count=len(paths), allocated_count=len(paths), catalog_version="v1",
                                  status="IN_PROGRESS"))
                db.flush()
                for ordinal, path in enumerate(paths, 1):
                    image_id = aid * 100 + ordinal
                    (fixture_dir / path).write_bytes(f"fixture image {image_id}".encode())
                    db.add(DatasetFile(id=image_id, dataset_id=1, normalized_path=f"{aid}/{path}",
                                       basename=path, extension=".jpg", category="IMAGE", catalog_version="v1"))
                    db.flush()
                    db.add(AssignmentItem(id=image_id, assignment_id=aid, file_id=image_id, ordinal=ordinal))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        cls.server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        cls.thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [sock]}, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop_server)
        wait_for(lambda: cls.server.started)

    @classmethod
    def stop_server(cls):
        cls.server.should_exit = True
        cls.thread.join(5)

    def setUp(self):
        with self.session.begin() as db:
            db.execute(self.activity_events.delete())
            assignment, item = self.models
            db.query(assignment).update({"status": "IN_PROGRESS"})
            db.query(item).update({"item_state": "PENDING", "error": None})
        self.root = Path(tempfile.mkdtemp(dir=self.temp_path))
        self.agent = AnnotatorAgent(server_url=self.base_url, local_root=str(self.root))
        self.agent.login("annotator", "test-password")
        self.scope = self.agent.activity_scope
        self.assertEqual(3, self.agent.fetch_batch(1))
        self.assertEqual(1, self.agent.fetch_batch(2))
        self.addCleanup(self.close_agent, self.agent)

    @staticmethod
    def close_agent(agent):
        agent.activity_service.stop()
        for thread in agent.activity_service.threads:
            thread.join(10)
        if agent.activity_service.observer:
            agent.activity_service.observer.join(5)
        agent.client._client.close()

    def sidecar(self, aid, name="frame"):
        return self.agent.workspace_for(aid) / str(aid) / f"{name}.json"

    def row(self, aid, image_id):
        return next(row for row in self.agent.activity.dashboard(self.scope, aid) if row["image_id"] == image_id)

    def received(self):
        with self.session() as db:
            return [row.payload for row in db.execute(self.activity_events.select())]

    def write_label(self, path, count):
        content = json.dumps({**LABEL, "shapes": LABEL["shapes"] * count})
        temp_path = path.with_suffix(".json.tmp")
        temp_path.write_text(content)
        temp_path.replace(path)
        return content.encode()

    def test_mounted_nas_fills_missing_labels_without_overwriting_local_edits(self):
        assignment, _ = self.models
        with self.session.begin() as db:
            db.get(assignment, 1).workspace_path = "dog_image/assignment_1"

        mount = self.root / "nas"
        source = mount / "dog_image" / "assignment_1" / "images" / "1"
        source.mkdir(parents=True)
        original = {**LABEL, "imagePath": "1/frame.jpg", "checked": True}
        (source / "frame.json").write_text(json.dumps(original))
        (source / "untouched.json").write_text(json.dumps(LABEL))
        saved_edit = json.dumps({
            **LABEL, "imagePath": "untouched.jpg", "shapes": LABEL["shapes"] * 2,
        }).encode()
        self.sidecar(1, "untouched").write_bytes(saved_edit)

        with patch.dict(os.environ, {"ANNOTATION_NAS_ROOT": str(mount)}):
            self.assertEqual(3, self.agent.fetch_batch(1))

        imported = json.loads(self.sidecar(1).read_bytes())
        self.assertEqual({**original, "imagePath": "frame.jpg", "checked": False}, imported)
        self.assertEqual(original, json.loads((source / "frame.json").read_bytes()))
        self.assertEqual(saved_edit, self.sidecar(1, "untouched").read_bytes())
        self.assertFalse(self.sidecar(1, "empty").exists())
        self.sidecar(1).write_text(json.dumps({**imported, "checked": True}))
        self.assertEqual(1, self.agent.review.inspect_workspace(self.scope, 1)["unchanged"])

    def test_changes_invalid_atomic_replacement_assignment_switch_and_deletion(self):
        self.agent.activity_service.start()
        first = self.sidecar(1)
        second = self.sidecar(2)
        self.write_label(first, 1)
        wait_for(lambda: self.row(1, 101)["version"] == 1)
        for count in range(2, 7):
            self.write_label(first, count)
            wait_for(lambda: self.row(1, 101)["version"] == count)
        self.write_label(first, 6)
        self.agent.display_assignment_id = 2
        self.write_label(second, 1)
        self.sidecar(1, "unrelated").write_text("{}")
        self.sidecar(1, "empty").write_text("")
        wait_for(lambda: self.row(2, 201)["version"] == 1 and self.row(1, 102)["version"] == 1)
        self.sidecar(1, "empty").write_text("{invalid")
        wait_for(lambda: self.row(1, 102)["version"] == 2)
        first.unlink()
        wait_for(lambda: self.row(1, 101)["json_status"] == "JSON_DELETED")
        wait_for(lambda: len(self.received()) == 17)
        events = self.received()
        self.assertEqual(6, self.row(1, 101)["version"])
        self.assertEqual(5, self.row(1, 101)["updated"])
        self.assertEqual("NOT_STARTED", self.row(1, 103)["json_status"])
        self.assertFalse(any(event["event_type"] == "ANNOTATION_READY" and event["image_id"] == 102 for event in events))
        self.assertTrue(all("annotation_json" not in event for event in events))

    def test_offline_restart_large_batches_durable_receipt_and_idempotency(self):
        original_sync = self.agent.client.sync_annotation_activity

        def offline(*args, **kwargs):
            raise OSError("offline fixture")

        self.agent.client.sync_annotation_activity = offline
        self.agent.activity_service.start()
        self.write_label(self.sidecar(1), 1)
        wait_for(lambda: self.row(1, 101)["pending"] == 2)
        wait_for(lambda: "retrying" in self.agent.activity_service.status)
        self.assertEqual([], self.received())
        self.sidecar(1, "untouched").with_suffix(".jpg").unlink()
        for index in range(250):
            self.agent.activity.observe(self.scope, 1, 103, "untouched.json", str(index).encode())
        pending = self.agent.activity.pending(self.scope)
        self.assertEqual(200, len(pending))
        self.agent.activity_service.stop()

        restarted = AnnotatorAgent(server_url=self.base_url, local_root=str(self.root))
        self.addCleanup(self.close_agent, restarted)
        self.assertEqual(self.agent.activity.device_id, restarted.activity.device_id)
        self.assertEqual(pending, restarted.activity.pending(self.scope))
        cached = restarted.activity.assignments(self.scope)
        self.assertEqual({1, 2}, {assignment["assignment_id"] for assignment in cached})
        self.assertTrue(all(assignment["assignment_status"] == "IN_PROGRESS" for assignment in cached))
        restarted.activity_service.start()
        wait_for(lambda: len(self.received()) >= 252 and not restarted.activity.pending(self.scope))

        receipt = original_sync(pending, base_url=self.base_url, token=self.agent.client.token)
        self.assertEqual({event["event_id"] for event in pending}, set(receipt["acknowledged_event_ids"]))
        self.assertEqual(252, len(self.received()))
        rejected = {**pending[0], "event_id": str(uuid.uuid4()), "assignment_id": 3, "image_id": 301}
        receipt = original_sync([rejected], base_url=self.base_url, token=self.agent.client.token)
        self.assertIn(rejected["event_id"], receipt["rejected_event_ids"])

    def test_legacy_workspace_adoption_polling_and_reconnect(self):
        path = self.sidecar(1)
        image = path.with_suffix(".jpg")
        legacy_image = self.agent.legacy_dir / "1" / "frame.jpg"
        legacy_image.parent.mkdir(parents=True)
        image.replace(legacy_image)
        original = self.write_label(legacy_image.with_suffix(".json"), 1)
        self.agent.sync_manifest_rework(1)
        self.assertEqual(original, path.read_bytes())
        self.assertFalse(legacy_image.exists())

        client = self.agent.client
        send = client.sync_annotation_activity
        offline = threading.Event()
        offline.set()

        def switchable_network(*args, **kwargs):
            if offline.is_set():
                raise OSError("offline fixture")
            return send(*args, **kwargs)

        client.sync_annotation_activity = switchable_network
        with patch("annotator_agent.activity.Observer", None):
            self.agent.activity_service.start()
        wait_for(lambda: self.row(1, 101)["pending"] == 2)
        self.write_label(path, 2)
        wait_for(lambda: self.row(1, 101)["pending"] == 4)
        self.assertEqual([], self.received())
        offline.clear()
        wait_for(lambda: self.row(1, 101)["sync_status"] == "SYNCED")
        self.assertEqual(4, len(self.received()))

    def test_checked_handoff_repairs_boolean_task_type_without_changing_original(self):
        valid_path = self.sidecar(1)
        invalid_path = self.sidecar(1, "untouched")
        valid_path.write_text(json.dumps({
            **LABEL, "flags": {"task_type": "OBJECT_DETECTION"}, "checked": True,
        }))
        invalid = {**LABEL, "imagePath": "untouched.jpg", "checked": True,
                   "flags": {"task_type": True, "other": True}}
        original = json.dumps(invalid).encode()
        invalid_path.write_bytes(original)

        submit = self.agent.client.submit_annotations_bulk

        def validate_task_types(**kwargs):
            sent = {item["file_id"]: item["annotation_json"] for item in kwargs["items"]}
            self.assertIs(json.loads(invalid_path.read_bytes())["flags"]["task_type"], True)
            self.assertEqual(sent[101]["flags"]["task_type"], "OBJECT_DETECTION")
            self.assertEqual(sent[103]["flags"], {"task_type": "OBJECT_DETECTION", "other": True})
            self.assertEqual(sent[103]["shapes"], invalid["shapes"])
            return submit(**kwargs)

        with patch.object(self.agent.client, "submit_annotations_bulk", side_effect=validate_task_types):
            report = self.agent.sync_annotations(1, 1, checked_only=True)

        self.assertEqual((2, 0), (report["submitted_now"], report["errors"]))
        self.assertEqual(original, self.agent.activity.restore_content(self.scope, 1, 103))
        self.assertFalse(invalid_path.exists())

    def test_incomplete_bulk_receipt_keeps_unacknowledged_annotations(self):
        checked = self.sidecar(1)
        checked.write_text(json.dumps({**LABEL, "checked": True}))
        with patch.object(self.agent.client, "submit_annotations_bulk", return_value={
            "submitted_count": 0, "errors_count": 1, "validation_errors": [],
        }):
            report = self.agent.sync_annotations(1, 1, checked_only=True)
        self.assertEqual((0, 1, 1), (report["submitted_now"], report["errors"], report["ready"]))
        self.assertIn("incomplete submission receipt", report["failure_reasons"][0])
        self.assertTrue(checked.exists())

    def test_checked_handoff_preserves_checked_and_unchecked_files_when_server_is_offline(self):
        checked = self.sidecar(1)
        unchecked = self.sidecar(1, "untouched")
        checked.write_text(json.dumps({**LABEL, "checked": True}), encoding="utf-8")
        unchecked.write_text(json.dumps({**LABEL, "imagePath": "untouched.jpg", "checked": False}), encoding="utf-8")
        with patch.object(self.agent.client, "submit_annotations_bulk", side_effect=OSError("offline")):
            report = self.agent.sync_annotations(1, 1, checked_only=True)
        self.assertEqual((1, 0, 1, 3), (report["ready"], report["submitted"], report["errors"], report["remaining"]))
        self.assertTrue(checked.exists())
        self.assertTrue(unchecked.exists())
        report = self.agent.sync_annotations(1, 1, checked_only=True)
        self.assertEqual((0, 1, 0, 2), (report["ready"], report["submitted"], report["errors"], report["remaining"]))
        self.assertFalse(checked.exists())
        self.assertTrue(unchecked.exists())

    def test_shift_handoff_of_1500_checked_images_and_resume_of_3000(self):
        from controller.app.models import Assignment, AssignmentItem, DatasetFile

        aid = 4
        first_id = 4000
        cache_dir = self.cache_dir / "assignment_4" / "images"
        cache_dir.mkdir(parents=True)
        files, items = [], []
        for index in range(1, 3001):
            image_id = first_id + index
            name = f"frame_{index:04d}.jpg"
            image_file = cache_dir / name
            image_file.write_bytes(b"fixture")
            image_file.with_suffix(".json").write_text(json.dumps({
                **LABEL, "imagePath": name, "checked": True,
            }), encoding="utf-8")
            files.append({"id": image_id, "dataset_id": 1, "normalized_path": name,
                          "basename": name, "extension": ".jpg", "category": "IMAGE", "catalog_version": "v1"})
            items.append({"id": image_id, "file_id": image_id, "assignment_id": aid, "ordinal": index})
        with self.session.begin() as db:
            db.add(Assignment(id=aid, dataset_id=1, annotator_id=1, creator_id=1, directory_scope="",
                              requested_count=3000, allocated_count=3000, catalog_version="v1",
                              status="IN_PROGRESS"))
            db.flush()
            db.execute(DatasetFile.__table__.insert(), files)
            db.execute(AssignmentItem.__table__.insert(), items)

        self.assertEqual(2000, self.agent.fetch_batch(aid))
        workspace = self.agent.workspace_for(aid)
        self.assertEqual(0, self.agent.review.inspect_workspace(self.scope, aid)["ready"])
        order = sorted(workspace.glob("*.jpg"))
        sidecars = {image: image.with_suffix(".json") for image in order}
        for image in order[:100]:
            sidecar = sidecars[image]
            data = json.loads(sidecar.read_bytes())
            data["shapes"][0]["label"] = "truck"
            sidecar.write_text(json.dumps(data), encoding="utf-8")

        checkpoint_image = order[1499]
        checkpoint_file = sidecars[checkpoint_image]
        data = json.loads(checkpoint_file.read_bytes())
        # X-AnyLabeling saves the current image, including any edits, before marking prior files.
        data["checked"] = True
        data["shapes"][0]["points"] = [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]
        checkpoint_file.write_text(json.dumps(data), encoding="utf-8")
        marked, skipped = passed_prefix(order, checkpoint_image, sidecars)
        self.assertEqual((1499, 0), (len(marked), skipped))

        report = self.agent.sync_annotations(aid, 1, checked_only=True)
        self.assertEqual({
            "reviewed": 1500, "edited": 100, "unchanged": 1400, "submitted": 1500,
            "ready": 0, "remaining": 1500, "local_remaining": 500, "not_downloaded": 1000,
            "submitted_now": 1500, "errors": 0, "batch_completed": False,
        }, report)
        self.assertEqual(500, len(list(workspace.glob("*.jpg"))))
        self.assertEqual(500, len(list(workspace.glob("*.json"))))
        self.assertEqual("frame_1501.jpg", min(path.name for path in workspace.glob("*.jpg")))
        self.assertFalse((workspace / "frame_3000.jpg").exists())
        with self.session() as db:
            self.assertEqual("IN_PROGRESS", db.get(Assignment, aid).status)
            self.assertEqual(1500, db.query(AssignmentItem).filter_by(
                assignment_id=aid, item_state="UPLOAD_PENDING"
            ).count())
        response = self.agent.client._client.post(
            f"{self.base_url}/api/v1/assignments/{aid}/submit-completion", headers=self.agent.client.headers
        )
        self.assertEqual(409, response.status_code)

        resumed = AnnotatorAgent(server_url=self.base_url, local_root=str(self.root))
        self.addCleanup(self.close_agent, resumed)
        self.assertEqual(1500, resumed.review.summary(self.scope, aid)["submitted"])
        self.assertEqual(500, resumed.review.inspect_workspace(self.scope, aid)["local_remaining"])
        self.assertEqual(0, resumed.sync_annotations(aid, 1, checked_only=True)["submitted_now"])

        tomorrow = date.today() + timedelta(days=1)
        with patch("annotator_agent.review.review_day", return_value=tomorrow.isoformat()):
            for sidecar in workspace.glob("*.json"):
                data = json.loads(sidecar.read_bytes())
                data["checked"] = True
                sidecar.write_text(json.dumps(data), encoding="utf-8")
                stamp = time.time() + 86400
                os.utime(sidecar, (stamp, stamp))
            next_report = resumed.sync_annotations(aid, 1, checked_only=True)
            self.assertEqual(500, next_report["submitted"])
            self.assertEqual(0, next_report["local_remaining"])
            self.assertEqual(1000, next_report["not_downloaded"])
        self.assertEqual(1000, resumed.fetch_batch(aid))
        self.assertEqual("frame_2001.jpg", min(path.name for path in workspace.glob("*.jpg")))
        self.assertEqual(0, resumed.review.inspect_workspace(self.scope, aid)["ready"])

    def test_original_80_and_one_returned_image_have_separate_workspaces(self):
        from controller.app.models import Assignment, AssignmentItem, DatasetFile

        aid = 5
        cache_dir = self.cache_dir / "assignment_5" / "images"
        cache_dir.mkdir(parents=True)
        files, items = [], []
        for index in range(1, 101):
            file_id = 50000 + index
            name = f"frame_{index:03d}.jpg"
            (cache_dir / name).write_bytes(b"fixture")
            files.append({"id": file_id, "dataset_id": 1, "normalized_path": f"queue/{name}",
                          "basename": name, "extension": ".jpg", "category": "IMAGE", "catalog_version": "v1"})
            items.append({"id": file_id, "file_id": file_id, "assignment_id": aid, "ordinal": index})
        with self.session.begin() as db:
            db.add(Assignment(id=aid, dataset_id=1, annotator_id=1, creator_id=1, directory_scope="queue",
                              requested_count=100, allocated_count=100, catalog_version="v1", status="IN_PROGRESS"))
            db.flush()
            db.execute(DatasetFile.__table__.insert(), files)
            db.execute(AssignmentItem.__table__.insert(), items)

        self.assertEqual(100, self.agent.fetch_batch(aid))
        original = self.agent.workspace_for(aid) / "queue"
        for index in range(1, 21):
            sidecar = original / f"frame_{index:03d}.json"
            sidecar.write_text(json.dumps({
                **LABEL, "imagePath": sidecar.with_suffix(".jpg").name, "checked": True,
            }))
        self.assertEqual(20, self.agent.sync_annotations(aid, 1, checked_only=True)["submitted_now"])
        self.assertEqual(80, len(list(original.glob("*.jpg"))))

        with self.session.begin() as db:
            db.get(AssignmentItem, 50001).item_state = "VERIFIED_COMPLETE"
        reviewer = self.agent.client._client.post(f"{self.base_url}/api/v1/auth/login", json={
            "username": "reviewer", "password": "test-password",
        }).json()["access_token"]
        self.agent.client._client.post(
            f"{self.base_url}/api/v1/assignments/{aid}/items/50001/request-rework",
            params={"reason": "Adjust the box"}, headers={"Authorization": f"Bearer {reviewer}"},
        ).raise_for_status()

        self.assertEqual(80, self.agent.fetch_batch(aid))
        self.assertEqual(1, self.agent.fetch_batch(aid, rework=True))
        returned = self.agent.workspace_for(aid, rework=True) / "queue"
        self.assertEqual(["frame_001.jpg"], [image.name for image in returned.glob("*.jpg")])
        self.assertFalse((original / "frame_001.jpg").exists())
        self.assertEqual(80, self.agent.review.inspect_workspace(self.scope, aid)["remaining"])
        self.assertEqual(1, self.agent.review.inspect_workspace(self.scope, aid, rework=True)["remaining"])
        self.assertFalse(json.loads((returned / "frame_001.json").read_bytes())["checked"])

        pending_label = original / "frame_021.json"
        pending_label.write_text(json.dumps({**LABEL, "imagePath": "frame_021.jpg", "checked": True}))
        correction = returned / "frame_001.json"
        data = json.loads(correction.read_bytes())
        data["checked"] = True
        data["shapes"][0]["label"] = "corrected"
        correction.write_text(json.dumps(data))

        result = self.agent.sync_annotations(aid, 1, checked_only=True, rework=True)
        self.assertEqual((1, 0, False), (result["submitted_now"], result["remaining"], result["batch_completed"]))
        self.assertFalse(correction.exists())
        self.assertTrue(pending_label.exists())
        self.assertEqual(80, len(list(original.glob("*.jpg"))))
        self.assertEqual(80, self.agent.review.inspect_workspace(self.scope, aid)["remaining"])
        self.assertEqual(1, self.agent.review.inspect_workspace(self.scope, aid)["ready"])
        self.assertEqual("REANNOTATION_SUBMITTED", self.row(aid, 50001)["workflow"])

    def test_submission_rejection_rework_and_server_only_validation(self):
        path = self.sidecar(1)
        original = self.write_label(path, 1)
        self.assertEqual(1, self.agent.sync_annotations(1, 1)["submitted"])
        self.assertEqual("SUBMITTED", self.row(1, 101)["workflow"])
        _, item = self.models
        with self.session.begin() as db:
            db.get(item, 101).item_state = "VERIFIED_COMPLETE"
        self.agent.sync_manifest_rework(1)
        self.assertEqual("PENDING_VALIDATION", self.row(1, 101)["workflow"])
        self.agent.clean_workspace(1, clear_cache=False)
        self.assertFalse(path.exists())

        reviewer = self.agent.client._client.post(f"{self.base_url}/api/v1/auth/login", json={
            "username": "reviewer", "password": "test-password",
        }).json()["access_token"]
        endpoint = f"{self.base_url}/api/v1/assignments/1/items/101/request-rework"
        self.assertEqual(403, self.agent.client._client.post(
            endpoint, params={"reason": "Correct the box"}, headers=self.agent.client.headers
        ).status_code)
        response = self.agent.client._client.post(endpoint, params={"reason": "Correct the box"},
                                                  headers={"Authorization": f"Bearer {reviewer}"})
        response.raise_for_status()
        self.assertEqual(101, self.agent.sync_manifest_rework(1)[0]["file_id"])
        self.assertEqual("REJECTED", self.row(1, 101)["workflow"])
        self.assertEqual(1, self.agent.fetch_batch(1, rework=True))
        self.assertFalse(path.exists())
        path = self.agent.workspace_for(1, rework=True) / "1/frame.json"
        self.assertEqual(original, path.read_bytes())
        self.assertEqual(1, self.row(1, 101)["version"])
        self.agent.activity_service.start()
        corrected = self.write_label(path, 2)
        wait_for(lambda: self.row(1, 101)["workflow"] == "REANNOTATION_IN_PROGRESS")
        self.assertEqual(1, self.agent.sync_annotations(1, 1, rework=True)["submitted"])
        self.assertEqual("REANNOTATION_SUBMITTED", self.row(1, 101)["workflow"])
        with closing(self.agent.activity.connection()) as conn:
            hashes = [row[0] for row in conn.execute(
                "SELECT checksum FROM activity_submitted_copies WHERE image_id=101 ORDER BY version"
            )]
        self.assertEqual([hashlib.sha256(content).hexdigest() for content in (original, corrected)], hashes)

        with patch("controller.app.assignment_service.consolidate_assignment_to_main_directory"):
            response = self.agent.client._client.post(
                f"{self.base_url}/api/v1/assignments/1/approve-completion",
                headers={"Authorization": f"Bearer {reviewer}"},
            )
        response.raise_for_status()
        self.agent.sync_manifest_rework(1)
        self.agent.clean_workspace(1, clear_cache=False)
        self.assertEqual("VALIDATED", self.row(1, 101)["workflow"])
        self.assertEqual(2, self.row(1, 101)["version"])
        wait_for(lambda: any(event["event_type"] == "REANNOTATION_SUBMITTED" for event in self.received()))
        self.assertTrue(self.sidecar(2).parent.exists())


if __name__ == "__main__":
    unittest.main()
