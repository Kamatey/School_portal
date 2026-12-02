import csv
import io
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Response
from openpyxl import Workbook
from openpyxl.styles import Font
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import get_or_404
from app.core.database import get_db
from app.core.deps import has_permission, require_permission
from app.core.errors import ForbiddenError, NotFoundError, ValidationFailed
from app.models.core import SchoolProfile, User
from app.models.enums import PaymentStatus, StudentStatus
from app.models.finance import Payment
from app.models.hr import StaffProfile
from app.models.school import Term
from app.models.students import Student
from app.services import analytics as analytics_service
from app.services import fees as fee_service
from app.services import results as result_service
from app.services.pdf import table_pdf

router = APIRouter(prefix="/analytics", tags=["Reports & analytics"])
exports = APIRouter(prefix="/exports", tags=["Data export"])

READ = perm.ANALYTICS_READ


def check_range(start: date, end: date) -> None:
    if end < start:
        raise ValidationFailed("end must not be before start")
    if (end - start).days > 400:
        raise ValidationFailed("Choose a period of at most 400 days")


@router.get("/ges/enrollment")
def ges_enrollment(_: User = Depends(require_permission(READ)), db: Session = Depends(get_db)):
    return analytics_service.enrollment(db)


@router.get("/ges/staffing")
def ges_staffing(_: User = Depends(require_permission(READ)), db: Session = Depends(get_db)):
    return analytics_service.staffing(db)


