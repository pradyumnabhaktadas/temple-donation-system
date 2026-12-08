"""Shared rent-status computation for the BACE Rent Contribution Tracker
admin pages.

BaceStudent (roster) and BaceRentPayment (every payment logged) are the
only two tables anyone types into -- see their docstrings in models.py.
Everything else (the Tracker grid, the Dashboard's totals, the Pending
List) is *computed* from those two, the same way the spreadsheet this
replaces computed its Tracker/Dashboard/Pending List tabs from its
Students/Payments Log tabs with SUMIFS formulas. This module is that
computation, done once in Python instead of once per cell in Excel, and
kept as pure functions (no Flask, no querying) so it's trivial to test
without a database or a request context.

One student's status for one month: sum every payment recorded for that
student in that month, compare against their monthly_amount. >= is Paid,
some but not enough is Partial, none is Pending -- unless the month is
before they joined (N/A) or hasn't arrived yet (Upcoming), which take
priority over all of that.
"""
import datetime
from decimal import Decimal

STATUS_NA = "N/A"
STATUS_UPCOMING = "Upcoming"
STATUS_PAID = "Paid"
STATUS_PARTIAL = "Partial"
STATUS_PENDING = "Pending"
STATUS_WAIVED = "Waived"

# What counts as "still owed" for the Dashboard / Pending List -- N/A and
# Upcoming are never owed (too early either way), Paid is settled.
OUTSTANDING_STATUSES = (STATUS_PARTIAL, STATUS_PENDING)


def month_start(d):
    """The 1st of the month containing date/datetime `d`. Every "month"
    value in this feature -- joined_month, for_month, "this month" -- is
    normalized to this, so every comparison is date == date, never a
    fuzzy year/month pair that has to be unpacked separately."""
    return datetime.date(d.year, d.month, 1)


def add_months(d, n):
    """month_start(d) shifted by n calendar months. n may be negative."""
    month_index = d.month - 1 + n
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    return datetime.date(year, month, 1)


def months_between(start, end):
    """Every month_start from `start` to `end`, inclusive, ascending.
    Empty if start is after end."""
    months = []
    cur = month_start(start)
    stop = month_start(end)
    while cur <= stop:
        months.append(cur)
        cur = add_months(cur, 1)
    return months


def payments_by_student_month(payments):
    """{student_id: {month_start_date: Decimal total paid}} from a flat
    list of BaceRentPayment rows (or anything with .student_id, .for_month,
    .amount_paid) -- one pass, reused by every student/month lookup below
    instead of summing per-cell like the spreadsheet's SUMIFS does."""
    totals = {}
    for p in payments:
        by_month = totals.setdefault(p.student_id, {})
        month = month_start(p.for_month)
        by_month[month] = by_month.get(month, Decimal("0")) + Decimal(p.amount_paid or 0)
    return totals


def payment_rows_by_student_month(payments):
    """{student_id: {month: [payment rows]}} for tracker hover details.

    Rows are kept chronologically so a payment split into two or more
    installments is explained in the same order it was received.  This is
    intentionally separate from payments_by_student_month(): the latter is
    the accounting total, while this one preserves the human-readable
    audit detail displayed only to staff/admin users on the tracker.
    """
    rows = {}
    for payment in payments:
        by_month = rows.setdefault(payment.student_id, {})
        month = month_start(payment.for_month)
        by_month.setdefault(month, []).append(payment)
    for by_month in rows.values():
        for month_rows in by_month.values():
            month_rows.sort(key=lambda payment: (payment.date_paid, getattr(payment, "id", 0) or 0))
    return rows


def charges_by_student_month(charges):
    """{student_id: {month: expected amount}} from monthly ledger entries."""
    totals = {}
    for charge in charges or []:
        totals.setdefault(charge.student_id, {})[month_start(charge.for_month)] = Decimal(charge.amount_due)
    return totals


def adjustments_by_student_month(adjustments):
    """{student_id: {month: adjustment row}} for monthly waivers/remarks.

    There is one adjustment row per student/month, enforced by the database
    constraint.  Keeping the row (rather than only a numeric total) lets the
    tracker expose the authorised waiver and its explanation in the hover
    detail without ever treating waived rent as received money.
    """
    rows = {}
    for adjustment in adjustments or []:
        rows.setdefault(adjustment.student_id, {})[month_start(adjustment.for_month)] = adjustment
    return rows


def status_for(monthly_amount, joined_month, month, paid, waived=0, today=None, last_active_month=None):
    """Paid/Partial/Pending/Upcoming/N/A for one student-month. `paid` is
    the Decimal total already paid for that exact month (from
    payments_by_student_month) -- 0 if nothing was found."""
    today = today or datetime.date.today()
    month = month_start(month)
    if month < month_start(joined_month):
        return STATUS_NA
    if last_active_month is not None and month > month_start(last_active_month):
        return STATUS_NA
    if month > month_start(today):
        return STATUS_UPCOMING
    paid = Decimal(paid or 0)
    waived = Decimal(waived or 0)
    if paid >= Decimal(monthly_amount):
        return STATUS_PAID
    if paid + waived >= Decimal(monthly_amount) and waived > 0:
        return STATUS_WAIVED
    if paid > 0:
        return STATUS_PARTIAL
    return STATUS_PENDING


