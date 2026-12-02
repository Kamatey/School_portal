from datetime import date, timedelta
from decimal import Decimal

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.core import SchoolProfile
from app.services.payroll import compute_figures, compute_paye
from tests.helpers import make_student
from tests.test_fees import generate, pay, setup_fees


def ledger(client, headers, kind, category, amount, **extra):
    return client.post(
        "/finance/ledger",
        json={"kind": kind, "category": category, "amount": amount, **extra},
        headers=headers,
    )


def test_daily_report_combines_fees_and_ledger(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    pay(client, headers, student, 300, "cash")
    pay(client, headers, student, 100, "momo_mtn")
    ledger(client, headers, "income", "Canteen sales", 40)
    ledger(client, headers, "expenditure", "Utilities", 120)
    report = client.get("/finance/daily", headers=headers).json()
    assert report["fee_collections"]["total"] == 400.0
    assert report["fee_collections"]["by_method"] == {"cash": 300.0, "momo_mtn": 100.0}
    assert report["other_income"] == {"Canteen sales": 40.0}
    assert report["total_income"] == 440.0 and report["total_expenditure"] == 120.0
    assert report["net"] == 320.0


def test_petty_cash_cannot_go_negative_and_voids_work(client, accountant):
    headers = accountant["h"]
    assert (
        ledger(client, headers, "expenditure", "Stationery", 20, petty_cash=True).status_code == 409
    )
    topup = ledger(client, headers, "income", "Petty cash top-up", 100, petty_cash=True)
    assert topup.status_code == 201
    assert (
        ledger(client, headers, "expenditure", "Stationery", 70, petty_cash=True).status_code == 201
    )
    assert client.get("/finance/petty-cash", headers=headers).json()["balance"] == 30.0
    over = ledger(client, headers, "expenditure", "Snacks", 40, petty_cash=True)
    assert over.status_code == 409 and over.json()["error"]["code"] == "insufficient_petty_cash"
    block_void = client.post(
        f"/finance/ledger/{topup.json()['id']}/void",
        json={"reason": "Typing error"},
        headers=headers,
    )
    assert block_void.status_code == 409
    daily = client.get("/finance/daily", headers=headers).json()
    assert daily["petty_cash_spent"] == 70.0 and daily["other_income"] == {}


def test_petty_cash_spend_race_is_serialised(client, accountant):
    from concurrent.futures import ThreadPoolExecutor

    headers = accountant["h"]
    ledger(client, headers, "income", "Top-up", 100, petty_cash=True)

    def spend(_):
        return ledger(client, headers, "expenditure", "Tape", 30, petty_cash=True).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = sorted(pool.map(spend, range(6)))
    assert codes == [201, 201, 201, 409, 409, 409]
    assert client.get("/finance/petty-cash", headers=headers).json()["balance"] == 10.0


def test_ledger_validation_and_permissions(client, accountant, teacher):
    assert ledger(client, accountant["h"], "income", "Gift", 0).status_code == 422
    assert (
        ledger(
            client,
            accountant["h"],
            "income",
            "Gift",
            10,
            entry_date=str(date.today() + timedelta(days=3)),
        ).status_code
        == 422
    )
    assert ledger(client, accountant["h"], "other", "Gift", 10).status_code == 422
    assert ledger(client, teacher["h"], "income", "Gift", 10).status_code == 403
    assert client.get("/finance/daily", headers=teacher["h"]).status_code == 403


def test_profit_and_loss_per_term(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    first, _, _ = make_student(world["sections"]["Basic 1"])
    make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    pay(client, headers, first, 550)
    ledger(client, headers, "income", "Donations", 100)
    ledger(client, headers, "expenditure", "Repairs", 200)
    with SessionLocal() as db:
        from app.models.finance import LedgerEntry, Payment

        window = date(2026, 10, 15)
        for entry in db.query(LedgerEntry):
            entry.entry_date = window
        for payment in db.query(Payment):
            payment.paid_at = payment.paid_at.replace(year=2026, month=10, day=15)
        db.commit()
    report = client.get(
        "/finance/reports/profit-loss", params={"term_id": world["term_id"]}, headers=headers
    ).json()
    assert report["fee_income"] == 550.0 and report["total_income"] == 650.0
    assert report["total_expenditure"] == 200.0 and report["profit"] == 450.0
    assert report["billed_this_term"] == 1100.0 and report["collection_rate_percent"] == 50.0
    other = client.get(
        "/finance/reports/profit-loss", params={"term_id": world["term_ids"][1]}, headers=headers
    ).json()
    assert other["profit"] == 0
    debtors = client.get("/finance/reports/debtors", headers=headers).json()
    assert debtors["count"] == 1 and debtors["total_owed"] == 550.0
    income = client.get(
        "/finance/reports/income",
        params={"start": "2026-10-01", "end": "2026-10-31"},
        headers=headers,
    ).json()
    assert income["total_income"] == 650.0
    assert (
        client.get(
            "/finance/reports/income",
            params={"start": "2026-10-31", "end": "2026-10-01"},
            headers=headers,
        ).status_code
        == 422
    )


def test_paye_and_ssnit_figures_match_hand_calculation():
    assert compute_paye(Decimal("400")) == Decimal("0.00")
    assert compute_paye(Decimal("600")) == Decimal("5.50")
    assert compute_paye(Decimal("730")) == Decimal("18.50")
    assert compute_paye(Decimal("2090")) == Decimal("256.50")
    assert compute_paye(Decimal("0")) == Decimal("0.00")
    figures = compute_figures(Decimal("2000"), Decimal("200"), Decimal("50"))
    assert figures["gross"] == Decimal("2200.00")
    assert figures["ssnit_employee"] == Decimal("110.00")
    assert figures["ssnit_employer"] == Decimal("260.00")
    assert figures["paye"] == Decimal("256.50")
    assert figures["net"] == Decimal("1783.50")
    huge = compute_paye(Decimal("60000"))
    assert huge > compute_paye(Decimal("50000"))
    assert get_settings().ssnit_employee_rate == "0.055"


def test_payroll_lifecycle_pays_into_ledger(client, accountant, director, teacher, world):
    headers = accountant["h"]
    created = client.post("/payroll/runs", json={"year": 2026, "month": 10}, headers=headers)
    assert created.status_code == 201
    run = created.json()
    assert run["staff_count"] == 2 and run["status"] == "draft"
    slip = run["payslips"][0]
    assert slip["gross"] == 2200.0 and slip["net"] == 1833.5
    assert (
        client.post("/payroll/runs", json={"year": 2026, "month": 10}, headers=headers).status_code
        == 409
    )
    changed = client.patch(
        f"/payroll/payslips/{slip['id']}", json={"other_deductions": 33.5}, headers=headers
    )
    assert changed.json()["payslip"]["net"] == 1800.0
    assert changed.json()["run"]["total_net"] == 1833.5 + 1800.0
    early_pay = client.post(f"/payroll/runs/{run['id']}/pay", headers=headers)
    assert early_pay.status_code == 409
    assert (
        client.post(f"/payroll/runs/{run['id']}/approve", headers=headers).json()["status"]
        == "approved"
    )
    locked = client.patch(
        f"/payroll/payslips/{slip['id']}", json={"allowances": 1}, headers=headers
    )
    assert locked.status_code == 409
    assert client.delete(f"/payroll/runs/{run['id']}", headers=headers).status_code == 409
    paid = client.post(f"/payroll/runs/{run['id']}/pay", headers=headers)
    assert paid.json()["status"] == "paid"
    assert client.post(f"/payroll/runs/{run['id']}/pay", headers=headers).status_code == 409
    entries = client.get("/finance/ledger?kind=expenditure", headers=headers).json()["items"]
    assert entries[0]["category"] == "Salaries" and entries[0]["amount"] == 3633.5
    void = client.post(
        f"/finance/ledger/{entries[0]['id']}/void", json={"reason": "oops"}, headers=headers
    )
    assert void.status_code == 409
    mine = client.get("/hr/me/payslips", headers=teacher["h"]).json()
    assert len(mine) == 1 and mine[0]["net"] == 1833.5
    pdf = client.get(f"/payroll/payslips/{mine[0]['payslip_id']}/pdf", headers=teacher["h"])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    others = client.get(f"/payroll/payslips/{slip['id']}/pdf", headers=teacher["h"])
    assert others.status_code in (200, 404)
    assert client.get("/payroll/runs", headers=teacher["h"]).status_code == 403


def test_payroll_needs_staff_with_salary(client, director):
    empty = client.post("/payroll/runs", json={"year": 2026, "month": 1}, headers=director["h"])
    assert empty.status_code == 404


def test_staff_list_shows_pay_only_to_hr_roles(client, director, teacher, accountant):
    staff = client.get("/hr/staff", headers=accountant["h"]).json()
    assert "base_salary" in staff[0]
    client.put(
        "/admin/roles/accountant/permissions",
        json={"permissions": ["hr.read"]},
        headers=director["h"],
    )
    limited = client.get("/hr/staff", headers=accountant["h"]).json()
    assert "base_salary" not in limited[0]
    assert client.get("/hr/staff", headers=teacher["h"]).status_code == 403


def test_staff_clock_in_late_flag_and_single_clock_in_per_day(client, teacher):
    first = client.post("/hr/attendance/clock-in", json={}, headers=teacher["h"])
    assert first.status_code == 201
    second = client.post("/hr/attendance/clock-in", json={}, headers=teacher["h"])
    assert second.status_code == 409 and second.json()["error"]["code"] == "already_clocked_in"
    out = client.post("/hr/attendance/clock-out", json={}, headers=teacher["h"])
    assert out.status_code == 200 and out.json()["clock_out"] is not None
    assert client.post("/hr/attendance/clock-out", json={}, headers=teacher["h"]).status_code == 409
    today = str(date.today())
    mine = client.get(
        "/hr/attendance/me", params={"start": today, "end": today}, headers=teacher["h"]
    )
    assert len(mine.json()) == 1


def test_clock_out_before_clock_in_is_refused(client, teacher):
    response = client.post("/hr/attendance/clock-out", json={}, headers=teacher["h"])
    assert response.status_code == 409 and response.json()["error"]["code"] == "not_clocked_in"


def test_geofence_blocks_clock_in_away_from_school(client, teacher, director):
    client.put(
        "/admin/school-profile",
        json={"name": "Joy", "latitude": 6.6885, "longitude": -1.6244, "geofence_radius_m": 200},
        headers=director["h"],
    )
    missing = client.post("/hr/attendance/clock-in", json={}, headers=teacher["h"])
    assert missing.status_code == 422 and missing.json()["error"]["code"] == "location_required"
    far = client.post(
        "/hr/attendance/clock-in", json={"latitude": 6.70, "longitude": -1.62}, headers=teacher["h"]
    )
    assert far.status_code == 403 and far.json()["error"]["code"] == "outside_geofence"
    near = client.post(
        "/hr/attendance/clock-in",
        json={"latitude": 6.6886, "longitude": -1.6245},
        headers=teacher["h"],
    )
    assert near.status_code == 201
    with SessionLocal() as db:
        assert db.get(SchoolProfile, 1).geofence_radius_m == 200


def test_hr_attendance_report_requires_permission(client, teacher, director):
    client.post("/hr/attendance/clock-in", json={}, headers=teacher["h"])
    today = str(date.today())
    report = client.get(
        "/hr/attendance", params={"start": today, "end": today}, headers=director["h"]
    ).json()
    assert report[0]["name"] == "Ama Teacher"
    assert (
        client.get(
            "/hr/attendance", params={"start": today, "end": today}, headers=teacher["h"]
        ).status_code
        == 403
    )


def monday_after(days_ahead=7):
    day = date(date.today().year + 1, 3, 1) + timedelta(days=days_ahead - 14)
    return day + timedelta(days=(7 - day.weekday()) % 7)


def test_leave_request_balance_overlap_and_decision(client, director, teacher):
    start = monday_after(14)
    end = start + timedelta(days=4)
    request = client.post(
        "/hr/leave",
        json={
            "leave_type": "annual",
            "start_date": str(start),
            "end_date": str(end),
            "reason": "Family",
        },
        headers=teacher["h"],
    )
    assert request.status_code == 201 and request.json()["days"] == 5
    overlap = client.post(
        "/hr/leave",
        json={
            "leave_type": "sick",
            "start_date": str(end),
            "end_date": str(end + timedelta(days=1)),
        },
        headers=teacher["h"],
    )
    assert overlap.status_code == 409 and overlap.json()["error"]["code"] == "leave_overlap"
    weekend = client.post(
        "/hr/leave",
        json={
            "leave_type": "annual",
            "start_date": str(start + timedelta(days=5)),
            "end_date": str(start + timedelta(days=6)),
        },
        headers=teacher["h"],
    )
    assert weekend.status_code == 422
    too_long = client.post(
        "/hr/leave",
        json={
            "leave_type": "annual",
            "start_date": str(start + timedelta(days=21)),
            "end_date": str(start + timedelta(days=21 + 18)),
        },
        headers=teacher["h"],
    )
    assert too_long.status_code == 409 and too_long.json()["error"]["code"] == "insufficient_leave"
    balance = client.get(
        "/hr/leave/balance", params={"year": start.year}, headers=teacher["h"]
    ).json()
    assert balance["annual_used_or_pending"] == 5 and balance["annual_remaining"] == 10
    assert (
        client.post(
            f"/hr/leave/{request.json()['id']}/decide", json={"approve": True}, headers=teacher["h"]
        ).status_code
        == 403
    )
    decided = client.post(
        f"/hr/leave/{request.json()['id']}/decide",
        json={"approve": True, "note": "Enjoy"},
        headers=director["h"],
    )
    assert decided.json()["status"] == "approved"
    again = client.post(
        f"/hr/leave/{request.json()['id']}/decide", json={"approve": False}, headers=director["h"]
    )
    assert again.status_code == 409
    mine = client.get("/hr/leave", headers=teacher["h"]).json()
    assert len(mine) == 1
    cancelled = client.post(f"/hr/leave/{request.json()['id']}/cancel", headers=teacher["h"])
    assert cancelled.json()["status"] == "cancelled"
    after = client.get(
        "/hr/leave/balance", params={"year": start.year}, headers=teacher["h"]
    ).json()
    assert after["annual_remaining"] == 15


def test_leave_can_only_be_seen_by_owner_or_hr(client, director, teacher, teacher2):
    start = monday_after(10)
    client.post(
        "/hr/leave",
        json={"leave_type": "sick", "start_date": str(start), "end_date": str(start)},
        headers=teacher["h"],
    )
    assert client.get("/hr/leave", headers=teacher2["h"]).json() == []
    assert len(client.get("/hr/leave", headers=director["h"]).json()) == 1
    assert (
        client.get(
            f"/hr/leave/balance?staff_id={teacher['staff_id']}", headers=teacher2["h"]
        ).status_code
        == 403
    )


def test_appraisals_and_performance_log(client, director, teacher):
    body = {
        "staff_id": teacher["staff_id"],
        "criteria": {"Punctuality": 4, "Lesson delivery": 5, "Discipline": 3},
        "strengths": "Great with children",
    }
    created = client.post("/hr/appraisals", json=body, headers=director["h"])
    assert created.status_code == 201 and created.json()["overall_rating"] == 4.0
    bad = client.post(
        "/hr/appraisals", json={**body, "criteria": {"Punctuality": 7}}, headers=director["h"]
    )
    assert bad.status_code == 422
    assert client.post("/hr/appraisals", json=body, headers=teacher["h"]).status_code == 403
    listing = client.get(
        f"/hr/appraisals?staff_id={teacher['staff_id']}", headers=director["h"]
    ).json()
    assert len(listing) == 1
    log = client.post(
        "/hr/performance-logs",
        json={
            "staff_id": teacher["staff_id"],
            "category": "Commendation",
            "note": "Ran sports day",
        },
        headers=director["h"],
    )
    assert log.status_code == 201
    assert (
        len(
            client.get(
                f"/hr/performance-logs?staff_id={teacher['staff_id']}", headers=director["h"]
            ).json()
        )
        == 1
    )


def test_teacher_allocation_and_workload(client, director, teacher, world):
    section = world["sections"]["Basic 1"]
    body = {
        "staff_id": teacher["staff_id"],
        "section_id": section,
        "subject_id": world["subjects"]["MATH"],
    }
    assert client.post("/hr/assignments", json=body, headers=director["h"]).status_code == 201
    assert client.post("/hr/assignments", json=body, headers=director["h"]).status_code == 409
    client.post(
        "/hr/assignments",
        json={**body, "subject_id": world["subjects"]["ENG"]},
        headers=director["h"],
    )
    client.put(
        f"/hr/sections/{section}/class-teacher",
        json={"staff_id": teacher["staff_id"]},
        headers=director["h"],
    )
    load = client.get(f"/hr/workload/{teacher['staff_id']}", headers=director["h"]).json()
    assert load == {
        "staff_id": teacher["staff_id"],
        "assignments": 2,
        "sections": 1,
        "class_teacher_of": [section],
    }
    listing = client.get(f"/hr/assignments?section_id={section}", headers=director["h"]).json()
    assert len(listing) == 2
    assert (
        client.delete(f"/hr/assignments/{listing[0]['id']}", headers=director["h"]).status_code
        == 204
    )


def test_terminating_staff_blocks_their_login(client, director, teacher):
    response = client.patch(
        f"/hr/staff/{teacher['staff_id']}", json={"status": "terminated"}, headers=director["h"]
    )
    assert response.status_code == 200
    assert client.get("/auth/me", headers=teacher["h"]).status_code == 401
    assert (
        client.post(
            "/auth/login", json={"identifier": "0200000003", "password": "Passw0rd!x"}
        ).status_code
        == 401
    )