@router.get("/ges/attendance")
def ges_attendance(
    start: date,
    end: date,
    threshold: float | None = Query(None, ge=0, le=100),
    section_id: int | None = None,
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    check_range(start, end)
    return analytics_service.attendance_by_section(db, start, end, threshold, section_id)


@router.get("/attendance/trend")
def attendance_trend(
    start: date,
    end: date,
    section_id: int | None = None,
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    check_range(start, end)
    return {"series": analytics_service.attendance_trend(db, start, end, section_id)}


@router.get("/performance/top-students")
def top_students(
    term_id: int,
    section_id: int | None = None,
    class_id: int | None = None,
    limit: int = Query(10, ge=1, le=100),
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Term, term_id, "Term")
    return analytics_service.top_students(
        db, term_id, section_id=section_id, class_id=class_id, limit=limit
    )


@router.get("/performance/subjects")
def subject_performance(
    term_id: int,
    section_id: int | None = None,
    class_id: int | None = None,
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Term, term_id, "Term")
    averages = analytics_service.subject_averages(db, term_id, section_id, class_id)
    return {"weakest_first": averages, "weak_subjects": averages[:3]}


@router.get("/performance/class-averages")
def class_averages(
    term_id: int,
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Term, term_id, "Term")
    return analytics_service.class_averages(db, term_id)


@router.get("/finance/collection")
def collection(
    start: date,
    end: date,
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    check_range(start, end)
    return {
        "monthly": analytics_service.monthly_collection(db, start, end),
        "by_method": analytics_service.collection_by_method(db, start, end),
    }


@router.get("/finance/by-class")
def collection_by_class(
    term_id: int,
    _: User = Depends(require_permission(READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Term, term_id, "Term")
    return analytics_service.collection_by_class(db, term_id)


Dataset = tuple[str, list[str], list[list]]


def students_dataset(db: Session, **_) -> Dataset:
    rows = db.scalars(
        select(Student).where(Student.status == StudentStatus.active).order_by(Student.last_name)
    ).unique()
    return (
        "Students",
        [
            "Index number",
            "Last name",
            "First name",
            "Gender",
            "Date of birth",
            "Class",
            "Boarding",
            "Admitted",
        ],
        [
            [
                s.index_number,
                s.last_name,
                s.first_name,
                s.gender.value,
                s.date_of_birth.isoformat(),
                s.section.full_name if s.section else "",
                s.boarding_status.value,
                s.admission_date.isoformat(),
            ]
            for s in rows
        ],
    )


def staff_dataset(db: Session, **_) -> Dataset:
    rows = db.scalars(select(StaffProfile).order_by(StaffProfile.staff_number)).unique()
    return (
        "Staff",
        ["Staff no", "Name", "Role", "Position", "Phone", "Status", "Employed"],
        [
            [
                p.staff_number,
                p.user.full_name,
                p.user.role.value,
                p.position,
                p.user.phone or "",
                p.status.value,
                p.employment_date.isoformat(),
            ]
            for p in rows
        ],
    )


def payments_dataset(
    db: Session, start: date | None = None, end: date | None = None, **_
) -> Dataset:
    stmt = (
        select(Payment, Student)
        .join(Student, Student.id == Payment.student_id)
        .where(Payment.status == PaymentStatus.successful)
        .order_by(Payment.paid_at)
    )
    if start:
        stmt = stmt.where(func.date(Payment.paid_at) >= start)
    if end:
        stmt = stmt.where(func.date(Payment.paid_at) <= end)
    return (
        "Payments",
        ["Receipt", "Date", "Student", "Index number", "Method", "Amount"],
        [
            [
                p.receipt_number,
                p.paid_at.strftime("%Y-%m-%d %H:%M") if p.paid_at else "",
                s.full_name,
                s.index_number,
                p.method.value,
                float(p.amount),
            ]
            for p, s in db.execute(stmt).unique()
        ],
    )


def defaulters_dataset(db: Session, term_id: int | None = None, **_) -> Dataset:
    rows = fee_service.defaulters(db, term_id=term_id)
    return (
        "Fee defaulters",
        [
            "Index number",
            "Name",
            "Class",
            "Balance (GHS)",
            "Oldest due",
            "Days overdue",
            "Guardian phones",
        ],
        [
            [
                r["index_number"],
                r["name"],
                r["section"] or "",
                float(r["balance"]),
                r["oldest_due_date"].isoformat(),
                r["days_overdue"],
                ", ".join(r["guardian_phones"]),
            ]
            for r in rows
        ],
    )


def broadsheet_dataset(
    db: Session, term_id: int | None = None, section_id: int | None = None, **_
) -> Dataset:
    if not term_id or not section_id:
        raise ValidationFailed("term_id and section_id are required for the broadsheet")
    sheet = result_service.build_broadsheet(db, term_id, section_id)
    headers = (
        ["Position", "Index number", "Name"]
        + [s["name"] for s in sheet["subjects"]]
        + [
            "Total",
            "Average",
        ]
    )
    rows = [
        [r["position"], r["index_number"], r["name"]]
        + [float(v) if v is not None else "" for v in r["scores"]]
        + [float(r["total"]), float(r["average"])]
        for r in sheet["rows"]
    ]
    return f"Broadsheet {sheet['section']} {sheet['term']} {sheet['academic_year']}", headers, rows


def enrollment_dataset(db: Session, **_) -> Dataset:
    data = analytics_service.enrollment(db)
    return (
        "Enrollment by class",
        ["Class", "Male", "Female", "Total"],
        [[c["class"], c["male"], c["female"], c["total"]] for c in data["classes"]],
    )


def attendance_dataset(
    db: Session, start: date | None = None, end: date | None = None, **_
) -> Dataset:
    if not start or not end:
        raise ValidationFailed("start and end are required for the attendance report")
    check_range(start, end)
    data = analytics_service.attendance_by_section(db, start, end)
    return (
        f"Attendance {start} to {end} (GES threshold {data['threshold']}%)",
        [
            "Class",
            "Pupils",
            "School days",
            "Average %",
            "Meets threshold",
            "Pupils below threshold",
        ],
        [
            [
                s["section"],
                s["students"],
                s["school_days"],
                s["average_attendance"] if s["average_attendance"] is not None else "",
                "Yes" if s["meets_threshold"] else "No",
                s["students_below_threshold"],
            ]
            for s in data["sections"]
        ],
    )


DATASETS = {
    "students": (perm.STUDENTS_READ, students_dataset),
    "staff": (perm.HR_READ, staff_dataset),
    "payments": (perm.FEES_READ, payments_dataset),
    "defaulters": (perm.FEES_READ, defaulters_dataset),
    "broadsheet": (perm.RESULTS_READ, broadsheet_dataset),
    "enrollment": (perm.ANALYTICS_READ, enrollment_dataset),
    "attendance": (perm.ANALYTICS_READ, attendance_dataset),
}


def safe_cell(value):
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_xlsx(title: str, headers: list[str], rows: list[list]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title[:31].replace("/", "-").replace("\\", "-")
    sheet.append([safe_cell(h) for h in headers])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        sheet.append([safe_cell(v) for v in row])
    for index, header in enumerate(headers, start=1):
        width = max([len(str(header))] + [len(str(r[index - 1])) for r in rows[:200]]) + 2
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = min(
            width, 50
        )
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def to_csv(headers: list[str], rows: list[list]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([safe_cell(h) for h in headers])
    for row in rows:
        writer.writerow([safe_cell(v) for v in row])
    return buffer.getvalue().encode("utf-8-sig")


FORMATS = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
    "csv": "text/csv",
}


@exports.get("/{dataset}.{fmt}")
def export_dataset(
    dataset: str,
    fmt: str,
    start: date | None = None,
    end: date | None = None,
    term_id: int | None = None,
    section_id: int | None = None,
    user: User = Depends(require_permission(perm.EXPORT_DATA)),
    db: Session = Depends(get_db),
):
    if dataset not in DATASETS:
        raise NotFoundError(f"Unknown dataset. Choose from: {', '.join(sorted(DATASETS))}")
    if fmt not in FORMATS:
        raise NotFoundError("Format must be xlsx, pdf or csv")
    needed, builder = DATASETS[dataset]
    if not has_permission(db, user, needed):
        raise ForbiddenError(f"Missing permission: {needed}")
    title, headers, rows = builder(db, start=start, end=end, term_id=term_id, section_id=section_id)
    if fmt == "xlsx":
        body = to_xlsx(title, headers, rows)
    elif fmt == "csv":
        body = to_csv(headers, rows)
    else:
        profile = db.get(SchoolProfile, 1)
        subtitle = profile.name if profile else None
        body = table_pdf(title, headers, [[_pdf_value(v) for v in r] for r in rows], subtitle)
    return Response(
        body,
        media_type=FORMATS[fmt],
        headers={"Content-Disposition": f'attachment; filename="{dataset}.{fmt}"'},
    )


def _pdf_value(value):
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, Decimal):
        return f"{value:,.2f}"
    return value
