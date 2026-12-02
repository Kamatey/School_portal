import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.common import next_counter, today
from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError, ValidationFailed
from app.core.security import utcnow
from app.models.core import User
from app.models.enums import (
    AppliesTo,
    BillingUnit,
    InvoiceStatus,
    PaymentMethod,
    PaymentStatus,
    StudentStatus,
)
from app.models.facilities import Route, TransportEnrollment
from app.models.finance import (
    FeeStructure,
    Invoice,
    InvoiceLine,
    Payment,
    PaymentAllocation,
    ReminderLog,
    StudentFeeSubscription,
)
from app.models.school import AcademicYear, ClassSection, Term
from app.models.students import Student, StudentGuardian
from app.services.notifications import queue_sms

ZERO = Decimal("0.00")


def money(value) -> Decimal:
    return Decimal(value or 0).quantize(Decimal("0.01"))


def weekdays_between(start: date, end: date) -> int:
    count = 0
    day = start
    while day <= end:
        if day.weekday() < 5:
            count += 1
        day += timedelta(days=1)
    return count


def refresh_invoice(invoice: Invoice) -> None:
    if invoice.status == InvoiceStatus.void:
        return
    if invoice.amount_paid <= 0:
        invoice.status = InvoiceStatus.unpaid
    elif invoice.amount_paid >= invoice.total:
        invoice.status = InvoiceStatus.paid
    else:
        invoice.status = InvoiceStatus.partial


def guardian_contacts(db: Session, student_id: int) -> list[tuple[str, int | None]]:
    links = db.scalars(
        select(StudentGuardian).where(StudentGuardian.student_id == student_id)
    ).all()
    chosen = [link for link in links if link.is_primary] or links
    return [(link.guardian.phone, link.guardian.user_id) for link in chosen]


def lock_student(db: Session, student_id: int) -> Student:
    student = db.scalar(select(Student).where(Student.id == student_id).with_for_update(of=Student))
    if student is None:
        raise NotFoundError("Student not found")
    return student


def generate_invoices(
    db: Session,
    term_id: int,
    user: User | None,
    *,
    section_id: int | None = None,
    class_id: int | None = None,
    due_date: date | None = None,
    school_days: int | None = None,
) -> dict:
    term = db.get(Term, term_id)
    if term is None:
        raise NotFoundError("Term not found")
    year = db.get(AcademicYear, term.academic_year_id)
    days = school_days or weekdays_between(term.start_date, term.end_date)
    due = due_date or term.start_date + timedelta(days=30)
    stmt = select(Student).where(
        Student.status == StudentStatus.active, Student.section_id.is_not(None)
    )
    if section_id:
        stmt = stmt.where(Student.section_id == section_id)
    if class_id:
        stmt = stmt.where(
            Student.section_id.in_(select(ClassSection.id).where(ClassSection.class_id == class_id))
        )
    students = db.scalars(stmt.order_by(Student.id)).unique().all()
    structures: dict[int, list[FeeStructure]] = {}
    for structure in db.scalars(
        select(FeeStructure).where(FeeStructure.academic_year_id == year.id)
    ).unique():
        structures.setdefault(structure.class_id, []).append(structure)
    subscriptions = {
        (s.student_id, s.fee_item_id)
        for s in db.scalars(
            select(StudentFeeSubscription).where(StudentFeeSubscription.is_active.is_(True))
        )
    }
    transport = {
        e.student_id: e
        for e in db.scalars(
            select(TransportEnrollment).where(TransportEnrollment.is_active.is_(True))
        )
    }
    routes = {r.id: r for r in db.scalars(select(Route))}
    existing = set(
        db.scalars(
            select(Invoice.student_id).where(
                Invoice.term_id == term_id, Invoice.status != InvoiceStatus.void
            )
        )
    )
    created = 0
    skipped_existing = 0
    skipped_no_fees: list[int] = []
    total_billed = ZERO
    for student in students:
        if student.id in existing:
            skipped_existing += 1
            continue
        lines: list[tuple[int | None, str, Decimal, Decimal]] = []
        class_of_student = student.section.class_id
        for structure in structures.get(class_of_student, []):
            item = structure.fee_item
            if not item.is_active:
                continue
            if structure.applies_to != AppliesTo.all and structure.applies_to.value != (
                student.boarding_status.value
            ):
                continue
            if item.is_optional and (student.id, item.id) not in subscriptions:
                continue
            if item.billing_unit == BillingUnit.day:
                lines.append(
                    (item.id, f"{item.name} ({days} days)", Decimal(days), money(structure.amount))
                )
            else:
                lines.append((item.id, item.name, Decimal(1), money(structure.amount)))
        enrollment = transport.get(student.id)
        if enrollment and routes[enrollment.route_id].fee_per_term > 0:
            route = routes[enrollment.route_id]
            lines.append((None, f"Transport - {route.name}", Decimal(1), money(route.fee_per_term)))
        if not lines:
            skipped_no_fees.append(student.id)
            continue
        subtotal = sum((qty * unit for _, _, qty, unit in lines), ZERO)
        sequence = next_counter(db, f"invoice-{term_id}")
        invoice = Invoice(
            number=f"INV-{year.name.replace('/', '')}-T{term.number}-{sequence:05d}",
            student_id=student.id,
            term_id=term_id,
            issue_date=today(),
            due_date=due,
            subtotal=subtotal,
            discount=ZERO,
            total=subtotal,
            amount_paid=ZERO,
            status=InvoiceStatus.unpaid,
            created_by=user.id if user else None,
        )
        invoice.lines = [
            InvoiceLine(
                fee_item_id=item_id,
                description=description,
                quantity=qty,
                unit_amount=unit,
                amount=money(qty * unit),
            )
            for item_id, description, qty, unit in lines
        ]
        db.add(invoice)
        db.flush()
        created += 1
        total_billed += subtotal
        apply_available_credit(db, student.id)
    return {
        "term_id": term_id,
        "invoices_created": created,
        "skipped_already_invoiced": skipped_existing,
        "skipped_no_fee_structure": len(skipped_no_fees),
        "students_without_fees": skipped_no_fees[:100],
        "total_billed": total_billed,
    }


