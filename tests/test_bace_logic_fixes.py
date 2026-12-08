"""Regression tests for BACE Rent Tracker accounting, matching, and lifecycle fixes."""
import datetime
from decimal import Decimal
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from conftest import login
import bace_tracker
import bace_matching


@pytest.fixture(autouse=True)
def _logged_in(client):
    login(client)


def _property(app, name="Nandgaon BACE"):
    from extensions import db
    from models import BaceProperty
    prop = BaceProperty(name=name)
    db.session.add(prop)
    db.session.commit()
    return prop.id


def _add_student(client, property_id, full_name="Amit Kumar", phone="9319880507",
                 monthly_amount="3000", joined_month=None, **extra):
    from utils import now_ist
    if joined_month is None:
        joined_month = now_ist().strftime("%Y-%m")
    data = {
        "full_name": full_name, "phone": phone, "bace_property_id": str(property_id),
        "monthly_amount": monthly_amount, "joined_month": joined_month,
        "room_notes": "", "notes": "",
    }
    data.update(extra)
    return client.post("/admin/bace-students", data=data, follow_redirects=True)


def _insert_bace_donation(prop_id, full_name="Donor", phone="9319880507", email=None,
                          amount=3000, status="success", payment_mode="cash",
                          donation_date=None, bace_student_id=None):
    from extensions import db
    from models import Donor, Campaign, Donation
    donor = Donor(full_name=full_name, phone=phone, email=email.lower() if email else None)
    db.session.add(donor)
    db.session.flush()
    campaign = Campaign.query.filter_by(name="BACE Contribution").first()
    donation = Donation(
        donor_id=donor.id, campaign_id=campaign.id, amount=amount,
        payment_mode=payment_mode, status=status, bace_property_id=prop_id,
        bace_student_id=bace_student_id,
        receipt_number=f"TEST/{donor.id:06d}",
        donation_date=donation_date or datetime.datetime.utcnow(),
    )
    db.session.add(donation)
    db.session.commit()
    return donation


def test_dashboard_balance_due_includes_past_month_payments(client, app):
    """A student paid up across 3 months must show Rs. 0.00 Balance Due on Dashboard."""
    from utils import now_ist
    from models import BaceStudent

    prop_id = _property(app)
    this_month = bace_tracker.month_start(now_ist().date())
    m1 = bace_tracker.add_months(this_month, -2)
    m2 = bace_tracker.add_months(this_month, -1)
    m3 = this_month

    _add_student(client, prop_id, full_name="Always On Time", monthly_amount="5000", joined_month=m1.strftime("%Y-%m"))
    student = BaceStudent.query.filter_by(full_name="Always On Time").one()
    for m in (m1, m2, m3):
        client.post("/admin/bace-payments", data={
            "student_id": str(student.id), "for_month": m.strftime("%Y-%m"), "amount_paid": "5000",
        }, follow_redirects=True)

    body = client.get("/admin/bace-dashboard").get_data(as_text=True)
    # Must show 0.00 balance due, NOT 10000.00 (which happened when only this_month was queried).
    assert "Always On Time" in body
    assert "10000.00" not in body
    row_slice = body[body.index("Always On Time"):body.index("Always On Time") + 400]
    assert "<td>0.00</td>" in row_slice


def test_dashboard_overpayment_does_not_mask_other_students_pending(client, app):
    from utils import now_ist
    from models import BaceStudent

    prop_id = _property(app, name="Clamp BACE")
    month = now_ist().strftime("%Y-%m")
    _add_student(client, prop_id, full_name="Over Payer", phone="9111111101", monthly_amount="5000", joined_month=month)
    _add_student(client, prop_id, full_name="Unpaid Peer", phone="9111111102", monthly_amount="5000", joined_month=month)

    over_payer = BaceStudent.query.filter_by(full_name="Over Payer").one()
    client.post("/admin/bace-payments", data={
        "student_id": str(over_payer.id), "for_month": month, "amount_paid": "7000",
    }, follow_redirects=True)

    body = client.get("/admin/bace-dashboard").get_data(as_text=True)
    # Property row should show Expected 10000, Collected 7000, Waived 0, Pending 5000 (not 3000!), 50%.
    prop_idx = body.index("<td>Clamp BACE</td>")
    prop_row = body[prop_idx:prop_idx + 400]
    assert "<td>10000</td>" in prop_row
    assert "<td>7000</td>" in prop_row
    assert "<td>5000</td>" in prop_row
    assert "<strong>50%</strong>" in prop_row


