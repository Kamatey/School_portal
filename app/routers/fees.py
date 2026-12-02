import hashlib
import hmac
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import Num, ORMModel, Page, PageParams, audit, get_or_404, paginate, today
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationFailed
from app.models.core import SchoolProfile, User
from app.models.enums import (
    AppliesTo,
    BillingUnit,
    FeeCategory,
    InvoiceStatus,
    PaymentMethod,
    PaymentStatus,
)
from app.models.finance import (
    FeeItem,
    FeeStructure,
    Invoice,
    Payment,
    StudentFeeSubscription,
)
from app.models.school import AcademicYear, SchoolClass, Term
from app.models.students import Student
from app.services import fees as fee_service
from app.services.pdf import invoice_pdf, receipt_pdf

router = APIRouter(prefix="/fees", tags=["Fees & billing"])
webhooks = APIRouter(prefix="/payments/webhook", tags=["Online payments"])


class FeeItemIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    category: FeeCategory
    billing_unit: BillingUnit = BillingUnit.term
    is_optional: bool = False
    is_active: bool = True


class FeeItemOut(ORMModel):
    id: int
    name: str
    category: FeeCategory
    billing_unit: BillingUnit
    is_optional: bool
    is_active: bool


@router.post("/items", response_model=FeeItemOut, status_code=201)
def create_item(
    body: FeeItemIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    if db.scalar(select(FeeItem.id).where(FeeItem.name == body.name)):
        raise ConflictError("A fee item with this name already exists")
    item = FeeItem(**body.model_dump())
    db.add(item)
    audit(db, user, "fee_item.create", "fee_item", body.name)
    db.commit()
    return item


@router.get("/items", response_model=list[FeeItemOut])
def list_items(
    _: User = Depends(require_permission(perm.FEES_READ)), db: Session = Depends(get_db)
):
    return db.scalars(select(FeeItem).order_by(FeeItem.name)).all()


@router.put("/items/{item_id}", response_model=FeeItemOut)
def update_item(
    item_id: int,
    body: FeeItemIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    item = get_or_404(db, FeeItem, item_id, "Fee item")
    if db.scalar(select(FeeItem.id).where(FeeItem.name == body.name, FeeItem.id != item_id)):
        raise ConflictError("A fee item with this name already exists")
    for key, value in body.model_dump().items():
        setattr(item, key, value)
    audit(db, user, "fee_item.update", "fee_item", item_id)
    db.commit()
    return item


class StructureIn(BaseModel):
    fee_item_id: int
    class_id: int
    academic_year_id: int
    amount: Num = Field(ge=0, le=10_000_000)
    applies_to: AppliesTo = AppliesTo.all


class StructureOut(ORMModel):
    id: int
    fee_item_id: int
    class_id: int
    academic_year_id: int
    amount: Num
    applies_to: AppliesTo


@router.put("/structures", response_model=StructureOut)
def upsert_structure(
    body: StructureIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, FeeItem, body.fee_item_id, "Fee item")
    get_or_404(db, SchoolClass, body.class_id, "Class")
    get_or_404(db, AcademicYear, body.academic_year_id, "Academic year")
    row = db.scalar(
        select(FeeStructure).where(
            FeeStructure.fee_item_id == body.fee_item_id,
            FeeStructure.class_id == body.class_id,
            FeeStructure.academic_year_id == body.academic_year_id,
            FeeStructure.applies_to == body.applies_to,
        )
    )
    if row is None:
        row = FeeStructure(**body.model_dump())
        db.add(row)
    else:
        row.amount = body.amount
    audit(db, user, "fee_structure.upsert", "fee_structure", None, {"item": body.fee_item_id})
    db.commit()
    return row


@router.get("/structures", response_model=list[StructureOut])
def list_structures(
    academic_year_id: int | None = None,
    class_id: int | None = None,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    stmt = select(FeeStructure).order_by(FeeStructure.class_id, FeeStructure.fee_item_id)
    if academic_year_id:
        stmt = stmt.where(FeeStructure.academic_year_id == academic_year_id)
    if class_id:
        stmt = stmt.where(FeeStructure.class_id == class_id)
    return db.scalars(stmt).unique().all()


@router.delete("/structures/{structure_id}", status_code=204)
def delete_structure(
    structure_id: int,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    row = get_or_404(db, FeeStructure, structure_id, "Fee structure")
    db.delete(row)
    audit(db, user, "fee_structure.delete", "fee_structure", structure_id)
    db.commit()


class SubscriptionsIn(BaseModel):
    fee_item_ids: list[int]


@router.put("/students/{student_id}/subscriptions")
def set_subscriptions(
    student_id: int,
    body: SubscriptionsIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Student, student_id, "Student")
    wanted = set(body.fee_item_ids)
    items = (
        {i.id: i for i in db.scalars(select(FeeItem).where(FeeItem.id.in_(wanted)))}
        if wanted
        else {}
    )
    missing = wanted - set(items)
    if missing:
        raise ValidationFailed(f"Unknown fee items: {sorted(missing)}")
    not_optional = [i.name for i in items.values() if not i.is_optional]
    if not_optional:
        raise ValidationFailed(f"These items are not optional: {', '.join(not_optional)}")
    existing = {
        s.fee_item_id: s
        for s in db.scalars(
            select(StudentFeeSubscription).where(StudentFeeSubscription.student_id == student_id)
        )
    }
    for item_id, sub in existing.items():
        sub.is_active = item_id in wanted
    for item_id in wanted - set(existing):
        db.add(StudentFeeSubscription(student_id=student_id, fee_item_id=item_id))
    audit(db, user, "fee_subscription.set", "student", student_id)
    db.commit()
    return {"student_id": student_id, "fee_item_ids": sorted(wanted)}


class GenerateIn(BaseModel):
    term_id: int
    section_id: int | None = None
    class_id: int | None = None
    due_date: date | None = None
    school_days: int | None = Field(None, ge=1, le=120)


@router.post("/invoices/generate")
def generate_invoices(
    body: GenerateIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    result = fee_service.generate_invoices(
        db,
        body.term_id,
        user,
        section_id=body.section_id,
        class_id=body.class_id,
        due_date=body.due_date,
        school_days=body.school_days,
    )
    audit(
        db, user, "invoices.generate", "term", body.term_id, {"created": result["invoices_created"]}
    )
    db.commit()
    return result


class LineOut(ORMModel):
    id: int
    description: str
    quantity: Num
    unit_amount: Num
    amount: Num


class InvoiceOut(ORMModel):
    id: int
    number: str
    student_id: int
    term_id: int
    issue_date: date
    due_date: date
    subtotal: Num
    discount: Num
    discount_reason: str | None
    total: Num
    amount_paid: Num
    balance: Num
    status: InvoiceStatus
    is_overdue: bool = False
    lines: list[LineOut] = []


def invoice_out(invoice: Invoice) -> dict:
    return {
        "id": invoice.id,
        "number": invoice.number,
        "student_id": invoice.student_id,
        "term_id": invoice.term_id,
        "issue_date": invoice.issue_date,
        "due_date": invoice.due_date,
        "subtotal": invoice.subtotal,
        "discount": invoice.discount,
        "discount_reason": invoice.discount_reason,
        "total": invoice.total,
        "amount_paid": invoice.amount_paid,
        "balance": invoice.balance,
        "status": invoice.status,
        "is_overdue": invoice.balance > 0 and invoice.due_date < today(),
        "lines": invoice.lines,
    }


@router.get("/invoices", response_model=Page[InvoiceOut])
def list_invoices(
    student_id: int | None = None,
    term_id: int | None = None,
    status: InvoiceStatus | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    stmt = select(Invoice).order_by(Invoice.id.desc())
    if student_id:
        stmt = stmt.where(Invoice.student_id == student_id)
    if term_id:
        stmt = stmt.where(Invoice.term_id == term_id)
    if status:
        stmt = stmt.where(Invoice.status == status)
    rows, total = paginate(db, stmt, params)
    return {
        "items": [invoice_out(i) for i in rows],
        "total": total,
        "limit": params.limit,
        "offset": params.offset,
    }


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def read_invoice(
    invoice_id: int,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    return invoice_out(get_or_404(db, Invoice, invoice_id, "Invoice"))


def previous_balance(db: Session, invoice: Invoice) -> Decimal:
    rows = db.scalars(
        select(Invoice).where(
            Invoice.student_id == invoice.student_id,
            Invoice.id != invoice.id,
            Invoice.status.in_([InvoiceStatus.unpaid, InvoiceStatus.partial]),
        )
    )
    return sum((i.total - i.amount_paid for i in rows), Decimal("0"))


def build_invoice_pdf(db: Session, invoice: Invoice) -> bytes:
    student = db.get(Student, invoice.student_id)
    term = db.get(Term, invoice.term_id)
    return invoice_pdf(
        invoice, student, term, db.get(SchoolProfile, 1), previous_balance(db, invoice)
    )


@router.get("/invoices/{invoice_id}/pdf")
def invoice_file(
    invoice_id: int,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    invoice = get_or_404(db, Invoice, invoice_id, "Invoice")
    return Response(
        build_invoice_pdf(db, invoice),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{invoice.number}.pdf"'},
    )


class DiscountIn(BaseModel):
    discount: Num = Field(ge=0)
    reason: str = Field(min_length=3, max_length=255)


@router.put("/invoices/{invoice_id}/discount", response_model=InvoiceOut)
def set_discount(
    invoice_id: int,
    body: DiscountIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id).with_for_update())
    if invoice is None:
        raise NotFoundError("Invoice not found")
    if invoice.status == InvoiceStatus.void:
        raise ConflictError("Invoice is void", code="invoice_void")
    new_total = invoice.subtotal - body.discount
    if new_total < invoice.amount_paid:
        raise ConflictError(
            "Discount would make the total lower than what has already been paid",
            code="discount_too_large",
        )
    invoice.discount = body.discount
    invoice.discount_reason = body.reason
    invoice.total = new_total
    fee_service.refresh_invoice(invoice)
    audit(db, user, "invoice.discount", "invoice", invoice_id, {"discount": str(body.discount)})
    db.commit()
    return invoice_out(invoice)


class VoidIn(BaseModel):
    reason: str = Field(min_length=3, max_length=255)


@router.post("/invoices/{invoice_id}/void", response_model=InvoiceOut)
def void_invoice(
    invoice_id: int,
    body: VoidIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id).with_for_update())
    if invoice is None:
        raise NotFoundError("Invoice not found")
    if invoice.status == InvoiceStatus.void:
        raise ConflictError("Invoice is already void")
    if invoice.amount_paid > 0:
        raise ConflictError(
            "Reverse the payments on this invoice before voiding it", code="has_payments"
        )
    invoice.status = InvoiceStatus.void
    invoice.void_reason = body.reason
    audit(db, user, "invoice.void", "invoice", invoice_id, {"reason": body.reason})
    db.commit()
    return invoice_out(invoice)


class PaymentIn(BaseModel):
    student_id: int
    amount: Num = Field(gt=0, le=10_000_000)
    method: PaymentMethod
    reference: str | None = Field(None, min_length=4, max_length=80)
    invoice_id: int | None = None
    payer_name: str | None = Field(None, max_length=200)
    payer_phone: str | None = None
    notes: str | None = Field(None, max_length=255)


class PaymentOut(ORMModel):
    id: int
    reference: str
    receipt_number: str | None
    student_id: int
    invoice_id: int | None
    amount: Num
    unallocated_amount: Num
    method: PaymentMethod
    status: PaymentStatus
    payer_name: str | None
    payer_phone: str | None
    paid_at: datetime | None
    notes: str | None


@router.post("/payments", response_model=PaymentOut)
def record_payment(
    body: PaymentIn,
    response: Response,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    payment, created = fee_service.record_payment(
        db,
        user,
        student_id=body.student_id,
        amount=body.amount,
        method=body.method,
        reference=body.reference,
        invoice_id=body.invoice_id,
        payer_name=body.payer_name,
        payer_phone=body.payer_phone,
        notes=body.notes,
    )
    if created:
        audit(db, user, "payment.record", "payment", payment.id, {"amount": str(body.amount)})
    db.commit()
    response.status_code = 201 if created else 200
    return payment


@router.get("/payments", response_model=Page[PaymentOut])
def list_payments(
    student_id: int | None = None,
    status: PaymentStatus | None = None,
    method: PaymentMethod | None = None,
    start: date | None = None,
    end: date | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    stmt = select(Payment).order_by(Payment.id.desc())
    if student_id:
        stmt = stmt.where(Payment.student_id == student_id)
    if status:
        stmt = stmt.where(Payment.status == status)
    if method:
        stmt = stmt.where(Payment.method == method)
    if start:
        stmt = stmt.where(func.date(Payment.paid_at) >= start)
    if end:
        stmt = stmt.where(func.date(Payment.paid_at) <= end)
    rows, total = paginate(db, stmt, params)
    return {"items": rows, "total": total, "limit": params.limit, "offset": params.offset}


@router.get("/payments/{payment_id}", response_model=PaymentOut)
def read_payment(
    payment_id: int,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    return get_or_404(db, Payment, payment_id, "Payment")


def build_receipt_pdf(db: Session, payment: Payment) -> bytes:
    if payment.status != PaymentStatus.successful:
        raise ConflictError("Only successful payments have receipts", code="no_receipt")
    student = db.get(Student, payment.student_id)
    allocations = []
    for allocation in payment.allocations:
        invoice = db.get(Invoice, allocation.invoice_id)
        allocations.append((invoice.number, allocation.amount))
    balance = fee_service.student_balance(db, student.id)["balance"]
    return receipt_pdf(payment, student, allocations, db.get(SchoolProfile, 1), balance)


@router.get("/payments/{payment_id}/receipt")
def receipt_file(
    payment_id: int,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    payment = get_or_404(db, Payment, payment_id, "Payment")
    return Response(
        build_receipt_pdf(db, payment),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{payment.receipt_number}.pdf"'},
    )


class ReverseIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


@router.post("/payments/{payment_id}/reverse", response_model=PaymentOut)
def reverse_payment(
    payment_id: int,
    body: ReverseIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    payment = fee_service.reverse_payment(db, payment_id, body.reason)
    audit(db, user, "payment.reverse", "payment", payment_id, {"reason": body.reason})
    db.commit()
    return payment


@router.get("/students/{student_id}/balance")
def balance(
    student_id: int,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Student, student_id, "Student")
    return fee_service.student_balance(db, student_id)


@router.get("/defaulters")
def defaulters(
    term_id: int | None = None,
    min_balance: Num = Decimal("0.01"),
    overdue_only: bool = False,
    class_id: int | None = None,
    section_id: int | None = None,
    _: User = Depends(require_permission(perm.FEES_READ)),
    db: Session = Depends(get_db),
):
    rows = fee_service.defaulters(
        db,
        term_id=term_id,
        min_balance=min_balance,
        overdue_only=overdue_only,
        class_id=class_id,
        section_id=section_id,
    )
    return {
        "count": len(rows),
        "total_owed": sum((r["balance"] for r in rows), Decimal("0")),
        "students": rows,
    }


class ReminderIn(BaseModel):
    term_id: int | None = None
    overdue_only: bool = True
    min_balance: Num = Decimal("0.01")


@router.post("/reminders")
def send_reminders(
    body: ReminderIn,
    user: User = Depends(require_permission(perm.FEES_MANAGE)),
    db: Session = Depends(get_db),
):
    result = fee_service.send_reminders(
        db, term_id=body.term_id, overdue_only=body.overdue_only, min_balance=body.min_balance
    )
    audit(db, user, "fees.reminders", "school", None, result)
    db.commit()
    return result


class WebhookIn(BaseModel):
    reference: str
    status: Literal["success", "failed"]
    amount: Num = Field(ge=0)
    provider_reference: str | None = None


@webhooks.post("/{provider}")
async def payment_webhook(
    provider: str,
    request: Request,
    x_signature: str = Header(default=""),
    db: Session = Depends(get_db),
):
    secret = get_settings().payment_webhook_secret
    if not secret:
        raise AppError("Online payments are not configured", "webhook_disabled", 503)
    raw = await request.body()
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, x_signature.strip().lower()):
        raise ForbiddenError("Signature is not valid", code="bad_signature")
    try:
        body = WebhookIn.model_validate_json(raw)
    except ValueError as exc:
        raise ValidationFailed("Webhook body is not valid") from exc
    payload = {"provider": provider, **body.model_dump(mode="json")}
    if body.status == "success":
        payment, applied = fee_service.finalize_payment(
            db, body.reference, body.amount, body.provider_reference, payload
        )
        audit(db, None, "payment.webhook_success", "payment", payment.id, {"provider": provider})
        db.commit()
        return {"status": "ok", "already_processed": not applied, "receipt": payment.receipt_number}
    payment = fee_service.fail_payment(db, body.reference, body.provider_reference, payload)
    audit(db, None, "payment.webhook_failed", "payment", payment.id, {"provider": provider})
    db.commit()
    return {"status": "ok", "payment_status": payment.status.value}
