"""Lightweight in-process scheduler for the always-on web service.

Replaces the three paid Render Cron Job services (temple-birthday-alerts,
temple-daily-report, temple-weekly-backup) at $0/month extra cost by running
their jobs sequentially in one low-overhead daemon thread inside the single
already-running Starter web worker (WEB_CONCURRENCY=1).

All three tasks are idempotent via AdminActivityLog, so worker restarts or
deploys can never double-send an email/WhatsApp or run duplicate backups:
  - Daily birthday alerts:     03:30 IST  (AdminActivityLog: birthday_alert_sent)
  - Daily collection report:   04:00 IST  (AdminActivityLog: daily_report_sent)
  - Weekly full CSV backup:    Sun 07:30 IST (AdminActivityLog: weekly_backup_done)
    Running inside the web service also saves the ZIP onto the persistent
    instance/backups/ disk in addition to emailing it.
"""
import datetime
import threading
import time

from extensions import db
from models import AdminActivityLog
from utils import now_ist


BIRTHDAY_ALERT_TIME = (3, 30)   # 03:30 IST daily
DAILY_REPORT_TIME = (4, 0)      # 04:00 IST daily
WEEKLY_BACKUP_WEEKDAY = 6       # Sunday (Monday=0 .. Sunday=6)
WEEKLY_BACKUP_TIME = (7, 30)    # 07:30 IST (02:00 UTC)

DEFAULT_POLL_INTERVAL_SECONDS = 60.0
BOOT_DELAY_SECONDS = 15.0
RETRY_COOLDOWN_SECONDS = 15 * 60.0
MAX_DAILY_ATTEMPTS = 3

_start_lock = threading.Lock()
_started_thread = None
_stop_event = threading.Event()


def _iso_week_key(d):
    iso = d.isocalendar()
    return int(f"{iso[0]}{iso[1]:02d}")


def _can_attempt(state, task_name, period_key, now_mono):
    entry = state.get(task_name)
    if not entry or entry["period"] != period_key:
        return True
    if entry["done"]:
        return False
    if entry["attempts"] >= MAX_DAILY_ATTEMPTS:
        return False
    return (now_mono - entry["last_mono"]) >= RETRY_COOLDOWN_SECONDS


def _record_outcome(state, task_name, period_key, done, now_mono):
    entry = state.get(task_name)
    if not entry or entry["period"] != period_key:
        attempts = 1
    else:
        attempts = entry["attempts"] + 1
    state[task_name] = {
        "period": period_key,
        "done": bool(done),
        "attempts": attempts,
        "last_mono": now_mono,
    }


def run_weekly_backup_if_due(app, today=None, force=False):
    """Run the weekly backup once per ISO week (idempotent via AdminActivityLog)."""
    today = today or now_ist().date()
    week_key = _iso_week_key(today)

    if not force:
        already_done = AdminActivityLog.query.filter_by(
            action="weekly_backup_done", target_type="weekly_backup", target_id=week_key,
        ).first()
        if already_done:
            return {"skipped": "already_done", "week_key": week_key}

    from backup_utils import run_backup

    result = run_backup(app, send_email=True)
    details = (
        f"file={result['filename']} bytes={result['size_bytes']} "
        f"email_sent={result['email_sent']}"
        + (f" to={result['emailed_to']}" if result.get("emailed_to") else "")
        + (f" note={result['email_skipped_reason']}" if result.get("email_skipped_reason") else "")
    )[:500]
    db.session.add(AdminActivityLog(
        admin_username="system",
        action="weekly_backup_done",
        target_type="weekly_backup",
        target_id=week_key,
        details=details,
    ))
    db.session.commit()
    result["week_key"] = week_key
    return result