def test_monthly_statement_works_for_historical_month_without_charges_and_clamps_overpayment(client, app):
    from utils import now_ist
    from models import BaceStudent

    prop_id = _property(app, name="Historical BACE")
    past_month = bace_tracker.add_months(bace_tracker.month_start(now_ist().date()), -3)
    past_str = past_month.strftime("%Y-%m")

    _add_student(client, prop_id, full_name="Hist Over", phone="9111111101", monthly_amount="3000", joined_month=past_str)
    _add_student(client, prop_id, full_name="Hist Unpaid", phone="9111111102", monthly_amount="3000", joined_month=past_str)
    s_over = BaceStudent.query.filter_by(full_name="Hist Over").one()
    client.post("/admin/bace-payments", data={
        "student_id": str(s_over.id), "for_month": past_str, "amount_paid": "4000",
    }, follow_redirects=True)

    resp = client.get(f"/admin/bace-statement/export?month={past_str}")
    body = resp.get_data(as_text=True)
    # 2 students, expected 6000, received 4000, waived 0, clamped pending 3000 (not 2000!)
    assert "Historical BACE,2,6000.0,4000.0,0.0,3000.0" in body


def test_late_payment_reclamps_existing_waiver(client, app):
    from utils import now_ist
    from models import BaceStudent, BaceRentAdjustment

    prop_id = _property(app)
    month = now_ist().strftime("%Y-%m")
    _add_student(client, prop_id, full_name="Waiver Trim", monthly_amount="5000", joined_month=month)
    student = BaceStudent.query.filter_by(full_name="Waiver Trim").one()

    client.post("/admin/bace-payments", data={
        "student_id": str(student.id), "for_month": month, "amount_paid": "3000", "reference": "P1",
    }, follow_redirects=True)
    client.post(
        f"/admin/bace-tracker/{student.id}/{month}/adjust",
        data={"amount_waived": "2000", "remarks": "Initial concession"},
        follow_redirects=True,
    )
    assert float(BaceRentAdjustment.query.one().amount_waived) == 2000.0

    # Student pays Rs. 1500 more -> max waivable shrinks from 2000 to 500, remark stays intact.
    client.post("/admin/bace-payments", data={
        "student_id": str(student.id), "for_month": month, "amount_paid": "1500", "reference": "P2",
    }, follow_redirects=True)
    adj = BaceRentAdjustment.query.one()
    assert float(adj.amount_waived) == 500.0
    assert adj.remarks == "Initial concession"


def test_cancel_and_restore_bace_donation_syncs_rent_payment(client, app):
    from models import Campaign, BaceStudent, BaceRentPayment, Donation

    prop_id = _property(app)
    _add_student(client, prop_id, full_name="Cancel Sync", phone="9319880507", monthly_amount="3000")
    campaign = Campaign.query.filter_by(name="BACE Contribution").one()

    with patch("public.send_receipt_email"), patch("public.send_receipt_whatsapp"):
        client.post("/admin/donations/manual", data={
            "campaign_id": str(campaign.id), "amount": "3000", "full_name": "Cancel Sync",
            "phone": "9319880507", "payment_mode": "cash", "bace_property_id": str(prop_id),
        }, follow_redirects=True)

    donation = Donation.query.order_by(Donation.id.desc()).first()
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 1

    with patch("admin._send_cancellation_notifications_background"):
        resp = client.post(
            f"/admin/donations/{donation.id}/cancel",
            data={"cancellation_reason": "Cheque bounced"},
            follow_redirects=True,
        )
    assert "Removed 1 linked BACE rent payment" in resp.get_data(as_text=True)
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 0

    # Restoring the donation re-records its rent payment automatically.
    client.post(f"/admin/donations/{donation.id}/restore", data={}, follow_redirects=True)
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 1


def test_cancel_bace_donation_blocked_when_rent_month_is_closed(client, app):
    from extensions import db
    from models import BaceRentPayment, BaceRentMonthClose, Donation

    prop_id = _property(app)
    _add_student(client, prop_id, full_name="Closed Cancel", phone="9319880507", monthly_amount="3000")
    past = datetime.datetime(2026, 7, 10, 12, 0)
    donation = _insert_bace_donation(prop_id, full_name="Closed Cancel", phone="9319880507", donation_date=past)
    bace_matching.record_matched_donation(donation)
    db.session.add(BaceRentMonthClose(for_month=datetime.date(2026, 7, 1), closed_by="testadmin"))
    db.session.commit()

    resp = client.post(
        f"/admin/donations/{donation.id}/cancel",
        data={"cancellation_reason": "Mistake"},
        follow_redirects=True,
    )
    assert "closed month" in resp.get_data(as_text=True)
    assert Donation.query.get(donation.id).status == "success"
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 1


