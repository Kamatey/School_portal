from datetime import date

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.common import Num, today
from app.core.database import get_db
from app.core.deps import require_portal_user
from app.core.errors import NotFoundError, ValidationFailed
from app.core.phone import normalize_phone
from app.models.academics import (
    Homework,
    HomeworkSubmission,
    ResultPublication,
    TermResult,
)
from app.models.core import SchoolProfile, User
from app.models.enums import BehaviourType, PaymentMethod, PaymentStatus
from app.models.finance import Invoice, Payment
from app.models.school import Term
from app.models.students import BehaviourLog, Student, StudentAttendance
from app.routers.academics import homework_out, submit_homework_for
from app.routers.fees import build_invoice_pdf, build_receipt_pdf, invoice_out
from app.services import attendance as attendance_service
from app.services import fees as fee_service
from app.services import results as result_service
from app.services.access import assert_portal_access, portal_student_ids
from app.services.payment_gateway import get_gateway
from app.services.pdf import report_card_pdf

router = APIRouter(prefix="/portal", tags=["Parent & student portal"])


def child_summary(student: Student) -> dict:
    return {
        "id": student.id,
        "index_number": student.index_number,
        "name": student.full_name,
        "section_id": student.section_id,
        "section": student.section.full_name if student.section else None,
        "status": student.status,
        "has_photo": bool(student.photo_path),
    }


@router.get("/children")
def children(user: User = Depends(require_portal_user), db: Session = Depends(get_db)):
    ids = portal_student_ids(db, user)
    if not ids:
        return []
    rows = db.scalars(
        select(Student).where(Student.id.in_(ids)).order_by(Student.first_name)
    ).unique()
    return [child_summary(s) for s in rows]


@router.get("/children/{student_id}/results")
def results_list(
    student_id: int, user: User = Depends(require_portal_user), db: Session = Depends(get_db)
):
    assert_portal_access(db, user, student_id)
    rows = db.execute(
        select(TermResult, Term)
        .join(Term, Term.id == TermResult.term_id)
        .join(
            ResultPublication,
            (ResultPublication.term_id == TermResult.term_id)
            & (ResultPublication.section_id == TermResult.section_id),
        )
        .where(TermResult.student_id == student_id)
        .order_by(Term.start_date.desc())
    ).all()
    return [
        {
            "term_id": term.id,
            "term": term.name,
            "average_score": r.average_score,
            "position": r.position,
            "class_size": r.class_size,
        }
        for r, term in rows
    ]


def published_card(db: Session, student_id: int, term_id: int) -> dict:
    result = db.scalar(
        select(TermResult).where(TermResult.student_id == student_id, TermResult.term_id == term_id)
    )
    if result is None or not result_service.is_published(db, term_id, result.section_id):
        raise NotFoundError("Report card is not available")
    return result_service.build_report_card(db, student_id, term_id)


