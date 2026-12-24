import json
import os
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from annotator_agent.xany_checkpoint import (
    install_rectangle_compatibility, install_shape_flag_compatibility, mark_saved_annotation_passed,
)


class CheckpointTest(unittest.TestCase):
    def test_editor_expands_only_two_point_rectangles_when_reading(self):
        four_corners = [[2, 3], [7, 3], [7, 11], [2, 11]]
        convert = Mock(return_value=four_corners)
        module = SimpleNamespace(json=json, utils=SimpleNamespace(rectangle_from_diagonal=convert))
        install_rectangle_compatibility(module)

        legacy = {"shape_type": "rectangle", "points": [[2, 3], [7, 11]], "label": "dog", "flags": {"keep": True}}
        modern = {**legacy, "points": four_corners}
        line = {**legacy, "shape_type": "line"}
        original = {"checked": True, "shapes": [legacy, modern, line]}
        source = StringIO(json.dumps(original))

        self.assertEqual({"checked": True, "shapes": [modern, modern, line]}, module.json.load(source))
        self.assertEqual(original, json.loads(source.getvalue()))
        self.assertIs(json.dump, module.json.dump)
        convert.assert_called_once_with(legacy["points"])

    def test_relabel_auto_annotations_preserves_per_shape_metadata(self):
        class Shape:
            def load_from_dict(self, data, close=True):
                self.label = data["label"]
                self.flags = data["flags"]
                self.points = data["points"]
                self.score = data["score"]
                return self

            def to_dict(self):
                return {"label": self.label, "flags": self.flags, "points": self.points, "score": self.score}

        install_shape_flag_compatibility(Shape)
        original = {
            "label": "Person", "flags": {"auto_annotated": True, "task_type": "detection", "occluded": True},
            "points": [[1, 2], [10, 20]], "score": 0.48,
        }
        first = Shape().load_from_dict(original)
        second = Shape().load_from_dict({**original, "flags": {"task_type": "segmentation"}})
        self.assertEqual({"occluded": True}, first.flags)
        self.assertEqual({}, second.flags)

        for shape in (first, second):
            shape.label = "Person Fallen"
            shape.flags = {"occluded": False}

        saved = first.to_dict()
        self.assertEqual("Person Fallen", saved["label"])
        self.assertEqual(original["points"], saved["points"])
        self.assertEqual(original["score"], saved["score"])
        self.assertEqual({"auto_annotated": True, "task_type": "detection", "occluded": False}, saved["flags"])
        self.assertEqual({"task_type": "segmentation", "occluded": False}, second.to_dict()["flags"])
        self.assertEqual({"auto_annotated": True, "task_type": "detection", "occluded": True}, original["flags"])

    def test_automatic_review_only_changes_a_matching_saved_annotation(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "frame.jpg"
            sidecar = image.with_suffix(".json")
            original = {"imagePath": image.name, "shapes": [], "metadata": {"keep": True}, "checked": False}
            self.assertFalse(mark_saved_annotation_passed(image, sidecar))
            for invalid in ({}, {**original, "imagePath": "other.jpg"}, {**original, "checked": "failed"}):
                before = json.dumps(invalid).encode()
                sidecar.write_bytes(before)
                self.assertFalse(mark_saved_annotation_passed(image, sidecar))
                self.assertEqual(before, sidecar.read_bytes())

            sidecar.write_text(json.dumps(original), encoding="utf-8")
            self.assertTrue(mark_saved_annotation_passed(image, sidecar))
            self.assertEqual({**original, "checked": True}, json.loads(sidecar.read_bytes()))
            self.assertFalse(mark_saved_annotation_passed(image, sidecar))

    def test_assignment_launch_and_legacy_cache_without_preexisting_labels(self):
        from subprocess import Popen
        from unittest.mock import patch

        from annotator_agent.agent import AnnotatorAgent
        from annotator_agent.xany_checkpoint import assigned_review_items

        with tempfile.TemporaryDirectory() as directory:
            # Keep RAM workspaces inside this test's temporary directory.
            ram_patch = patch("annotator_agent.agent.ram_root_dir", return_value=Path(directory) / "ram")
            ram_patch.start()
            self.addCleanup(ram_patch.stop)
            agent = AnnotatorAgent(server_url="http://127.0.0.1:9", local_root=directory)
            self.addCleanup(agent.client._client.close)
            token = "fixture.eyJ1aWQiOjEwfQ.fixture"
            agent.client.token = token
            agent._save_token(token, "annotator")
            scope = agent.activity_scope
            workspace = agent.workspace_for(52)
            workspace.mkdir(parents=True)
            image = workspace / "frame.jpg"
            image.touch()
            manifest = {
                "assignment_id": 52, "catalog_version": "fixture", "lease_generation": 1, "total_count": 1,
                "items": [{"file_id": 123, "relative_path": "frame.jpg", "ordinal": 1, "size": 0}],
            }
            agent.cache.save_manifest(manifest)
            agent.review.capture_baselines(scope, 52, [(manifest["items"][0], image, image.with_suffix(".json"))])
            self.assertFalse(agent.review.has_existing_labels(scope, 52))
            self.assertEqual([], agent.activity.items(scope, 52))
            self.assertEqual([(123, "frame.jpg")], [
                tuple(item) for item in assigned_review_items(agent.cache.db_path, scope, 52)
            ])
            self.assertEqual([], assigned_review_items(agent.cache.db_path, "different-account", 52))

            launcher = Path(directory) / "xanylabeling"
            launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with patch.object(agent, "find_xanylabeling", return_value=str(launcher)), patch(
                "annotator_agent.agent.subprocess.Popen", spec=Popen,
            ) as launch:
                agent.launch_xanylabeling(52)
            command = launch.call_args.args[0]
            self.assertTrue(any(argument.endswith("xany_checkpoint.py") for argument in command))
            self.assertEqual("52", command[command.index("--assignment") + 1])
            # Let Qt choose the native display backend; do not force Linux xcb.
            self.assertNotIn("--qt-platform", command)
            self.assertTrue(launch.call_args.kwargs["env"]["PATH"].startswith(str(launcher.parent) + os.pathsep))

    def test_manifest_with_null_project_id_does_not_fabricate_project_identity(self):
        import base64
        from unittest.mock import patch

        from annotator_agent.agent import AnnotatorAgent

        with tempfile.TemporaryDirectory() as directory:
            # Keep RAM workspaces inside this test's temporary directory.
            ram_patch = patch("annotator_agent.agent.ram_root_dir", return_value=Path(directory) / "ram")
            ram_patch.start()
            self.addCleanup(ram_patch.stop)
            agent = AnnotatorAgent(server_url="http://127.0.0.1:9", local_root=directory)
            self.addCleanup(agent.client._client.close)
            claims = base64.urlsafe_b64encode(b'{"uid":10}').decode()
            token = f"fixture.{claims}.fixture"
            agent.client.token = token
            agent._save_token(token, "annotator")
            scope = agent.activity_scope

            manifest = {
                "assignment_id": 52, "project_id": None, "annotator_id": 10,
                "lease_generation": 1, "total_count": 1,
                "items": [{"file_id": 123, "relative_path": "frame.jpg"}],
            }
            with patch.object(agent.client, "get_my_assignments", return_value=[
                {"id": 52, "dataset_id": 456, "annotator_id": 10, "status": "IN_PROGRESS"},
            ]):
                agent._register_manifest(manifest, scope)

            assignment, = agent.activity.assignments(scope)
            self.assertEqual("", assignment["project_id"])
            self.assertEqual([123], [item["file_id"] for item in agent.activity.items(scope, 52)])