def test_reassign_campaign_out_of_and_into_bace_syncs_rent_payment(client, app):
    from models import Campaign, Donation, BaceRentPayment

    prop_id = _property(app)
    _add_student(client, prop_id, full_name="Reassign Sync", phone="9319880507", monthly_amount="3000")
    bace_camp = Campaign.query.filter_by(name="BACE Contribution").one()
    other_camp = Campaign.query.filter_by(name="Temple Construction").one()

    with patch("public.send_receipt_email"), patch("public.send_receipt_whatsapp"):
        client.post("/admin/donations/manual", data={
            "campaign_id": str(bace_camp.id), "amount": "3000", "full_name": "Reassign Sync",
            "phone": "9319880507", "payment_mode": "cash", "bace_property_id": str(prop_id),
        }, follow_redirects=True)
    donation = Donation.query.order_by(Donation.id.desc()).first()
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 1

    # Move out of BACE Contribution -> linked rent payment removed.
    client.post(f"/admin/donations/{donation.id}/reassign-campaign", data={
        "campaign_id": str(other_camp.id),
    }, follow_redirects=True)
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 0

    # Move back into BACE Contribution -> auto-recorded again.
    client.post(f"/admin/donations/{donation.id}/reassign-campaign", data={
        "campaign_id": str(bace_camp.id), "bace_property_id": str(prop_id),
    }, follow_redirects=True)
    assert BaceRentPayment.query.filter_by(source_donation_id=donation.id).count() == 1


def test_inactive_student_stops_accruing_arrears_after_last_activity(client, app):
    from utils import now_ist
    from models import BaceStudent

    prop_id = _property(app)
    this_month = bace_tracker.month_start(now_ist().date())
    joined = bace_tracker.add_months(this_month, -4)
    paid_month = joined
    _add_student(client, prop_id, full_name="Former Resident", monthly_amount="4000", joined_month=joined.strftime("%Y-%m"))
    student = BaceStudent.query.filter_by(full_name="Former Resident").one()
    client.post("/admin/bace-payments", data={
        "student_id": str(student.id), "for_month": paid_month.strftime("%Y-%m"), "amount_paid": "4000",
    }, follow_redirects=True)
    client.post(f"/admin/bace-students/{student.id}/toggle", data={}, follow_redirects=True)

    resp = client.get(f"/admin/bace-students/{student.id}/ledger")
    body = resp.get_data(as_text=True)
    assert "Rs. 0" in body
    assert "Rs. 16000" not in body


def test_delete_student_blocked_when_adjustment_or_linked_donation_exists(client, app):
    from utils import now_ist
    from models import BaceStudent, BaceRentAdjustment

    prop_id = _property(app)
    month = now_ist().strftime("%Y-%m")
    _add_student(client, prop_id, full_name="Has Adjustment", phone="9111111101", joined_month=month)
    s1 = BaceStudent.query.filter_by(full_name="Has Adjustment").one()
    client.post(
        f"/admin/bace-tracker/{s1.id}/{month}/adjust",
        data={"amount_waived": "0", "remarks": "Special note"},
        follow_redirects=True,
    )
    assert BaceRentAdjustment.query.filter_by(student_id=s1.id).count() == 1

    resp = client.post(f"/admin/bace-students/{s1.id}/delete", data={}, follow_redirects=True)
    assert resp.status_code == 200
    assert BaceStudent.query.get(s1.id) is not None

    _add_student(client, prop_id, full_name="Has Linked Donation", phone="9111111102", joined_month=month)
    s2 = BaceStudent.query.filter_by(full_name="Has Linked Donation").one()
    _insert_bace_donation(prop_id, full_name="Parent", phone="9000000009", bace_student_id=s2.id)
    resp2 = client.post(f"/admin/bace-students/{s2.id}/delete", data={}, follow_redirects=True)
    assert resp2.status_code == 200
    assert BaceStudent.query.get(s2.id) is not None