@router.get("/children/{student_id}/report-card")
def report_card(
    student_id: int,
    term_id: int,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    return published_card(db, student_id, term_id)


@router.get("/children/{student_id}/report-card/pdf")
def report_card_file(
    student_id: int,
    term_id: int,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    card = published_card(db, student_id, term_id)
    return Response(
        report_card_pdf(card, db.get(SchoolProfile, 1)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="report-card-{term_id}.pdf"'},
    )


@router.get("/children/{student_id}/attendance")
def attendance(
    student_id: int,
    start: date,
    end: date,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    if end < start:
        raise ValidationFailed("end must not be before start")
    summary = attendance_service.attendance_rate(db, student_id, start, end)
    rows = db.scalars(
        select(StudentAttendance)
        .where(
            StudentAttendance.student_id == student_id, StudentAttendance.date.between(start, end)
        )
        .order_by(StudentAttendance.date.desc())
        .limit(400)
    ).all()
    return {
        **summary,
        "records": [{"date": r.date, "status": r.status, "note": r.note} for r in rows],
    }


@router.get("/children/{student_id}/fees")
def fees(student_id: int, user: User = Depends(require_portal_user), db: Session = Depends(get_db)):
    assert_portal_access(db, user, student_id)
    invoices = db.scalars(
        select(Invoice).where(Invoice.student_id == student_id).order_by(Invoice.id.desc())
    ).all()
    payments = db.scalars(
        select(Payment)
        .where(
            Payment.student_id == student_id,
            Payment.status.in_([PaymentStatus.successful, PaymentStatus.pending]),
        )
        .order_by(Payment.id.desc())
        .limit(100)
    ).all()
    return {
        **fee_service.student_balance(db, student_id),
        "invoices": [invoice_out(i) for i in invoices],
        "payments": [
            {
                "id": p.id,
                "reference": p.reference,
                "receipt_number": p.receipt_number,
                "amount": p.amount,
                "method": p.method,
                "status": p.status,
                "paid_at": p.paid_at,
            }
            for p in payments
        ],
    }


@router.get("/children/{student_id}/invoices/{invoice_id}/pdf")
def bill_file(
    student_id: int,
    invoice_id: int,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    invoice = db.get(Invoice, invoice_id)
    if invoice is None or invoice.student_id != student_id:
        raise NotFoundError("Bill not found")
    return Response(
        build_invoice_pdf(db, invoice),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{invoice.number}.pdf"'},
    )


@router.get("/children/{student_id}/payments/{payment_id}/receipt")
def receipt_file(
    student_id: int,
    payment_id: int,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    payment = db.get(Payment, payment_id)
    if payment is None or payment.student_id != student_id:
        raise NotFoundError("Receipt not found")
    return Response(
        build_receipt_pdf(db, payment),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{payment.receipt_number}.pdf"'},
    )


class PayIn(BaseModel):
    amount: Num = Field(gt=0, le=1_000_000)
    method: PaymentMethod
    phone: str | None = None
    invoice_id: int | None = None


@router.post("/children/{student_id}/pay", status_code=201)
def start_payment(
    student_id: int,
    body: PayIn,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    if body.method == PaymentMethod.cash or body.method == PaymentMethod.cheque:
        raise ValidationFailed("Cash and cheque payments are made at the school bursar")
    if body.method.value.startswith("momo") and not body.phone:
        raise ValidationFailed("A mobile money number is required")
    phone = normalize_phone(body.phone) if body.phone else None
    payment = fee_service.start_online_payment(
        db,
        student_id=student_id,
        amount=body.amount,
        method=body.method,
        payer_phone=phone,
        payer_name=user.full_name,
        invoice_id=body.invoice_id,
        user=user,
    )
    db.commit()
    return {
        "reference": payment.reference,
        "amount": payment.amount,
        "method": payment.method,
        **get_gateway().initiate(payment),
    }


@router.get("/payments/{reference}")
def payment_status(
    reference: str, user: User = Depends(require_portal_user), db: Session = Depends(get_db)
):
    payment = db.scalar(select(Payment).where(Payment.reference == reference))
    if payment is None or payment.student_id not in portal_student_ids(db, user):
        raise NotFoundError("Payment not found")
    return {
        "reference": payment.reference,
        "status": payment.status,
        "receipt_number": payment.receipt_number,
        "amount": payment.amount,
    }


@router.get("/children/{student_id}/homework")
def homework(
    student_id: int, user: User = Depends(require_portal_user), db: Session = Depends(get_db)
):
    student = assert_portal_access(db, user, student_id)
    if student.section_id is None:
        return []
    current = db.scalar(select(Term.id).where(Term.is_current))
    stmt = select(Homework).where(Homework.section_id == student.section_id)
    if current:
        stmt = stmt.where(Homework.term_id == current)
    items = db.scalars(stmt.order_by(Homework.due_date.desc(), Homework.id.desc()).limit(100)).all()
    subs = {
        s.homework_id: s
        for s in db.scalars(
            select(HomeworkSubmission).where(
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.homework_id.in_([h.id for h in items] or [0]),
            )
        )
    }
    out = []
    for hw in items:
        sub = subs.get(hw.id)
        out.append(
            {
                **homework_out(hw),
                "overdue": hw.due_date < today() and sub is None,
                "submission": {
                    "submitted_at": sub.submitted_at,
                    "is_late": sub.is_late,
                    "score": sub.score,
                    "feedback": sub.feedback,
                }
                if sub
                else None,
            }
        )
    return out


@router.post("/children/{student_id}/homework/{homework_id}/submit", status_code=201)
async def submit_homework(
    student_id: int,
    homework_id: int,
    text: str | None = Form(None, max_length=10000),
    file: UploadFile | None = File(None),
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    student = assert_portal_access(db, user, student_id)
    submission = await submit_homework_for(db, homework_id, student, text, file)
    db.commit()
    return {"submitted_at": submission.submitted_at, "is_late": submission.is_late}


@router.get("/children/{student_id}/behaviour")
def behaviour(
    student_id: int,
    kind: BehaviourType | None = None,
    user: User = Depends(require_portal_user),
    db: Session = Depends(get_db),
):
    assert_portal_access(db, user, student_id)
    stmt = select(BehaviourLog).where(BehaviourLog.student_id == student_id)
    if kind:
        stmt = stmt.where(BehaviourLog.kind == kind)
    rows = db.scalars(stmt.order_by(BehaviourLog.incident_date.desc()).limit(100)).all()
    return [
        {
            "date": r.incident_date,
            "kind": r.kind,
            "category": r.category,
            "severity": r.severity,
            "description": r.description,
            "action_taken": r.action_taken,
        }
        for r in rows
    ]
