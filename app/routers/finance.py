from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import Num, ORMModel, Page, PageParams, audit, get_or_404, paginate, today
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import ConflictError, ValidationFailed
from app.models.core import User
from app.models.enums import InvoiceStatus, LedgerKind, PaymentStatus
from app.models.finance import Invoice, LedgerEntry, Payment
from app.models.school import Term
from app.services import fees as fee_service

router = APIRouter(prefix="/finance", tags=["Income, expenditure & reports"])

PETTY_CASH_LOCK = 7_300_101


class LedgerIn(BaseModel):
    kind: LedgerKind
    category: str = Field(min_length=2, max_length=80)
    amount: Num = Field(gt=0, le=100_000_000)
    entry_date: date | None = None
    description: str | None = Field(None, max_length=255)
    reference: str | None = Field(None, max_length=80)
    petty_cash: bool = False


class LedgerOut(ORMModel):
    id: int
    kind: LedgerKind
    category: str
    amount: Num
    entry_date: date
    description: str | None
    reference: str | None
    petty_cash: bool
    is_void: bool


def petty_cash_balance(db: Session) -> Decimal:
    rows = db.execute(
        select(LedgerEntry.kind, func.coalesce(func.sum(LedgerEntry.amount), 0))
        .where(LedgerEntry.petty_cash.is_(True), LedgerEntry.is_void.is_(False))
        .group_by(LedgerEntry.kind)
    ).all()
    totals = {kind: Decimal(total) for kind, total in rows}
    return totals.get(LedgerKind.income, Decimal(0)) - totals.get(
        LedgerKind.expenditure, Decimal(0)
    )


