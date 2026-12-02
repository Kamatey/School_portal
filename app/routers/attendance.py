import hmac
from datetime import date, datetime

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import audit, get_or_404, today
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import ForbiddenError, ValidationFailed
from app.models.core import User
from app.models.enums import AttendanceSource, AttendanceStatus, StudentStatus
from app.models.school import ClassSection
from app.models.students import Student, StudentAttendance
from app.services import attendance as attendance_service
from app.services.access import assert_can_manage_section

router = APIRouter(prefix="/attendance", tags=["Attendance"])


class AttendanceRecord(BaseModel):
    student_id: int
    status: AttendanceStatus
    note: str | None = Field(None, max_length=255)


class MarkIn(BaseModel):
    section_id: int
    date: date
    records: list[AttendanceRecord] = Field(min_length=1, max_length=300)


@router.post("/students")
def mark_students(
    body: MarkIn,
    user: User = Depends(require_permission(perm.ATTENDANCE_WRITE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, ClassSection, body.section_id, "Section")
    assert_can_manage_section(db, user, body.section_id)
    attendance_service.validate_attendance_date(user, body.date)
    result = attendance_service.mark_attendance(
        db, user, body.section_id, body.date, [r.model_dump() for r in body.records]
    )
    audit(db, user, "attendance.mark", "class_section", body.section_id, {"date": str(body.date)})
    db.commit()
    return result


@router.get("/students")
def roster(
    section_id: int,
    date: date | None = None,
    user: User = Depends(require_permission(perm.ATTENDANCE_READ)),
    db: Session = Depends(get_db),
):
    day = date or today()
    students = (
        db.scalars(
            select(Student)
            .where(Student.section_id == section_id, Student.status == StudentStatus.active)
            .order_by(Student.last_name, Student.first_name)
        )
        .unique()
        .all()
    )
    records = {
        a.student_id: a
        for a in db.scalars(
            select(StudentAttendance).where(
                StudentAttendance.section_id == section_id, StudentAttendance.date == day
            )
        )
    }
    return {
        "section_id": section_id,
        "date": day,
        "students": [
            {
                "student_id": s.id,
                "index_number": s.index_number,
                "name": f"{s.first_name} {s.last_name}",
                "status": records[s.id].status if s.id in records else None,
                "source": records[s.id].source if s.id in records else None,
                "note": records[s.id].note if s.id in records else None,
            }
            for s in students
        ],
    }


@router.get("/students/{student_id}/summary")
def student_summary(
    student_id: int,
    start: date,
    end: date,
    _: User = Depends(require_permission(perm.ATTENDANCE_READ)),
    db: Session = Depends(get_db),
):
    if end < start:
        raise ValidationFailed("end must not be before start")
    get_or_404(db, Student, student_id, "Student")
    return attendance_service.attendance_rate(db, student_id, start, end)


class CloseDayIn(BaseModel):
    date: date
    section_ids: list[int] = Field(min_length=1)


@router.post("/close-day")
def close_day(
    body: CloseDayIn,
    user: User = Depends(require_permission(perm.ATTENDANCE_WRITE)),
    db: Session = Depends(get_db),
):
    attendance_service.validate_attendance_date(user, body.date)
    for section_id in body.section_ids:
        get_or_404(db, ClassSection, section_id, "Section")
        assert_can_manage_section(db, user, section_id)
    result = attendance_service.close_day(db, body.section_ids, body.date)
    audit(db, user, "attendance.close_day", "school", None, {"date": str(body.date), **result})
    db.commit()
    return result


class Punch(BaseModel):
    index_number: str
    timestamp: datetime


class BiometricIn(BaseModel):
    punches: list[Punch] = Field(min_length=1, max_length=500)


def verify_device_key(x_device_key: str = Header(default="")) -> None:
    keys = get_settings().biometric_device_keys
    if not x_device_key or not any(hmac.compare_digest(x_device_key, key) for key in keys):
        raise ForbiddenError("Device key is not valid", code="invalid_device_key")


@router.post("/biometric", dependencies=[Depends(verify_device_key)])
def biometric_punches(body: BiometricIn, db: Session = Depends(get_db)):
    indexes = {p.index_number for p in body.punches}
    students = {
        s.index_number: s
        for s in db.scalars(
            select(Student).where(
                Student.index_number.in_(indexes), Student.status == StudentStatus.active
            )
        ).unique()
    }
    results = []
    for punch in sorted(body.punches, key=lambda p: p.timestamp):
        student = students.get(punch.index_number)
        if student is None or student.section_id is None:
            results.append({"index_number": punch.index_number, "result": "unknown_student"})
            continue
        if punch.timestamp.date() > today():
            results.append({"index_number": punch.index_number, "result": "future_timestamp"})
            continue
        outcome = attendance_service.apply_biometric_punch(db, student, punch.timestamp)
        db.flush()
        results.append({"index_number": punch.index_number, "result": outcome})
    db.commit()
    return {"results": results, "source": AttendanceSource.biometric}
