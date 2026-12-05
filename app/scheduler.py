"""Interval scheduler: enqueues a sync of all subscriptions every N minutes."""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import settings
from .jobs import manager

log = logging.getLogger("spotify2repo")

_POLL_S = 30
_FIRST_RUN_DELAY = timedelta(minutes=2)


def _parse(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def next_run() -> datetime | None:
    interval = settings.get("sync_interval_minutes")
    if not interval:
        return None
    last = _parse(settings.get_internal("_last_auto_sync"))
    if last is None:
        started = _parse(settings.get_internal("_scheduler_started")) or datetime.now(timezone.utc)
        return started + _FIRST_RUN_DELAY
    return last + timedelta(minutes=interval)


def _loop():
    while True:
        try:
            due = next_run()
            if due and datetime.now(timezone.utc) >= due:
                settings.set_internal("_last_auto_sync", datetime.now(timezone.utc).isoformat(timespec="seconds"))
                manager.submit("sync_all", "Automatic sync")
                log.info("Scheduled sync enqueued.")
        except Exception as e:
            log.error(f"Scheduler error: {e}")
        time.sleep(_POLL_S)


def start():
    settings.set_internal("_scheduler_started", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    threading.Thread(target=_loop, name="scheduler", daemon=True).start()
