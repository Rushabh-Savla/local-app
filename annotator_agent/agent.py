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
import zipfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Optional, Dict, Any, List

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("annotator_agent")


def _load_env_if_present() -> None:
    candidates = [
        Path(__file__).resolve().parent.parent / ".env",
        Path.cwd() / ".env",
    ]
    for c in candidates:
        if c.is_file():
            try:
                with open(c, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if " #" in v:
                            v = v.split(" #", 1)[0].strip()
                        elif "\t#" in v:
                            v = v.split("\t#", 1)[0].strip()
                        v = os.path.expandvars(os.path.expanduser(v)).strip()
                        if k:
                            os.environ[k] = v
                break
            except Exception:
                pass


_load_env_if_present()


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


class AnnotatorAgent:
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
        self.ram_root = ram_root_dir(self.root)
        self.ram_root.mkdir(parents=True, exist_ok=True)
        self.cache = LocalAgentCache(self.state_dir / "agent_cache.db")
        self.ssd_archive = SsdArchiveStore(self.state_dir / "agent_cache.db", self.batches_dir / "ssd_archive")
        self.client = AnnotationServerClient(base_url=self.server_url)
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
        if (not self.saved_username or self.auth_server != self.client.base_url.rstrip("/")
                or self.activity_token != self.client.token):
            return None
        return hashlib.sha256(
            f"{self.auth_server}\0{self.saved_username}".encode("utf-8")
        ).hexdigest()

    def workspace_for(self, assignment_id, scope=None, *, rework=False):
        scope = scope or self.activity_scope
        if assignment_id is None or scope is None:
            return self.legacy_dir
        folder = "reannotation" if rework else "workspaces"
        return self.ram_root / folder / scope / str(int(assignment_id))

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
        self.activity.register(scope, {
            **manifest,
            "annotator_id": owner_id,
            "project_id": manifest.get("project_id") or manifest.get("dataset_id")
            or metadata.get("project_id") or metadata.get("dataset_id"),
            "assignment_status": manifest.get("assignment_status") or metadata.get("status"),
        })

    def list_assignments(self):
        scope = self.activity_scope
        assignments = self.client.get_my_assignments()
        for assignment in assignments:
            self.assignment_metadata[scope, assignment["id"]] = assignment
        return assignments

    def adopt_legacy_workspace(self, assignment_id, items, workspace):
        """Move legacy pairs only when the old download hash verifies the image identity."""
        if workspace == self.legacy_dir or not self.legacy_dir.is_dir():
            return
        with closing(self.cache._get_connection()) as conn, conn:
            hashes = dict(conn.execute(
                "SELECT file_id, local_hash FROM local_items WHERE assignment_id=? AND local_hash IS NOT NULL",
                (assignment_id,),
            ))
        for item, image, sidecar in mapped_images(self.legacy_dir, items):
            checksum = hashes.get(item["file_id"])
            if not checksum or hashlib.sha256(image.read_bytes()).hexdigest() != checksum:
                continue
            destination = workspace / image.relative_to(self.legacy_dir)
            target_json = destination.with_suffix(".json")
            if destination.exists() or target_json.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Leave the source intact until the pair is copied.
            if sidecar.is_file():
                shutil.copy2(sidecar, target_json)
            shutil.copy2(image, destination)
            sidecar.unlink(missing_ok=True)
            image.unlink()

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
            except Exception:
                pass

    def _save_token(self, token: str, username: str):
        self.saved_username = username
        self.activity_token = token
        self.auth_server = self.client.base_url.rstrip("/")
        data = {"access_token": token, "username": username, "server_url": self.auth_server,
                "updated_at": int(time.time())}
        self.token_file.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass

    def login(self, username: str, password: str):
        """Authenticate with central server."""
        token = self.client.login(username, password)
        self._save_token(token, username)
        logger.info(f"Successfully authenticated as '{username}' to {self.server_url}.")

    def get_active_assignment(self) -> Optional[Dict[str, Any]]:
        """Find active assignment in READY, IN_PROGRESS, or PREPARING status."""
        assignments = self.list_assignments()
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

    def sync_manifest_rework(self, assignment_id: int) -> List[Dict[str, Any]]:
        """Sync manifest rework items and reset their local_state to PENDING."""
        scope = self.activity_scope
        manifest = self.client.get_assignment_manifest(assignment_id)
        if scope != self.activity_scope:
            return []
        self._register_manifest(manifest, scope)
        with self.activity_service.workspace_lock:
            self.adopt_legacy_workspace(assignment_id, manifest.get("items", []), self.workspace_for(assignment_id, scope))
            self._separate_returned_files(scope, assignment_id, manifest.get("items", []))
        self.cache.save_manifest(manifest)

        rework_items = [
            {
                "file_id": it["file_id"],
                "relative_path": it.get("relative_path", ""),
                "rejection_reason": it.get("rejection_reason") or "",
            }
            for it in manifest.get("items", [])
            if _is_rework_item(it)
        ]
        if rework_items:
            with closing(self.cache._get_connection()) as conn, conn:
                conn.executemany(
                    "UPDATE local_items SET local_state='PENDING' WHERE assignment_id=? AND file_id=?",
                    [(assignment_id, it["file_id"]) for it in rework_items],
                )
                conn.commit()
        return rework_items

    def _separate_returned_files(self, scope, assignment_id, items):
        if not scope:
            return
        original = self.workspace_for(assignment_id, scope)
        reannotation = self.workspace_for(assignment_id, scope, rework=True)
        for item, image, sidecar in mapped_images(original, items):
            if not _is_rework_item(item):
                continue
            destination = reannotation / image.relative_to(original)
            destination.parent.mkdir(parents=True, exist_ok=True)
            label = destination.with_suffix(".json")
            if sidecar.is_file():
                if label.exists():
                    content = sidecar.read_bytes()
                    backup = self.backups_dir / scope / str(assignment_id) / str(item["file_id"])
                    backup.mkdir(parents=True, exist_ok=True)
                    (backup / f"{hashlib.sha256(content).hexdigest()}.json").write_bytes(content)
                    sidecar.unlink()
                else:
                    sidecar.replace(label)
                    data = read_annotation(label)
                    if isinstance(data, dict) and data.get("checked") is True:
                        previous = label.read_bytes()
                        saved = self.activity.restore_content(scope, assignment_id, item["file_id"])
                        data["checked"] = False
                        reset = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        label.write_bytes(reset)
                        if saved is None or saved == previous:
                            self.activity.observe_batch(scope, assignment_id, [
                                (item["file_id"], label.name, reset, None, True),
                            ])
            image.replace(destination)

    def fetch_batch(
        self,
        assignment_id: int,
        limit: Optional[int] = None,
        progress_callback: Optional[Any] = None,
        *,
        rework: bool = False,
    ) -> int:
        """Download work for the selected assignment queue."""
        scope = self.activity_scope
        original = self.workspace_for(assignment_id, scope)
        workspace = self.workspace_for(assignment_id, scope, rework=rework)
        manifest = self.client.get_assignment_manifest(assignment_id)
        self._register_manifest(manifest, scope)
        items = manifest.get("items", [])
        self.cache.save_manifest(manifest)
        with self.activity_service.workspace_lock:
            self.adopt_legacy_workspace(assignment_id, items, original)
            self._separate_returned_files(scope, assignment_id, items)
        eligible = [
            item for item in items
            if _is_rework_item(item) == rework and manifest_workflow(item) not in ACCEPTED
        ]
        if not eligible:
            return 0

        # Recover any committed SSD pairs and drafts before downloading
        self.recover_assignment_state(assignment_id, scope, rework=rework, items=eligible, allow_download=False)

        requested_limit = limit or self.batch_size or 2000
        present_ids = {item["file_id"] for item, _, _ in mapped_images(workspace, eligible)}
        not_yet_downloaded = [item for item in eligible if item["file_id"] not in present_ids]
        effective_limit = compute_ram_batch_limit(
            not_yet_downloaded or eligible,
            requested_limit,
            ram_path=workspace,
            max_chunk_items=250,
        )
        by_path = {}
        flat_counts = Counter(Path(item["relative_path"]).name for item in items)
        flat_labels = Counter(Path(item["relative_path"]).with_suffix(".json").name for item in items)
        for item in eligible:
            image = Path(item["relative_path"])
            if image.is_absolute() or ".." in image.parts:
                continue
            label = image.with_suffix(".json")
            by_path[image.as_posix()] = image
            by_path[label.as_posix()] = label
            if flat_counts[image.name] == 1:
                by_path[image.name] = image
            if flat_labels[label.name] == 1:
                by_path[label.name] = label

        workspace.mkdir(parents=True, exist_ok=True)
        imported_sidecars = []
        queue = "rework" if rework else "original"
        ram_bundles_dir = self.ram_root / "bundles"
        ram_bundles_dir.mkdir(parents=True, exist_ok=True)
        bundle = ram_bundles_dir / f"assignment_{scope}_{assignment_id}_{queue}.zip"

        def on_stream_progress(downloaded, total):
            if progress_callback and total:
                progress_callback(int(downloaded / total * 100), 100)

        try:
            self.client.download_assignment_bundle(
                assignment_id, bundle, limit=effective_limit, progress_callback=on_stream_progress,
                include_annotations=True, queue=queue,
            )
            with self.activity_service.workspace_lock, zipfile.ZipFile(bundle) as archive:
                for member in archive.infolist():
                    relative = by_path.get(member.filename)
                    if relative is None or member.is_dir():
                        continue
                    destination = workspace / relative
                    if destination.exists() or not destination.resolve().is_relative_to(workspace.resolve()):
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
                        staged = Path(staging) / destination.name
                        with archive.open(member) as source, staged.open("wb") as target:
                            shutil.copyfileobj(source, target)
                        staged.replace(destination)
                    if destination.suffix.lower() == ".json":
                        data = read_annotation(destination)
                        if isinstance(data, dict) and data.get("checked") is not False:
                            data["checked"] = False
                            destination.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                        imported_sidecars.append(destination)
        except Exception as exc:
            logger.warning("Could not download %s bundle for assignment %s: %s", queue, assignment_id, exc)
        finally:
            bundle.unlink(missing_ok=True)

        present_ids = {item["file_id"] for item, _, _ in mapped_images(workspace, eligible)}
        remaining = [item for item in eligible if item["file_id"] not in present_ids]
        for item in remaining[:max(0, min(effective_limit, len(eligible)) - len(present_ids))]:
            destination = workspace / item["relative_path"]
            if not destination.resolve().is_relative_to(workspace.resolve()):
                continue
            try:
                content = self.client.download_image(assignment_id, item["file_id"])
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            except Exception as exc:
                logger.warning("Could not download image %s: %s", item["file_id"], exc)

        with self.activity_service.workspace_lock:
            imported_sidecars.extend(self._import_mounted_annotations(scope, assignment_id, workspace, eligible))
            self.prepare_xanylabeling_workspace(workspace)
            self._restore_rework(workspace, scope, assignment_id, eligible, imported_sidecars)
            paths = list(mapped_images(workspace, eligible))
            if imported_sidecars:
                imported = set(imported_sidecars)
                self.review.capture_baselines(
                    scope, assignment_id, (entry for entry in paths if entry[2] in imported), replace=True,
                )
            self.review.capture_baselines(scope, assignment_id, paths)
        with closing(self.cache._get_connection()) as conn, conn:
            conn.executemany("""
                UPDATE local_items SET local_state='DOWNLOADED', local_hash=?
                WHERE assignment_id=? AND file_id=? AND local_state != 'SUBMITTED'
            """, [(hashlib.sha256(image.read_bytes()).hexdigest(), assignment_id, item["file_id"])
                  for item, image, _ in paths])
        if not paths:
            raise RuntimeError(f"No {queue} images could be downloaded for assignment {assignment_id}.")
        if progress_callback:
            progress_callback(len(paths), len(paths))
        return len(paths)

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
        """Locate the XAnyLabeling binary across known locations and virtual environments."""
        exe = shutil.which(self.xanylabeling_bin)
        if exe:
            return exe

        candidates = [
            Path.home() / "xanylabeling-venv-new" / "bin" / "xanylabeling",
            Path("/home/easemyai/xanylabeling-venv-new/bin/xanylabeling"),
            Path.home() / ".local" / "bin" / "xanylabeling",
            Path.home() / "miniconda3" / "bin" / "xanylabeling",
            Path.home() / "anaconda3" / "bin" / "xanylabeling",
            Path("/usr/local/bin/xanylabeling"),
            Path("/usr/bin/xanylabeling"),
        ]
        for c in candidates:
            if c.is_file() and os.access(c, os.X_OK):
                return str(c)

        try:
            res = subprocess.run(
                ["bash", "-lc", "source ~/xanylabeling-venv-new/bin/activate 2>/dev/null && which xanylabeling"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            out = res.stdout.strip()
            if res.returncode == 0 and out and os.path.isfile(out):
                return out
        except Exception:
            pass

        return None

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

        passed_pairs = self.ssd_archive.get_passed_pairs(scope, assignment_id)
        for image_id, row in passed_pairs.items():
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

        env = os.environ.copy()
        env["QT_OPENGL"] = "software"
        if "DISPLAY" not in env:
            env["DISPLAY"] = ":1"
        venv_bin = str(Path.home() / "xanylabeling-venv-new" / "bin")
        env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"

        if exe:
            editor_args = ["--filename", str(filename_target), *output_args, "--qt-platform", "xcb"]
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
        else:
            output_option = f"--output '{output_dir}' " if output_args else ""
            cmd = [
                "bash", "-lc",
                f"source ~/xanylabeling-venv-new/bin/activate 2>/dev/null; "
                f"cd '{output_dir}' && "
                f"QT_OPENGL=software xanylabeling --filename '{filename_target}' {output_option}--qt-platform xcb"
            ]
            logger.info(f"Launching XAnyLabeling via login shell: {' '.join(cmd)}")
            proc = subprocess.Popen(cmd, cwd=str(output_dir), env=env)

        pid_file = self.state_dir / "app.pid"
        try:
            pid_file.write_text(str(proc.pid))
        except Exception:
            pass
        return proc

    def sync_annotations(
        self,
        assignment_id: int,
        ownership_generation: int,
        declare_remaining_as_background: bool = False,
        background_reason: str = "Intentional background/negative image without target objects",
        *,
        checked_only: bool = False,
        rework: bool = False,
    ) -> Dict[str, Any]:
        """
        Scan local directory for completed annotation JSON files, validate syntax,
        create local backups, submit to central server, and optionally declare
        remaining unannotated batch images as background/negative images.
        """
        scope = self.activity_scope
        workspace = self.workspace_for(assignment_id, scope, rework=rework)
        manifest = self.client.get_assignment_manifest(assignment_id)
        self._register_manifest(manifest, scope)
        manifest_items = manifest.get("items", [])
        with self.activity_service.workspace_lock:
            self.adopt_legacy_workspace(assignment_id, manifest_items, self.workspace_for(assignment_id, scope))
            self._separate_returned_files(scope, assignment_id, manifest_items)
        selected_items = [item for item in manifest_items if _is_rework_item(item) == rework]
        mapped = list(mapped_images(workspace, selected_items))
        ssd_passed = self.ssd_archive.get_passed_pairs(scope, assignment_id) if scope else {}

        submitted = 0
        errors = 0
        failure_reasons = []
        submitted_file_ids = set()
        annotation_file_ids = set()
        batch_items = []
        versions = {}
        checked_rows = []
        already_accepted = {}
        for item, _, local_json in mapped:
            file_id = item["file_id"]
            if checked_only and file_id in ssd_passed:
                ssd_json = Path(ssd_passed[file_id]["json_path"])
                if ssd_json.is_file():
                    local_json = ssd_json
            if not local_json.is_file():
                continue
            annotation_file_ids.add(file_id)
            try:
                with self.activity_service.workspace_lock:
                    content_bytes = local_json.read_bytes()
                    annotation_data = json.loads(content_bytes)
                    checksum = hashlib.sha256(content_bytes).hexdigest()
                    if manifest_workflow(item) in ACCEPTED:
                        with closing(self.activity.connection()) as conn:
                            archived = conn.execute("""
                                SELECT 1 FROM activity_submitted_copies
                                WHERE scope=? AND assignment_id=? AND image_id=? AND checksum=?
                            """, (scope, assignment_id, file_id, checksum)).fetchone()
                        if archived:
                            already_accepted[file_id] = checksum
                        continue
                    if checked_only:
                        if not isinstance(annotation_data, dict) or annotation_data.get("checked") is not True:
                            continue
                        checked_rows.append((file_id, annotation_data, self.review.check_date(local_json)))
                    version, rework_round = self.activity.archive_submission(
                        scope, assignment_id, file_id, local_json.name, content_bytes,
                    )
                    backup_name = f"{checksum}.json"
                    backup_dst = self.backups_dir / (scope or "legacy") / str(assignment_id) / str(file_id) / backup_name
                    backup_dst.parent.mkdir(parents=True, exist_ok=True)
                    if not backup_dst.exists():
                        backup_dst.write_bytes(content_bytes)
            except (OSError, ValueError) as exc:
                logger.error(f"Failed to read/parse {local_json}: {exc}")
                if not checked_only:
                    errors += 1
                continue
            versions[file_id] = version, checksum
            idemp_key = f"sub_{assignment_id}_{file_id}_{checksum[:16]}"
            if rework_round:
                idemp_key += f"_rework_{rework_round}"
            batch_items.append({
                "file_id": file_id,
                "idempotency_key": idemp_key,
                "content_hash": checksum,
                "annotation_json": annotation_data,
            })

        def mark_submitted(file_id):
            self.cache.mark_submitted(assignment_id, file_id)
            self.activity.submitted(scope, assignment_id, file_id, *versions.get(file_id, (0, None)))
            if scope and file_id in ssd_passed:
                rev_hash = ssd_passed[file_id]["revision_hash"]
                self.ssd_archive.mark_submitted(scope, assignment_id, file_id, rev_hash)
            submitted_file_ids.add(file_id)

        # Clean submitted images/JSONs from RAM workspace after server acknowledgment
        def _cleanup_ram_submitted():
            for item, local_img, local_json in mapped:
                if item["file_id"] in submitted_file_ids:
                    for p in (local_img, local_json):
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass

        if checked_only:
            self.review.record(scope, assignment_id, checked_rows)
        _prepare_submission_task_types(batch_items, manifest.get("task_type"))

        chunk_size = 200 if checked_only else max(1, len(batch_items))
        for offset in range(0, len(batch_items), chunk_size):
            chunk = batch_items[offset:offset + chunk_size]
            try:
                resp = self.client.submit_annotations_bulk(
                    assignment_id=assignment_id,
                    ownership_generation=ownership_generation,
                    items=chunk,
                )
                accepted_count = resp["submitted_count"]
                validation_errors = resp.get("validation_errors", [])
                failures = {failure["file_id"] for failure in validation_errors}
                chunk_ids = {item["file_id"] for item in chunk}
                if failures - chunk_ids or accepted_count != len(chunk_ids - failures):
                    raise RuntimeError("The server returned an incomplete submission receipt. Refresh the task before retrying.")
                errors += len(failures)
                failure_reasons.extend(str(failure["error"]) for failure in validation_errors if failure.get("error"))
                for itm in chunk:
                    if itm["file_id"] not in failures:
                        mark_submitted(itm["file_id"])
                submitted += accepted_count
                logger.info("Submitted %s annotations in one request.", accepted_count)
            except Exception as exc:
                if checked_only:
                    errors += sum(item["file_id"] not in submitted_file_ids for item in batch_items[offset:])
                    logger.warning("Checked image handoff paused: %s", exc)
                    failure_reasons.append(str(exc))
                    break
                logger.warning(f"Bulk submission fell back to individual submit: {exc}")
                for itm in chunk:
                    try:
                        result = self.client.submit_annotation(
                            assignment_id=assignment_id,
                            file_id=itm["file_id"],
                            ownership_generation=ownership_generation,
                            idempotency_key=itm["idempotency_key"],
                            content_hash=itm["content_hash"],
                            annotation_json=itm["annotation_json"],
                        )
                        if result.get("validation_state") not in (None, "VALID"):
                            raise ValueError(result.get("error") or "Server validation failed")
                        mark_submitted(itm["file_id"])
                        submitted += 1
                    except Exception as sub_exc:
                        logger.error(f"Fallback submit failed for file {itm['file_id']}: {sub_exc}")
                        errors += 1

        _cleanup_ram_submitted()

        if checked_only:
            accepted_hashes = {file_id: versions[file_id][1] for file_id in submitted_file_ids}
            accepted_hashes.update(already_accepted)
            for file_id in already_accepted:
                self.cache.mark_submitted(assignment_id, file_id)
            self.review.acknowledge(scope, assignment_id, accepted_hashes)
            self.review.remove_submitted(scope, assignment_id, mapped, accepted_hashes)
            report = self.review.inspect_workspace(scope, assignment_id, rework=rework)
            return {
                **report, "submitted_now": submitted, "errors": errors,
                **({"failure_reasons": list(dict.fromkeys(failure_reasons))[:3]} if failure_reasons else {}),
                "batch_completed": errors == 0 and bool(manifest_items) and all(
                    item["file_id"] in submitted_file_ids or manifest_workflow(item) in ACCEPTED
                    for item in manifest_items
                ),
            }

        # Optionally declare remaining local batch images as background
        background_count = 0
        if declare_remaining_as_background:
            unannotated_file_ids = [
                item["file_id"] for item, _, _ in mapped
                if item["file_id"] not in annotation_file_ids | submitted_file_ids
                and manifest_workflow(item) not in ACCEPTED
            ]

            if unannotated_file_ids:
                try:
                    logger.info(f"Declaring {len(unannotated_file_ids)} unannotated images as background...")
                    self.client.declare_bulk_background(
                        assignment_id=assignment_id,
                        file_ids=unannotated_file_ids,
                        reason=background_reason,
                    )
                    for file_id in unannotated_file_ids:
                        mark_submitted(file_id)
                    background_count = len(unannotated_file_ids)
                except Exception as exc:
                    logger.error(f"Failed to declare background images: {exc}")
                    errors += 1

        accepted_hashes = {fid: versions.get(fid, (0, None))[1] for fid in submitted_file_ids}
        accepted_hashes.update(already_accepted)
        self.review.remove_submitted(scope, assignment_id, mapped, accepted_hashes)
        logger.info(f"Sync complete: {submitted} submitted, {background_count} background declared, {errors} errors.")
        return {
            "submitted": submitted,
            "background": background_count,
            "errors": errors,
            "assignment_submitted": bool(manifest_items) and all(
                item["file_id"] in submitted_file_ids or manifest_workflow(item) in ACCEPTED
                for item in manifest_items
            ),
            "batch_completed": declare_remaining_as_background or (submitted > 0 and errors == 0 and len(annotation_file_ids) >= len(manifest_items)),
        }

    def status(self) -> Dict[str, Any]:
        """Check status of agent, active assignment, and local workspace."""
        active = None
        summary = {}
        if self.client.token:
            try:
                active = self.get_active_assignment()
                if active:
                    summary = self.cache.get_assignment_status_summary(active["id"])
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
        count = 0
        scope = self.activity_scope
        assignment_id = assignment_id if assignment_id is not None else self.display_assignment_id
        workspace = self.workspace_for(assignment_id, scope, rework=rework)
        with self.activity_service.workspace_lock:
            if workspace.exists():
                for item in workspace.iterdir():
                    if item.is_file() or item.is_symlink():
                        item.unlink()
                    elif item.is_dir():
                        shutil.rmtree(item)
                    count += 1
            if assignment_id is not None:
                self.activity.workspace_cleaned(scope, assignment_id, rework=rework)
        # Clear database records of downloaded items if requested
        if clear_cache and not rework:
            self.cache.clear_local_cache(assignment_id=assignment_id)
            logger.info(f"Cleaned {count} items from local workspace ({workspace}) and reset local cache database.")
        else:
            logger.info(f"Cleaned {count} items from local workspace ({workspace}).")
        return count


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

