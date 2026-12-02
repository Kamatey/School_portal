from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.academics import SubjectResult, TermResult
from app.models.core import User
from app.models.enums import (
    AttendanceStatus,
    InvoiceStatus,
    PaymentStatus,
    StaffStatus,
    StudentStatus,
)
from app.models.finance import Invoice, Payment
from app.models.hr import StaffProfile
from app.models.school import ClassSection, SchoolClass, Subject
from app.models.students import Student, StudentAttendance

ATTENDING = (AttendanceStatus.present, AttendanceStatus.late, AttendanceStatus.excused)


def pct(part, whole) -> float | None:
    return round(float(part) / float(whole) * 100, 1) if whole else None


def enrollment(db: Session) -> dict:
    rows = db.execute(
        select(SchoolClass.name, SchoolClass.rank, Student.gender, func.count())
        .join(ClassSection, ClassSection.class_id == SchoolClass.id)
        .join(Student, Student.section_id == ClassSection.id)
        .where(Student.status == StudentStatus.active)
        .group_by(SchoolClass.name, SchoolClass.rank, Student.gender)
        .order_by(SchoolClass.rank)
    ).all()
    by_class: dict[str, dict] = {}
    for name, rank, gender, count in rows:
        entry = by_class.setdefault(name, {"class": name, "rank": rank, "male": 0, "female": 0})
        entry[gender.value] = count
    classes = []
    for entry in by_class.values():
        entry["total"] = entry["male"] + entry["female"]
        classes.append(entry)
    status_rows = db.execute(select(Student.status, func.count()).group_by(Student.status)).all()
    return {
        "classes": classes,
        "totals": {
            "male": sum(c["male"] for c in classes),
            "female": sum(c["female"] for c in classes),
            "total": sum(c["total"] for c in classes),
        },
        "by_status": {status.value: count for status, count in status_rows},
    }


def staffing(db: Session) -> dict:
    rows = db.execute(
        select(User.role, StaffProfile.gender, func.count())
        .join(StaffProfile, StaffProfile.user_id == User.id)
        .where(StaffProfile.status != StaffStatus.terminated)
        .group_by(User.role, StaffProfile.gender)
    ).all()
    by_role: dict[str, dict] = {}
    for role, gender, count in rows:
        entry = by_role.setdefault(
            role.value, {"role": role.value, "male": 0, "female": 0, "unspecified": 0}
        )
        entry[gender.value if gender else "unspecified"] += count
    for entry in by_role.values():
        entry["total"] = entry["male"] + entry["female"] + entry["unspecified"]
    teachers = by_role.get("teacher", {}).get("total", 0)
    pupils = db.scalar(
        select(func.count()).select_from(Student).where(Student.status == StudentStatus.active)
    )
    return {
        "by_role": list(by_role.values()),
        "total_staff": sum(e["total"] for e in by_role.values()),
        "active_pupils": pupils,
        "pupil_teacher_ratio": round(pupils / teachers, 1) if teachers else None,
    }


def attendance_by_section(
    db: Session,
    start: date,
    end: date,
    threshold: float | None = None,
    section_id: int | None = None,
) -> dict:
    threshold = threshold if threshold is not None else get_settings().attendance_threshold
    sections_stmt = (
        select(ClassSection)
        .join(SchoolClass, SchoolClass.id == ClassSection.class_id)
        .order_by(SchoolClass.rank, ClassSection.name)
    )
    if section_id:
        sections_stmt = sections_stmt.where(ClassSection.id == section_id)
    sections = db.scalars(sections_stmt).unique().all()
    days_rows = db.execute(
        select(StudentAttendance.section_id, func.count(func.distinct(StudentAttendance.date)))
        .where(StudentAttendance.date.between(start, end))
        .group_by(StudentAttendance.section_id)
    ).all()
    school_days = dict(days_rows)
    present_rows = db.execute(
        select(StudentAttendance.student_id, func.count())
        .where(StudentAttendance.date.between(start, end), StudentAttendance.status.in_(ATTENDING))
        .group_by(StudentAttendance.student_id)
    ).all()
    present = dict(present_rows)
    output = []
    for section in sections:
        days = school_days.get(section.id, 0)
        students = (
            db.scalars(
                select(Student)
                .where(Student.section_id == section.id, Student.status == StudentStatus.active)
                .order_by(Student.last_name, Student.first_name)
            )
            .unique()
            .all()
        )
        below = []
        rates = []
        for student in students:
            rate = pct(min(present.get(student.id, 0), days), days) if days else None
            if rate is not None:
                rates.append(rate)
                if rate < threshold:
                    below.append(
                        {
                            "student_id": student.id,
                            "index_number": student.index_number,
                            "name": student.full_name,
                            "attendance_percentage": rate,
                        }
                    )
        output.append(
            {
                "section_id": section.id,
                "section": section.full_name,
                "students": len(students),
                "school_days": days,
                "average_attendance": round(sum(rates) / len(rates), 1) if rates else None,
                "meets_threshold": bool(rates) and (sum(rates) / len(rates)) >= threshold,
                "students_below_threshold": len(below),
                "below_threshold": below,
            }
        )
    return {"start": start, "end": end, "threshold": threshold, "sections": output}