def outstanding_invoices(
    db: Session, student_id: int, invoice_id: int | None = None
) -> list[Invoice]:
    stmt = (
        select(Invoice)
        .where(
            Invoice.student_id == student_id,
            Invoice.status.in_([InvoiceStatus.unpaid, InvoiceStatus.partial]),
        )
        .order_by(Invoice.issue_date, Invoice.id)
        .with_for_update()
    )
    if invoice_id:
        stmt = stmt.where(Invoice.id == invoice_id)
    return list(db.scalars(stmt))


def student_balance(db: Session, student_id: int) -> dict:
    billed, paid = db.execute(
        select(
            func.coalesce(func.sum(Invoice.total), 0),
            func.coalesce(func.sum(Invoice.amount_paid), 0),
        ).where(Invoice.student_id == student_id, Invoice.status != InvoiceStatus.void)
    ).one()
    credit = db.scalar(
        select(func.coalesce(func.sum(Payment.unallocated_amount), 0)).where(
            Payment.student_id == student_id, Payment.status == PaymentStatus.successful
        )
    )
    return {
        "billed": money(billed),
        "paid": money(paid),
        "balance": money(billed) - money(paid),
        "credit": money(credit),
    }


def _allocate(
    db: Session, payment: Payment, invoices: list[Invoice], amount: Decimal
) -> tuple[list[tuple[Invoice, Decimal]], Decimal]:
    remaining = amount
    allocations = []
    for invoice in invoices:
        if remaining <= 0:
            break
        due = invoice.total - invoice.amount_paid
        if due <= 0:
            continue
        applied = min(due, remaining)
        invoice.amount_paid += applied
        refresh_invoice(invoice)
        db.add(PaymentAllocation(payment=payment, invoice_id=invoice.id, amount=applied))
        allocations.append((invoice, applied))
        remaining -= applied
    return allocations, remaining


def apply_available_credit(db: Session, student_id: int) -> Decimal:
    payments = db.scalars(
        select(Payment)
        .where(
            Payment.student_id == student_id,
            Payment.status == PaymentStatus.successful,
            Payment.unallocated_amount > 0,
        )
        .order_by(Payment.id)
        .with_for_update()
    ).all()
    applied_total = ZERO
    for payment in payments:
        invoices = outstanding_invoices(db, student_id)
        if not invoices:
            break
        _, remaining = _allocate(db, payment, invoices, payment.unallocated_amount)
        applied_total += payment.unallocated_amount - remaining
        payment.unallocated_amount = remaining
    db.flush()
    return applied_total


def _new_receipt_number(db: Session) -> str:
    year = utcnow().year
    return f"RCT-{year}-{next_counter(db, f'receipt-{year}'):06d}"


def _send_receipt_sms(db: Session, payment: Payment, student: Student) -> None:
    balance = student_balance(db, student.id)["balance"]
    body = (
        f"Payment of GHS {payment.amount:,.2f} received for {student.first_name} "
        f"{student.last_name}. Receipt {payment.receipt_number}. Balance: GHS {balance:,.2f}."
    )
    contacts = guardian_contacts(db, student.id)
    phones = {phone for phone, _ in contacts}
    for phone, user_id in contacts:
        queue_sms(db, phone, body, category="receipt", user_id=user_id)
    if payment.payer_phone and payment.payer_phone not in phones:
        queue_sms(db, payment.payer_phone, body, category="receipt")


