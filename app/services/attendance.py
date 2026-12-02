from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.common import today
from app.core.config import get_settings
from app.core.errors import ValidationFailed
from app.models.core import User
from app.models.enums import AttendanceSource, AttendanceStatus, Role, StudentStatus
from app.models.students import Student, StudentAttendance, StudentGuardian
from app.services.notifications import queue_sms

PRESENT_LIKE = (AttendanceStatus.present, AttendanceStatus.late)
BACKFILL_DAYS_FOR_TEACHERS = 7


def parse_clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def notify_absence(db: Session, student: Student, day: date) -> None:
    links = db.scalars(
        select(StudentGuardian).where(StudentGuardian.student_id == student.id)
    ).all()
    primary = [link for link in links if link.is_primary] or links
    for link in primary:
        queue_sms(
            db,
            link.guardian.phone,
            f"Dear parent, {student.first_name} {student.last_name} was marked absent from school "
            f"on {day:%d %b %Y}. Please contact the school if this is unexpected.",
            category="absence",
            user_id=link.guardian.user_id,
        )


def validate_attendance_date(user: User, day: date) -> None:
    current = today()
    if day > current:
        raise ValidationFailed("Attendance cannot be marked for a future date")
    if user.role == Role.teacher and (current - day).days > BACKFILL_DAYS_FOR_TEACHERS:
        raise ValidationFailed(
            f"Teachers can only edit attendance from the last {BACKFILL_DAYS_FOR_TEACHERS} days"
        )


def mark_attendance(
    db: Session,
    user: User | None,
    section_id: int,
    day: date,
    records: list[dict],
    source: AttendanceSource = AttendanceSource.manual,
) -> dict:
    student_ids = [r["student_id"] for r in records]
    if len(set(student_ids)) != len(student_ids):
        raise ValidationFailed("A student appears more than once in the attendance list")
    students = {
        s.id: s
        for s in db.scalars(
            select(Student).where(
                Student.id.in_(student_ids),
                Student.section_id == section_id,
                Student.status == StudentStatus.active,
            )
        ).unique()
    }
    missing = set(student_ids) - set(students)
    if missing:
        raise ValidationFailed(
            f"Students not active in this section: {sorted(missing)}", code="invalid_students"
        )
    existing = {
        a.student_id: a
        for a in db.scalars(
            select(StudentAttendance).where(
                StudentAttendance.date == day, StudentAttendance.student_id.in_(student_ids)
            )
        )
    }
    created = updated = notified = 0
    for record in records:
        student = students[record["student_id"]]
        status = record["status"]
        row = existing.get(student.id)
        if row is None:
            row = StudentAttendance(
                student_id=student.id,
                section_id=section_id,
                date=day,
                status=status,
                source=source,
                note=record.get("note"),
                marked_by=user.id if user else None,
            )
            db.add(row)
            created += 1
        else:
            row.status = status
            row.source = source
            row.section_id = section_id
            row.note = record.get("note")
            row.marked_by = user.id if user else None
            updated += 1
        if status == AttendanceStatus.absent and not row.absence_notified:
            notify_absence(db, student, day)
            row.absence_notified = True
            notified += 1
    db.flush()
    return {"created": created, "updated": updated, "absence_notifications": notified}


def close_day(db: Session, section_ids: list[int], day: date) -> dict:
    marked = 0
    notified = 0
    for section_id in section_ids:
        active = {
            s.id: s
            for s in db.scalars(
                select(Student).where(
                    Student.section_id == section_id, Student.status == StudentStatus.active
                )
            ).unique()
        }
        recorded = set(
            db.scalars(
                select(StudentAttendance.student_id).where(
                    StudentAttendance.date == day, StudentAttendance.section_id == section_id
                )
            )
        )
        for student_id, student in active.items():
            if student_id in recorded:
                continue
            db.add(
                StudentAttendance(
                    student_id=student_id,
                    section_id=section_id,
                    date=day,
                    status=AttendanceStatus.absent,
                    source=AttendanceSource.biometric,
                    absence_notified=True,
                )
            )
            notify_absence(db, student, day)
            marked += 1
            notified += 1
    db.flush()
    return {"marked_absent": marked, "absence_notifications": notified}


def apply_biometric_punch(db: Session, student: Student, moment: datetime) -> str:
    day = moment.date()
    start = parse_clock(get_settings().school_start_time)
    status = AttendanceStatus.late if moment.time() > start else AttendanceStatus.present
    row = db.scalar(
        select(StudentAttendance).where(
            StudentAttendance.student_id == student.id, StudentAttendance.date == day
        )
    )
    if row is None:
        db.add(
            StudentAttendance(
                student_id=student.id,
                section_id=student.section_id,
                date=day,
                status=status,
                source=AttendanceSource.biometric,
            )
        )
        return status.value
    if row.status in PRESENT_LIKE and row.source == AttendanceSource.biometric:
        return "duplicate"
    row.status = status
    row.source = AttendanceSource.biometric
    return status.value


def attendance_rate(db: Session, student_id: int, start: date, end: date) -> dict:
    rows = db.execute(
        select(StudentAttendance.status, func.count())
        .where(
            StudentAttendance.student_id == student_id,
            StudentAttendance.date.between(start, end),
        )
        .group_by(StudentAttendance.status)
    ).all()
    counts = {status.value: count for status, count in rows}
    total = sum(counts.values())
    present = counts.get("present", 0) + counts.get("late", 0) + counts.get("excused", 0)
    percentage = round(present / total * 100, 1) if total else None
    return {"days_recorded": total, "counts": counts, "attendance_percentage": percentage}


def date_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]
