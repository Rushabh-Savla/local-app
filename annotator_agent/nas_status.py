"""Centralized NAS health status client and shared polling service."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, List, Optional

logger = logging.getLogger(__name__)

VALID_STATES = {"CONNECTED", "DEGRADED", "DISCONNECTED", "UNKNOWN"}


@dataclass(frozen=True)
class NasStatusSnapshot:
    state: str = "UNKNOWN"
    message: str = "Checking NAS status..."
    last_checked: Optional[str] = None
    stale: bool = False
    error: str = ""

    @property
    def is_connected(self) -> bool:
        return self.state == "CONNECTED"


def _format_checked_time(raw_ts: Any) -> str:
    if isinstance(raw_ts, str) and raw_ts.strip():
        return raw_ts.strip()
    if isinstance(raw_ts, (int, float)) and raw_ts > 0:
        return datetime.fromtimestamp(raw_ts).strftime("%H:%M:%S")
    return datetime.now().strftime("%H:%M:%S")


class CentralNasStatusService:
    """Single shared client/poller for GET {base_url}/api/v1/nas/status."""

    def __init__(
        self,
        client_provider: Callable[[], Any],
        poll_interval: float = 30.0,
        request_timeout: float = 6.0,
        max_backoff: float = 120.0,
    ) -> None:
        self._client_provider = client_provider
        self.poll_interval = float(poll_interval)
        self.request_timeout = float(request_timeout)
        self.max_backoff = float(max_backoff)

        self._lock = threading.Lock()
        self._in_flight = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._latest = NasStatusSnapshot()
        self._last_valid: Optional[NasStatusSnapshot] = None
        self._consecutive_failures = 0
        self._subscribers: List[Callable[[NasStatusSnapshot], None]] = []

    def subscribe(self, callback: Callable[[NasStatusSnapshot], None]) -> None:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)
            snap = self._latest
        try:
            callback(snap)
        except Exception:
            pass

    def unsubscribe(self, callback: Callable[[NasStatusSnapshot], None]) -> None:
        with self._lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def get_latest(self) -> NasStatusSnapshot:
        with self._lock:
            return self._latest

    def _notify(self, snap: NasStatusSnapshot) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(snap)
            except Exception:
                logger.debug("NAS status subscriber callback failed", exc_info=True)

    def _parse_response(self, data: Any) -> NasStatusSnapshot:
        if not isinstance(data, dict):
            return NasStatusSnapshot(
                state="UNKNOWN",
                message="Invalid status payload",
                last_checked=datetime.now().strftime("%H:%M:%S"),
                stale=False,
            )

        raw_state = str(data.get("status") or data.get("state") or "").strip().upper()
        if raw_state not in VALID_STATES:
            if data.get("degraded"):
                raw_state = "DEGRADED"
            elif "connected" in data:
                raw_state = "CONNECTED" if bool(data.get("connected")) else "DISCONNECTED"
            else:
                raw_state = "UNKNOWN"

        error_msg = str(data.get("error") or data.get("detail") or "").strip()
        checked_at = _format_checked_time(
            data.get("last_checked") or data.get("checked_at") or data.get("updated_at")
        )
        stale = bool(data.get("stale", False))

        if raw_state == "CONNECTED":
            msg = "NAS Connected"
        elif raw_state == "DEGRADED":
            msg = error_msg or "NAS Access Warning"
        elif raw_state == "DISCONNECTED":
            msg = error_msg or "NAS Disconnected"
        else:
            msg = error_msg or "NAS Status Unavailable"

        return NasStatusSnapshot(
            state=raw_state,
            message=msg,
            last_checked=checked_at,
            stale=stale,
            error=error_msg,
        )

    def fetch_once(self) -> NasStatusSnapshot:
        """Fetch latest NAS status from backend, avoiding overlapping HTTP requests."""
        with self._lock:
            if self._in_flight:
                return self._latest
            self._in_flight = True

        try:
            client = self._client_provider()
            if not client or not getattr(client, "token", None):
                snap = NasStatusSnapshot(
                    state="UNKNOWN",
                    message="Not authenticated",
                    last_checked=None,
                    stale=False,
                )
                with self._lock:
                    self._latest = snap
                self._notify(snap)
                return snap

            url = f"{client.base_url}/api/v1/nas/status"
            resp = client._client.get(url, headers=client.headers, timeout=self.request_timeout)

            if resp.status_code == 200:
                snap = self._parse_response(resp.json())
                with self._lock:
                    self._consecutive_failures = 0
                    self._latest = snap
                    if snap.state != "UNKNOWN":
                        self._last_valid = snap
                self._notify(snap)
                return snap

            if resp.status_code in (401, 403):
                err = f"Authentication error (HTTP {resp.status_code})"
            else:
                err = f"Backend unavailable (HTTP {resp.status_code})"

            return self._handle_backend_unavailable(err)
        except Exception as exc:
            return self._handle_backend_unavailable(f"API Unavailable: {exc}")
        finally:
            with self._lock:
                self._in_flight = False

    def _handle_backend_unavailable(self, err: str) -> NasStatusSnapshot:
        with self._lock:
            self._consecutive_failures += 1
            cached = self._last_valid
            if cached is not None:
                snap = NasStatusSnapshot(
                    state="UNKNOWN",
                    message=f"API Unavailable (last: {cached.state})",
                    last_checked=cached.last_checked,
                    stale=True,
                    error=err,
                )
            else:
                snap = NasStatusSnapshot(
                    state="UNKNOWN",
                    message="API Unavailable",
                    last_checked=None,
                    stale=False,
                    error=err,
                )
            self._latest = snap
        self._notify(snap)
        return snap

    def _next_delay(self) -> float:
        with self._lock:
            failures = self._consecutive_failures
        if failures <= 0:
            return self.poll_interval
        return min(self.poll_interval * (2 ** min(failures, 4)), self.max_backoff)

    def start_polling(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="NasStatusPoller")
            self._thread.start()

    def trigger_refresh(self) -> None:
        """Wake the poller for an immediate non-overlapping refresh."""
        self._wake_event.set()
        if self._thread is None or not self._thread.is_alive():
            threading.Thread(target=self.fetch_once, daemon=True).start()

    def stop_polling(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        t = self._thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)
        self._thread = None

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self.fetch_once()
            delay = self._next_delay()
            # Wait for either stop_event or wake_event
            deadline = time.monotonic() + delay
            while not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._wake_event.wait(timeout=min(remaining, 0.5)):
                    self._wake_event.clear()
                    break