def _complete(db: Session, payment: Payment, student: Student, allow_credit: bool, invoice_id=None):
    invoices = outstanding_invoices(db, student.id, invoice_id)
    outstanding = sum((i.total - i.amount_paid for i in invoices), ZERO)
    if not allow_credit and payment.amount > outstanding:
        if outstanding == 0:
            raise ConflictError("This student has no outstanding invoices", code="nothing_owed")
        raise ConflictError(
            f"Payment of {payment.amount} is more than the outstanding balance of {outstanding}",
            code="overpayment",
        )
    _, remainder = _allocate(db, payment, invoices, payment.amount)
    payment.unallocated_amount = remainder
    payment.status = PaymentStatus.successful
    payment.paid_at = payment.paid_at or utcnow()
    payment.receipt_number = _new_receipt_number(db)
    db.flush()
    _send_receipt_sms(db, payment, student)


def record_payment(
    db: Session,
    user: User,
    *,
    student_id: int,
    amount: Decimal,
    method: PaymentMethod,
    reference: str | None = None,
    invoice_id: int | None = None,
    payer_name: str | None = None,
    payer_phone: str | None = None,
    notes: str | None = None,
) -> tuple[Payment, bool]:
    amount = money(amount)
    if amount <= 0:
        raise ValidationFailed("Payment amount must be greater than zero")
    reference = reference or f"PAY-{uuid.uuid4().hex[:16].upper()}"
    student = lock_student(db, student_id)
    existing = db.scalar(select(Payment).where(Payment.reference == reference))
    if existing is not None:
        if (
            existing.student_id == student_id
            and existing.amount == amount
            and existing.method == method
        ):
            return existing, False
        raise ConflictError("This payment reference was already used", code="duplicate_reference")
    if invoice_id:
        invoice = db.get(Invoice, invoice_id)
        if invoice is None or invoice.student_id != student_id:
            raise NotFoundError("Invoice not found for this student")
        if invoice.status == InvoiceStatus.void:
            raise ConflictError("Invoice is void", code="invoice_void")
    payment = Payment(
        reference=reference,
        student_id=student_id,
        invoice_id=invoice_id,
        amount=amount,
        method=method,
        status=PaymentStatus.pending,
        payer_name=payer_name,
        payer_phone=payer_phone,
        notes=notes,
        received_by=user.id,
    )
    db.add(payment)
    db.flush()
    _complete(db, payment, student, allow_credit=False, invoice_id=invoice_id)
    return payment, True


def start_online_payment(
    db: Session,
    *,
    student_id: int,
    amount: Decimal,
    method: PaymentMethod,
    payer_phone: str | None,
    payer_name: str | None,
    invoice_id: int | None,
    user: User,
) -> Payment:
    amount = money(amount)
    if amount <= 0:
        raise ValidationFailed("Payment amount must be greater than zero")
    student = lock_student(db, student_id)
    balance = student_balance(db, student.id)
    if balance["balance"] <= 0:
        raise ConflictError("There is nothing to pay for this student", code="nothing_owed")
    if invoice_id:
        invoice = db.get(Invoice, invoice_id)
        if (
            invoice is None
            or invoice.student_id != student_id
            or invoice.status == InvoiceStatus.void
        ):
            raise NotFoundError("Invoice not found for this student")
    payment = Payment(
        reference=f"ONL-{uuid.uuid4().hex[:18].upper()}",
        student_id=student_id,
        invoice_id=invoice_id,
        amount=amount,
        method=method,
        status=PaymentStatus.pending,
        payer_name=payer_name,
        payer_phone=payer_phone,
        received_by=user.id,
    )
    db.add(payment)
    db.flush()
    return payment


def finalize_payment(
    db: Session, reference: str, paid_amount: Decimal, provider_reference: str | None, raw: dict
) -> tuple[Payment, bool]:
    payment = db.scalar(select(Payment).where(Payment.reference == reference).with_for_update())
    if payment is None:
        raise NotFoundError("Payment reference not found")
    if payment.status == PaymentStatus.successful:
        return payment, False
    if payment.status != PaymentStatus.pending:
        raise ConflictError(f"Payment is {payment.status.value}", code="payment_closed")
    if money(paid_amount) != payment.amount:
        raise ConflictError("Paid amount does not match the payment", code="amount_mismatch")
    student = lock_student(db, payment.student_id)
    payment.provider_reference = provider_reference
    payment.raw_payload = raw
    _complete(db, payment, student, allow_credit=True, invoice_id=payment.invoice_id)
    return payment, True


