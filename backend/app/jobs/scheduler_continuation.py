"""Rearm the existing job only after both scheduler events for the same firing."""
from datetime import datetime, timedelta, timezone
from threading import Lock

from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_SUBMITTED
from apscheduler.schedulers.base import STATE_RUNNING


def continue_completed_slices(scheduler, job_id):
    submitted = completed = None
    delay = 0
    writer_busy = False
    last_busy_retry_minute = None
    lock = Lock()

    def on_event(event):
        nonlocal submitted, completed, delay, writer_busy, last_busy_retry_minute
        if event.job_id != job_id:
            return
        with lock:
            if event.code == EVENT_JOB_SUBMITTED:
                submitted = event.scheduled_run_times[-1]
            elif isinstance(event.retval, dict) and event.retval.get("continue_accepted_work"):
                completed = event.scheduled_run_time
                delay = event.retval.get("continue_after_seconds", 0)
                writer_busy = event.retval.get("status") == "writer_busy"
            else:
                return
            if completed != submitted:
                return
            completed = submitted = None
            now = datetime.now(timezone.utc)
            when = now + timedelta(seconds=delay)
            if writer_busy:
                # Keep the regular minute firing when the writer remains busy.
                minute = now.replace(second=0, microsecond=0)
                if minute == last_busy_retry_minute or when >= minute + timedelta(minutes=1):
                    return
                last_busy_retry_minute = minute
        if scheduler.state == STATE_RUNNING:
            scheduler.modify_job(job_id, next_run_time=when)

    scheduler.add_listener(on_event, EVENT_JOB_EXECUTED | EVENT_JOB_SUBMITTED)