@router.post("/ledger", response_model=LedgerOut, status_code=201)
def add_entry(
    body: LedgerIn,
    user: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    entry_date = body.entry_date or today()
    if entry_date > today():
        raise ValidationFailed("Entry date cannot be in the future")
    if body.petty_cash:
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": PETTY_CASH_LOCK})
        if body.kind == LedgerKind.expenditure and body.amount > petty_cash_balance(db):
            raise ConflictError(
                "Petty cash balance is too low for this expense", code="insufficient_petty_cash"
            )
    entry = LedgerEntry(
        recorded_by=user.id, **body.model_dump(exclude={"entry_date"}), entry_date=entry_date
    )
    db.add(entry)
    audit(db, user, "ledger.create", "ledger_entry", None, {"amount": str(body.amount)})
    db.commit()
    return entry


@router.get("/ledger", response_model=Page[LedgerOut])
def list_entries(
    kind: LedgerKind | None = None,
    start: date | None = None,
    end: date | None = None,
    petty_cash: bool | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = select(LedgerEntry).order_by(LedgerEntry.entry_date.desc(), LedgerEntry.id.desc())
    if kind:
        stmt = stmt.where(LedgerEntry.kind == kind)
    if start:
        stmt = stmt.where(LedgerEntry.entry_date >= start)
    if end:
        stmt = stmt.where(LedgerEntry.entry_date <= end)
    if petty_cash is not None:
        stmt = stmt.where(LedgerEntry.petty_cash == petty_cash)
    rows, total = paginate(db, stmt, params)
    return {"items": rows, "total": total, "limit": params.limit, "offset": params.offset}


class VoidIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


@router.post("/ledger/{entry_id}/void", response_model=LedgerOut)
def void_entry(
    entry_id: int,
    body: VoidIn,
    user: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    entry = get_or_404(db, LedgerEntry, entry_id, "Ledger entry")
    if entry.payroll_run_id:
        raise ConflictError("Payroll entries cannot be voided here", code="payroll_entry")
    if entry.is_void:
        raise ConflictError("Entry is already void")
    if entry.petty_cash:
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": PETTY_CASH_LOCK})
        if entry.kind == LedgerKind.income and petty_cash_balance(db) - entry.amount < 0:
            raise ConflictError(
                "Voiding this top-up would make the petty cash balance negative",
                code="insufficient_petty_cash",
            )
    entry.is_void = True
    audit(db, user, "ledger.void", "ledger_entry", entry_id, {"reason": body.reason})
    db.commit()
    return entry


@router.get("/petty-cash")
def petty_cash(
    _: User = Depends(require_permission(perm.FINANCE_MANAGE)), db: Session = Depends(get_db)
):
    entries = db.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.petty_cash.is_(True), LedgerEntry.is_void.is_(False))
        .order_by(LedgerEntry.entry_date.desc(), LedgerEntry.id.desc())
        .limit(100)
    ).all()
    return {
        "balance": petty_cash_balance(db),
        "recent_entries": [
            {
                "id": e.id,
                "kind": e.kind,
                "category": e.category,
                "amount": e.amount,
                "entry_date": e.entry_date,
                "description": e.description,
            }
            for e in entries
        ],
    }


def fee_collections(db: Session, start: date, end: date) -> dict:
    rows = db.execute(
        select(Payment.method, func.coalesce(func.sum(Payment.amount), 0), func.count())
        .where(
            Payment.status == PaymentStatus.successful,
            func.date(Payment.paid_at).between(start, end),
        )
        .group_by(Payment.method)
    ).all()
    by_method = {method.value: Decimal(total) for method, total, _ in rows}
    return {
        "total": sum(by_method.values(), Decimal(0)),
        "count": sum(count for _, _, count in rows),
        "by_method": by_method,
    }


def ledger_totals(db: Session, start: date, end: date) -> dict:
    rows = db.execute(
        select(
            LedgerEntry.kind,
            LedgerEntry.category,
            LedgerEntry.petty_cash,
            func.coalesce(func.sum(LedgerEntry.amount), 0),
        )
        .where(LedgerEntry.is_void.is_(False), LedgerEntry.entry_date.between(start, end))
        .group_by(LedgerEntry.kind, LedgerEntry.category, LedgerEntry.petty_cash)
    ).all()
    other_income: dict[str, Decimal] = {}
    expenditure: dict[str, Decimal] = {}
    petty_spent = Decimal(0)
    for kind, category, petty, total in rows:
        total = Decimal(total)
        if kind == LedgerKind.income and not petty:
            other_income[category] = other_income.get(category, Decimal(0)) + total
        elif kind == LedgerKind.expenditure:
            expenditure[category] = expenditure.get(category, Decimal(0)) + total
            if petty:
                petty_spent += total
    return {
        "other_income": other_income,
        "expenditure": expenditure,
        "petty_cash_spent": petty_spent,
    }


@router.get("/daily")
def daily_report(
    day: date | None = None,
    _: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    day = day or today()
    fees = fee_collections(db, day, day)
    totals = ledger_totals(db, day, day)
    income = fees["total"] + sum(totals["other_income"].values(), Decimal(0))
    spent = sum(totals["expenditure"].values(), Decimal(0))
    return {
        "date": day,
        "fee_collections": fees,
        "other_income": totals["other_income"],
        "expenditure": totals["expenditure"],
        "petty_cash_spent": totals["petty_cash_spent"],
        "total_income": income,
        "total_expenditure": spent,
        "net": income - spent,
        "petty_cash_balance": petty_cash_balance(db),
    }


@router.get("/reports/income")
def income_report(
    start: date,
    end: date,
    _: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    if end < start:
        raise ValidationFailed("end must not be before start")
    if (end - start).days > 400:
        raise ValidationFailed("Choose a period of at most 400 days")
    fees = fee_collections(db, start, end)
    totals = ledger_totals(db, start, end)
    return {
        "start": start,
        "end": end,
        "fee_collections": fees,
        "other_income": totals["other_income"],
        "total_income": fees["total"] + sum(totals["other_income"].values(), Decimal(0)),
    }


@router.get("/reports/profit-loss")
def profit_and_loss(
    term_id: int,
    _: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    term = get_or_404(db, Term, term_id, "Term")
    start, end = term.start_date, term.end_date
    fees = fee_collections(db, start, end)
    totals = ledger_totals(db, start, end)
    billed = db.scalar(
        select(func.coalesce(func.sum(Invoice.total), 0)).where(
            Invoice.term_id == term_id, Invoice.status != InvoiceStatus.void
        )
    )
    collected_on_term_invoices = db.scalar(
        select(func.coalesce(func.sum(Invoice.amount_paid), 0)).where(
            Invoice.term_id == term_id, Invoice.status != InvoiceStatus.void
        )
    )
    income = fees["total"] + sum(totals["other_income"].values(), Decimal(0))
    expenditure = sum(totals["expenditure"].values(), Decimal(0))
    billed = Decimal(billed)
    rate = round(Decimal(collected_on_term_invoices) / billed * 100, 1) if billed > 0 else None
    return {
        "term_id": term_id,
        "period": {"start": start, "end": end},
        "basis": "cash received and spent within the term dates",
        "fee_income": fees["total"],
        "other_income": totals["other_income"],
        "total_income": income,
        "expenditure_by_category": totals["expenditure"],
        "total_expenditure": expenditure,
        "profit": income - expenditure,
        "billed_this_term": billed,
        "collected_on_term_invoices": Decimal(collected_on_term_invoices),
        "collection_rate_percent": rate,
    }


@router.get("/reports/debtors")
def debtors(
    term_id: int | None = None,
    _: User = Depends(require_permission(perm.FINANCE_MANAGE)),
    db: Session = Depends(get_db),
):
    rows = fee_service.defaulters(db, term_id=term_id)
    return {
        "count": len(rows),
        "total_owed": sum((r["balance"] for r in rows), Decimal(0)),
        "debtors": rows,
    }
