"""Exact-protocol workflows. All network writes use captured identity and durable bytes."""

import copy
import hashlib
import json
import tempfile
import shutil
import os
import uuid
import zipfile
from contextlib import closing
from pathlib import Path

from annotator_agent.revisions import OperationContext, encode
from annotator_agent.storage import atomic_write_bytes_fsync, compute_ram_batch_limit, strip_embedded_image_data


class SessionChanged(RuntimeError):
    pass


class ExactWorkflow:
    def operation_context(self):
        if not self.activity_scope or self.user_id is None or not self.client.token:
            raise RuntimeError("Sign in to establish a stable server/user identity")
        return OperationContext(self.client.base_url.rstrip("/"), self.user_id,
                                self.activity_scope, self._session_epoch, self.client.token)

    def ensure_context(self, context):
        if (context.scope != self.activity_scope or context.epoch != self._session_epoch
                or context.token != self.client.token or context.base_url != self.client.base_url.rstrip("/")):
            raise SessionChanged("Account or session changed; original operation and annotations retained")

    def progress_for(self, assignment_id, scope=None):
        return self.journal.progress(scope or self.activity_scope, assignment_id)

    def refresh_assignment(self, assignment_id, context=None):
        context = context or self.operation_context()
        with self._metadata_lock:
            self.ensure_context(context)
            assignment = self.client.get_assignment(assignment_id, session=context.session)
            self.ensure_context(context)
            self.journal.save_progress(context.scope, assignment_id, assignment["progress"])
            self.assignment_metadata[context.scope, assignment_id] = assignment
        return assignment

    def manifest_snapshot(self, assignment_id, context, *, include_completed=False):
        with self._metadata_lock:
            self.ensure_context(context)
            manifest = self.client.get_assignment_manifest(assignment_id, session=context.session,
                                                           include_completed=include_completed)
            self.ensure_context(context)
            if manifest.get("assignment_id") != assignment_id or manifest.get("annotator_id") != context.user_id:
                raise ValueError("Manifest ownership does not match this operation")
            if manifest.get("protocol_version") != 2:
                raise ValueError("Exact progress backend manifest required")
            self._register_manifest(manifest, context.scope)
            return manifest

    def fetch_exact_batch(self, assignment_id, limit=None, progress_callback=None, *, rework=False, context=None):
        context = context or self.operation_context()
        queue = "rework" if rework else "original"
        # A single shared lock covers manual fetch and both background callers.
        with self._download_lock:
            self.ensure_context(context)
            manifest = self.manifest_snapshot(assignment_id, context)
            if not manifest.get("progress", {}).get("work_available"):
                return 0
            eligible = [item for item in manifest["items"] if item.get("queue") == queue]
            if not eligible:
                return 0
            workspace = self.workspace_for(assignment_id, context.scope, rework=rework)
            self.journal.register_workspace(context.scope, assignment_id, queue, workspace)
            rotate = False
            for item in eligible:
                if not (workspace / item["relative_path"]).is_file():
                    continue
                binding = self.journal.workspace_context(context.scope, assignment_id, item["file_id"], queue, workspace)
                if binding is None or binding[0] != manifest["lease_generation"] or any(
                    binding[1].get(key) != item.get(key) for key in ("latest_revision_id", "work_round_id")
                ):
                    # A new ownership/base context gets a fresh view. Old editors and
                    # every retained sidecar keep their original directory and binding.
                    rotate = True
                    break
            if not rotate and workspace.is_dir() and not any((workspace / item["relative_path"]).is_file() for item in eligible):
                rotate = any(path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
                             for path in workspace.iterdir())
            if rotate:
                folder = "reannotation" if rework else "workspaces"
                workspace = self.ram_root / folder / context.scope / str(assignment_id) / "sessions" / uuid.uuid4().hex
            self.journal.register_workspace(context.scope, assignment_id, queue, workspace)
            workspace.mkdir(parents=True, exist_ok=True)
            missing = [item for item in eligible if not (workspace / item["relative_path"]).is_file()]
            if not missing:
                return 0
            count = compute_ram_batch_limit(missing, limit or self.batch_size or 100, ram_path=workspace)
            selected = missing[:count]
            selected_ids = [item["file_id"] for item in selected]
            # SSD staging avoids a shared ZIP filename and partial publication.
            with tempfile.TemporaryDirectory(dir=self.state_dir, prefix="download-") as directory:
                bundle = Path(directory) / "bundle.zip"
                self.client.download_assignment_bundle(assignment_id, bundle, limit=len(selected),
                    include_annotations=True, queue=queue, file_ids=selected_ids, session=context.session,
                    progress_callback=progress_callback)
                self.ensure_context(context)
                with zipfile.ZipFile(bundle) as archive:
                    inventory = json.loads(archive.read("_bundle_inventory.json"))
                    ids = inventory.get("file_ids")
                    if (inventory.get("protocol_version") != 2 or inventory.get("assignment_id") != assignment_id
                            or inventory.get("ownership_generation") != manifest["lease_generation"]
                            or inventory.get("queue") != queue or not isinstance(ids, list)
                            or len(ids) != len(set(ids)) or set(ids) != set(selected_ids)):
                        raise ValueError("Bundle inventory does not match selected files/ownership")
                    revision_ids = inventory.get("revision_ids", {})
                    staged = []
                    basenames = [Path(item["relative_path"]).name for item in selected]
                    for item in selected:
                        relative = Path(item["relative_path"])
                        if relative.is_absolute() or ".." in relative.parts:
                            raise ValueError("Unsafe manifest path")
                        if revision_ids.get(str(item["file_id"])) != item.get("latest_revision_id"):
                            raise ValueError("Annotation revision changed during download; refresh and retry")
                        image_name = relative.name if basenames.count(relative.name) == 1 else relative.as_posix()
                        info = archive.getinfo(image_name)
                        expected_size = item.get("size")
                        if expected_size and info.file_size != expected_size:
                            raise ValueError("Bundle image size differs from manifest")
                        image = Path(directory) / (str(item["file_id"]) + ".image")
                        with archive.open(info) as source, image.open("wb") as target:
                            shutil.copyfileobj(source, target, length=256 * 1024)
                        label_name = str(Path(image_name).with_suffix(".json"))
                        label = archive.read(label_name) if label_name in archive.namelist() else None
                        if item.get("latest_revision_id") is not None and label is None:
                            raise ValueError("Bundle omitted the advertised annotation revision")
                        staged.append((item, relative, image, label))
                self.ensure_context(context)
                with self.activity_service.workspace_lock:
                    for item, relative, image, label in staged:
                        destination = workspace / relative
                        if not destination.resolve().is_relative_to(workspace.resolve()):
                            raise ValueError("Workspace path escapes assignment")
                        imported_label = None
                        if label is not None:
                            # Inventory-bound server version is always retained separately.
                            retained = self.batches_dir / "incoming" / context.scope / str(assignment_id) / str(item["file_id"])
                            atomic_write_bytes_fsync(retained / (hashlib.sha256(label).hexdigest() + ".json"), label)
                            sidecar = destination.with_suffix(".json")
                            if not sidecar.exists():
                                data = json.loads(label)
                                data.update(checked=False, imagePath=relative.name)
                                # link publishes without replacing an editor's intervening save.
                                payload = encode(data).encode("utf-8")
                                if self._publish_missing(sidecar, payload):
                                    imported_label = payload
                        self._publish_missing_file(destination, image)
                        if imported_label is not None:
                            self.activity.observe(context.scope, assignment_id, item["file_id"],
                                                  destination.with_suffix(".json").name, imported_label, baseline=True)
                        self.review.capture_baselines(context.scope, assignment_id,
                            [(item, destination, destination.with_suffix(".json"))])
                        bound_item = dict(item)
                        if imported_label is None and destination.with_suffix(".json").exists():
                            bound_item["source_provenance"] = "unknown_existing"
                        self.journal.bind_workspace(context.scope, assignment_id, manifest["lease_generation"], bound_item, workspace)
            if progress_callback:
                progress_callback(len(selected), len(selected))
            return len(selected)

    @staticmethod
    def _publish_missing(path, payload):
        import os
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            staged = Path(directory) / "content"
            atomic_write_bytes_fsync(staged, payload)
            try:
                os.link(staged, path)
                return True
            except FileExistsError:
                return False

    @staticmethod
    def _publish_missing_file(path, source):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            staged = Path(directory) / "image"
            with source.open("rb") as incoming, staged.open("wb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, length=256 * 1024)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            try:
                os.link(staged, path)
            except FileExistsError:
                pass

    def sync_exact_annotations(self, assignment_id, ownership_generation, declare_remaining_as_background=False,
                               background_reason="", *, checked_only=False, rework=False, context=None):
        from annotator_agent.agent import _prepare_submission_task_types
        context = context or self.operation_context()
        with self._submission_lock:
            self.ensure_context(context)
            scope = context.scope
            acknowledged = []
            # Reconcile before requesting eligibility: submitted files may no longer appear there.
            pending = self.journal.operations(scope, assignment_id, {"prepared", "unknown"})
            for offset in range(0, len(pending), 50):
                batch = pending[offset:offset + 50]
                try:
                    response = self.client.reconcile_revisions([op["operation_id"] for op in batch], session=context.session)
                    acknowledged.extend(self.journal.apply_receipts(scope, batch, response))
                except Exception as exc:
                    self.last_submission_error = f"Reconciliation pending: {type(exc).__name__}"
                self.ensure_context(context)
            manifest = self.manifest_snapshot(assignment_id, context)
            queue = "rework" if rework else "original"
            workspace = self.workspace_for(assignment_id, scope, rework=rework)
            errors = []
            checked = []
            if declare_remaining_as_background:
                # A v1 background aggregate cannot acknowledge exact local revisions.
                raise RuntimeError("Background declaration requires a separate reviewed workflow; all local files retained")
            from annotator_agent.activity import mapped_images
            candidates = [item for item in manifest["items"] if item.get("queue") == queue]
            for item, image, sidecar in mapped_images(workspace, candidates):
                if not sidecar.is_file():
                    continue
                self.ensure_context(context)
                try:
                    source = sidecar.read_bytes()
                    self.journal.capture_source(scope, assignment_id, item["file_id"], source)
                    data = json.loads(source)
                    if not isinstance(data, dict):
                        raise ValueError("Annotation must be an object")
                    if checked_only and data.get("checked") is not True:
                        continue
                    if self.journal.workspace_acknowledged(scope, assignment_id, item["file_id"], queue, source, workspace):
                        continue
                    # Never revise an unresolved operation after its lease/base changes.
                    previous = self.journal.operations(scope, assignment_id, {"prepared", "unknown"})
                    if any(op["file_id"] == item["file_id"] for op in previous):
                        continue
                    outgoing = [{"annotation_json": strip_embedded_image_data(copy.deepcopy(data))}]
                    _prepare_submission_task_types(outgoing, manifest.get("task_type"))
                    original = self.journal.workspace_context(scope, assignment_id, item["file_id"], queue, workspace)
                    if original is None:
                        errors.append(f"Image {item['file_id']}: download ownership/base revision is unknown; source retained")
                        self.journal.capture_source(scope, assignment_id, item["file_id"], source)
                        continue
                    generation, original_item = original
                    if original_item.get("source_provenance") == "unknown_existing":
                        errors.append(f"Image {item['file_id']}: pre-existing annotation has no verified base; retained for review")
                        continue
                    self.journal.freeze(context, assignment_id, generation, original_item,
                                        source, outgoing[0]["annotation_json"])
                    if checked_only:
                        checked.append((item["file_id"], data, self.review.check_date(sidecar)))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    errors.append(f"Image {item['file_id']}: {exc}")
            eligible_ids = {item["file_id"] for item in candidates}
            retained = self.journal.items(scope, assignment_id)
            for item, _, sidecar in mapped_images(workspace, retained):
                if item["file_id"] in eligible_ids or not sidecar.is_file():
                    continue
                source = sidecar.read_bytes()
                if not self.journal.source_acknowledged(scope, assignment_id, item["file_id"], source):
                    self.journal.capture_source(scope, assignment_id, item["file_id"], source)
                    errors.append(f"Image {item['file_id']}: unsent alternative retained; backend does not advertise this queue")
            if checked:
                self.review.record(scope, assignment_id, checked)
            operations = self.journal.operations(scope, assignment_id, {"prepared", "unknown"})
            # Distinct images per batch, bounded by the actual serialized HTTP body.
            batches = []
            for op in operations:
                if not batches or (batches[-1] and (batches[-1][0]["generation"] != op["generation"] or len(batches[-1]) >= 50)):
                    batches.append([])
                proposed = batches[-1] + [op]
                body = {"assignment_id": assignment_id, "ownership_generation": op["generation"],
                        "items": [json.loads(row["item"]) for row in proposed]}
                if len(encode(body).encode("utf-8")) > 15 * 1024**2:
                    if not batches[-1]:
                        errors.append(f"Image {op['file_id']}: payload exceeds upload limit")
                        continue
                    batches.append([])
                if any(row["file_id"] == op["file_id"] for row in batches[-1]):
                    batches.append([])
                batches[-1].append(op)
            for batch in filter(None, batches):
                self.ensure_context(context)
                for op in batch:
                    self.journal.unknown(scope, op["operation_id"])
                try:
                    response = self.client.submit_revisions(assignment_id, batch[0]["generation"],
                        [json.loads(op["item"]) for op in batch], session=context.session)
                    # Original scoped journal may record a response after logout, but cannot redirect it.
                    acknowledged.extend(self.journal.apply_receipts(scope, batch, response))
                except Exception as exc:
                    errors.append(f"Submission retained for reconciliation: {type(exc).__name__}")
                self.ensure_context(context)
            exact_ids = {op["file_id"] for op in acknowledged}
            try:
                self.refresh_assignment(assignment_id, context)
            except SessionChanged:
                raise
            except Exception:
                errors.append("Progress refresh failed; last known progress retained")
            final_ops = self.journal.operations(scope, assignment_id)
            latest = {}
            conflict_states = {"revision_conflict", "ownership_conflict", "validation_rejected"}
            for op in final_ops:
                latest[op["file_id"], json.loads(op["item"])["queue"]] = op["operation_id"]
            unresolved = [op for op in final_ops if op["state"] in {"prepared", "unknown"} or (
                op["state"] in conflict_states and latest[op["file_id"], json.loads(op["item"])["queue"]] == op["operation_id"])]
            for op in unresolved:
                receipt = json.loads(op["receipt"]) if op["receipt"] else {}
                errors.append(f"Image {op['file_id']}: {receipt.get('reason') or op['state']}; revision retained")
            progress = self.progress_for(assignment_id, scope)
            report = self.review.inspect_workspace(scope, assignment_id, rework=rework)
            completed = bool(progress and progress["original_remaining_count"] == 0 and progress["rework_remaining_count"] == 0
                             and progress["history_coverage"] == "complete" and not progress["status_inconsistent"]
                             and not errors and not unresolved)
            return {**report, "submitted_now": len(exact_ids), "submitted": len(exact_ids), "background": 0,
                    "errors": len(unresolved) if unresolved else len(errors), "failure_reasons": errors[:3],
                    "retained_conflicts": sum(op["state"] in conflict_states for op in final_ops),
                    "batch_completed": completed, "assignment_submitted": completed}
