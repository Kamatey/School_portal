from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.common import today
from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError
from app.models.enums import LedgerKind, PayrollStatus, StaffStatus
from app.models.finance import LedgerEntry
from app.models.hr import PayrollRun, Payslip, StaffProfile

CENT = Decimal("0.01")

GHANA_PAYE_BANDS_MONTHLY = [
    (Decimal("490"), Decimal("0")),
    (Decimal("110"), Decimal("0.05")),
    (Decimal("130"), Decimal("0.10")),
    (Decimal("3166.67"), Decimal("0.175")),
    (Decimal("16000"), Decimal("0.25")),
    (Decimal("30520"), Decimal("0.30")),
    (None, Decimal("0.35")),
]


def money(value) -> Decimal:
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def compute_paye(chargeable: Decimal) -> Decimal:
    remaining = max(chargeable, Decimal("0"))
    tax = Decimal("0")
    for width, rate in GHANA_PAYE_BANDS_MONTHLY:
        if remaining <= 0:
            break
        slice_amount = remaining if width is None else min(remaining, width)
        tax += slice_amount * rate
        remaining -= slice_amount
    return money(tax)


def compute_figures(basic: Decimal, allowances: Decimal, other_deductions: Decimal) -> dict:
    settings = get_settings()
    basic = money(basic)
    allowances = money(allowances)
    gross = basic + allowances
    ssnit_employee = money(basic * Decimal(settings.ssnit_employee_rate))
    ssnit_employer = money(basic * Decimal(settings.ssnit_employer_rate))
    paye = compute_paye(gross - ssnit_employee)
    other = money(other_deductions)
    net = gross - ssnit_employee - paye - other
    return {
        "basic": basic,
        "allowances": allowances,
        "gross": gross,
        "ssnit_employee": ssnit_employee,
        "ssnit_employer": ssnit_employer,
        "paye": paye,
        "other_deductions": other,
        "net": net,
    }


def refresh_totals(run: PayrollRun) -> None:
    run.total_gross = sum((p.gross for p in run.payslips), Decimal("0"))
    run.total_net = sum((p.net for p in run.payslips), Decimal("0"))


def create_run(db: Session, year: int, month: int) -> PayrollRun:
    if db.scalar(select(PayrollRun.id).where(PayrollRun.year == year, PayrollRun.month == month)):
        raise ConflictError("A payroll run already exists for this month", code="duplicate_run")
    staff = (
        db.scalars(
            select(StaffProfile)
            .where(StaffProfile.status != StaffStatus.terminated, StaffProfile.base_salary > 0)
            .order_by(StaffProfile.id)
        )
        .unique()
        .all()
    )
    if not staff:
        raise NotFoundError("No staff with a salary were found")
    run = PayrollRun(year=year, month=month)
    for member in staff:
        figures = compute_figures(member.base_salary, member.allowances, member.other_deductions)
        run.payslips.append(Payslip(staff_id=member.id, **figures))
    refresh_totals(run)
    db.add(run)
    db.flush()
    return run


def require_status(run: PayrollRun, expected: PayrollStatus) -> None:
    if run.status != expected:
        raise ConflictError(
            f"Payroll run is {run.status.value}; it must be {expected.value} for this action",
            code="invalid_state",
        )


def update_payslip(
    payslip: Payslip, *, allowances: Decimal | None, other_deductions: Decimal | None
) -> None:
    run = payslip.run
    require_status(run, PayrollStatus.draft)
    figures = compute_figures(
        payslip.basic,
        allowances if allowances is not None else payslip.allowances,
        other_deductions if other_deductions is not None else payslip.other_deductions,
    )
    for key, value in figures.items():
        setattr(payslip, key, value)
    refresh_totals(run)


def mark_paid(db: Session, run: PayrollRun, user_id: int) -> LedgerEntry:
    require_status(run, PayrollStatus.approved)
    run.status = PayrollStatus.paid
    run.paid_on = today()
    entry = LedgerEntry(
        kind=LedgerKind.expenditure,
        category="Salaries",
        amount=run.total_net,
        entry_date=run.paid_on,
        description=f"Net salaries {run.month:02d}/{run.year}",
        reference=f"PAYROLL-{run.year}-{run.month:02d}",
        payroll_run_id=run.id,
        recorded_by=user_id,
    )
    db.add(entry)
    db.flush()
    return entry
