"""Background hourly frontier accuracy scheduler daemon."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from .db import utc_now_iso

if TYPE_CHECKING:
    from .config import ConfigStore
    from .services import AccuracyService


class AccuracyScheduler:
    """Daemon thread executing periodic Red/Yellow/Green accuracy sweeps on changed Parts."""

    def __init__(
        self,
        config: "ConfigStore",
        accuracy_service: "AccuracyService",
        *,
        autostart: bool = True,
    ) -> None:
        self._config = config
        self._accuracy = accuracy_service
        self._wake_event = threading.Event()
        self._state_lock = threading.Lock()
        self._stopped = False
        self._active_sweeps = 0
        self._last_run_at: str | None = None
        self._next_run_at: str | None = None
        self._last_run_summary: dict[str, Any] | None = None
        self._thread: threading.Thread | None = None

        if autostart:
            self.start()

    def _refresh_next_run_preview(self) -> None:
        enabled, interval = self._config.get_scheduler_config()
        with self._state_lock:
            if self._stopped or not enabled:
                self._next_run_at = None
            else:
                wait_seconds = max(0.2, float(interval))
                next_dt = datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
                self._next_run_at = next_dt.isoformat(timespec="milliseconds")

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped = False
            self._wake_event.clear()
            thread = threading.Thread(
                target=self._loop,
                name="gloss-accuracy-scheduler",
                daemon=True,
            )
            self._thread = thread
        self._refresh_next_run_preview()
        thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._state_lock:
            self._stopped = True
            thread = self._thread
        self._wake_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._state_lock:
            self._next_run_at = None

    def notify_settings_changed(self) -> None:
        """Wake the background thread immediately when interval or enabled flag changes."""
        self._refresh_next_run_preview()
        self._wake_event.set()

    def get_status(self) -> dict[str, Any]:
        enabled, interval = self._config.get_scheduler_config()
        frontier_configured = self._config.is_slot_configured("frontier")
        with self._state_lock:
            return {
                "enabled": enabled,
                "interval_seconds": interval,
                "running": self._active_sweeps > 0,
                "last_run_at": self._last_run_at,
                "next_run_at": self._next_run_at if enabled and not self._stopped else None,
                "last_run_summary": self._last_run_summary,
                "frontier_configured": frontier_configured,
            }

    def run_now(self, *, force: bool = False) -> dict[str, Any]:
        """Execute an immediate sweep across all papers and update scheduler status."""
        return self._execute_sweep(force=force, trigger_source="manual_scheduler")

    def _execute_sweep(self, *, force: bool, trigger_source: str) -> dict[str, Any]:
        with self._state_lock:
            self._active_sweeps += 1
        try:
            if not self._config.is_slot_configured("frontier") and trigger_source == "scheduler":
                summary: dict[str, Any] = {
                    "skipped": True,
                    "reason": "frontier_not_configured",
                    "evaluated_count": 0,
                    "completed_at": utc_now_iso(),
                }
            else:
                summary = self._accuracy.sweep_all_papers(
                    force=force,
                    trigger_source=trigger_source,
                )
            with self._state_lock:
                self._last_run_at = summary.get("completed_at") or utc_now_iso()
                self._last_run_summary = summary
            return summary
        finally:
            with self._state_lock:
                self._active_sweeps = max(0, self._active_sweeps - 1)

    def _loop(self) -> None:
        while True:
            with self._state_lock:
                if self._stopped:
                    return

            enabled, interval = self._config.get_scheduler_config()
            wait_seconds = max(0.2, float(interval)) if enabled else 3600.0

            if enabled:
                next_dt = datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
                with self._state_lock:
                    self._next_run_at = next_dt.isoformat(timespec="milliseconds")
            else:
                with self._state_lock:
                    self._next_run_at = None

            woken = self._wake_event.wait(timeout=wait_seconds)
            self._wake_event.clear()

            with self._state_lock:
                if self._stopped:
                    return

            if woken:
                # Recompute next_run_at immediately against updated interval / enabled setting.
                continue

            enabled_now, _ = self._config.get_scheduler_config()
            if enabled_now:
                try:
                    self._execute_sweep(force=False, trigger_source="scheduler")
                except Exception as exc:
                    with self._state_lock:
                        self._last_run_at = utc_now_iso()
                        self._last_run_summary = {
                            "error": self._config.redact_all_secrets(str(exc)),
                            "evaluated_count": 0,
                            "completed_at": self._last_run_at,
                        }
                # Small yield to avoid tight loops on 1s test intervals.
                time.sleep(0.01)
