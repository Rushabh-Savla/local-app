import argparse
import base64
import binascii
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import zipfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Optional, Dict, Any, List

from annotator_agent.revisions import RevisionJournal
from annotator_agent.workflow import ExactWorkflow
from annotator_agent.activity import AnnotationActivityService, AnnotationActivityStore, manifest_workflow, mapped_images
from annotator_agent.api_client import AnnotationServerClient
from annotator_agent.local_cache import LocalAgentCache
from annotator_agent.review import ACCEPTED, ReviewHandoff, read_annotation
from annotator_agent.storage import (
    SsdArchiveStore,
    compute_ram_batch_limit,
    compute_sha256,
    ram_root_dir,
)
from annotator_agent.xany_checkpoint import installed_editor_runner
from annotator_agent.workstation import load_environment, find_editor, editor_environment

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("annotator_agent")


load_environment()

def _is_rework_item(item: Dict[str, Any]) -> bool:
    """Return True if a manifest item was rejected or returned for rework by an admin."""
    state = str(item.get("item_state") or "").upper()
    return state == "REJECTED" or (state == "ANNOTATING" and bool(item.get("rejection_reason")))


def _prepare_submission_task_types(items, task_type=None):
    """Keep the reserved task type string-valued in older server validators."""
    declared_types = set()
    malformed = []
    for item in items:
        annotation = item["annotation_json"]
        flags = annotation.get("flags") if isinstance(annotation, dict) else None
        if not isinstance(flags, dict) or "task_type" not in flags:
            continue
        flag = flags["task_type"]
        if isinstance(flag, str):
            if flag.strip():
                declared_types.add(flag.strip().upper())
        else:
            malformed.append((item, annotation, flags))
    if not isinstance(task_type, str) or task_type.strip().casefold() in {"", "xanylabeling"}:
        task_type = next(iter(declared_types)) if len(declared_types) == 1 else None
    for item, annotation, flags in malformed:
        fixed_flags = {key: value for key, value in flags.items() if key != "task_type"}
        if task_type:
            fixed_flags["task_type"] = task_type
        payload = {**annotation, "flags": fixed_flags}
        item["annotation_json"] = payload
        item["content_hash"] = hashlib.sha256(json.dumps(payload, indent=2).encode("utf-8")).hexdigest()


