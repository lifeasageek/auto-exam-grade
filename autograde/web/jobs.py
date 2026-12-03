"""Background re-read jobs for the dashboard.

A re-read runs OCR through the `claude` CLI and takes minutes, so it runs in a
daemon thread. At most one job runs at a time in the process (across all
exams); state lives in memory only and is lost on restart (the ChangeLog keeps
the start/end record).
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
        super().__init__(f"a re-read of exam {job['exam_id']!r} is still running")
        self.job = job


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}  # exam_id -> latest job
        self._running: str | None = None  # exam_id of the running job
        self._ids = itertools.count(1)

    def running(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._jobs[self._running]) if self._running else None

    def get(self, exam_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(exam_id)
            return dict(job) if job else None

    def is_running(self, exam_id: str) -> bool:
        with self._lock:
            return self._running == exam_id

    def start(self, exam_id: str, work: Callable[[Callable[[str, int, int], None]], dict],
              *, pdf: str = "", on_start: Callable[[dict[str, Any]], None] | None = None,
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
            previous = self._jobs.get(exam_id)
            job = {"id": next(self._ids), "exam_id": exam_id, "state": "running", "phase": "ingest",
                   "done": 0, "total": 0, "started": _now(), "finished": None, "stats": None,
                   "error": None, "pdf": pdf}
            self._jobs[exam_id] = job
            self._running = exam_id
        if on_start is not None:
            try:
                on_start(dict(job))
            except BaseException:
                with self._lock:
                    self._running = None
                    if previous is not None:
                        self._jobs[exam_id] = previous
                    else:
                        self._jobs.pop(exam_id, None)
                raise

        def progress(phase: str, done: int, total: int) -> None:
            with self._lock:
                job.update(phase=str(phase), done=int(done), total=int(total))

        def target() -> None:
            try:
                stats = work(progress)
                update = {"state": "done", "stats": stats if isinstance(stats, dict) else {}}
            except BaseException as e:  # noqa: BLE001 - any failure ends the job as failed
                log.exception("re-read of %s failed", exam_id)
                update = {"state": "failed", "error": describe_error(e) or type(e).__name__}
            with self._lock:
                final = {**job, **update, "finished": _now()}
            # record the end before publishing it, so "done" means the log row exists
            if on_end is not None:
                try:
                    on_end(dict(final))
                except Exception:  # noqa: BLE001
                    log.exception("recording the end of re-read job %s failed", exam_id)
            with self._lock:
                job.update(final)
                self._running = None

        threading.Thread(target=target, name=f"reread-{exam_id}", daemon=True).start()
        return dict(job)
