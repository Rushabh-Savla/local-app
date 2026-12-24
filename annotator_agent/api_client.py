import hashlib
import json
import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Any, List, Optional, Union
import httpx

logger = logging.getLogger(__name__)


SIGN_IN_REQUIRED = "The server rejected your session (HTTP 401). Log out and sign in again."


class SessionAuthenticationError(RuntimeError):
    def __init__(self):
        super().__init__(SIGN_IN_REQUIRED)


class AnnotationServerClient:
    """HTTP client communicating with Central Annotation Platform REST API."""

    def __init__(self, base_url: str = "http://localhost:8000", token: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._client = httpx.Client(timeout=30.0)
        self._session_lock = threading.Lock()
        self._rejected_session: tuple[str, Optional[str]] | None = None

    @property
    def headers(self) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    @property
    def requires_login(self) -> bool:
        with self._session_lock:
            return self._rejected_session == (self.base_url.rstrip("/"), self.token)

    def _request_for_session(self, method, path, *, base_url, token, **kwargs):
        session = base_url, token
        with self._session_lock:
            if session == self._rejected_session:
                raise SessionAuthenticationError()
        headers = {"Content-Type": "application/json", **kwargs.pop("headers", {})}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        resp = self._client.request(method, f"{base_url}{path}", headers=headers, **kwargs)
        if resp.status_code == 401:
            with self._session_lock:
                if token and session == (self.base_url.rstrip("/"), self.token):
                    self._rejected_session = session
            raise SessionAuthenticationError()
        return resp

    def login(self, username: str, password: str) -> str:
        """Authenticate with username and password, returns access token."""
        url = f"{self.base_url}/api/v1/auth/login"
        resp = self._client.post(url, json={"username": username, "password": password})
        if resp.status_code != 200:
            raise RuntimeError(f"Login failed: {resp.text}")
        data = resp.json()
        token = data["access_token"]
        with self._session_lock:
            self.token = token
            self._rejected_session = None
        return token

    def authenticate(self, username, password, *, base_url):
        """Return credentials without changing another concurrent session."""
        response = self._client.post(f"{base_url}/api/v1/auth/login", json={"username": username, "password": password})
        response.raise_for_status()
        token = response.json()["access_token"]
        with self._session_lock:
            if self._rejected_session == (base_url, token):
                self._rejected_session = None
        return token

    def get_my_assignments(self, *, session=None) -> List[Dict[str, Any]]:
        """Fetch assignments assigned to currently authenticated user."""
        resp = self._request_for_session(
            "GET", "/api/v1/assignments", **(session or {"base_url": self.base_url.rstrip("/"), "token": self.token}),
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to fetch assignments: {resp.text}")
        return resp.json()

    def sync_annotation_activity(
        self, events: List[Dict[str, Any]], *, base_url: str, token: str, device_token=None,
    ) -> Dict[str, Any]:
        resp = self._request_for_session(
            "POST", "/api/v1/annotation-activity/sync", base_url=base_url.rstrip("/"), token=token,
            json={"events": events},
            headers={"X-Device-Token": device_token} if device_token else {},
            timeout=8.0,
        )
        resp.raise_for_status()
        return resp.json()

    def get_datasets(self, *, session=None) -> List[Dict[str, Any]]:
        """Fetch registered datasets to show friendly project titles and names."""
        try:
            resp = self._request_for_session("GET", "/api/v1/datasets",
                **(session or {"base_url": self.base_url.rstrip("/"), "token": self.token}))
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
        return []

    def get_nas_status(self) -> Dict[str, Any]:
        """Fetch real-time NAS connectivity status from central server."""
        url = f"{self.base_url}/api/v1/nas/status"
        try:
            resp = self._client.get(url, headers=self.headers, timeout=6.0)
            if resp.status_code == 200:
                return resp.json()
            return {"connected": False, "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            return {"connected": False, "error": str(exc)}

    def get_me(self, *, session=None):
        return self._json_request("GET", "/api/v1/auth/me", session=session)

    def _json_request(self, method, path, *, session=None, **kwargs):
        response = self._request_for_session(method, path,
            **(session or {"base_url": self.base_url.rstrip("/"), "token": self.token}), **kwargs)
        response.raise_for_status()
        return response.json()

    def get_assignment(self, assignment_id, *, session=None):
        return self._json_request("GET", f"/api/v1/assignments/{assignment_id}", session=session)

    def get_assignment_manifest(self, assignment_id: int, *, include_completed=False, queue=None, session=None):
        params = {}
        if include_completed:
            params["include_completed"] = "true"
        if queue:
            params["queue"] = queue
        response = self._request_for_session("GET", f"/api/v1/assignments/{assignment_id}/manifest",
            **(session or {"base_url": self.base_url.rstrip("/"), "token": self.token}), params=params)
        if response.status_code != 200:
            raise RuntimeError(f"Failed to fetch manifest: {response.text}")
        return response.json()

    def submit_revisions(self, assignment_id, generation, items, *, session):
        return self._json_request("POST", "/api/v1/submissions/revisions/bulk", session=session,
            json={"assignment_id": assignment_id, "ownership_generation": generation, "items": items}, timeout=120.0)

    def reconcile_revisions(self, operation_ids, *, session):
        return self._json_request("POST", "/api/v1/submissions/revisions/reconcile", session=session,
            json={"operation_ids": operation_ids}, timeout=30.0)

    def enroll_device(self, identifier, *, session):
        return self._json_request("POST", "/api/v1/users/devices/enroll", session=session,
            json={"device_identifier": identifier, "name": "Local annotation workstation"})

    def download_image(self, assignment_id: int, file_id: int) -> bytes:
        """Download raw image bytes for an assigned image with checksum verification."""
        url = f"{self.base_url}/api/v1/assignments/{assignment_id}/images/{file_id}"
        resp = self._client.get(url, headers=self.headers)
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to download image {file_id}: {resp.text}")

        expected_hash = resp.headers.get("X-File-Hash")
        content = resp.content
        if expected_hash:
            actual_hash = hashlib.sha256(content).hexdigest()
            if actual_hash != expected_hash:
                raise ValueError(f"Hash mismatch for image {file_id}: expected {expected_hash}, got {actual_hash}")

        return content

    def download_assignment_bundle(
        self,
        assignment_id: int,
        dest_path: Path,
        limit: Optional[int] = None,
        progress_callback: Optional[Any] = None,
        include_annotations: bool = False,
        queue: Optional[str] = None,
        file_ids=None,
        session=None,
    ) -> Path:
        """Download assignment image batch as a single ZIP archive in 1 HTTP stream."""
        identity = session or {"base_url": self.base_url.rstrip("/"), "token": self.token}
        url = f"{identity['base_url']}/api/v1/assignments/{assignment_id}/bundle"
        params = {}
        if limit is not None and limit > 0:
            params["limit"] = limit
        if queue is not None:
            params["queue"] = queue
        if include_annotations:
            params["include_annotations"] = "true"
        if file_ids is not None:
            params["file_ids"] = list(file_ids)
        headers = {"Authorization": f"Bearer {identity['token']}"}
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self._client.stream("GET", url, params=params, headers=headers, timeout=300.0) as resp:
            if resp.status_code != 200:
                detail = resp.read().decode("utf-8", errors="ignore").strip()
                raise RuntimeError(f"Failed to download assignment bundle: HTTP {resp.status_code}" + (f" ({detail})" if detail else ""))
            total_bytes = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            with open(dest_path, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=1024 * 512):
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_callback and total_bytes > 0:
                        try:
                            progress_callback(downloaded, total_bytes)
                        except Exception:
                            pass
        return dest_path

    def submit_annotation(
        self,
        assignment_id: int,
        file_id: int,
        ownership_generation: int,
        idempotency_key: str,
        content_hash: str,
        annotation_json: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Submit completed annotation JSON to server."""
        url = f"{self.base_url}/api/v1/submissions"
        payload = {
            "assignment_id": assignment_id,
            "file_id": file_id,
            "ownership_generation": ownership_generation,
            "idempotency_key": idempotency_key,
            "content_hash": content_hash,
            "annotation_json": annotation_json,
        }
        resp = self._client.post(url, headers=self.headers, json=payload)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Submission failed for file {file_id}: {resp.text}")
        return resp.json()

    def submit_annotations_bulk(
        self,
        assignment_id: int,
        ownership_generation: int,
        items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Submit multiple completed annotations to server in 1 single atomic HTTP payload."""
        url = f"{self.base_url}/api/v1/submissions/bulk"
        payload = {
            "assignment_id": assignment_id,
            "ownership_generation": ownership_generation,
            "items": items,
        }
        resp = self._client.post(url, headers=self.headers, json=payload, timeout=120.0)
        if resp.status_code not in (200, 201):
            try:
                detail = resp.json().get("detail") or resp.reason_phrase
            except (ValueError, AttributeError):
                detail = resp.reason_phrase
            raise RuntimeError(f"Bulk submission failed (HTTP {resp.status_code}): {str(detail)[:250]}")
        return resp.json()

    def declare_bulk_background(
        self,
        assignment_id: int,
        file_ids: List[int],
        reason: str = "Intentional negative/background image without annotations",
    ) -> Dict[str, Any]:
        """Declare multiple assigned images as intentional background images in one atomic request."""
        url = f"{self.base_url}/api/v1/submissions/background/bulk"
        payload = {
            "assignment_id": assignment_id,
            "file_ids": file_ids,
            "reason": reason,
        }
        resp = self._client.post(url, headers=self.headers, json=payload)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Bulk background declaration failed: {resp.text}")
        return resp.json()

    def declare_background(
        self,
        assignment_id: int,
        file_id: int,
        reason: str = "Intentional negative/background image without annotations",
    ) -> Dict[str, Any]:
        """Declare that an assigned image is an intentional unannotated/background image."""
        url = f"{self.base_url}/api/v1/submissions/background"
        payload = {
            "assignment_id": assignment_id,
            "file_id": file_id,
            "reason": reason,
        }
        resp = self._client.post(url, headers=self.headers, json=payload)
        if resp.status_code != 200:
            raise RuntimeError(f"Background declaration failed: {resp.text}")
        return resp.json()

    def send_heartbeat(
        self,
        device_identifier: str,
        active_assignment_id: Optional[int] = None,
        progress: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send heartbeat to maintain assignment lease."""
        url = f"{self.base_url}/api/v1/heartbeat"
        payload = {
            "device_identifier": device_identifier,
            "active_assignment_id": active_assignment_id,
            "active_batch_progress": progress,
        }
        resp = self._client.post(url, headers=self.headers, json=payload)
        if resp.status_code != 200:
            raise RuntimeError(f"Heartbeat failed: {resp.text}")
        return resp.json()

    def submit_completion(self, assignment_id: int) -> Dict[str, Any]:
        """Notify central server that annotator has submitted assignment for completion approval."""
        url = f"{self.base_url}/api/v1/assignments/{assignment_id}/submit-completion"
        resp = self._client.post(url, headers=self.headers)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Submit completion failed: {resp.text}")
        return resp.json()


