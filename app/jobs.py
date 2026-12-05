"""Background job queue: a single worker thread runs jobs one after another.

One worker is deliberate: downloads hammering YouTube in parallel get
throttled, and SQLite plus the music folder are simpler with one writer.
"""

import json
import logging
import queue
import threading
import time
import traceback
from collections import deque

from . import db

log = logging.getLogger("spotify2repo")

LOG_FORMAT = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")


class JobCancelled(Exception):
    pass


class Reporter:
    """Progress sink used by the pipeline; the job worker and the CLI implement it."""

    def set_total(self, total: int):
        pass

    def advance(self, note: str = ""):
        pass

    def note(self, text: str):
        pass

    def check_cancel(self):
        pass


class JobContext(Reporter):
    def __init__(self, job_id: int, kind: str, title: str):
        self.id = job_id
        self.kind = kind
        self.title = title
        self.total = 0
        self.done = 0
        self.current_note = ""
        self.lines: deque[str] = deque(maxlen=3000)
        self.cancel_event = threading.Event()
        self.started_at = db.now_iso()

    def set_total(self, total: int):
        self.total, self.done = total, 0

    def advance(self, note: str = ""):
        self.done += 1
        if note:
            self.current_note = note

    def note(self, text: str):
        self.current_note = text

    def check_cancel(self):
        if self.cancel_event.is_set():
            raise JobCancelled()

    def snapshot(self, log_tail: int = 200) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "status": "running",
                "progress": self.done, "total": self.total, "note": self.current_note,
                "started_at": self.started_at, "log": list(self.lines)[-log_tail:]}


_thread_state = threading.local()


class _JobLogHandler(logging.Handler):
    def emit(self, record):
        ctx = getattr(_thread_state, "ctx", None)
        if ctx is not None:
            ctx.lines.append(self.format(record))


class JobManager:
    def __init__(self):
        self._queue: queue.Queue[int] = queue.Queue()
        self._handlers: dict = {}
        self._current: JobContext | None = None
        self._lock = threading.Lock()
        self._listeners: list = []
        handler = _JobLogHandler()
        handler.setFormatter(LOG_FORMAT)
        log.addHandler(handler)

    def register(self, kind: str, fn):
        """``fn(ctx, params) -> dict | None``; the returned dict is stored as the job summary."""
        self._handlers[kind] = fn

    def on_finished(self, fn):
        """``fn(kind, status)`` is called after every job."""
        self._listeners.append(fn)

    def start(self):
        with db.session() as conn:
            conn.execute("UPDATE jobs SET status = 'interrupted', finished_at = ? "
                         "WHERE status IN ('queued', 'running')", (db.now_iso(),))
        threading.Thread(target=self._run, name="job-worker", daemon=True).start()

    def submit(self, kind: str, title: str, params: dict | None = None, dedupe: bool = True) -> int:
        params_json = json.dumps(params or {}, sort_keys=True)
        with self._lock, db.session() as conn:
            if dedupe:
                row = conn.execute("SELECT id FROM jobs WHERE kind = ? AND params = ? AND status IN ('queued', 'running')",
                                   (kind, params_json)).fetchone()
                if row:
                    return row["id"]
            cur = conn.execute("INSERT INTO jobs (kind, title, params, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
                               (kind, title, params_json, db.now_iso()))
            job_id = cur.lastrowid
        self._queue.put(job_id)
        return job_id

    def cancel(self, job_id: int):
        with self._lock:
            if self._current and self._current.id == job_id:
                self._current.cancel_event.set()
                return
        with db.session() as conn:
            conn.execute("UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE id = ? AND status = 'queued'",
                         (db.now_iso(), job_id))

    def current(self) -> JobContext | None:
        return self._current

    def job_state(self, job_id: int, log_tail: int = 200) -> dict | None:
        ctx = self._current
        if ctx and ctx.id == job_id:
            return ctx.snapshot(log_tail)
        with db.session() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return None
        lines = (row["log"] or "").splitlines()
        return {"id": row["id"], "kind": row["kind"], "title": row["title"], "status": row["status"],
                "progress": row["progress"], "total": row["total"], "note": "",
                "started_at": row["started_at"], "finished_at": row["finished_at"],
                "summary": json.loads(row["summary"]) if row["summary"] else None,
                "log": lines[-log_tail:] if log_tail else lines}

    def _run(self):
        while True:
            job_id = self._queue.get()
            with db.session() as conn:
                row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if not row or row["status"] != "queued":
                    continue
                conn.execute("UPDATE jobs SET status = 'running', started_at = ? WHERE id = ?", (db.now_iso(), job_id))
            ctx = JobContext(job_id, row["kind"], row["title"])
            with self._lock:
                self._current = ctx
            _thread_state.ctx = ctx
            status, summary = "done", None
            started = time.monotonic()
            try:
                handler = self._handlers.get(row["kind"])
                if handler is None:
                    raise RuntimeError(f"No handler for job kind {row['kind']!r}")
                summary = handler(ctx, json.loads(row["params"] or "{}"))
            except JobCancelled:
                status = "cancelled"
                log.info("Job cancelled.")
            except Exception as e:
                status, summary = "failed", {"error": str(e)}
                log.error(f"Job failed: {e}")
                log.debug(traceback.format_exc())
            finally:
                log.info(f"Finished after {time.monotonic() - started:.0f}s with status '{status}'.")
                _thread_state.ctx = None
                with self._lock:
                    self._current = None
                with db.session() as conn:
                    conn.execute("UPDATE jobs SET status = ?, progress = ?, total = ?, summary = ?, log = ?, "
                                 "finished_at = ? WHERE id = ?",
                                 (status, ctx.done, ctx.total, json.dumps(summary) if summary else None,
                                  "\n".join(ctx.lines), db.now_iso(), job_id))
                for listener in self._listeners:
                    try:
                        listener(row["kind"], status)
                    except Exception as e:
                        log.warning(f"Job listener failed: {e}")


manager = JobManager()