class AnnotatorAgent(ExactWorkflow):
    """Desktop agent running on annotator workstation."""

    def __init__(
        self,
        server_url: Optional[str] = None,
        local_root: Optional[str] = None,
        batch_size: Optional[int] = None,
        xanylabeling_bin: str = "xanylabeling",
    ):
        resolved_url = server_url or os.getenv("SERVER_URL") or os.getenv("PUBLIC_BASE_URL") or ""
        self.server_url = resolved_url.rstrip("/")
        clean_root = str(local_root or os.getenv("ROOT") or "~/nas_annotation_workspace").strip().strip("'\"")
        clean_root = os.path.expandvars(os.path.expanduser(clean_root))
        self.root = Path(clean_root).resolve()
        self.batch_size = batch_size
        self.xanylabeling_bin = xanylabeling_bin

        # Paths
        self.state_dir = self.root / "state"
        self.batches_dir = self.root / "batches"
        self.backups_dir = self.root / "backups"
        self.legacy_dir = self.root / "current"
        self.token_file = self.state_dir / "agent_token.json"

        self._ensure_paths()
        self.ram_root = ram_root_dir(self.root) / hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        self.ram_root.mkdir(parents=True, exist_ok=True)
        self.cache = LocalAgentCache(self.state_dir / "agent_cache.db")
        self.ssd_archive = SsdArchiveStore(self.state_dir / "agent_cache.db", self.batches_dir / "ssd_archive")
        self.client = AnnotationServerClient(base_url=self.server_url)
        self.user_id = None
        self._session_epoch = 0
        self._download_lock = threading.Lock()
        self._submission_lock = threading.Lock()
        self._metadata_lock = threading.RLock()
        self.journal = RevisionJournal(self.cache)
        self._load_token()
        self.activity = AnnotationActivityStore(self.cache)
        self.activity_service = AnnotationActivityService(self)
        self.review = ReviewHandoff(self)
        self.display_assignment_id = None
        self.display_rework = False
        self.assignment_metadata = {}

    def _ensure_paths(self):
        for p in (self.state_dir, self.batches_dir, self.backups_dir):
            p.mkdir(parents=True, exist_ok=True)
        if not self.legacy_dir.exists() and not self.legacy_dir.is_symlink():
            self.legacy_dir.mkdir(parents=True, exist_ok=True)

    @property
    def activity_scope(self):
        if (not self.user_id or not self.saved_username or self.auth_server != self.client.base_url.rstrip("/")
                or self.activity_token != self.client.token):
            return None
        return hashlib.sha256(
            f"{self.auth_server}\0uid:{self.user_id}".encode("utf-8")
        ).hexdigest()

    def workspace_for(self, assignment_id, scope=None, *, rework=False):
        scope = scope or self.activity_scope
        if assignment_id is None or scope is None:
            return self.legacy_dir
        folder = "reannotation" if rework else "workspaces"
        base = self.ram_root / folder / scope / str(int(assignment_id))
        active = self.journal.workspace_paths(scope, assignment_id, "rework" if rework else "original", active_only=True)
        if active and Path(active[0]).resolve().is_relative_to(base.resolve()):
            return Path(active[0])
        return base

    def workspaces_for(self, assignment_id, scope, *, rework=False):
        current = self.workspace_for(assignment_id, scope, rework=rework)
        paths = self.journal.workspace_paths(scope, assignment_id, "rework" if rework else "original")
        return list(dict.fromkeys([current, *(Path(path) for path in paths)]))

    def legacy_workspace_for(self, assignment_id, scope=None, *, rework=False):
        scope = scope or self.activity_scope
        if assignment_id is None or scope is None:
            return self.legacy_dir
        folder = "reannotation" if rework else "workspaces"
        return self.batches_dir / folder / scope / str(int(assignment_id))

    @property
    def current_dir(self):
        return self.workspace_for(self.display_assignment_id, rework=self.display_rework)

    def _register_manifest(self, manifest, scope):
        if not scope or scope != self.activity_scope:
            return
        assignment_id = manifest["assignment_id"]
        metadata = self.assignment_metadata.get((scope, assignment_id))
        if metadata is None and not (
            manifest.get("annotator_id") and (manifest.get("project_id") or manifest.get("dataset_id"))
        ):
            try:
                metadata = next((item for item in self.list_assignments() if item["id"] == assignment_id), None)
            except Exception as exc:
                logger.debug("Could not resolve metadata for assignment %s: %s", assignment_id, type(exc).__name__)
        metadata = metadata or {}
        owner_id = manifest.get("annotator_id") or metadata.get("annotator_id")
        try:
            payload = self.activity_token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if int(claims["uid"]) != owner_id or scope != self.activity_scope:
                return
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, binascii.Error):
            return
        if "scope" in manifest:
            self.journal.register_manifest(scope, manifest)
        self.activity.register(scope, {
            **manifest,
            "annotator_id": owner_id,
            "project_id": manifest.get("project_id") if "project_id" in manifest else metadata.get("project_id"),
            "assignment_status": manifest.get("assignment_status") or metadata.get("status"),
        })

    def list_assignments(self, context=None):
        context = context or self.operation_context()
        with self._metadata_lock:
            self.ensure_context(context)
            assignments = self.client.get_my_assignments(session=context.session)
            self.ensure_context(context)
            for assignment in assignments:
                self.assignment_metadata[context.scope, assignment["id"]] = assignment
                if "progress" in assignment:
                    self.journal.save_progress(context.scope, assignment["id"], assignment["progress"])
        return assignments

    def adopt_legacy_workspace(self, assignment_id, items, workspace):
        # Unscoped hashes do not establish ownership. Legacy data stays in place.
        return

    def _load_token(self):
        self.saved_username = None
        self.activity_token = None
        self.auth_server = self.client.base_url
        if self.token_file.exists():
            try:
                data = json.loads(self.token_file.read_text(encoding="utf-8"))
                self.auth_server = data.get("server_url", self.client.base_url).rstrip("/")
                if self.auth_server == self.client.base_url:
                    self.client.token = self.activity_token = data.get("access_token")
                    self.saved_username = data.get("username")
                    self.user_id = data.get("user_id") or self._token_user_id(self.client.token)
            except Exception:
                pass

    @staticmethod
    def _token_user_id(token):
        try:
            payload = token.split(".")[1]
            uid = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["uid"]
            return int(uid) if int(uid) > 0 else None
        except (AttributeError, IndexError, KeyError, ValueError, TypeError, binascii.Error):
            return None

    def _save_token(self, token: str, username: str):
        self._session_epoch += 1
        self.user_id = self._token_user_id(token) or self.user_id
        self.saved_username = username
        self.activity_token = token
        self.auth_server = self.client.base_url.rstrip("/")
        data = {"access_token": token, "username": username, "user_id": self.user_id, "server_url": self.auth_server,
                "updated_at": int(time.time())}
        self.token_file.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass

    def login(self, username: str, password: str):
        """Authenticate with central server."""
        self._session_epoch += 1
        epoch = self._session_epoch
        base_url = self.client.base_url.rstrip("/")
        token = self.client.authenticate(username, password, base_url=base_url)
        identity = self.client.get_me(session={"base_url": base_url, "token": token})
        if epoch != self._session_epoch or self.client.base_url.rstrip("/") != base_url:
            raise RuntimeError("Sign-in superseded by another session; response discarded")
        self.client.token = token
        self.user_id = int(identity["id"])
        self._save_token(token, username)
        logger.info(f"Successfully authenticated as '{username}' to {self.server_url}.")

    def get_active_assignment(self, context=None) -> Optional[Dict[str, Any]]:
        """Find active assignment in READY, IN_PROGRESS, or PREPARING status."""
        assignments = self.list_assignments(context)
        for a in assignments:
            if a["status"] in {"READY", "IN_PROGRESS", "PREPARING"}:
                return a
        return None

    def get_nas_status(self) -> Dict[str, Any]:
        """Check real-time NAS connectivity via central server."""
        return self.client.get_nas_status()

    def get_rejected_items(self, assignment_id: int) -> List[Dict[str, Any]]:
        """Return manifest items that were rejected or returned for rework."""
        manifest = self.client.get_assignment_manifest(assignment_id)
        return [
            {
                "file_id": it["file_id"],
                "relative_path": it.get("relative_path", ""),
                "rejection_reason": it.get("rejection_reason") or "",
            }
            for it in manifest.get("items", [])
            if _is_rework_item(it)
        ]

    def sync_manifest_rework(self, assignment_id: int):
        context = self.operation_context()
        manifest = self.manifest_snapshot(assignment_id, context)
        # Files stay in their existing workspace; no manifest may move/delete edits.
        return [item for item in manifest.get("items", []) if item.get("queue") == "rework"]

    def _separate_returned_files(self, scope, assignment_id, items):
        # Eligibility must never move or overwrite an unsent alternative.
        return

    def fetch_batch(self, assignment_id, limit=None, progress_callback=None, *, rework=False, context=None):
        return self.fetch_exact_batch(assignment_id, limit, progress_callback, rework=rework, context=context)

    def _import_mounted_annotations(self, scope, assignment_id, workspace, items):
        """Fill missing sidecars from the NAS workspace reported by the authenticated API."""
        mount = os.getenv("ANNOTATION_NAS_ROOT", "").strip()
        if not mount or not scope or scope != self.activity_scope:
            return []
        pending = [
            (Path(item["relative_path"]).with_suffix(".json"), image, sidecar)
            for item, image, sidecar in mapped_images(workspace, items)
            if not sidecar.exists()
        ]
        if not pending:
            return []
        metadata = self.assignment_metadata.get((scope, assignment_id), {})
        if not metadata.get("workspace_path"):
            try:
                self.list_assignments()
            except Exception as exc:
                logger.warning("Could not resolve mounted NAS workspace for assignment %s: %s",
                               assignment_id, type(exc).__name__)
                return []
            metadata = self.assignment_metadata.get((scope, assignment_id), {})
        if scope != self.activity_scope:
            return []
        raw_ws = str(metadata.get("workspace_path") or ".").strip()
        if ":" in raw_ws and not raw_ws.startswith("/"):
            raw_ws = raw_ws.split(":", 1)[1].lstrip("/")
        relative_workspace = Path(raw_ws or ".")
        if relative_workspace == Path(".") or relative_workspace.is_absolute() or ".." in relative_workspace.parts:
            return []
        root = Path(mount).expanduser().resolve()
        candidates = [root / relative_workspace / "images", root / relative_workspace]
        source_root = next((c for c in candidates if c.is_dir()), None)
        if source_root is None:
            logger.warning("Mounted NAS images folder unavailable for assignment %s: %s", assignment_id, candidates[0])
            return []

        imported = []
        for relative, image, sidecar in pending:
            try:
                source = source_root / relative
                if relative.parts[0] == "images" and not source.is_file():
                    source = source_root.joinpath(*relative.parts[1:])
                source = source.resolve()
                if not source.is_relative_to(source_root) or not source.is_file():
                    continue
                data = read_annotation(source)
                if not isinstance(data, dict) or not isinstance(data.get("shapes"), list):
                    logger.warning("Skipping invalid NAS annotation %s", source)
                    continue
                data.update(imagePath=image.name, checked=False)
                with tempfile.TemporaryDirectory(dir=sidecar.parent) as staging:
                    staged = Path(staging) / sidecar.name
                    staged.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    # Publish the whole file without replacing a label the editor just saved.
                    os.link(staged, sidecar)
                    imported.append(sidecar)
            except FileExistsError:
                continue
            except OSError as exc:
                logger.warning("Could not import NAS annotation %s: %s", relative, exc)
        if imported:
            logger.info("Imported %s missing NAS annotations for assignment %s.", len(imported), assignment_id)
        return imported

    def find_xanylabeling(self) -> Optional[str]:
        """Resolve the editor configured for this workstation."""
        return find_editor(self.xanylabeling_bin)

    def _restore_rework(self, workspace, scope, assignment_id, items, imported_sidecars):
        imported = set(imported_sidecars)
        baselines = []
        for item, _, sidecar in mapped_images(workspace, items):
            if sidecar in imported and sidecar.is_file() and not _is_rework_item(item):
                baselines.append((item["file_id"], sidecar.name, sidecar.read_bytes(), None, True))
            elif _is_rework_item(item) and (not sidecar.exists() or sidecar in imported):
                saved = self.activity.restore_content(scope, assignment_id, item["file_id"])
                if saved is not None:
                    data = json.loads(saved)
                    if data.get("checked") is True:
                        data["checked"] = False
                        saved = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    sidecar.write_bytes(saved)
                    baselines.append((item["file_id"], sidecar.name, saved, None, True))
                    self.review.capture_baselines(scope, assignment_id, [(item, None, sidecar)], replace=True)
                elif sidecar.is_file():
                    baselines.append((item["file_id"], sidecar.name, sidecar.read_bytes(), None, True))
        self.activity.observe_batch(scope, assignment_id, baselines)

    def prepare_xanylabeling_workspace(self, workspace: Optional[Path] = None) -> tuple[Path, Path]:
        """Ensure downloaded JSON annotations sit alongside their images and return (filename_target, output_dir)."""
        workspace = workspace or self.current_dir
        workspace.mkdir(parents=True, exist_ok=True)
        img_exts = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

        all_files = [f for f in workspace.rglob("*") if f.is_file()]
        image_files = sorted(f for f in all_files if f.suffix.lower() in img_exts)
        image_stems = Counter(image.stem.casefold() for image in image_files)
        sidecars_by_stem: Dict[str, List[Path]] = {}
        for f in sorted(all_files):
            if f.suffix.lower() == ".json":
                sidecars_by_stem.setdefault(f.stem.casefold(), []).append(f)

        for img_path in image_files:
            expected_json = img_path.with_suffix(".json")
            stem = img_path.stem.casefold()
            candidates = sidecars_by_stem.get(stem, [])
            src_json = expected_json if expected_json.is_file() else None
            if src_json is None and image_stems[stem] == 1 and len(candidates) == 1:
                src_json = candidates[0]
            if not src_json or not src_json.is_file():
                continue

            if src_json != expected_json and not expected_json.exists():
                try:
                    shutil.move(str(src_json), str(expected_json))
                    src_json = expected_json
                except Exception as exc:
                    logger.warning(f"Could not move annotation {src_json} next to {img_path}: {exc}")

            # Normalize imagePath inside the annotation JSON so XAnyLabeling loads it reliably
            try:
                data = json.loads(src_json.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("imagePath") != img_path.name:
                    data["imagePath"] = img_path.name
                    tmp_path = src_json.with_suffix(".json.tmp")
                    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    os.replace(tmp_path, src_json)
            except Exception as exc:
                logger.warning(f"Could not normalize imagePath in {src_json}: {exc}")

        if image_files:
            image_dir = image_files[0].parent
            return image_dir, image_dir
        return workspace, workspace

    def recover_assignment_state(
        self,
        assignment_id: int,
        scope: Optional[str] = None,
        *,
        rework: bool = False,
        items: Optional[List[Dict[str, Any]]] = None,
        allow_download: bool = True,
    ) -> Dict[str, int]:
        """Restore committed Passed pairs and saved drafts from SSD into RAM workspace."""
        scope = scope or self.activity_scope
        if not scope:
            return {"passed_restored": 0, "drafts_restored": 0}
        workspace = self.workspace_for(assignment_id, scope, rework=rework)
        workspace.mkdir(parents=True, exist_ok=True)
        arch_dir = self.ssd_archive.archive_dir(scope, assignment_id, rework=rework)
        self.ssd_archive.cleanup_incomplete_writes(arch_dir)

        passed_restored = 0
        drafts_restored = 0

        allowed = {item["file_id"] for item in (items if items is not None else self.journal.items(scope, assignment_id, eligible_only=True))
                   if item.get("queue") == ("rework" if rework else "original")}
        passed_pairs = self.ssd_archive.get_passed_pairs(scope, assignment_id)
        for image_id, row in passed_pairs.items():
            if image_id not in allowed:
                continue
            if row["submitted_at"] is not None:
                continue
            src_img = Path(row["image_path"])
            src_json = Path(row["json_path"])
            if not (src_img.is_file() and src_json.is_file()):
                continue
            dst_img = workspace / row["relative_path"]
            dst_json = dst_img.with_suffix(".json")
            dst_img.parent.mkdir(parents=True, exist_ok=True)
            if not dst_img.exists():
                shutil.copy2(src_img, dst_img)
            if not dst_json.exists():
                shutil.copy2(src_json, dst_json)
            passed_restored += 1

        drafts = self.ssd_archive.get_drafts(scope, assignment_id)
        for image_id, row in drafts.items():
            if image_id not in allowed:
                continue
            if image_id in passed_pairs:
                continue
            src_draft = Path(row["draft_path"])
            if not src_draft.is_file():
                continue
            dst_img = workspace / row["relative_path"]
            dst_json = dst_img.with_suffix(".json")
            dst_img.parent.mkdir(parents=True, exist_ok=True)
            if not dst_img.exists() and allow_download:
                try:
                    raw = self.client.download_image(assignment_id, image_id)
                    expected_cs = row["image_checksum"]
                    actual_cs = hashlib.sha256(raw).hexdigest()
                    if not expected_cs or expected_cs == actual_cs:
                        dst_img.write_bytes(raw)
                except Exception as exc:
                    logger.debug("Could not re-download draft image %s: %s", image_id, exc)
            if dst_img.is_file() and not dst_json.exists():
                shutil.copy2(src_draft, dst_json)
                drafts_restored += 1

        return {"passed_restored": passed_restored, "drafts_restored": drafts_restored}

    def maybe_prefetch_next_batch(self, assignment_id: int, *, rework: bool = False) -> int:
        """Automatically download the next RAM batch once >=50% of current batch is Passed/Submitted."""
        scope = self.activity_scope
        if not scope:
            return 0
        manifest = self.client.get_assignment_manifest(assignment_id)
        items = [
            it for it in manifest.get("items", [])
            if _is_rework_item(it) == rework and manifest_workflow(it) not in ACCEPTED
        ]
        if not items:
            return 0
        workspace = self.workspace_for(assignment_id, scope, rework=rework)
        present = list(mapped_images(workspace, items))
        present_ids = {it["file_id"] for it, _, _ in present}
        remaining = [it for it in items if it["file_id"] not in present_ids]
        if not present or not remaining:
            return 0

        passed_pairs = self.ssd_archive.get_passed_pairs(scope, assignment_id)
        completed_in_batch = sum(1 for it, _, _ in present if it["file_id"] in passed_pairs)
        if completed_in_batch * 2 < len(present):
            return 0

        chunk = compute_ram_batch_limit(remaining, min(2000, len(remaining)), ram_path=workspace, max_chunk_items=250)
        return self.fetch_batch(assignment_id, limit=chunk, rework=rework)

    def launch_xanylabeling(self, assignment_id: Optional[int] = None, *, rework=False) -> Optional[subprocess.Popen]:
        """Launch XAnyLabeling directly on local batch directory with auto-loading and safety flags."""
        workspace = self.workspace_for(assignment_id, rework=rework) if assignment_id is not None else self.current_dir
        scope = self.activity_scope
        if assignment_id is not None and scope:
            self.recover_assignment_state(assignment_id, scope, rework=rework, allow_download=True)
        with self.activity_service.workspace_lock:
            filename_target, output_dir = self.prepare_xanylabeling_workspace(workspace)
            if assignment_id is not None:
                self.review.capture_baselines(
                    scope, assignment_id, mapped_images(workspace, self.activity.items(scope, assignment_id))
                )
        if assignment_id is not None:
            filename_target = workspace
            output_dir = workspace
        output_args = [] if assignment_id is not None else ["--output", str(output_dir)]
        exe = self.find_xanylabeling()

        if not exe:
            logger.error("X-AnyLabeling not found. Set XANYLABELING in .env and run python -m annotator_agent.doctor.")
            return None
        env = editor_environment(exe)

        editor_args = ["--filename", str(filename_target), *output_args]
        if env.get("XANYLABELING_QT_PLATFORM", "").strip():
            editor_args += ["--qt-platform", env["XANYLABELING_QT_PLATFORM"].strip()]
        cmd = [exe, *editor_args]
        if assignment_id is not None and scope:
            interpreter = installed_editor_runner(exe)
            if interpreter:
                arch_dir = self.ssd_archive.archive_dir(scope, assignment_id, rework=rework)
                cmd = [
                    *interpreter, "-E", str(Path(__file__).with_name("xany_checkpoint.py").resolve()),
                    "--workspace", str(workspace), "--database", str(self.cache.db_path),
                    "--archive", str(arch_dir),
                    "--scope", scope, "--assignment", str(assignment_id),
                    *(["--rework"] if rework else []),
                    "--editor", exe, "--", *editor_args,
                ]
            else:
                logger.info("Automatic review requires the Python installation of X-AnyLabeling.")

        logger.info(f"Launching XAnyLabeling directly: {' '.join(cmd)}")
        proc = subprocess.Popen(cmd, cwd=str(output_dir), env=env)

        pid_file = self.state_dir / "app.pid"
        try:
            pid_file.write_text(str(proc.pid))
        except Exception:
            pass
        return proc

    def sync_annotations(self, assignment_id, ownership_generation,
                         declare_remaining_as_background=False, background_reason="", *, checked_only=False, rework=False, context=None):
        return self.sync_exact_annotations(assignment_id, ownership_generation,
            declare_remaining_as_background, background_reason, checked_only=checked_only, rework=rework, context=context)

    def status(self) -> Dict[str, Any]:
        """Check status of agent, active assignment, and local workspace."""
        active = None
        summary = {}
        if self.client.token:
            try:
                active = self.get_active_assignment()
                if active:
                    summary = {"local_eligible": len(self.journal.items(self.activity_scope, active["id"], eligible_only=True))}
            except Exception as exc:
                logger.warning(f"Could not retrieve active assignment: {exc}")

        return {
            "server_url": self.server_url,
            "authenticated": bool(self.client.token),
            "active_assignment": active,
            "local_workspace": str(self.current_dir),
            "batch_summary": summary,
        }


    def clean_workspace(self, assignment_id: Optional[int] = None, clear_cache: bool = True, *, rework=False) -> int:
        """Clean the local current workspace directory and optionally clear cached download database records."""
        raise RuntimeError("Workspace retention is enabled. Annotation revisions and backups are preserved.")


def main():
    parser = argparse.ArgumentParser(description="Central Annotator Desktop Agent")
    parser.add_argument("--server-url", default=os.getenv("SERVER_URL") or os.getenv("PUBLIC_BASE_URL") or "")
    parser.add_argument("--local-root", default=os.getenv("ROOT") or "~/nas_annotation_workspace")
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--xanylabeling", default=os.getenv("XANYLABELING") or "xanylabeling")

    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login")
    p_login.add_argument("--username", required=True)
    p_login.add_argument("--password", required=True)

    sub.add_parser("status")
    for command in ("fetch", "sync", "launch", "clean"):
        sub.add_parser(command).add_argument("--rework", action="store_true",
                                             help="Use the returned-image queue")

    args = parser.parse_args()
    agent = AnnotatorAgent(
        server_url=args.server_url,
        local_root=args.local_root,
        batch_size=args.batch_size,
        xanylabeling_bin=args.xanylabeling,
    )

    if args.command == "login":
        agent.login(args.username, args.password)
    elif args.command == "status":
        st = agent.status()
        print(json.dumps(st, indent=2))
    elif args.command == "fetch":
        active = agent.get_active_assignment()
        if not active:
            print("No active assignment found for current user.")
            sys.exit(1)
        count = agent.fetch_batch(active["id"], rework=args.rework)
        print(f"Downloaded {count} images.")
    elif args.command == "sync":
        active = agent.get_active_assignment()
        if not active:
            print("No active assignment found for current user.")
            sys.exit(1)
        res = agent.sync_annotations(active["id"], active["lease_generation"], rework=args.rework)
        print(json.dumps(res, indent=2))
    elif args.command == "launch":
        try:
            active = agent.get_active_assignment()
        except Exception:
            assignments = agent.activity.assignments(agent.activity_scope)
            active = {"id": assignments[0]["assignment_id"]} if assignments else None
        if active:
            try:
                agent.sync_manifest_rework(active["id"])
            except Exception:
                pass
        agent.activity_service.start()
        try:
            process = agent.launch_xanylabeling(active["id"] if active else None, rework=args.rework)
            if process:
                process.wait()
                agent.activity_service.flush_observations()
        finally:
            agent.activity_service.stop()
    elif args.command == "clean":
        active = agent.get_active_assignment()
        count = agent.clean_workspace(active["id"] if active else None, rework=args.rework)
        print(f"Cleaned {count} items from local workspace.")


if __name__ == "__main__":
    main()