def fail_payment(db: Session, reference: str, provider_reference: str | None, raw: dict) -> Payment:
    payment = db.scalar(select(Payment).where(Payment.reference == reference).with_for_update())
    if payment is None:
        raise NotFoundError("Payment reference not found")
    if payment.status == PaymentStatus.pending:
        payment.status = PaymentStatus.failed
        payment.provider_reference = provider_reference
        payment.raw_payload = raw
    return payment


def reverse_payment(db: Session, payment_id: int, reason: str) -> Payment:
    payment = db.scalar(select(Payment).where(Payment.id == payment_id).with_for_update())
    if payment is None:
        raise NotFoundError("Payment not found")
    if payment.status != PaymentStatus.successful:
        raise ConflictError("Only successful payments can be reversed", code="not_reversible")
    lock_student(db, payment.student_id)
    for allocation in list(payment.allocations):
        invoice = db.scalar(
            select(Invoice).where(Invoice.id == allocation.invoice_id).with_for_update()
        )
        invoice.amount_paid -= allocation.amount
        refresh_invoice(invoice)
        db.delete(allocation)
    payment.status = PaymentStatus.reversed
    payment.unallocated_amount = ZERO
    payment.notes = f"Reversed: {reason}"[:255]
    db.flush()
    return payment


def defaulters(
    db: Session,
    *,
    term_id: int | None = None,
    min_balance: Decimal = Decimal("0.01"),
    overdue_only: bool = False,
    class_id: int | None = None,
    section_id: int | None = None,
) -> list[dict]:
    balance_expr = func.sum(Invoice.total - Invoice.amount_paid)
    stmt = (
        select(
            Invoice.student_id,
            balance_expr.label("balance"),
            func.min(Invoice.due_date).label("oldest_due"),
            func.count(Invoice.id).label("invoice_count"),
        )
        .join(Student, Student.id == Invoice.student_id)
        .where(
            Invoice.status.in_([InvoiceStatus.unpaid, InvoiceStatus.partial]),
            Student.status == StudentStatus.active,
        )
        .group_by(Invoice.student_id)
        .having(balance_expr >= min_balance)
        .order_by(balance_expr.desc(), Invoice.student_id)
    )
    if term_id:
        stmt = stmt.where(Invoice.term_id == term_id)
    if overdue_only:
        stmt = stmt.where(Invoice.due_date < today())
    if section_id:
        stmt = stmt.where(Student.section_id == section_id)
    if class_id:
        stmt = stmt.where(
            Student.section_id.in_(select(ClassSection.id).where(ClassSection.class_id == class_id))
        )
    rows = db.execute(stmt).all()
    students = {
        s.id: s
        for s in db.scalars(
            select(Student).where(Student.id.in_([r.student_id for r in rows]))
        ).unique()
    }
    result = []
    for student_id, balance, oldest_due, invoice_count in rows:
        student = students[student_id]
        contacts = guardian_contacts(db, student.id)
        result.append(
            {
                "student_id": student.id,
                "index_number": student.index_number,
                "name": student.full_name,
                "section": student.section.full_name if student.section else None,
                "balance": money(balance),
                "oldest_due_date": oldest_due,
                "days_overdue": max((today() - oldest_due).days, 0),
                "open_invoices": invoice_count,
                "guardian_phones": [phone for phone, _ in contacts],
            }
        )
    return result


def send_reminders(
    db: Session,
    *,
    term_id: int | None = None,
    overdue_only: bool = True,
    min_balance: Decimal = Decimal("0.01"),
) -> dict:
    cooldown = timedelta(days=get_settings().reminder_cooldown_days)
    cutoff = utcnow() - cooldown
    sent = skipped_recent = 0
    for item in defaulters(db, term_id=term_id, min_balance=min_balance, overdue_only=overdue_only):
        invoices = db.scalars(
            select(Invoice).where(
                Invoice.student_id == item["student_id"],
                Invoice.status.in_([InvoiceStatus.unpaid, InvoiceStatus.partial]),
            )
        ).all()
        invoice_ids = [i.id for i in invoices]
        recent = db.scalar(
            select(ReminderLog.id).where(
                ReminderLog.invoice_id.in_(invoice_ids), ReminderLog.sent_at > cutoff
            )
        )
        if recent:
            skipped_recent += 1
            continue
        body = (
            f"Fees reminder: {item['name']} has an outstanding balance of GHS "
            f"{item['balance']:,.2f}. Please pay as soon as possible. Thank you."
        )
        contacts = guardian_contacts(db, item["student_id"])
        for phone, user_id in contacts:
            queue_sms(db, phone, body, category="fee_reminder", user_id=user_id)
        for invoice in invoices:
            db.add(ReminderLog(invoice_id=invoice.id, note="auto" if overdue_only else "manual"))
        sent += 1
    db.flush()
    return {"students_reminded": sent, "skipped_recently_reminded": skipped_recent}
