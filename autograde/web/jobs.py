"""Background jobs for the dashboard: an exam re-read or a course sync.

Both read sheets through the `claude` CLI and take minutes, so they run in a
daemon thread. At most one job runs at a time in the process (across all exams
and courses); state lives in memory only and is lost on restart (the ChangeLog
keeps the record).

A job is identified by a key: the exam id for an exam re-read, or
"course:<course id>" for a course job (sync, date detection). `info` adds
descriptive fields to the job state (kind, exam_id or course, label).
"""

from __future__ import annotations

import itertools
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable

log = logging.getLogger(__name__)


class JobBusy(Exception):
    """Another job is still running."""

    def __init__(self, job: dict[str, Any]):
        super().__init__(f"{job_label(job)} is still running")
        self.job = job


def job_label(job: dict[str, Any]) -> str:
    """Plain words for a job, e.g. "a re-read of exam X" or "a sync of course Y"."""
    if job.get("label"):
        return str(job["label"])
    if job.get("exam_id"):
        return f"a re-read of exam {job['exam_id']}"
    return f"job {job.get('key', '?')}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}  # key -> latest job
        self._running: str | None = None  # key of the running job
        self._ids = itertools.count(1)

    def running(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._jobs[self._running]) if self._running else None

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(key)
            return dict(job) if job else None

    def is_running(self, key: str) -> bool:
        with self._lock:
            return self._running == key

    def start(self, key: str, work: Callable[[Callable[[str, int, int], None]], dict],
              *, pdf: str = "", info: dict[str, Any] | None = None,
              on_start: Callable[[dict[str, Any]], None] | None = None,
              on_end: Callable[[dict[str, Any]], None] | None = None,
              describe_error: Callable[[BaseException], str] = str) -> dict[str, Any]:
        """Claim the single job slot and run `work(progress)` in a thread.

        Raises JobBusy if a job is already running. `on_start` runs after the
        slot is claimed and before the thread starts (if it raises, the slot is
        released and nothing runs). `on_end` gets the final job state before it
        is published, e.g. to write a ChangeLog row.
        """
        with self._lock:
            if self._running is not None:
                raise JobBusy(dict(self._jobs[self._running]))
            previous = self._jobs.get(key)
            job = {"id": next(self._ids), "key": key, "kind": "reread", **(info or {}),
                   "state": "running", "phase": "ingest" if (info or {}).get("kind", "reread") == "reread" else "starting",
                   "done": 0, "total": 0, "started": _now(), "finished": None, "stats": None,
                   "error": None, "pdf": pdf}
            self._jobs[key] = job
            self._running = key
        if on_start is not None:
            try:
                on_start(dict(job))
            except BaseException:
                with self._lock:
                    self._running = None
                    if previous is not None:
                        self._jobs[key] = previous
                    else:
                        self._jobs.pop(key, None)
                raise

        def progress(phase: str, done: int, total: int) -> None:
            with self._lock:
                job.update(phase=str(phase), done=int(done), total=int(total))

        def target() -> None:
            try:
                stats = work(progress)
                update = {"state": "done", "stats": stats if isinstance(stats, dict) else {}}
            except BaseException as e:  # noqa: BLE001 - any failure ends the job as failed
                log.exception("job %s failed", key)
                update = {"state": "failed", "error": describe_error(e) or type(e).__name__}
            with self._lock:
                final = {**job, **update, "finished": _now()}
            # record the end before publishing it, so "done" means the log row exists
            if on_end is not None:
                try:
                    on_end(dict(final))
                except Exception:  # noqa: BLE001
                    log.exception("recording the end of job %s failed", key)
            with self._lock:
                job.update(final)
                self._running = None

        threading.Thread(target=target, name=f"job-{key}", daemon=True).start()
        return dict(job)
