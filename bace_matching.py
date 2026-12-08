"""Matching BACE Contribution donations to the BACE Rent Tracker roster,
and turning a matched donation into a rent payment without anyone having
to retype it. Shared logic behind:

  - a brand new BACE Contribution donation auto-recording its own rent
    payment the instant it succeeds, if its donor is already on the
    roster (called from public.py's _finalize_success() for online
    payments, and admin.py's _create_offline_donation() for offline/
    manual entries)
  - a student's past, already-matching donations getting caught up the
    moment they're added to the roster (admin.py's bace_students())
  - the "Record all matched" bulk action and the one-click per-row button
    on Admin -> BACE Contribution Logs (admin.py)

Kept in its own module rather than living in admin.py so public.py can
import it without a circular import (admin.py already imports from
public.py). Every entry point funnels through record_matched_donation(),
which is also the one place the "never guess" rule is enforced: a donor
whose phone or email matches more than one student is left unmatched
rather than picking one, everywhere this is called from -- a wrong guess
here would misattribute someone else's rent.
"""
from collections import defaultdict
from decimal import Decimal

from flask import current_app
from flask_login import current_user
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import (
    BaceStudent, BaceRentCharge, BaceRentPayment, BaceRentAdjustment,
    BaceRentMonthClose, AdminActivityLog,
)
from utils import to_ist
import bace_tracker


def reclamp_waiver_for_month(student, for_month):
    """Trim any existing waiver so paid + waived never exceeds expected rent.

    When a student pays an installment *after* an admin approved a partial
    waiver, leaving the old waiver amount untouched would let ``paid + waived``
    exceed the monthly rent and inflate waived totals.  Keep remarks intact if
    present; delete the adjustment row only if both waiver and remarks become
    empty.
    """
    month = bace_tracker.month_start(for_month)
    adjustment = BaceRentAdjustment.query.filter_by(
        student_id=student.id, for_month=month,
    ).first()
    if not adjustment or Decimal(adjustment.amount_waived or 0) <= 0:
        return None
    charge = BaceRentCharge.query.filter_by(
        student_id=student.id, for_month=month,
    ).first()
    expected = Decimal(charge.amount_due if charge else student.monthly_amount)
    paid = Decimal(
        db.session.query(func.coalesce(func.sum(BaceRentPayment.amount_paid), 0))
        .filter_by(student_id=student.id, for_month=month)
        .scalar()
        or 0
    )
    max_waivable = max(expected - paid, Decimal("0"))
    if Decimal(adjustment.amount_waived) > max_waivable:
        adjustment.amount_waived = max_waivable
        if max_waivable == 0 and not adjustment.remarks:
            db.session.delete(adjustment)
            return Decimal("0")
        return max_waivable
    return None


def _pick_unique_student(candidates):
    """Return the single unambiguous student from ``candidates``, or None.

    Prefer Active residents when an older Inactive duplicate shares the same
    phone or email, so deactivating a former resident does not break matching
    for a current resident.  Never guess between two Active residents (or two
    Inactive residents when none are Active).
    """
    if not candidates:
        return None
    active = [s for s in candidates if s.is_active]
    if len(active) == 1:
        return active[0]
    if len(active) > 1:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return None


def match_students(donations):
    """Best-effort match of each donation to a BaceStudent via explicit
    personal payment link (``donation.bace_student_id``) first, then by
    donor phone or case-insensitive email. Returns {donation.id: BaceStudent}."""
    explicit_ids = {d.bace_student_id for d in donations if getattr(d, "bace_student_id", None)}
    phones = {d.donor.phone for d in donations if d.donor and d.donor.phone}
    emails = {d.donor.email.strip().lower() for d in donations if d.donor and d.donor.email}
    if not explicit_ids and not phones and not emails:
        return {}

    conditions = []
    if explicit_ids:
        conditions.append(BaceStudent.id.in_(explicit_ids))
    if phones:
        conditions.append(BaceStudent.phone.in_(phones))
    if emails:
        conditions.append(func.lower(BaceStudent.email).in_(emails))
    candidates = BaceStudent.query.filter(or_(*conditions)).all()

    by_id = {}
    by_phone = defaultdict(list)
    by_email = defaultdict(list)
    for s in candidates:
        by_id[s.id] = s
        if s.phone:
            by_phone[s.phone].append(s)
        if s.email:
            by_email[s.email.strip().lower()].append(s)

    matched = {}
    for d in donations:
        explicit_id = getattr(d, "bace_student_id", None)
        if explicit_id and explicit_id in by_id:
            matched[d.id] = by_id[explicit_id]
            continue
        if not d.donor:
            continue
        found = None
        if d.donor.phone:
            found = _pick_unique_student(by_phone.get(d.donor.phone, []))
        if found is None and d.donor.email:
            found = _pick_unique_student(by_email.get(d.donor.email.strip().lower(), []))
        if found:
            matched[d.id] = found
    return matched


