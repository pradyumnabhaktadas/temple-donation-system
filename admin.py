import csv
import io
import os
import re
import secrets
import datetime
import threading
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from collections import defaultdict
from functools import wraps

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash,
    current_app, Response, abort, jsonify,
)
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy import and_, func, extract, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer, joinedload, load_only
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db, limiter
from models import (
    Camp, Course,
    Donor, Campaign, Donation, AdminUser, ReceiptCounter, BaceProperty, Festival, SevaType,
    LiveToGivePurpose, Preacher, AssociatedWith, PreachingCenter, PreachingCenterPurpose, AdminActivityLog, DailyReportRecipient, BirthdayAlertRecipient,
    BaceStudent, BaceRentCharge, BaceRentPayment, BaceRentAdjustment, BaceRentMonthClose, BACE_PAYMENT_MODES,
    REPORT_FREQUENCIES,
    DONOR_TYPES, DONOR_TYPE_LABELS, DONATION_FREQUENCIES, DONATION_FREQUENCY_LABELS,
)
from utils import csv_safe_row, get_financial_year, is_valid_pan, is_valid_phone, normalize_phone, now_ist, to_ist, ist_day_bounds_utc, bace_student_payment_token
from pdf_utils import generate_receipt_pdf, generate_center_share_card
from preaching_center_stats import (
    EMPTY_STATS, center_stats, dashboard_rows, monthly_totals, target_progress, top_donors,
)
from public import (
    find_or_create_donor, _org_cfg, high_value_pan_address_error, _finalize_success,
    _send_receipt_notifications_background, _send_cancellation_notifications_background,
    _preaching_center_campaign,
)
from backup_utils import build_backup_zip, run_backup, restore_backup_zip
import bace_tracker
import bace_matching

bp = Blueprint("admin", __name__, url_prefix="/admin")

ADMIN_ROLES = ["bace_viewer", "preaching_center_viewer", "staff", "manager", "admin"]
ADMIN_ROLE_LABELS = {
    "bace_viewer": "BACE Viewer -- read-only access to the BACE rent tracker only",
    "preaching_center_viewer": "Center Viewer -- read-only access to one preaching center report",
    "staff": "Staff -- day-to-day work (log donations, view donors/reports)",
    "manager": "Manager -- staff permissions, same restrictions as staff for now",
    "admin": "Admin -- full access, including managing campaigns and other accounts",
}

# A BACE Viewer is intentionally much narrower than staff.  This is an
# allow-list rather than relying on hiding navigation links: a viewer who
# types any other admin URL is sent back to the tracker and cannot expose
# donor/donation data or make a change through a direct request.
BACE_VIEWER_ENDPOINTS = frozenset({
    "admin.bace_tracker_grid", "admin.change_password", "admin.logout",
})
CENTER_VIEWER_ENDPOINTS = frozenset({
    "admin.preaching_center_detail", "admin.export_preaching_center", "admin.preaching_center_qr",
    "admin.preaching_center_share_card",
    "admin.change_password", "admin.logout",
})


@bp.before_request
def restrict_bace_viewer_access():
    if (
        current_user.is_authenticated
        and current_user.role == "bace_viewer"
        and request.endpoint not in BACE_VIEWER_ENDPOINTS
    ):
        flash("This account has read-only access to the BACE rent tracker.")
        return redirect(url_for("admin.bace_tracker_grid"))
    if current_user.is_authenticated and current_user.role == "preaching_center_viewer":
        if request.endpoint not in CENTER_VIEWER_ENDPOINTS:
            if current_user.preaching_center_id:
                flash("This account has read-only access to its assigned preaching center.")
                return redirect(url_for("admin.preaching_center_detail", center_id=current_user.preaching_center_id))
            abort(403)


def _generate_temp_password():
    """A random 12-character password for a newly created or reset admin
    account -- shown once in the results banner (there's no email on file
    for AdminUser to send it to), with must_change_password forced on so
    it can never be the account's permanent password."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"  # no 0/O/1/I/l
    return "".join(secrets.choice(alphabet) for _ in range(12))


def _safe_bace_contributions_return_url(value):
    """Return a validated Contribution Logs URL, or None.

    The payment form can be opened from a Contribution Logs row to correct
    its month before recording it. Keep that useful return path without
    accepting arbitrary redirect destinations from a form field.
    """
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    if parsed.path != url_for("admin.bace_contributions"):
        return None
    return value


def _safe_bace_tracker_return_url(value):
    """Return a validated Tracker URL, or None, for monthly adjustments."""
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    if parsed.path != url_for("admin.bace_tracker_grid"):
        return None
    return value


def _bace_month_is_closed(for_month):
    """Return whether a verified BACE month is locked for corrections."""
    return BaceRentMonthClose.query.filter_by(for_month=for_month).first() is not None


def _reject_closed_bace_month(for_month, return_endpoint="admin.bace_payments"):
    if _bace_month_is_closed(for_month):
        flash(
            f"{for_month.strftime('%B %Y')} has been closed after verification. "
            "An administrator must reopen it before changing its payments."
        )
        return redirect(url_for(return_endpoint))
    return None


def _unlink_bace_rent_payments_for_donation(donation, action_phrase):
    """Remove BaceRentPayment rows linked to ``donation`` unless locked.

    Cancelling a BACE Contribution donation or reassigning it to a different
    campaign must not leave ghost rent payments marking a student Paid in
    the tracker.  If any linked rent row sits in a closed accounting month,
    refuse the action so closed statements cannot be silently altered.
    """
    linked = BaceRentPayment.query.filter_by(source_donation_id=donation.id).all()
    if not linked:
        return 0, None
    for payment in linked:
        if _bace_month_is_closed(payment.for_month):
            return 0, (
                f"Cannot {action_phrase} because its linked BACE rent payment in "
                f"{payment.for_month:%B %Y} is in a closed month. "
                "Reopen that month on the BACE Dashboard first."
            )
    for payment in linked:
        student_name = payment.student.full_name if payment.student else "(unknown)"
        log_activity(
            "bace_payment_delete", "bace_rent_payment", payment.id,
            f"Auto-removed Rs. {payment.amount_paid:,.2f} from '{student_name}' for "
            f"{payment.for_month:%b %Y} after donation {donation.receipt_number or ('#' + str(donation.id))} "
            f"was changed ({action_phrase})",
        )
        db.session.delete(payment)
    return len(linked), None


def log_activity(action, target_type=None, target_id=None, details=None):
    """Records one row in the admin activity log (see AdminActivityLog in
    models.py) -- call this alongside the db.session change it's
    describing, before the commit, so the log entry lands in the same
    transaction as the change itself. Deliberately swallows its own
    errors: a logging failure should never break the actual admin action
    it's describing (e.g. a donor edit must still succeed even if, for
    some reason, writing the log row fails)."""
    try:
        db.session.add(AdminActivityLog(
            admin_username=current_user.username if current_user.is_authenticated else "system",
            action=action, target_type=target_type, target_id=target_id, details=details,
        ))
    except Exception:
        current_app.logger.exception("Failed to write admin activity log entry for action=%s", action)


def admin_role_required(view):
    """Restricts a route to the 'admin' role. 'staff' and 'manager' accounts
    can still do day-to-day work (log donations, view donors/reports) but
    can't create/edit campaigns, merge donor records, or manage other
    admin accounts -- those affect the whole organisation's data."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(
                url_for("admin.bace_tracker_grid")
                if current_user.role == "bace_viewer" else url_for("admin.dashboard")
            )
        return view(*args, **kwargs)
    return wrapped


@bp.before_request
def enforce_password_change():
    # Don't let a first-login admin wander off to other admin pages until
    # they've set a real password.
    if (
        current_user.is_authenticated
        and getattr(current_user, "must_change_password", False)
        and request.endpoint not in ("admin.change_password", "admin.logout")
    ):
        flash("Please set a new password before continuing.")
        return redirect(url_for("admin.change_password"))



# QA report REG-048: a nonexistent username used to short-circuit before
# ever reaching check_password_hash's deliberately expensive comparison
# (a real hash is intentionally slow, to resist brute-forcing) -- the
# report's own timing samples caught a consistent ~2x gap between a
# nonexistent username (~417ms) and a real one with a wrong password
# (~812ms), enough to enumerate valid usernames by timing alone even
# though the response body/message was already identical either way.
# Hashed once at import time (not per-request) so it costs the same as a
# real check_password_hash call without recomputing a fresh hash on every
# login attempt; the actual value is never used for anything except
# consuming comparable time, so it doesn't need to be a secret.
_DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(32), method="pbkdf2:sha256")


@bp.route("/login", methods=["GET", "POST"])
# QA report REG-049: 15 rapid failed attempts against a nonexistent
# username, then immediately a second nonexistent username, all went
# through with no backoff -- the per-username lockout below (register_
# failed_attempt) only ever triggers for a username that exists, so it
# does nothing against a spray across many guessed/nonexistent usernames.
# This adds the missing IP-level layer on top of it, the same pairing the
# donor OTP endpoint already uses (per-identifier lockout + per-IP
# throttle) -- see donor_portal.py's send_otp_route().
@limiter.limit("20 per hour")
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        user = AdminUser.query.filter_by(username=username).first()

        if user and user.is_locked():
            minutes_left = max(1, int((user.locked_until - datetime.datetime.utcnow()).total_seconds() // 60) + 1)
            flash(f"Too many failed attempts. Try again in about {minutes_left} minute(s).")
            return render_template("admin/login.html")

        # Always run a password-hash comparison, real user or not -- see
        # REG-048 above. check_password() below is check_password_hash()
        # under the hood (see AdminUser.check_password), the same
        # function, so both branches cost the same regardless of outcome.
        password_ok = user.check_password(password) if user else check_password_hash(_DUMMY_PASSWORD_HASH, password)

        if user and password_ok:
            user.register_successful_login()
            db.session.commit()
            login_user(user)
            if user.must_change_password:
                flash("Please set a new password before continuing.")
                return redirect(url_for("admin.change_password"))
            return redirect(
                url_for("admin.bace_tracker_grid")
                if current_user.role == "bace_viewer" else url_for("admin.dashboard")
            )

        if user:
            max_attempts = current_app.config["LOGIN_MAX_ATTEMPTS"]
            lockout_minutes = current_app.config["LOGIN_LOCKOUT_MINUTES"]
            user.register_failed_attempt(max_attempts, lockout_minutes)
            db.session.commit()
        flash("Invalid username or password")
    return render_template("admin/login.html")


@bp.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("admin.login"))


@bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not current_user.check_password(current_password):
            flash("Current password is incorrect.")
        elif len(new_password) < 8:
            flash("New password must be at least 8 characters.")
        elif new_password != confirm_password:
            flash("New password and confirmation don't match.")
        else:
            current_user.set_password(new_password)
            current_user.must_change_password = False
            db.session.commit()
            flash("Password updated.")
            return redirect(url_for("admin.dashboard"))

    return render_template("admin/change_password.html", force=current_user.must_change_password)


@bp.route("/settings/users")
@login_required
@admin_role_required
def manage_users():
    """Admin-only account management -- add staff/manager/admin logins,
    reset a forgotten password, unlock a rate-limited account, change a
    role, or remove a former staff member's access. Previously the only
    way to do any of this was direct database/shell access (e.g. re-running
    seed.py), which doesn't scale past one admin."""
    users = AdminUser.query.order_by(AdminUser.role.desc(), AdminUser.username).all()
    properties = BaceProperty.query.order_by(BaceProperty.name).all()
    preaching_centers = PreachingCenter.query.order_by(PreachingCenter.name).all()
    return render_template(
        "admin/manage_users.html", users=users,
        admin_roles=ADMIN_ROLES, admin_role_labels=ADMIN_ROLE_LABELS,
        properties=properties, preaching_centers=preaching_centers,
    )


@bp.route("/settings/users/add", methods=["POST"])
@login_required
@admin_role_required
def add_user():
    username = request.form.get("username", "").strip()
    role = request.form.get("role", "staff")

    if not username:
        flash("Username is required.")
        return redirect(url_for("admin.manage_users"))
    if role not in ADMIN_ROLES:
        role = "staff"
    bace_property_id = request.form.get("bace_property_id", type=int)
    preaching_center_id = request.form.get("preaching_center_id", type=int)
    if role == "bace_viewer":
        if not bace_property_id or not BaceProperty.query.get(bace_property_id):
            flash("Choose the BACE property this viewer may access.")
            return redirect(url_for("admin.manage_users"))
    else:
        bace_property_id = None
    if role == "preaching_center_viewer":
        if not preaching_center_id or not PreachingCenter.query.get(preaching_center_id):
            flash("Choose the preaching center this viewer may access.")
            return redirect(url_for("admin.manage_users"))
    else:
        preaching_center_id = None
    if AdminUser.query.filter_by(username=username).first():
        flash(f"Username '{username}' is already taken.")
        return redirect(url_for("admin.manage_users"))

    temp_password = _generate_temp_password()
    user = AdminUser(username=username, role=role, bace_property_id=bace_property_id,
                     preaching_center_id=preaching_center_id, must_change_password=True)
    user.set_password(temp_password)
    db.session.add(user)
    db.session.flush()
    log_activity("admin_user_add", target_type="admin_user", target_id=user.id, details=f"Created account '{username}' ({role})")
    db.session.commit()

    flash(
        f"Account '{username}' created ({role}). Temporary password: {temp_password} -- "
        "share this with them directly (it won't be shown again); they'll be required to "
        "set their own password on first login."
    )
    return redirect(url_for("admin.manage_users"))


@bp.route("/settings/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
@admin_role_required
def reset_user_password(user_id):
    user = AdminUser.query.get_or_404(user_id)
    temp_password = _generate_temp_password()
    user.set_password(temp_password)
    user.must_change_password = True
    user.failed_attempts = 0
    user.locked_until = None
    log_activity("admin_user_reset_password", target_type="admin_user", target_id=user.id, details=f"Reset password for '{user.username}'")
    db.session.commit()

    flash(
        f"Password reset for '{user.username}'. Temporary password: {temp_password} -- "
        "share this with them directly (it won't be shown again); they'll be required to "
        "set their own password on next login."
    )
    return redirect(url_for("admin.manage_users"))


@bp.route("/settings/users/<int:user_id>/unlock", methods=["POST"])
@login_required
@admin_role_required
def unlock_user(user_id):
    user = AdminUser.query.get_or_404(user_id)
    user.failed_attempts = 0
    user.locked_until = None
    log_activity("admin_user_unlock", target_type="admin_user", target_id=user.id, details=f"Unlocked '{user.username}'")
    db.session.commit()
    flash(f"'{user.username}' has been unlocked.")
    return redirect(url_for("admin.manage_users"))


@bp.route("/settings/users/<int:user_id>/role", methods=["POST"])
@login_required
@admin_role_required
def change_user_role(user_id):
    user = AdminUser.query.get_or_404(user_id)
    new_role = request.form.get("role", "")

    if new_role not in ADMIN_ROLES:
        flash("Invalid role.")
        return redirect(url_for("admin.manage_users"))

    if user.id == current_user.id and new_role != "admin":
        # An admin demoting themselves is how you accidentally lock
        # yourself out of Settings/user management with nobody left able
        # to undo it (if they're also the last admin) -- block outright
        # rather than trying to detect "are you the last one" here too.
        flash("You can't change your own role away from admin. Have another admin do this for you.")
        return redirect(url_for("admin.manage_users"))

    old_role = user.role
    user.role = new_role
    if new_role != "bace_viewer":
        user.bace_property_id = None
    if new_role != "preaching_center_viewer":
        user.preaching_center_id = None
    log_activity("admin_user_role_change", target_type="admin_user", target_id=user.id, details=f"'{user.username}' role changed: {old_role} -> {new_role}")
    db.session.commit()
    flash(f"'{user.username}' is now {new_role}.")
    return redirect(url_for("admin.manage_users"))


@bp.route("/settings/users/<int:user_id>/bace-property", methods=["POST"])
@login_required
@admin_role_required
def change_user_bace_property(user_id):
    user = AdminUser.query.get_or_404(user_id)
    if user.role != "bace_viewer":
        flash("Only BACE Viewer accounts can have a property scope.")
        return redirect(url_for("admin.manage_users"))
    property_id = request.form.get("bace_property_id", type=int)
    prop = BaceProperty.query.get(property_id) if property_id else None
    if not prop:
        flash("Choose a valid BACE property.")
        return redirect(url_for("admin.manage_users"))
    user.bace_property_id = prop.id
    log_activity("admin_user_bace_scope", "admin_user", user.id, f"Scoped '{user.username}' to {prop.name}")
    db.session.commit()
    flash(f"'{user.username}' can now view {prop.name} only.")
    return redirect(url_for("admin.manage_users"))


@bp.route("/settings/users/<int:user_id>/preaching-center", methods=["POST"])
@login_required
@admin_role_required
def change_user_preaching_center(user_id):
    user = AdminUser.query.get_or_404(user_id)
    if user.role != "preaching_center_viewer":
        flash("Only Center Viewer accounts can have a preaching-center scope.")
        return redirect(url_for("admin.manage_users"))
    center_id = request.form.get("preaching_center_id", type=int)
    center = PreachingCenter.query.get(center_id) if center_id else None
    if not center:
        flash("Choose a valid preaching center.")
        return redirect(url_for("admin.manage_users"))
    user.preaching_center_id = center.id
    log_activity("admin_user_center_scope", "admin_user", user.id, f"Scoped '{user.username}' to {center.name}")
    db.session.commit()
    flash(f"'{user.username}' can now view {center.name} only.")
    return redirect(url_for("admin.manage_users"))


@bp.route("/settings/users/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def delete_user(user_id):
    user = AdminUser.query.get_or_404(user_id)

    if user.id == current_user.id:
        flash("You can't delete your own account while logged in as it.")
        return redirect(url_for("admin.manage_users"))

    if user.role == "admin" and AdminUser.query.filter_by(role="admin").count() <= 1:
        flash("Can't delete the last remaining admin account -- promote another account to admin first.")
        return redirect(url_for("admin.manage_users"))

    # AdminUser isn't referenced by a foreign key anywhere (donation.
    # recorded_by is just a text snapshot like "manual entry (username)"),
    # so deleting the account doesn't touch any donation/donor history.
    username, deleted_id = user.username, user.id
    db.session.delete(user)
    log_activity("admin_user_delete", target_type="admin_user", target_id=deleted_id, details=f"Deleted account '{username}'")
    db.session.commit()
    flash(f"Account '{username}' has been removed.")
    return redirect(url_for("admin.manage_users"))


ACTIVITY_LOG_PER_PAGE = 50


@bp.route("/settings/activity-log")
@login_required
@admin_role_required
def activity_log():
    """Admin-only page listing every row written by log_activity() above --
    donor edits/merges, donation cancel/restore, campaign CRUD, and admin
    user management actions, newest first. Filterable by which admin did
    it and what kind of action, so "what did X do last week" or "who
    cancelled this donation" are both answerable without a database
    console."""
    query = AdminActivityLog.query

    admin_username = request.args.get("admin_username", "")
    if admin_username:
        query = query.filter_by(admin_username=admin_username)

    action = request.args.get("action", "")
    if action:
        query = query.filter_by(action=action)

    q = (request.args.get("q") or "").strip()
    if q:
        query = query.filter(
            AdminActivityLog.details.ilike(f"%{q}%")
            | AdminActivityLog.admin_username.ilike(f"%{q}%")
            | AdminActivityLog.action.ilike(f"%{q}%")
        )

    page = request.args.get("page", 1, type=int)
    pagination = query.order_by(AdminActivityLog.created_at.desc()).paginate(
        page=page, per_page=ACTIVITY_LOG_PER_PAGE, error_out=False
    )

    # Options for the filter dropdowns -- every admin username/action that's
    # actually appeared in the log so far, rather than a hardcoded list that
    # could drift out of sync with what's really been logged.
    known_usernames = [r[0] for r in db.session.query(AdminActivityLog.admin_username).distinct().order_by(AdminActivityLog.admin_username).all()]
    known_actions = [r[0] for r in db.session.query(AdminActivityLog.action).distinct().order_by(AdminActivityLog.action).all()]

    return render_template(
        "admin/activity_log.html", pagination=pagination, entries=pagination.items,
        admin_username=admin_username, action=action, q=q,
        known_usernames=known_usernames, known_actions=known_actions,
    )


@bp.route("/")
@bp.route("/dashboard")
@login_required
def dashboard():
    # now_ist(), not datetime.date.today() -- the server's own clock is UTC
    # (e.g. on Render), so "today" would read as the wrong calendar date for
    # the ~5.5 hours a day (roughly 12:00 AM-5:30 AM IST) where UTC hasn't
    # rolled over to the same day yet.
    today = now_ist().date()
    start_of_month = today.replace(day=1)
    fy = get_financial_year(today)
    fy_start_year = int(fy.split("-")[0])
    fy_start = datetime.date(fy_start_year, 4, 1)

    def total_since(d):
        dt, _ = ist_day_bounds_utc(d)
        return db.session.query(func.coalesce(func.sum(Donation.amount), 0)).filter(
            Donation.status == "success", Donation.donation_date >= dt
        ).scalar()

    today_start, today_end = ist_day_bounds_utc(today)
    today_total = db.session.query(func.coalesce(func.sum(Donation.amount), 0)).filter(
        Donation.status == "success",
        Donation.donation_date >= today_start,
        Donation.donation_date < today_end,
    ).scalar()
    month_total = total_since(start_of_month)
    year_total = total_since(fy_start)

    campaign_totals = (
        db.session.query(Campaign.name, func.coalesce(func.sum(Donation.amount), 0))
        .outerjoin(Donation, (Donation.campaign_id == Campaign.id) & (Donation.status == "success"))
        .group_by(Campaign.id)
        .order_by(func.coalesce(func.sum(Donation.amount), 0).desc())
        .all()
    )

    mode_totals = (
        db.session.query(Donation.payment_mode, func.coalesce(func.sum(Donation.amount), 0))
        .filter(Donation.status == "success")
        .group_by(Donation.payment_mode)
        .all()
    )

    # last 6 months trend
    def months_ago(base, i):
        """Calendar-correct 'i months before base', avoiding drift from
        fixed 30-day subtraction across months of different lengths."""
        total_months = base.year * 12 + (base.month - 1) - i
        y, m = divmod(total_months, 12)
        return datetime.date(y, m + 1, 1)

    months = [months_ago(start_of_month, i) for i in range(5, -1, -1)]
    trend_start, _ = ist_day_bounds_utc(months[0])
    trend_end, _ = ist_day_bounds_utc(months_ago(start_of_month, -1))
    trend_rows = db.session.query(Donation.amount, Donation.donation_date).filter(
        Donation.status == "success", Donation.donation_date >= trend_start,
        Donation.donation_date < trend_end,
    ).all()
    monthly_totals = {(m.year, m.month): 0.0 for m in months}
    for amount, donated_at in trend_rows:
        ist_date = to_ist(donated_at).date()
        key = (ist_date.year, ist_date.month)
        if key in monthly_totals:
            monthly_totals[key] += float(amount)
    monthly = [{"label": m.strftime("%b %Y"), "total": monthly_totals[(m.year, m.month)]} for m in months]

    donor_count = Donor.query.count()
    donation_count = Donation.query.filter_by(status="success").count()

    # Form 10BD reminder: the statutory deadline for the annual "statement
    # of donations" filing (covering the FY that just ended on 31 March) is
    # 31 May. Surface a reminder banner during that April-May filing window.
    form_10bd_reminder = None
    if today.month in (4, 5):
        deadline = datetime.date(today.year, 5, 31)
        filing_fy = f"{today.year - 1}-{str(today.year)[-2:]}"
        days_left = (deadline - today).days
        form_10bd_reminder = {"filing_fy": filing_fy, "days_left": days_left, "overdue": days_left < 0}

    # Birthday reminder banner -- today's only; the full calendar with
    # upcoming birthdays lives on its own page (Admin -> Donors -> Birthdays,
    # see the birthdays() route below). Reuses the same Feb-29/year-
    # wraparound-safe date math as Donor Insights and Analytics
    # (_next_occurrence, defined further down in this file).
    birthdays_today = []
    for donor in Donor.query.filter(Donor.dob.isnot(None)).all():
        days_until, _occurrence_date = _next_occurrence(donor.dob, today)
        if days_until == 0:
            birthdays_today.append({"donor": donor})

    # Failed/abandoned online donations -- a Donation row is created with
    # status="pending" the instant checkout starts (see
    # public.create_order), before the payment actually confirms, so a
    # donor who closes the Razorpay popup or whose payment fails leaves a
    # real row behind that's easy to miss (the Donations Log defaults to
    # status=success, see _apply_donations_filters above). Surface the
    # last 7 days of these here so staff can proactively follow up --
    # "still pending" often just means "abandoned the checkout partway",
    # worth a call/WhatsApp nudge; "failed" means the payment itself
    # didn't go through. Excludes anything from the last 30 minutes so a
    # donor who is mid-checkout right now doesn't show up as if something
    # were already wrong.
    stale_cutoff = datetime.datetime.utcnow() - datetime.timedelta(minutes=30)
    lookback = datetime.datetime.utcnow() - datetime.timedelta(days=7)
    failed_abandoned_donations = (
        Donation.query.filter(
            Donation.status.in_(["pending", "failed"]),
            Donation.donation_date >= lookback,
            Donation.donation_date <= stale_cutoff,
        )
        .order_by(Donation.donation_date.desc())
        .limit(15)
        .all()
    )
    failed_abandoned_count = (
        Donation.query.filter(
            Donation.status.in_(["pending", "failed"]),
            Donation.donation_date >= lookback,
            Donation.donation_date <= stale_cutoff,
        ).count()
    )

    # Disputed/charged-back donations -- populated only by the webhook's
    # payment.dispute.* events (see public._handle_payment_dispute). A
    # dispute against a donation we've already captured (and possibly
    # issued an 80G receipt for) needs a human to look at it, so surface
    # every one that isn't yet in a resolved state ("won"/"lost"/"closed")
    # -- those stay visible in the Donations Log / donor detail page but
    # don't need to keep occupying a Dashboard alert once Razorpay's own
    # process has concluded.
    disputed_donations = (
        Donation.query.filter(
            Donation.razorpay_dispute_id.isnot(None),
            ~Donation.razorpay_dispute_status.in_(["won", "lost", "closed"]),
        )
        .order_by(Donation.disputed_at.desc())
        .limit(15)
        .all()
    )

    return render_template(
        "admin/dashboard.html",
        center_rows=dashboard_rows(today, active_only=True),
        today_total=float(today_total),
        month_total=float(month_total),
        year_total=float(year_total),
        campaign_totals=[(n, float(t)) for n, t in campaign_totals],
        mode_totals=[(m, float(t)) for m, t in mode_totals],
        monthly=monthly,
        donor_count=donor_count,
        donation_count=donation_count,
        fy=fy,
        form_10bd_reminder=form_10bd_reminder,
        birthdays_today=birthdays_today,
        failed_abandoned_donations=failed_abandoned_donations,
        failed_abandoned_count=failed_abandoned_count,
        disputed_donations=disputed_donations,
        today=today,
    )


def _months_ago(base, i):
    """Calendar-correct 'i months before base', avoiding drift from fixed
    30-day subtraction across months of different lengths."""
    total_months = base.year * 12 + (base.month - 1) - i
    y, m = divmod(total_months, 12)
    return datetime.date(y, m + 1, 1)


def _apply_donor_population_filters(query, donor_type, preacher_id, frequency):
    """Shared donor_type/connected_preacher/donation_frequency filtering,
    used by both the Donors list and Analytics -- `query` must have Donor
    columns in scope (either Donor.query directly, or a query that's
    joined Donor in). "none" for preacher_id is a sentinel meaning "no
    preacher assigned" (IS NULL), distinct from a blank/absent param
    ("any preacher")."""
    if donor_type:
        query = query.filter(Donor.donor_type == donor_type)
    if preacher_id == "none":
        query = query.filter(Donor.connected_preacher_id.is_(None))
    elif preacher_id:
        try:
            query = query.filter(Donor.connected_preacher_id == int(preacher_id))
        except ValueError:
            pass
    if frequency:
        query = query.filter(Donor.donation_frequency == frequency)
    return query


# Retention thresholds (days since last successful donation) -- a donor's
# frequency label (set manually by staff, see Donor.donation_frequency)
# determines when a gap starts looking like a missed gift vs. business as
# usual. These are reasonable defaults, not a spec from the temple --
# tune freely if real-world follow-up patterns suggest otherwise.
_RETENTION_THRESHOLDS = {
    "monthly": (35, 60),      # active <=35 days, at-risk 36-60, inactive >60
    "quarterly": (100, 150),
    "yearly": (380, 450),
    None: (180, 365),         # occasional / one_time / not set
}
for _f in ("occasional", "one_time"):
    _RETENTION_THRESHOLDS[_f] = _RETENTION_THRESHOLDS[None]


def _donor_activity_status(frequency, last_donation_date, today):
    """One of "never", "active", "at_risk", "inactive" for a donor, based
    on how long it's been since their last successful donation relative
    to how often they're expected to give."""
    if last_donation_date is None:
        return "never"
    days_since = (today - last_donation_date).days
    at_risk_after, inactive_after = _RETENTION_THRESHOLDS.get(frequency, _RETENTION_THRESHOLDS[None])
    if days_since <= at_risk_after:
        return "active"
    elif days_since <= inactive_after:
        return "at_risk"
    return "inactive"


def _resolve_analytics_date_range(preset, custom_from_raw, custom_to_raw, today):
    """Resolves the Analytics page's date-range filter to a [start, end)
    pair of dates. "this_quarter"/"this_year" are to-date (like the
    Dashboard's FY total) rather than the full period including days that
    haven't happened yet; "last_month" is the one preset that's a fully
    closed period."""
    if preset == "last_month":
        end_of_last_month = today.replace(day=1) - datetime.timedelta(days=1)
        start = end_of_last_month.replace(day=1)
        end = today.replace(day=1)
        label = end_of_last_month.strftime("%B %Y")
    elif preset == "this_quarter":
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        start = today.replace(month=q_start_month, day=1)
        end = today + datetime.timedelta(days=1)
        label = f"This Quarter (from {start.strftime('%d-%b')})"
    elif preset == "this_year":
        fy = get_financial_year(today)
        start = datetime.date(int(fy.split("-")[0]), 4, 1)
        end = today + datetime.timedelta(days=1)
        label = f"FY {fy} to date"
    elif preset == "custom":
        try:
            start = datetime.datetime.strptime(custom_from_raw, "%Y-%m-%d").date() if custom_from_raw else today - datetime.timedelta(days=30)
        except ValueError:
            start = today - datetime.timedelta(days=30)
        try:
            custom_to = datetime.datetime.strptime(custom_to_raw, "%Y-%m-%d").date() if custom_to_raw else today
        except ValueError:
            custom_to = today
        end = custom_to + datetime.timedelta(days=1)
        label = f"{start.strftime('%d-%b-%Y')} to {custom_to.strftime('%d-%b-%Y')}"
    else:
        preset = "this_month"
        start = today.replace(day=1)
        end = today + datetime.timedelta(days=1)
        label = today.strftime("%B %Y")
    return preset, start, end, label


@bp.route("/analytics")
@login_required
def analytics():
    """Analytics built around the four things that actually matter for
    running an IYF/Live To Give donor program: how much is coming in
    (Donations), how the donor base is growing (Donors), how relationships
    are distributed (Preachers), and who needs attention right now
    (Follow-up) -- not just a running total.

    Implementation note: rather than issuing a separate SQL query per
    section, this pulls the (small, single-temple-scale) filtered donor
    list and their full donation history once each, then does every
    breakdown/aggregate in Python. That keeps ~12 report sections easy to
    verify and keeps the SQL portable (no dialect-specific DISTINCT ON /
    correlated-subquery tricks needed across SQLite dev / Postgres prod).
    """
    # now_ist(), not datetime.date.today() -- the server's own clock is UTC
    # (e.g. on Render), so "today" would read as the wrong calendar date for
    # the ~5.5 hours a day (roughly 12:00 AM-5:30 AM IST) where UTC hasn't
    # rolled over to the same day yet.
    today = now_ist().date()

    # -- Global filters (apply across every section) --
    date_preset = request.args.get("date_preset", "this_month")
    custom_from_raw = request.args.get("date_from", "")
    custom_to_raw = request.args.get("date_to", "")
    date_preset, period_start, period_end, period_label = _resolve_analytics_date_range(
        date_preset, custom_from_raw, custom_to_raw, today
    )

    donor_type_filter = request.args.get("donor_type", "")
    preacher_filter = request.args.get("preacher_id", "")
    frequency_filter = request.args.get("donation_frequency", "")

    donors_all = _apply_donor_population_filters(
        Donor.query, donor_type_filter, preacher_filter, frequency_filter
    ).all()
    population_donor_ids = [d.id for d in donors_all]
    donor_by_id = {d.id: d for d in donors_all}
    all_preachers = Preacher.query.order_by(Preacher.name).all()
    preacher_name_by_id = {p.id: p.name for p in all_preachers}

    trend_granularity = request.args.get("trend", "monthly")
    if trend_granularity not in ("monthly", "quarterly", "yearly"):
        trend_granularity = "monthly"
    top_scope = request.args.get("top_scope", "lifetime")
    if top_scope not in ("lifetime", "period"):
        top_scope = "lifetime"

    # Every successful donation by a population-filtered donor, pulled once
    # as (donor_id, amount, plain date, campaign name, payment mode) tuples
    # -- everything below slices this same list rather than re-querying.
    # campaign/payment_mode ride along on this one pull (rather than a
    # second query) purely so Campaign-wise Collections and Payment Mode
    # further down don't need their own round trip; an outer join to
    # Campaign so a donation somehow missing its campaign still counts
    # toward every other total instead of silently vanishing.
    all_pop_donations = []
    if population_donor_ids:
        for did, amt, dt, campaign_name, payment_mode in (
            db.session.query(
                Donation.donor_id, Donation.amount, Donation.donation_date,
                Campaign.name, Donation.payment_mode,
            )
            .outerjoin(Campaign, Campaign.id == Donation.campaign_id)
            .filter(Donation.status == "success", Donation.donor_id.in_(population_donor_ids))
            .all()
        ):
            d = to_ist(dt).date() if hasattr(dt, "date") else dt
            all_pop_donations.append((did, float(amt), d, campaign_name or "Unknown", payment_mode or "unknown"))

    period_donation_rows = [(did, amt) for did, amt, d, *_r in all_pop_donations if period_start <= d < period_end]
    total_donations_amount = sum(amt for _, amt in period_donation_rows)
    active_donor_ids = {did for did, _ in period_donation_rows}
    donation_count_in_period = len(period_donation_rows)
    avg_donation_in_period = (total_donations_amount / donation_count_in_period) if donation_count_in_period else 0

    # Previous equivalent-length period, immediately before this one --
    # shared by every "vs last period" comparison below (revenue, active
    # donors, and further down, new donors) so there's exactly one
    # definition of "previous period" on the page.
    prev_period_len = (period_end - period_start).days
    prev_period_start = period_start - datetime.timedelta(days=prev_period_len)
    prev_period_rows = [(did, amt) for did, amt, d, *_r in all_pop_donations if prev_period_start <= d < period_start]
    prev_period_amount = sum(amt for _, amt in prev_period_rows)
    prev_active_donor_ids = {did for did, _ in prev_period_rows}

    def _pct_change(current, previous):
        if not previous:
            return None
        return round((current - previous) / previous * 100, 1)

    revenue_growth_pct = _pct_change(total_donations_amount, prev_period_amount)
    active_donor_growth_pct = _pct_change(len(active_donor_ids), len(prev_active_donor_ids))

    this_month_start = today.replace(day=1)
    this_month_total = sum(amt for _, amt, d, *_r in all_pop_donations if d >= this_month_start)

    first_donation_date, last_donation_date = {}, {}
    for did, amt, d, *_r in all_pop_donations:
        if did not in first_donation_date or d < first_donation_date[did]:
            first_donation_date[did] = d
        if did not in last_donation_date or d > last_donation_date[did]:
            last_donation_date[did] = d

    new_donors_count = sum(1 for d in first_donation_date.values() if period_start <= d < period_end)

    def _created_before(donor, cutoff_date):
        created = donor.created_at.date() if donor.created_at else datetime.date.min
        return created < cutoff_date

    # ================= 1. KPI CARDS =================
    kpis = {
        "total_donors": sum(1 for d in donors_all if _created_before(d, period_end)),
        "active_donors": len(active_donor_ids),
        "total_donations": total_donations_amount,
        "this_month": this_month_total,
        "monthly_recurring_donors": sum(
            1 for d in donors_all if d.donation_frequency == "monthly" and _created_before(d, period_end)
        ),
        "new_donors": new_donors_count,
        "avg_donation": avg_donation_in_period,
        "preacher_count": len({d.connected_preacher_id for d in donors_all if d.connected_preacher_id}),
        # vs the immediately preceding period of the same length -- None
        # (rendered as no badge at all) when there's nothing to compare
        # against, e.g. the very first period this campaign/donor existed.
        "revenue_growth_pct": revenue_growth_pct,
        "active_donor_growth_pct": active_donor_growth_pct,
    }

    # ================= 2. DONATION TREND =================
    trend_buckets = []
    if trend_granularity == "monthly":
        for i in range(11, -1, -1):
            bucket_start = _months_ago(today.replace(day=1), i)
            bucket_end = _months_ago(today.replace(day=1), i - 1)
            trend_buckets.append((bucket_start.strftime("%b %Y"), bucket_start, bucket_end))
    elif trend_granularity == "quarterly":
        this_q_start_month = ((today.month - 1) // 3) * 3 + 1
        this_q_start = today.replace(month=this_q_start_month, day=1)
        for i in range(7, -1, -1):
            bucket_start = _months_ago(this_q_start, i * 3)
            bucket_end = _months_ago(this_q_start, (i - 1) * 3)
            q_num = (bucket_start.month - 1) // 3 + 1
            trend_buckets.append((f"Q{q_num} {bucket_start.year}", bucket_start, bucket_end))
    else:  # yearly (financial years)
        current_fy_start_year = int(get_financial_year(today).split("-")[0])
        for offset in range(4, -1, -1):
            fy_start_year = current_fy_start_year - offset
            bucket_start = datetime.date(fy_start_year, 4, 1)
            bucket_end = datetime.date(fy_start_year + 1, 4, 1)
            trend_buckets.append((f"FY {fy_start_year}-{str(fy_start_year + 1)[-2:]}", bucket_start, bucket_end))

    donation_trend = []
    for label, bstart, bend in trend_buckets:
        bucket_rows = [amt for _, amt, d, *_r in all_pop_donations if bstart <= d < bend]
        donation_trend.append({"label": label, "total": sum(bucket_rows), "count": len(bucket_rows)})

    # ================= 3. DONOR TYPE ANALYTICS =================
    donor_amount_by_id = {}
    for did, amt in period_donation_rows:
        donor_amount_by_id[did] = donor_amount_by_id.get(did, 0) + amt

    type_totals = {t: {"donors": 0, "amount": 0.0} for t in DONOR_TYPES}
    for d in donors_all:
        if d.donor_type in type_totals:
            type_totals[d.donor_type]["donors"] += 1
            type_totals[d.donor_type]["amount"] += donor_amount_by_id.get(d.id, 0)
    grand_total_amount = sum(v["amount"] for v in type_totals.values()) or 1.0
    donor_type_breakdown = [
        {
            "type": t, "label": DONOR_TYPE_LABELS[t],
            "donors": type_totals[t]["donors"], "amount": type_totals[t]["amount"],
            "pct": round(type_totals[t]["amount"] / grand_total_amount * 100, 1),
        }
        for t in DONOR_TYPES
    ]

    # ================= 4. DONATION FREQUENCY BREAKDOWN =================
    freq_totals = {f: {"donors": 0, "amount": 0.0} for f in DONATION_FREQUENCIES}
    for d in donors_all:
        if d.donation_frequency in freq_totals:
            freq_totals[d.donation_frequency]["donors"] += 1
            freq_totals[d.donation_frequency]["amount"] += donor_amount_by_id.get(d.id, 0)
    frequency_breakdown = [
        {
            "freq": f, "label": DONATION_FREQUENCY_LABELS[f],
            "donors": freq_totals[f]["donors"], "amount": freq_totals[f]["amount"],
        }
        for f in DONATION_FREQUENCIES
    ]

    # ================= 4b. CAMPAIGN & PAYMENT MODE (period) =================
    # Which campaigns and which payment channels the period's money actually
    # came through -- previously the only "where did the money come from"
    # view was one campaign at a time (Donations Log filters, or each
    # campaign's own dedicated admin page); nothing rolled them up side by
    # side. Deliberately period-scoped like the KPI cards/Donation Trend
    # above (not lifetime) so campaign_grand_total below ties out exactly
    # to the "Total Donations" KPI as a sanity check.
    campaign_totals, payment_mode_totals = {}, {}
    for did, amt, d, campaign_name, payment_mode in all_pop_donations:
        if not (period_start <= d < period_end):
            continue
        campaign_totals.setdefault(campaign_name, {"amount": 0.0, "count": 0})
        campaign_totals[campaign_name]["amount"] += amt
        campaign_totals[campaign_name]["count"] += 1
        payment_mode_totals.setdefault(payment_mode, {"amount": 0.0, "count": 0})
        payment_mode_totals[payment_mode]["amount"] += amt
        payment_mode_totals[payment_mode]["count"] += 1

    campaign_grand_total = sum(v["amount"] for v in campaign_totals.values()) or 1.0
    campaign_breakdown = sorted(
        [
            {
                "name": name, "amount": v["amount"], "count": v["count"],
                "pct": round(v["amount"] / campaign_grand_total * 100, 1),
            }
            for name, v in campaign_totals.items()
        ],
        key=lambda r: r["amount"], reverse=True,
    )

    payment_mode_grand_total = sum(v["amount"] for v in payment_mode_totals.values()) or 1.0
    payment_mode_breakdown = sorted(
        [
            {
                "mode": mode, "label": mode.replace("_", " ").title(),
                "amount": v["amount"], "count": v["count"],
                "pct": round(v["amount"] / payment_mode_grand_total * 100, 1),
            }
            for mode, v in payment_mode_totals.items()
        ],
        key=lambda r: r["amount"], reverse=True,
    )

    # ================= 5. PREACHER-WISE PERFORMANCE =================
    donors_by_preacher = {}
    for d in donors_all:
        donors_by_preacher.setdefault(d.connected_preacher_id, []).append(d)

    preacher_performance = []
    for p in all_preachers:
        p_donors = donors_by_preacher.get(p.id, [])
        if not p_donors:
            continue
        p_ids = {d.id for d in p_donors}
        lifetime_rows = [amt for did, amt, d, *_r in all_pop_donations if did in p_ids]
        lifetime_total = sum(lifetime_rows)
        lifetime_count = len(lifetime_rows)
        preacher_performance.append({
            "id": p.id, "name": p.name, "donors": len(p_donors),
            "active_donors": sum(1 for did in p_ids if did in active_donor_ids),
            "period_total": sum(amt for did, amt in period_donation_rows if did in p_ids),
            "lifetime_total": lifetime_total,
            "monthly_donors": sum(1 for d in p_donors if d.donation_frequency == "monthly"),
            "avg_donation": (lifetime_total / lifetime_count) if lifetime_count else 0,
        })
    preacher_performance.sort(key=lambda r: r["lifetime_total"], reverse=True)

    # ================= 6. DONOR GROWTH =================
    fy_start_date = datetime.date(int(get_financial_year(today).split("-")[0]), 4, 1)
    q_start_month = ((today.month - 1) // 3) * 3 + 1
    q_start_date = today.replace(month=q_start_month, day=1)
    month_start_date = today.replace(day=1)

    new_this_month = sum(1 for d in first_donation_date.values() if d >= month_start_date)
    new_this_quarter = sum(1 for d in first_donation_date.values() if d >= q_start_date)
    new_this_year = sum(1 for d in first_donation_date.values() if d >= fy_start_date)

    growth_trend = []
    for i in range(11, -1, -1):
        bucket_start = _months_ago(today.replace(day=1), i)
        bucket_end = _months_ago(today.replace(day=1), i - 1)
        count = sum(1 for d in first_donation_date.values() if bucket_start <= d < bucket_end)
        growth_trend.append({"label": bucket_start.strftime("%b %Y"), "new": count})

    # prev_period_start/prev_period_len: shared with the revenue/active-donor
    # comparisons computed earlier, so there's exactly one definition of
    # "previous period" on this page.
    prev_period_new = sum(1 for d in first_donation_date.values() if prev_period_start <= d < period_start)
    donor_growth_pct = _pct_change(new_donors_count, prev_period_new)

    # ================= 7. DONOR RETENTION =================
    retention_counts = {"active": 0, "at_risk": 0, "inactive": 0, "never": 0}
    at_risk_list = []
    for donor in donors_all:
        last_date = last_donation_date.get(donor.id)
        status = _donor_activity_status(donor.donation_frequency, last_date, today)
        retention_counts[status] += 1
        if status in ("at_risk", "inactive"):
            at_risk_list.append({
                "donor": donor, "status": status, "last_donation": last_date,
                "days_since": (today - last_date).days if last_date else None,
            })
    at_risk_list.sort(key=lambda r: r["days_since"] or 0, reverse=True)
    # Of donors who have given at least once (excludes "never"), what
    # share are currently active -- a single summary number for the
    # Retention card, since four raw counts side by side don't say on
    # their own whether that's a healthy mix or a lot of drop-off.
    ever_donated = retention_counts["active"] + retention_counts["at_risk"] + retention_counts["inactive"]
    retention_rate_pct = round(retention_counts["active"] / ever_donated * 100, 1) if ever_donated else None

    # ================= 8. BIRTHDAYS & ANNIVERSARIES =================
    donors_with_dates = [
        d for d in donors_all
        if d.dob or d.father_dob or d.mother_dob or d.wife_dob or d.marriage_anniversary
    ]
    upcoming_30 = []
    for donor in donors_with_dates:
        for label, date_value in [
            ("Donor's Birthday", donor.dob), ("Marriage Anniversary", donor.marriage_anniversary),
            ("Father's Birthday", donor.father_dob), ("Mother's Birthday", donor.mother_dob),
            ("Wife's Birthday", donor.wife_dob),
        ]:
            if not date_value:
                continue
            days_until, occurrence_date = _next_occurrence(date_value, today)
            if days_until is not None and days_until <= 30:
                upcoming_30.append({"donor": donor, "label": label, "days_until": days_until, "date": occurrence_date})
    upcoming_30.sort(key=lambda u: u["days_until"])
    upcoming_7 = [u for u in upcoming_30 if u["days_until"] <= 7]

    birthday_month_counts = {
        "Donor's Birthday": 0, "Father's Birthday": 0, "Mother's Birthday": 0,
        "Wife's Birthday": 0, "Marriage Anniversary": 0,
    }
    for u in upcoming_30:
        birthday_month_counts[u["label"]] += 1

    # ================= 9. GEOGRAPHIC ANALYTICS =================
    geo = {}
    for d in donors_all:
        state = (d.state or "").strip() or "Unknown"
        geo.setdefault(state, {"donors": 0, "amount": 0.0})
        geo[state]["donors"] += 1
    for did, amt in period_donation_rows:
        d = donor_by_id.get(did)
        state = ((d.state or "").strip() or "Unknown") if d else "Unknown"
        geo.setdefault(state, {"donors": 0, "amount": 0.0})
        geo[state]["amount"] += amt
    geography = sorted(
        [{"state": s, "donors": v["donors"], "amount": v["amount"]} for s, v in geo.items()],
        key=lambda r: r["amount"], reverse=True,
    )

    # ================= 10. DATA COMPLETENESS =================
    total_pop = len(donors_all) or 1
    with_pan = sum(1 for d in donors_all if d.pan)
    with_address = sum(1 for d in donors_all if d.address and d.city and d.state and d.pincode)
    with_dob = sum(1 for d in donors_all if d.dob)
    with_preacher = sum(1 for d in donors_all if d.connected_preacher_id)
    incomplete_count = 0
    for d in donors_all:
        missing = sum([
            not d.pan, not (d.address and d.city and d.state and d.pincode),
            not d.dob, not d.connected_preacher_id, not d.donor_type,
        ])
        if missing >= 2:
            incomplete_count += 1
    completeness = {
        "pan_pct": round(with_pan / total_pop * 100, 1),
        "address_pct": round(with_address / total_pop * 100, 1),
        "dob_pct": round(with_dob / total_pop * 100, 1),
        "preacher_pct": round(with_preacher / total_pop * 100, 1),
        "overall_pct": round((with_pan + with_address + with_dob + with_preacher) / (total_pop * 4) * 100, 1),
        "incomplete_count": incomplete_count,
    }

    # ================= 11. FOLLOW-UP DASHBOARD =================
    overdue_count = sum(
        1 for r in at_risk_list if r["donor"].donation_frequency in ("monthly", "quarterly", "yearly")
    )
    unassigned_count = sum(1 for d in donors_all if not d.connected_preacher_id)
    new_without_preacher = sum(
        1 for did, fdate in first_donation_date.items()
        if (today - fdate).days <= 30 and donor_by_id.get(did) and not donor_by_id[did].connected_preacher_id
    )
    lifetime_totals_by_donor = {}
    for did, amt, d, *_r in all_pop_donations:
        lifetime_totals_by_donor[did] = lifetime_totals_by_donor.get(did, 0) + amt
    sorted_totals = sorted(lifetime_totals_by_donor.values(), reverse=True)
    high_value_cutoff = sorted_totals[9] if len(sorted_totals) >= 10 else (sorted_totals[-1] if sorted_totals else 0)
    high_value_at_risk = [
        r for r in at_risk_list
        if high_value_cutoff > 0 and lifetime_totals_by_donor.get(r["donor"].id, 0) >= high_value_cutoff
    ][:10]

    followup = {
        "overdue_count": overdue_count,
        "unassigned_count": unassigned_count,
        "new_without_preacher": new_without_preacher,
        "inactive_count": retention_counts["inactive"],
        "birthdays_week_count": sum(1 for u in upcoming_7 if "Birthday" in u["label"]),
        "anniversaries_week_count": sum(1 for u in upcoming_7 if u["label"] == "Marriage Anniversary"),
        "incomplete_count": completeness["incomplete_count"],
        "high_value_at_risk": high_value_at_risk,
    }

    # ================= 12. TOP DONORS =================
    totals_source = period_donation_rows if top_scope == "period" else [(did, amt) for did, amt, d, *_r in all_pop_donations]
    totals_by_donor, counts_by_donor = {}, {}
    for did, amt in totals_source:
        totals_by_donor[did] = totals_by_donor.get(did, 0) + amt
        counts_by_donor[did] = counts_by_donor.get(did, 0) + 1
    top_ids = sorted(totals_by_donor, key=lambda did: totals_by_donor[did], reverse=True)[:10]
    top_donors = [
        {
            "id": did, "name": donor_by_id[did].full_name,
            "type": DONOR_TYPE_LABELS.get(donor_by_id[did].donor_type, "-"),
            "preacher": preacher_name_by_id.get(donor_by_id[did].connected_preacher_id, "-"),
            "total": totals_by_donor[did], "count": counts_by_donor[did],
        }
        for did in top_ids if did in donor_by_id
    ]

    return render_template(
        "admin/analytics.html",
        date_preset=date_preset, custom_from=custom_from_raw, custom_to=custom_to_raw, period_label=period_label,
        donor_type_filter=donor_type_filter, preacher_filter=preacher_filter, frequency_filter=frequency_filter,
        donor_types=DONOR_TYPES, donor_type_labels=DONOR_TYPE_LABELS,
        donation_frequencies=DONATION_FREQUENCIES, donation_frequency_labels=DONATION_FREQUENCY_LABELS,
        all_preachers=all_preachers,
        kpis=kpis,
        trend_granularity=trend_granularity, donation_trend=donation_trend,
        donor_type_breakdown=donor_type_breakdown,
        frequency_breakdown=frequency_breakdown,
        campaign_breakdown=campaign_breakdown,
        payment_mode_breakdown=payment_mode_breakdown,
        preacher_performance=preacher_performance,
        new_this_month=new_this_month, new_this_quarter=new_this_quarter, new_this_year=new_this_year,
        donor_growth_pct=donor_growth_pct, growth_trend=growth_trend,
        retention_counts=retention_counts, retention_rate_pct=retention_rate_pct, at_risk_list=at_risk_list[:25],
        upcoming_7=upcoming_7, upcoming_30=upcoming_30[:25], birthday_month_counts=birthday_month_counts,
        geography=geography,
        completeness=completeness,
        followup=followup,
        top_donors=top_donors, top_scope=top_scope,
    )


@bp.route("/api/donors/search")
@login_required
def api_donors_search():
    """Live typeahead search for the offline donation form and command palette."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"donors": []})

    cleaned_digits = re.sub(r"\D", "", q)
    filter_expr = Donor.full_name.ilike(f"%{q}%") | Donor.email.ilike(f"%{q}%")
    if len(cleaned_digits) >= 3:
        filter_expr = filter_expr | Donor.phone.contains(cleaned_digits) | Donor.whatsapp_number.contains(cleaned_digits)
    if len(q) <= 10 and any(ch.isalnum() for ch in q):
        filter_expr = filter_expr | Donor.pan.ilike(f"%{q}%")

    matches = Donor.query.filter(filter_expr).order_by(Donor.id.desc()).limit(8).all()
    results = [
        {
            "id": d.id,
            "full_name": d.full_name,
            "phone": d.phone or "",
            "whatsapp_number": d.whatsapp_number or "",
            "email": d.email or "",
            "pan": d.pan or "",
            "address": d.address or "",
            "city": d.city or "",
            "state": d.state or "",
            "pincode": d.pincode or "",
            "donor_type": d.donor_type or "",
            "display": f"{d.full_name} ({d.phone or 'No phone'}"
            + (f", PAN: {d.pan}" if d.pan else "")
            + (f", {d.city}" if d.city else "")
            + ")",
        }
        for d in matches
    ]
    return jsonify({"donors": results})


@bp.route("/cash-closing")
@login_required
def cash_closing():
    """Daily cash counter closing and denomination verification for reception devotees and cashiers."""
    date_str = request.args.get("date")
    if date_str:
        try:
            closing_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            closing_date = now_ist().date()
    else:
        closing_date = now_ist().date()

    day_start = datetime.datetime.combine(closing_date, datetime.time.min)
    day_end = datetime.datetime.combine(closing_date, datetime.time.max)

    # Coarse UTC bound for database query (with 6 hours buffer for IST offset)
    query_start = day_start - datetime.timedelta(hours=6)
    query_end = day_end + datetime.timedelta(hours=6)

    candidates = (
        Donation.query.filter(
            Donation.status == "success",
            Donation.donation_date >= query_start,
            Donation.donation_date <= query_end,
        )
        .order_by(Donation.donation_date.asc())
        .all()
    )

    day_donations = [d for d in candidates if to_ist(d.donation_date).date() == closing_date]

    cash_donations = [d for d in day_donations if d.payment_mode == "cash"]
    cash_total = sum(float(d.amount) for d in cash_donations)

    modes_summary = {}
    for d in day_donations:
        m = d.payment_mode or "unknown"
        bucket = modes_summary.setdefault(m, {"count": 0, "total": 0.0})
        bucket["count"] += 1
        bucket["total"] += float(d.amount)

    total_collections = sum(b["total"] for b in modes_summary.values())

    return render_template(
        "admin/cash_closing.html",
        closing_date=closing_date,
        cash_donations=cash_donations,
        cash_total=cash_total,
        modes_summary=modes_summary,
        total_collections=total_collections,
    )


@bp.route("/settings")
@login_required
def settings_index():
    """Central settings and configuration hub."""
    return render_template("admin/settings_index.html")


DONORS_PER_PAGE = 30
DONATIONS_PER_PAGE = 50


@bp.route("/donors")
@login_required
def donors():
    q = request.args.get("q", "").strip()
    donor_type = request.args.get("donor_type", "")
    # "none" is a sentinel meaning "no preacher assigned" (connected_preacher_id
    # IS NULL) -- distinct from a blank/absent param, which means "any".
    preacher_id = request.args.get("preacher_id", "")
    donation_frequency = request.args.get("donation_frequency", "")
    page = request.args.get("page", 1, type=int)
    query = Donor.query
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Donor.full_name.ilike(like))
            | (Donor.phone.ilike(like))
            | (Donor.email.ilike(like))
            | (Donor.pan.ilike(like))
        )
    if donor_type:
        query = query.filter(Donor.donor_type == donor_type)
    if preacher_id == "none":
        query = query.filter(Donor.connected_preacher_id.is_(None))
    elif preacher_id:
        try:
            query = query.filter(Donor.connected_preacher_id == int(preacher_id))
        except ValueError:
            pass
    if donation_frequency:
        query = query.filter(Donor.donation_frequency == donation_frequency)
    # ``query`` is Flask-SQLAlchemy's legacy Query object.  Paginating it
    # through ``db.paginate`` eventually calls Session.execute(query), which
    # newer SQLAlchemy releases reject.  Keep it on the Query pagination path
    # so the donors list works consistently on Render as well as locally.
    pagination = query.order_by(Donor.full_name).paginate(
        page=page, per_page=DONORS_PER_PAGE, error_out=False
    )

    # Compute totals with one aggregate query instead of the N+1 pattern of
    # calling donor.total_donated / donor.donation_count (each of which
    # issues its own query) for every row on the page.
    donor_ids = [d.id for d in pagination.items]
    totals = {}
    if donor_ids:
        rows = (
            db.session.query(
                Donation.donor_id,
                func.coalesce(func.sum(Donation.amount), 0),
                func.count(Donation.id),
            )
            .filter(Donation.status == "success", Donation.donor_id.in_(donor_ids))
            .group_by(Donation.donor_id)
            .all()
        )
        totals = {donor_id: (float(total), count) for donor_id, total, count in rows}

    preachers_list = Preacher.query.order_by(Preacher.name).all()
    return render_template(
        "admin/donors.html", donors=pagination.items, pagination=pagination, totals=totals, q=q,
        donor_type=donor_type, preacher_id=preacher_id, donation_frequency=donation_frequency,
        preachers=preachers_list, donor_types=DONOR_TYPES, donor_type_labels=DONOR_TYPE_LABELS,
        donation_frequencies=DONATION_FREQUENCIES, donation_frequency_labels=DONATION_FREQUENCY_LABELS,
    )


DONOR_GIVING_PER_PAGE = 50
_DONOR_GIVING_SORT_KEYS = ("total", "name", "count", "largest") + tuple(f"m{n}" for n in range(1, 13))


class _ListPagination:
    """Just enough of Flask-SQLAlchemy's Pagination for _pagination.html,
    for a list that was built and sorted in Python (a pivot can't be paged
    by the database -- the sort order depends on the aggregated totals)."""

    def __init__(self, total, page, per_page):
        self.total = total
        self.per_page = per_page
        self.pages = max(1, -(-total // per_page))
        self.page = min(max(page, 1), self.pages)
        self.has_prev = self.page > 1
        self.has_next = self.page < self.pages
        self.prev_num = self.page - 1 if self.has_prev else None
        self.next_num = self.page + 1 if self.has_next else None


def _parse_money_arg(raw):
    raw = (raw or "").replace(",", "").strip()
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except Exception:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value


def _donor_giving_report():
    """Everything behind the Donor Giving page and its CSV export, so the
    two can never disagree about what a filter means.

    One row per donor who gave in the chosen year, one column per month,
    plus the year's total. Only status == "success" counts (pending, failed
    and cancelled money was never received). Months are IST calendar
    months: donation_date is stored UTC-naive, and a donation at 11 PM IST
    on the 31st is already the 1st in UTC -- bucketing the raw value would
    push it into the wrong month (and a 31 March night donation into the
    wrong financial year). The year range is therefore converted to UTC
    bounds with ist_day_bounds_utc(), and each row's own month is read from
    to_ist(donation_date).

    "Year" is the Indian financial year (Apr-Mar, the one receipts and
    Form 10BD use) by default; basis=cy switches to the calendar year.
    """
    args = request.args
    today = now_ist().date()
    basis = "cy" if args.get("basis") == "cy" else "fy"
    default_year = today.year if basis == "cy" or today.month >= 4 else today.year - 1
    year = args.get("year", type=int) or default_year
    year = min(max(year, 2000), today.year + 1)

    first_month = 1 if basis == "cy" else 4
    start_day = datetime.date(year, first_month, 1)
    end_day = datetime.date(year + 1, first_month, 1)
    start_utc, _ = ist_day_bounds_utc(start_day)
    end_utc, _ = ist_day_bounds_utc(end_day)
    start_naive = datetime.datetime(year, first_month, 1)
    end_naive = datetime.datetime(year + 1, first_month, 1)
    # (calendar month number, label) in column order.
    month_cols = []
    for i in range(12):
        m = (first_month - 1 + i) % 12 + 1
        y = year + ((first_month - 1 + i) // 12)
        month_cols.append((m, datetime.date(y, m, 1).strftime("%b '%y")))

    q = args.get("q", "").strip()
    campaign_id = args.get("campaign_id", type=int)
    sort = args.get("sort", "total_desc")
    key, _sep, order = sort.partition("_")
    if key not in _DONOR_GIVING_SORT_KEYS or order not in ("asc", "desc"):
        key, order, sort = "total", "desc", "total_desc"
    min_total = _parse_money_arg(args.get("min_total"))
    max_total = _parse_money_arg(args.get("max_total"))

    # Online donations store UTC-naive timestamps; offline donations store
    # IST-naive dates/timestamps.  Match each against its own boundaries so
    # evening IST offline rows aren't double-shifted across month/FY borders.
    date_window = or_(
        and_(Donation.payment_mode == "online", Donation.donation_date >= start_utc, Donation.donation_date < end_utc),
        and_(Donation.payment_mode != "online", Donation.donation_date >= start_naive, Donation.donation_date < end_naive),
    )

    query = (
        db.session.query(
            Donor.id, Donor.full_name, Donor.phone,
            Donation.amount, Donation.donation_date, Donation.payment_mode,
        )
        .join(Donation, Donation.donor_id == Donor.id)
        .filter(Donation.status == "success", date_window)
    )
    # BACE Contribution is monthly student rent tracked separately in the
    # BACE Rent Tracker -- never mix it into Donor Giving (Monthly).
    bace_campaign = _bace_campaign_or_none()
    if bace_campaign is not None:
        query = query.filter(Donation.campaign_id != bace_campaign.id)
    if campaign_id:
        query = query.filter(Donation.campaign_id == campaign_id)
    if q:
        like = f"%{q}%"
        query = query.filter(
            Donor.full_name.ilike(like)
            | Donor.phone.ilike(like)
            | Donor.whatsapp_number.ilike(like)
            | Donor.email.ilike(like)
        )

    donors_by_id = {}
    for donor_id, name, phone, amount, donated_at, payment_mode in query.yield_per(500):
        row = donors_by_id.get(donor_id)
        if row is None:
            row = donors_by_id[donor_id] = {
                "id": donor_id, "name": name, "phone": phone,
                "months": {m: Decimal(0) for m, _label in month_cols},
                "total": Decimal(0), "count": 0, "largest": Decimal(0),
            }
        amount = Decimal(amount)
        local_dt = to_ist(donated_at) if payment_mode == "online" else donated_at
        row["months"][local_dt.month] += amount
        row["total"] += amount
        row["count"] += 1
        row["largest"] = max(row["largest"], amount)

    rows = list(donors_by_id.values())
    if min_total is not None:
        rows = [r for r in rows if r["total"] >= min_total]
    if max_total is not None:
        rows = [r for r in rows if r["total"] <= max_total]

    def sort_value(r):
        if key == "name":
            return (r["name"] or "").lower()
        if key.startswith("m"):
            return r["months"][int(key[1:])]
        return r[key]

    # Name as the tiebreak so equal totals come out in a stable, predictable order.
    rows.sort(key=lambda r: ((r["name"] or "").lower(), r["id"]))
    rows.sort(key=sort_value, reverse=(order == "desc"))

    totals = {
        "months": {m: sum((r["months"][m] for r in rows), Decimal(0)) for m, _label in month_cols},
        "total": sum((r["total"] for r in rows), Decimal(0)),
        "count": sum(r["count"] for r in rows),
        "donors": len(rows),
    }
    return {
        "rows": rows, "totals": totals, "month_cols": month_cols, "basis": basis, "year": year,
        "year_label": f"{year}-{str(year + 1)[-2:]}" if basis == "fy" else str(year),
        "q": q, "campaign_id": campaign_id, "sort": sort, "sort_key": key, "sort_order": order,
        "min_total": args.get("min_total", "").strip(), "max_total": args.get("max_total", "").strip(),
        "this_year": default_year,
    }


@bp.route("/donor-giving")
@login_required
def donor_giving():
    """Donor-wise monthly giving: a row per donor, a column per month, and
    the year's total at the end -- filterable and sortable. See
    _donor_giving_report()."""
    report = _donor_giving_report()
    page = request.args.get("page", 1, type=int) or 1
    pagination = _ListPagination(len(report["rows"]), page, DONOR_GIVING_PER_PAGE)
    start = (pagination.page - 1) * pagination.per_page
    bace_campaign = _bace_campaign_or_none()
    campaigns = Campaign.query.filter(Campaign.name != "BACE Contribution").order_by(Campaign.name).all()
    first_query = db.session.query(Donation.donation_date, Donation.payment_mode).filter(
        Donation.status == "success"
    )
    if bace_campaign is not None:
        first_query = first_query.filter(Donation.campaign_id != bace_campaign.id)
    first_row = first_query.order_by(Donation.donation_date.asc()).first()
    if first_row:
        first_dt = to_ist(first_row[0]) if first_row[1] == "online" else first_row[0]
        first_year = first_dt.year if report["basis"] == "cy" or first_dt.month >= 4 else first_dt.year - 1
    else:
        first_year = report["this_year"]
    years = list(range(report["this_year"], min(first_year, report["this_year"]) - 1, -1))
    if report["year"] not in years:
        years.append(report["year"])
        years.sort(reverse=True)
    return render_template(
        "admin/donor_giving.html", report=report, rows=report["rows"][start:start + pagination.per_page],
        pagination=pagination, campaigns=campaigns, years=years,
    )


@bp.route("/donor-giving/export")
@login_required
def export_donor_giving():
    """CSV of the whole filtered/sorted result (not just the page on screen)."""
    report = _donor_giving_report()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        ["Donor", "Phone"] + [label for _m, label in report["month_cols"]]
        + [f"Total {report['year_label']} (Rs)", "Donations", "Largest Donation (Rs)"]
    )
    for r in report["rows"]:
        writer.writerow(csv_safe_row(
            [r["name"], r["phone"] or ""]
            + [float(r["months"][m]) for m, _label in report["month_cols"]]
            + [float(r["total"]), r["count"], float(r["largest"])]
        ))
    t = report["totals"]
    writer.writerow(csv_safe_row(
        ["TOTAL", ""] + [float(t["months"][m]) for m, _label in report["month_cols"]]
        + [float(t["total"]), t["count"], ""]
    ))
    basis = "FY" if report["basis"] == "fy" else "CY"
    return Response(
        output.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=Donor_Giving_{basis}_{report['year_label']}.csv"},
    )


@bp.route("/donors/<int:donor_id>")
@login_required
def donor_detail(donor_id):
    donor = Donor.query.get_or_404(donor_id)
    donations = donor.donations.order_by(Donation.donation_date.desc()).all()
    available_fys = sorted({d.financial_year for d in donations if d.financial_year and d.status == "success"}, reverse=True)
    return render_template(
        "admin/donor_detail.html", donor=donor, donations=donations, available_fys=available_fys,
        donor_type_labels=DONOR_TYPE_LABELS, donation_frequency_labels=DONATION_FREQUENCY_LABELS,
        today=now_ist().date(),
    )


def _parse_optional_date(form, key):
    """Parses an optional <input type=date> field (YYYY-MM-DD). Returns
    None for blank or malformed input rather than raising -- these are
    all "nice to have" relationship-building fields (DOB, anniversary,
    etc.), not required data, so a typo'd date shouldn't block saving the
    rest of the donor's details."""
    raw = (form.get(key) or "").strip()
    if not raw:
        return None
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


@bp.route("/donors/<int:donor_id>/edit", methods=["GET", "POST"])
@login_required
def donor_edit(donor_id):
    donor = Donor.query.get_or_404(donor_id)
    if request.method == "POST":
        form = request.form
        pan = form.get("pan", "").strip().upper()
        if pan and not is_valid_pan(pan):
            flash("That PAN doesn't look right. It should be 10 characters like ABCDE1234F.")
            return redirect(url_for("admin.donor_edit", donor_id=donor.id))

        if not is_valid_phone(form.get("phone")):
            flash("That phone number doesn't look right. Please enter a 10-digit mobile number, or a foreign number starting with + and country code.")
            return redirect(url_for("admin.donor_edit", donor_id=donor.id))
        if not is_valid_phone(form.get("whatsapp_number")):
            flash("That WhatsApp number doesn't look right. Please enter a 10-digit mobile number, or a foreign number starting with + and country code.")
            return redirect(url_for("admin.donor_edit", donor_id=donor.id))

        donor.full_name = form.get("full_name", "").strip() or donor.full_name
        # normalize_phone() collapses "+91 88020 81265" / "918802081265" /
        # "08802081265" / "8802081265" down to the same plain 10-digit
        # value this app stores/matches everywhere -- otherwise editing a
        # donor's number into a different-but-equivalent format here would
        # silently break donor login and future donation dedup matching.
        donor.phone = normalize_phone(form.get("phone")) or None
        donor.whatsapp_number = normalize_phone(form.get("whatsapp_number")) or None
        donor.email = form.get("email", "").strip().lower() or None
        donor.pan = pan or None
        donor.address = form.get("address", "").strip() or None
        donor.city = form.get("city", "").strip() or None
        donor.state = form.get("state", "").strip() or None
        donor.pincode = form.get("pincode", "").strip() or None

        # -- Relationship-management fields --
        donor_type = form.get("donor_type") or ""
        donor.donor_type = donor_type if donor_type in DONOR_TYPES else None

        donation_frequency = form.get("donation_frequency") or ""
        donor.donation_frequency = donation_frequency if donation_frequency in DONATION_FREQUENCIES else None

        preacher_id = None
        raw_preacher_id = form.get("connected_preacher_id")
        if raw_preacher_id:
            try:
                candidate = int(raw_preacher_id)
                if Preacher.query.get(candidate):
                    preacher_id = candidate
            except ValueError:
                pass
        donor.connected_preacher_id = preacher_id

        donor.gifts = (form.get("gifts") or "").strip()[:500] or None
        donor.additional_info = (form.get("additional_info") or "").strip() or None
        donor.dob = _parse_optional_date(form, "dob")
        donor.father_dob = _parse_optional_date(form, "father_dob")
        donor.mother_dob = _parse_optional_date(form, "mother_dob")
        donor.wife_dob = _parse_optional_date(form, "wife_dob")
        donor.marriage_anniversary = _parse_optional_date(form, "marriage_anniversary")

        log_activity("donor_edit", target_type="donor", target_id=donor.id, details=f"Edited donor '{donor.full_name}'")
        db.session.commit()
        flash("Donor details updated.")
        return redirect(url_for("admin.donor_detail", donor_id=donor.id))

    preachers_list = Preacher.query.filter_by(is_active=True).order_by(Preacher.name).all()
    if donor.connected_preacher and not donor.connected_preacher.is_active:
        # Keep the currently-assigned preacher selectable even if they've
        # since been deactivated -- otherwise saving this form with no
        # other changes would silently clear the assignment.
        preachers_list = sorted(preachers_list + [donor.connected_preacher], key=lambda p: p.name)
    return render_template(
        "admin/donor_edit.html", donor=donor, preachers=preachers_list,
        donor_types=DONOR_TYPES, donor_type_labels=DONOR_TYPE_LABELS,
        donation_frequencies=DONATION_FREQUENCIES, donation_frequency_labels=DONATION_FREQUENCY_LABELS,
    )


# Fields copied onto the kept donor only where the kept donor has nothing --
# the merge never overwrites what is already on file. (full_name is not
# here: the kept record's own name always stays.)
_DONOR_BACKFILL_FIELDS = (
    "email", "phone", "whatsapp_number", "pan", "address", "city", "state", "pincode",
    "donor_type", "connected_preacher_id", "donation_frequency", "gifts",
    "dob", "father_dob", "mother_dob", "wife_dob", "marriage_anniversary",
)


def _absorb_donor(keep, duplicate):
    """Moves every donation from `duplicate` onto `keep`, fills `keep`'s
    blank fields from `duplicate`, and deletes `duplicate`. Returns how many
    donations moved. Adds to the session only -- the caller commits (and
    logs). The one place a merge happens, shared by the donor page's
    "Merge a Duplicate Record" box and the Possible Duplicates page's
    one-click Merge, so the two can never merge differently."""
    moved = Donation.query.filter_by(donor_id=duplicate.id).update({"donor_id": keep.id})
    for field in _DONOR_BACKFILL_FIELDS:
        if not getattr(keep, field):
            setattr(keep, field, getattr(duplicate, field))
    # Notes are free text that staff wrote by hand; losing the duplicate's
    # would be silent data loss, so they are appended rather than dropped.
    if duplicate.additional_info and duplicate.additional_info != keep.additional_info:
        keep.additional_info = (
            f"{keep.additional_info}\n\n{duplicate.additional_info}" if keep.additional_info
            else duplicate.additional_info
        )
    db.session.delete(duplicate)
    return moved


def _donor_money_stats(donor_ids):
    """{donor_id: (total_received, successful_donation_count)} in as few
    queries as possible (chunked, so a long list stays under SQLite's
    bound-parameter limit)."""
    ids = list(donor_ids)
    stats = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for donor_id, total, count in (
            db.session.query(Donation.donor_id, func.coalesce(func.sum(Donation.amount), 0), func.count(Donation.id))
            .filter(Donation.status == "success", Donation.donor_id.in_(chunk))
            .group_by(Donation.donor_id)
        ):
            stats[donor_id] = (Decimal(total), count)
    return {donor_id: stats.get(donor_id, (Decimal(0), 0)) for donor_id in ids}


def _pick_merge_survivor(donors, stats):
    """The record a group merges *into*: whoever has given the most (then
    the most donations, then the oldest record) -- so the history and
    details people already rely on stay where they are."""
    return max(donors, key=lambda d: (stats[d.id][0], stats[d.id][1], -d.id))


@bp.route("/donors/<int:donor_id>/merge", methods=["POST"])
@login_required
@admin_role_required
def donor_merge(donor_id):
    """Merges a duplicate donor record into this one: reassigns all of the
    duplicate's donations, backfills any blank fields on the kept record,
    then removes the duplicate. This is the fix for donors who ended up
    with two records (e.g. a typo'd phone number) despite the dedup logic
    on the donation form."""
    keep = Donor.query.get_or_404(donor_id)
    lookup = request.form.get("duplicate_lookup", "").strip()

    if not lookup:
        flash("Enter the duplicate donor's phone or email to merge.")
        return redirect(url_for("admin.donor_detail", donor_id=donor_id))

    # Accept the phone half of the lookup in any format (with/without
    # +91, spaces, leading 0) -- same normalize_phone() used everywhere
    # else a phone number is entered or matched against.
    duplicate = Donor.query.filter(
        Donor.id != keep.id, (Donor.phone == normalize_phone(lookup)) | (Donor.email == lookup.lower())
    ).first()

    if duplicate is None:
        flash(f"No other donor found matching '{lookup}'.")
        return redirect(url_for("admin.donor_detail", donor_id=donor_id))

    moved = _absorb_donor(keep, duplicate)
    log_activity(
        "donor_merge", target_type="donor", target_id=keep.id,
        details=f"Merged duplicate donor #{duplicate.id} ('{duplicate.full_name}') into '{keep.full_name}' ({moved} donation(s) reassigned)",
    )
    db.session.commit()

    flash(f"Merged {moved} donation(s) from the duplicate record into {keep.full_name}.")
    return redirect(url_for("admin.donor_detail", donor_id=donor_id))


@bp.route("/donors/duplicates")
@login_required
def duplicate_donors():
    """Donors who share a phone number or email but have different names on
    file -- worth a quick human check.

    find_or_create_donor (public.py) only treats a phone/email match as
    "the same donor" when the name also agrees -- a shared family phone
    number no longer lets one donation silently overwrite a different
    family member's name/PAN/address. The flip side is that every group
    listed here is, by design, already kept as separate donor records; this
    page exists so staff can glance through them and confirm that's
    correct (genuinely different people sharing one contact) rather than
    two records for the same person (a nickname vs. legal name, a retyped
    name that didn't quite match, etc). Use the merge tool on a donor's own
    page (enter the other one's phone or email) to combine two records that
    really are the same person.
    """
    phone_groups = defaultdict(list)
    for donor in Donor.query.filter(Donor.phone.isnot(None)).order_by(Donor.full_name).all():
        phone_groups[donor.phone].append(donor)
    phone_dupes = sorted(
        (group for group in phone_groups.values() if len(group) > 1),
        key=lambda g: g[0].phone,
    )

    email_groups = defaultdict(list)
    for donor in Donor.query.filter(Donor.email.isnot(None)).order_by(Donor.full_name).all():
        email_groups[donor.email].append(donor)
    email_dupes = sorted(
        (group for group in email_groups.values() if len(group) > 1),
        key=lambda g: g[0].email,
    )

    stats = _donor_money_stats({d.id for g in phone_dupes + email_dupes for d in g})
    survivors = {}
    for group in phone_dupes + email_dupes:
        survivors[",".join(str(d.id) for d in group)] = _pick_merge_survivor(group, stats).id

    return render_template(
        "admin/duplicate_donors.html",
        phone_dupes=phone_dupes, email_dupes=email_dupes, stats=stats, survivors=survivors,
    )


def _share_contact_with(keep, others):
    """True when every donor in `others` shares `keep`'s phone or email --
    the only thing that makes a set of donors a "group" on the Possible
    Duplicates page. Both the compare view and the merge check this
    server-side, so neither can be pointed at two unrelated people."""
    return all(
        (o.phone and o.phone == keep.phone) or (o.email and o.email == keep.email)
        for o in others
    )


@bp.route("/donors/duplicates/compare")
@login_required
def compare_duplicate_group():
    """Side-by-side view of one group, so staff can see everything on file
    for each record -- details and recent giving -- before deciding to
    merge. The Merge button is on this page."""
    try:
        ids = sorted({int(x) for x in request.args.getlist("donor_ids")})
    except ValueError:
        abort(400)
    donors = Donor.query.filter(Donor.id.in_(ids)).all() if ids else []
    if len(donors) < 2 or len(donors) != len(ids):
        flash("That group has already changed (a record was merged or removed). The list below is up to date.")
        return redirect(url_for("admin.duplicate_donors"))

    stats = _donor_money_stats([d.id for d in donors])
    keep = _pick_merge_survivor(donors, stats)
    if not _share_contact_with(keep, [d for d in donors if d.id != keep.id]):
        flash("Those donors don't share a phone number or email, so they can't be compared as a group.")
        return redirect(url_for("admin.duplicate_donors"))

    # Kept record first, then the rest by name.
    donors.sort(key=lambda d: (d.id != keep.id, (d.full_name or "").lower(), d.id))
    recent = {
        d.id: Donation.query.filter_by(donor_id=d.id, status="success")
        .order_by(Donation.donation_date.desc()).limit(5).all()
        for d in donors
    }
    last_given = {d.id: (recent[d.id][0].donation_date if recent[d.id] else None) for d in donors}

    # (label, getter) -- getter returns the display text; blank means "nothing on file".
    def text(attr):
        return lambda d: (getattr(d, attr) or "")

    def day(attr):
        return lambda d: (getattr(d, attr).strftime("%d %b %Y") if getattr(d, attr) else "")

    fields = [
        ("Name", text("full_name")),
        ("Phone", text("phone")),
        ("WhatsApp", text("whatsapp_number")),
        ("Email", text("email")),
        ("PAN", text("pan")),
        ("Address", text("address")),
        ("City", text("city")),
        ("State", text("state")),
        ("Pincode", text("pincode")),
        ("Donor type", lambda d: DONOR_TYPE_LABELS.get(d.donor_type, "") if d.donor_type else ""),
        ("Connected preacher", lambda d: d.connected_preacher.name if d.connected_preacher else ""),
        ("Donation frequency", lambda d: DONATION_FREQUENCY_LABELS.get(d.donation_frequency, "") if d.donation_frequency else ""),
        ("Date of birth", day("dob")),
        ("Marriage anniversary", day("marriage_anniversary")),
        ("Gifts", text("gifts")),
        ("Notes", text("additional_info")),
    ]
    rows = []
    for label, getter in fields:
        values = [getter(d) for d in donors]
        filled = {v.strip().lower() for v in values if v and v.strip()}
        rows.append({
            # "cells", not "values": in Jinja `row.values` finds dict.values() first.
            "label": label, "cells": values,
            # amber: two different non-blank values -- the kept one wins;
            # blue: kept record is blank here, so it will be filled in.
            "differs": len(filled) > 1,
            "will_fill": (not values[0]) and bool(filled),
        })
    return render_template(
        "admin/duplicate_compare.html", donors=donors, keep=keep, rows=rows, stats=stats,
        recent=recent, last_given=last_given,
    )


@bp.route("/donors/duplicates/merge", methods=["POST"])
@login_required
@admin_role_required
def merge_duplicate_group():
    """The Merge button on the compare page: merges every donor in the group
    into one record -- the one the admin ticked "Keep this one" on, which
    defaults to whoever has given the most (see _pick_merge_survivor).

    `donor_ids` says which donors are in the group; `keep_id` (optional)
    says which of them survives. keep_id must be one of those donors, and
    every other donor must share the survivor's phone or email -- this
    route can't be used to merge two unrelated people, or to fold a
    group's history into a record outside it."""
    try:
        ids = sorted({int(x) for x in request.form.getlist("donor_ids")})
    except ValueError:
        abort(400)
    donors = Donor.query.filter(Donor.id.in_(ids)).all() if ids else []
    if len(donors) < 2 or len(donors) != len(ids):
        flash("That group has already changed (a record was merged or removed) -- nothing was merged. "
              "The list below is up to date.")
        return redirect(url_for("admin.duplicate_donors"))

    keep_id = request.form.get("keep_id", type=int)
    keep = next((d for d in donors if d.id == keep_id), None)
    if keep is None:   # not sent, or not one of this group: use the default
        keep = _pick_merge_survivor(donors, _donor_money_stats([d.id for d in donors]))
    others = [d for d in donors if d.id != keep.id]
    if not _share_contact_with(keep, others):
        flash("Those donors don't share a phone number or email, so they were not merged.")
        return redirect(url_for("admin.duplicate_donors"))

    moved = 0
    merged_names = []
    for other in others:
        merged_names.append(f"#{other.id} '{other.full_name}'")
        moved += _absorb_donor(keep, other)
    log_activity(
        "donor_merge", target_type="donor", target_id=keep.id,
        details=f"Merged duplicate donor(s) {', '.join(merged_names)} into '{keep.full_name}' "
                f"({moved} donation(s) reassigned) from the Possible Duplicates page",
    )
    db.session.commit()
    flash(f"Merged {len(others)} record(s) into {keep.full_name}; {moved} donation(s) moved.")
    return redirect(url_for("admin.duplicate_donors"))


def _apply_donations_filters(query):
    """Shared campaign/mode/status/date-range filtering for the Donations
    Log page and its CSV export, kept in one place so the export can never
    drift out of sync with what's actually on screen (it's meant to be
    "everything currently filtered", just without pagination).

    Returns (query, filters) where filters is a dict of the resolved
    values, ready to splice straight into the template context.
    """
    # Defaults to "success" (the historical behaviour every other caller of
    # this route already relies on) but a status=... query param lets staff
    # pull up cancelled donations too, or "all" to see everything mixed
    # together -- otherwise a cancelled donation would just silently vanish
    # from this list with no way to find it again.
    status = request.args.get("status", "success")
    if status != "all":
        query = query.filter_by(status=status)

    campaign_id = request.args.get("campaign_id", type=int)
    if campaign_id:
        query = query.filter_by(campaign_id=campaign_id)

    mode = request.args.get("mode")
    if mode:
        query = query.filter_by(payment_mode=mode)

    associated_with_id = request.args.get("associated_with_id", type=int)
    if associated_with_id:
        query = query.filter_by(associated_with_id=associated_with_id)

    # Free-text search across donor name/phone and every payment reference
    # staff might actually have in hand when someone calls asking about a
    # donation -- the Razorpay order/payment IDs and Order ID column
    # already shown on this page, plus the offline equivalents (cheque
    # number, bank transfer UTR) and the receipt number itself. Same "q"
    # param name and .ilike() pattern as the Donors list search above, so
    # it behaves the same way whichever admin page you're on.
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            Donation.donor.has(Donor.full_name.ilike(like))
            | Donation.donor.has(Donor.phone.ilike(like))
            | Donation.donor.has(Donor.whatsapp_number.ilike(like))
            | Donation.donor.has(Donor.email.ilike(like))
            | Donation.receipt_number.ilike(like)
            | Donation.razorpay_payment_id.ilike(like)
            | Donation.razorpay_order_id.ilike(like)
            | Donation.cheque_number.ilike(like)
            | Donation.bank_transaction_id.ilike(like)
        )

    date_from_raw = request.args.get("date_from") or ""
    date_to_raw = request.args.get("date_to") or ""

    # Quick ranges. The log is overwhelmingly used to answer "what came in
    # recently", and typing two dates for that every time is friction on
    # the most common task -- so a fresh visit lands on the current month
    # rather than the full history.
    #
    # Explicit dates always win: a link carrying date_from/date_to is a
    # deliberate custom range (including one this very form produced), and
    # must not be quietly overridden by a preset.
    date_range = request.args.get("range") or ""
    if date_from_raw or date_to_raw:
        date_range = "custom"
    elif not date_range:
        # No dates and no preset -- the fresh-visit case. Anything wanting
        # the old unbounded behaviour asks for range=all explicitly (see
        # the dashboard's pending/failed links, where an older donation is
        # precisely what staff are looking for).
        date_range = "this_month"

    if date_range not in ("custom", "all"):
        today = datetime.date.today()
        start = end = None
        if date_range == "this_month":
            start, end = today.replace(day=1), today
        elif date_range == "last_month":
            end = today.replace(day=1) - datetime.timedelta(days=1)
            start = end.replace(day=1)
        elif date_range == "last_3_months":
            # Three whole calendar months including this one, not a rolling
            # 90 days -- staff reconcile by month, not by day.
            month, year = today.month - 2, today.year
            if month <= 0:
                month, year = month + 12, year - 1
            start, end = datetime.date(year, month, 1), today
        elif date_range == "this_fy":
            # Indian financial year, 1 April - 31 March: the same boundary
            # receipt numbering and the Form 10BD filing already use.
            fy_start_year = today.year if today.month >= 4 else today.year - 1
            start, end = datetime.date(fy_start_year, 4, 1), today
        else:
            date_range = "all"  # unrecognised value -- don't filter on a guess

        if start:
            date_from_raw, date_to_raw = start.isoformat(), end.isoformat()

    try:
        if date_from_raw:
            date_from = datetime.datetime.strptime(date_from_raw, "%Y-%m-%d")
            query = query.filter(Donation.donation_date >= date_from)
        if date_to_raw:
            date_to = datetime.datetime.strptime(date_to_raw, "%Y-%m-%d")
            # donation_date carries a real time-of-day for online donations
            # (see below), so a plain <= comparison against midnight of the
            # "to" date would silently exclude every online donation made
            # later that same day. Push the upper bound to the start of the
            # next day instead.
            query = query.filter(Donation.donation_date < date_to + datetime.timedelta(days=1))
    except ValueError:
        date_from_raw = date_to_raw = ""

    return query, {
        "status": status, "campaign_id": campaign_id, "mode": mode,
        "associated_with_id": associated_with_id, "q": q,
        "date_from": date_from_raw, "date_to": date_to_raw,
        "date_range": date_range,
    }


# Column-header sorting for the Donations Log. Sort key is a plain column
# name ("amount") for ascending, or the same name prefixed with "-" for
# descending ("-amount") -- mirrors the convention already used by
# Django/DRF-style APIs so it reads naturally in a URL. Donor/Campaign
# sort by the related table's name rather than the foreign key id, which
# needs a join.
_DONATIONS_SORT_COLUMNS = {"date", "donor", "campaign", "amount", "status"}


def _sorted_donations_query(query, sort_key):
    descending = sort_key.startswith("-")
    key = sort_key[1:] if descending else sort_key

    if key not in _DONATIONS_SORT_COLUMNS:
        # Unrecognised/typo'd sort param -- fall back to the historical
        # default rather than erroring the page out.
        key, descending = "date", True

    if key == "donor":
        query = query.join(Donor, Donation.donor_id == Donor.id)
        column = Donor.full_name
    elif key == "campaign":
        query = query.join(Campaign, Donation.campaign_id == Campaign.id)
        column = Campaign.name
    elif key == "amount":
        column = Donation.amount
    elif key == "status":
        column = Donation.status
    else:
        column = Donation.donation_date

    query = query.order_by(column.desc() if descending else column.asc())
    resolved_sort = ("-" if descending else "") + key
    return query, resolved_sort


@bp.route("/donations")
@login_required
def donations():
    query, filters = _apply_donations_filters(Donation.query)
    query, sort = _sorted_donations_query(query, request.args.get("sort", "-date"))
    page = request.args.get("page", 1, type=int)
    pagination = query.paginate(page=page, per_page=DONATIONS_PER_PAGE, error_out=False)
    campaigns = Campaign.query.order_by(Campaign.name).all()
    associated_withs = AssociatedWith.query.order_by(AssociatedWith.display_order, AssociatedWith.name).all()

    # Cancelled donations on this page only -- a manual wa.me link for the
    # cancellation notice, same copy-paste/wa.me pattern as the BACE
    # Pending List (see whatsapp_utils.cancellation_whatsapp_link for why
    # this can't just be sent automatically like the receipt is).
    from whatsapp_utils import cancellation_whatsapp_link
    cancellation_wa_links = {
        d.id: cancellation_whatsapp_link(d, d.donor, _org_cfg())
        for d in pagination.items if d.status == "cancelled"
    }

    return render_template(
        "admin/donations.html", donations=pagination.items, pagination=pagination, campaigns=campaigns,
        associated_withs=associated_withs, sort=sort, cancellation_wa_links=cancellation_wa_links, **filters,
    )


@bp.route("/donations/<int:donation_id>/cancel", methods=["POST"])
@login_required
@admin_role_required
def cancel_donation(donation_id):
    """Cancels a donation/receipt rather than deleting it. Sets status to
    "cancelled" instead of a separate boolean flag so it's automatically
    excluded from every existing money-total query, export, and report
    that already filters on status == "success" (dashboard totals, donor
    totals, campaign totals, Form 10BD/collections exports, lapsed-donor
    list) -- with zero changes needed at any of those call sites.

    The receipt PDF itself is never touched -- receipts are immutable once
    issued in this system. The /receipt/<id> download route already
    refuses to serve non-"success" donations, so a cancelled receipt just
    becomes undownloadable rather than being altered or reissued.

    The donor is notified in the background by email and the approved
    Airtel WhatsApp cancellation template when their contact/configuration
    supports it. A manual wa.me link remains available on the Donations
    page as a fallback.
    """
    donation = Donation.query.get_or_404(donation_id)
    if donation.status == "cancelled":
        flash("That donation is already cancelled.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))
    if donation.status != "success":
        flash("Only successful donations can be cancelled.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    reason = (request.form.get("cancellation_reason") or "").strip()[:300]
    if not reason:
        flash("Please give a reason for cancelling this donation.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    removed_rent_count, unlink_error = _unlink_bace_rent_payments_for_donation(
        donation, "cancel this donation",
    )
    if unlink_error:
        flash(unlink_error)
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    donation.status = "cancelled"
    donation.cancelled_at = datetime.datetime.utcnow()
    donation.cancelled_by = current_user.username
    donation.cancellation_reason = reason
    log_activity(
        "donation_cancel", target_type="donation", target_id=donation.id,
        details=f"Cancelled donation {donation.receipt_number or ('#' + str(donation.id))} (Rs. {donation.amount}) -- reason: {reason}",
    )
    db.session.commit()

    # Best-effort, same pattern as the resend-receipt notification in
    # reassign_donation_campaign below: never let a slow/failing email
    # provider hold up the admin's request, and run it inline (not on a
    # thread) under TESTING so tests can assert on it deterministically.
    app = current_app._get_current_object()
    if app.config.get("TESTING"):
        _send_cancellation_notifications_background(app, donation.id)
    else:
        threading.Thread(
            target=_send_cancellation_notifications_background,
            args=(app, donation.id), daemon=True,
        ).start()

    rent_note = (
        f" Removed {removed_rent_count} linked BACE rent payment(s)."
        if removed_rent_count else ""
    )
    flash(
        f"Donation {donation.receipt_number or ('#' + str(donation.id))} has been cancelled.{rent_note} "
        "Sending email and WhatsApp notices now when the donor has those contacts configured."
    )
    return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))


@bp.route("/donations/<int:donation_id>/restore", methods=["POST"])
@login_required
@admin_role_required
def restore_donation(donation_id):
    """Undoes an accidental cancellation -- restores status to "success"
    and clears the cancellation fields. The donation reappears in every
    total/export it had been excluded from, and its receipt becomes
    downloadable again."""
    donation = Donation.query.get_or_404(donation_id)
    if donation.status != "cancelled":
        flash("That donation isn't cancelled.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    donation.status = "success"
    donation.cancelled_at = None
    donation.cancelled_by = None
    donation.cancellation_reason = None
    log_activity(
        "donation_restore", target_type="donation", target_id=donation.id,
        details=f"Restored donation {donation.receipt_number or ('#' + str(donation.id))} (Rs. {donation.amount})",
    )
    db.session.commit()

    if donation.campaign and donation.campaign.name == "BACE Contribution" and donation.bace_property_id:
        try:
            bace_matching.record_matched_donation(donation)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Auto-recording BACE rent payment failed on restore for donation id=%s", donation.id,
            )

    flash(f"Donation {donation.receipt_number or ('#' + str(donation.id))} has been restored.")
    return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))


@bp.route("/donations/<int:donation_id>/finalize-pending", methods=["POST"])
@login_required
@admin_role_required
def finalize_pending_donation(donation_id):
    """Manually finalizes an online donation stuck in "pending" even though
    the donor's money was actually deducted -- covers the rare case where
    the webhook never fired (misconfigured, down, or the request never made
    it through) *and* the donor's browser never got a chance to report back
    either (tab/app closed right after paying, connection dropped). Without
    this there was no way to issue that donor a receipt short of a direct
    database edit.

    Requires the actual Razorpay Payment ID (starts "pay_...", found on the
    Razorpay Dashboard -> Payments, searchable by amount/phone/time) typed
    in by staff -- this isn't a "trust the donor" override, it's staff
    confirming against Razorpay's own records that the payment genuinely
    went through before a receipt gets issued for it.
    """
    donation = Donation.query.get_or_404(donation_id)
    if donation.payment_mode != "online" or donation.status != "pending":
        flash("This action only applies to a still-pending online donation.")
        return redirect(url_for("admin.donations"))

    payment_id = (request.form.get("razorpay_payment_id") or "").strip()
    if not payment_id:
        flash("Enter the Razorpay Payment ID (from the Razorpay Dashboard -> Payments) to confirm this payment actually went through.")
        return redirect(url_for("admin.donations"))

    donation.razorpay_payment_id = payment_id
    _finalize_success(donation)
    log_activity(
        "donation_manual_finalize", target_type="donation", target_id=donation.id,
        details=f"Manually finalized pending donation as paid (Payment ID {payment_id}), receipt {donation.receipt_number}",
    )
    db.session.commit()

    flash(f"Donation marked as paid -- receipt {donation.receipt_number} generated and sent.")
    return redirect(url_for("admin.donations"))


@bp.route("/donations/<int:donation_id>/generate-receipt", methods=["POST"])
@login_required
@admin_role_required
def generate_missing_receipt(donation_id):
    """One-off backfill for a successful donation that has no receipt
    number yet -- the case this exists for is a Dhoti Kurta Contribution
    (or anything else marked Campaign.suppress_receipt) made before this
    behavior existed, back when suppress_receipt meant no receipt was
    issued at all rather than just not delivered. Reuses
    public._finalize_success, which is idempotent (a no-op if the
    donation already has a receipt_number) and already does exactly what
    a backfill needs: issue a real number, generate the PDF, and -- for a
    suppress_receipt campaign -- skip the email/WhatsApp send. That last
    part matters here specifically: a payment from days or weeks ago
    suddenly emailing a receipt out of the blue would be more surprising
    than helpful, so the same rule that applies to a fresh contribution
    applies to a backfilled one.
    """
    donation = Donation.query.get_or_404(donation_id)
    if donation.status != "success":
        flash("Only a successful donation can have a receipt generated.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))
    if donation.receipt_number:
        flash(f"This donation already has receipt {donation.receipt_number}.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    if not _finalize_success(donation):
        flash("Couldn't generate a receipt for this donation -- please try again.", "danger")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    log_activity(
        "donation_generate_receipt", target_type="donation", target_id=donation.id,
        details=f"Generated receipt {donation.receipt_number} for a donation that had none (Rs. {donation.amount})",
    )
    flash(f"Receipt {donation.receipt_number} generated.")
    return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))


@bp.route("/donations/<int:donation_id>/resend-receipt", methods=["POST"])
@login_required
def resend_receipt(donation_id):
    """Re-triggers receipt email and WhatsApp delivery for an existing
    successful donation on demand."""
    donation = Donation.query.get_or_404(donation_id)
    next_url = (request.form.get("next") or "").strip()
    if not next_url.startswith("/admin/"):
        next_url = url_for("admin.donor_detail", donor_id=donation.donor_id)

    if donation.status != "success" or not donation.receipt_number:
        flash("Only a successful donation with a generated receipt can be resent.")
        return redirect(next_url)

    pdf_bytes = donation.receipt_pdf
    if not pdf_bytes:
        try:
            pdf_bytes = generate_receipt_pdf(donation, donation.donor, donation.campaign, _org_cfg())
            donation.receipt_pdf = pdf_bytes
            db.session.commit()
        except Exception:
            current_app.logger.exception("Failed to regenerate receipt PDF for donation %s", donation.id)
            flash("Couldn't generate the receipt PDF to resend.", "danger")
            return redirect(next_url)

    app_obj = current_app._get_current_object()
    if app_obj.config.get("TESTING"):
        _send_receipt_notifications_background(app_obj, donation.id, pdf_bytes)
    else:
        threading.Thread(
            target=_send_receipt_notifications_background,
            args=(app_obj, donation.id, pdf_bytes),
            daemon=True,
        ).start()

    log_activity(
        "donation_resend_receipt", target_type="donation", target_id=donation.id,
        details=f"Resent receipt {donation.receipt_number} to {donation.donor.full_name}",
    )
    db.session.commit()
    flash(f"Receipt {donation.receipt_number} queued for delivery to {donation.donor.full_name} via email/WhatsApp.")
    return redirect(next_url)


def _validated_id_from_form(form, key, model, label):
    """Same idea as public.py's _validated_fk_id, but for the admin
    manual-donation form (werkzeug form data, and flash+redirect instead of
    a JSON error response on failure)."""
    raw = form.get(key)
    if not raw:
        return None, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, f"Invalid {label}."
    if not model.query.get(value):
        return None, f"Invalid {label}."
    return value, None


_CENTER_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_RESERVED_CENTER_SLUGS = {"admin", "api", "donate", "pc", "receipt", "webhooks", "healthz", "static"}


def _valid_center_slug(slug):
    return bool(_CENTER_SLUG_RE.fullmatch(slug or "")) and slug not in _RESERVED_CENTER_SLUGS


def _offline_donation_form_context():
    """Dropdown data the Single Entry tab needs -- shared between
    manual_donation() and bulk_import_donations() since both routes can
    render the merged offline_donation.html page (Single Entry + Bulk
    Upload live on one page/one nav tab now)."""
    preaching_centers = PreachingCenter.query.order_by(
        PreachingCenter.is_active.desc(), PreachingCenter.name
    ).all()
    # Do not create/commit a campaign while rendering a GET request.  A
    # normal form view must stay read-only: an avoidable database write here
    # can block behind a receipt-counter transaction and leave the sole web
    # worker unavailable.  Fetch every center-purpose link in one query as
    # well, instead of asking the dynamic relationship once per center.
    purpose_ids_by_center = defaultdict(list)
    for center_id, purpose_id in db.session.query(
        PreachingCenterPurpose.preaching_center_id,
        PreachingCenterPurpose.live_to_give_purpose_id,
    ).filter(
        PreachingCenterPurpose.preaching_center_id.in_([center.id for center in preaching_centers])
        if preaching_centers else False
    ):
        purpose_ids_by_center[center_id].append(purpose_id)
    return {
        "campaigns": Campaign.query.filter_by(is_active=True).order_by(Campaign.name).all(),
        "bace_properties": BaceProperty.query.filter_by(is_active=True).order_by(BaceProperty.name).all(),
        "festivals": Festival.query.filter_by(is_active=True).order_by(Festival.name).all(),
        "seva_types": SevaType.query.filter_by(is_active=True).order_by(SevaType.name).all(),
        "live_to_give_purposes": LiveToGivePurpose.query.filter_by(is_active=True).order_by(LiveToGivePurpose.name).all(),
        "courses": Course.query.filter_by(is_active=True).order_by(Course.name).all(),
        "associated_withs": AssociatedWith.query.filter_by(is_active=True)
            .order_by(AssociatedWith.display_order, AssociatedWith.name).all(),
        "preaching_centers": preaching_centers,
        # The counter form shares the global purpose catalogue, but a center
        # may expose only a subset.  Send the mapping to the browser so an
        # operator is never offered a purpose that the server must reject.
        "preaching_center_purpose_ids": dict(purpose_ids_by_center),
        "selected_preaching_center_id": request.args.get("preaching_center_id", type=int),
        # now_ist(), not datetime.date.today() -- see the same fix applied
        # throughout this file for "today"-as-server-clock bugs. This one
        # only sets the Donation Date field's default value (staff can
        # still change it), but during the ~5.5 IST hours a day where the
        # server's UTC clock hasn't rolled over yet, the un-fixed version
        # would default the field to yesterday's date.
        "today": now_ist().date(),
    }


@bp.route("/donations/<int:donation_id>/reassign-campaign", methods=["GET", "POST"])
@login_required
@admin_role_required
def reassign_donation_campaign(donation_id):
    """Corrects which campaign a donation is filed under -- the general
    fix for the specific case this was built for: a BACE resident who
    donated through Live To Give by mistake instead of BACE Contribution.

    Not just a field update. Campaign controls 80G eligibility
    (Donation.effective_is_80g) and what prints on the receipt PDF's
    Purpose line (see pdf_utils.generate_receipt_pdf -- BACE Contribution
    always reads "BACE Contribution" there, Live To Give shows the
    specific purpose picked), and a receipt is stored as the literal PDF
    that was issued, never regenerated on demand. So a donation already
    filed wrong almost certainly already has a receipt that's now wrong
    in two ways. This corrects both: the receipt regenerates in place,
    under the *same* receipt number (this fixes an existing receipt, it
    doesn't issue a new one), reflecting the corrected campaign/purpose/
    80G status, with an optional resend to the donor.

    Restricted to status == "success": a pending/failed/cancelled
    donation either has no receipt yet or has one frozen by cancellation,
    neither of which this needs to touch."""
    donation = Donation.query.get_or_404(donation_id)
    if donation.status != "success":
        flash("Only a successful donation can have its campaign reassigned.")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    if request.method == "POST":
        campaign_id, error = _validated_id_from_form(request.form, "campaign_id", Campaign, "campaign")
        if not error and not campaign_id:
            error = "Please choose a campaign."
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        new_campaign = Campaign.query.get(campaign_id)

        bace_property_id, error = _validated_id_from_form(request.form, "bace_property_id", BaceProperty, "BACE property")
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        festival_id, error = _validated_id_from_form(request.form, "festival_id", Festival, "festival")
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        seva_type_id, error = _validated_id_from_form(request.form, "seva_type_id", SevaType, "seva type")
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        live_to_give_purpose_id, error = _validated_id_from_form(
            request.form, "live_to_give_purpose_id", LiveToGivePurpose, "donation purpose"
        )
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        course_id, error = _validated_id_from_form(
            request.form, "course_id", Course, "course"
        )
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        preaching_center_id, error = _validated_id_from_form(
            request.form, "preaching_center_id", PreachingCenter, "preaching center"
        )
        if error:
            flash(error)
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))

        if new_campaign.name == "BACE Contribution" and not bace_property_id:
            flash("Please choose which BACE property this donation is for.")
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        if new_campaign.name == "Festivals" and not festival_id:
            flash("Please choose which festival this donation is for.")
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        if new_campaign.name == "Course Fees" and not course_id:
            flash("Please choose which course this payment is for.")
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        if new_campaign.name == "Preaching Center" and not preaching_center_id:
            flash("Please choose which preaching center this donation is for.")
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        if preaching_center_id and new_campaign.name == "Live To Give":
            new_campaign = _preaching_center_campaign(create=True)

        receipt_type = request.form.get("receipt_type")
        if receipt_type == "80g":
            is_80g_requested = True
        elif receipt_type == "non80g":
            is_80g_requested = False
        else:
            is_80g_requested = None

        has_purpose_and_receipt_type = new_campaign.name in ("Live To Give", "Preaching Center")

        # Same hard rule manual_donation enforces -- a purpose's own 80G
        # eligibility can't be overridden by picking "80g" here.
        if has_purpose_and_receipt_type and live_to_give_purpose_id and is_80g_requested:
            purpose = LiveToGivePurpose.query.get(live_to_give_purpose_id)
            if purpose and not purpose.is_80g:
                flash(
                    f"'{purpose.name}' isn't 80G-eligible -- select \"No\" for the 80G receipt "
                    "question, or a different purpose."
                )
                return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))

        old_campaign_name = donation.campaign.name
        old_receipt_number = donation.receipt_number
        old_is_80g = donation.effective_is_80g

        removed_rent_count = 0
        if old_campaign_name == "BACE Contribution" and new_campaign.name != "BACE Contribution":
            removed_rent_count, unlink_error = _unlink_bace_rent_payments_for_donation(
                donation, "reassign this donation out of BACE Contribution",
            )
            if unlink_error:
                flash(unlink_error, "danger")
                return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))

        # The *_id columns, not the relationship objects. donation was
        # already read for old_is_80g above -- effective_is_80g touches
        # donation.live_to_give_purpose, which SQLAlchemy caches on the
        # instance once loaded. Setting the *_id column directly still
        # keeps that cache correctly in sync (SQLAlchemy correlates a
        # many-to-one relationship attribute to its own FK column
        # automatically); assigning a relationship *object* instead
        # doesn't give the same guarantee, and a donation moved off Live
        # To Give was caught keeping a stale .live_to_give_purpose object
        # -- effective_is_80g crashed dereferencing it a few lines below.
        donation.campaign_id = new_campaign.id
        donation.bace_property_id = (
            bace_property_id if new_campaign.name == "BACE Contribution" else None
        )
        if new_campaign.name != "BACE Contribution":
            donation.bace_student_id = None
        donation.festival_id = festival_id if new_campaign.name == "Festivals" else None
        donation.seva_type_id = seva_type_id if new_campaign.name == "Festivals" else None
        donation.live_to_give_purpose_id = (
            live_to_give_purpose_id if has_purpose_and_receipt_type else None
        )
        donation.course_id = (
            course_id if new_campaign.name == "Course Fees" else None
        )
        donation.is_80g_requested = is_80g_requested if has_purpose_and_receipt_type else None
        center = PreachingCenter.query.get(preaching_center_id) if preaching_center_id else None
        donation.preaching_center_id = center.id if center else None
        donation.preaching_center_name = center.name if center else None

        new_is_80g = donation.effective_is_80g

        try:
            pdf_bytes = generate_receipt_pdf(donation, donation.donor, new_campaign, _org_cfg())
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Receipt regeneration failed while reassigning donation %s", donation.id
            )
            flash("Couldn't regenerate the receipt for the new campaign -- nothing was changed. Please try again.", "danger")
            return redirect(url_for("admin.reassign_donation_campaign", donation_id=donation_id))
        donation.receipt_pdf = pdf_bytes

        detail = (
            f"Reassigned donation #{donation.id} (receipt {old_receipt_number}) from "
            f"'{old_campaign_name}' ({'80G' if old_is_80g else 'Non-80G'}) to "
            f"'{new_campaign.name}' ({'80G' if new_is_80g else 'Non-80G'})"
        )
        log_activity("donation_reassign_campaign", "donation", donation.id, detail)
        db.session.commit()

        if new_campaign.name == "BACE Contribution" and donation.bace_property_id:
            try:
                bace_matching.record_matched_donation(donation)
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "Auto-recording BACE rent payment failed on reassign for donation id=%s", donation.id,
                )

        if request.form.get("resend_receipt") == "yes":
            app = current_app._get_current_object()
            if app.config.get("TESTING"):
                _send_receipt_notifications_background(app, donation.id, pdf_bytes)
            else:
                threading.Thread(
                    target=_send_receipt_notifications_background,
                    args=(app, donation.id, pdf_bytes), daemon=True,
                ).start()

        rent_note = (
            f" Removed {removed_rent_count} linked BACE rent payment(s)."
            if removed_rent_count else ""
        )
        flash(f"Donation reassigned to '{new_campaign.name}'. Receipt {old_receipt_number} regenerated to match.{rent_note}")
        return redirect(url_for("admin.donor_detail", donor_id=donation.donor_id))

    return render_template(
        "admin/reassign_campaign.html", donation=donation,
        **_offline_donation_form_context(),
    )


# Column widths taken directly from the Donor model (models.py) -- kept
# here as a single source of truth for the offline-donation entry points,
# so a value that's too long for its column never reaches the database as
# an unhandled sqlalchemy.exc.DataError (which, mid-transaction, can leave
# the DB session broken for whatever happens next in the same request).
# The single-entry form's Address/City/State/Remarks fields have no
# client-side maxlength, and CSV import rows are entirely unvalidated
# free text, so this is the actual line of defence, not a formality.
_DONOR_FIELD_LIMITS = {"full_name": 200, "email": 200, "pan": 10, "address": 400, "city": 100, "state": 100, "pincode": 10}
_MAX_DONATION_AMOUNT = Decimal("9999999999.99")  # Donation.amount is numeric(12,2)


def _parse_donation_amount(raw, label="Amount"):
    """Parse a monetary amount safely for every offline-entry path.

    ``float`` accepts values such as ``NaN`` and ``Infinity``.  Those are
    not amounts, but otherwise make it as far as receipt generation or a
    PostgreSQL numeric conversion, where they can leave an operator with a
    dropped request.  Use Decimal and enforce the actual database range
    before any donor/receipt work begins.
    """
    try:
        amount = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None, f"{label} must be a valid number."
    if not amount.is_finite():
        return None, f"{label} must be a valid number."
    if amount <= 0:
        return None, f"{label} must be greater than zero."
    if amount > _MAX_DONATION_AMOUNT:
        return None, f"{label} is too large."
    return amount.quantize(Decimal("0.01")), None


def _sanitize_donor_data(data):
    """Builds the plain dict find_or_create_donor()/Donor(...) expect,
    trimmed and clipped to each field's real column width. `data` can be
    a werkzeug form (single-entry POST) or a CSV row dict (bulk import) --
    either way, only .get() is used, so both work identically here."""
    out = {
        key: (data.get(key) or "").strip()
        for key in ("full_name", "email", "pan", "address", "city", "state", "pincode")
    }
    for key, limit in _DONOR_FIELD_LIMITS.items():
        out[key] = out[key][:limit]
    # Not length-clipped: normalize_phone() (called inside
    # find_or_create_donor) reduces these to a bounded 10-digit string,
    # and is_valid_phone() has already rejected anything malformed before
    # this function is ever called.
    out["phone"] = data.get("phone")
    out["whatsapp_number"] = data.get("whatsapp_number")
    return out


class _UploadReadError(Exception):
    """The upload couldn't be read at all. Carries a message meant for the
    person who uploaded it, not a stack trace."""


class _UploadedTable:
    """Rows from an uploaded .csv or .xlsx, in one shape.

    Presents the same surface the importers already used from
    csv.DictReader -- `.fieldnames` and iteration yielding dicts -- so
    reading a spreadsheet is a change of source, not a change to four
    import routines.
    """

    def __init__(self, fieldnames, rows):
        self.fieldnames = fieldnames
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)


def _excel_cell_to_text(value):
    """One spreadsheet cell as the string an importer expects.

    This is where the value of accepting .xlsx actually lands. In a CSV
    everything has already been flattened to text by whatever wrote it,
    and the damage is done: a date has become 01/08/2026 with no record of
    which number was the month, 1100 has become "1,100", and a phone
    number has become 9.87654e+09. In an .xlsx the cell still knows what
    it is, so a date arrives as a date and is written back out in the
    canonical form with nothing guessed.
    """
    if value is None:
        return ""
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime.date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        # Excel stores every number as a float, so an amount of 1100 and a
        # phone number both arrive as 1100.0 / 9876543210.0. Render whole
        # numbers without the ".0" -- a phone number ending in ".0" fails
        # validation, and str() on a large float would reach for
        # scientific notation, which is exactly the mangling this is
        # meant to avoid.
        if value == int(value):
            return str(int(value))
        return repr(value)
    return str(value).strip()


def _table_from_upload(file):
    """Rows from an uploaded .csv or .xlsx file.

    CSV is read into memory and decoded rather than wrapping the raw
    stream in io.TextIOWrapper. Werkzeug hands uploads over as a
    SpooledTemporaryFile, which does not implement readable() before
    Python 3.11 -- TextIOWrapper requires it, so the wrap raises
    AttributeError and the route reports the file as unreadable.
    Production runs 3.12 and never saw it; every CSV import was silently
    broken on older local Pythons, which is where they get tried first.

    Decoding with errors="replace" rather than strict: a single stray byte
    from a spreadsheet export shouldn't make a whole file unreadable, and
    the per-row validation will flag anything that actually matters.

    These are staff-uploaded imports of at most a few thousand rows, so
    reading them into memory is not a concern either way.
    """
    raw = file.read()
    if not isinstance(raw, bytes):
        raw = (raw or "").encode("utf-8")

    # .xlsx is a zip archive, so it always starts "PK". Sniffing the
    # content rather than trusting the extension: a file saved as
    # "donations.csv" from Excel's xlsx format is a real mistake people
    # make, and it produces binary gibberish through the CSV path.
    looks_like_xlsx = raw[:2] == b"PK"
    named_xlsx = (file.filename or "").lower().endswith((".xlsx", ".xlsm"))

    # Old-format .xls is an OLE2 compound document, not a zip, and openpyxl
    # can't read it. Worth naming: through the CSV path it decodes to
    # binary noise and the operator is told their file is missing every
    # required column, which sends them looking in the wrong place.
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise _UploadReadError(
            "That's an older Excel .xls file, which can't be read directly. Open it in "
            "Excel and use Save As to make it an .xlsx (or a CSV), then upload that."
        )

    if looks_like_xlsx or named_xlsx:
        if not looks_like_xlsx:
            raise _UploadReadError(
                "That file is named like an Excel workbook but isn't one. Re-save it "
                "from Excel as .xlsx, or export it as CSV."
            )
        return _table_from_xlsx(raw)

    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    return _UploadedTable(list(reader.fieldnames or []), list(reader))


def _table_from_xlsx(raw):
    """Rows from an .xlsx workbook: first sheet, first row as headers."""
    try:
        import openpyxl
    except ImportError:
        raise _UploadReadError(
            "Excel (.xlsx) uploads need the openpyxl package, which isn't installed "
            "here. Run `pip install -r requirements.txt`, or save the file as CSV "
            "and upload that instead."
        )

    try:
        workbook = openpyxl.load_workbook(
            io.BytesIO(raw), data_only=True, read_only=True)
    except Exception:
        raise _UploadReadError(
            "That Excel file couldn't be opened. If it's an older .xls, open it in "
            "Excel and save as .xlsx, or export it as CSV."
        )

    try:
        sheet = workbook.worksheets[0]
        rows = sheet.iter_rows(values_only=True)

        headers = None
        for row in rows:
            values = [_excel_cell_to_text(v) for v in row]
            if any(v for v in values):  # skip blank leading rows
                headers = [v.strip() for v in values]
                break
        if not headers:
            raise _UploadReadError("That Excel file has no column headings in it.")

        # Trailing blank columns are what Excel leaves behind after
        # someone deletes a column, and an unnamed header would collide in
        # the row dict.
        keep = [i for i, h in enumerate(headers) if h]
        headers = [headers[i] for i in keep]

        parsed = []
        for row in rows:
            values = [_excel_cell_to_text(v) for v in row]
            if not any(v for v in values):
                continue  # blank row -- Excel files are full of them
            parsed.append({
                headers[n]: (values[i] if i < len(values) else "")
                for n, i in enumerate(keep)
            })
        return _UploadedTable(headers, parsed)
    finally:
        workbook.close()


def _normalize_camp_text(value):
    """Trim and collapse internal whitespace on a camp or batch name.

    Camp/batch are plain text and reports group by the exact string, so
    "Utkarsha  2026 " and "Utkarsha 2026" would otherwise be two separate
    camps in every total. This can only fix whitespace -- a real
    misspelling still splits the total until the rows are edited -- but
    whitespace is far and away the most common way a pasted or exported
    value differs from a typed one, and it costs nothing to rule out.

    Case is deliberately left alone: camp names carry meaningful
    capitalisation ("BACE", "IYF") that title-casing would mangle.
    """
    if not value:
        return None
    return " ".join(str(value).split())[:150] or None


IYF_CAMP_CAMPAIGN_NAME = "IYF Camps"


def _iyf_camp_campaign(create=True):
    """The campaign every camp collection is recorded against.

    Donation.campaign_id is required, and camp money is its own stream --
    filing it under an existing campaign would corrupt that campaign's
    totals. Created on first use rather than needing a setup step, and
    is_80g=False per the rule that camp collections aren't 80G-eligible.

    `create=False` returns None instead of creating it, and exists for the
    bulk import's preview: this function commits, so a dry run that called
    it was writing a Campaign row to the database while telling the
    operator nothing had been saved. Harmless in itself -- the row is
    identical to the one a real import would make -- but "nothing has been
    saved" has to be true, or it isn't worth saying.
    """
    campaign = Campaign.query.filter_by(name=IYF_CAMP_CAMPAIGN_NAME).first()
    if campaign is None and create:
        campaign = Campaign(
            name=IYF_CAMP_CAMPAIGN_NAME,
            description="Donations collected from students at IYF camps.",
            is_80g=False,
        )
        db.session.add(campaign)
        db.session.commit()
    return campaign


def _known_batch_names():
    """Batch names already in use, for the entry form's picker.

    Batches stay free text -- they're per-camp, short-lived, and there are
    far too many to be worth maintaining as records. Offering the ones
    already used is enough to keep spelling consistent in practice.
    """
    return sorted(
        b for (b,) in db.session.query(Donation.batch_name)
        .filter(Donation.batch_name.isnot(None)).distinct().all() if b
    )


def _resolve_camp_name(raw):
    """Match a camp name from an import against the Camp list.

    Case- and whitespace-insensitive, returning the camp's own spelling so
    that's what lands on the donation. A Zoho export writing "utkarsha
    2026" therefore files under "Utkarsha 2026" rather than starting a
    second camp that differs only in case.

    Returns None if there's no such camp. Deliberately does not create one:
    the point of a managed list is that an unrecognised name is a typo to
    be caught, not a new camp to be silently invented.

    Matches inactive camps too -- retiring a camp shouldn't break an import
    of donations that were collected while it was running.
    """
    cleaned = _normalize_camp_text(raw)
    if not cleaned:
        return None
    camp = Camp.query.filter(func.lower(Camp.name) == cleaned.lower()).first()
    return camp.name if camp else None


def _payment_reference_error(payment_mode, cheque_number=None, bank_transaction_id=None):
    """Every payment except cash has to arrive with its reference.

    Cash is the only mode with nothing to reference -- it happened at the
    counter and the receipt is the record. Everything else already exists
    in someone else's system (a bank statement, a cheque, Razorpay, Zoho),
    and the reference is the only way to match this donation to it when
    the two are reconciled. Recorded without one, the row is unverifiable
    forever, and nobody goes back to fill it in.

    Returns an error string, or None if the entry is acceptable.

    Either field satisfies it. The camp form collects a cheque's reference
    as bank_transaction_id (it has no separate cheque-number field), so
    requiring the mode's "own" field would reject entries that do carry a
    reference.
    """
    mode = (payment_mode or "").strip().lower()
    if mode == "cash":
        return None
    if (cheque_number or "").strip() or (bank_transaction_id or "").strip():
        return None
    if mode == "cheque":
        return (
            "A cheque donation needs its cheque number -- it's what ties this "
            "receipt to the cheque when it clears."
        )
    label = {
        "bank_transfer": "A bank transfer needs its UTR / transaction ID",
        "online": "An online payment needs its transaction / payment ID",
    }.get(mode, f"A {mode.replace('_', ' ') or 'non-cash'} donation needs its reference")
    return (
        f"{label} -- it's the only way to match this donation to the payment "
        "later. Only cash can be recorded without a reference."
    )


def _create_offline_donation(
    *, donor_data, campaign, amount, payment_mode, donation_date, recorded_by,
    bace_property_id=None, festival_id=None, seva_type_id=None, live_to_give_purpose_id=None,
    course_id=None, associated_with_id=None, preaching_center_id=None,
    is_80g_requested=None, cheque_number=None, cheque_bank_name=None, bank_transaction_id=None,
    remarks=None, send_notifications=True, camp_name=None, batch_name=None,
):
    """The one shared path every offline donation -- single-entry form or
    a bulk CSV row -- goes through once its own field-by-field validation
    has already passed. Used to be two near-identical copies of this
    logic (one in manual_donation(), one in bulk_import_donations()),
    which is exactly how the two drifted out of sync before: bulk import
    truncated `remarks` to fit its DB column, the single-entry form
    didn't. One implementation now, used by both.

    Three stages, each safe to fail on its own:
      1. Find/create the donor + create the Donation row + issue a real
         receipt number, in one DB transaction. If *anything* in this
         stage raises -- a bad value the earlier validation missed, a
         transient DB error, whatever -- it's caught, the transaction is
         rolled back, and nothing is left half-written. This stage used
         to be completely unguarded in manual_donation(), which meant any
         exception here propagated straight out of the view function.
      2. Generate the receipt PDF and store it on the (already-committed)
         donation. A failure here no longer loses the donation record or
         its receipt number -- it's reported back as `pdf_ok: False` so
         the caller can say so, rather than crashing.
      3. Kick off the background email/WhatsApp notification thread
         (never inline -- see the comment at the call site below for why).

    Returns a dict:
      {"ok": False, "error": "..."} -- nothing was saved, stage 1 failed.
      {"ok": True, "donor": Donor, "donation": Donation,
       "receipt_number": str, "pdf_ok": bool} -- stage 1 always
      succeeded if "ok" is True; "pdf_ok" says whether stages 2/3 did too.
    """
    amount, amount_error = _parse_donation_amount(amount)
    if amount_error:
        return {"ok": False, "error": amount_error}

    reference_error = _payment_reference_error(payment_mode, cheque_number, bank_transaction_id)
    if reference_error:
        # Checked before find_or_create_donor, so a rejected row doesn't
        # leave a new donor behind for a donation that was never created.
        #
        # Enforced here rather than in each caller because here is the one
        # place all four offline entry points meet: the single-entry form,
        # the bulk CSV import, IYF camp single entry and IYF camp bulk. A
        # rule written into the forms would have to be remembered four
        # times, and again by the fifth form somebody adds.
        #
        # import_legacy_donations builds its Donation rows directly and so
        # isn't subject to this -- deliberately. It backfills records from
        # before this system, whose references were never captured: of the
        # ~6,000 rows staged for go-live, 3,509 have none. Requiring one
        # there would reject the temple's own history in order to enforce a
        # rule about how payments are recorded from now on.
        return {"ok": False, "error": reference_error}

    try:
        donor = find_or_create_donor(_sanitize_donor_data(donor_data))
        center = PreachingCenter.query.get(preaching_center_id) if preaching_center_id else None
        if center is not None:
            campaign = _preaching_center_campaign(create=True)

        donation = Donation(
            donor_id=donor.id,
            campaign_id=campaign.id,
            amount=amount,
            payment_mode=payment_mode,
            status="success",
            donation_date=donation_date,
            bace_property_id=bace_property_id,
            festival_id=festival_id,
            seva_type_id=seva_type_id,
            live_to_give_purpose_id=live_to_give_purpose_id,
            course_id=course_id,
            associated_with_id=associated_with_id,
            preaching_center_id=center.id if center else None,
            preaching_center_name=center.name if center else None,
            is_80g_requested=is_80g_requested,
            cheque_number=(cheque_number or "").strip()[:50] or None,
            cheque_bank_name=(cheque_bank_name or "").strip()[:150] or None,
            bank_transaction_id=(bank_transaction_id or "").strip()[:100] or None,
            camp_name=_normalize_camp_text(camp_name),
            batch_name=_normalize_camp_text(batch_name),
            remarks=(remarks or "").strip()[:300] or None,
            recorded_by=recorded_by,
        )
        db.session.add(donation)
        db.session.flush()

        receipt_number, fy = ReceiptCounter.next_receipt_number(donation.effective_is_80g, donation_date)
        donation.receipt_number = receipt_number
        donation.financial_year = fy
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception(
            "Failed to create offline donation (campaign_id=%s, amount=%s, recorded_by=%s)",
            campaign.id, amount, recorded_by,
        )
        return {"ok": False, "error": f"Couldn't save the donation ({exc}). Nothing was recorded -- please try again."}

    if campaign.name == "BACE Contribution" and donation.bace_property_id:
        # If this donor's phone/email already matches exactly one BACE
        # Students roster entry, this donation's own rent payment is
        # recorded right now -- see bace_matching.py's module docstring.
        # Best-effort: a failure here must never lose the donation record
        # or its receipt, which are already safely committed above.
        try:
            bace_matching.record_matched_donation(donation)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Auto-recording BACE rent payment failed for donation id=%s", donation.id,
            )

    result = {"ok": True, "donor": donor, "donation": donation, "receipt_number": receipt_number, "pdf_ok": True}

    try:
        pdf_bytes = generate_receipt_pdf(donation, donor, campaign, _org_cfg())
        donation.receipt_pdf = pdf_bytes
        db.session.commit()
        db.session.expire(donation, ["receipt_pdf"])
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Receipt PDF generation failed for donation id=%s (receipt %s) -- donation record was saved, "
            "PDF/notifications were not.", donation.id, receipt_number,
        )
        result["pdf_ok"] = False
        return result

    if campaign.suppress_receipt:
        # Dhoti Kurta Contribution (and anything else marked this way): the
        # receipt number and PDF above were issued exactly like any other
        # donation -- that's what makes this usable for internal
        # accounting. What's suppressed is the *proactive* send: no email,
        # no WhatsApp goes out on its own. The donor can still view/
        # download it themselves the normal way (donate_success.html,
        # donor portal, admin) -- see public._may_download_receipt's
        # docstring. Overriding the parameter here, rather than requiring
        # every caller to remember to pass send_notifications=False for
        # this campaign, keeps the rule in one place.
        send_notifications = False

    if send_notifications:
        # Backgrounded, not sent inline -- same reasoning as public.py's
        # _finalize_success(): a slow/hanging SMTP connection or WhatsApp
        # API call stacked on top of PDF generation can blow past
        # gunicorn's worker timeout, which kills the whole worker mid-
        # response (a dropped connection in the browser, no clean error,
        # nothing in the logs) rather than a normal exception. The
        # receipt is already saved either way by this point.
        try:
            app = current_app._get_current_object()
            if app.config.get("TESTING"):
                _send_receipt_notifications_background(app, donation.id, pdf_bytes)
            else:
                threading.Thread(
                    target=_send_receipt_notifications_background, args=(app, donation.id, pdf_bytes), daemon=True
                ).start()
        except Exception:
            current_app.logger.exception(
                "Failed to start receipt notification thread for donation id=%s (receipt %s).",
                donation.id, receipt_number,
            )

    return result


@bp.route("/donations/manual", methods=["GET", "POST"])
@login_required
def manual_donation():
    if request.method == "POST":
        form = request.form
        raw_pc_id = form.get("preaching_center_id", type=int)

        def _back():
            if raw_pc_id:
                return redirect(url_for("admin.manual_donation", preaching_center_id=raw_pc_id))
            return redirect(url_for("admin.manual_donation"))

        try:
            campaign_id = int(form["campaign_id"])
        except (KeyError, TypeError, ValueError):
            flash("Please choose a campaign and enter a valid amount.")
            return _back()
        campaign = Campaign.query.get(campaign_id)
        if campaign is None:
            flash("That campaign no longer exists -- please choose another.")
            return _back()
        amount, amount_error = _parse_donation_amount(form.get("amount"))
        if amount_error:
            flash(amount_error)
            return _back()

        pan = (form.get("pan") or "").strip()
        if pan and not is_valid_pan(pan):
            flash("That PAN doesn't look right. It should be 10 characters like ABCDE1234F.")
            return _back()

        if not is_valid_phone(form.get("phone")):
            flash("That phone number doesn't look right. Please enter a 10-digit mobile number, or a foreign number starting with + and country code.")
            return _back()
        if not is_valid_phone(form.get("whatsapp_number")):
            flash("That WhatsApp number doesn't look right. Please enter a 10-digit mobile number, or a foreign number starting with + and country code.")
            return _back()

        high_value_error = high_value_pan_address_error(amount, pan, form.get("address"))
        if high_value_error:
            flash(high_value_error)
            return _back()

        bace_property_id, error = _validated_id_from_form(form, "bace_property_id", BaceProperty, "BACE property")
        if error:
            flash(error)
            return _back()
        festival_id, error = _validated_id_from_form(form, "festival_id", Festival, "festival")
        if error:
            flash(error)
            return _back()
        seva_type_id, error = _validated_id_from_form(form, "seva_type_id", SevaType, "seva type")
        if error:
            flash(error)
            return _back()
        live_to_give_purpose_id, error = _validated_id_from_form(
            form, "live_to_give_purpose_id", LiveToGivePurpose, "donation purpose"
        )
        if error:
            flash(error)
            return _back()
        course_id, error = _validated_id_from_form(
            form, "course_id", Course, "course"
        )
        if error:
            flash(error)
            return _back()
        associated_with_id, error = _validated_id_from_form(
            form, "associated_with_id", AssociatedWith, "associated-with option"
        )
        if error:
            flash(error)
            return _back()
        preaching_center_id, error = _validated_id_from_form(
            form, "preaching_center_id", PreachingCenter, "preaching center"
        )
        if error:
            flash(error)
            return _back()

        center = PreachingCenter.query.get(preaching_center_id) if preaching_center_id else None
        if center and not center.is_active:
            flash("That preaching center is inactive and cannot receive a new donation.")
            return _back()

        if campaign.name == "Preaching Center" and not preaching_center_id:
            flash("Please choose which preaching center this donation is for.")
            return _back()

        if center and campaign.name not in ("Live To Give", "Preaching Center"):
            flash("Preaching-center donations must use the Preaching Center campaign.")
            return _back()

        if center:
            if not live_to_give_purpose_id:
                flash("Please choose a donation purpose for this preaching center.")
                return _back()
            if not PreachingCenterPurpose.query.filter_by(
                preaching_center_id=center.id,
                live_to_give_purpose_id=live_to_give_purpose_id,
            ).first():
                flash("That purpose is not available for the selected preaching center.")
                return _back()
            campaign = _preaching_center_campaign(create=True)

        receipt_type = form.get("receipt_type")
        if receipt_type == "80g":
            is_80g_requested = True
        elif receipt_type == "non80g":
            is_80g_requested = False
        else:
            is_80g_requested = None

        # A center collection has a purpose with its own 80G eligibility.
        # Do not fall back to the campaign default just because the counter
        # operator leaves the radio buttons untouched.
        if center and is_80g_requested is None:
            is_80g_requested = False

        # Same hard rule as the public form -- a purpose's own 80G
        # eligibility (LiveToGivePurpose.is_80g) can't be overridden by
        # picking "80g" here. Donation.effective_is_80g would silently
        # correct it anyway, but catching it here means staff find out
        # immediately instead of a receipt quietly coming out Non-80G.
        if live_to_give_purpose_id and is_80g_requested:
            purpose = LiveToGivePurpose.query.get(live_to_give_purpose_id)
            if purpose and not purpose.is_80g:
                flash(f"'{purpose.name}' isn't 80G-eligible -- select \"No\" for the 80G receipt question, or a different purpose.")
                return _back()
            if not pan:
                flash("A PAN is required for an 80G receipt. Enter the donor's PAN, or select Non-80G.")
                return _back()

        # Offline payment reference details. Still captured whichever mode
        # is selected -- a cheque number typed in and then the mode changed
        # back to Cash shouldn't block submission, it just goes unused.
        # What is enforced (in _create_offline_donation, so every entry
        # point gets it) is the other direction: any mode except cash must
        # arrive with a reference in one of these fields.
        cheque_number = form.get("cheque_number")
        cheque_bank_name = form.get("cheque_bank_name")
        bank_transaction_id = form.get("bank_transaction_id")

        donation_date_str = form.get("donation_date")
        try:
            donation_date = (
                datetime.datetime.strptime(donation_date_str, "%Y-%m-%d")
                if donation_date_str
                else datetime.datetime.utcnow()
            )
        except ValueError:
            flash("That donation date doesn't look right.")
            return _back()

        result = _create_offline_donation(
            donor_data=form,
            campaign=campaign,
            amount=amount,
            payment_mode=form.get("payment_mode", "cash"),
            donation_date=donation_date,
            recorded_by=current_user.username,
            bace_property_id=bace_property_id,
            festival_id=festival_id,
            seva_type_id=seva_type_id,
            live_to_give_purpose_id=live_to_give_purpose_id,
            course_id=course_id,
            associated_with_id=associated_with_id,
            preaching_center_id=preaching_center_id,
            is_80g_requested=is_80g_requested,
            cheque_number=cheque_number,
            cheque_bank_name=cheque_bank_name,
            bank_transaction_id=bank_transaction_id,
            remarks=form.get("remarks"),
        )
        if not result["ok"]:
            flash(result["error"], "danger")
            return _back()

        if result["receipt_number"] is None:
            # Defensive fallback only -- _create_offline_donation always
            # issues a real receipt_number on success now (suppress_receipt
            # campaigns included; see its docstring), so this shouldn't be
            # reachable in practice.
            flash("Contribution recorded. No receipt is issued for this contribution type.")
        elif result["pdf_ok"] and campaign.suppress_receipt:
            flash(
                f"Contribution recorded. Receipt {result['receipt_number']} generated for internal "
                f"records -- not sent to the contributor (this campaign is configured not to deliver "
                f"receipts)."
            )
        elif result["pdf_ok"]:
            flash(f"Donation recorded. Receipt {result['receipt_number']} generated.")
        else:
            flash(
                f"Donation recorded with receipt {result['receipt_number']}, but generating the PDF failed. "
                f"Check the donor's record and regenerate the receipt if needed.", "warning",
            )
        if form.get("keep_open") == "1":
            redirect_kwargs = {"success_id": result["donation"].id}
            if preaching_center_id:
                redirect_kwargs["preaching_center_id"] = preaching_center_id
            return redirect(url_for("admin.manual_donation", **redirect_kwargs))
        return redirect(url_for("admin.donor_detail", donor_id=result["donor"].id, just_recorded=result["donation"].id))

    active_tab = "bulk" if request.args.get("tab") == "bulk" else "single"
    success_donation = None
    success_id = request.args.get("success_id", type=int)
    if success_id:
        success_donation = Donation.query.get(success_id)
    return render_template(
        "admin/offline_donation.html", active_tab=active_tab,
        success_donation=success_donation,
        bulk_results=None, bulk_created=None, bulk_skipped=None,
        **_offline_donation_form_context(),
    )


# Columns the demo file offers and the importer reads. Only the first five
# are mandatory per row -- everything else is optional and left blank/None
# if not supplied.
BULK_IMPORT_REQUIRED_COLUMNS = ["full_name", "campaign_name", "amount", "payment_mode", "donation_date"]
BULK_IMPORT_COLUMNS = [
    "full_name", "phone", "whatsapp_number", "email", "pan", "address", "city", "state", "pincode",
    "campaign_name", "amount", "payment_mode", "donation_date",
    "cheque_number", "cheque_bank_name", "bank_transaction_id",
    "receipt_type", "bace_property_name", "festival_name", "seva_type_name", "live_to_give_purpose_name",
    "associated_with_name", "preaching_center_name",
    "remarks",
]
BULK_IMPORT_DEMO_ROWS = [
    {
        "full_name": "Ramesh Kumar", "phone": "9876543210", "whatsapp_number": "", "email": "ramesh@example.com",
        "pan": "ABCDE1234F", "address": "12 MG Road", "city": "Delhi", "state": "Delhi", "pincode": "110001",
        "campaign_name": "General Donations", "amount": "1100", "payment_mode": "cash",
        "donation_date": "2026-04-15", "cheque_number": "", "cheque_bank_name": "", "bank_transaction_id": "",
        "receipt_type": "", "bace_property_name": "", "festival_name": "", "seva_type_name": "",
        "live_to_give_purpose_name": "", "associated_with_name": "IYF Dwarka Temple Preaching",
        "preaching_center_name": "",
        "remarks": "Monthly seva",
    },
    {
        "full_name": "Sita Devi", "phone": "9123456780", "whatsapp_number": "", "email": "",
        "pan": "", "address": "", "city": "", "state": "", "pincode": "",
        "campaign_name": "Temple Construction", "amount": "5000", "payment_mode": "cheque",
        "donation_date": "2026-04-20", "cheque_number": "123456", "cheque_bank_name": "HDFC Bank",
        "bank_transaction_id": "", "receipt_type": "", "bace_property_name": "", "festival_name": "",
        "seva_type_name": "", "live_to_give_purpose_name": "", "associated_with_name": "",
        "preaching_center_name": "",
        "remarks": "",
    },
    {
        "full_name": "Amit Sharma", "phone": "", "whatsapp_number": "9988776655", "email": "amit@example.com",
        "pan": "FGHIJ5678K", "address": "", "city": "", "state": "", "pincode": "",
        "campaign_name": "Live To Give", "amount": "2100", "payment_mode": "bank_transfer",
        "donation_date": "2026-04-22", "cheque_number": "", "cheque_bank_name": "",
        "bank_transaction_id": "UTR2026042212345", "receipt_type": "80g", "bace_property_name": "",
        "festival_name": "", "seva_type_name": "",
        "live_to_give_purpose_name": "Temple Construction (मंदिर निर्माण के लिए)",
        "associated_with_name": "", "preaching_center_name": "",
        "remarks": "",
    },
]


@bp.route("/donations/bulk-import/demo.csv")
@login_required
@admin_role_required
def bulk_import_demo_csv():
    """A ready-to-edit template CSV -- every column the importer understands,
    header row plus a few example rows covering cash/cheque/bank transfer
    and an 80G Live To Give donation."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=BULK_IMPORT_COLUMNS)
    writer.writeheader()
    writer.writerows(BULK_IMPORT_DEMO_ROWS)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=offline_donations_demo.csv"},
    )


@bp.route("/donations/bulk-import/demo.xlsx")
@login_required
@admin_role_required
def bulk_import_demo_xlsx():
    """The same template as an Excel workbook -- see _demo_workbook."""
    return _demo_workbook(
        BULK_IMPORT_COLUMNS, BULK_IMPORT_DEMO_ROWS, "offline_donations_demo.xlsx")


# Columns whose cell *type* matters when the template is opened in Excel.
# A CSV template can't carry this: Excel decides for itself what each
# column is on open, and its guesses are the source of most import
# trouble. Handing out a real workbook is the only way to fix the types
# up front, which is the whole reason .xlsx uploads are worth having.
_DEMO_DATE_COLUMNS = {
    "donation_date", "dob", "father_dob", "mother_dob", "wife_dob",
    "marriage_anniversary",
}
_DEMO_NUMBER_COLUMNS = {"amount"}
# Forced to Text. Excel turns a phone number into a float and renders it
# as 9.87654e+09; it strips the leading zero off a pincode; and a PAN or a
# reference that happens to look numeric gets the same treatment.
_DEMO_TEXT_COLUMNS = {
    "phone", "whatsapp_number", "pan", "pincode", "cheque_number",
    "bank_transaction_id", "receipt_number",
}


def _demo_workbook(columns, rows, filename):
    """The same template as the demo CSV, as a real .xlsx.

    Dates are written as dates and the text columns are formatted as text,
    so a file filled in from this one arrives with nothing to guess at --
    which is the point of uploading a workbook rather than an export of
    one.
    """
    try:
        import openpyxl
    except ImportError:
        abort(503, "Excel templates need openpyxl -- run pip install -r requirements.txt")

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Import"
    sheet.append(list(columns))
    for cell in sheet[1]:
        cell.font = openpyxl.styles.Font(bold=True)

    for row in rows:
        values = []
        for column in columns:
            value = row.get(column, "")
            if column in _DEMO_DATE_COLUMNS and value:
                try:
                    value = datetime.datetime.strptime(value, "%Y-%m-%d").date()
                except (TypeError, ValueError):
                    pass  # leave whatever the demo row had; it's an example
            elif column in _DEMO_NUMBER_COLUMNS and value:
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    pass
            values.append(value)
        sheet.append(values)

    for index, column in enumerate(columns, start=1):
        letter = openpyxl.utils.get_column_letter(index)
        sheet.column_dimensions[letter].width = max(12, min(len(column) + 4, 30))
        if column in _DEMO_TEXT_COLUMNS:
            number_format = "@"
        elif column in _DEMO_DATE_COLUMNS:
            number_format = "yyyy-mm-dd"
        else:
            continue
        # Set on the column, so it also governs the rows someone types in
        # underneath the examples -- which is where their real data goes.
        #
        # Deliberately not a loop over the first N rows setting each cell:
        # that materialises N blank rows into the file, and the workbook
        # then opens claiming two thousand rows of nothing.
        sheet.column_dimensions[letter].number_format = number_format
        for row_index in range(2, len(rows) + 2):
            sheet.cell(row=row_index, column=index).number_format = number_format

    sheet.freeze_panes = "A2"

    buf = io.BytesIO()
    workbook.save(buf)
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _lookup_by_name(items_by_lower_name, raw_name, label, row_errors):
    """Case-insensitive name lookup for an optional bulk-import column
    (BACE property / festival / seva type / Live To Give purpose). Blank
    input is fine (returns None, no error) -- a name that doesn't match
    anything is treated as a row error rather than silently ignored, so a
    typo doesn't quietly drop data instead of failing loudly."""
    name = (raw_name or "").strip()
    if not name:
        return None
    match = items_by_lower_name.get(name.lower())
    if not match:
        row_errors.append(f"{label} '{name}' not found")
        return None
    return match.id


def _parse_admin_date(raw, default):
    """One YYYY-MM-DD query param -> a date, falling back to `default`
    (with a flash) on anything blank or unparseable. Shared by
    zoho_reconcile's from/to fields rather than duplicated."""
    raw = (raw or "").strip()
    if not raw:
        return default
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        flash(f"'{raw}' isn't a valid date (expected YYYY-MM-DD) -- showing today instead.")
        return default


@bp.route("/donations/zoho-reconcile")
@login_required
@admin_role_required
def zoho_reconcile():
    """Captured Razorpay payments in a date range that still have no
    Donation behind them -- the checklist to work from before uploading
    that period's Zoho Forms report export through Import Zoho Report.

    Deliberately read-only and Zoho-API-free: it's the same Razorpay-only
    scan the daily report already runs (unreconciled_razorpay_payments),
    so there's no per-form Zoho call on page load and no timeout/502 risk
    the way the earlier diagnostics page had.
    """
    today = now_ist().date()
    from_date = _parse_admin_date(request.args.get("from"), today)
    to_date = _parse_admin_date(request.args.get("to"), today)
    if from_date > to_date:
        flash("The 'from' date was after the 'till' date -- swapped them.")
        from_date, to_date = to_date, from_date

    from public import unreconciled_razorpay_payments
    payments, error = unreconciled_razorpay_payments(
        current_app.config, from_date=from_date, to_date=to_date,
    )

    if request.args.get("export") == "csv" and payments:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Payment ID", "Amount (Rs)", "Contact", "Email", "Time (IST)", "Source", "Source Ref", "Ignored"])
        for p in payments:
            writer.writerow(csv_safe_row([
                p.get("payment_id") or "",
                f"{p.get('amount', 0):.2f}",
                p.get("contact") or "",
                p.get("email") or "",
                p["created_at"].strftime("%Y-%m-%d %H:%M") if p.get("created_at") else "",
                p.get("source") or "",
                p.get("source_ref") or "",
                "yes" if p.get("ignored") else "no",
            ]))
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment;filename=Zoho_Reconcile_{from_date.isoformat()}_to_{to_date.isoformat()}.csv"},
        )

    return render_template(
        "admin/zoho_reconcile.html",
        payments=payments, error=error, from_date=from_date, to_date=to_date, today=today,
        razorpay_enabled=bool(current_app.config.get("RAZORPAY_ENABLED")),
    )


@bp.route("/donations/import-zoho", methods=["GET", "POST"])
@login_required
@admin_role_required
def import_zoho_report():
    """Turns a Zoho Forms report export into donations and receipts.

    Why this exists, given there is already a Zoho webhook: the webhook
    fires once, at submission time, before the donor pays, so it carries
    no transaction ID -- and the follow-up call Zoho promises frequently
    never arrives. It also has to be configured per form, and four of the
    six forms taking money in September 2026 never were, so their
    donations were invisible here entirely.

    A Zoho *report export* has none of those problems. It carries the
    Payment Transaction ID alongside the donor's details, covers every
    form whether or not anyone configured a webhook, and reaches back
    through history rather than only forward. Export the report, drop it
    here, and the rows that represent real captured payments become real
    receipts.

    The rules are the ones every earlier failure put in place, and they
    are deliberately unchanged:

      * Razorpay decides whether money arrived. Zoho's own Payment Status
        is ignored for that purpose -- production had entries reading
        "Completed" for payments that were not captured, and "Processing"
        for payments that were.
      * A row needs a genuine pay_... id AND Razorpay confirming capture.
        Rows with neither (a cash registration, an abandoned form) are
        skipped as ordinary, not flagged as errors.
      * Already-recorded payments are matched on razorpay_payment_id and
        bank_transaction_id both, so re-uploading an overlapping export --
        which is the normal way to use this -- cannot produce a second
        receipt for one payment. Uploading the same file twice is safe.
      * One bad row is reported and skipped; it never aborts the file.

    Preview first. It validates and reports row by row while writing
    nothing, the same dry run the offline bulk import offers, because
    importing issues real receipt numbers from a shared sequence and can
    email donors -- neither easily taken back.
    """
    campaigns = Campaign.query.order_by(Campaign.name).all()

    if request.method == "GET":
        return render_template(
            "admin/import_zoho_report.html", campaigns=campaigns, results=None,
        )

    file = request.files.get("report_file")
    if not file or not file.filename:
        flash("Please choose the Zoho report export to upload.")
        return redirect(url_for("admin.import_zoho_report"))

    campaign_id, error = _validated_id_from_form(request.form, "campaign_id", Campaign, "campaign")
    if error or not campaign_id:
        flash(error or "Please choose which campaign these registrations belong to.")
        return redirect(url_for("admin.import_zoho_report"))
    campaign = Campaign.query.get(campaign_id)

    preview = request.form.get("action") == "preview"
    send_notifications = request.form.get("send_notifications") == "yes"

    try:
        rows = _table_from_upload(file)
    except Exception as exc:
        flash(f"Couldn't read that file: {exc}")
        return redirect(url_for("admin.import_zoho_report"))

    if not rows:
        flash("That file has no rows in it.")
        return redirect(url_for("admin.import_zoho_report"))

    from public import _create_zoho_donation, _zoho_payment_is_captured
    import zoho_sync

    results = []
    created = skipped = 0

    for index, row in enumerate(rows, start=2):  # 2 = first row under the header
        name = zoho_sync.donor_name(row) or "(no name)"
        payment_id, order_id = zoho_sync.payment_ids(row)

        if not payment_id:
            # A cash registration, or someone who filled the form and never
            # paid. Ordinary, and the commonest kind of row in these
            # exports -- reported so the counts add up, not as a problem.
            results.append((index, name, "No payment on this row -- skipped"))
            skipped += 1
            continue

        existing = Donation.query.filter(db.or_(
            Donation.razorpay_payment_id == payment_id,
            Donation.bank_transaction_id == payment_id,
        )).first()
        if existing:
            results.append((
                index, name,
                f"Already recorded -- receipt {existing.receipt_number or '(none)'}",
            ))
            skipped += 1
            continue

        captured, verify_error = _zoho_payment_is_captured(payment_id)
        if verify_error:
            results.append((index, name, f"Couldn't check {payment_id} with Razorpay: {verify_error}"))
            skipped += 1
            continue
        if not captured:
            results.append((index, name, f"Razorpay doesn't report {payment_id} as captured -- skipped"))
            skipped += 1
            continue

        payload = zoho_sync.entry_payload(row)
        try:
            float(payload.get("amount"))
        except (TypeError, ValueError):
            results.append((index, name, f"{payment_id} is captured but the row has no usable amount"))
            skipped += 1
            continue

        if preview:
            results.append((
                index, name,
                f"Would import Rs. {float(payload['amount']):,.2f} · {campaign.name} · {payment_id}",
            ))
            created += 1
            continue

        try:
            donation, create_error = _create_zoho_donation(
                payload, campaign, payment_id, order_id,
                send_notifications=send_notifications,
            )
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Zoho report import failed on row %s", index)
            results.append((index, name, f"Failed: {exc}"))
            skipped += 1
            continue

        if create_error:
            body, _status = create_error
            results.append((index, name, f"Skipped: {body.get('error')}"))
            skipped += 1
            continue

        results.append((index, name, f"Imported · receipt {donation.receipt_number}"))
        created += 1

    if preview:
        flash(f"Preview only -- nothing has been saved. {created} row(s) would be imported, {skipped} skipped.")
    else:
        log_activity(
            "zoho_report_imported", "campaign", campaign.id,
            f"{created} donation(s) imported from a Zoho report export for {campaign.name}, {skipped} skipped",
        )
        db.session.commit()
        flash(f"Zoho report import finished: {created} donation(s) created, {skipped} skipped.")

    return render_template(
        "admin/import_zoho_report.html", campaigns=campaigns, results=results,
        created=created, skipped=skipped, preview=preview, campaign=campaign,
    )


@bp.route("/donations/bulk-import", methods=["GET", "POST"])
@login_required
@admin_role_required
def bulk_import_donations():
    """Bulk-logs offline donations (cash/cheque/bank transfer) from an
    uploaded CSV -- the same underlying steps as the single-entry "Log
    Offline Donation" form (manual_donation), just looped over many rows.
    Each successful row gets everything an individual manual donation
    gets: a donor record (matched/created via the same find_or_create_donor
    PAN->phone->email dedup used everywhere else), a real receipt number
    from the shared ReceiptCounter sequence, and a generated receipt PDF
    stored on the donation -- so cancellation, exports, statements, and
    Form 10BD all treat imported rows identically to hand-entered ones.

    Rows are validated and processed independently -- one bad row (unknown
    campaign, invalid PAN, malformed date, ...) is skipped with a reason
    rather than failing the whole file. Nothing is committed for a row
    until it passes every check.

    Email/WhatsApp receipt notifications are opt-in per import (default
    off): bulk imports are usually historical/backlog entries, and a donor
    who gave three months ago typically shouldn't get a receipt "just
    arriving" today.
    """
    if request.method == "GET":
        # Single Entry and Bulk Upload live on one merged page/nav tab now
        # (offline_donation.html, served by manual_donation()) -- this
        # route still owns the actual upload processing (POST below), but
        # a direct GET here just lands on that page with Bulk selected.
        return redirect(url_for("admin.manual_donation", tab="bulk"))

    file = request.files.get("csv_file")
    if not file or not file.filename:
        flash("Please choose a CSV file to upload.")
        return redirect(url_for("admin.manual_donation", tab="bulk"))

    send_notifications = request.form.get("send_notifications") == "yes"

    # Dry run: validate the whole file and report what would happen,
    # writing nothing. An import of a few hundred donations issues real
    # receipt numbers from a shared sequence and can email donors -- it is
    # not something to discover the shape of by running it.
    preview = request.form.get("action") == "preview"

    try:
        reader = _table_from_upload(file)
        fieldnames = {(f or "").strip() for f in (reader.fieldnames or [])}
    except _UploadReadError as exc:
        # Says what's actually wrong with the file. The generic message
        # below used to cover this case too, which told someone whose
        # Excel file needed re-saving to upload a CSV instead.
        flash(str(exc))
        return redirect(url_for("admin.manual_donation", tab="bulk"))
    except Exception:
        flash("Couldn't read that file -- please upload a CSV or Excel (.xlsx) file.")
        return redirect(url_for("admin.manual_donation", tab="bulk"))

    missing = [c for c in BULK_IMPORT_REQUIRED_COLUMNS if c not in fieldnames]
    if missing:
        flash(
            "That CSV is missing required column(s): " + ", ".join(missing)
            + ". Download the demo file below for the full column list."
        )
        return redirect(url_for("admin.manual_donation", tab="bulk"))

    campaigns_by_name = {c.name.strip().lower(): c for c in Campaign.query.all()}
    bace_by_name = {b.name.strip().lower(): b for b in BaceProperty.query.all()}
    festivals_by_name = {f.name.strip().lower(): f for f in Festival.query.all()}
    seva_by_name = {s.name.strip().lower(): s for s in SevaType.query.all()}
    purposes_by_name = {p.name.strip().lower(): p for p in LiveToGivePurpose.query.all()}
    associated_withs_by_name = {a.name.strip().lower(): a for a in AssociatedWith.query.all()}
    preaching_centers_by_name = {c.name.strip().lower(): c for c in PreachingCenter.query.all()}

    results = []
    created = 0
    # Dates where the day-first reading of a D/M/Y value was a guess --
    # reported at the end so the operator can spot-check. See
    # _parse_import_date.
    ambiguous_dates = []

    for line_num, raw_row in enumerate(reader, start=2):  # header is line 1
        row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items() if k}
        row_errors = []

        full_name = row.get("full_name", "")
        if not full_name:
            row_errors.append("full_name is required")

        campaign_name = row.get("campaign_name", "")
        campaign = campaigns_by_name.get(campaign_name.lower()) if campaign_name else None
        if not campaign_name:
            row_errors.append("campaign_name is required")
        elif not campaign:
            row_errors.append(f"campaign '{campaign_name}' not found")

        amount = None
        amount_raw = row.get("amount", "")
        try:
            amount = float(amount_raw)
            if amount <= 0:
                row_errors.append("amount must be greater than 0")
        except ValueError:
            row_errors.append(f"invalid amount '{amount_raw}'")

        payment_mode = (row.get("payment_mode") or "cash").lower()
        # "online" is accepted here for the same reason it's offered on the
        # single-entry form above it: a payment made online but recorded by
        # hand (collected via a separate gateway, or one this system never
        # saw). Kept in step with that dropdown deliberately -- a mode that
        # can be entered one-at-a-time but rejected in bulk would be a
        # confusing thing to discover halfway through an import.
        if payment_mode not in ("cash", "cheque", "bank_transfer", "online"):
            row_errors.append(
                f"payment_mode must be cash, cheque, bank_transfer, or online (got '{payment_mode}')"
            )

        # Tolerates Excel's locale reformatting -- see _parse_import_date.
        # This importer used to accept YYYY-MM-DD and nothing else, while
        # the donor, camp and legacy importers all took the reformatted
        # form, so the same reviewed-in-Excel file imported through three
        # tabs and failed on this one.
        donation_date = _import_datetime(
            row.get("donation_date"), "donation_date", row_errors, ambiguous=ambiguous_dates)

        pan = row.get("pan", "").upper()
        if pan and not is_valid_pan(pan):
            row_errors.append(f"invalid PAN '{pan}'")
        row["pan"] = pan

        if not is_valid_phone(row.get("phone")):
            row_errors.append(f"invalid phone '{row.get('phone')}' (expected a 10-digit mobile number, or + and country code for a foreign number)")
        if not is_valid_phone(row.get("whatsapp_number")):
            row_errors.append(f"invalid whatsapp_number '{row.get('whatsapp_number')}' (expected a 10-digit mobile number, or + and country code for a foreign number)")

        high_value_error = high_value_pan_address_error(amount, pan, row.get("address"))
        if high_value_error:
            row_errors.append(high_value_error)

        bace_property_id = _lookup_by_name(bace_by_name, row.get("bace_property_name"), "BACE property", row_errors)
        festival_id = _lookup_by_name(festivals_by_name, row.get("festival_name"), "festival", row_errors)
        seva_type_id = _lookup_by_name(seva_by_name, row.get("seva_type_name"), "seva type", row_errors)
        live_to_give_purpose_id = _lookup_by_name(
            purposes_by_name, row.get("live_to_give_purpose_name"), "donation purpose", row_errors
        )
        associated_with_id = _lookup_by_name(
            associated_withs_by_name, row.get("associated_with_name"), "associated-with option", row_errors
        )
        preaching_center_id = _lookup_by_name(
            preaching_centers_by_name, row.get("preaching_center_name"), "preaching center", row_errors
        )

        receipt_type = (row.get("receipt_type") or "").lower()
        if receipt_type == "80g":
            is_80g_requested = True
        elif receipt_type == "non80g":
            is_80g_requested = False
        else:
            is_80g_requested = None

        # _create_offline_donation enforces this, but preview has to know
        # about it too: a preview that promises to import a row the real
        # run will skip is worse than no preview.
        reference_error = _payment_reference_error(
            payment_mode, row.get("cheque_number"), row.get("bank_transaction_id"))
        if reference_error:
            row_errors.append(reference_error)

        if row_errors:
            results.append({"line": line_num, "name": full_name or "(blank)", "ok": False, "errors": row_errors})
            continue

        if preview:
            # Everything above is validation and lookups -- nothing has
            # been written. Record what *would* happen and move on.
            results.append({
                "line": line_num, "name": full_name, "ok": True, "preview": True,
                "amount": amount, "campaign": campaign.name,
                "donation_date": donation_date, "payment_mode": payment_mode,
            })
            created += 1
            continue

        # Same shared path manual_donation() uses -- donor find/create +
        # Donation row + receipt number in one transaction (rolled back
        # whole on any failure, so a bad row never leaves a half-written
        # record), then PDF generation and notification-kickoff each
        # guarded separately. Row-level validation above has already
        # ruled out the common mistakes (bad campaign/amount/date/PAN/
        # phone); this call covers whatever that validation doesn't,
        # same as it does for the single-entry form.
        result = _create_offline_donation(
            donor_data=row,
            campaign=campaign,
            amount=amount,
            payment_mode=payment_mode,
            donation_date=donation_date,
            recorded_by=current_user.username,
            bace_property_id=bace_property_id,
            festival_id=festival_id,
            seva_type_id=seva_type_id,
            live_to_give_purpose_id=live_to_give_purpose_id,
            associated_with_id=associated_with_id,
            preaching_center_id=preaching_center_id,
            is_80g_requested=is_80g_requested,
            cheque_number=row.get("cheque_number"),
            cheque_bank_name=row.get("cheque_bank_name"),
            bank_transaction_id=row.get("bank_transaction_id"),
            remarks=row.get("remarks"),
            send_notifications=send_notifications,
        )
        if not result["ok"]:
            results.append({"line": line_num, "name": full_name or "(blank)", "ok": False, "errors": [result["error"]]})
            continue

        row_result = {"line": line_num, "name": full_name, "ok": True, "receipt_number": result["receipt_number"]}
        if not result["pdf_ok"]:
            row_result["pdf_ok"] = False
        results.append(row_result)
        created += 1

    skipped = len(results) - created
    if preview:
        bulk_msg = (
            f"Preview only -- nothing has been saved. {created} row(s) would be "
            f"imported, {skipped} skipped."
        )
    else:
        bulk_msg = f"Bulk import finished: {created} donation(s) created, {skipped} skipped."
    bulk_msg += _ambiguous_date_warning(ambiguous_dates)
    flash(bulk_msg)
    return render_template(
        "admin/offline_donation.html", active_tab="bulk",
        bulk_results=results, bulk_created=created, bulk_skipped=skipped,
        bulk_preview=preview, bulk_summary=_preview_summary(results),
        **_offline_donation_form_context(),
    )


# Same idea as BULK_IMPORT_* above, but for migrating history from before
# this website existed rather than logging new offline donations -- see
# import_legacy_donations() for how the two differ.
LEGACY_IMPORT_REQUIRED_COLUMNS = ["full_name", "campaign_name", "amount", "donation_date"]
LEGACY_IMPORT_COLUMNS = [
    "full_name", "phone", "whatsapp_number", "email", "pan", "address", "city", "state", "pincode",
    "campaign_name", "amount", "payment_mode", "donation_date", "receipt_number", "is_80g_requested",
    "cheque_number", "cheque_bank_name", "bank_transaction_id", "remarks",
]
LEGACY_IMPORT_DEMO_ROWS = [
    {
        "full_name": "Gopal Krishna Das", "phone": "9811122233", "whatsapp_number": "", "email": "gopal@example.com",
        "pan": "ABCDE1234F", "address": "45 Preet Vihar", "city": "Delhi", "state": "Delhi", "pincode": "110092",
        "campaign_name": "Temple Construction", "amount": "11000", "payment_mode": "cash",
        "donation_date": "2023-06-10", "receipt_number": "OLD/2023/00456", "is_80g_requested": "",
        "cheque_number": "", "cheque_bank_name": "", "bank_transaction_id": "", "remarks": "",
    },
    {
        "full_name": "Radha Rani Devi", "phone": "9822233344", "whatsapp_number": "", "email": "",
        "pan": "", "address": "", "city": "", "state": "", "pincode": "",
        "campaign_name": "General Donations", "amount": "2500", "payment_mode": "cheque",
        "donation_date": "2024-01-22", "receipt_number": "OLD/2024/00112", "is_80g_requested": "",
        "cheque_number": "998877", "cheque_bank_name": "SBI", "bank_transaction_id": "", "remarks": "",
    },
    {
        "full_name": "Nitai Chandra", "phone": "", "whatsapp_number": "9933344455", "email": "nitai@example.com",
        "pan": "FGHIJ5678K", "address": "", "city": "", "state": "", "pincode": "",
        "campaign_name": "Annadan", "amount": "7500", "payment_mode": "bank_transfer",
        "donation_date": "2024-11-03", "receipt_number": "", "is_80g_requested": "",
        "cheque_number": "", "cheque_bank_name": "", "bank_transaction_id": "UTR2024110312345", "remarks": "",
    },
    {
        "full_name": "Meera Krishnan", "phone": "9877712345", "whatsapp_number": "", "email": "",
        "pan": "", "address": "", "city": "", "state": "", "pincode": "",
        "campaign_name": "Live To Give", "amount": "1100", "payment_mode": "online",
        "donation_date": "2025-03-14", "receipt_number": "", "is_80g_requested": "no",
        "cheque_number": "", "cheque_bank_name": "", "bank_transaction_id": "pay_ABC123", "remarks": "Food for Life",
    },
]


@bp.route("/donations/import-legacy/demo.csv")
@login_required
@admin_role_required
def import_legacy_demo_csv():
    """Template CSV for migrating pre-website donor/donation history."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=LEGACY_IMPORT_COLUMNS)
    writer.writeheader()
    writer.writerows(LEGACY_IMPORT_DEMO_ROWS)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=legacy_donations_demo.csv"},
    )


@bp.route("/donations/import-legacy/demo.xlsx")
@login_required
@admin_role_required
def import_legacy_demo_xlsx():
    return _demo_workbook(
        LEGACY_IMPORT_COLUMNS, LEGACY_IMPORT_DEMO_ROWS, "legacy_donations_demo.xlsx")


def _create_legacy_donation(
    row, campaign, amount, payment_mode, donation_date, is_80g_requested,
    existing_receipt, generate_pdfs, org_cfg, recorded_by,
):
    """Core of the historical-data import -- shared by the bulk CSV/Excel
    uploader (import_legacy_donations) and the single-entry form
    (import_legacy_donation_single) so the rules that make a legacy row
    different from a normal donation entry can't drift between the two
    entry points, the same reasoning _parse_import_date/_create_offline_donation
    already document elsewhere in this file:
      - `existing_receipt` is kept as the receipt number as-is when given;
        left blank (None) otherwise -- never auto-generated from this
        site's own numbering sequence, which would misrepresent an
        already-issued paper/legacy receipt as one this site issued.
      - No PAN/address enforcement (high_value_pan_address_error) --
        retroactively requiring it on an old external receipt wouldn't
        fix anything real.
      - No donor email/WhatsApp notification is ever sent.
      - PDF generation is opt-in via `generate_pdfs`, and only happens at
        all when there's a receipt_number to print on it.

    Caller has already validated/parsed campaign, amount, payment_mode,
    donation_date, is_80g_requested, and built `row` (a plain dict with
    the donor fields find_or_create_donor() expects, plus
    cheque_number/cheque_bank_name/bank_transaction_id/remarks) --
    _sanitize_donor_data() plus those four extra keys covers it for a
    single-entry form; the bulk loop below builds the equivalent dict
    from a parsed CSV/Excel row.

    Returns {"donor": Donor, "donation": Donation, "receipt_number":
    str|None, "no_pdf_skipped": bool}. Raises on a real DB error
    (duplicate receipt number, etc.) -- callers already wrap this in
    their own try/except."""
    donor = find_or_create_donor(row)

    donation = Donation(
        donor_id=donor.id,
        campaign_id=campaign.id,
        amount=amount,
        payment_mode=payment_mode,
        status="success",
        donation_date=donation_date,
        is_80g_requested=is_80g_requested,
        cheque_number=(row.get("cheque_number") or "")[:50] or None,
        cheque_bank_name=(row.get("cheque_bank_name") or "")[:150] or None,
        bank_transaction_id=(row.get("bank_transaction_id") or "")[:100] or None,
        remarks=(row.get("remarks") or "").strip()[:300] or "Imported from legacy records",
        recorded_by=recorded_by,
    )
    db.session.add(donation)
    db.session.flush()

    # financial_year is always computed from the actual donation date
    # regardless of receipt number -- it's what Form 10BD and every
    # annual report group by.
    donation.financial_year = get_financial_year(donation_date)

    if existing_receipt:
        donation.receipt_number = existing_receipt[:50]
    else:
        # Deliberately NOT auto-generating one from this site's own
        # sequence here -- see this function's docstring.
        donation.receipt_number = None

    no_pdf_skipped = False
    if generate_pdfs and donation.receipt_number:
        donation.receipt_pdf = generate_receipt_pdf(donation, donor, campaign, org_cfg)
    elif generate_pdfs:
        no_pdf_skipped = True

    db.session.commit()
    return {
        "donor": donor, "donation": donation,
        "receipt_number": donation.receipt_number, "no_pdf_skipped": no_pdf_skipped,
    }


@bp.route("/donations/import-legacy", methods=["GET", "POST"])
@login_required
@admin_role_required
def import_legacy_donations():
    """Migrates pre-website donor/donation history whose receipts were
    already issued (on paper, or through whatever system you used before)
    -- this is the web-UI equivalent of import_legacy_data.py, for anyone
    who'd rather upload a file than run a script on the server.

    Differs from "Bulk Import" (bulk_import_donations) in the ways that
    matter for already-issued receipts:
      - `receipt_number` is read from the CSV and kept as-is when given,
        instead of being generated from this site's own numbering
        sequence -- your old receipt numbers stay the numbers of record.
        Leave the column blank on a row to auto-generate one from this
        site's sequence instead (e.g. for old records where the original
        number is lost).
      - No PDF is generated for imported rows by default (the real
        receipt already exists on paper/elsewhere) -- ticking "Generate
        PDF receipts" creates one in this site's own layout for every
        row, which will NOT match whatever the original receipt looked
        like. Donations with no PDF here still show correctly in every
        report, statement, and total; the receipt link on this site just
        won't have a file behind it unless you opt in.
      - Email/WhatsApp receipt notifications are never sent -- these
        donors already received their receipt at the time, so importing
        them now should never trigger a fresh notification.

    Donor de-duplication uses the same PAN -> phone -> email matching as
    everywhere else, so importing won't create duplicates of donors who
    already exist from live donations.
    """
    if request.method == "GET":
        active_tab = "single" if request.args.get("tab") == "single" else "bulk"
        return render_template(
            "admin/import_legacy_donations.html", results=None, active_tab=active_tab,
            campaigns=Campaign.query.order_by(Campaign.name).all(), today=now_ist().date(),
        )

    file = request.files.get("csv_file")
    if not file or not file.filename:
        flash("Please choose a CSV file to upload.")
        return redirect(url_for("admin.import_legacy_donations"))

    generate_pdfs = request.form.get("generate_pdfs") == "yes"
    preview = request.form.get("action") == "preview"  # dry run -- see bulk_import_donations

    try:
        reader = _table_from_upload(file)
        fieldnames = {(f or "").strip() for f in (reader.fieldnames or [])}
    except _UploadReadError as exc:
        # Says what's actually wrong with the file. The generic message
        # below used to cover this case too, which told someone whose
        # Excel file needed re-saving to upload a CSV instead.
        flash(str(exc))
        return redirect(url_for("admin.import_legacy_donations"))
    except Exception:
        flash("Couldn't read that file -- please upload a CSV or Excel (.xlsx) file.")
        return redirect(url_for("admin.import_legacy_donations"))

    missing = [c for c in LEGACY_IMPORT_REQUIRED_COLUMNS if c not in fieldnames]
    if missing:
        flash(
            "That CSV is missing required column(s): " + ", ".join(missing)
            + ". Download the demo file below for the full column list."
        )
        return redirect(url_for("admin.import_legacy_donations"))

    campaigns_by_name = {c.name.strip().lower(): c for c in Campaign.query.all()}
    org_cfg = _org_cfg()
    results = []
    created = 0
    no_receipt_pdf_skipped = 0
    ambiguous_dates = []  # see _parse_import_date

    for line_num, raw_row in enumerate(reader, start=2):  # header is line 1
        row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items() if k}
        row_errors = []

        full_name = row.get("full_name", "")
        if not full_name:
            row_errors.append("full_name is required")

        campaign_name = row.get("campaign_name", "")
        campaign = campaigns_by_name.get(campaign_name.lower()) if campaign_name else None
        if not campaign_name:
            row_errors.append("campaign_name is required")
        elif not campaign:
            row_errors.append(f"campaign '{campaign_name}' not found -- create it first under Admin > Campaigns")

        amount = None
        amount_raw = row.get("amount", "")
        try:
            amount = float(amount_raw)
            if amount <= 0:
                row_errors.append("amount must be greater than 0")
        except ValueError:
            row_errors.append(f"invalid amount '{amount_raw}'")

        payment_mode = (row.get("payment_mode") or "cash").lower()
        if payment_mode not in ("cash", "cheque", "bank_transfer", "online"):
            payment_mode = "cash"  # unrecognised is treated as cash, same as the CLI importer, rather than skipped

        # Was an inline copy of _parse_import_date's fallback. Same rule,
        # one implementation, so the two can't drift.
        donation_date = _import_datetime(
            row.get("donation_date"), "donation_date", row_errors, ambiguous=ambiguous_dates)

        pan = row.get("pan", "").upper()
        if pan and not is_valid_pan(pan):
            row_errors.append(f"invalid PAN '{pan}'")
        row["pan"] = pan

        if not is_valid_phone(row.get("phone")):
            row_errors.append(f"invalid phone '{row.get('phone')}' (expected a 10-digit mobile number, or + and country code for a foreign number)")
        if not is_valid_phone(row.get("whatsapp_number")):
            row_errors.append(f"invalid whatsapp_number '{row.get('whatsapp_number')}' (expected a 10-digit mobile number, or + and country code for a foreign number)")

        # Deliberately NOT enforcing high_value_pan_address_error() here --
        # unlike bulk_import_donations/manual_donation (which issue a real
        # receipt number through this app), legacy-imported rows are
        # historical records for donations whose receipts were already
        # issued under the old system (see existing_receipt below and
        # generate_pdfs handling further down) -- retroactively requiring
        # PAN/address on old external receipts wouldn't fix anything real
        # and would just block digitizing otherwise-valid historical data.

        is_80g_raw = (row.get("is_80g_requested") or "").strip().lower()
        if is_80g_raw in ("yes", "y", "80g", "true", "1"):
            is_80g_requested = True
        elif is_80g_raw in ("no", "n", "non80g", "non-80g", "false", "0"):
            is_80g_requested = False
        elif is_80g_raw:
            row_errors.append(f"is_80g_requested must be yes/no/blank (got '{is_80g_raw}')")
            is_80g_requested = None
        else:
            is_80g_requested = None  # blank -- falls back to the campaign's own default

        existing_receipt = (row.get("receipt_number") or "").strip() or None

        if row_errors:
            results.append({"line": line_num, "name": full_name or "(blank)", "ok": False, "errors": row_errors})
            continue

        if preview:
            results.append({
                "line": line_num, "name": full_name, "ok": True, "preview": True,
                "amount": amount, "campaign": campaign.name,
                "donation_date": donation_date, "payment_mode": payment_mode,
            })
            created += 1
            continue

        try:
            result = _create_legacy_donation(
                row, campaign, amount, payment_mode, donation_date, is_80g_requested,
                existing_receipt, generate_pdfs, org_cfg,
                recorded_by=f"legacy import ({current_user.username})",
            )
            if result["no_pdf_skipped"]:
                no_receipt_pdf_skipped += 1

            results.append({"line": line_num, "name": full_name, "ok": True, "receipt_number": result["receipt_number"]})
            created += 1
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Legacy import failed on row %s", line_num)
            reason = "duplicate receipt number" if "unique" in str(exc).lower() else f"unexpected error ({exc})"
            results.append({
                "line": line_num, "name": full_name or "(blank)", "ok": False,
                "errors": [f"row skipped -- {reason}"],
            })

    skipped = len(results) - created
    if preview:
        flash_msg = (
            f"Preview only -- nothing has been saved. {created} row(s) would be "
            f"imported, {skipped} skipped."
        )
    else:
        flash_msg = f"Legacy import finished: {created} donation(s) imported, {skipped} skipped."
    flash_msg += _ambiguous_date_warning(ambiguous_dates)
    if no_receipt_pdf_skipped:
        flash_msg += (
            f" {no_receipt_pdf_skipped} row(s) had no receipt_number, so no PDF was generated for "
            "them even though 'Generate PDF receipts' was ticked -- add a receipt_pdf later from the "
            "donation's own page if one turns up, or leave it as an on-file donation with no receipt."
        )
    flash(flash_msg)
    return render_template(
        "admin/import_legacy_donations.html", results=results, created=created,
        skipped=skipped, preview=preview, summary=_preview_summary(results),
        active_tab="bulk", campaigns=Campaign.query.order_by(Campaign.name).all(),
        today=now_ist().date(),
    )


@bp.route("/donations/import-legacy/single", methods=["POST"])
@login_required
@admin_role_required
def import_legacy_donation_single():
    """Single-record counterpart to import_legacy_donations()'s CSV/Excel
    uploader -- same historical-import rules (existing_receipt kept as-is,
    no PAN/address enforcement, no donor notification, opt-in PDF), just
    for entering one old record by hand instead of preparing a whole file
    for it. Shares _create_legacy_donation() with the bulk loop so the two
    entry points can't drift, the same reasoning manual_donation() /
    bulk_import_donations() already document for the live-donation side.

    Field-level validation mirrors manual_donation() (PAN/phone format,
    a real campaign, a parseable amount) rather than the bulk loop's
    row_errors list, since there's only one record and redirecting back
    to the Single Entry tab with a flash is simpler than a results table."""
    form = request.form

    full_name = (form.get("full_name") or "").strip()
    if not full_name:
        flash("Full name is required.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))

    try:
        campaign_id = int(form["campaign_id"])
        amount = float(form["amount"])
        if amount <= 0:
            raise ValueError("amount must be greater than 0")
    except (KeyError, TypeError, ValueError):
        flash("Please choose a campaign and enter a valid amount.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))
    campaign = Campaign.query.get(campaign_id)
    if not campaign:
        flash("That campaign no longer exists -- please choose another.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))

    pan = (form.get("pan") or "").strip().upper()
    if pan and not is_valid_pan(pan):
        flash("That PAN doesn't look right. It should be 10 characters like ABCDE1234F.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))

    if not is_valid_phone(form.get("phone")):
        flash("That phone number doesn't look right. Please enter a 10-digit mobile number, or a foreign number starting with + and country code.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))
    if not is_valid_phone(form.get("whatsapp_number")):
        flash("That WhatsApp number doesn't look right. Please enter a 10-digit mobile number, or a foreign number starting with + and country code.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))

    payment_mode = (form.get("payment_mode") or "cash").lower()
    if payment_mode not in ("cash", "cheque", "bank_transfer", "online"):
        payment_mode = "cash"

    donation_date_str = form.get("donation_date")
    try:
        donation_date = datetime.datetime.strptime(donation_date_str, "%Y-%m-%d")
    except (TypeError, ValueError):
        flash("That donation date doesn't look right.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))

    is_80g_raw = (form.get("is_80g_requested") or "").strip().lower()
    if is_80g_raw == "yes":
        is_80g_requested = True
    elif is_80g_raw == "no":
        is_80g_requested = False
    else:
        is_80g_requested = None  # blank -- falls back to the campaign's own default

    existing_receipt = (form.get("receipt_number") or "").strip() or None
    generate_pdfs = form.get("generate_pdfs") == "yes"

    row = _sanitize_donor_data(form)
    row["pan"] = pan
    row["cheque_number"] = form.get("cheque_number")
    row["cheque_bank_name"] = form.get("cheque_bank_name")
    row["bank_transaction_id"] = form.get("bank_transaction_id")
    row["remarks"] = form.get("remarks")

    try:
        result = _create_legacy_donation(
            row, campaign, amount, payment_mode, donation_date, is_80g_requested,
            existing_receipt, generate_pdfs, _org_cfg(),
            recorded_by=f"legacy import ({current_user.username})",
        )
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Single-entry legacy import failed")
        reason = "duplicate receipt number" if "unique" in str(exc).lower() else f"unexpected error ({exc})"
        flash(f"Couldn't save that record -- {reason}.")
        return redirect(url_for("admin.import_legacy_donations", tab="single"))

    if result["receipt_number"]:
        flash(f"Historical donation recorded with receipt {result['receipt_number']}.")
    elif result["no_pdf_skipped"]:
        flash("Historical donation recorded with no receipt number, so no PDF was generated.")
    else:
        flash("Historical donation recorded with no receipt number on file.")
    return redirect(url_for("admin.donor_detail", donor_id=result["donor"].id))


# Donor-only master-data import -- no donation records are created here.
# Distinct from BULK_IMPORT_*/LEGACY_IMPORT_* above (which both import a
# donation transaction per row): this is for uploading/updating the
# contact + relationship + family fields on Donor records directly, e.g.
# a spreadsheet of existing known donors that predates this website.
DONOR_IMPORT_REQUIRED_COLUMNS = ["full_name"]
DONOR_IMPORT_COLUMNS = [
    "full_name", "phone", "whatsapp_number", "email", "pan",
    "address", "city", "state", "pincode",
    "donor_type", "connected_preacher_name", "donation_frequency", "gifts",
    "dob", "father_dob", "mother_dob", "wife_dob", "marriage_anniversary",
    "additional_info",
]
DONOR_IMPORT_DEMO_ROWS = [
    {
        "full_name": "Ramesh Kumar", "phone": "9876543210", "whatsapp_number": "", "email": "ramesh@example.com",
        "pan": "ABCDE1234F", "address": "12 MG Road", "city": "Delhi", "state": "Delhi", "pincode": "110001",
        "donor_type": "iyf", "connected_preacher_name": "", "donation_frequency": "monthly", "gifts": "",
        "dob": "1985-06-12", "father_dob": "", "mother_dob": "", "wife_dob": "", "marriage_anniversary": "",
        "additional_info": "",
    },
    {
        "full_name": "Sita Devi", "phone": "9123456780", "whatsapp_number": "", "email": "",
        "pan": "", "address": "45 Ring Road", "city": "Delhi", "state": "Delhi", "pincode": "110024",
        "donor_type": "live_to_give", "connected_preacher_name": "", "donation_frequency": "quarterly",
        "gifts": "Bhagavad Gita set", "dob": "1978-11-02", "father_dob": "", "mother_dob": "",
        "wife_dob": "", "marriage_anniversary": "2001-02-14", "additional_info": "Prefers WhatsApp contact",
    },
    {
        "full_name": "Amit Sharma", "phone": "", "whatsapp_number": "9988776655", "email": "amit@example.com",
        "pan": "FGHIJ5678K", "address": "", "city": "", "state": "", "pincode": "",
        "donor_type": "iyf", "connected_preacher_name": "", "donation_frequency": "one_time", "gifts": "",
        "dob": "", "father_dob": "", "mother_dob": "", "wife_dob": "", "marriage_anniversary": "",
        "additional_info": "",
    },
]


@bp.route("/donors/import/demo.csv")
@login_required
@admin_role_required
def import_donors_demo_csv():
    """A ready-to-edit template CSV -- every column the donor importer
    understands, header row plus a few example rows. Preacher names are
    left blank in the demo so it imports cleanly out of the box even
    before any Preachers have been added under Admin -> Preachers."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=DONOR_IMPORT_COLUMNS)
    writer.writeheader()
    writer.writerows(DONOR_IMPORT_DEMO_ROWS)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=donor_data_demo.csv"},
    )


@bp.route("/donors/import/demo.xlsx")
@login_required
@admin_role_required
def import_donors_demo_xlsx():
    return _demo_workbook(
        DONOR_IMPORT_COLUMNS, DONOR_IMPORT_DEMO_ROWS, "donor_data_demo.xlsx")


def _parse_import_date(raw, label, row_errors, required=False, ambiguous=None):
    """The one date parser for every CSV importer in this file.

    YYYY-MM-DD is the canonical format (what every demo template uses),
    but a spreadsheet that's been opened and re-saved in Excel or Google
    Sheets for a quick review commonly gets its date cells silently
    reformatted to a locale style first -- 2024-01-22 comes back as
    22/01/2024 or 22/01/24. Nobody notices until the import rejects half
    the file, and the natural next move (retype every date) is worse than
    the problem. So day-first D/M/Y with a 2- or 4-digit year is accepted
    as a fallback.

    `required=True` makes a blank value an error, for the importers where
    the date is a required column. Left False, blank means "leave whatever
    is already on file untouched", which is what the donor importer wants.

    `ambiguous`, if given a list, collects values where the day-first
    reading was a *guess* -- both numbers 12 or under, so 01/08/2026 could
    equally be 1 August or 8 January. Day-first is right for a file
    produced in an Indian locale and wrong for a US one, and on a donation
    the difference can land the receipt in the wrong financial year, which
    then flows into Form 10BD. The caller surfaces the count so the
    operator can spot-check rather than find out at audit.
    """
    raw = (raw or "").strip()
    if not raw:
        if required:
            row_errors.append(f"{label} is required")
        return None

    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        pass

    # Year-first with other separators (2026/08/01) -- some Google Sheets
    # locales write this. Unambiguous, since a 4-digit leading number can
    # only be the year, so it needs no day-first guess.
    m = re.match(r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})$", raw)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})$", raw)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000 if year < 30 else 1900
        try:
            parsed = datetime.date(year, month, day)
        except ValueError:
            parsed = None
        if parsed:
            if ambiguous is not None and day <= 12 and month <= 12:
                ambiguous.append(raw)
            return parsed

    row_errors.append(f"invalid {label} '{raw}' (expected YYYY-MM-DD)")
    return None


def _preview_summary(results):
    """Totals for a dry run: what the file adds up to, so the numbers can
    be checked against the cash book or the bank before anything is
    written. A row count alone doesn't catch an amount column that landed
    a factor of ten out."""
    rows = [r for r in results if r.get("ok") and r.get("preview")]
    if not rows:
        return None
    dates = [r["donation_date"] for r in rows if r.get("donation_date")]
    return {
        "count": len(rows),
        "total": sum(r.get("amount") or 0 for r in rows),
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
        "campaigns": sorted({r["campaign"] for r in rows if r.get("campaign")}),
    }


def _ambiguous_date_warning(ambiguous):
    """Message appended to an import's summary when day-first D/M/Y dates
    were guessed at. Silent when there's nothing to say."""
    if not ambiguous:
        return ""
    sample = ", ".join(sorted(set(ambiguous))[:3])
    return (
        f" Note: {len(ambiguous)} date(s) were written as D/M/Y and read day-first "
        f"(e.g. {sample}). That's correct for a file saved in an Indian locale. If it came "
        "from a US-locale spreadsheet the day and month are swapped -- check those donations "
        "before issuing receipts, since the date decides the financial year."
    )


def _import_datetime(raw, label, row_errors, ambiguous=None):
    """_parse_import_date for the two donation importers, which store a
    datetime and always require the date."""
    parsed = _parse_import_date(raw, label, row_errors, required=True, ambiguous=ambiguous)
    if parsed is None:
        return None
    return datetime.datetime.combine(parsed, datetime.time())


def _resolve_preacher_import(preachers_by_name, raw_name, row_errors):
    """Returns (should_update, preacher_id_or_None) for the
    connected_preacher_name import column. Blank means 'leave the donor's
    existing preacher assignment untouched'; 'none' / 'not assigned' /
    'unassigned' explicitly clears it; anything else must case-insensitively
    match an existing Preacher's name (manage those under Admin -> Preachers
    first) or the row fails."""
    name = (raw_name or "").strip()
    if not name:
        return False, None
    if name.lower() in ("none", "not assigned", "unassigned"):
        return True, None
    match = preachers_by_name.get(name.lower())
    if not match:
        row_errors.append(f"preacher '{name}' not found")
        return False, None
    return True, match.id


@bp.route("/donors/import", methods=["GET", "POST"])
@login_required
@admin_role_required
def import_donors():
    """Bulk-imports/updates donor master data -- contact details plus the
    Donor Type / Connected Preacher / Donation Frequency / family-date
    fields normally filled in one-by-one under Admin -> Donors -> Edit --
    from a CSV. No donation records are created here.

    Existing donors are matched using the same PAN -> phone+name -> email+name
    logic as every other donor-touching form (find_or_create_donor from
    public.py) -- a PAN match is always treated as the same person, while a
    phone/email match additionally requires the name on the row to agree
    with the name already on file (a shared family phone number shouldn't
    let one row overwrite a different family member's details). A genuine
    match updates that donor's fields following the "new value wins, blank
    leaves the existing value alone" convention -- so re-uploading the same
    file, or a file that only has a few columns filled in for some rows,
    never wipes out data that's already on file.
    """
    if request.method == "GET":
        return render_template("admin/import_donors.html", results=None)

    file = request.files.get("csv_file")
    if not file or not file.filename:
        flash("Please choose a CSV file to upload.")
        return redirect(url_for("admin.import_donors"))

    try:
        reader = _table_from_upload(file)
        fieldnames = {(f or "").strip() for f in (reader.fieldnames or [])}
    except _UploadReadError as exc:
        # Says what's actually wrong with the file. The generic message
        # below used to cover this case too, which told someone whose
        # Excel file needed re-saving to upload a CSV instead.
        flash(str(exc))
        return redirect(url_for("admin.import_donors"))
    except Exception:
        flash("Couldn't read that file -- please upload a CSV or Excel (.xlsx) file.")
        return redirect(url_for("admin.import_donors"))

    missing = [c for c in DONOR_IMPORT_REQUIRED_COLUMNS if c not in fieldnames]
    if missing:
        flash(
            "That CSV is missing required column(s): " + ", ".join(missing)
            + ". Download the demo file below for the full column list."
        )
        return redirect(url_for("admin.import_donors"))

    preachers_by_name = {p.name.strip().lower(): p for p in Preacher.query.all()}

    preview = request.form.get("action") == "preview"  # dry run -- see bulk_import_donations
    results = []
    created = 0
    updated = 0

    for line_num, raw_row in enumerate(reader, start=2):  # header is line 1
        row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items() if k}
        row_errors = []

        full_name = row.get("full_name", "")
        if not full_name:
            row_errors.append("full_name is required")

        pan = row.get("pan", "").upper()
        if pan and not is_valid_pan(pan):
            row_errors.append(f"invalid PAN '{pan}'")
        row["pan"] = pan

        if not is_valid_phone(row.get("phone")):
            row_errors.append(f"invalid phone '{row.get('phone')}' (expected a 10-digit mobile number, or + and country code for a foreign number)")
        if not is_valid_phone(row.get("whatsapp_number")):
            row_errors.append(f"invalid whatsapp_number '{row.get('whatsapp_number')}' (expected a 10-digit mobile number, or + and country code for a foreign number)")

        donor_type_raw = row.get("donor_type", "").lower()
        if donor_type_raw and donor_type_raw not in DONOR_TYPES:
            row_errors.append(f"donor_type must be one of {', '.join(DONOR_TYPES)} (got '{donor_type_raw}')")

        frequency_raw = row.get("donation_frequency", "").lower()
        if frequency_raw and frequency_raw not in DONATION_FREQUENCIES:
            row_errors.append(
                f"donation_frequency must be one of {', '.join(DONATION_FREQUENCIES)} (got '{frequency_raw}')"
            )

        update_preacher, preacher_id = _resolve_preacher_import(
            preachers_by_name, row.get("connected_preacher_name"), row_errors
        )

        dob = _parse_import_date(row.get("dob"), "dob", row_errors)
        father_dob = _parse_import_date(row.get("father_dob"), "father_dob", row_errors)
        mother_dob = _parse_import_date(row.get("mother_dob"), "mother_dob", row_errors)
        wife_dob = _parse_import_date(row.get("wife_dob"), "wife_dob", row_errors)
        marriage_anniversary = _parse_import_date(row.get("marriage_anniversary"), "marriage_anniversary", row_errors)

        if row_errors:
            results.append({"line": line_num, "name": full_name or "(blank)", "ok": False, "errors": row_errors})
            continue

        try:
            # Mirrors find_or_create_donor's own PAN -> phone -> email
            # matching (including normalize_phone()) so we know up front
            # whether this row will create a new donor or update an
            # existing one (for the results table).
            phone_v = normalize_phone(row.get("phone"))
            email_v = row.get("email", "").strip().lower()
            existing = None
            if pan:
                existing = Donor.query.filter_by(pan=pan).first()
            if existing is None and phone_v:
                existing = Donor.query.filter_by(phone=phone_v).first()
            if existing is None and email_v:
                existing = Donor.query.filter_by(email=email_v).first()
            was_new = existing is None

            if preview:
                # The matching above is read-only, so the preview can say
                # which rows land on an existing donor -- the thing worth
                # knowing before an import that overwrites donor details.
                results.append({
                    "line": line_num, "name": full_name, "ok": True, "preview": True,
                    "was_new": was_new,
                })
                if was_new:
                    created += 1
                else:
                    updated += 1
                continue

            donor = find_or_create_donor(row)

            if donor_type_raw:
                donor.donor_type = donor_type_raw
            if update_preacher:
                donor.connected_preacher_id = preacher_id
            if frequency_raw:
                donor.donation_frequency = frequency_raw
            gifts_raw = row.get("gifts", "")
            if gifts_raw:
                donor.gifts = gifts_raw[:500]
            if dob:
                donor.dob = dob
            if father_dob:
                donor.father_dob = father_dob
            if mother_dob:
                donor.mother_dob = mother_dob
            if wife_dob:
                donor.wife_dob = wife_dob
            if marriage_anniversary:
                donor.marriage_anniversary = marriage_anniversary
            additional_info_raw = row.get("additional_info", "")
            if additional_info_raw:
                donor.additional_info = additional_info_raw

            db.session.commit()
            results.append({
                "line": line_num, "name": full_name, "ok": True,
                "action": "created" if was_new else "updated", "donor_id": donor.id,
            })
            if was_new:
                created += 1
            else:
                updated += 1
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Donor import failed on row %s", line_num)
            results.append({
                "line": line_num, "name": full_name or "(blank)", "ok": False,
                "errors": [f"unexpected error -- row skipped ({exc})"],
            })

    skipped = len(results) - created - updated
    if preview:
        flash(
            f"Preview only -- nothing has been saved. {created} donor(s) would be "
            f"created and {updated} updated, {skipped} skipped."
        )
    else:
        flash(f"Donor import finished: {created} created, {updated} updated, {skipped} skipped.")
    return render_template(
        "admin/import_donors.html", results=results, created=created, updated=updated,
        skipped=skipped, preview=preview
    )


# --- Preaching centers ---------------------------------------------------
_CENTER_STATUSES = ("success", "pending", "failed", "cancelled")
_MAX_CENTER_TARGET = Decimal("9999999999.99")   # the column is numeric(12,2)
_CENTER_PAGE_SIZE = 50


def _parse_center_target(raw):
    """Returns (Decimal | None, error | None) for the optional target field.

    Rejects NaN/Infinity (Decimal accepts both, and comparing NaN raises
    InvalidOperation -- a 500) and anything that would overflow numeric(12,2).
    """
    raw = (raw or "").strip()
    if not raw:
        return None, None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, "Target amount must be a number."
    if not value.is_finite():
        return None, "Target amount must be a number."
    if value < 0:
        return None, "Target amount cannot be negative."
    if value > _MAX_CENTER_TARGET:
        return None, "Target amount is too large."
    return value.quantize(Decimal("0.01")), None


def _center_name_taken(name, exclude_id=None):
    query = PreachingCenter.query.filter(func.lower(PreachingCenter.name) == name.strip().lower())
    if exclude_id is not None:
        query = query.filter(PreachingCenter.id != exclude_id)
    return query.first() is not None


def _purpose_by_name(name):
    return LiveToGivePurpose.query.filter(func.lower(LiveToGivePurpose.name) == name.strip().lower()).first()


def center_public_url(slug):
    """The donor-facing link for a center, built on PUBLIC_BASE_URL.

    Never from the request's own host: an admin who opened the site through
    the *.onrender.com address would otherwise print QR codes and share links
    pointing at it instead of givetokrishna.com.
    """
    path = url_for("public.preaching_center_donate_form", slug=slug)
    base = (current_app.config.get("PUBLIC_BASE_URL") or "").rstrip("/")
    return f"{base}{path}" if base else url_for("public.preaching_center_donate_form", slug=slug, _external=True)


@bp.context_processor
def _center_template_helpers():
    return {"center_public_url": center_public_url}


def _viewer_may_not_see(center):
    return current_user.role == "preaching_center_viewer" and current_user.preaching_center_id != center.id


def _parse_iso_date(value):
    try:
        return datetime.date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _center_donation_query(center):
    """The center's donations narrowed by ?status=, ?q= (donor / phone / receipt), ?from= and ?to=.

    Returns (query, filters). status defaults to 'success'; '' means every status.
    Dates are IST calendar days, inclusive at both ends.
    """
    status = request.args.get("status", "success")
    if status not in _CENTER_STATUSES:
        status = "" if status == "" else "success"
    term = (request.args.get("q") or "").strip()[:80]
    date_from = _parse_iso_date(request.args.get("from"))
    date_to = _parse_iso_date(request.args.get("to"))

    query = Donation.query.join(Donor, Donor.id == Donation.donor_id).filter(
        Donation.preaching_center_id == center.id
    )
    if status:
        query = query.filter(Donation.status == status)
    if term:
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.filter(or_(
            Donor.full_name.ilike(like, escape="\\"), Donor.phone.ilike(like, escape="\\"),
            Donation.receipt_number.ilike(like, escape="\\"),
        ))
    if date_from:
        query = query.filter(Donation.donation_date >= ist_day_bounds_utc(date_from)[0])
    if date_to:
        query = query.filter(Donation.donation_date < ist_day_bounds_utc(date_to)[1])
    return query, {
        "status": status, "q": term,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
    }


@bp.route("/preaching-centers", methods=["GET", "POST"])
@login_required
def preaching_centers():
    """Admin-maintained, scalable collection sources for public /pc/<slug> links."""
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.preaching_centers"))
        name = request.form.get("name", "").strip()
        slug = request.form.get("slug", "").strip().lower()
        if not name or not _valid_center_slug(slug):
            flash("Enter a center name and a unique slug using lowercase letters, numbers, and hyphens (reserved names are not allowed).")
            return redirect(url_for("admin.preaching_centers"))
        if _center_name_taken(name) or PreachingCenter.query.filter_by(slug=slug).first():
            flash("A preaching center with that name or link name already exists.")
            return redirect(url_for("admin.preaching_centers"))
        period = request.form.get("target_period") or None
        if period not in (None, "monthly", "financial_year"):
            flash("Invalid target period.")
            return redirect(url_for("admin.preaching_centers"))
        target, error = _parse_center_target(request.form.get("target_amount"))
        if error:
            flash(error)
            return redirect(url_for("admin.preaching_centers"))
        center = PreachingCenter(
            name=name, slug=slug, city=request.form.get("city", "").strip() or None,
            address=request.form.get("address", "").strip() or None,
            contact_name=request.form.get("contact_name", "").strip() or None,
            contact_phone=request.form.get("contact_phone", "").strip() or None,
            target_amount=target, target_period=period,
        )
        db.session.add(center)
        db.session.flush()
        # Center collection links start with the two purposes requested by the
        # temple; admins can change them on the edit page. If either purpose
        # does not exist yet it is created -- and the admin is told, because a
        # new purpose also appears on the main Live To Give form.
        created_purposes = []
        for purpose_name in ("Deity Seva", "Monthly Nitya Seva"):
            purpose = _purpose_by_name(purpose_name)
            if purpose is None:
                purpose = LiveToGivePurpose(name=purpose_name, is_80g=False)
                db.session.add(purpose)
                db.session.flush()
                created_purposes.append(purpose_name)
            db.session.add(PreachingCenterPurpose(
                preaching_center_id=center.id, live_to_give_purpose_id=purpose.id
            ))
        log_activity("preaching_center_create", "preaching_center", center.id, f"Created '{center.name}' ({center.slug})")
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("A preaching center with that name or link name already exists.")
            return redirect(url_for("admin.preaching_centers"))
        flash(f"Preaching center '{center.name}' created. Its link is {center_public_url(center.slug)}.")
        if created_purposes:
            flash(
                "Added to the Live To Give purpose list (so they also show on the main donation form): "
                + ", ".join(created_purposes) + "."
            )
        return redirect(url_for("admin.preaching_centers"))

    if current_user.role == "preaching_center_viewer":
        if not current_user.preaching_center_id:
            abort(403)
        return redirect(url_for("admin.preaching_center_detail", center_id=current_user.preaching_center_id))
    centers = PreachingCenter.query.order_by(PreachingCenter.name).all()
    stats = center_stats()
    totals = {cid: (s["lifetime"], s["count"]) for cid, s in stats.items()}
    return render_template("admin/preaching_centers.html", centers=centers, totals=totals)


@bp.route("/preaching-centers/dashboard")
@login_required
def preaching_centers_dashboard():
    """Temple-wide dashboard for the collection source, separate from setup."""
    if current_user.role == "preaching_center_viewer":
        if not current_user.preaching_center_id:
            abort(403)
        return redirect(url_for("admin.preaching_center_detail", center_id=current_user.preaching_center_id))
    today = now_ist().date()
    center_rows = dashboard_rows(today)
    summary = {
        "today": sum((r["stats"]["today"] for r in center_rows), Decimal("0")),
        "month": sum((r["stats"]["month"] for r in center_rows), Decimal("0")),
        "fy": sum((r["stats"]["fy"] for r in center_rows), Decimal("0")),
        "all": sum((r["stats"]["lifetime"] for r in center_rows), Decimal("0")),
        "count": sum(r["stats"]["count"] for r in center_rows),
    }
    return render_template("admin/preaching_centers_dashboard.html", rows=center_rows, summary=summary, today=today)


@bp.route("/preaching-centers/<int:center_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_preaching_center(center_id):
    center = PreachingCenter.query.get_or_404(center_id)
    center.is_active = not center.is_active
    log_activity("preaching_center_toggle", "preaching_center", center.id, f"'{center.name}' set to {'active' if center.is_active else 'inactive'}")
    db.session.commit()
    return redirect(url_for("admin.preaching_centers"))


@bp.route("/preaching-centers/<int:center_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def edit_preaching_center(center_id):
    """Edit center metadata while deliberately keeping its public slug permanent."""
    center = PreachingCenter.query.get_or_404(center_id)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Center name is required.")
            return redirect(url_for("admin.edit_preaching_center", center_id=center.id))
        if _center_name_taken(name, exclude_id=center.id):
            flash("Another preaching center already uses that name.")
            return redirect(url_for("admin.edit_preaching_center", center_id=center.id))
        period = request.form.get("target_period") or None
        if period not in (None, "monthly", "financial_year"):
            flash("Invalid target period.")
            return redirect(url_for("admin.edit_preaching_center", center_id=center.id))
        target, error = _parse_center_target(request.form.get("target_amount"))
        if error:
            flash(error)
            return redirect(url_for("admin.edit_preaching_center", center_id=center.id))
        submitted_purpose_ids = request.form.getlist("purpose_ids")
        # str.isdigit() is True for characters int() rejects (e.g. superscript
        # two), so require plain ASCII digits.
        purpose_ids = {int(v) for v in submitted_purpose_ids if v.isascii() and v.isdigit()}
        created_purpose = None
        new_purpose_name = request.form.get("new_purpose_name", "").strip()[:150]
        new_purpose_is_80g = request.form.get("new_purpose_is_80g") in ("1", "yes", "true", "on")
        if new_purpose_name:
            purpose = _purpose_by_name(new_purpose_name)
            if purpose is None:
                purpose = LiveToGivePurpose(name=new_purpose_name, is_80g=new_purpose_is_80g)
                db.session.add(purpose)
                db.session.flush()
                created_purpose = purpose.name
            purpose_ids.add(purpose.id)
        # Preserve the current choices for older/internal edit clients
        # which submit only the metadata fields. The HTML form always sends
        # purpose_ids, so an intentional "none checked" still validates as
        # an error below.
        if not submitted_purpose_ids and not new_purpose_name:
            purpose_ids = {link.live_to_give_purpose_id for link in center.purpose_links}
        valid_ids = {purpose.id for purpose in LiveToGivePurpose.query.filter_by(is_active=True).all()}
        purpose_ids &= valid_ids
        if not purpose_ids:
            db.session.rollback()
            flash("Choose at least one active purpose for this collection link.")
            return redirect(url_for("admin.edit_preaching_center", center_id=center.id))
        center.name = name
        center.city = request.form.get("city", "").strip() or None
        center.address = request.form.get("address", "").strip() or None
        center.contact_name = request.form.get("contact_name", "").strip() or None
        center.contact_phone = request.form.get("contact_phone", "").strip() or None
        center.target_amount = target
        center.target_period = period
        # Keep the name copied onto each donation in step with a rename.
        Donation.query.filter_by(preaching_center_id=center.id).update(
            {"preaching_center_name": name}, synchronize_session=False
        )
        PreachingCenterPurpose.query.filter_by(preaching_center_id=center.id).delete()
        for purpose_id in purpose_ids:
            db.session.add(PreachingCenterPurpose(
                preaching_center_id=center.id, live_to_give_purpose_id=purpose_id
            ))
        log_activity("preaching_center_edit", "preaching_center", center.id, f"Updated '{center.name}' metadata")
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Another preaching center already uses that name.")
            return redirect(url_for("admin.edit_preaching_center", center_id=center.id))
        flash("Preaching center updated. Its collection link has not changed.")
        if created_purpose:
            flash(f"'{created_purpose}' was added to the Live To Give purpose list, so it also shows on the main donation form.")
        return redirect(url_for("admin.preaching_centers"))
    selected_purpose_ids = {link.live_to_give_purpose_id for link in center.purpose_links}
    purposes = LiveToGivePurpose.query.filter_by(is_active=True).order_by(LiveToGivePurpose.name).all()
    return render_template("admin/preaching_center_edit.html", center=center, purposes=purposes,
                           selected_purpose_ids=selected_purpose_ids)


@bp.route("/preaching-centers/<int:center_id>")
@login_required
def preaching_center_detail(center_id):
    center = PreachingCenter.query.get_or_404(center_id)
    if _viewer_may_not_see(center):
        abort(403)
    query, filters = _center_donation_query(center)
    page = request.args.get("page", 1, type=int)
    pagination = query.options(
        joinedload(Donation.donor), joinedload(Donation.campaign)
    ).order_by(Donation.donation_date.desc(), Donation.id.desc()).paginate(
        page=page, per_page=_CENTER_PAGE_SIZE, error_out=False
    )
    stats = center_stats(center_ids=[center.id]).get(center.id, EMPTY_STATS)
    return render_template(
        "admin/preaching_center_detail.html", center=center, pagination=pagination,
        donations=pagination.items, stats=stats, progress=target_progress(center, stats),
        by_month=monthly_totals(center.id), top_donors=top_donors(center.id), filters=filters,
        status=filters["status"], statuses=_CENTER_STATUSES,
    )


@bp.route("/preaching-centers/<int:center_id>/export.csv")
@login_required
def export_preaching_center(center_id):
    center = PreachingCenter.query.get_or_404(center_id)
    if _viewer_may_not_see(center):
        abort(403)
    query, _filters = _center_donation_query(center)
    rows = query.options(
        joinedload(Donation.donor), joinedload(Donation.campaign)
    ).order_by(Donation.donation_date.desc(), Donation.id.desc()).all()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Donor", "Amount", "Campaign", "Purpose", "Payment ID", "Receipt", "Status", "Center"])
    for donation in rows:
        writer.writerow(csv_safe_row([
            to_ist(donation.donation_date).strftime("%d-%b-%Y"), donation.donor.full_name,
            donation.amount, donation.campaign.name, donation.specific_purpose or "",
            donation.razorpay_payment_id or "", donation.receipt_number or "", donation.status, center.name,
        ]))
    return Response(output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="preaching-center-{center.slug}.csv"'
    })


@bp.route("/preaching-centers/<int:center_id>/qr.png")
@login_required
def preaching_center_qr(center_id):
    """On-demand printable QR image; nothing is persisted beyond the center link."""
    center = PreachingCenter.query.get_or_404(center_id)
    if _viewer_may_not_see(center):
        abort(403)
    import qrcode
    image = qrcode.make(center_public_url(center.slug))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return Response(output.getvalue(), mimetype="image/png", headers={
        "Content-Disposition": f'inline; filename="{center.slug}-donate-qr.png"'
    })


@bp.route("/preaching-centers/<int:center_id>/share-card.pdf")
@login_required
def preaching_center_share_card(center_id):
    """A one-page printable poster: center name, donation link and QR code."""
    center = PreachingCenter.query.get_or_404(center_id)
    if _viewer_may_not_see(center):
        abort(403)
    pdf = generate_center_share_card(
        center.name, center.city, center_public_url(center.slug),
        current_app.config.get("ORG_NAME") or "ISKCON",
    )
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{center.slug}-share-card.pdf"'
    })


@bp.route("/campaigns", methods=["GET", "POST"])
@login_required
def campaigns():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.campaigns"))
        form = request.form
        campaign = Campaign(
            name=form["name"].strip(),
            is_80g=(form.get("is_80g") == "on"),
            description=form.get("description", "").strip() or None,
            target_amount=float(form["target_amount"]) if form.get("target_amount") else None,
            min_amount=float(form["min_amount"]) if form.get("min_amount") else None,
        )
        db.session.add(campaign)
        db.session.flush()
        log_activity("campaign_create", target_type="campaign", target_id=campaign.id, details=f"Created campaign '{campaign.name}'")
        db.session.commit()
        flash(f"Campaign '{campaign.name}' created.")
        return redirect(url_for("admin.campaigns"))

    campaign_list = Campaign.query.order_by(Campaign.is_80g.desc(), Campaign.name).all()
    return render_template("admin/campaigns.html", campaigns=campaign_list)


@bp.route("/campaigns/<int:campaign_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_campaign(campaign_id):
    campaign = Campaign.query.get_or_404(campaign_id)
    campaign.is_active = not campaign.is_active
    log_activity(
        "campaign_toggle", target_type="campaign", target_id=campaign.id,
        details=f"'{campaign.name}' set to {'active' if campaign.is_active else 'inactive'}",
    )
    db.session.commit()
    return redirect(url_for("admin.campaigns"))


@bp.route("/campaigns/<int:campaign_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def campaign_edit(campaign_id):
    campaign = Campaign.query.get_or_404(campaign_id)
    if request.method == "POST":
        form = request.form
        new_name = form.get("name", "").strip()
        if not new_name:
            flash("Campaign name can't be blank.")
            return redirect(url_for("admin.campaign_edit", campaign_id=campaign_id))

        existing = Campaign.query.filter(Campaign.name == new_name, Campaign.id != campaign.id).first()
        if existing:
            flash(f"Another campaign is already named '{new_name}'.")
            return redirect(url_for("admin.campaign_edit", campaign_id=campaign_id))

        campaign.name = new_name
        campaign.is_80g = form.get("is_80g") == "on"
        campaign.suppress_receipt = form.get("suppress_receipt") == "on"
        campaign.description = form.get("description", "").strip() or None
        campaign.target_amount = float(form["target_amount"]) if form.get("target_amount") else None
        campaign.min_amount = float(form["min_amount"]) if form.get("min_amount") else None
        log_activity("campaign_edit", target_type="campaign", target_id=campaign.id, details=f"Edited campaign '{campaign.name}'")
        db.session.commit()
        flash(f"Campaign '{campaign.name}' updated.")
        return redirect(url_for("admin.campaigns"))

    return render_template("admin/campaign_edit.html", campaign=campaign)


@bp.route("/campaigns/<int:campaign_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def campaign_delete(campaign_id):
    campaign = Campaign.query.get_or_404(campaign_id)
    has_donations = Donation.query.filter_by(campaign_id=campaign.id).first() is not None
    if has_donations:
        flash(
            f"Can't delete '{campaign.name}' -- it has donations recorded against it. "
            "Deactivate it instead to hide it from the donation form."
        )
        return redirect(url_for("admin.campaigns"))

    deleted_id, deleted_name = campaign.id, campaign.name
    db.session.delete(campaign)
    log_activity("campaign_delete", target_type="campaign", target_id=deleted_id, details=f"Deleted campaign '{deleted_name}'")
    db.session.commit()
    flash(f"Campaign '{deleted_name}' deleted.")
    return redirect(url_for("admin.campaigns"))


@bp.route("/bace-properties", methods=["GET", "POST"])
@login_required
def bace_properties():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.bace_properties"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Property name can't be blank.")
            return redirect(url_for("admin.bace_properties"))
        if BaceProperty.query.filter_by(name=name).first():
            flash(f"A BACE property named '{name}' already exists.")
            return redirect(url_for("admin.bace_properties"))
        db.session.add(BaceProperty(name=name))
        db.session.commit()
        flash(f"BACE property '{name}' added.")
        return redirect(url_for("admin.bace_properties"))

    properties = BaceProperty.query.order_by(BaceProperty.name).all()
    return render_template("admin/bace_properties.html", properties=properties)


@bp.route("/bace-properties/<int:property_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_bace_property(property_id):
    prop = BaceProperty.query.get_or_404(property_id)
    prop.is_active = not prop.is_active
    db.session.commit()
    return redirect(url_for("admin.bace_properties"))


@bp.route("/bace-properties/<int:property_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def bace_property_edit(property_id):
    prop = BaceProperty.query.get_or_404(property_id)
    if request.method == "POST":
        new_name = request.form.get("name", "").strip()
        if not new_name:
            flash("Property name can't be blank.")
            return redirect(url_for("admin.bace_property_edit", property_id=property_id))

        existing = BaceProperty.query.filter(
            BaceProperty.name == new_name, BaceProperty.id != prop.id
        ).first()
        if existing:
            flash(f"Another BACE property is already named '{new_name}'.")
            return redirect(url_for("admin.bace_property_edit", property_id=property_id))

        prop.name = new_name
        db.session.commit()
        flash(f"BACE property renamed to '{prop.name}'.")
        return redirect(url_for("admin.bace_properties"))

    return render_template("admin/bace_property_edit.html", property=prop)


@bp.route("/bace-properties/<int:property_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def bace_property_delete(property_id):
    prop = BaceProperty.query.get_or_404(property_id)
    has_donations = Donation.query.filter_by(bace_property_id=prop.id).first() is not None
    if has_donations:
        flash(
            f"Can't delete '{prop.name}' -- it has donations recorded against it. "
            "Deactivate it instead to hide it from the BACE Contribution form."
        )
        return redirect(url_for("admin.bace_properties"))

    db.session.delete(prop)
    db.session.commit()
    flash(f"BACE property '{prop.name}' deleted.")
    return redirect(url_for("admin.bace_properties"))


# ---------------------------------------------------------------------------
# BACE Rent Contribution Tracker -- a roster (BaceStudent) and a payments
# log (BaceRentPayment) are the only two things anyone types into; the
# Tracker grid, Dashboard and Pending List below are all computed from
# them by bace_tracker.py. Replaces the spreadsheet of the same name.
# ---------------------------------------------------------------------------

def _parse_month(raw, label):
    """'YYYY-MM' (an HTML <input type="month">) -> the 1st of that month,
    or (None, error string)."""
    raw = (raw or "").strip()
    if not raw:
        return None, f"{label} is required."
    try:
        return datetime.datetime.strptime(raw, "%Y-%m").date(), None
    except ValueError:
        return None, f"'{raw}' isn't a valid {label.lower()} (expected YYYY-MM)."


def _parse_positive_amount(raw, label):
    raw = (raw or "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, f"{label} must be a number."
    if value <= 0:
        return None, f"{label} must be greater than 0."
    return value, None


def _bace_student_search_label(student):
    """The exact text shown/typed in the Payments Log's student search box
    (name -- phone -- email (property)) -- built once here so the prefilled
    label from a "Record as rent payment" quick-link (see
    bace_contributions()) always matches what the page's own datalist
    options would render, letter for letter. If this drifts out of sync
    with templates/admin/bace_payments.html's datalist markup, the
    prefilled text won't resolve to a student_id when the page loads."""
    label = f"{student.full_name} -- {student.phone or 'no phone'}"
    if student.email:
        label += f" -- {student.email}"
    label += f" ({student.bace_property.name if student.bace_property else '?'})"
    return label


def _validated_optional_email(raw):
    """Optional email field -- same permissive "looks like an email" check
    daily_report_recipients() already uses. Returns (value, None) or
    (None, error). Blank input is valid (the field is optional) and
    returns (None, None)."""
    value = (raw or "").strip().lower()
    if not value:
        return None, None
    if "@" not in value or "." not in value.split("@")[-1]:
        return None, f"'{value}' doesn't look like a valid email address."
    return value[:200], None


@bp.route("/bace-students", methods=["GET", "POST"])
@login_required
def bace_students():
    """Roster for the BACE Rent Contribution Tracker -- one row per
    student paying monthly rent. Deliberately separate from BaceProperty
    (just the property dropdown on the public /bace-rent donation form):
    this is *who* owes *what*, which the tracker computation needs and
    the property list alone can't provide."""
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.bace_students"))

        full_name = (request.form.get("full_name") or "").strip()
        if not full_name:
            flash("Student name can't be blank.")
            return redirect(url_for("admin.bace_students"))

        phone = (request.form.get("phone") or "").strip()
        if phone and not is_valid_phone(phone):
            flash("That phone number doesn't look right.")
            return redirect(url_for("admin.bace_students"))

        email, error = _validated_optional_email(request.form.get("email"))
        if error:
            flash(error)
            return redirect(url_for("admin.bace_students"))

        bace_property_id, error = _validated_id_from_form(
            request.form, "bace_property_id", BaceProperty, "BACE property"
        )
        if not error and not bace_property_id:
            error = "Please choose which BACE property this student stays at."
        if error:
            flash(error)
            return redirect(url_for("admin.bace_students"))

        monthly_amount, error = _parse_positive_amount(request.form.get("monthly_amount"), "Monthly amount")
        if error:
            flash(error)
            return redirect(url_for("admin.bace_students"))

        joined_month, error = _parse_month(request.form.get("joined_month"), "Joined month")
        if error:
            flash(error)
            return redirect(url_for("admin.bace_students"))

        student = BaceStudent(
            full_name=full_name[:200],
            phone=normalize_phone(phone) if phone else None,
            email=email,
            bace_property_id=bace_property_id,
            room_notes=(request.form.get("room_notes") or "").strip()[:200] or None,
            monthly_amount=monthly_amount,
            joined_month=joined_month,
            notes=(request.form.get("notes") or "").strip()[:300] or None,
        )
        db.session.add(student)
        db.session.commit()
        log_activity("bace_student_add", "bace_student", student.id, f"Added BACE student '{student.full_name}'")
        db.session.commit()

        # Catch up: this student may already have past BACE Contribution
        # donations sitting unmatched (they weren't on the roster yet when
        # those donations succeeded) -- record whichever ones now resolve
        # cleanly now that they're here, same as clicking "Record all
        # matched" on Admin -> BACE Contribution Logs. Scoped to donors
        # sharing this one student's own phone/email rather than loading
        # every successful BACE Contribution donation in existence -- the
        # whole campaign's history was never the point here, just this
        # student's, and it keeps a single "add student" request cheap
        # regardless of how large the campaign has grown (see the memory
        # note in gunicorn_config.py -- this route used to load the full
        # table).
        catch_up_campaign = _bace_campaign_or_none()
        recorded_count = 0
        if catch_up_campaign is not None and (student.phone or student.email):
            contact_filters = []
            if student.phone:
                contact_filters.append(Donor.phone == student.phone)
            if student.email:
                contact_filters.append(func.lower(Donor.email) == student.email.lower())
            past_donations = (
                Donation.query.join(Donor, Donation.donor_id == Donor.id)
                .filter(
                    Donation.campaign_id == catch_up_campaign.id,
                    Donation.status == "success",
                    or_(*contact_filters),
                )
                .all()
            )
            recorded_count = len(bace_matching.record_all_matched(past_donations))
            db.session.commit()

        flash(
            f"'{student.full_name}' added."
            + (f" Recorded {recorded_count} past BACE Contribution donation(s) as rent payments."
               if recorded_count else "")
        )
        return redirect(url_for("admin.bace_students"))

    q = (request.args.get("q") or "").strip()
    bace_property_id = request.args.get("bace_property_id", type=int)
    query = BaceStudent.query
    if q:
        like = f"%{q}%"
        query = query.filter(
            BaceStudent.full_name.ilike(like)
            | BaceStudent.phone.ilike(like)
            | BaceStudent.email.ilike(like)
        )
    if bace_property_id:
        query = query.filter_by(bace_property_id=bace_property_id)
    students = query.options(joinedload(BaceStudent.bace_property)).order_by(BaceStudent.status, BaceStudent.full_name).all()
    properties = BaceProperty.query.filter_by(is_active=True).order_by(BaceProperty.name).all()

    # "Add to roster" quick-link from Admin -> BACE Contribution Logs (see
    # bace_contributions()) lands here with these params to pre-fill the
    # Add a student form with a donor's details -- a person still enters
    # the monthly amount and joined month and hits Add themselves, nothing
    # is created automatically.
    return render_template(
        "admin/bace_students.html", students=students, properties=properties, q=q,
        bace_property_id=bace_property_id,
        show_add_form=(request.args.get("add") == "yes" or bool(request.args.get("prefill_full_name"))),
        prefill_full_name=request.args.get("prefill_full_name"),
        prefill_phone=request.args.get("prefill_phone"),
        prefill_email=request.args.get("prefill_email"),
        prefill_bace_property_id=request.args.get("prefill_bace_property_id", type=int),
    )


@bp.route("/bace-students/<int:student_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_bace_student(student_id):
    student = BaceStudent.query.get_or_404(student_id)
    student.status = "Inactive" if student.status == "Active" else "Active"
    db.session.commit()
    log_activity(
        "bace_student_toggle", "bace_student", student.id,
        f"Set '{student.full_name}' to {student.status}",
    )
    db.session.commit()
    return redirect(url_for("admin.bace_students"))


@bp.route("/bace-students/<int:student_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def bace_student_edit(student_id):
    student = BaceStudent.query.get_or_404(student_id)
    properties = BaceProperty.query.order_by(BaceProperty.name).all()

    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()
        if not full_name:
            flash("Student name can't be blank.")
            return redirect(url_for("admin.bace_student_edit", student_id=student_id))

        phone = (request.form.get("phone") or "").strip()
        if phone and not is_valid_phone(phone):
            flash("That phone number doesn't look right.")
            return redirect(url_for("admin.bace_student_edit", student_id=student_id))

        email, error = _validated_optional_email(request.form.get("email"))
        if error:
            flash(error)
            return redirect(url_for("admin.bace_student_edit", student_id=student_id))

        bace_property_id, error = _validated_id_from_form(
            request.form, "bace_property_id", BaceProperty, "BACE property"
        )
        if not error and not bace_property_id:
            error = "Please choose which BACE property this student stays at."
        if error:
            flash(error)
            return redirect(url_for("admin.bace_student_edit", student_id=student_id))

        monthly_amount, error = _parse_positive_amount(request.form.get("monthly_amount"), "Monthly amount")
        if error:
            flash(error)
            return redirect(url_for("admin.bace_student_edit", student_id=student_id))

        joined_month, error = _parse_month(request.form.get("joined_month"), "Joined month")
        if error:
            flash(error)
            return redirect(url_for("admin.bace_student_edit", student_id=student_id))

        student.full_name = full_name[:200]
        student.phone = normalize_phone(phone) if phone else None
        student.email = email
        student.bace_property_id = bace_property_id
        student.room_notes = (request.form.get("room_notes") or "").strip()[:200] or None
        previous_monthly_amount = student.monthly_amount
        student.monthly_amount = monthly_amount
        student.joined_month = joined_month
        student.notes = (request.form.get("notes") or "").strip()[:300] or None

        # A rate edit applies from the current collection month onwards.
        # Past ledger rows deliberately retain the rate that was due at the
        # time, but this month's open charge must follow the new monthly
        # amount or the tracker/dashboard continues to report a stale
        # balance.  A current charge may already exist because the dashboard
        # or tracker was opened before this edit.
        current_month = bace_tracker.month_start(now_ist().date())
        current_charge = BaceRentCharge.query.filter_by(
            student_id=student.id, for_month=current_month,
        ).first()
        if joined_month > current_month:
            # If joined_month was pushed into the future, drop any premature
            # current-month charge so statements don't bill before the stay
            # begins (only if no payment was already logged for that month).
            if current_charge and not BaceRentPayment.query.filter_by(
                student_id=student.id, for_month=current_month,
            ).first():
                db.session.delete(current_charge)
                current_charge = None
        elif student.is_active and monthly_amount != previous_monthly_amount:
            if current_charge:
                current_charge.amount_due = monthly_amount
            else:
                current_charge = BaceRentCharge(
                    student_id=student.id, bace_property_id=bace_property_id,
                    for_month=current_month, amount_due=monthly_amount,
                )
                db.session.add(current_charge)
        # A property move takes effect in the open collection month.  Older
        # charge/payment snapshots remain where they were earned.
        if current_charge:
            current_charge.bace_property_id = bace_property_id
        db.session.commit()
        log_activity("bace_student_edit", "bace_student", student.id, f"Edited BACE student '{student.full_name}'")
        db.session.commit()
        flash(f"'{student.full_name}' updated.")
        return redirect(url_for("admin.bace_students"))

    return render_template("admin/bace_student_edit.html", student=student, properties=properties)


@bp.route("/bace-students/<int:student_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def bace_student_delete(student_id):
    student = BaceStudent.query.get_or_404(student_id)
    has_payments = BaceRentPayment.query.filter_by(student_id=student.id).first() is not None
    has_ledger_entries = BaceRentCharge.query.filter_by(student_id=student.id).first() is not None
    has_adjustments = BaceRentAdjustment.query.filter_by(student_id=student.id).first() is not None
    has_linked_donations = Donation.query.filter_by(bace_student_id=student.id).first() is not None
    if has_payments or has_ledger_entries or has_adjustments or has_linked_donations:
        flash(
            f"Can't delete '{student.full_name}' -- they have payment, waiver, donation, or monthly-ledger history. "
            "Set their status to Inactive instead so their history stays intact."
        )
        return redirect(url_for("admin.bace_students"))

    name = student.full_name
    db.session.delete(student)
    db.session.commit()
    log_activity("bace_student_delete", "bace_student", student_id, f"Removed BACE student '{name}'")
    db.session.commit()
    flash(f"'{name}' deleted.")
    return redirect(url_for("admin.bace_students"))


@bp.route("/bace-payments", methods=["GET", "POST"])
@login_required
def bace_payments():
    """Every rent payment, logged by hand regardless of how it arrived --
    UPI, cash, bank transfer, or through the public BACE Contribution
    form. This is the one table the whole tracker (Tracker grid,
    Dashboard, Pending List) is computed from; see bace_tracker.py."""
    if request.method == "POST":
        return_to = _safe_bace_contributions_return_url(request.form.get("return_to"))
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.bace_payments"))

        student_id, error = _validated_id_from_form(request.form, "student_id", BaceStudent, "student")
        if not error and not student_id:
            error = "Please choose which student this payment is for."
        if error:
            flash(error)
            return redirect(url_for("admin.bace_payments"))

        for_month, error = _parse_month(request.form.get("for_month"), "Month")
        if error:
            flash(error)
            return redirect(url_for("admin.bace_payments"))
        closed_redirect = _reject_closed_bace_month(for_month)
        if closed_redirect:
            return closed_redirect

        amount_paid, error = _parse_positive_amount(request.form.get("amount_paid"), "Amount")
        if error:
            flash(error)
            return redirect(url_for("admin.bace_payments"))

        date_raw = (request.form.get("date_paid") or "").strip()
        try:
            date_paid = (
                datetime.datetime.strptime(date_raw, "%Y-%m-%d").date() if date_raw else now_ist().date()
            )
        except ValueError:
            flash(f"'{date_raw}' isn't a valid date (expected YYYY-MM-DD).")
            return redirect(url_for("admin.bace_payments"))

        # Carried over from a "Record as rent payment" quick-link's "Edit
        # before saving" fallback (see bace_contributions()) -- tags this
        # payment as coming from that donation, same as the one-click path
        # (record_bace_rent_payment()), so the Contribution Logs page shows
        # "Already recorded" here too instead of offering the action again.
        source_donation_id = request.form.get("source_donation_id", type=int)
        if source_donation_id and BaceRentPayment.query.filter_by(source_donation_id=source_donation_id).first():
            flash("This donation has already been recorded as a rent payment.")
            return redirect(return_to or url_for("admin.bace_payments"))

        # A second click (or a retry after a slow connection) must not turn
        # one manual entry into two rent payments.  A reference/UTR is a
        # durable identifier, so it is always unique per student/month.  A
        # cash entry may legitimately have no reference, therefore only
        # treat it as a duplicate when every entry detail is identical and
        # it was created in the last five minutes.
        reference = (request.form.get("reference") or "").strip()[:200] or None
        mode = (request.form.get("mode") or "").strip()[:30] or None
        if reference:
            # A UTR/reference identifies the transfer, not its amount.  Do
            # not let an accidental amount typo make the same transfer pass.
            duplicate = BaceRentPayment.query.filter_by(
                student_id=student_id, for_month=for_month, reference=reference,
            ).first()
        else:
            duplicate_query = BaceRentPayment.query.filter_by(
                student_id=student_id, for_month=for_month, amount_paid=amount_paid,
            )
            duplicate_cutoff = datetime.datetime.utcnow() - datetime.timedelta(minutes=5)
            duplicate = duplicate_query.filter(
                BaceRentPayment.reference.is_(None),
                BaceRentPayment.date_paid == date_paid,
                BaceRentPayment.mode == mode,
                BaceRentPayment.created_at >= duplicate_cutoff,
            ).first()
        if duplicate:
            flash(
                "A matching rent payment is already recorded. Check the Payments Log before adding it again."
            )
            return redirect(return_to or url_for("admin.bace_payments"))

        student = BaceStudent.query.get(student_id)
        # A staff member can manually link an older BACE Contribution that
        # did not match the roster automatically.  The selected student is
        # the explicit human confirmation of its property, so backfill a
        # missing property on the source donation at the same time.
        source_donation = Donation.query.get(source_donation_id) if source_donation_id else None
        if source_donation and not source_donation.bace_property_id:
            source_donation.bace_property_id = student.bace_property_id
        payment = BaceRentPayment(
            student_id=student_id,
            bace_property_id=student.bace_property_id,
            for_month=for_month,
            amount_paid=amount_paid,
            date_paid=date_paid,
            mode=mode,
            recorded_by=current_user.username,
            reference=reference,
            source_donation_id=source_donation_id or None,
        )
        db.session.add(payment)
        db.session.flush()
        bace_matching.reclamp_waiver_for_month(student, for_month)
        db.session.commit()
        log_activity(
            "bace_payment_add", "bace_rent_payment", payment.id,
            f"Rs. {amount_paid:,.2f} from '{student.full_name}' for {for_month.strftime('%b %Y')}",
        )
        db.session.commit()
        flash(f"Payment recorded for '{student.full_name}'.")
        return redirect(return_to or url_for("admin.bace_payments"))

    student_id = request.args.get("student_id", type=int)
    query = BaceRentPayment.query.options(joinedload(BaceRentPayment.student))
    if student_id:
        query = query.filter_by(student_id=student_id)
    page = request.args.get("page", 1, type=int)
    pagination = query.order_by(BaceRentPayment.date_paid.desc(), BaceRentPayment.id.desc()).paginate(
        page=page, per_page=50, error_out=False,
    )
    students = BaceStudent.query.options(joinedload(BaceStudent.bace_property)).order_by(BaceStudent.full_name).all()
    active_students = [s for s in students if s.is_active]

    # "Record as rent payment" quick-link from Admin -> BACE Contribution
    # Logs (see bace_contributions()) lands here with these params to
    # pre-fill the form -- a human still has to pick the month and hit
    # Record, nothing is auto-posted. prefill_student_id is a *separate*
    # param from the student_id above (which filters the table below) so
    # following the quick-link doesn't also filter the log unexpectedly.
    prefill_student_id = request.args.get("prefill_student_id", type=int)
    prefill_student = (
        BaceStudent.query.get(prefill_student_id) if prefill_student_id else None
    )
    return render_template(
        "admin/bace_payments.html", payments=pagination.items, pagination=pagination,
        students=students, active_students=active_students, student_id=student_id,
        payment_modes=BACE_PAYMENT_MODES, today=now_ist().date(),
        prefill_student_id=prefill_student.id if prefill_student else None,
        prefill_student_label=_bace_student_search_label(prefill_student) if prefill_student else None,
        prefill_for_month=request.args.get("prefill_for_month"),
        prefill_amount=request.args.get("prefill_amount"),
        prefill_date=request.args.get("prefill_date"),
        prefill_mode=request.args.get("prefill_mode"),
        prefill_reference=request.args.get("prefill_reference"),
        prefill_note=request.args.get("prefill_note"),
        prefill_source_donation_id=request.args.get("prefill_source_donation_id", type=int),
        return_to=_safe_bace_contributions_return_url(request.args.get("return_to")),
    )


@bp.route("/bace-payments/export")
@login_required
def export_bace_payments():
    """CSV of the Payments Log, honoring whatever student_id filter is
    currently applied -- every column shown on screen, unpaginated --
    same convention as export_donations()/export_bace_contributions()."""
    student_id = request.args.get("student_id", type=int)
    query = BaceRentPayment.query.options(
        joinedload(BaceRentPayment.bace_property),
        joinedload(BaceRentPayment.student).joinedload(BaceStudent.bace_property),
    )
    if student_id:
        query = query.filter_by(student_id=student_id)
    rows = query.order_by(BaceRentPayment.date_paid.desc(), BaceRentPayment.id.desc()).all()
    # Only some rent rows originate from a donation; manual rows naturally
    # have no receipt. Fetch the small id -> receipt map in one query so the
    # accounting export still shows the receipt wherever it exists.
    source_ids = [p.source_donation_id for p in rows if p.source_donation_id]
    receipt_numbers = {}
    if source_ids:
        receipt_numbers = dict(
            db.session.query(Donation.id, Donation.receipt_number)
            .filter(Donation.id.in_(source_ids))
            .all()
        )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Date Paid", "Student", "Phone", "Email", "Property", "For Month",
        "Amount Paid (Rs)", "Mode", "Recorded By", "Reference", "Receipt No",
    ])
    for p in rows:
        student = p.student
        prop = p.bace_property or (student.bace_property if student else None)
        writer.writerow(csv_safe_row([
            p.date_paid.strftime("%d-%m-%Y"),
            student.full_name if student else "(deleted)",
            student.phone if student else "",
            student.email if student else "",
            prop.name if prop else "",
            p.for_month.strftime("%b %Y"),
            float(p.amount_paid),
            p.mode or "",
            p.recorded_by or "",
            p.reference or "",
            receipt_numbers.get(p.source_donation_id, ""),
        ]))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=BACE_Payments_Log.csv"},
    )


@bp.route("/bace-statement/export")
@login_required
def export_bace_monthly_statement():
    """One accounting-ready BACE statement for a selected calendar month.

    Unlike the tracker export (which is designed for following individual
    students over time), this is a concise property-wise month-end view:
    expected rent from immutable ledger charges, money actually received,
    and the remaining balance.  It is CSV so accounts can open it directly
    in Excel or import it into their bookkeeping system.
    """
    month, error = _parse_month(request.args.get("month"), "Month")
    if error:
        month = bace_tracker.month_start(now_ist().date())
    _ensure_current_bace_rent_charges(now_ist().date())

    properties = BaceProperty.query.order_by(BaceProperty.name).all()
    students = BaceStudent.query.filter(BaceStudent.joined_month <= month).all()
    student_ids = [student.id for student in students]
    charges = BaceRentCharge.query.filter(
        BaceRentCharge.for_month == month,
        BaceRentCharge.student_id.in_(student_ids),
    ).all() if student_ids else []
    payments = BaceRentPayment.query.filter(
        BaceRentPayment.for_month == month,
        BaceRentPayment.student_id.in_(student_ids),
    ).all() if student_ids else []
    adjustments = BaceRentAdjustment.query.filter(
        BaceRentAdjustment.for_month == month,
        BaceRentAdjustment.student_id.in_(student_ids),
    ).all() if student_ids else []
    charge_by_student = {charge.student_id: charge for charge in charges}
    paid_by_student = bace_tracker.payments_by_student_month(payments)
    adjustment_by_student = bace_tracker.adjustments_by_student_month(adjustments)
    has_ledger_for_month = bool(charge_by_student)

    totals = {prop.id: {"expected": 0.0, "paid": 0.0, "waived": 0.0, "pending": 0.0, "students": 0} for prop in properties}
    for student in students:
        charge = charge_by_student.get(student.id)
        paid = float(paid_by_student.get(student.id, {}).get(month, 0))
        adjustment = adjustment_by_student.get(student.id, {}).get(month)
        waived = float(adjustment.amount_waived if adjustment else 0)
        if charge is not None:
            expected = float(charge.amount_due)
        elif not has_ledger_for_month and (student.is_active or paid > 0 or waived > 0):
            # Historical month prior to BaceRentCharge rollout: fall back to
            # monthly_amount for active students (or inactive ones who paid/waived).
            expected = float(student.monthly_amount)
        elif paid > 0 or waived > 0:
            expected = 0.0
        else:
            continue
        property_id = (charge.bace_property_id if charge and charge.bace_property_id else student.bace_property_id)
        bucket = totals.setdefault(property_id, {"expected": 0.0, "paid": 0.0, "waived": 0.0, "pending": 0.0, "students": 0})
        bucket["students"] += 1
        bucket["expected"] += expected
        bucket["paid"] += paid
        bucket["waived"] += waived
        bucket["pending"] += max(expected - paid - waived, 0.0)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["BACE monthly accounting statement", month.strftime("%B %Y")])
    writer.writerow(["Property", "Students due", "Expected rent (Rs)", "Received (Rs)", "Waived (Rs)", "Balance due (Rs)"])
    grand_expected = grand_paid = grand_waived = grand_pending = 0.0
    for prop in properties:
        bucket = totals.get(prop.id, {})
        expected = bucket.get("expected", 0.0)
        paid = bucket.get("paid", 0.0)
        waived = bucket.get("waived", 0.0)
        pending = bucket.get("pending", 0.0)
        grand_expected += expected
        grand_paid += paid
        grand_waived += waived
        grand_pending += pending
        writer.writerow(csv_safe_row([prop.name, bucket.get("students", 0), expected, paid, waived, pending]))
    writer.writerow(["Total", "", grand_expected, grand_paid, grand_waived, grand_pending])
    return Response(
        output.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=BACE_Monthly_Statement_{month:%Y-%m}.csv"},
    )


@bp.route("/bace-payments/<int:payment_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def bace_payment_delete(payment_id):
    """Removes a mis-entered payment row. Nothing else references
    BaceRentPayment by id (the tracker recomputes from a fresh query every
    time), so deleting one just makes the tracker see less money paid --
    exactly the correction a genuine data-entry mistake needs."""
    payment = BaceRentPayment.query.get_or_404(payment_id)
    closed_redirect = _reject_closed_bace_month(payment.for_month)
    if closed_redirect:
        return closed_redirect
    student_name = payment.student.full_name if payment.student else "(unknown)"
    detail = f"Rs. {payment.amount_paid:,.2f} from '{student_name}' for {payment.for_month.strftime('%b %Y')}"
    db.session.delete(payment)
    db.session.commit()
    log_activity("bace_payment_delete", "bace_rent_payment", payment_id, f"Removed payment: {detail}")
    db.session.commit()
    flash("Payment deleted.")
    return redirect(url_for("admin.bace_payments"))


@bp.route("/bace-payments/<int:payment_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def bace_payment_edit(payment_id):
    """Correct or reassign a payment without deleting its audit trail.

    A payer's name/phone can belong to a parent or sibling, not the resident
    whose rent it covers.  The payment is therefore allowed to move to a
    different roster student (and consequently a different BACE property),
    while retaining the same payment row, source donation link and activity
    history.
    """
    payment = BaceRentPayment.query.get_or_404(payment_id)
    if request.method == "POST":
        student_id, student_error = _validated_id_from_form(request.form, "student_id", BaceStudent, "student")
        if student_error or not student_id:
            flash(student_error or "Choose the student this payment should be assigned to.")
            return redirect(url_for("admin.bace_payment_edit", payment_id=payment.id))
        student = BaceStudent.query.get(student_id)
        for_month, error = _parse_month(request.form.get("for_month"), "Month")
        amount_paid, amount_error = _parse_positive_amount(request.form.get("amount_paid"), "Amount")
        if error or amount_error:
            flash(error or amount_error)
            return redirect(url_for("admin.bace_payment_edit", payment_id=payment.id))
        closed_redirect = _reject_closed_bace_month(payment.for_month)
        if closed_redirect:
            return closed_redirect
        if for_month != payment.for_month:
            closed_redirect = _reject_closed_bace_month(for_month)
            if closed_redirect:
                return closed_redirect
        try:
            date_paid = datetime.datetime.strptime(request.form.get("date_paid", ""), "%Y-%m-%d").date()
        except ValueError:
            flash("Date paid must use YYYY-MM-DD.")
            return redirect(url_for("admin.bace_payment_edit", payment_id=payment.id))
        reference = (request.form.get("reference") or "").strip()[:200] or None
        mode = (request.form.get("mode") or "").strip()[:30] or None
        if reference:
            duplicate = BaceRentPayment.query.filter(
                BaceRentPayment.id != payment.id,
                BaceRentPayment.student_id == student.id,
                BaceRentPayment.for_month == for_month,
                BaceRentPayment.reference == reference,
            ).first()
            if duplicate:
                flash("That reference is already recorded for this student and month.")
                return redirect(url_for("admin.bace_payment_edit", payment_id=payment.id))
        # Preserve the source-donation ceiling when editing an allocation
        # linked to a BACE Contribution so a correction cannot exceed the
        # original contribution amount.
        if payment.source_donation_id:
            source_donation = Donation.query.get(payment.source_donation_id)
            if source_donation is not None:
                other_allocated = Decimal(
                    db.session.query(func.coalesce(func.sum(BaceRentPayment.amount_paid), 0))
                    .filter(
                        BaceRentPayment.source_donation_id == payment.source_donation_id,
                        BaceRentPayment.id != payment.id,
                    )
                    .scalar()
                    or 0
                )
                if other_allocated + Decimal(str(amount_paid)) > Decimal(source_donation.amount) + Decimal("0.005"):
                    max_allowed = max(Decimal(source_donation.amount) - other_allocated, Decimal("0"))
                    flash(
                        f"Cannot exceed the linked contribution amount of Rs. {source_donation.amount:,.2f} "
                        f"(at most Rs. {max_allowed:,.2f} available for this row)."
                    )
                    return redirect(url_for("admin.bace_payment_edit", payment_id=payment.id))
        before = (
            f"{payment.student.full_name if payment.student else '(deleted student)'}, "
            f"{payment.bace_property.name if payment.bace_property else '(no property)'}, "
            f"{payment.for_month:%b %Y}, Rs. {payment.amount_paid:,.2f}, "
            f"{payment.reference or 'no reference'}"
        )
        payment.student_id = student.id
        payment.bace_property_id = student.bace_property_id
        payment.for_month = for_month
        payment.amount_paid = amount_paid
        payment.date_paid = date_paid
        payment.mode = mode
        payment.reference = reference
        db.session.flush()
        bace_matching.reclamp_waiver_for_month(student, for_month)
        log_activity(
            "bace_payment_edit", "bace_rent_payment", payment.id,
            f"Corrected payment: {before} -> {student.full_name}, "
            f"{student.bace_property.name if student.bace_property else '(no property)'}, "
            f"{for_month:%b %Y}, Rs. {amount_paid:,.2f}, {reference or 'no reference'}",
        )
        db.session.commit()
        flash("Payment corrected. The tracker has been recalculated.")
        return redirect(url_for("admin.bace_payments"))
    students = BaceStudent.query.join(BaceProperty).order_by(
        BaceProperty.name, BaceStudent.status, BaceStudent.full_name,
    ).all()
    return render_template(
        "admin/bace_payment_edit.html", payment=payment, payment_modes=BACE_PAYMENT_MODES,
        students=students,
    )


@bp.route("/bace-months/<month>/close", methods=["POST"])
@login_required
@admin_role_required
def close_bace_month(month):
    for_month, error = _parse_month(month, "Month")
    current_month = bace_tracker.month_start(now_ist().date())
    if error or for_month >= current_month:
        flash("Only a completed month can be closed.")
    elif _bace_month_is_closed(for_month):
        flash(f"{for_month:%B %Y} is already closed.")
    else:
        db.session.add(BaceRentMonthClose(for_month=for_month, closed_by=current_user.username))
        log_activity("bace_month_close", "bace_rent_month", None, f"Closed {for_month:%B %Y}")
        db.session.commit()
        flash(f"{for_month:%B %Y} is closed. Payments and matching are now locked.")
    return redirect(url_for("admin.bace_dashboard"))


@bp.route("/bace-months/<month>/reopen", methods=["POST"])
@login_required
@admin_role_required
def reopen_bace_month(month):
    for_month, error = _parse_month(month, "Month")
    close = BaceRentMonthClose.query.filter_by(for_month=for_month).first() if not error else None
    if not close:
        flash("That month is not closed.")
    else:
        db.session.delete(close)
        log_activity("bace_month_reopen", "bace_rent_month", None, f"Reopened {for_month:%B %Y}")
        db.session.commit()
        flash(f"{for_month:%B %Y} reopened for corrections.")
    return redirect(url_for("admin.bace_dashboard"))


def _ensure_current_bace_rent_charges(today=None):
    """Create this month's ledger entries for active, due BACE students.

    The ledger begins at rollout: it never manufactures historical charges
    from a student's current rent amount. A unique constraint makes repeated
    visits safe, while recording the expected amount protects this month's
    accounting for historical months. The current month remains editable:
    it always follows the student's current monthly amount, so a rate edit
    made during this collection cycle is reflected immediately.
    """
    today = today or now_ist().date()
    month = bace_tracker.month_start(today)
    students = BaceStudent.query.filter(
        BaceStudent.status == "Active", BaceStudent.joined_month <= month,
    ).all()
    existing = {
        charge.student_id: charge for charge in BaceRentCharge.query.filter(
            BaceRentCharge.for_month == month,
            BaceRentCharge.student_id.in_([s.id for s in students]),
        ).all()
    } if students else {}
    created = 0
    updated = 0
    for student in students:
        charge = existing.get(student.id)
        if charge is None:
            db.session.add(BaceRentCharge(
                student_id=student.id, bace_property_id=student.bace_property_id,
                for_month=month, amount_due=student.monthly_amount,
            ))
            created += 1
        elif charge.amount_due != student.monthly_amount:
            charge.amount_due = student.monthly_amount
            updated += 1
        if charge is not None and charge.bace_property_id != student.bace_property_id:
            charge.bace_property_id = student.bace_property_id
            updated += 1
    if created or updated:
        db.session.commit()
    return month, len(students), created


def _bace_tracker_summary_from_request():
    """Shared by bace_tracker_grid() (the page) and export_bace_tracker()
    (its CSV) so the exported rows are always for exactly the date range
    and Active/Inactive scope currently on screen -- same convention as
    export_donations()/export_bace_contributions()."""
    today = now_ist().date()
    from_month, error = _parse_month(request.args.get("from"), "From month")
    if error:
        from_month = bace_tracker.add_months(bace_tracker.month_start(today), -5)
    to_month, error = _parse_month(request.args.get("to"), "Till month")
    if error:
        to_month = bace_tracker.month_start(today)
    if from_month > to_month:
        from_month, to_month = to_month, from_month
    months = bace_tracker.months_between(from_month, to_month)

    include_inactive = request.args.get("include_inactive") == "yes"
    bace_property_id = request.args.get("bace_property_id", type=int)
    # Scope is enforced server-side, not merely by hiding the dropdown.
    if current_user.role == "bace_viewer":
        bace_property_id = current_user.bace_property_id or -1
        include_inactive = False
    query = BaceStudent.query
    if not include_inactive:
        query = query.filter_by(status="Active")
    if bace_property_id:
        query = query.filter_by(bace_property_id=bace_property_id)
    # Joined and ordered by property name first, student name second, so
    # both the grid (grouped into a section per property -- "base-wise",
    # in the terms the students/donors are usually described in) and the
    # CSV export list every property's students together instead of one
    # flat alphabetical list mixing every BACE house.
    students = (
        query.join(BaceProperty, BaceStudent.bace_property_id == BaceProperty.id)
        .order_by(BaceProperty.name, BaceStudent.full_name)
        .all()
    )

    payments = BaceRentPayment.query.filter(
        BaceRentPayment.student_id.in_([s.id for s in students])
    ).all() if students else []
    _ensure_current_bace_rent_charges(today)
    charges = BaceRentCharge.query.filter(
        BaceRentCharge.student_id.in_([s.id for s in students])
    ).all() if students else []
    adjustments = BaceRentAdjustment.query.filter(
        BaceRentAdjustment.student_id.in_([s.id for s in students])
    ).all() if students else []

    summary = bace_tracker.build_rent_summary(
        students, payments, months, today=today, charges=charges, adjustments=adjustments,
    )
    return summary, months, from_month, to_month, today, include_inactive, bace_property_id


@bp.route("/bace-tracker/<int:student_id>/<month>/adjust", methods=["GET", "POST"])
@login_required
@admin_role_required
def bace_rent_adjustment(student_id, month):
    """Record a monthly note and/or approved waiver without faking payment.

    A payment remains a payment row; this separate, one-row-per-month record
    only reduces the amount still due.  That separation keeps collection
    totals truthful while allowing an approved concession to settle a month.
    """
    for_month, error = _parse_month(month, "Rent month")
    if error:
        abort(404)
    student = BaceStudent.query.get_or_404(student_id)
    today = now_ist().date()
    if for_month < bace_tracker.month_start(student.joined_month) or for_month > bace_tracker.month_start(today):
        flash("Remarks and waivers can only be recorded for a due month in this student's stay.")
        return redirect(url_for("admin.bace_tracker_grid"))

    return_to = _safe_bace_tracker_return_url(request.values.get("return_to"))
    adjustment_query = BaceRentAdjustment.query.filter_by(student_id=student.id, for_month=for_month)
    if request.method == "POST":
        adjustment_query = adjustment_query.with_for_update()
    adjustment = adjustment_query.first()

    charge = BaceRentCharge.query.filter_by(student_id=student.id, for_month=for_month).first()
    expected_amount = Decimal(charge.amount_due if charge else student.monthly_amount)
    paid_amount = db.session.query(func.coalesce(func.sum(BaceRentPayment.amount_paid), 0)).filter_by(
        student_id=student.id, for_month=for_month,
    ).scalar()
    paid_amount = Decimal(paid_amount or 0)

    if request.method == "POST":
        closed_redirect = _reject_closed_bace_month(for_month, "admin.bace_tracker_grid")
        if closed_redirect:
            return closed_redirect
        raw_waived = (request.form.get("amount_waived") or "0").strip()
        try:
            waived_amount = Decimal(raw_waived)
        except Exception:
            flash("Waived amount must be a valid number.")
            return redirect(url_for("admin.bace_rent_adjustment", student_id=student.id, month=for_month.strftime("%Y-%m")))
        if not waived_amount.is_finite() or waived_amount < 0:
            flash("Waived amount cannot be negative.")
            return redirect(url_for("admin.bace_rent_adjustment", student_id=student.id, month=for_month.strftime("%Y-%m")))
        remaining_before_waiver = max(expected_amount - paid_amount, Decimal("0"))
        if waived_amount > remaining_before_waiver:
            flash(
                f"The waiver cannot exceed the remaining Rs. {remaining_before_waiver:,.2f} "
                f"after actual payments for {for_month:%B %Y}."
            )
            return redirect(url_for("admin.bace_rent_adjustment", student_id=student.id, month=for_month.strftime("%Y-%m")))
        remarks = (request.form.get("remarks") or "").strip()[:500] or None
        if not waived_amount and not remarks:
            if adjustment:
                db.session.delete(adjustment)
                log_activity(
                    "bace_rent_adjustment_delete", "bace_rent_adjustment", adjustment.id,
                    f"Cleared adjustment for '{student.full_name}' in {for_month:%b %Y}",
                )
                db.session.commit()
            flash("Monthly remark/waiver cleared.")
        else:
            if not adjustment:
                adjustment = BaceRentAdjustment(
                    student_id=student.id, bace_property_id=student.bace_property_id,
                    for_month=for_month, recorded_by=current_user.username,
                )
                db.session.add(adjustment)
            adjustment.amount_waived = waived_amount
            adjustment.remarks = remarks
            adjustment.recorded_by = current_user.username
            db.session.flush()
            log_activity(
                "bace_rent_adjustment_save", "bace_rent_adjustment", adjustment.id,
                f"Set Rs. {waived_amount:,.2f} waiver for '{student.full_name}' in {for_month:%b %Y}"
                + (f": {remarks}" if remarks else ""),
            )
            db.session.commit()
            flash("Monthly remark and waiver saved. The tracker has been recalculated.")
        return redirect(return_to or url_for("admin.bace_tracker_grid"))

    return render_template(
        "admin/bace_rent_adjustment.html", student=student, for_month=for_month,
        expected_amount=expected_amount, paid_amount=paid_amount, adjustment=adjustment,
        remaining_before_waiver=max(expected_amount - paid_amount, Decimal("0")), return_to=return_to,
    )


@bp.route("/bace-tracker")
@login_required
def bace_tracker_grid():
    """Rows=students, columns=months, colour-coded from
    bace_tracker.build_rent_summary -- the computed equivalent of the
    spreadsheet's Tracker tab. Defaults to the trailing 6 months through
    this one (a wider window is one URL param away, not a hard cap the
    way the spreadsheet's pre-formatted columns were). Grouped into one
    section per BACE property (optionally narrowed to just one via the
    property filter) rather than a single flat alphabetical list, so
    "how many devotees does this property have, and where do they
    stand" is a glance rather than a scan."""
    summary, months, from_month, to_month, today, include_inactive, bace_property_id = (
        _bace_tracker_summary_from_request()
    )
    properties_query = BaceProperty.query.order_by(BaceProperty.name)
    if current_user.role == "bace_viewer":
        properties_query = properties_query.filter_by(id=current_user.bace_property_id or -1)
    properties = properties_query.all()

    return render_template(
        "admin/bace_tracker.html", summary=summary, months=months,
        from_month=from_month, to_month=to_month, today=today,
        include_inactive=include_inactive, bace_property_id=bace_property_id,
        properties=properties, bt=bace_tracker,
    )


@bp.route("/bace-tracker/export")
@login_required
def export_bace_tracker():
    """CSV of the Tracker grid, honoring whatever from/to/include_inactive
    is currently applied -- one row per student, one column per month
    (Paid/Partial/Pending/Upcoming/N-A, same labels the grid shows),
    plus Total Paid/Balance Due/Months Behind -- same convention as
    export_donations()/export_bace_contributions()."""
    summary, months, from_month, to_month, today, include_inactive, bace_property_id = (
        _bace_tracker_summary_from_request()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        ["Student", "Property", "Phone", "Email", "Monthly (Rs)"]
        + [m.strftime("%b %Y") for m in months]
        + ["Total Paid (Rs)", "Total Waived (Rs)", "Balance Due (Rs)", "Months Behind"]
    )
    for row in summary:
        student = row["student"]
        writer.writerow(csv_safe_row(
            [
                student.full_name,
                student.bace_property.name if student.bace_property else "",
                student.phone or "",
                student.email or "",
                float(student.monthly_amount),
            ]
            + [row["statuses"][m] for m in months]
            + [
                float(row["total_paid"]), float(row["total_waived"]),
                float(row["balance_due"]), row["months_behind"],
            ]
        ))

    filename = f"BACE_Tracker_{from_month.strftime('%Y-%m')}_to_{to_month.strftime('%Y-%m')}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"},
    )


@bp.route("/bace-dashboard")
@login_required
def bace_dashboard():
    """This month's totals at a glance, base-by-base, plus a full active
    roster with this month's status/balance/phone for the search box in
    the template to filter client-side -- the computed equivalent of the
    spreadsheet's Dashboard tab."""
    today = now_ist().date()
    this_month = bace_tracker.month_start(today)
    _month, ledger_count, ledger_created = _ensure_current_bace_rent_charges(today)

    students = BaceStudent.query.options(joinedload(BaceStudent.bace_property)).filter_by(status="Active").all()
    student_ids = [s.id for s in students]
    # Load all historical payments, charges, and adjustments for active
    # students (not just this_month) so build_rent_summary() computes the
    # true cumulative `balance_due` for the Student Lookup table, matching
    # the Tracker and Student Ledger.  This-month KPIs below still scope
    # strictly to `this_month`.
    payments = BaceRentPayment.query.filter(
        BaceRentPayment.student_id.in_(student_ids),
    ).all() if student_ids else []
    charges = BaceRentCharge.query.filter(
        BaceRentCharge.student_id.in_(student_ids),
    ).all() if student_ids else []
    adjustments = BaceRentAdjustment.query.filter(
        BaceRentAdjustment.student_id.in_(student_ids),
    ).all() if student_ids else []
    summary = bace_tracker.build_rent_summary(
        students, payments, [this_month], today=today, charges=charges, adjustments=adjustments,
    )

    due_rows = [row for row in summary if row["this_month_status"] != bace_tracker.STATUS_NA]
    expected = sum(float(row["this_month_expected"]) for row in due_rows)
    collected = sum(float(row["paid_amounts"].get(this_month, 0)) for row in due_rows)
    waived_amount = sum(float(row["waived_amounts"].get(this_month, 0)) for row in due_rows)
    pending_amount = sum(float(row["this_month_due"]) for row in due_rows)
    fully_paid = sum(
        1 for row in due_rows
        if row["this_month_status"] in (bace_tracker.STATUS_PAID, bace_tracker.STATUS_WAIVED)
    )
    partially_paid = sum(1 for row in due_rows if row["this_month_status"] == bace_tracker.STATUS_PARTIAL)
    not_paid = sum(1 for row in due_rows if row["this_month_status"] == bace_tracker.STATUS_PENDING)
    not_due = len(summary) - len(due_rows)

    by_property = {}
    for row in summary:
        prop_name = row["student"].bace_property.name if row["student"].bace_property else "(no property)"
        bucket = by_property.setdefault(
            prop_name,
            {"students": 0, "expected": 0.0, "collected": 0.0, "waived": 0.0, "pending": 0.0, "settled_capped": 0.0},
        )
        if row["this_month_status"] == bace_tracker.STATUS_NA:
            continue
        row_expected = float(row["this_month_expected"])
        row_due = float(row["this_month_due"])
        bucket["students"] += 1
        bucket["expected"] += row_expected
        bucket["collected"] += float(row["paid_amounts"].get(this_month, 0))
        bucket["waived"] += float(row["waived_amounts"].get(this_month, 0))
        bucket["pending"] += row_due
        bucket["settled_capped"] += max(row_expected - row_due, 0.0)
    base_rows = []
    for name, b in sorted(by_property.items()):
        pct = (b["settled_capped"] / b["expected"] * 100) if b["expected"] else 0
        base_rows.append({
            "name": name, "students": b["students"], "expected": b["expected"],
            "collected": b["collected"], "waived": b["waived"],
            "pending": b["pending"], "pct": pct,
        })

    # Reconciliation alerts: successful BACE contributions that have not yet
    # been fully allocated to rent payments need staff attention -- including
    # partially allocated contributions where part of the amount is still
    # unassigned.
    campaign = _bace_campaign_or_none()
    reconciliation = {"matched": 0, "unmatched": 0, "partial": 0}
    if campaign:
        allocated_by_donation = dict(
            db.session.query(
                BaceRentPayment.source_donation_id,
                func.coalesce(func.sum(BaceRentPayment.amount_paid), 0),
            )
            .filter(BaceRentPayment.source_donation_id.isnot(None))
            .group_by(BaceRentPayment.source_donation_id)
            .all()
        )
        all_success = Donation.query.options(joinedload(Donation.donor)).filter(
            Donation.campaign_id == campaign.id,
            Donation.status == "success",
        ).all()
        unrecorded_contributions = []
        for d in all_success:
            allocated = Decimal(allocated_by_donation.get(d.id) or 0)
            if allocated <= 0:
                unrecorded_contributions.append(d)
            elif allocated < Decimal(d.amount) - Decimal("0.005"):
                reconciliation["partial"] += 1
        matched = bace_matching.match_students(unrecorded_contributions)
        reconciliation["matched"] = len(matched)
        reconciliation["unmatched"] = len(unrecorded_contributions) - len(matched) + reconciliation["partial"]

    closed_months_set = {
        row.for_month for row in BaceRentMonthClose.query.all()
    }
    closeable_month = bace_tracker.add_months(this_month, -1)
    recent_completed_months = [
        {
            "month": bace_tracker.add_months(this_month, -offset),
            "closed": bace_tracker.add_months(this_month, -offset) in closed_months_set,
        }
        for offset in range(1, 7)
    ]

    return render_template(
        "admin/bace_dashboard.html", today=today, this_month=this_month, summary=summary,
        active_count=len(students), expected=expected, collected=collected,
        waived_amount=waived_amount, pending_amount=pending_amount, fully_paid=fully_paid, partially_paid=partially_paid,
        not_paid=not_paid, not_due=not_due, base_rows=base_rows, bt=bace_tracker,
        ledger_count=ledger_count, ledger_created=ledger_created,
        reconciliation=reconciliation,
        closeable_month=closeable_month,
        closed_month=closeable_month in closed_months_set,
        recent_completed_months=recent_completed_months,
    )


@bp.route("/bace-students/<int:student_id>/ledger")
@login_required
def bace_student_ledger(student_id):
    """One student's charge/payment history, newest month first."""
    student = BaceStudent.query.get_or_404(student_id)
    today = now_ist().date()
    _ensure_current_bace_rent_charges(today)
    this_month = bace_tracker.month_start(today)
    first_month = bace_tracker.month_start(student.joined_month)
    months = bace_tracker.months_between(first_month, this_month)
    payments = BaceRentPayment.query.filter_by(student_id=student.id).all()
    charges = BaceRentCharge.query.filter_by(student_id=student.id).all()
    adjustments = BaceRentAdjustment.query.filter_by(student_id=student.id).all()
    [summary] = bace_tracker.build_rent_summary(
        [student], payments, months, today=today, charges=charges, adjustments=adjustments,
    )
    rows = [
        {
            "month": month,
            "expected": summary["expected_amounts"][month],
            "paid": summary["paid_amounts"][month],
            "waived": summary["waived_amounts"][month],
            "adjustment": summary["adjustments"].get(month),
            "status": summary["statuses"][month],
        }
        for month in reversed(months)
    ]
    return render_template(
        "admin/bace_student_ledger.html", student=student, rows=rows,
        summary=summary, bt=bace_tracker,
        payment_link=url_for(
            "public.bace_rent_form", student=student.id,
            rent_for=bace_student_payment_token(student.id, current_app.config["SECRET_KEY"]),
            _external=True,
        ),
    )


@bp.route("/bace-pending")
@login_required
def bace_pending_list():
    """Every active student who is Pending or Partial this month, with a
    ready-to-send reminder drafted for each -- the computed equivalent of
    the spreadsheet's Pending List tab. There's no generic WhatsApp-send
    capability in this app (see whatsapp_utils.py -- only two fixed,
    pre-approved templates exist, for receipts and the daily report), so
    same as the spreadsheet: copy the drafted text, or use the wa.me link
    to open a chat with it pre-filled and hit send yourself."""
    today = now_ist().date()
    this_month = bace_tracker.month_start(today)
    _ensure_current_bace_rent_charges(today)

    students = BaceStudent.query.filter_by(status="Active").all()
    payments = BaceRentPayment.query.filter(
        BaceRentPayment.student_id.in_([s.id for s in students]),
        BaceRentPayment.for_month == this_month,
    ).all() if students else []
    charges = BaceRentCharge.query.filter(
        BaceRentCharge.student_id.in_([s.id for s in students]), BaceRentCharge.for_month == this_month,
    ).all() if students else []
    adjustments = BaceRentAdjustment.query.filter(
        BaceRentAdjustment.student_id.in_([s.id for s in students]), BaceRentAdjustment.for_month == this_month,
    ).all() if students else []
    summary = bace_tracker.build_rent_summary(
        students, payments, [this_month], today=today, charges=charges, adjustments=adjustments,
    )

    from whatsapp_utils import _to_e164
    base_url = (current_app.config.get("PUBLIC_BASE_URL") or "https://givetokrishna.com").rstrip("/")

    pending = []
    for row in summary:
        if row["this_month_status"] not in bace_tracker.OUTSTANDING_STATUSES:
            continue
        student = row["student"]
        due = float(row["this_month_due"])
        property_name = student.bace_property.name if student.bace_property else "BACE"
        token = bace_student_payment_token(student.id, current_app.config["SECRET_KEY"])
        pay_url = f"{base_url}/bace-rent?student={student.id}&rent_for={token}"
        message = (
            f"Hare Krishna {student.full_name}, your BACE rent contribution of "
            f"Rs {due:,.0f} for {this_month.strftime('%b-%Y')} ({property_name}) is still "
            f"{row['this_month_status'].lower()}. Kindly contribute at "
            f"{pay_url} at your earliest convenience. "
            "Thank you! Hare Krishna."
        )
        wa_link = None
        if student.phone:
            import urllib.parse
            wa_link = f"https://wa.me/{_to_e164(student.phone)}?text={urllib.parse.quote(message)}"
        pending.append({
            "student": student, "status": row["this_month_status"], "due": due,
            "message": message, "wa_link": wa_link,
        })
    pending.sort(key=lambda p: p["student"].full_name)

    combined = "\n\n".join(p["message"] for p in pending)

    return render_template(
        "admin/bace_pending.html", pending=pending, this_month=this_month,
        today=today, combined=combined,
    )


@bp.route("/daily-report-recipients", methods=["GET", "POST"])
@login_required
@admin_role_required
def daily_report_recipients():
    """Who the 4 AM daily collection report (today/week/month/campaign-wise
    -- see daily_report_utils.py) is emailed and WhatsApp'd to. Admin-only,
    same reasoning as Manage Users/Data Backup: this list controls where
    collection figures get sent, not day-to-day donation entry."""
    if request.method == "POST":
        contact_type = request.form.get("contact_type", "").strip()
        value = request.form.get("value", "").strip()
        frequency = request.form.get("frequency", "daily").strip() or "daily"
        if contact_type not in ("email", "whatsapp"):
            flash("Choose a valid contact type.")
            return redirect(url_for("admin.daily_report_recipients"))
        if frequency not in REPORT_FREQUENCIES:
            flash("Choose a valid frequency.")
            return redirect(url_for("admin.daily_report_recipients"))

        if contact_type == "email":
            if "@" not in value or "." not in value.split("@")[-1]:
                flash(f"'{value}' doesn't look like a valid email address.")
                return redirect(url_for("admin.daily_report_recipients"))
        else:
            if not is_valid_phone(value):
                flash(f"'{value}' doesn't look like a valid phone number. Use a 10-digit Indian mobile number, or + and country code for a foreign number.")
                return redirect(url_for("admin.daily_report_recipients"))
            value = normalize_phone(value)

        if DailyReportRecipient.query.filter_by(contact_type=contact_type, value=value).first():
            flash(f"'{value}' is already on the {contact_type} list.")
            return redirect(url_for("admin.daily_report_recipients"))

        db.session.add(DailyReportRecipient(contact_type=contact_type, value=value, frequency=frequency))
        log_activity("daily_report_recipient_add", target_type="daily_report_recipient", details=f"{contact_type}:{value}:{frequency}")
        db.session.commit()
        flash(f"Added {value} to the daily report {contact_type} list.")
        return redirect(url_for("admin.daily_report_recipients"))

    recipients = DailyReportRecipient.query.order_by(
        DailyReportRecipient.contact_type, DailyReportRecipient.value
    ).all()
    return render_template(
        "admin/daily_report_recipients.html",
        recipients=recipients,
        frequencies=REPORT_FREQUENCIES,
    )


@bp.route("/daily-report-recipients/<int:recipient_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_daily_report_recipient(recipient_id):
    recipient = DailyReportRecipient.query.get_or_404(recipient_id)
    recipient.is_active = not recipient.is_active
    db.session.commit()
    return redirect(url_for("admin.daily_report_recipients"))


@bp.route("/daily-report-recipients/<int:recipient_id>/frequency", methods=["POST"])
@login_required
@admin_role_required
def update_daily_report_recipient_frequency(recipient_id):
    recipient = DailyReportRecipient.query.get_or_404(recipient_id)
    frequency = request.form.get("frequency", "").strip()
    if frequency not in REPORT_FREQUENCIES:
        flash("Choose a valid frequency.")
        return redirect(url_for("admin.daily_report_recipients"))
    recipient.frequency = frequency
    log_activity(
        "daily_report_recipient_frequency_update",
        target_type="daily_report_recipient",
        details=f"{recipient.contact_type}:{recipient.value} -> {frequency}",
    )
    db.session.commit()
    flash(f"Updated {recipient.value} to {frequency}.")
    return redirect(url_for("admin.daily_report_recipients"))


@bp.route("/daily-report-recipients/<int:recipient_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def daily_report_recipient_delete(recipient_id):
    recipient = DailyReportRecipient.query.get_or_404(recipient_id)
    log_activity("daily_report_recipient_delete", target_type="daily_report_recipient", details=f"{recipient.contact_type}:{recipient.value}")
    db.session.delete(recipient)
    db.session.commit()
    flash(f"Removed {recipient.value} from the daily report {recipient.contact_type} list.")
    return redirect(url_for("admin.daily_report_recipients"))


def _send_daily_report_now_background(app, report_date, force):
    """Runs on a background thread (or inline under TESTING) -- see
    send_daily_report_now below for why this isn't inline on the request."""
    with app.app_context():
        try:
            from daily_report_utils import send_report
            send_report(app, report_date=report_date, force=force)
        except Exception:
            app.logger.exception("Manually triggered daily report send failed")


@bp.route("/daily-report-recipients/send-now", methods=["POST"])
@login_required
@admin_role_required
def send_daily_report_now():
    """"Send Report Now" button on this page -- runs the same
    daily_report_utils.send_report() the 4 AM Cron Job normally triggers
    (see public.internal_daily_report_send), just kicked off here instead
    of on a schedule. Useful right after an automatic run failed (see
    config.py's INTERNAL_TASK_TOKEN docstring for that story) or just to
    see today's figures without waiting for tomorrow's run.

    Backgrounded for the same reason as _send_receipt_notifications_background
    elsewhere in this file: up to 3 retries each on email and on every
    WhatsApp recipient (utils.retry()) can add up to roughly a minute if
    SMTP/WhatsApp are genuinely unreachable -- comfortably past gunicorn's
    worker timeout, and exactly the situation an admin is most likely to
    reach for this button during. The actual result lands in the Activity
    Log (Admin -> Activity Log) a few seconds after this redirect, same as
    every automatic run's outcome always does.

    Always forces a resend (force=True) -- this used to skip silently if
    today's report already had an entry (even a failed one), which turned
    out to make it useless for its actual purpose: confirming a fix works
    right after diagnosing a failure, rather than waiting for tomorrow's
    automatic run. A separate "Force Resend" button used to exist for
    that case; since a plain click was never actually wanted otherwise,
    it's simpler as the one button's only behaviour. Every click really
    does send real email/WhatsApp to every active recipient, regardless
    of what already went out today -- the confirm dialog on this button
    (see the template) says so."""
    log_activity("daily_report_manual_trigger", target_type="daily_report")
    db.session.commit()

    app = current_app._get_current_object()
    if app.config.get("TESTING"):
        _send_daily_report_now_background(app, None, True)
    else:
        threading.Thread(target=_send_daily_report_now_background, args=(app, None, True), daemon=True).start()

    flash("Daily report send triggered -- check Activity Log in a few seconds for the result.")
    return redirect(url_for("admin.daily_report_recipients"))


@bp.route("/birthday-alert-recipients", methods=["GET", "POST"])
@login_required
@admin_role_required
def birthday_alert_recipients():
    """Manage the contacts who receive the daily donor birthday reminder."""
    if request.method == "POST":
        contact_type = request.form.get("contact_type", "").strip()
        value = request.form.get("value", "").strip()
        if contact_type not in ("email", "whatsapp"):
            flash("Choose a valid contact type.")
            return redirect(url_for("admin.birthday_alert_recipients"))
        if contact_type == "email":
            if "@" not in value or "." not in value.split("@")[-1]:
                flash(f"'{value}' doesn't look like a valid email address.")
                return redirect(url_for("admin.birthday_alert_recipients"))
        else:
            if not is_valid_phone(value):
                flash("Use a valid 10-digit Indian mobile number, or + and country code for a foreign number.")
                return redirect(url_for("admin.birthday_alert_recipients"))
            value = normalize_phone(value)
        if BirthdayAlertRecipient.query.filter_by(contact_type=contact_type, value=value).first():
            flash(f"'{value}' is already on the {contact_type} list.")
            return redirect(url_for("admin.birthday_alert_recipients"))
        db.session.add(BirthdayAlertRecipient(contact_type=contact_type, value=value))
        log_activity("birthday_alert_recipient_add", target_type="birthday_alert_recipient", details=f"{contact_type}:{value}")
        db.session.commit()
        flash(f"Added {value} to the birthday alert {contact_type} list.")
        return redirect(url_for("admin.birthday_alert_recipients"))

    recipients = BirthdayAlertRecipient.query.order_by(
        BirthdayAlertRecipient.contact_type, BirthdayAlertRecipient.value
    ).all()
    return render_template("admin/birthday_alert_recipients.html", recipients=recipients)


@bp.route("/birthday-alert-recipients/<int:recipient_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_birthday_alert_recipient(recipient_id):
    recipient = BirthdayAlertRecipient.query.get_or_404(recipient_id)
    recipient.is_active = not recipient.is_active
    log_activity("birthday_alert_recipient_toggle", target_type="birthday_alert_recipient", target_id=recipient.id,
                 details=f"{recipient.contact_type}:{recipient.value} active={recipient.is_active}")
    db.session.commit()
    return redirect(url_for("admin.birthday_alert_recipients"))


@bp.route("/birthday-alert-recipients/<int:recipient_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def birthday_alert_recipient_delete(recipient_id):
    recipient = BirthdayAlertRecipient.query.get_or_404(recipient_id)
    log_activity("birthday_alert_recipient_delete", target_type="birthday_alert_recipient", target_id=recipient.id,
                 details=f"{recipient.contact_type}:{recipient.value}")
    db.session.delete(recipient)
    db.session.commit()
    flash(f"Removed {recipient.value} from the birthday alert {recipient.contact_type} list.")
    return redirect(url_for("admin.birthday_alert_recipients"))


def _send_birthday_alert_now_background(app):
    with app.app_context():
        try:
            from birthday_alert_utils import send_birthday_alert
            send_birthday_alert(app, force=True)
        except Exception:
            app.logger.exception("Manually triggered birthday alert failed")


@bp.route("/birthday-alert-recipients/send-now", methods=["POST"])
@login_required
@admin_role_required
def send_birthday_alert_now():
    """Send today's real birthday reminder now, for a safe end-to-end check."""
    log_activity("birthday_alert_manual_trigger", target_type="birthday_alert")
    db.session.commit()
    app = current_app._get_current_object()
    if app.config.get("TESTING"):
        _send_birthday_alert_now_background(app)
    else:
        threading.Thread(target=_send_birthday_alert_now_background, args=(app,), daemon=True).start()
    flash("Birthday alert triggered -- check Activity Log in a few seconds for the result.")
    return redirect(url_for("admin.birthday_alert_recipients"))


def _bace_campaign_or_none():
    """The single "BACE Contribution" campaign that public.bace_rent_form()
    fixes every BACE donation to -- see that route for the same lookup.
    None if the campaign hasn't been set up yet, in which case the log
    page below just shows "no campaign configured" instead of erroring."""
    return Campaign.query.filter_by(name="BACE Contribution").first()


def _apply_bace_contribution_filters(query):
    """Same shape as _apply_donations_filters, but scoped to the BACE
    Contribution campaign and with an extra bace_property_id filter so
    staff can pull up "which BACE has made contribution" for one specific
    property. Shared by the log page and its CSV export."""
    status = request.args.get("status", "success")
    if status != "all":
        query = query.filter_by(status=status)

    bace_property_id = request.args.get("bace_property_id", type=int)
    if bace_property_id:
        query = query.filter_by(bace_property_id=bace_property_id)

    # Find a contribution by the information an administrator is most
    # likely to receive in a call: donor name/phone, receipt number, or a
    # Razorpay payment/order ID. Keeping this in the shared filter means
    # the CSV export always matches the on-screen result.
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            Donation.donor.has(Donor.full_name.ilike(like))
            | Donation.donor.has(Donor.phone.ilike(like))
            | Donation.donor.has(Donor.email.ilike(like))
            | Donation.receipt_number.ilike(like)
            | Donation.razorpay_payment_id.ilike(like)
            | Donation.razorpay_order_id.ilike(like)
        )

    date_from_raw = request.args.get("date_from") or ""
    date_to_raw = request.args.get("date_to") or ""
    try:
        if date_from_raw:
            date_from = datetime.datetime.strptime(date_from_raw, "%Y-%m-%d")
            online_start, _ = ist_day_bounds_utc(date_from.date())
            query = query.filter(
                or_(
                    and_(Donation.payment_mode == "online", Donation.donation_date >= online_start),
                    and_(Donation.payment_mode != "online", Donation.donation_date >= date_from),
                )
            )
        if date_to_raw:
            date_to = datetime.datetime.strptime(date_to_raw, "%Y-%m-%d")
            _, online_end = ist_day_bounds_utc(date_to.date())
            offline_end = date_to + datetime.timedelta(days=1)
            query = query.filter(
                or_(
                    and_(Donation.payment_mode == "online", Donation.donation_date < online_end),
                    and_(Donation.payment_mode != "online", Donation.donation_date < offline_end),
                )
            )
    except ValueError:
        date_from_raw = date_to_raw = ""

    return query, {
        "status": status, "bace_property_id": bace_property_id,
        "q": q, "date_from": date_from_raw, "date_to": date_to_raw,
    }


@bp.route("/bace-contributions/<int:donation_id>/record-rent-payment", methods=["POST"])
@login_required
@admin_role_required
def record_bace_rent_payment(donation_id):
    """Manual trigger for bace_matching.record_matched_donation() on one
    donation -- most donations never need this button at all now (see
    _create_offline_donation() and public._finalize_success(), which call
    the same function automatically the moment a BACE Contribution
    donation succeeds). This route exists for the donations that couldn't
    auto-record at the time -- the donor wasn't on the roster yet, most
    commonly -- so once they're added, this (or the "Record all matched"
    bulk action below) catches them up."""
    return_to = _safe_bace_contributions_return_url(request.form.get("return_to"))
    contribution_logs = return_to or url_for("admin.bace_contributions")
    donation = Donation.query.get_or_404(donation_id)
    if donation.status != "success":
        flash("Only successful BACE Contribution donations can be recorded as rent payments.")
        return redirect(contribution_logs)

    if BaceRentPayment.query.filter_by(source_donation_id=donation.id).first():
        flash("This donation has already been recorded as a rent payment.")
        return redirect(contribution_logs)

    # Some older BACE Contribution imports predate the BACE-property field.
    # The log can still identify one exact student from phone/email, but the
    # generic matcher correctly refuses to create a payment until a property
    # is present.  For this manual, admin-only action it is safe to backfill
    # that missing property from the uniquely matched student's roster row.
    student = bace_matching.match_students([donation]).get(donation.id)
    if not student:
        flash(
            "Couldn't find exactly one BACE student whose phone or email matches this "
            "donor -- add them to the roster first (or fix the roster if two students "
            "share this contact detail), then try again."
        )
        return redirect(contribution_logs)

    donation_date = to_ist(donation.donation_date) if donation.payment_mode == "online" else donation.donation_date
    for_month = bace_tracker.month_start(donation_date.date())
    if _bace_month_is_closed(for_month):
        flash(
            f"{for_month:%B %Y} has been closed after verification. "
            "Reopen it on the BACE Dashboard before recording rent payments for that month."
        )
        return redirect(contribution_logs)

    if not donation.bace_property_id:
        donation.bace_property_id = student.bace_property_id

    payment = bace_matching.record_matched_donation(donation, student=student)
    if not payment:
        flash("This donation could not be recorded (it may already have been recorded).")
        db.session.rollback()
        return redirect(contribution_logs)

    db.session.commit()
    flash(
        f"Recorded Rs. {donation.amount:,.2f} from '{payment.student.full_name}' for "
        f"{payment.for_month.strftime('%b %Y')}. If that's the wrong month, delete it from "
        "the Payments Log and re-enter it there instead."
    )
    return redirect(contribution_logs)


@bp.route("/bace-contributions/<int:donation_id>/allocate-rent", methods=["GET", "POST"])
@login_required
@admin_role_required
def allocate_bace_contribution_rent(donation_id):
    """Explicitly allocate one BACE contribution across students/months.

    Shared family phones and a payer paying rent on someone else's behalf
    are normal, so automatic donor matching must never be the only route.
    Each allocation creates a normal BaceRentPayment linked to the one
    source donation; the source amount is a hard ceiling, while the
    donation/receipt itself remains unmodified.
    """
    # Only the write path needs a row lock.  It serializes concurrent
    # allocation submissions so two administrators cannot both spend the
    # same remaining contribution balance, without holding a lock while an
    # administrator simply reviews the allocation screen.
    donation_query = Donation.query.filter_by(id=donation_id)
    if request.method == "POST":
        donation_query = donation_query.with_for_update()
    donation = donation_query.first_or_404()
    campaign = _bace_campaign_or_none()
    if donation.status != "success" or not campaign or donation.campaign_id != campaign.id:
        abort(404)

    return_to = _safe_bace_contributions_return_url(request.values.get("return_to"))
    allocations = BaceRentPayment.query.filter_by(source_donation_id=donation.id).order_by(
        BaceRentPayment.for_month, BaceRentPayment.date_paid, BaceRentPayment.id,
    ).all()
    allocated_total = sum((Decimal(payment.amount_paid) for payment in allocations), Decimal("0"))
    remaining = Decimal(donation.amount) - allocated_total

    if request.method == "POST":
        student_ids = request.form.getlist("student_id")
        for_months = request.form.getlist("for_month")
        amounts = request.form.getlist("amount_paid")
        if not student_ids or not (len(student_ids) == len(for_months) == len(amounts)):
            flash("Add at least one complete student, month and amount allocation.")
            return redirect(url_for("admin.allocate_bace_contribution_rent", donation_id=donation.id))

        new_rows = []
        for student_id_raw, for_month_raw, amount_raw in zip(student_ids, for_months, amounts):
            try:
                student_id = int(student_id_raw)
            except (TypeError, ValueError):
                flash("Choose a BACE student for every allocation.")
                return redirect(url_for("admin.allocate_bace_contribution_rent", donation_id=donation.id))
            student = BaceStudent.query.get(student_id)
            for_month, month_error = _parse_month(for_month_raw, "Rent month")
            amount_paid, amount_error = _parse_positive_amount(amount_raw, "Allocation amount")
            if not student or month_error or amount_error:
                flash(month_error or amount_error or "Choose a valid BACE student.")
                return redirect(url_for("admin.allocate_bace_contribution_rent", donation_id=donation.id))
            if _bace_month_is_closed(for_month):
                flash(
                    f"{for_month:%B %Y} has been closed after verification. "
                    "Reopen it before allocating a contribution to that month."
                )
                return redirect(url_for("admin.allocate_bace_contribution_rent", donation_id=donation.id))
            new_rows.append((student, for_month, Decimal(str(amount_paid))))

        new_total = sum((amount for _student, _month, amount in new_rows), Decimal("0"))
        if new_total > remaining + Decimal("0.005"):
            flash(
                f"These allocations total Rs. {new_total:,.2f}, but only Rs. {remaining:,.2f} "
                "of this contribution remains available."
            )
            return redirect(url_for("admin.allocate_bace_contribution_rent", donation_id=donation.id))

        donation_date = to_ist(donation.donation_date) if donation.payment_mode == "online" else donation.donation_date
        source_reference = f"BACE Contribution {donation.receipt_number or ('#' + str(donation.id))}"
        for student, for_month, amount_paid in new_rows:
            payment = BaceRentPayment(
                student_id=student.id,
                bace_property_id=student.bace_property_id,
                for_month=for_month,
                amount_paid=amount_paid,
                date_paid=donation_date.date(),
                mode="Online (givetokrishna.com)" if donation.payment_mode == "online" else (donation.payment_mode or "").replace("_", " ").title() or None,
                recorded_by=current_user.username,
                reference=source_reference,
                source_donation_id=donation.id,
            )
            db.session.add(payment)
            db.session.flush()
            bace_matching.reclamp_waiver_for_month(student, for_month)
            log_activity(
                "bace_contribution_allocate", "bace_rent_payment", payment.id,
                f"Allocated Rs. {amount_paid:,.2f} from contribution {donation.receipt_number or donation.id} "
                f"to '{student.full_name}' for {for_month:%b %Y}",
            )
        db.session.commit()
        flash(f"Allocated Rs. {new_total:,.2f}. Rs. {remaining - new_total:,.2f} remains from this contribution.")
        return redirect(return_to or url_for("admin.allocate_bace_contribution_rent", donation_id=donation.id))

    students = BaceStudent.query.options(joinedload(BaceStudent.bace_property)).join(BaceProperty).order_by(
        BaceStudent.status, BaceProperty.name, BaceStudent.full_name,
    ).all()
    return render_template(
        "admin/bace_contribution_allocate.html", donation=donation, allocations=allocations,
        allocated_total=allocated_total, remaining=remaining, students=students,
        today=now_ist().date(), return_to=return_to,
    )


@bp.route("/bace-contributions/record-all-matched", methods=["POST"])
@login_required
@admin_role_required
def record_all_matched_bace_rent_payments():
    """One click for every currently matched, not-yet-recorded BACE
    Contribution donation at once, not just one row at a time -- for
    catching up a backlog (e.g. right after adding several students to
    the roster) without clicking "Record as rent payment" N times.
    Ignores whatever filter is currently applied on the page and always
    covers every successful BACE Contribution donation -- the point is to
    catch up everything that can be, not just what's on screen.

    Excludes already-recorded donations at the SQL level rather than
    loading the whole campaign's history into memory and filtering in
    Python -- now that most donations auto-record themselves the instant
    they succeed, this route should usually only be pulling in the small
    number of edge cases (donor added to the roster after their donation,
    legacy imports, etc), not the campaign's full history every time."""
    campaign = _bace_campaign_or_none()
    if campaign is None:
        flash("The BACE Contribution campaign isn't set up yet.")
        return redirect(url_for("admin.bace_properties"))

    already_recorded_ids = db.session.query(BaceRentPayment.source_donation_id).filter(
        BaceRentPayment.source_donation_id.isnot(None)
    )
    donations = Donation.query.filter(
        Donation.campaign_id == campaign.id,
        Donation.status == "success",
        ~Donation.id.in_(already_recorded_ids),
    ).all()
    created = bace_matching.record_all_matched(donations)
    db.session.commit()

    if created:
        flash(f"Recorded {len(created)} rent payment(s) from matched BACE Contribution donations.")
    else:
        flash("Nothing to record -- every matched donation is already recorded, or none matched a student yet.")
    return redirect(url_for("admin.bace_contributions"))


@bp.route("/bace-contributions")
@login_required
def bace_contributions():
    """Dedicated log for BACE Contribution donations -- unlike the general
    Donations Log (which only shows the parent campaign name), this shows
    which specific BACE property each contribution was for, plus a
    per-property running total so "which BACE has made contribution" is
    answered at a glance instead of needing to open each row."""
    campaign = _bace_campaign_or_none()
    properties = BaceProperty.query.order_by(BaceProperty.name).all()

    if campaign is None:
        return render_template(
            "admin/bace_contributions.html", campaign=None, properties=properties,
            donations=[], pagination=None, summary=[], status="success", bace_property_id=None,
            q="", date_from="", date_to="", matched_students={}, already_recorded={},
            recordable_month={}, edit_before_saving_links={}, add_to_roster_links={},
        )

    base_query = Donation.query.filter_by(campaign_id=campaign.id)

    # Per-property totals -- always computed off successful donations only
    # (a failed/pending/cancelled row never actually collected anything),
    # independent of whatever status filter is applied to the table below.
    summary_rows = (
        db.session.query(
            BaceProperty.id, BaceProperty.name, BaceProperty.is_active,
            func.coalesce(func.sum(Donation.amount), 0),
            func.count(Donation.id),
        )
        .outerjoin(
            Donation,
            (Donation.bace_property_id == BaceProperty.id)
            & (Donation.campaign_id == campaign.id)
            & (Donation.status == "success"),
        )
        .group_by(BaceProperty.id, BaceProperty.name, BaceProperty.is_active)
        .order_by(BaceProperty.name)
        .all()
    )
    summary = [
        {"id": pid, "name": name, "is_active": is_active, "total": total, "count": count}
        for pid, name, is_active, total, count in summary_rows
    ]

    query, filters = _apply_bace_contribution_filters(base_query)
    query = query.options(joinedload(Donation.donor), joinedload(Donation.bace_property)).order_by(Donation.donation_date.desc())
    page = request.args.get("page", 1, type=int)
    pagination = query.paginate(page=page, per_page=DONATIONS_PER_PAGE, error_out=False)

    matched_students = bace_matching.match_students(pagination.items)

    # Which of these donations already have a rent payment recorded
    # against them -- record_bace_rent_payment() sets source_donation_id,
    # so this is how the page tells "already recorded" apart from
    # "matched but not recorded yet" instead of offering the action again.
    already_recorded = defaultdict(list)
    if pagination.items:
        for payment in BaceRentPayment.query.options(joinedload(BaceRentPayment.student)).filter(
            BaceRentPayment.source_donation_id.in_([d.id for d in pagination.items])
        ).order_by(BaceRentPayment.for_month, BaceRentPayment.id).all():
            already_recorded[payment.source_donation_id].append(payment)
    allocation_totals = {
        donation_id: sum((Decimal(payment.amount_paid) for payment in payments), Decimal("0"))
        for donation_id, payments in already_recorded.items()
    }

    # For each matched, successful, not-yet-recorded donation: the exact
    # month record_bace_rent_payment() would use (derived from the
    # donation's own date), shown next to the one-click button so staff
    # can see what they're about to record before clicking -- and a
    # fallback link to the Payments Log's own form (bace_payments()'s
    # prefill_* params) for the rarer case where that derived month is
    # wrong and it needs to be entered differently instead.
    recordable_month = {}
    edit_before_saving_links = {}
    add_to_roster_links = {}
    manual_record_links = {}
    contribution_logs_return_url = url_for(
        "admin.bace_contributions",
        page=page,
        bace_property_id=filters["bace_property_id"],
        status=filters["status"],
        q=filters["q"],
        date_from=filters["date_from"],
        date_to=filters["date_to"],
    )
    for d in pagination.items:
        if d.status != "success" or d.id in already_recorded:
            continue
        student = matched_students.get(d.id)
        if student:
            donation_date = to_ist(d.donation_date) if d.payment_mode == "online" else d.donation_date
            recordable_month[d.id] = bace_tracker.month_start(donation_date.date())
            edit_before_saving_links[d.id] = url_for(
                "admin.bace_payments",
                prefill_student_id=student.id,
                prefill_amount=float(d.amount),
                prefill_date=donation_date.date().isoformat(),
                prefill_mode="Online (givetokrishna.com)" if d.payment_mode == "online" else None,
                prefill_reference=f"BACE Contribution {d.receipt_number or ('#' + str(d.id))}",
                prefill_note=(
                    f"Pre-filled from a BACE Contribution donation by {d.donor.full_name} -- "
                    "confirm which month this covers before saving."
                ),
                prefill_source_donation_id=d.id,
                return_to=contribution_logs_return_url,
            )
        elif d.bace_property_id:
            # No roster match -- most likely because this donor simply
            # isn't on the BACE Students roster yet (a new resident, or the
            # roster hasn't been backfilled). Offer to add them straight
            # from what this donation already knows, rather than sending
            # staff to retype the same name/phone/email on the Students
            # page. Only offered when the donation names a property --
            # BaceStudent.bace_property_id is required, so there'd be
            # nothing to preselect otherwise.
            add_to_roster_links[d.id] = url_for(
                "admin.bace_students",
                prefill_full_name=d.donor.full_name,
                prefill_phone=d.donor.phone,
                prefill_email=d.donor.email,
                prefill_bace_property_id=d.bace_property_id,
            )

        # No automatic match must never mean money cannot be reconciled.
        # Rather than guessing a student from a similar name, let an admin
        # select the correct roster entry in the Payments Log.  The source
        # donation is retained so it cannot be recorded twice.
        if not student:
            donation_date = to_ist(d.donation_date) if d.payment_mode == "online" else d.donation_date
            manual_record_links[d.id] = url_for(
                "admin.bace_payments",
                prefill_amount=float(d.amount),
                prefill_date=donation_date.date().isoformat(),
                prefill_mode="Online (givetokrishna.com)" if d.payment_mode == "online" else None,
                prefill_reference=f"BACE Contribution {d.receipt_number or ('#' + str(d.id))}",
                prefill_note=(
                    f"No automatic roster match for {d.donor.full_name}. "
                    "Choose the correct BACE student before saving."
                ),
                prefill_source_donation_id=d.id,
                return_to=contribution_logs_return_url,
            )

    return render_template(
        "admin/bace_contributions.html", campaign=campaign, properties=properties,
        donations=pagination.items, pagination=pagination, summary=summary,
        matched_students=matched_students, already_recorded=already_recorded,
        allocation_totals=allocation_totals,
        recordable_month=recordable_month, edit_before_saving_links=edit_before_saving_links,
        add_to_roster_links=add_to_roster_links,
        manual_record_links=manual_record_links,
        contribution_logs_return_url=contribution_logs_return_url, **filters,
    )


@bp.route("/bace-contributions/export")
@login_required
def export_bace_contributions():
    """CSV export of the BACE Contribution log, honoring whatever
    property/status/date filters are currently applied -- same convention
    as export_donations()."""
    campaign = _bace_campaign_or_none()
    if campaign is None:
        flash("The BACE Contribution campaign isn't set up yet.")
        return redirect(url_for("admin.bace_properties"))

    query, _filters = _apply_bace_contribution_filters(Donation.query.filter_by(campaign_id=campaign.id))
    # A receipt PDF can be several MB and is not a CSV column.  Defer it
    # and iterate in batches so an export cannot OOM a 512 MB web worker.
    rows = query.options(defer(Donation.receipt_pdf)).order_by(
        Donation.donation_date.desc()
    ).yield_per(100)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Receipt No", "Date", "Status", "BACE Property", "Donor Name", "Phone", "Email", "PAN", "Address",
        "Amount", "Payment Mode", "Payment ID", "Order ID", "Recorded By", "Remarks",
    ])
    for d in rows:
        donor = d.donor
        date_str = (
            to_ist(d.donation_date).strftime("%d-%m-%Y %H:%M")
            if d.payment_mode == "online"
            else d.donation_date.strftime("%d-%m-%Y")
        )
        writer.writerow(csv_safe_row([
            d.receipt_number or "",
            date_str,
            d.status,
            d.bace_property.name if d.bace_property else "",
            donor.full_name,
            donor.phone or "",
            donor.email or "",
            donor.pan or "",
            donor.address or "",
            float(d.amount),
            d.payment_mode,
            d.razorpay_payment_id or "",
            d.razorpay_order_id or "",
            d.recorded_by or "",
            d.remarks or "",
        ]))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=BACE_Contributions.csv"},
    )


def _dhoti_kurta_campaign_or_none():
    """The single "Dhoti Kurta Contribution" campaign that
    public.dhoti_kurta_form() fixes every contribution to -- see that
    route for the same lookup. None if the campaign hasn't been set up
    yet (a fresh install that skipped seed.py/migrations), in which case
    the log page below just shows "no campaign configured" instead of
    erroring."""
    return Campaign.query.filter_by(name="Dhoti Kurta Contribution").first()


def _apply_dhoti_kurta_filters(query):
    """Same status/date-range-preset shape as _apply_donations_filters,
    scoped to the Dhoti Kurta Contribution campaign, plus a free-text
    search box over the donor's name/phone -- this log's whole reason to
    exist is a *quick* answer to "did so-and-so's contribution come
    through", so search matters more here than on the general Donations
    Log. Shared by the log page and its CSV export so the two can never
    show different rows for the same filters."""
    status = request.args.get("status", "success")
    if status != "all":
        query = query.filter_by(status=status)

    search = (request.args.get("q") or "").strip()
    if search:
        query = query.join(Donor, Donation.donor_id == Donor.id).filter(
            db.or_(Donor.full_name.ilike(f"%{search}%"), Donor.phone.ilike(f"%{search}%"))
        )

    date_from_raw = request.args.get("date_from") or ""
    date_to_raw = request.args.get("date_to") or ""
    date_range = request.args.get("range") or ""
    if date_from_raw or date_to_raw:
        date_range = "custom"
    elif not date_range:
        date_range = "this_month"

    if date_range not in ("custom", "all"):
        today = datetime.date.today()
        start = end = None
        if date_range == "this_month":
            start, end = today.replace(day=1), today
        elif date_range == "last_month":
            end = today.replace(day=1) - datetime.timedelta(days=1)
            start = end.replace(day=1)
        elif date_range == "last_3_months":
            month, year = today.month - 2, today.year
            if month <= 0:
                month, year = month + 12, year - 1
            start, end = datetime.date(year, month, 1), today
        elif date_range == "this_fy":
            fy_start_year = today.year if today.month >= 4 else today.year - 1
            start, end = datetime.date(fy_start_year, 4, 1), today
        else:
            date_range = "all"

        if start:
            date_from_raw, date_to_raw = start.isoformat(), end.isoformat()

    try:
        if date_from_raw:
            date_from = datetime.datetime.strptime(date_from_raw, "%Y-%m-%d")
            query = query.filter(Donation.donation_date >= date_from)
        if date_to_raw:
            date_to = datetime.datetime.strptime(date_to_raw, "%Y-%m-%d")
            query = query.filter(Donation.donation_date < date_to + datetime.timedelta(days=1))
    except ValueError:
        date_from_raw = date_to_raw = ""

    return query, {
        "status": status, "q": search,
        "date_from": date_from_raw, "date_to": date_to_raw, "date_range": date_range,
    }


@bp.route("/dhoti-kurta-contributions")
@login_required
def dhoti_kurta_contributions():
    """Dedicated section for Dhoti Kurta Contributions -- deliberately its
    own view rather than a filter on the general Donations Log, per the
    request that these "not be mixed with regular donations in this
    dedicated view". Each row gets a real receipt number same as any other
    donation (see Campaign.suppress_receipt's docstring) -- it just isn't
    emailed or sent on WhatsApp to the contributor, which is exactly why
    this dedicated internal view exists."""
    campaign = _dhoti_kurta_campaign_or_none()
    if campaign is None:
        return render_template(
            "admin/dhoti_kurta_contributions.html", campaign=None,
            donations=[], pagination=None, status="success", q="",
            date_from="", date_to="", date_range="this_month",
        )

    query, filters = _apply_dhoti_kurta_filters(Donation.query.filter_by(campaign_id=campaign.id))
    query = query.order_by(Donation.donation_date.desc())
    page = request.args.get("page", 1, type=int)
    pagination = query.paginate(page=page, per_page=DONATIONS_PER_PAGE, error_out=False)

    return render_template(
        "admin/dhoti_kurta_contributions.html", campaign=campaign,
        donations=pagination.items, pagination=pagination, **filters,
    )


@bp.route("/dhoti-kurta-contributions/export")
@login_required
def export_dhoti_kurta_contributions():
    """CSV export of the Dhoti Kurta Contributions log, honoring whatever
    search/status/date filters are currently applied -- same convention
    as export_donations()/export_bace_contributions()."""
    campaign = _dhoti_kurta_campaign_or_none()
    if campaign is None:
        flash("The Dhoti Kurta Contribution campaign isn't set up yet.")
        return redirect(url_for("admin.dhoti_kurta_contributions"))

    query, _filters = _apply_dhoti_kurta_filters(Donation.query.filter_by(campaign_id=campaign.id))
    # Do not hydrate the stored receipt PDFs while producing a CSV.
    rows = query.options(defer(Donation.receipt_pdf)).order_by(
        Donation.donation_date.desc()
    ).yield_per(100)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Name", "Mobile Number", "Amount", "Date & Time", "Transaction Status",
        "Transaction ID / Payment Reference", "Receipt No.", "Remarks",
    ])
    for d in rows:
        donor = d.donor
        date_str = (
            to_ist(d.donation_date).strftime("%d-%m-%Y %H:%M")
            if d.payment_mode == "online"
            else d.donation_date.strftime("%d-%m-%Y")
        )
        writer.writerow(csv_safe_row([
            donor.full_name,
            donor.phone or "",
            float(d.amount),
            date_str,
            d.status,
            d.reference_display or "",
            d.receipt_number or "",
            d.remarks or "",
        ]))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=Dhoti_Kurta_Contributions.csv"},
    )


@bp.route("/festivals", methods=["GET", "POST"], strict_slashes=False)
@login_required
def festivals():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.festivals"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Festival name can't be blank.")
            return redirect(url_for("admin.festivals"))
        if Festival.query.filter_by(name=name).first():
            flash(f"A festival named '{name}' already exists.")
            return redirect(url_for("admin.festivals"))
        event_date_str = request.form.get("event_date")
        try:
            event_date = datetime.datetime.strptime(event_date_str, "%Y-%m-%d").date() if event_date_str else None
        except ValueError:
            flash("That date doesn't look right.")
            return redirect(url_for("admin.festivals"))
        db.session.add(Festival(name=name, event_date=event_date))
        db.session.commit()
        flash(f"Festival '{name}' added.")
        return redirect(url_for("admin.festivals"))

    festival_list = Festival.query.order_by(Festival.event_date.is_(None), Festival.event_date, Festival.name).all()
    return render_template("admin/festivals.html", festivals=festival_list)


@bp.route("/festivals/<int:festival_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_festival(festival_id):
    festival = Festival.query.get_or_404(festival_id)
    festival.is_active = not festival.is_active
    db.session.commit()
    return redirect(url_for("admin.festivals"))


@bp.route("/festivals/<int:festival_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def festival_edit(festival_id):
    festival = Festival.query.get_or_404(festival_id)
    if request.method == "POST":
        new_name = request.form.get("name", "").strip()
        if not new_name:
            flash("Festival name can't be blank.")
            return redirect(url_for("admin.festival_edit", festival_id=festival_id))
        existing = Festival.query.filter(Festival.name == new_name, Festival.id != festival.id).first()
        if existing:
            flash(f"Another festival is already named '{new_name}'.")
            return redirect(url_for("admin.festival_edit", festival_id=festival_id))

        event_date_str = request.form.get("event_date")
        try:
            event_date = datetime.datetime.strptime(event_date_str, "%Y-%m-%d").date() if event_date_str else None
        except ValueError:
            flash("That date doesn't look right.")
            return redirect(url_for("admin.festival_edit", festival_id=festival_id))

        festival.name = new_name
        festival.event_date = event_date
        db.session.commit()
        flash(f"Festival '{festival.name}' updated.")
        return redirect(url_for("admin.festivals"))

    return render_template("admin/festival_edit.html", festival=festival)


@bp.route("/festivals/<int:festival_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def festival_delete(festival_id):
    festival = Festival.query.get_or_404(festival_id)
    has_donations = Donation.query.filter_by(festival_id=festival.id).first() is not None
    if has_donations:
        flash(
            f"Can't delete '{festival.name}' -- it has donations recorded against it. "
            "Deactivate it instead to hide it from the Festival Seva form."
        )
        return redirect(url_for("admin.festivals"))

    db.session.delete(festival)
    db.session.commit()
    flash(f"Festival '{festival.name}' deleted.")
    return redirect(url_for("admin.festivals"))


def _renumbered_associated_withs():
    """Re-lays every AssociatedWith's display_order out as 0, 10, 20, ...
    in its current sorted order (display_order, then name as a
    tie-breaker) and returns that list, already ordered.

    Called before every Move Up/Move Down so the swap below always has
    clean, gap-free neighbours to work with -- ties (most commonly every
    row still sitting at the default 0 before anyone's arranged them)
    would otherwise make "swap with the row before/after me" ambiguous.
    Cheap at this list's realistic size (a temple's preaching-program
    list, not thousands of rows), and doesn't need its own commit --
    callers commit once after making their actual change too."""
    items = AssociatedWith.query.order_by(AssociatedWith.display_order, AssociatedWith.name).all()
    for i, item in enumerate(items):
        item.display_order = i * 10
    return items


@bp.route("/associated-with", methods=["GET", "POST"])
@login_required
def associated_withs():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.associated_withs"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Name can't be blank.")
            return redirect(url_for("admin.associated_withs"))
        if AssociatedWith.query.filter_by(name=name).first():
            flash(f"'{name}' already exists.")
            return redirect(url_for("admin.associated_withs"))
        # New entries land at the end of the list rather than the default
        # 0 -- otherwise every freshly-added option would jump ahead of
        # everything the office already arranged, which is the opposite
        # of what "add a new option" should do to an existing order.
        last = AssociatedWith.query.order_by(AssociatedWith.display_order.desc()).first()
        next_order = (last.display_order + 10) if last else 0
        db.session.add(AssociatedWith(name=name, display_order=next_order))
        db.session.commit()
        flash(f"'{name}' added.")
        return redirect(url_for("admin.associated_withs"))

    items = AssociatedWith.query.order_by(AssociatedWith.display_order, AssociatedWith.name).all()
    return render_template("admin/associated_withs.html", items=items)


@bp.route("/associated-with/<int:item_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_associated_with(item_id):
    item = AssociatedWith.query.get_or_404(item_id)
    item.is_active = not item.is_active
    db.session.commit()
    return redirect(url_for("admin.associated_withs"))


@bp.route("/associated-with/<int:item_id>/move", methods=["POST"])
@login_required
@admin_role_required
def move_associated_with(item_id):
    """Swaps display_order with the item immediately before/after this one
    in the current list -- the "Arrange the display order" control. Always
    re-numbers the whole list first (see _renumbered_associated_withs) so
    the swap is well-defined even if two rows currently share an order
    value."""
    direction = request.form.get("direction")
    items = _renumbered_associated_withs()
    index = next((i for i, it in enumerate(items) if it.id == item_id), None)
    if index is None:
        abort(404)
    swap_index = index - 1 if direction == "up" else index + 1 if direction == "down" else None
    if swap_index is not None and 0 <= swap_index < len(items):
        items[index].display_order, items[swap_index].display_order = (
            items[swap_index].display_order, items[index].display_order,
        )
    db.session.commit()
    return redirect(url_for("admin.associated_withs"))


@bp.route("/associated-with/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def associated_with_edit(item_id):
    item = AssociatedWith.query.get_or_404(item_id)
    if request.method == "POST":
        new_name = request.form.get("name", "").strip()
        if not new_name:
            flash("Name can't be blank.")
            return redirect(url_for("admin.associated_with_edit", item_id=item_id))
        existing = AssociatedWith.query.filter(
            AssociatedWith.name == new_name, AssociatedWith.id != item.id
        ).first()
        if existing:
            flash(f"Another option is already named '{new_name}'.")
            return redirect(url_for("admin.associated_with_edit", item_id=item_id))

        item.name = new_name
        db.session.commit()
        flash(f"Renamed to '{item.name}'.")
        return redirect(url_for("admin.associated_withs"))

    return render_template("admin/associated_with_edit.html", item=item)


@bp.route("/associated-with/<int:item_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def associated_with_delete(item_id):
    item = AssociatedWith.query.get_or_404(item_id)
    has_donations = Donation.query.filter_by(associated_with_id=item.id).first() is not None
    if has_donations:
        flash(
            f"Can't delete '{item.name}' -- it has donations recorded against it. "
            "Deactivate it instead to hide it from the donation forms."
        )
        return redirect(url_for("admin.associated_withs"))

    db.session.delete(item)
    db.session.commit()
    flash(f"'{item.name}' deleted.")
    return redirect(url_for("admin.associated_withs"))


def _associated_with_date_status_conditions():
    """Resolves status + the same this_month/last_month/last_3_months/
    this_fy/custom/all date-range presets _apply_donations_filters uses,
    but returns them as a list of SQLAlchemy filter conditions rather than
    applying them to one query -- the Associated With Report needs the
    *same* status/date filter applied twice (the per-option summary
    aggregate, and the detail row list below it), and building the
    conditions once keeps those two queries from ever drifting apart.

    Deliberately doesn't touch associated_with_id -- that filter only
    narrows the detail list/export, not the summary breakdown (which is
    the whole point of a breakdown: every option's total stays visible
    even while looking at one of them in detail)."""
    status = request.args.get("status", "success")
    date_from_raw = request.args.get("date_from") or ""
    date_to_raw = request.args.get("date_to") or ""
    date_range = request.args.get("range") or ""
    if date_from_raw or date_to_raw:
        date_range = "custom"
    elif not date_range:
        date_range = "this_month"

    if date_range not in ("custom", "all"):
        today = datetime.date.today()
        start = end = None
        if date_range == "this_month":
            start, end = today.replace(day=1), today
        elif date_range == "last_month":
            end = today.replace(day=1) - datetime.timedelta(days=1)
            start = end.replace(day=1)
        elif date_range == "last_3_months":
            month, year = today.month - 2, today.year
            if month <= 0:
                month, year = month + 12, year - 1
            start, end = datetime.date(year, month, 1), today
        elif date_range == "this_fy":
            fy_start_year = today.year if today.month >= 4 else today.year - 1
            start, end = datetime.date(fy_start_year, 4, 1), today
        else:
            date_range = "all"

        if start:
            date_from_raw, date_to_raw = start.isoformat(), end.isoformat()

    conditions = []
    if status != "all":
        conditions.append(Donation.status == status)
    try:
        if date_from_raw:
            date_from = datetime.datetime.strptime(date_from_raw, "%Y-%m-%d")
            conditions.append(Donation.donation_date >= date_from)
        if date_to_raw:
            date_to = datetime.datetime.strptime(date_to_raw, "%Y-%m-%d")
            conditions.append(Donation.donation_date < date_to + datetime.timedelta(days=1))
    except ValueError:
        date_from_raw = date_to_raw = ""

    return conditions, {
        "status": status, "date_from": date_from_raw, "date_to": date_to_raw, "date_range": date_range,
    }


@bp.route("/associated-with-report")
@login_required
def associated_with_report():
    """Association-wise donation totals -- "how much came in through each
    preaching program/devotee/initiative", answering the same "this
    month"/"this financial year"/custom-range question the Donations Log
    already answers for campaigns, just grouped by Associated With
    instead. Unlike bace_contributions() (one fixed campaign), this spans
    every campaign -- Associated With is a cross-cutting tag, not tied to
    one collection form."""
    conditions, filters = _associated_with_date_status_conditions()
    associated_with_id = request.args.get("associated_with_id", type=int)
    filters["associated_with_id"] = associated_with_id

    join_condition = Donation.associated_with_id == AssociatedWith.id
    for condition in conditions:
        join_condition = join_condition & condition

    summary_rows = (
        db.session.query(
            AssociatedWith.id, AssociatedWith.name, AssociatedWith.is_active,
            func.coalesce(func.sum(Donation.amount), 0),
            func.count(Donation.id),
        )
        .outerjoin(Donation, join_condition)
        .group_by(AssociatedWith.id, AssociatedWith.name, AssociatedWith.is_active)
        .order_by(AssociatedWith.display_order, AssociatedWith.name)
        .all()
    )
    summary = [
        {"id": aid, "name": name, "is_active": is_active, "total": float(total), "count": count}
        for aid, name, is_active, total, count in summary_rows
    ]

    # Donations in the period that never got an Associated With at all --
    # surfaced as its own row so the summary visibly accounts for every
    # donation in the period, not just the ones that specified one.
    unspecified_query = Donation.query.filter(Donation.associated_with_id.is_(None), *conditions)
    unspecified_total = float(
        unspecified_query.with_entities(func.coalesce(func.sum(Donation.amount), 0)).scalar() or 0
    )
    unspecified_count = unspecified_query.count()

    query = Donation.query.filter(*conditions)
    if associated_with_id:
        query = query.filter_by(associated_with_id=associated_with_id)
    query = query.order_by(Donation.donation_date.desc())
    page = request.args.get("page", 1, type=int)
    pagination = query.paginate(page=page, per_page=DONATIONS_PER_PAGE, error_out=False)

    return render_template(
        "admin/associated_with_report.html",
        summary=summary, unspecified_total=unspecified_total, unspecified_count=unspecified_count,
        donations=pagination.items, pagination=pagination, **filters,
    )


@bp.route("/associated-with-report/export")
@login_required
def export_associated_with_report():
    """CSV export of the Associated With Report, honoring whatever
    status/date/associated_with filters are currently applied -- same
    convention as export_donations()/export_bace_contributions()."""
    conditions, _filters = _associated_with_date_status_conditions()
    associated_with_id = request.args.get("associated_with_id", type=int)

    query = Donation.query.filter(*conditions)
    if associated_with_id:
        query = query.filter_by(associated_with_id=associated_with_id)
    # Do not hydrate the stored receipt PDFs while producing a CSV.
    rows = query.options(defer(Donation.receipt_pdf)).order_by(
        Donation.donation_date.desc()
    ).yield_per(100)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Receipt No", "Date", "Status", "Associated With", "Donor Name", "Phone", "Email", "PAN",
        "Campaign", "Specific Purpose", "Amount", "Payment Mode", "Reference", "Recorded By", "Remarks",
    ])
    for d in rows:
        donor = d.donor
        date_str = (
            to_ist(d.donation_date).strftime("%d-%m-%Y %H:%M")
            if d.payment_mode == "online"
            else d.donation_date.strftime("%d-%m-%Y")
        )
        writer.writerow(csv_safe_row([
            d.receipt_number or "",
            date_str,
            d.status,
            d.associated_with.name if d.associated_with else "",
            donor.full_name,
            donor.phone or "",
            donor.email or "",
            donor.pan or "",
            d.campaign.name,
            d.specific_purpose,
            float(d.amount),
            d.payment_mode,
            d.reference_display or "",
            d.recorded_by or "",
            d.remarks or "",
        ]))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=Associated_With_Report.csv"},
    )


@bp.route("/seva-types", methods=["GET", "POST"])
@login_required
def seva_types():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.seva_types"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Seva type name can't be blank.")
            return redirect(url_for("admin.seva_types"))
        if SevaType.query.filter_by(name=name).first():
            flash(f"A seva type named '{name}' already exists.")
            return redirect(url_for("admin.seva_types"))
        suggested_amount = float(request.form["suggested_amount"]) if request.form.get("suggested_amount") else None
        db.session.add(SevaType(name=name, suggested_amount=suggested_amount))
        db.session.commit()
        flash(f"Seva type '{name}' added.")
        return redirect(url_for("admin.seva_types"))

    seva_type_list = SevaType.query.order_by(SevaType.name).all()
    return render_template("admin/seva_types.html", seva_types=seva_type_list)


@bp.route("/seva-types/<int:seva_type_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_seva_type(seva_type_id):
    seva_type = SevaType.query.get_or_404(seva_type_id)
    seva_type.is_active = not seva_type.is_active
    db.session.commit()
    return redirect(url_for("admin.seva_types"))


@bp.route("/seva-types/<int:seva_type_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def seva_type_edit(seva_type_id):
    seva_type = SevaType.query.get_or_404(seva_type_id)
    if request.method == "POST":
        new_name = request.form.get("name", "").strip()
        if not new_name:
            flash("Seva type name can't be blank.")
            return redirect(url_for("admin.seva_type_edit", seva_type_id=seva_type_id))
        existing = SevaType.query.filter(SevaType.name == new_name, SevaType.id != seva_type.id).first()
        if existing:
            flash(f"Another seva type is already named '{new_name}'.")
            return redirect(url_for("admin.seva_type_edit", seva_type_id=seva_type_id))

        seva_type.name = new_name
        seva_type.suggested_amount = (
            float(request.form["suggested_amount"]) if request.form.get("suggested_amount") else None
        )
        db.session.commit()
        flash(f"Seva type '{seva_type.name}' updated.")
        return redirect(url_for("admin.seva_types"))

    return render_template("admin/seva_type_edit.html", seva_type=seva_type)


@bp.route("/seva-types/<int:seva_type_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def seva_type_delete(seva_type_id):
    seva_type = SevaType.query.get_or_404(seva_type_id)
    has_donations = Donation.query.filter_by(seva_type_id=seva_type.id).first() is not None
    if has_donations:
        flash(
            f"Can't delete '{seva_type.name}' -- it has donations recorded against it. "
            "Deactivate it instead to hide it from the Festival Seva form."
        )
        return redirect(url_for("admin.seva_types"))

    db.session.delete(seva_type)
    db.session.commit()
    flash(f"Seva type '{seva_type.name}' deleted.")
    return redirect(url_for("admin.seva_types"))


@bp.route("/live-to-give-purposes", methods=["GET", "POST"])
@login_required
def live_to_give_purposes():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.live_to_give_purposes"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Purpose name can't be blank.")
            return redirect(url_for("admin.live_to_give_purposes"))
        if LiveToGivePurpose.query.filter_by(name=name).first():
            flash(f"A donation purpose named '{name}' already exists.")
            return redirect(url_for("admin.live_to_give_purposes"))
        is_80g = request.form.get("is_80g") == "on"
        db.session.add(LiveToGivePurpose(name=name, is_80g=is_80g))
        db.session.commit()
        flash(f"Donation purpose '{name}' added.")
        return redirect(url_for("admin.live_to_give_purposes"))

    purpose_list = LiveToGivePurpose.query.order_by(LiveToGivePurpose.name).all()
    return render_template("admin/live_to_give_purposes.html", purposes=purpose_list)


@bp.route("/live-to-give-purposes/<int:purpose_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_live_to_give_purpose(purpose_id):
    purpose = LiveToGivePurpose.query.get_or_404(purpose_id)
    purpose.is_active = not purpose.is_active
    db.session.commit()
    return redirect(url_for("admin.live_to_give_purposes"))


@bp.route("/live-to-give-purposes/<int:purpose_id>/toggle-80g", methods=["POST"])
@login_required
@admin_role_required
def toggle_live_to_give_purpose_80g(purpose_id):
    """Flips whether this purpose is 80G-eligible -- see
    LiveToGivePurpose.is_80g and Donation.effective_is_80g for what this
    actually controls. Logged since it directly affects which future
    receipts are legally issuable as 80G."""
    purpose = LiveToGivePurpose.query.get_or_404(purpose_id)
    purpose.is_80g = not purpose.is_80g
    log_activity(
        "live_to_give_purpose_80g_toggle", target_type="live_to_give_purpose", target_id=purpose.id,
        details=f"'{purpose.name}' set to {'80G-eligible' if purpose.is_80g else 'Non-80G'}",
    )
    db.session.commit()
    flash(f"'{purpose.name}' is now {'80G-eligible' if purpose.is_80g else 'Non-80G'}.")
    return redirect(url_for("admin.live_to_give_purposes"))


@bp.route("/live-to-give-purposes/<int:purpose_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def live_to_give_purpose_edit(purpose_id):
    purpose = LiveToGivePurpose.query.get_or_404(purpose_id)
    if request.method == "POST":
        new_name = request.form.get("name", "").strip()
        if not new_name:
            flash("Purpose name can't be blank.")
            return redirect(url_for("admin.live_to_give_purpose_edit", purpose_id=purpose_id))
        existing = LiveToGivePurpose.query.filter(
            LiveToGivePurpose.name == new_name, LiveToGivePurpose.id != purpose.id
        ).first()
        if existing:
            flash(f"Another donation purpose is already named '{new_name}'.")
            return redirect(url_for("admin.live_to_give_purpose_edit", purpose_id=purpose_id))

        purpose.name = new_name
        purpose.is_80g = request.form.get("is_80g") == "on"
        db.session.commit()
        flash(f"Donation purpose renamed to '{purpose.name}'.")
        return redirect(url_for("admin.live_to_give_purposes"))

    return render_template("admin/live_to_give_purpose_edit.html", purpose=purpose)


@bp.route("/live-to-give-purposes/<int:purpose_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def live_to_give_purpose_delete(purpose_id):
    purpose = LiveToGivePurpose.query.get_or_404(purpose_id)
    has_donations = Donation.query.filter_by(live_to_give_purpose_id=purpose.id).first() is not None
    if has_donations:
        flash(
            f"Can't delete '{purpose.name}' -- it has donations recorded against it. "
            "Deactivate it instead to hide it from the Live To Give form."
        )
        return redirect(url_for("admin.live_to_give_purposes"))

    db.session.delete(purpose)
    db.session.commit()
    flash(f"Donation purpose '{purpose.name}' deleted.")
    return redirect(url_for("admin.live_to_give_purposes"))


@bp.route("/preachers", methods=["GET", "POST"])
@login_required
def preachers():
    if request.method == "POST":
        if current_user.role != "admin":
            flash("That action requires an administrator account.")
            return redirect(url_for("admin.preachers"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Preacher name can't be blank.")
            return redirect(url_for("admin.preachers"))
        if Preacher.query.filter_by(name=name).first():
            flash(f"A preacher named '{name}' already exists.")
            return redirect(url_for("admin.preachers"))
        db.session.add(Preacher(name=name))
        db.session.commit()
        flash(f"Preacher '{name}' added.")
        return redirect(url_for("admin.preachers"))

    preacher_list = Preacher.query.order_by(Preacher.name).all()
    return render_template("admin/preachers.html", preachers=preacher_list)


@bp.route("/preachers/<int:preacher_id>/toggle", methods=["POST"])
@login_required
@admin_role_required
def toggle_preacher(preacher_id):
    preacher = Preacher.query.get_or_404(preacher_id)
    preacher.is_active = not preacher.is_active
    db.session.commit()
    return redirect(url_for("admin.preachers"))


@bp.route("/preachers/<int:preacher_id>/edit", methods=["GET", "POST"])
@login_required
@admin_role_required
def preacher_edit(preacher_id):
    preacher = Preacher.query.get_or_404(preacher_id)
    if request.method == "POST":
        new_name = request.form.get("name", "").strip()
        if not new_name:
            flash("Preacher name can't be blank.")
            return redirect(url_for("admin.preacher_edit", preacher_id=preacher_id))
        existing = Preacher.query.filter(Preacher.name == new_name, Preacher.id != preacher.id).first()
        if existing:
            flash(f"Another preacher is already named '{new_name}'.")
            return redirect(url_for("admin.preacher_edit", preacher_id=preacher_id))

        preacher.name = new_name
        db.session.commit()
        flash(f"Preacher renamed to '{preacher.name}'.")
        return redirect(url_for("admin.preachers"))

    return render_template("admin/preacher_edit.html", preacher=preacher)


@bp.route("/preachers/<int:preacher_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def preacher_delete(preacher_id):
    preacher = Preacher.query.get_or_404(preacher_id)
    has_donors = Donor.query.filter_by(connected_preacher_id=preacher.id).first() is not None
    if has_donors:
        flash(
            f"Can't delete '{preacher.name}' -- donors are still connected to them. "
            "Deactivate instead to hide them from the Connected Preacher dropdown, "
            "or reassign those donors first."
        )
        return redirect(url_for("admin.preachers"))

    db.session.delete(preacher)
    db.session.commit()
    flash(f"Preacher '{preacher.name}' deleted.")
    return redirect(url_for("admin.preachers"))


def _next_occurrence(date_value, today):
    """Days until the next anniversary of date_value's month/day, ignoring
    the year -- handles the year-boundary wraparound (e.g. today is Dec
    25, the event is Jan 3) by trying this year first and rolling over to
    next year if that's already passed. A Feb 29 birthday in a non-leap
    target year is treated as Feb 28 rather than raising."""
    for year in (today.year, today.year + 1):
        try:
            candidate = date_value.replace(year=year)
        except ValueError:
            candidate = date_value.replace(year=year, day=28)
        if candidate >= today:
            return (candidate - today).days, candidate
    return None, None  # unreachable -- the year+1 branch always satisfies candidate >= today


@bp.route("/donor-insights")
@login_required
def donor_insights():
    """Aggregate reports over the relationship-management fields on Donor
    (donor type, connected preacher, donation frequency, family DOBs /
    anniversary) -- totals by type and by preacher, an unassigned-donors
    count, a donation-frequency breakdown, and an upcoming birthdays/
    anniversaries list for relationship building.
    """
    # --- donors + donation totals by donor type ---
    donor_type_counts = {t: 0 for t in DONOR_TYPES}
    donor_type_counts["_uncategorised"] = 0
    for donor_type, count in db.session.query(Donor.donor_type, func.count(Donor.id)).group_by(Donor.donor_type).all():
        if donor_type in donor_type_counts:
            donor_type_counts[donor_type] = count
        else:
            donor_type_counts["_uncategorised"] += count

    donor_type_totals = {t: 0.0 for t in DONOR_TYPES}
    rows = (
        db.session.query(Donor.donor_type, func.coalesce(func.sum(Donation.amount), 0))
        .join(Donation, Donation.donor_id == Donor.id)
        .filter(Donation.status == "success")
        .group_by(Donor.donor_type)
        .all()
    )
    for donor_type, total in rows:
        if donor_type in donor_type_totals:
            donor_type_totals[donor_type] = float(total)

    # --- donors + donation totals by preacher ---
    preacher_rows = (
        db.session.query(
            Preacher.id, Preacher.name,
            func.count(func.distinct(Donor.id)),
            func.coalesce(func.sum(Donation.amount), 0),
        )
        .join(Donor, Donor.connected_preacher_id == Preacher.id)
        .outerjoin(Donation, (Donation.donor_id == Donor.id) & (Donation.status == "success"))
        .group_by(Preacher.id, Preacher.name)
        .order_by(Preacher.name)
        .all()
    )
    preacher_stats = [
        {"id": pid, "name": name, "donor_count": donor_count, "total": float(total)}
        for pid, name, donor_count, total in preacher_rows
    ]
    unassigned_count = Donor.query.filter(Donor.connected_preacher_id.is_(None)).count()

    # --- donation frequency breakdown ---
    frequency_counts = {f: 0 for f in DONATION_FREQUENCIES}
    for freq, count in db.session.query(Donor.donation_frequency, func.count(Donor.id)).group_by(Donor.donation_frequency).all():
        if freq in frequency_counts:
            frequency_counts[freq] = count

    # --- upcoming birthdays / anniversaries ---
    upcoming_days = request.args.get("days", 30, type=int)
    # now_ist(), not datetime.date.today() -- the server's own clock is UTC
    # (e.g. on Render), so "today" would read as the wrong calendar date for
    # the ~5.5 hours a day (roughly 12:00 AM-5:30 AM IST) where UTC hasn't
    # rolled over to the same day yet.
    today = now_ist().date()
    donors_with_dates = Donor.query.filter(
        db.or_(
            Donor.dob.isnot(None), Donor.father_dob.isnot(None), Donor.mother_dob.isnot(None),
            Donor.wife_dob.isnot(None), Donor.marriage_anniversary.isnot(None),
        )
    ).all()

    upcoming = []
    for donor in donors_with_dates:
        for label, date_value in [
            ("Donor's Birthday", donor.dob), ("Marriage Anniversary", donor.marriage_anniversary),
            ("Father's Birthday", donor.father_dob), ("Mother's Birthday", donor.mother_dob),
            ("Wife's Birthday", donor.wife_dob),
        ]:
            if not date_value:
                continue
            days_until, occurrence_date = _next_occurrence(date_value, today)
            if days_until is not None and days_until <= upcoming_days:
                upcoming.append({"donor": donor, "label": label, "days_until": days_until, "date": occurrence_date})
    upcoming.sort(key=lambda u: u["days_until"])

    return render_template(
        "admin/donor_insights.html",
        donor_type_counts=donor_type_counts, donor_type_totals=donor_type_totals,
        donor_type_labels=DONOR_TYPE_LABELS, donor_types=DONOR_TYPES,
        preacher_stats=preacher_stats, unassigned_count=unassigned_count,
        frequency_counts=frequency_counts, donation_frequency_labels=DONATION_FREQUENCY_LABELS,
        donation_frequencies=DONATION_FREQUENCIES,
        upcoming=upcoming, upcoming_days=upcoming_days,
    )


def _donor_intelligence_snapshot(campaign_id=None, preacher_id=None):
    """Build one donor-centric view from successful donation history.

    This deliberately uses actual contribution records rather than the
    optional relationship-profile fields.  It is a compact, in-memory
    aggregation after one query: at the temple's present scale this keeps
    the definitions (especially IST calendar months) explicit and gives the
    page every useful donor measure without an N+1 query per table row.

    Receipt PDFs live on Donation as a LargeBinary column.  Never load the
    full Donation ORM object here: doing so pulls every historical PDF into
    the web worker and can exhaust Render's 512 MB instance.
    """
    today = now_ist().date()
    this_month = today.replace(day=1)
    previous_month = bace_tracker.add_months(this_month, -1)
    three_months_ago = bace_tracker.add_months(this_month, -3)

    query = (
        db.session.query(Donation, Donor)
        .options(
            load_only(Donation.donor_id, Donation.amount, Donation.donation_date),
            load_only(Donor.id, Donor.full_name, Donor.phone, Donor.email),
        )
        .join(Donor, Donation.donor_id == Donor.id)
        .filter(Donation.status == "success")
    )
    if campaign_id:
        query = query.filter(Donation.campaign_id == campaign_id)
    if preacher_id:
        query = query.filter(Donor.connected_preacher_id == preacher_id)

    records = {}
    for donation, donor in query.all():
        # Donation timestamps are stored in UTC.  Calendar-month follow-up
        # must use the temple's IST month, otherwise 12:00–5:30 AM IST
        # gifts are assigned to yesterday/the prior month on Render.
        donated_on = to_ist(donation.donation_date).date()
        row = records.setdefault(donor.id, {
            "donor": donor, "lifetime": 0.0, "count": 0, "this_month": 0.0,
            "last_month": 0.0, "months": set(), "last_donation": None,
        })
        amount = float(donation.amount)
        row["lifetime"] += amount
        row["count"] += 1
        row["months"].add((donated_on.year, donated_on.month))
        row["last_donation"] = max(row["last_donation"], donated_on) if row["last_donation"] else donated_on
        if donated_on >= this_month:
            row["this_month"] += amount
        elif previous_month <= donated_on < this_month:
            row["last_month"] += amount

    rows = list(records.values())
    for row in rows:
        row["average_monthly"] = row["lifetime"] / max(len(row["months"]), 1)
        # A transparent priority score: recently missed regular support is
        # more actionable than a long-inactive one-time gift; larger usual
        # gifts rise within the same group.  This is guidance, not a claim
        # about a donor's ability or willingness to give.
        regular_months = sum(
            (month.year, month.month) in row["months"]
            for month in (previous_month, bace_tracker.add_months(previous_month, -1), bace_tracker.add_months(previous_month, -2))
        )
        row["regular_months"] = regular_months
        row["followup_score"] = (100 if row["last_month"] and not row["this_month"] else 0) + (25 * regular_months) + min(row["average_monthly"] / 100, 50)

    top_lifetime = sorted(rows, key=lambda r: (r["lifetime"], r["count"]), reverse=True)[:12]
    top_this_month = sorted(
        (r for r in rows if r["this_month"]), key=lambda r: r["this_month"], reverse=True
    )[:12]
    missed_this_month = sorted(
        (r for r in rows if r["last_month"] and not r["this_month"]),
        key=lambda r: (r["followup_score"], r["last_month"], r["lifetime"]), reverse=True,
    )[:30]
    lapsed = sorted(
        (r for r in rows if r["count"] >= 2 and r["last_donation"] < three_months_ago),
        key=lambda r: (r["last_donation"], -r["lifetime"]),
    )[:30]
    new_donors = sorted(
        (r for r in rows if r["count"] == 1 and r["last_donation"] >= this_month),
        key=lambda r: r["this_month"], reverse=True,
    )[:20]
    return {
        "today": today, "this_month": this_month, "previous_month": previous_month,
        "total_this_month": sum(r["this_month"] for r in rows),
        "active_this_month": sum(1 for r in rows if r["this_month"]),
        "top_lifetime": top_lifetime, "top_this_month": top_this_month,
        "missed_this_month": missed_this_month, "lapsed": lapsed, "new_donors": new_donors,
        "donor_count": len(rows),
    }


@bp.route("/donor-intelligence")
@login_required
def donor_intelligence():
    """Actionable retention and stewardship dashboard based on donations."""
    campaign_id = request.args.get("campaign_id", type=int)
    preacher_id = request.args.get("preacher_id", type=int)
    snapshot = _donor_intelligence_snapshot(campaign_id, preacher_id)
    return render_template(
        "admin/donor_intelligence.html", **snapshot,
        campaigns=Campaign.query.filter_by(is_active=True).order_by(Campaign.name).all(),
        preachers=Preacher.query.filter_by(is_active=True).order_by(Preacher.name).all(),
        campaign_id=campaign_id, preacher_id=preacher_id,
    )


@bp.route("/birthdays")
@login_required
def birthdays():
    """Dedicated birthday calendar -- donor's own DOB only (family DOBs /
    marriage anniversaries get the fuller treatment on Donor Insights,
    which covers a wider set of relationship-building dates). Today's
    birthdays are broken out separately; everything else within the
    selected window is listed soonest-first."""
    # now_ist(), not datetime.date.today() -- the server's own clock is UTC
    # (e.g. on Render), so "today" would read as the wrong calendar date for
    # the ~5.5 hours a day (roughly 12:00 AM-5:30 AM IST) where UTC hasn't
    # rolled over to the same day yet.
    today = now_ist().date()
    window_days = request.args.get("days", 60, type=int)

    donors_with_dob = Donor.query.filter(Donor.dob.isnot(None)).all()

    all_birthdays = []
    for donor in donors_with_dob:
        days_until, occurrence_date = _next_occurrence(donor.dob, today)
        all_birthdays.append({"donor": donor, "days_until": days_until, "date": occurrence_date})
    all_birthdays.sort(key=lambda u: u["days_until"])

    birthdays_today = [u for u in all_birthdays if u["days_until"] == 0]
    birthdays_upcoming = [u for u in all_birthdays if 0 < u["days_until"] <= window_days]

    return render_template(
        "admin/birthdays.html",
        birthdays_today=birthdays_today,
        birthdays_upcoming=birthdays_upcoming,
        window_days=window_days,
        donors_with_dob_count=len(donors_with_dob),
        total_donors=Donor.query.count(),
    )


@bp.route("/settings/backup")
@login_required
@admin_role_required
def data_backup():
    """On-demand full data backup (donors/donations/lookup lists as CSV,
    zipped -- see backup_utils.build_backup_zip). Complements
    backup_data.py, which is meant to run automatically on a weekly
    schedule (Render Cron Job or any external scheduler) -- this page is
    for "I want one right now" without waiting for that."""
    backups_dir = current_app.config.get("BACKUP_DIR") or os.path.join(
        current_app.root_path, "instance", "backups"
    )
    recent_backups = []
    if os.path.isdir(backups_dir):
        recent_backups = sorted(
            (f for f in os.listdir(backups_dir) if f.startswith("temple_data_backup_") and f.endswith(".zip")),
            reverse=True,
        )[:10]
    return render_template(
        "admin/data_backup.html", recent_backups=recent_backups,
        backup_email=current_app.config.get("BACKUP_EMAIL") or current_app.config.get("ORG_CONTACT_EMAIL"),
        smtp_configured=bool(current_app.config.get("SMTP_HOST")),
    )


@bp.route("/settings/backup/download")
@login_required
@admin_role_required
def download_backup():
    filename, zip_bytes = build_backup_zip()
    return Response(
        zip_bytes, mimetype="application/zip",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@bp.route("/settings/backup/run", methods=["POST"])
@login_required
@admin_role_required
def trigger_backup():
    """"Run Backup Now" button on the Data Backup page -- runs the exact
    same save-to-disk + prune + email routine as the weekly backup_data.py
    Cron Job (see backup_utils.run_backup), but on demand from this web
    service's own filesystem instead of waiting for Sunday 2 AM UTC."""
    result = run_backup(current_app, send_email=True)

    size_mb = result["size_bytes"] / (1024 * 1024)
    flash(f"Backup created: {result['filename']} ({size_mb:.2f} MB), saved to instance/backups/.")
    if result["pruned"]:
        flash(f"Pruned {len(result['pruned'])} old backup(s) beyond retention limit.")
    if result["email_sent"]:
        flash(f"Emailed backup to {result['emailed_to']}.")
    elif result["email_skipped_reason"]:
        flash(f"Backup not emailed: {result['email_skipped_reason']}.")

    return redirect(url_for("admin.data_backup"))


@bp.route("/form-10bd-audit")
@login_required
def form_10bd_audit():
    """Form 10BD (80G) Pre-Filing Audit & Data Readiness Checker.
    Splits a financial year's 80G-eligible donations into Ready vs
    Incomplete (missing/invalid PAN or missing address) so staff can
    reach out to donors on WhatsApp and fix records before exporting
    the final Form 10BD CSV."""
    current_fy = get_financial_year(now_ist().date())
    fy = (request.args.get("fy") or current_fy).strip()

    all_fys_rows = (
        db.session.query(Donation.financial_year)
        .filter(Donation.status == "success", Donation.financial_year.isnot(None))
        .distinct()
        .all()
    )
    available_fys = sorted({r[0] for r in all_fys_rows if r[0]} | {current_fy}, reverse=True)

    rows = (
        db.session.query(Donation, Donor, Campaign)
        .join(Donor, Donation.donor_id == Donor.id)
        .join(Campaign, Donation.campaign_id == Campaign.id)
        .filter(Donation.status == "success", Donation.financial_year == fy)
        .order_by(Donation.donation_date.desc())
        .all()
    )
    eighty_g_rows = [(donation, donor, campaign) for donation, donor, campaign in rows if donation.effective_is_80g]

    ready_rows = []
    missing_rows = []
    ready_total = 0.0
    missing_total = 0.0

    for donation, donor, campaign in eighty_g_rows:
        pan_val = (donor.pan or "").strip()
        addr_val = (donor.address or "").strip()
        issues = []
        if not pan_val:
            issues.append("Missing PAN")
        elif not is_valid_pan(pan_val):
            issues.append(f"Invalid PAN ({pan_val})")
        if not addr_val:
            issues.append("Missing Address")

        amt = float(donation.amount)
        if issues:
            missing_rows.append({
                "donation": donation,
                "donor": donor,
                "campaign": campaign,
                "issues": issues,
            })
            missing_total += amt
        else:
            ready_rows.append({
                "donation": donation,
                "donor": donor,
                "campaign": campaign,
            })
            ready_total += amt

    return render_template(
        "admin/form_10bd_audit.html",
        fy=fy,
        available_fys=available_fys,
        ready_rows=ready_rows,
        missing_rows=missing_rows,
        ready_total=ready_total,
        missing_total=missing_total,
        total_80g_count=len(eighty_g_rows),
        total_80g_amount=ready_total + missing_total,
    )


@bp.route("/export/10bd")
@login_required
def export_10bd():
    fy = request.args.get("fy") or get_financial_year()
    rows = (
        db.session.query(Donation, Donor, Campaign)
        .join(Donor, Donation.donor_id == Donor.id)
        .join(Campaign, Donation.campaign_id == Campaign.id)
        .filter(Donation.status == "success", Donation.financial_year == fy)
        .order_by(Donation.donation_date)
        .all()
    )
    # Filtered in Python rather than at the query level (Campaign.is_80g)
    # because 80G-eligibility is per-donation for Live To Give (donor picks
    # 80G/Non-80G per donation) -- see Donation.effective_is_80g.
    rows = [(donation, donor, campaign) for donation, donor, campaign in rows if donation.effective_is_80g]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Receipt No", "Date", "Donor Name", "Address", "City", "State", "Pincode",
        "PAN", "Amount", "Payment Mode", "Campaign",
    ])
    for donation, donor, campaign in rows:
        writer.writerow(csv_safe_row([
            donation.receipt_number,
            donation.donation_date.strftime("%d-%m-%Y"),
            donor.full_name,
            donor.address or "",
            donor.city or "",
            donor.state or "",
            donor.pincode or "",
            donor.pan or "",
            float(donation.amount),
            donation.payment_mode,
            campaign.name,
        ]))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=Form10BD_data_{fy}.csv"},
    )


@bp.route("/export/collections")
@login_required
def export_collections():
    fy = request.args.get("fy") or get_financial_year()
    rows = (
        db.session.query(Donation, Donor, Campaign)
        .join(Donor, Donation.donor_id == Donor.id)
        .join(Campaign, Donation.campaign_id == Campaign.id)
        .filter(Donation.status == "success", Donation.financial_year == fy)
        .order_by(Donation.donation_date)
        .all()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Receipt No", "Date", "Donor Name", "Phone", "WhatsApp", "Email", "PAN", "Amount",
        "Payment Mode", "Campaign", "80G Eligible",
    ])
    for donation, donor, campaign in rows:
        writer.writerow(csv_safe_row([
            donation.receipt_number,
            donation.donation_date.strftime("%d-%m-%Y"),
            donor.full_name,
            donor.phone or "",
            donor.whatsapp_number or "",
            donor.email or "",
            donor.pan or "",
            float(donation.amount),
            donation.payment_mode,
            campaign.name,
            "Yes" if donation.effective_is_80g else "No",
        ]))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=Collections_{fy}.csv"},
    )


@bp.route("/export/donations")
@login_required
def export_donations():
    """CSV export of the Donations Log, honoring whatever campaign/mode/
    status filters are currently applied on that page -- unlike the
    on-screen table (paginated to DONATIONS_PER_PAGE rows), this exports
    every matching row. Carries the same full detail set as the Donations
    Log's "Full details" modal (donor contact info, PAN, address, payment
    reference, campaign-specific purpose, 80G status, who recorded it, and
    cancellation info where relevant) so this file alone answers "what did
    this donor actually enter" without having to click into each row.
    """
    query, filters = _apply_donations_filters(Donation.query)
    status = filters["status"]
    query, _sort = _sorted_donations_query(query, request.args.get("sort", "-date"))

    # The CSV contains metadata only.  In particular, defer receipt_pdf:
    # it is a LargeBinary field and loading every historical receipt was
    # enough to exhaust Render's 512 MB Starter instance during exports.
    rows = query.options(defer(Donation.receipt_pdf)).yield_per(100)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Receipt No", "Date", "Status", "Donor Name", "Phone", "WhatsApp", "Email", "PAN",
        "Address", "City", "State", "Pincode",
        "Amount", "Payment Mode", "Reference", "Order ID", "Campaign", "Specific Purpose", "Associated With", "80G Eligible",
        "Camp", "Batch",
        "Recorded By", "Remarks", "Cancelled At", "Cancelled By", "Cancellation Reason",
    ])
    for d in rows:
        donor = d.donor
        specific_purpose = d.specific_purpose
        # Online donations carry a real time-of-day (set the instant the
        # payment was confirmed); offline entries are always saved at
        # midnight since only a date is captured for those, so a time
        # component would be misleading noise -- see the same convention
        # in the Donations Log table and detail modal.
        date_str = (
            to_ist(d.donation_date).strftime("%d-%m-%Y %H:%M")
            if d.payment_mode == "online"
            else d.donation_date.strftime("%d-%m-%Y")
        )
        writer.writerow(csv_safe_row([
            d.receipt_number or "",
            date_str,
            d.status,
            donor.full_name,
            donor.phone or "",
            donor.whatsapp_number or "",
            donor.email or "",
            donor.pan or "",
            donor.address or "",
            donor.city or "",
            donor.state or "",
            donor.pincode or "",
            float(d.amount),
            d.payment_mode,
            d.reference_display or "",
            d.razorpay_order_id or "",
            d.campaign.name,
            specific_purpose,
            d.associated_with.name if d.associated_with else "",
            "Yes" if d.effective_is_80g else "No",
            d.camp_name or "",
            d.batch_name or "",
            d.recorded_by or "",
            d.remarks or "",
            to_ist(d.cancelled_at).strftime("%d-%m-%Y %H:%M") if d.cancelled_at else "",
            d.cancelled_by or "",
            d.cancellation_reason or "",
        ]))

    filename_status = status if status != "all" else "all-statuses"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=Donations_{filename_status}.csv"},
    )


@bp.route("/export/monthly")
@login_required
def export_monthly_report():
    """Full monthly donor report -- every successful donation in the given
    calendar month, with the donor's complete details (contact, address,
    PAN) alongside the donation's own details (amount, mode, reference,
    campaign, receipt number, 80G eligibility). Broader than
    export_collections (which is FY-wide and has fewer donor fields) --
    this is meant to be handed off as one month's complete donor list,
    e.g. for a mailing list or an external audit request.

    Cancelled donations are excluded for free by the existing
    status == "success" filter (see Donation.status / the cancellation
    system), same as every other export/total in this file.
    """
    # now_ist(), not datetime.date.today() -- the server's own clock is UTC
    # (e.g. on Render), so "today" would read as the wrong calendar date for
    # the ~5.5 hours a day (roughly 12:00 AM-5:30 AM IST) where UTC hasn't
    # rolled over to the same day yet.
    today = now_ist().date()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month

    start = datetime.date(year, month, 1)
    end = datetime.date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)

    rows = (
        db.session.query(Donation, Donor, Campaign)
        .join(Donor, Donation.donor_id == Donor.id)
        .join(Campaign, Donation.campaign_id == Campaign.id)
        .filter(
            Donation.status == "success",
            Donation.donation_date >= start,
            Donation.donation_date < end,
        )
        .order_by(Donation.donation_date)
        .all()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Receipt No", "Date", "Donor Name", "Phone", "WhatsApp", "Email", "PAN",
        "Address", "City", "State", "Pincode",
        "Amount", "Payment Mode", "Reference", "Campaign", "80G Eligible", "Recorded By",
    ])
    for donation, donor, campaign in rows:
        writer.writerow(csv_safe_row([
            donation.receipt_number,
            donation.donation_date.strftime("%d-%m-%Y"),
            donor.full_name,
            donor.phone or "",
            donor.whatsapp_number or "",
            donor.email or "",
            donor.pan or "",
            donor.address or "",
            donor.city or "",
            donor.state or "",
            donor.pincode or "",
            float(donation.amount),
            donation.payment_mode,
            donation.reference_display or "",
            campaign.name,
            "Yes" if donation.effective_is_80g else "No",
            donation.recorded_by or "",
        ]))

    month_label = start.strftime("%Y-%m")
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=Monthly_Donor_Report_{month_label}.csv"},
    )


@bp.route("/donors/lapsed")
@login_required
def lapsed_donors():
    """Donors who gave in each of the last 3 months before last month, but
    NOT last month -- i.e. likely-recurring donors who may need a follow-up."""
    # now_ist(), not datetime.date.today() -- the server's own clock is UTC
    # (e.g. on Render), so "today" would read as the wrong calendar date for
    # the ~5.5 hours a day (roughly 12:00 AM-5:30 AM IST) where UTC hasn't
    # rolled over to the same day yet.
    today = now_ist().date()

    def month_key(d):
        return (d.year, d.month)

    def months_ago(base, i):
        total_months = base.year * 12 + (base.month - 1) - i
        y, m = divmod(total_months, 12)
        return datetime.date(y, m + 1, 1)

    start_of_this_month = today.replace(day=1)
    months_back = [month_key(months_ago(start_of_this_month, i)) for i in range(1, 5)]
    last_month_key = months_back[0]

    earliest_month = months_ago(start_of_this_month, 4)
    query_start, _ = ist_day_bounds_utc(earliest_month)
    query_end, _ = ist_day_bounds_utc(start_of_this_month)
    months_by_donor = defaultdict(set)
    for donor_id, donated_at in db.session.query(Donation.donor_id, Donation.donation_date).filter(
        Donation.status == "success", Donation.donation_date >= query_start,
        Donation.donation_date < query_end,
    ):
        ist_date = to_ist(donated_at).date()
        months_by_donor[donor_id].add(month_key(ist_date))

    prior_three = set(months_back[1:4])
    lapsed_ids = [
        donor_id for donor_id, donated_months in months_by_donor.items()
        if prior_three.issubset(donated_months) and last_month_key not in donated_months
    ]
    preacher_id = request.args.get("preacher_id", "").strip()
    if lapsed_ids:
        query = Donor.query.filter(Donor.id.in_(lapsed_ids))
        if preacher_id == "none":
            query = query.filter(Donor.connected_preacher_id.is_(None))
        elif preacher_id.isdigit():
            query = query.filter(Donor.connected_preacher_id == int(preacher_id))
        lapsed = query.order_by(Donor.full_name).all()
    else:
        lapsed = []

    preachers = Preacher.query.order_by(Preacher.name).all()
    return render_template(
        "admin/lapsed_donors.html",
        donors=lapsed,
        preachers=preachers,
        preacher_id=preacher_id,
    )


# ---------------------------------------------------------------------------
# IYF Camps
# ---------------------------------------------------------------------------
# Donations collected from students at IYF camps. Structurally these are
# ordinary offline donations -- they go through the same
# _create_offline_donation() path, get real receipt numbers from the same
# counter, and show up in the Donations Log like everything else. The only
# thing that makes them camp donations is the camp_name/batch_name pair on
# the row, which is what the per-camp totals group by.
#
# Two deliberate differences from the Offline Donation tab:
#   - They're always filed against the "IYF Camps" campaign, created on
#     first use. Camp money is its own stream; putting it under an existing
#     campaign would corrupt that campaign's totals.
#   - Nothing is emailed or WhatsApped, ever. Most of this data arrives as a
#     Zoho export of payments students made weeks earlier, and messaging
#     hundreds of them retrospectively would be worse than useless. Receipts
#     are still generated and downloadable from the admin side.

IYF_CAMP_IMPORT_REQUIRED_COLUMNS = ["full_name", "amount", "camp_name"]
IYF_CAMP_IMPORT_COLUMNS = [
    "full_name", "amount", "camp_name", "batch_name", "donation_date",
    "payment_mode", "phone", "email", "bank_transaction_id", "remarks",
]

# Shared by the CSV template and the .xlsx one, so the two can't drift
# into showing different examples of the same thing.
IYF_CAMP_DEMO_ROWS = [
    {
        "full_name": "Ravi Sharma", "amount": "1100", "camp_name": "Utkarsha 2026",
        "batch_name": "Batch A", "donation_date": "2026-08-01", "payment_mode": "cash",
        "phone": "9876543210", "email": "ravi@example.com",
        "bank_transaction_id": "", "remarks": "",
    },
    {
        "full_name": "Anita Verma", "amount": "2100", "camp_name": "Utkarsha 2026",
        "batch_name": "Batch B", "donation_date": "2026-08-02", "payment_mode": "online",
        "phone": "9812345678", "email": "",
        "bank_transaction_id": "pay_TO5ASGCNZOi4fP", "remarks": "Paid via Zoho",
    },
]


@bp.route("/iyf-camps")
@login_required
def iyf_camps():
    camps = Camp.query.order_by(Camp.is_active.desc(), Camp.name).all()
    batch_names = _known_batch_names()

    recent = (
        Donation.query.filter(Donation.camp_name.isnot(None))
        .order_by(Donation.id.desc())
        .limit(25)
        .all()
    )

    return render_template(
        "admin/iyf_camps.html",
        camps=camps, batch_names=batch_names, recent=recent,
        today=datetime.date.today(),
        import_columns=IYF_CAMP_IMPORT_COLUMNS,
        required_columns=IYF_CAMP_IMPORT_REQUIRED_COLUMNS,
        tab=request.args.get("tab", "single"),
    )


@bp.route("/iyf-camps/single", methods=["POST"])
@login_required
def iyf_camp_single():
    form = request.form

    # Resolved against the Camp list rather than taken as typed, so the
    # stored name is always the camp's own spelling.
    camp_name = _resolve_camp_name(form.get("camp_name"))
    if not camp_name:
        flash("Please choose a camp from the list. Add it under Manage Camps first if it's missing.")
        return redirect(url_for("admin.iyf_camps"))

    try:
        amount = float(form.get("amount") or 0)
    except ValueError:
        amount = 0
    if amount <= 0:
        flash("Enter a valid amount.")
        return redirect(url_for("admin.iyf_camps"))

    if not (form.get("full_name") or "").strip():
        flash("Student name is required.")
        return redirect(url_for("admin.iyf_camps"))

    # Phone is optional here (unlike the public forms): a camp register
    # often has only a name against a cash payment. But a value that *is*
    # given still has to be a real number, or donor dedup starts matching
    # unrelated students to each other on a mistyped phone.
    phone = (form.get("phone") or "").strip()
    if phone and not is_valid_phone(phone):
        flash("That phone number doesn't look right. Please enter a 10-digit mobile number, a foreign number starting with + and country code, or leave it blank.")
        return redirect(url_for("admin.iyf_camps"))

    donation_date_str = form.get("donation_date")
    try:
        donation_date = (
            datetime.datetime.strptime(donation_date_str, "%Y-%m-%d")
            if donation_date_str else datetime.datetime.utcnow()
        )
    except ValueError:
        flash("That donation date doesn't look right.")
        return redirect(url_for("admin.iyf_camps"))

    result = _create_offline_donation(
        donor_data=form,
        campaign=_iyf_camp_campaign(),
        amount=amount,
        payment_mode=form.get("payment_mode", "cash"),
        donation_date=donation_date,
        recorded_by=current_user.username,
        bank_transaction_id=form.get("bank_transaction_id"),
        remarks=form.get("remarks"),
        camp_name=camp_name,
        batch_name=_normalize_camp_text(form.get("batch_name")),
        # See the module comment above -- camp entries never notify.
        send_notifications=False,
    )

    if not result["ok"]:
        flash(result["error"])
        return redirect(url_for("admin.iyf_camps"))

    log_activity(
        "iyf_camp_donation", target_type="donation", target_id=result["donation"].id,
        details=f"Camp '{camp_name}' donation Rs. {amount:.2f}, receipt {result['receipt_number']}",
    )
    db.session.commit()

    msg = f"Recorded Rs. {amount:.0f} for {camp_name} -- receipt {result['receipt_number']}."
    if not result["pdf_ok"]:
        msg += " (The receipt PDF couldn't be generated; it can be downloaded again later.)"
    flash(msg)
    return redirect(url_for("admin.iyf_camps"))


@bp.route("/iyf-camps/bulk", methods=["POST"])
@login_required
def iyf_camp_bulk():
    file = request.files.get("csv_file")
    if not file or not file.filename:
        flash("Please choose a CSV file to upload.")
        return redirect(url_for("admin.iyf_camps", tab="bulk"))

    try:
        reader = _table_from_upload(file)
        fieldnames = {(f or "").strip() for f in (reader.fieldnames or [])}
    except _UploadReadError as exc:
        # Says what's actually wrong with the file. The generic message
        # below used to cover this case too, which told someone whose
        # Excel file needed re-saving to upload a CSV instead.
        flash(str(exc))
        return redirect(url_for("admin.iyf_camps", tab="bulk"))
    except Exception:
        flash("Couldn't read that file -- please upload a CSV or Excel (.xlsx) file.")
        return redirect(url_for("admin.iyf_camps", tab="bulk"))

    missing = [c for c in IYF_CAMP_IMPORT_REQUIRED_COLUMNS if c not in fieldnames]
    if missing:
        flash(
            "That CSV is missing required column(s): " + ", ".join(missing)
            + ". Download the template below for the full column list."
        )
        return redirect(url_for("admin.iyf_camps", tab="bulk"))

    preview = request.form.get("action") == "preview"  # dry run -- see bulk_import_donations
    # create=False on a dry run: this call commits, so previewing used to
    # create the IYF Camps campaign while reporting that nothing had been
    # saved. May be None here; only the non-preview path dereferences it.
    campaign = _iyf_camp_campaign(create=not preview)
    results, created = [], 0
    ambiguous_dates = []  # see _parse_import_date

    for line_num, row in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items() if k}
        row_errors = []

        full_name = row.get("full_name", "")
        if not full_name:
            row_errors.append("full_name is required")

        raw_camp = _normalize_camp_text(row.get("camp_name"))
        camp_name = _resolve_camp_name(raw_camp)
        if not raw_camp:
            row_errors.append("camp_name is required")
        elif not camp_name:
            # Named rather than silently created: an unrecognised camp in
            # an export is nearly always a spelling difference, and
            # inventing a camp for it would split that camp's total in two
            # -- the exact failure the managed list exists to prevent.
            row_errors.append(
                f"no camp named '{raw_camp}' -- add it under Manage Camps, or correct the spelling"
            )

        try:
            amount = float(row.get("amount") or 0)
            if amount <= 0:
                row_errors.append("amount must be greater than 0")
        except ValueError:
            amount = 0
            row_errors.append(f"invalid amount '{row.get('amount')}'")

        phone = row.get("phone", "")
        if phone and not is_valid_phone(phone):
            # Not fatal on purpose: a Zoho export can carry a phone mangled
            # into scientific notation by a spreadsheet round-trip, and
            # losing the whole donation over an unusable phone number would
            # be the wrong trade. Dropped with a note instead, so the money
            # is still recorded against the right student and camp.
            row_errors.append(f"phone '{phone}' isn't a valid 10-digit mobile -- imported without it")
            phone = ""

        payment_mode = (row.get("payment_mode") or "cash").lower()
        if payment_mode not in ("cash", "cheque", "bank_transfer", "online"):
            row_errors.append(f"payment_mode must be cash, cheque, bank_transfer, or online (got '{payment_mode}')")

        donation_date = _parse_import_date(
            row.get("donation_date"), "donation_date", row_errors, ambiguous=ambiguous_dates)

        # Mirrors the check inside _create_offline_donation so a preview
        # can't promise a row the real run will refuse.
        reference_error = _payment_reference_error(
            payment_mode, None, row.get("bank_transaction_id"))
        if reference_error:
            row_errors.append(reference_error)

        fatal = [e for e in row_errors if "imported without it" not in e]
        if fatal:
            results.append({"line": line_num, "name": full_name or "(blank)", "ok": False, "errors": fatal})
            continue

        if preview:
            results.append({
                "line": line_num, "name": full_name, "ok": True, "preview": True,
                # The constant, not campaign.name -- campaign is None on a
                # dry run when the IYF Camps campaign doesn't exist yet.
                "amount": amount, "campaign": IYF_CAMP_CAMPAIGN_NAME,
                "donation_date": (
                    datetime.datetime.combine(donation_date, datetime.time())
                    if donation_date else None
                ),
                "payment_mode": payment_mode,
                "warnings": [e for e in row_errors if "imported without it" in e],
            })
            created += 1
            continue

        result = _create_offline_donation(
            donor_data={
                "full_name": full_name, "phone": phone, "email": row.get("email", ""),
            },
            campaign=campaign,
            amount=amount,
            payment_mode=payment_mode,
            donation_date=(
                datetime.datetime.combine(donation_date, datetime.time())
                if donation_date else datetime.datetime.utcnow()
            ),
            recorded_by=current_user.username,
            bank_transaction_id=row.get("bank_transaction_id"),
            remarks=row.get("remarks"),
            camp_name=camp_name,
            batch_name=_normalize_camp_text(row.get("batch_name")),
            send_notifications=False,
        )

        if not result["ok"]:
            results.append({"line": line_num, "name": full_name, "ok": False, "errors": [result["error"]]})
            continue

        created += 1
        results.append({
            "line": line_num, "name": full_name, "ok": True,
            "receipt_number": result["receipt_number"],
            "warnings": [e for e in row_errors if "imported without it" in e],
        })

    if preview:
        flash(
            f"Preview only -- nothing has been saved. {created} row(s) would be "
            f"imported, {len(results) - created} skipped."
            + _ambiguous_date_warning(ambiguous_dates)
        )
    else:
        log_activity("iyf_camp_bulk_import", details=f"Imported {created} camp donation(s) from CSV")
        db.session.commit()

    camps = Camp.query.order_by(Camp.is_active.desc(), Camp.name).all()
    batch_names = _known_batch_names()
    return render_template(
        "admin/iyf_camps.html",
        camps=camps, batch_names=batch_names,
        recent=Donation.query.filter(Donation.camp_name.isnot(None))
                             .order_by(Donation.id.desc()).limit(25).all(),
        today=datetime.date.today(),
        import_columns=IYF_CAMP_IMPORT_COLUMNS,
        required_columns=IYF_CAMP_IMPORT_REQUIRED_COLUMNS,
        tab="bulk", bulk_preview=preview, bulk_summary=_preview_summary(results),
        bulk_results=results, bulk_created=created,
        bulk_skipped=len(results) - created,
    )


@bp.route("/iyf-camps/template.csv")
@login_required
def iyf_camp_template():
    """A CSV with the exact headers the importer expects, plus two example
    rows -- easier to hand someone than a column list they have to
    transcribe, and it round-trips through Excel without surprises."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=IYF_CAMP_IMPORT_COLUMNS)
    writer.writeheader()
    writer.writerows(IYF_CAMP_DEMO_ROWS)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=iyf_camp_import_template.csv"},
    )


@bp.route("/iyf-camps/template.xlsx")
@login_required
def iyf_camp_template_xlsx():
    return _demo_workbook(
        IYF_CAMP_IMPORT_COLUMNS, IYF_CAMP_DEMO_ROWS, "iyf_camp_import_template.xlsx")


# --- Camp list management -------------------------------------------------
# The camps offered in the entry dropdown. Kept deliberately separate from
# the donations themselves: Donation.camp_name is a copy of the name taken
# when the donation was recorded, so deleting a camp here never disturbs
# what it collected. See the Camp model docstring for why.

@bp.route("/iyf-camps/manage", methods=["GET", "POST"])
@login_required
@admin_role_required
def camps():
    if request.method == "POST":
        name = _normalize_camp_text(request.form.get("name"))
        if not name:
            flash("Camp name is required.")
            return redirect(url_for("admin.camps"))

        # Case-insensitive, because "utkarsha 2026" and "Utkarsha 2026"
        # being two camps is exactly what this list exists to prevent.
        if Camp.query.filter(func.lower(Camp.name) == name.lower()).first():
            flash(f"There's already a camp called '{name}'.")
            return redirect(url_for("admin.camps"))

        camp = Camp(name=name)
        db.session.add(camp)
        db.session.commit()
        log_activity("camp_create", target_type="camp", target_id=camp.id, details=f"Created camp '{name}'")
        db.session.commit()
        flash(f"Camp '{name}' added.")
        return redirect(url_for("admin.camps"))

    camps_list = Camp.query.order_by(Camp.is_active.desc(), Camp.name).all()

    # How much each camp has collected, so staff can see what they'd be
    # detaching before deleting one.
    totals = dict(
        db.session.query(Donation.camp_name, func.coalesce(func.sum(Donation.amount), 0))
        .filter(Donation.camp_name.isnot(None), Donation.status == "success")
        .group_by(Donation.camp_name).all()
    )
    counts = dict(
        db.session.query(Donation.camp_name, func.count(Donation.id))
        .filter(Donation.camp_name.isnot(None), Donation.status == "success")
        .group_by(Donation.camp_name).all()
    )
    return render_template("admin/camps.html", camps=camps_list, totals=totals, counts=counts)


@bp.route("/iyf-camps/manage/<int:camp_id>/edit", methods=["POST"])
@login_required
@admin_role_required
def camp_edit(camp_id):
    camp = Camp.query.get_or_404(camp_id)
    new_name = _normalize_camp_text(request.form.get("name"))
    if not new_name:
        flash("Camp name is required.")
        return redirect(url_for("admin.camps"))

    clash = Camp.query.filter(func.lower(Camp.name) == new_name.lower(), Camp.id != camp.id).first()
    if clash:
        flash(f"There's already a camp called '{clash.name}'.")
        return redirect(url_for("admin.camps"))

    old_name = camp.name
    camp.name = new_name
    camp.is_active = request.form.get("is_active") == "yes"

    # Carry the rename onto donations already recorded under the old name.
    # Without this a corrected spelling would split one camp's history into
    # two totals -- the old name still sitting on past donations, the new
    # one collecting everything from here. This is the whole reason renames
    # go through a form rather than being edited row by row.
    renamed = 0
    if old_name != new_name:
        renamed = (
            Donation.query.filter(Donation.camp_name == old_name)
            .update({Donation.camp_name: new_name}, synchronize_session=False)
        )

    db.session.commit()
    log_activity(
        "camp_edit", target_type="camp", target_id=camp.id,
        details=f"Renamed camp '{old_name}' to '{new_name}'" if old_name != new_name
                else f"Updated camp '{new_name}'",
    )
    db.session.commit()

    msg = f"Camp updated to '{new_name}'."
    if renamed:
        msg += f" {renamed} existing donation(s) moved with it."
    flash(msg)
    return redirect(url_for("admin.camps"))


@bp.route("/iyf-camps/manage/<int:camp_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def camp_delete(camp_id):
    camp = Camp.query.get_or_404(camp_id)
    name = camp.name

    # Safe to delete outright whatever has been collected: the donations
    # carry the camp name themselves, so they keep reporting under it. This
    # only removes the camp from the entry dropdown.
    kept = Donation.query.filter(Donation.camp_name == name).count()

    db.session.delete(camp)
    db.session.commit()
    log_activity(
        "camp_delete", target_type="camp", target_id=camp_id,
        details=f"Deleted camp '{name}' ({kept} donation(s) retained under that name)",
    )
    db.session.commit()

    msg = f"Camp '{name}' removed from the list."
    if kept:
        msg += f" Its {kept} donation(s) and their totals are unaffected."
    flash(msg)
    return redirect(url_for("admin.camps"))


# --- Camp collections report ----------------------------------------------

def _camp_report_filters():
    """Resolve the camp/date filters shared by the collections report and
    its exports, so an export always matches what's on screen.

    Returns (query, filters). Only successful donations count -- cancelled
    ones are money that came back out again, and a report used to reconcile
    what a camp actually raised must not include them.
    """
    query = Donation.query.filter(
        Donation.camp_name.isnot(None), Donation.status == "success"
    )

    camp = (request.args.get("camp") or "").strip()
    if camp:
        query = query.filter(Donation.camp_name == camp)

    date_from_raw = (request.args.get("date_from") or "").strip()
    date_to_raw = (request.args.get("date_to") or "").strip()
    try:
        if date_from_raw:
            query = query.filter(
                Donation.donation_date >= datetime.datetime.strptime(date_from_raw, "%Y-%m-%d")
            )
        if date_to_raw:
            # donation_date carries a time for online payments, so a plain
            # <= against midnight would drop everything later that day.
            query = query.filter(
                Donation.donation_date
                < datetime.datetime.strptime(date_to_raw, "%Y-%m-%d") + datetime.timedelta(days=1)
            )
    except ValueError:
        date_from_raw = date_to_raw = ""

    return query, {"camp": camp, "date_from": date_from_raw, "date_to": date_to_raw}


def _camp_totals(query):
    return (
        query.with_entities(
            Donation.camp_name,
            func.count(Donation.id),
            func.coalesce(func.sum(Donation.amount), 0),
        )
        .group_by(Donation.camp_name)
        .order_by(func.coalesce(func.sum(Donation.amount), 0).desc())
        .all()
    )


def _camp_monthly_totals(query):
    """Month-by-month totals.

    Grouped with extract() rather than strftime/date_trunc because those are
    dialect-specific -- the tests run on SQLite and production is Postgres,
    and a report that only works on one of them isn't a report.
    """
    rows = (
        query.with_entities(
            extract("year", Donation.donation_date).label("y"),
            extract("month", Donation.donation_date).label("m"),
            func.count(Donation.id),
            func.coalesce(func.sum(Donation.amount), 0),
        )
        .group_by("y", "m")
        .order_by("y", "m")
        .all()
    )
    out = []
    for y, m, count, total in rows:
        label = datetime.date(int(y), int(m), 1).strftime("%b %Y")
        out.append((label, int(count), float(total)))
    return out


@bp.route("/iyf-camps/collections")
@login_required
def iyf_camp_collections():
    query, filters = _camp_report_filters()
    return render_template(
        "admin/iyf_camp_collections.html",
        camp_totals=_camp_totals(query),
        monthly_totals=_camp_monthly_totals(query),
        camp_names=sorted(
            c for (c,) in db.session.query(Donation.camp_name)
            .filter(Donation.camp_name.isnot(None)).distinct().all() if c
        ),
        **filters,
    )


@bp.route("/iyf-camps/export/<report>.csv")
@login_required
def iyf_camp_export(report):
    """CSV of the collections report, honouring the on-screen filters.

    Three shapes, because they answer different questions: camp-wise for
    "what did each camp raise", monthly for "what came in when", and detail
    for the row-level data staff reconcile against a Zoho export or a
    cash book.
    """
    query, filters = _camp_report_filters()
    out = io.StringIO()
    writer = csv.writer(out)

    if report == "camp":
        writer.writerow(["Camp", "Donations", "Total"])
        for camp, count, total in _camp_totals(query):
            writer.writerow(csv_safe_row([camp, count, float(total)]))

    elif report == "monthly":
        writer.writerow(["Month", "Donations", "Total"])
        for label, count, total in _camp_monthly_totals(query):
            writer.writerow(csv_safe_row([label, count, total]))

    elif report == "detail":
        writer.writerow([
            "Date", "Receipt No", "Student", "Phone", "Email",
            "Camp", "Batch", "Amount", "Payment Mode", "Reference", "Recorded By",
        ])
        for d in query.order_by(Donation.camp_name, Donation.donation_date).all():
            donor = d.donor
            writer.writerow(csv_safe_row([
                d.donation_date.strftime("%d-%m-%Y") if d.donation_date else "",
                d.receipt_number or "",
                donor.full_name if donor else "",
                (donor.phone or "") if donor else "",
                (donor.email or "") if donor else "",
                d.camp_name or "",
                d.batch_name or "",
                float(d.amount),
                d.payment_mode or "",
                d.reference_display or "",
                d.recorded_by or "",
            ]))
    else:
        abort(404)

    # Name the file after what's in it -- a folder of "export.csv" is
    # useless a month later when someone asks which camp a figure came from.
    parts = ["IYF_Camps", report]
    if filters["camp"]:
        parts.append(re.sub(r"[^A-Za-z0-9]+", "_", filters["camp"]).strip("_"))
    if filters["date_from"] or filters["date_to"]:
        parts.append(f"{filters['date_from'] or 'start'}_to_{filters['date_to'] or 'today'}")
    filename = "-".join(parts) + ".csv"

    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"},
    )


@bp.route("/settings/backup/restore", methods=["POST"])
@login_required
@admin_role_required
def restore_backup_upload():
    """Restore a backup ZIP from the Data Backup page.

    Restoring is the most destructive thing this admin panel can do, so
    three guards sit in front of it, all of which have to be got past
    deliberately:

      1. Preview is the default. The form's Preview button reports what
         would change and writes nothing. Applying takes a separate,
         differently-labelled button.
      2. Applying requires typing RESTORE. A misclick can't do it.
      3. A backup of the CURRENT database is taken and saved before any
         write. The CLI script tells you to do this by hand and trusts you
         to remember; here it's automatic, because the moment you need it
         is exactly the moment you'll have forgotten.

    Admin-only (staff can't reach it), on top of all of the above.
    """
    file = request.files.get("backup_zip")
    if not file or not file.filename:
        flash("Please choose a backup ZIP file.")
        return redirect(url_for("admin.data_backup"))

    apply_changes = request.form.get("mode") == "apply"
    wipe = request.form.get("wipe") == "yes"

    if apply_changes and (request.form.get("confirm") or "").strip().upper() != "RESTORE":
        flash("Type RESTORE in the confirmation box to apply a restore. Nothing was changed.")
        return redirect(url_for("admin.data_backup"))

    zip_bytes = file.read()

    safety_backup = None
    if apply_changes:
        # Before touching anything. If this fails, the restore doesn't run:
        # going ahead without a way back is not a trade worth making.
        try:
            safety_backup = run_backup(current_app, send_email=False)
        except Exception:
            current_app.logger.exception("Pre-restore safety backup failed")
            flash(
                "Couldn't take a safety backup of the current data, so the restore was "
                "cancelled. Nothing was changed."
            )
            return redirect(url_for("admin.data_backup"))

    try:
        result = restore_backup_zip(db, zip_bytes, wipe=wipe, dry_run=not apply_changes)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Backup restore failed")
        flash(f"Restore failed: {exc}. Nothing was changed.")
        return redirect(url_for("admin.data_backup"))

    if not apply_changes:
        db.session.rollback()
    else:
        db.session.commit()
        log_activity(
            "backup_restore",
            details=f"Restored {file.filename}"
                    + (" (wipe first)" if wipe else " (upsert)")
                    + (f"; safety backup {safety_backup['filename']}" if safety_backup else ""),
        )
        db.session.commit()

    summary = ", ".join(
        f"{name.replace('.csv','')}: {ins} new / {upd} updated"
        for name, ins, upd in result["tables"]
    )
    if apply_changes:
        flash(f"Restore complete. {summary}.")
        if safety_backup:
            flash(f"A backup of the previous data was saved first as {safety_backup['filename']}.")
    else:
        flash(f"Preview only -- nothing was changed. This backup would apply: {summary}.")
    if result["missing"]:
        flash("Not in this backup (left as-is): " + ", ".join(result["missing"]) + ".")

    return redirect(url_for("admin.data_backup"))


# --- Courses Collections Dashboard & Course Management --------------------

COURSE_FEES_CAMPAIGN_NAME = "Course Fees"
DEFAULT_COURSE_NAMES = [
    "Bhakti Shastri",
    "Bhakti Vaibhav",
    "Bhakti Vedanta",
    "Bhakti Sarvabhauma",
    "Bhagavad Gita Course",
    "Discover Yourself (DYS)",
]


def _course_fees_campaign(create=True):
    """The campaign course fee / course donation collections are recorded under.
    Always Non-80G (is_80g=False) and always delivers receipts to the donor
    (suppress_receipt=False)."""
    campaign = Campaign.query.filter_by(name=COURSE_FEES_CAMPAIGN_NAME).first()
    if campaign is None and create:
        campaign = Campaign(
            name=COURSE_FEES_CAMPAIGN_NAME,
            description="Course fees and study contributions (Bhakti Shastri, Bhakti Vaibhav, etc.).",
            is_80g=False,
            suppress_receipt=False,
        )
        db.session.add(campaign)
        db.session.commit()
    elif campaign is not None and create and (campaign.is_80g or campaign.suppress_receipt):
        campaign.is_80g = False
        campaign.suppress_receipt = False
        db.session.commit()
    return campaign


def _ensure_courses_seeded():
    campaign = _course_fees_campaign(create=True)
    if Course.query.count() == 0:
        for name in DEFAULT_COURSE_NAMES:
            db.session.add(Course(name=name, is_active=True))
        db.session.commit()
    return campaign


def _normalize_course_name(value):
    if not value:
        return None
    return " ".join(str(value).split())[:150] or None


def _course_report_filters(campaign=None):
    """Resolve the course/mode/search/date filters shared by the Courses
    Collections Dashboard and its CSV exports.
    Strictly includes only donations linked to a Course (i.e. collected via the
    /courses form or recorded with a course selected)."""
    query = Donation.query.filter(
        Donation.course_id.isnot(None),
        Donation.status == "success",
    )

    course_id = request.args.get("course_id", type=int)
    if course_id:
        query = query.filter(Donation.course_id == course_id)

    mode = (request.args.get("mode") or "").strip().lower()
    if mode in ("online", "cash", "bank_transfer", "cheque"):
        query = query.filter(Donation.payment_mode == mode)
    else:
        mode = ""

    q = (request.args.get("q") or "").strip()
    if q:
        like_pat = f"%{q}%"
        query = query.outerjoin(Donor, Donation.donor_id == Donor.id).filter(
            or_(
                Donor.full_name.ilike(like_pat),
                Donor.phone.ilike(like_pat),
                Donor.email.ilike(like_pat),
                Donation.receipt_number.ilike(like_pat),
                Donation.razorpay_payment_id.ilike(like_pat),
                Donation.bank_transaction_id.ilike(like_pat),
                Donation.cheque_number.ilike(like_pat),
            )
        )

    date_from_raw = (request.args.get("date_from") or "").strip()
    date_to_raw = (request.args.get("date_to") or "").strip()
    try:
        if date_from_raw:
            query = query.filter(
                Donation.donation_date >= datetime.datetime.strptime(date_from_raw, "%Y-%m-%d")
            )
        if date_to_raw:
            query = query.filter(
                Donation.donation_date
                < datetime.datetime.strptime(date_to_raw, "%Y-%m-%d") + datetime.timedelta(days=1)
            )
    except ValueError:
        date_from_raw = date_to_raw = ""

    return query, {
        "course_id": course_id,
        "mode": mode,
        "q": q,
        "date_from": date_from_raw,
        "date_to": date_to_raw,
    }


def _course_totals(query):
    """Aggregate count and total per course for the filtered query."""
    total_expr = func.coalesce(func.sum(Donation.amount), 0).label("total_amount")
    rows = (
        query.join(Course, Donation.course_id == Course.id)
        .with_entities(
            Course.name,
            func.count(Donation.id),
            total_expr,
        )
        .group_by(Course.name)
        .order_by(total_expr.desc())
        .all()
    )
    return [(name, int(count), float(total)) for name, count, total in rows]


def _course_monthly_totals(query):
    rows = (
        query.with_entities(
            extract("year", Donation.donation_date).label("y"),
            extract("month", Donation.donation_date).label("m"),
            func.count(Donation.id),
            func.coalesce(func.sum(Donation.amount), 0),
        )
        .group_by("y", "m")
        .order_by("y", "m")
        .all()
    )
    out = []
    for y, m, count, total in rows:
        label = datetime.date(int(y), int(m), 1).strftime("%b %Y")
        out.append((label, int(count), float(total)))
    return out


@bp.route("/courses")
@login_required
def courses_dashboard():
    campaign = _ensure_courses_seeded()
    courses = Course.query.order_by(Course.is_active.desc(), Course.name).all()
    query, filters = _course_report_filters(campaign)

    course_totals = _course_totals(query)
    monthly_totals_list = _course_monthly_totals(query)

    grand_total = sum(t for _, _, t in course_totals)
    total_count = sum(c for _, c, _ in course_totals)

    today = now_ist().date()
    month_start = datetime.datetime(today.year, today.month, 1)
    this_month_total = float(
        query.filter(Donation.donation_date >= month_start)
        .with_entities(func.coalesce(func.sum(Donation.amount), 0))
        .scalar()
        or 0
    )

    entries = (
        query.options(joinedload(Donation.donor), joinedload(Donation.course))
        .order_by(Donation.donation_date.desc(), Donation.id.desc())
        .limit(200)
        .all()
    )

    return render_template(
        "admin/courses_dashboard.html",
        campaign=campaign,
        courses=courses,
        course_totals=course_totals,
        monthly_totals=monthly_totals_list,
        grand_total=grand_total,
        total_count=total_count,
        this_month_total=this_month_total,
        active_courses_count=sum(1 for c in courses if c.is_active),
        entries=entries,
        today=today,
        tab=request.args.get("tab", "collections"),
        **filters,
    )


@bp.route("/courses/record", methods=["POST"])
@login_required
def course_record_offline():
    campaign = _ensure_courses_seeded()
    form = request.form

    course_id, error = _validated_id_from_form(form, "course_id", Course, "course")
    if error or not course_id:
        flash(error or "Please choose a course from the list.")
        return redirect(url_for("admin.courses_dashboard", tab="single"))
    course = Course.query.get(course_id)

    try:
        amount = float(form.get("amount") or 0)
    except ValueError:
        amount = 0
    if amount <= 0:
        flash("Please enter a valid amount.")
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    if not (form.get("full_name") or "").strip():
        flash("Student / Participant name is required.")
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    phone = (form.get("phone") or "").strip()
    if phone and not is_valid_phone(phone):
        flash("That phone number doesn't look right. Please enter a 10-digit mobile number, a foreign number starting with + and country code, or leave it blank.")
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    pan = (form.get("pan") or "").strip().upper()
    if pan and not is_valid_pan(pan):
        flash("That PAN doesn't look right. It should be 10 characters like ABCDE1234F.")
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    high_value_error = high_value_pan_address_error(amount, pan, form.get("address"))
    if high_value_error:
        flash(high_value_error)
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    donation_date_str = form.get("donation_date")
    try:
        donation_date = (
            datetime.datetime.strptime(donation_date_str, "%Y-%m-%d")
            if donation_date_str else datetime.datetime.utcnow()
        )
    except ValueError:
        flash("That payment date doesn't look right.")
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    send_notifications = form.get("send_notifications") == "yes"

    result = _create_offline_donation(
        donor_data=form,
        campaign=campaign,
        amount=amount,
        payment_mode=form.get("payment_mode", "cash"),
        donation_date=donation_date,
        recorded_by=current_user.username,
        course_id=course.id,
        cheque_number=form.get("cheque_number"),
        cheque_bank_name=form.get("cheque_bank_name"),
        bank_transaction_id=form.get("bank_transaction_id"),
        remarks=form.get("remarks"),
        send_notifications=send_notifications,
    )

    if not result["ok"]:
        flash(result["error"], "danger")
        return redirect(url_for("admin.courses_dashboard", tab="single"))

    log_activity(
        "course_fee_recorded", target_type="donation", target_id=result["donation"].id,
        details=f"Course '{course.name}' payment Rs. {amount:.2f}, receipt {result['receipt_number']}",
    )
    db.session.commit()

    msg = f"Recorded Rs. {amount:,.0f} for {course.name} ({result['donor'].full_name}) -- receipt {result['receipt_number']}."
    if not result["pdf_ok"]:
        msg += " (The receipt PDF couldn't be generated; it can be regenerated later.)"
    flash(msg)
    return redirect(url_for("admin.courses_dashboard"))


@bp.route("/courses/export/<report>.csv")
@login_required
def courses_export(report):
    campaign = _course_fees_campaign(create=False)
    query, filters = _course_report_filters(campaign)
    out = io.StringIO()
    writer = csv.writer(out)

    if report == "course":
        writer.writerow(["Course", "Payments", "Total (Rs)"])
        for course_name, count, total in _course_totals(query):
            writer.writerow(csv_safe_row([course_name, count, float(total)]))

    elif report == "monthly":
        writer.writerow(["Month", "Payments", "Total (Rs)"])
        for label, count, total in _course_monthly_totals(query):
            writer.writerow(csv_safe_row([label, count, total]))

    elif report == "detail":
        writer.writerow([
            "Date", "Receipt No", "Student / Donor Name", "Phone", "Email",
            "Course", "Amount (Rs)", "Payment Mode", "Reference", "Remarks", "Recorded By",
        ])
        for d in query.options(joinedload(Donation.donor), joinedload(Donation.course)).order_by(Donation.donation_date.desc(), Donation.id.desc()).all():
            donor = d.donor
            writer.writerow(csv_safe_row([
                d.donation_date.strftime("%d-%m-%Y") if d.donation_date else "",
                d.receipt_number or "",
                donor.full_name if donor else "",
                (donor.phone or "") if donor else "",
                (donor.email or "") if donor else "",
                d.course.name if d.course else "Unspecified Course",
                float(d.amount),
                d.payment_mode or "",
                d.reference_display or "",
                d.remarks or "",
                d.recorded_by or "online",
            ]))
    else:
        abort(404)

    parts = ["Courses", report]
    if filters["course_id"]:
        c_obj = Course.query.get(filters["course_id"])
        if c_obj:
            parts.append(re.sub(r"[^A-Za-z0-9]+", "_", c_obj.name).strip("_"))
    if filters["date_from"] or filters["date_to"]:
        parts.append(f"{filters['date_from'] or 'start'}_to_{filters['date_to'] or 'today'}")
    filename = "-".join(parts) + ".csv"

    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"},
    )


@bp.route("/courses/manage", methods=["GET", "POST"])
@login_required
@admin_role_required
def courses_manage():
    _ensure_courses_seeded()
    if request.method == "POST":
        name = _normalize_course_name(request.form.get("name"))
        if not name:
            flash("Course name is required.")
            return redirect(url_for("admin.courses_manage"))

        if Course.query.filter(func.lower(Course.name) == name.lower()).first():
            flash(f"There's already a course called '{name}'.")
            return redirect(url_for("admin.courses_manage"))

        raw_fee = (request.form.get("suggested_amount") or "").strip()
        suggested_amount = None
        if raw_fee:
            try:
                val = float(raw_fee)
                if val > 0:
                    suggested_amount = val
            except ValueError:
                flash("Suggested fee must be a valid number.")
                return redirect(url_for("admin.courses_manage"))

        course = Course(name=name, suggested_amount=suggested_amount, is_active=True)
        db.session.add(course)
        db.session.commit()
        log_activity("course_create", target_type="course", target_id=course.id, details=f"Created course '{name}'")
        db.session.commit()
        flash(f"Course '{name}' added.")
        return redirect(url_for("admin.courses_manage"))

    courses_list = Course.query.order_by(Course.is_active.desc(), Course.name).all()
    totals = dict(
        db.session.query(Donation.course_id, func.coalesce(func.sum(Donation.amount), 0))
        .filter(Donation.course_id.isnot(None), Donation.status == "success")
        .group_by(Donation.course_id).all()
    )
    counts = dict(
        db.session.query(Donation.course_id, func.count(Donation.id))
        .filter(Donation.course_id.isnot(None), Donation.status == "success")
        .group_by(Donation.course_id).all()
    )
    return render_template("admin/courses_manage.html", courses=courses_list, totals=totals, counts=counts)


@bp.route("/courses/manage/<int:course_id>/edit", methods=["POST"])
@login_required
@admin_role_required
def course_edit(course_id):
    course = Course.query.get_or_404(course_id)
    new_name = _normalize_course_name(request.form.get("name"))
    if not new_name:
        flash("Course name is required.")
        return redirect(url_for("admin.courses_manage"))

    clash = Course.query.filter(func.lower(Course.name) == new_name.lower(), Course.id != course.id).first()
    if clash:
        flash(f"There's already a course called '{clash.name}'.")
        return redirect(url_for("admin.courses_manage"))

    raw_fee = (request.form.get("suggested_amount") or "").strip()
    suggested_amount = None
    if raw_fee:
        try:
            val = float(raw_fee)
            if val > 0:
                suggested_amount = val
        except ValueError:
            flash("Suggested fee must be a valid number.")
            return redirect(url_for("admin.courses_manage"))

    old_name = course.name
    course.name = new_name
    course.suggested_amount = suggested_amount
    course.is_active = request.form.get("is_active") == "yes"
    db.session.commit()

    log_activity(
        "course_edit", target_type="course", target_id=course.id,
        details=f"Renamed course '{old_name}' to '{new_name}'" if old_name != new_name else f"Updated course '{new_name}'",
    )
    db.session.commit()
    flash(f"Course '{new_name}' updated.")
    return redirect(url_for("admin.courses_manage"))


@bp.route("/courses/manage/<int:course_id>/delete", methods=["POST"])
@login_required
@admin_role_required
def course_delete(course_id):
    course = Course.query.get_or_404(course_id)
    used_count = Donation.query.filter_by(course_id=course.id).count()
    if used_count > 0:
        flash(
            f"Cannot delete '{course.name}' because {used_count} payment(s) are recorded against it. "
            "Toggle it to Inactive instead so it stays in historical reports."
        )
        return redirect(url_for("admin.courses_manage"))

    name = course.name
    db.session.delete(course)
    db.session.commit()
    log_activity("course_delete", target_type="course", target_id=course_id, details=f"Deleted course '{name}'")
    db.session.commit()
    flash(f"Course '{name}' deleted.")
    return redirect(url_for("admin.courses_manage"))