def build_rent_summary(students, payments, months, today=None, charges=None, adjustments=None):
    """The whole tracker, computed once: a list of dicts, one per student
    in `students` order --

      student, statuses ({month: status} for every month in `months`),
      total_paid, balance_due (sum of what's still short for every due
      month from joined_month through this month -- not just the months
      in `months`, so a narrow grid view still reports the true balance),
      months_behind (count of Partial/Pending months up to and including
      this month), this_month_status, this_month_due (0 once Paid).

    `payments` is the flat list for every student shown -- callers query
    once (BaceRentPayment.query.filter(student_id.in_(...))) and pass the
    rows in, keeping this a pure function with no database access of its
    own, the same reasoning unreconciled_razorpay_payments' callers
    follow for Razorpay.

    Also returns paid_amounts ({month: Decimal actually paid that month}),
    waived_amounts ({month: Decimal formally excused that month}),
    alongside statuses -- the Tracker grid shows this instead of the bare
    "Paid" label for Paid/Partial cells, so a glance at the row shows how
    much came in each month, not just whether it cleared."""
    today = today or datetime.date.today()
    this_month = month_start(today)
    by_student = payments_by_student_month(payments)
    payment_rows = payment_rows_by_student_month(payments)
    expected_by_student = charges_by_student_month(charges)
    adjustments_by_student = adjustments_by_student_month(adjustments)

    summary = []
    for student in students:
        paid_by_month = by_student.get(student.id, {})
        charge_by_month = expected_by_student.get(student.id, {})
        adjustment_by_month = adjustments_by_student.get(student.id, {})
        joined = month_start(student.joined_month)
        monthly_amount = Decimal(student.monthly_amount)

        # Inactive students should not keep accruing phantom arrears in
        # months after they left.  Without a separate left_month column, the
        # latest month with any recorded charge, payment, or adjustment
        # bounds their active stay; an inactive student with zero ledger
        # activity at all owes nothing.
        is_active = getattr(student, "status", "Active") == "Active"
        if is_active:
            end_month = this_month
            has_active_window = joined <= this_month
        else:
            activity_months = (
                set(charge_by_month.keys())
                | set(paid_by_month.keys())
                | set(adjustment_by_month.keys())
            )
            eligible_activity = [m for m in activity_months if joined <= m <= this_month]
            if eligible_activity:
                end_month = max(eligible_activity)
                has_active_window = True
            else:
                end_month = None
                has_active_window = False

        statuses = {}
        paid_amounts = {}
        waived_amounts = {}
        expected_amounts = {}
        for month in months:
            m_start = month_start(month)
            month_paid = paid_by_month.get(m_start, Decimal("0"))
            adjustment = adjustment_by_month.get(m_start)
            waived_amount = Decimal(adjustment.amount_waived or 0) if adjustment else Decimal("0")
            expected_amount = charge_by_month.get(m_start, monthly_amount)
            if not has_active_window:
                statuses[month] = STATUS_NA
            else:
                statuses[month] = status_for(
                    expected_amount, joined, month, month_paid, waived_amount, today,
                    last_active_month=None if is_active else end_month,
                )
            paid_amounts[month] = month_paid
            waived_amounts[month] = waived_amount
            expected_amounts[month] = expected_amount

        # Balance due / months behind: every due month from joined through
        # end_month (this_month for active students, last recorded activity
        # month for inactive students), regardless of whether it's in the
        # visible `months` window -- a Tracker filtered to "just this
        # quarter" must not under-report what a student actually owes.
        total_paid = sum(paid_by_month.values(), Decimal("0"))
        total_waived = sum(
            (Decimal(adjustment.amount_waived or 0) for adjustment in adjustment_by_month.values()),
            Decimal("0"),
        )
        balance_due = Decimal("0")
        months_behind = 0
        this_month_status = STATUS_NA
        this_month_due = Decimal("0")
        if has_active_window and joined <= end_month:
            for month in months_between(joined, end_month):
                paid = paid_by_month.get(month, Decimal("0"))
                adjustment = adjustment_by_month.get(month)
                waived = Decimal(adjustment.amount_waived or 0) if adjustment else Decimal("0")
                expected_amount = charge_by_month.get(month, monthly_amount)
                short = expected_amount - paid - waived
                if short > 0:
                    balance_due += short
                    months_behind += 1
                if month == this_month:
                    this_month_status = status_for(
                        expected_amount, joined, month, paid, waived, today,
                        last_active_month=None if is_active else end_month,
                    )
                    this_month_due = short if short > 0 else Decimal("0")

        summary.append({
            "student": student,
            "statuses": statuses,
            "paid_amounts": paid_amounts,
            "waived_amounts": waived_amounts,
            "payment_rows": payment_rows.get(student.id, {}),
            "adjustments": adjustment_by_month,
            "expected_amounts": expected_amounts,
            "total_paid": total_paid,
            "total_waived": total_waived,
            "balance_due": balance_due,
            "months_behind": months_behind,
            "this_month_status": this_month_status,
            "this_month_due": this_month_due,
            "this_month_expected": charge_by_month.get(this_month, monthly_amount),
        })
    return summary
