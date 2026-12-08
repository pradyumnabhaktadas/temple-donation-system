"""Tests for the zero-cost in-app scheduler (scheduler.py) and /internal/weekly-backup/run."""
import datetime
import os
from unittest.mock import patch

import scheduler
from extensions import db
from models import AdminActivityLog, BirthdayAlertRecipient, DailyReportRecipient, Donor


def test_nothing_runs_before_0330_ist(app):
    early = datetime.datetime(2026, 9, 20, 2, 45)  # Sunday 02:45 IST
    outcomes = scheduler.run_due_tasks(app, now=early, state={}, now_mono=1000.0)
    assert outcomes == {}


def test_birthday_alerts_at_0330_and_daily_report_at_0400_are_idempotent(app):
    db.session.add(Donor(full_name="Birthday Devotee", phone="9111111111", dob=datetime.date(1995, 9, 21)))
    db.session.add(BirthdayAlertRecipient(contact_type="email", value="bday@example.com", is_active=True))
    db.session.add(DailyReportRecipient(contact_type="email", value="report@example.com", is_active=True))
    db.session.commit()

    state = {}
    with patch("email_utils.send_birthday_alert_email", return_value=(True, None)) as bday_mail, \
         patch("email_utils.send_daily_report_email", return_value=(True, None)) as rpt_mail, \
         patch("daily_report_utils.run_reconciliation_safely", return_value={"created": [], "orphan_payments": [], "ignored_payments": [], "report_only": True, "error": None}):

        # 03:30 IST Monday -> only birthday alerts run
        out1 = scheduler.run_due_tasks(app, now=datetime.datetime(2026, 9, 21, 3, 30), state=state, now_mono=100.0)
        assert "birthday_alerts" in out1 and "daily_report" not in out1 and "weekly_backup" not in out1
        assert bday_mail.call_count == 1

        # 04:00 IST Monday -> daily report runs, birthday alerts skipped from memory state
        out2 = scheduler.run_due_tasks(app, now=datetime.datetime(2026, 9, 21, 4, 0), state=state, now_mono=1900.0)
        assert "birthday_alerts" not in out2
        assert "daily_report" in out2 and "weekly_backup" not in out2
        assert rpt_mail.call_count == 1

        # Simulated worker restart at 08:00 IST (empty state) -> DB AdminActivityLog prevents duplicates!
        out3 = scheduler.run_due_tasks(app, now=datetime.datetime(2026, 9, 21, 8, 0), state={}, now_mono=5000.0)
        assert out3["birthday_alerts"].get("skipped") == "already_sent"
        assert out3["daily_report"].get("skipped") == "already_sent"
        assert bday_mail.call_count == 1
        assert rpt_mail.call_count == 1


def test_weekly_backup_runs_once_on_sunday_and_survives_restart(app):
    # Monday 08:00 IST -> backup must NOT run
    mon_out = scheduler.run_due_tasks(app, now=datetime.datetime(2026, 9, 21, 8, 0), state={}, now_mono=100.0)
    assert "weekly_backup" not in mon_out

    # Sunday 07:30 IST -> backup runs, writes ZIP to BACKUP_DIR, logs weekly_backup_done
    sun_out = scheduler.run_due_tasks(app, now=datetime.datetime(2026, 9, 20, 7, 30), state={}, now_mono=200.0)
    assert "weekly_backup" in sun_out
    backup_res = sun_out["weekly_backup"]
    assert os.path.isfile(backup_res["saved_path"])
    assert AdminActivityLog.query.filter_by(action="weekly_backup_done", target_id=backup_res["week_key"]).count() == 1

    # Simulated worker restart later Sunday -> skipped via DB marker
    sun_out2 = scheduler.run_due_tasks(app, now=datetime.datetime(2026, 9, 20, 10, 0), state={}, now_mono=300.0)
    assert sun_out2["weekly_backup"].get("skipped") == "already_done"


def test_failed_delivery_retries_after_cooldown_and_caps_attempts(app):
    db.session.add(DailyReportRecipient(contact_type="email", value="report@example.com", is_active=True))
    db.session.commit()

    state = {}
    with patch("email_utils.send_daily_report_email", return_value=(False, "SMTP timeout")) as rpt_mail, \
         patch("daily_report_utils.run_reconciliation_safely", return_value={"created": [], "orphan_payments": [], "ignored_payments": [], "report_only": True, "error": None}):
        ts = datetime.datetime(2026, 9, 21, 4, 5)
        # Attempt 1
        scheduler.run_due_tasks(app, now=ts, state=state, now_mono=1000.0)
        assert rpt_mail.call_count == 1
        # Within 15-min cooldown -> skipped
        scheduler.run_due_tasks(app, now=ts, state=state, now_mono=1200.0)
        assert rpt_mail.call_count == 1
        # After cooldown -> Attempt 2
        scheduler.run_due_tasks(app, now=ts, state=state, now_mono=2000.0)
        assert rpt_mail.call_count == 2
        # After cooldown -> Attempt 3
        scheduler.run_due_tasks(app, now=ts, state=state, now_mono=3000.0)
        assert rpt_mail.call_count == 3
        # Capped at MAX_DAILY_ATTEMPTS=3
        scheduler.run_due_tasks(app, now=ts, state=state, now_mono=5000.0)
        assert rpt_mail.call_count == 3


def test_internal_weekly_backup_endpoint_auth_and_idempotency(app, client):
    # Unconfigured token -> 503
    assert client.post("/internal/weekly-backup/run").status_code == 503

    app.config["INTERNAL_TASK_TOKEN"] = "secret-test-token"
    assert client.post("/internal/weekly-backup/run", headers={"X-Internal-Token": "wrong"}).status_code == 401

    resp1 = client.post("/internal/weekly-backup/run", headers={"X-Internal-Token": "secret-test-token"})
    assert resp1.status_code == 200
    body1 = resp1.get_json()
    assert body1["filename"].endswith(".zip") and body1["size_bytes"] > 0

    resp2 = client.post("/internal/weekly-backup/run", headers={"X-Internal-Token": "secret-test-token"})
    assert resp2.status_code == 200
    assert resp2.get_json().get("skipped") == "already_done"


def test_render_yaml_has_zero_paid_cron_services():
    yaml_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "render.yaml")
    content = open(yaml_path, encoding="utf-8").read()
    assert "type: cron" not in content
    assert "ENABLE_IN_APP_SCHEDULER" in content