def test_case_insensitive_email_active_priority_and_personal_link_matching(client, app):
    from models import BaceStudent

    prop_id = _property(app)
    # Uppercase email entered in roster must be stored lowercase & match lowercase donor email.
    _add_student(client, prop_id, full_name="Mixed Case", phone="9111111101", email="Rama.Das@Example.COM")
    s_email = BaceStudent.query.filter_by(full_name="Mixed Case").one()
    assert s_email.email == "rama.das@example.com"
    d_email = _insert_bace_donation(prop_id, full_name="Other Name", phone="9888888881", email="rama.das@example.com")
    assert bace_matching.match_students([d_email]).get(d_email.id).id == s_email.id

    # Inactive duplicate sharing a phone must not block Active resident from matching.
    _add_student(client, prop_id, full_name="Old Resident", phone="9222222222")
    s_old = BaceStudent.query.filter_by(full_name="Old Resident").one()
    client.post(f"/admin/bace-students/{s_old.id}/toggle", data={}, follow_redirects=True)
    _add_student(client, prop_id, full_name="New Resident", phone="9222222222")
    s_new = BaceStudent.query.filter_by(full_name="New Resident").one()
    d_phone = _insert_bace_donation(prop_id, full_name="Shared Phone", phone="9222222222")
    assert bace_matching.match_students([d_phone]).get(d_phone.id).id == s_new.id

    # Explicit personal payment link (bace_student_id) wins even when parent phone/email differ.
    d_link = _insert_bace_donation(
        prop_id, full_name="Parent Payer", phone="9999999999", email="parent@example.com",
        bace_student_id=s_new.id,
    )
    assert bace_matching.match_students([d_link]).get(d_link.id).id == s_new.id


def test_payment_edit_enforces_source_donation_ceiling_and_partial_shows_on_dashboard(client, app):
    from models import BaceStudent, BaceRentPayment

    prop_id = _property(app)
    _add_student(client, prop_id, full_name="Alloc Student", phone="9111111101")
    student = BaceStudent.query.filter_by(full_name="Alloc Student").one()
    donation = _insert_bace_donation(prop_id, full_name="Unmatched Parent", phone="9000000001", amount=10000)

    # Allocate only 6000 of 10000 -> Dashboard must still report 1 partial/unmatched contribution!
    client.post(
        f"/admin/bace-contributions/{donation.id}/allocate-rent",
        data={"student_id": [str(student.id)], "for_month": ["2026-09"], "amount_paid": ["6000"]},
        follow_redirects=True,
    )
    dash = client.get("/admin/bace-dashboard").get_data(as_text=True)
    assert "Includes 1 partially allocated" in dash

    # Trying to edit the 6000 row to 12000 (above the 10000 source donation) must be rejected.
    payment = BaceRentPayment.query.filter_by(source_donation_id=donation.id).one()
    resp = client.post(
        f"/admin/bace-payments/{payment.id}/edit",
        data={
            "student_id": str(student.id), "for_month": "2026-09", "amount_paid": "12000",
            "date_paid": payment.date_paid.isoformat(), "mode": "Cash", "reference": payment.reference or "",
        },
        follow_redirects=True,
    )
    assert "Cannot exceed the linked contribution amount" in resp.get_data(as_text=True)
    assert float(BaceRentPayment.query.get(payment.id).amount_paid) == 6000.0