def record_matched_donation(donation, student=None):
    """Turns a matched, successful BACE Contribution donation into a
    BaceRentPayment. Adds it to the session (flushed, not committed --
    the caller owns the transaction and must commit) and returns it, or
    returns None and changes nothing if the donation isn't eligible, is
    already recorded, or doesn't match exactly one student.

    The month comes from the donation's own date (IST for online
    payments), not "today" -- a contribution made in August marks August
    paid even if this runs later. recorded_by is the literal string
    "auto-match" (never an admin username) so the Payments Log always
    shows, at a glance, which rows nobody typed in by hand.

    The filter_by(source_donation_id=...).first() check below is only the
    fast path, not the real guarantee -- it's a plain SELECT with no lock,
    so two near-simultaneous callers for the same donation (the online
    finalize path racing an admin's "Record matched" click, or a genuine
    double-finalization -- see the 2026-09-15 incident noted on
    BaceRentPayment's docstring in models.py) can both see "not recorded
    yet" before either has inserted. The real guarantee is the database's
    own partial unique index on source_donation_id: db.session.flush()
    below will raise IntegrityError if another transaction won the race
    and already committed a row for this donation, and that's treated the
    same as the fast-path check finding one -- a no-op, not an error.
    """
    if donation.status != "success" or not donation.bace_property_id:
        return None
    if BaceRentPayment.query.filter_by(source_donation_id=donation.id).first():
        return None
    if student is None and donation.bace_student_id:
        student = BaceStudent.query.get(donation.bace_student_id)
    if student is None:
        student = match_students([donation]).get(donation.id)
    if not student:
        return None

    donation_date = to_ist(donation.donation_date) if donation.payment_mode == "online" else donation.donation_date
    for_month = bace_tracker.month_start(donation_date.date())
    # A verified month is a closed accounting period.  Leave a late-matched
    # contribution in the reconciliation list until an admin deliberately
    # reopens that month, rather than silently changing a final statement.
    if BaceRentMonthClose.query.filter_by(for_month=for_month).first():
        return None

    payment = BaceRentPayment(
        student_id=student.id,
        bace_property_id=donation.bace_property_id or student.bace_property_id,
        for_month=for_month,
        amount_paid=donation.amount,
        date_paid=donation_date.date(),
        mode="Online (givetokrishna.com)" if donation.payment_mode == "online" else None,
        recorded_by="auto-match",
        reference=f"BACE Contribution {donation.receipt_number or ('#' + str(donation.id))}",
        source_donation_id=donation.id,
    )
    # SAVEPOINT (begin_nested), not a plain flush: if the database's own
    # unique index below catches a race the fast-path check above missed,
    # only this one insert needs to unwind -- record_all_matched() calls
    # this in a loop sharing one transaction across many donations, and a
    # plain flush()'s IntegrityError would poison that whole transaction
    # (Postgres refuses any further statement on it until a rollback),
    # silently losing every other donation in the same batch too.
    try:
        with db.session.begin_nested():
            db.session.add(payment)
            db.session.flush()
    except IntegrityError:
        current_app.logger.info(
            "record_matched_donation: donation %s was already recorded by a concurrent "
            "call (unique index on source_donation_id) -- treating as a no-op",
            donation.id,
        )
        return None

    reclamp_waiver_for_month(student, for_month)

    # Same activity-log convention as admin.py's log_activity() (falls
    # back to "system" when there's no logged-in admin -- true for the
    # online-payment-success path, which runs from a donor-facing request
    # with nobody authenticated) -- duplicated rather than imported from
    # admin.py to avoid the circular import this module exists to avoid.
    try:
        db.session.add(AdminActivityLog(
            admin_username=current_user.username if current_user.is_authenticated else "system",
            action="bace_payment_add", target_type="bace_rent_payment", target_id=payment.id,
            details=(
                f"Rs. {donation.amount:,.2f} from '{student.full_name}' for "
                f"{for_month.strftime('%b %Y')} (auto-recorded from BACE Contribution "
                f"donation {donation.receipt_number or donation.id})"
            ),
        ))
    except Exception:
        current_app.logger.exception(
            "Failed to write activity log for auto-recorded BACE rent payment, donation %s", donation.id
        )

    return payment


def record_all_matched(donations):
    """Bulk version of record_matched_donation() -- matches every
    donation in `donations` at once (one query instead of N) and records
    whichever ones resolve to exactly one student and aren't already
    recorded. Returns the list of BaceRentPayment rows created (flushed,
    not committed -- caller commits). Used by the "Record all matched"
    bulk action and by bace_students() catching up a newly-added
    student's past donations."""
    matched = match_students(donations)
    created = []
    for d in donations:
        payment = record_matched_donation(d, student=matched.get(d.id))
        if payment:
            created.append(payment)
    return created