def attendance_trend(
    db: Session, start: date, end: date, section_id: int | None = None
) -> list[dict]:
    stmt = (
        select(StudentAttendance.date, StudentAttendance.status, func.count())
        .where(StudentAttendance.date.between(start, end))
        .group_by(StudentAttendance.date, StudentAttendance.status)
        .order_by(StudentAttendance.date)
    )
    if section_id:
        stmt = stmt.where(StudentAttendance.section_id == section_id)
    per_day: dict[date, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for day, status, count in db.execute(stmt):
        per_day[day][status.value] += count
    series = []
    for day in sorted(per_day):
        counts = per_day[day]
        total = sum(counts.values())
        attending = sum(counts.get(s.value, 0) for s in ATTENDING)
        series.append(
            {
                "date": day,
                "recorded": total,
                "present": counts.get("present", 0),
                "late": counts.get("late", 0),
                "absent": counts.get("absent", 0),
                "excused": counts.get("excused", 0),
                "attendance_rate": pct(attending, total),
            }
        )
    return series


def top_students(
    db: Session, term_id: int, *, section_id: int | None, class_id: int | None, limit: int
) -> list[dict]:
    stmt = (
        select(TermResult, Student)
        .join(Student, Student.id == TermResult.student_id)
        .where(TermResult.term_id == term_id)
        .order_by(TermResult.average_score.desc(), Student.last_name)
        .limit(limit)
    )
    if section_id:
        stmt = stmt.where(TermResult.section_id == section_id)
    if class_id:
        stmt = stmt.where(
            TermResult.section_id.in_(
                select(ClassSection.id).where(ClassSection.class_id == class_id)
            )
        )
    return [
        {
            "student_id": s.id,
            "index_number": s.index_number,
            "name": s.full_name,
            "section": s.section.full_name if s.section else None,
            "average_score": r.average_score,
            "position_in_class": r.position,
        }
        for r, s in db.execute(stmt).unique()
    ]


def subject_averages(
    db: Session, term_id: int, section_id: int | None, class_id: int | None
) -> list[dict]:
    stmt = (
        select(
            Subject.name,
            func.avg(SubjectResult.total),
            func.count(),
            func.count().filter(SubjectResult.total < 50),
        )
        .join(Subject, Subject.id == SubjectResult.subject_id)
        .join(TermResult, TermResult.id == SubjectResult.term_result_id)
        .where(SubjectResult.term_id == term_id)
        .group_by(Subject.name)
    )
    if section_id:
        stmt = stmt.where(TermResult.section_id == section_id)
    if class_id:
        stmt = stmt.where(
            TermResult.section_id.in_(
                select(ClassSection.id).where(ClassSection.class_id == class_id)
            )
        )
    rows = db.execute(stmt).all()
    averages = [
        {
            "subject": name,
            "average": round(float(avg), 1),
            "students": count,
            "below_50_percent": int(below or 0),
        }
        for name, avg, count, below in rows
    ]
    return sorted(averages, key=lambda item: item["average"])


def class_averages(db: Session, term_id: int) -> list[dict]:
    rows = (
        db.execute(
            select(ClassSection, func.avg(TermResult.average_score), func.count())
            .join(TermResult, TermResult.section_id == ClassSection.id)
            .where(TermResult.term_id == term_id)
            .group_by(ClassSection.id)
        )
        .unique()
        .all()
    )
    result = [
        {"section_id": s.id, "section": s.full_name, "average": round(float(avg), 1), "students": n}
        for s, avg, n in rows
    ]
    return sorted(result, key=lambda item: item["average"], reverse=True)


def monthly_collection(db: Session, start: date, end: date) -> list[dict]:
    month = func.date_trunc("month", Payment.paid_at)
    rows = db.execute(
        select(month, func.sum(Payment.amount), func.count())
        .where(
            Payment.status == PaymentStatus.successful,
            func.date(Payment.paid_at).between(start, end),
        )
        .group_by(month)
        .order_by(month)
    ).all()
    return [
        {"month": m.strftime("%Y-%m"), "collected": Decimal(total), "payments": count}
        for m, total, count in rows
    ]


def collection_by_method(db: Session, start: date, end: date) -> list[dict]:
    rows = db.execute(
        select(Payment.method, func.sum(Payment.amount), func.count())
        .where(
            Payment.status == PaymentStatus.successful,
            func.date(Payment.paid_at).between(start, end),
        )
        .group_by(Payment.method)
        .order_by(func.sum(Payment.amount).desc())
    ).all()
    return [{"method": m.value, "collected": Decimal(t), "payments": c} for m, t, c in rows]


def collection_by_class(db: Session, term_id: int) -> list[dict]:
    rows = db.execute(
        select(
            SchoolClass.name,
            SchoolClass.rank,
            func.sum(Invoice.total),
            func.sum(Invoice.amount_paid),
            func.count(),
        )
        .join(Student, Student.id == Invoice.student_id)
        .join(ClassSection, ClassSection.id == Student.section_id)
        .join(SchoolClass, SchoolClass.id == ClassSection.class_id)
        .where(Invoice.term_id == term_id, Invoice.status != InvoiceStatus.void)
        .group_by(SchoolClass.name, SchoolClass.rank)
        .order_by(SchoolClass.rank)
    ).all()
    return [
        {
            "class": name,
            "billed": Decimal(billed),
            "collected": Decimal(paid),
            "outstanding": Decimal(billed) - Decimal(paid),
            "collection_rate": pct(paid, billed),
            "invoices": count,
        }
        for name, _, billed, paid, count in rows
    ]