def test_record_rent_payment_reports_closed_month_clearly_and_export_keeps_historical_property(client, app):
    from extensions import db
    from models import BaceStudent, BaceRentMonthClose

    prop_a = _property(app, name="Original BACE")
    prop_b = _property(app, name="Moved BACE")
    _add_student(client, prop_a, full_name="Mover Student", phone="9319880507")
    student = BaceStudent.query.filter_by(full_name="Mover Student").one()

    # Record a payment while at prop_a, then move student to prop_b -> CSV export keeps Original BACE.
    client.post("/admin/bace-payments", data={
        "student_id": str(student.id), "for_month": "2026-09", "amount_paid": "3000",
    }, follow_redirects=True)
    client.post(f"/admin/bace-students/{student.id}/edit", data={
        "full_name": "Mover Student", "phone": "9319880507", "bace_property_id": str(prop_b),
        "monthly_amount": "3000", "joined_month": "2026-09", "room_notes": "", "notes": "",
    }, follow_redirects=True)
    csv_body = client.get("/admin/bace-payments/export").get_data(as_text=True)
    assert "Original BACE" in csv_body

    # Closed month click gives clear closed-month message, not "couldn't find student".
    closed_dt = datetime.datetime(2026, 6, 15, 10, 0)
    db.session.add(BaceRentMonthClose(for_month=datetime.date(2026, 6, 1), closed_by="testadmin"))
    db.session.commit()
    donation = _insert_bace_donation(prop_b, full_name="Mover Student", phone="9319880507", donation_date=closed_dt)
    resp = client.post(f"/admin/bace-contributions/{donation.id}/record-rent-payment", data={}, follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "June 2026 has been closed" in body
    assert "Couldn&#39;t find exactly one BACE student" not in body


def test_pushing_joined_month_forward_removes_premature_charge_and_pending_uses_personal_link(client, app):
    from utils import now_ist
    from models import BaceStudent, BaceRentCharge

    prop_id = _property(app)
    this_month = bace_tracker.month_start(now_ist().date())
    next_month = bace_tracker.add_months(this_month, 1)

    _add_student(client, prop_id, full_name="Future Joiner", phone="9319880507", joined_month=this_month.strftime("%Y-%m"))
    student = BaceStudent.query.filter_by(full_name="Future Joiner").one()
    client.get("/admin/bace-dashboard")
    assert BaceRentCharge.query.filter_by(student_id=student.id, for_month=this_month).count() == 1

    # Pending list reminder includes signed personal link AND givetokrishna.com/bace-rent.
    pending_html = client.get("/admin/bace-pending").get_data(as_text=True)
    assert f"givetokrishna.com/bace-rent?student={student.id}&amp;rent_for=" in pending_html

    # Push joined_month forward -> premature charge removed.
    client.post(f"/admin/bace-students/{student.id}/edit", data={
        "full_name": "Future Joiner", "phone": "9319880507", "bace_property_id": str(prop_id),
        "monthly_amount": "3000", "joined_month": next_month.strftime("%Y-%m"),
        "room_notes": "", "notes": "",
    }, follow_redirects=True)
    assert BaceRentCharge.query.filter_by(student_id=student.id, for_month=this_month).count() == 0


def test_bace_contributions_ist_date_filter_handles_early_morning_online_donations(client, app):
    prop_id = _property(app)
    # 2026-09-10 01:00 IST == 2026-09-09 19:30 UTC
    early_ist_utc = datetime.datetime(2026, 9, 9, 19, 30, 0)
    _insert_bace_donation(
        prop_id, full_name="Midnight IST Donor", phone="9111111199",
        payment_mode="online", donation_date=early_ist_utc,
    )

    on_sep_10 = client.get("/admin/bace-contributions?date_from=2026-09-10&date_to=2026-09-10").get_data(as_text=True)
    on_sep_09 = client.get("/admin/bace-contributions?date_from=2026-09-09&date_to=2026-09-09").get_data(as_text=True)
    assert "Midnight IST Donor" in on_sep_10
    assert "Midnight IST Donor" not in on_sep_09


def test_adjustment_and_allocation_activity_logs_record_target_id(client, app):
    from utils import now_ist
    from models import BaceStudent, AdminActivityLog

    prop_id = _property(app)
    month = now_ist().strftime("%Y-%m")
    _add_student(client, prop_id, full_name="Audit Target", phone="9111111101", joined_month=month)
    student = BaceStudent.query.filter_by(full_name="Audit Target").one()

    client.post(
        f"/admin/bace-tracker/{student.id}/{month}/adjust",
        data={"amount_waived": "500", "remarks": "Concession"},
        follow_redirects=True,
    )
    adj_log = AdminActivityLog.query.filter_by(action="bace_rent_adjustment_save").order_by(AdminActivityLog.id.desc()).first()
    assert adj_log is not None and adj_log.target_id is not None

    donation = _insert_bace_donation(prop_id, full_name="Alloc Audit", phone="9000000008", amount=2000)
    client.post(
        f"/admin/bace-contributions/{donation.id}/allocate-rent",
        data={"student_id": [str(student.id)], "for_month": [month], "amount_paid": ["2000"]},
        follow_redirects=True,
    )
    alloc_log = AdminActivityLog.query.filter_by(action="bace_contribution_allocate").order_by(AdminActivityLog.id.desc()).first()
    assert alloc_log is not None and alloc_log.target_id is not None