def run_due_tasks(app, now=None, state=None, now_mono=None):
    """Check the IST clock and run whichever scheduled tasks are due.

    Pure enough to call directly in tests by supplying ``now`` and ``state``.
    Returns a dict mapping each executed task name to its result (or error).
    """
    now = now or now_ist()
    now_mono = time.monotonic() if now_mono is None else now_mono
    if state is None:
        state = {}

    today = now.date()
    hhmm = (now.hour, now.minute)
    outcomes = {}

    # 1. Daily birthday alerts (03:30 IST)
    if hhmm >= BIRTHDAY_ALERT_TIME and _can_attempt(state, "birthday_alerts", today, now_mono):
        try:
            with app.app_context():
                from birthday_alert_utils import send_birthday_alert
                res = send_birthday_alert(app, alert_date=today)
                done = bool(
                    res.get("skipped") in ("already_sent", "no_birthdays")
                    or res.get("delivered")
                    or (not res.get("email_recipients") and not res.get("whatsapp_recipients"))
                )
                _record_outcome(state, "birthday_alerts", today, done, now_mono)
                outcomes["birthday_alerts"] = res
        except Exception as exc:
            app.logger.exception("In-app scheduler: birthday alerts failed")
            _record_outcome(state, "birthday_alerts", today, False, now_mono)
            outcomes["birthday_alerts"] = {"error": str(exc)}
        finally:
            with app.app_context():
                db.session.remove()

    # 2. Daily collection report (04:00 IST -- also runs report-only Zoho reconciliation)
    if hhmm >= DAILY_REPORT_TIME and _can_attempt(state, "daily_report", today, now_mono):
        yesterday = today - datetime.timedelta(days=1)
        prev = state.get("daily_report")
        is_retry = bool(prev and prev["period"] == today and not prev["done"])
        try:
            with app.app_context():
                from daily_report_utils import send_report
                res = send_report(app, report_date=yesterday, force=is_retry)
                done = bool(
                    res.get("skipped") == "already_sent"
                    or res.get("email_sent")
                    or (res.get("whatsapp_sent_count") or 0) > 0
                    or (not res.get("email_recipients") and not res.get("whatsapp_recipients"))
                )
                _record_outcome(state, "daily_report", today, done, now_mono)
                outcomes["daily_report"] = res
        except Exception as exc:
            app.logger.exception("In-app scheduler: daily report failed")
            _record_outcome(state, "daily_report", today, False, now_mono)
            outcomes["daily_report"] = {"error": str(exc)}
        finally:
            with app.app_context():
                db.session.remove()

    # 3. Weekly full data backup (Sunday 07:30 IST = Sunday 02:00 UTC)
    week_key = _iso_week_key(today)
    if (
        now.weekday() == WEEKLY_BACKUP_WEEKDAY
        and hhmm >= WEEKLY_BACKUP_TIME
        and _can_attempt(state, "weekly_backup", week_key, now_mono)
    ):
        try:
            with app.app_context():
                res = run_weekly_backup_if_due(app, today=today)
                _record_outcome(state, "weekly_backup", week_key, True, now_mono)
                outcomes["weekly_backup"] = res
        except Exception as exc:
            app.logger.exception("In-app scheduler: weekly backup failed")
            _record_outcome(state, "weekly_backup", week_key, False, now_mono)
            outcomes["weekly_backup"] = {"error": str(exc)}
        finally:
            with app.app_context():
                db.session.remove()

    return outcomes


def start_scheduler(app, poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS, boot_delay_seconds=BOOT_DELAY_SECONDS):
    """Start the process-wide background scheduler daemon thread once."""
    global _started_thread
    with _start_lock:
        if _started_thread is not None and _started_thread.is_alive():
            return _started_thread
        _stop_event.clear()
        state = {}

        def _loop():
            if boot_delay_seconds > 0 and _stop_event.wait(boot_delay_seconds):
                return
            while not _stop_event.is_set():
                try:
                    run_due_tasks(app, state=state)
                except Exception:
                    app.logger.exception("In-app scheduler loop error")
                _stop_event.wait(poll_interval_seconds)

        thread = threading.Thread(target=_loop, name="in-app-scheduler", daemon=True)
        thread.start()
        _started_thread = thread
        app.logger.info(
            "In-app scheduler started (birthday alerts 03:30 IST, daily report 04:00 IST, weekly backup Sun 07:30 IST)"
        )
        return thread
