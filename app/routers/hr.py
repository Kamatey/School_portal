import math
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import Num, ORMModel, audit, get_or_404, next_counter, today
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import permissions_for, require_permission, require_staff
from app.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationFailed,
)
from app.core.security import generate_temporary_password, utcnow
from app.models.core import SchoolProfile, User
from app.models.enums import (
    Gender,
    LeaveStatus,
    LeaveType,
    PayrollStatus,
    Role,
    StaffStatus,
)
from app.models.hr import (
    Appraisal,
    LeaveRequest,
    PayrollRun,
    Payslip,
    PerformanceLog,
    StaffAttendance,
    StaffProfile,
    TeachingAssignment,
)
from app.models.school import AcademicYear, ClassSection, Subject, Term
from app.services import auth as auth_service
from app.services import payroll as payroll_service
from app.services.access import staff_id_for
from app.services.attendance import parse_clock
from app.services.pdf import payslip_pdf

hr = APIRouter(prefix="/hr", tags=["HR & staff"])
payroll = APIRouter(prefix="/payroll", tags=["Payroll"])

STAFF_CREATABLE_ROLES = {Role.teacher, Role.accountant, Role.headmaster, Role.director}


class StaffIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    phone: str
    email: str | None = None
    role: Role = Role.teacher
    gender: Gender | None = None
    date_of_birth: date | None = None
    position: str = Field(min_length=2, max_length=120)
    department: str | None = None
    employment_date: date
    contract_type: str | None = None
    base_salary: Num = Field(default=Decimal("0"), ge=0)
    allowances: Num = Field(default=Decimal("0"), ge=0)
    other_deductions: Num = Field(default=Decimal("0"), ge=0)
    ssnit_number: str | None = None
    tin: str | None = None
    bank_name: str | None = None
    bank_account: str | None = None
    qualification: str | None = None
    address: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None


class StaffPatch(BaseModel):
    position: str | None = None
    department: str | None = None
    contract_type: str | None = None
    status: StaffStatus | None = None
    base_salary: Num | None = Field(None, ge=0)
    allowances: Num | None = Field(None, ge=0)
    other_deductions: Num | None = Field(None, ge=0)
    ssnit_number: str | None = None
    tin: str | None = None
    bank_name: str | None = None
    bank_account: str | None = None
    qualification: str | None = None
    address: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None


def staff_out(profile: StaffProfile, include_pay: bool) -> dict:
    data = {
        "id": profile.id,
        "user_id": profile.user_id,
        "staff_number": profile.staff_number,
        "full_name": profile.user.full_name,
        "phone": profile.user.phone,
        "email": profile.user.email,
        "role": profile.user.role,
        "gender": profile.gender,
        "date_of_birth": profile.date_of_birth,
        "position": profile.position,
        "department": profile.department,
        "employment_date": profile.employment_date,
        "contract_type": profile.contract_type,
        "status": profile.status,
        "qualification": profile.qualification,
        "address": profile.address,
        "emergency_contact_name": profile.emergency_contact_name,
        "emergency_contact_phone": profile.emergency_contact_phone,
    }
    if include_pay:
        data.update(
            {
                "base_salary": profile.base_salary,
                "allowances": profile.allowances,
                "other_deductions": profile.other_deductions,
                "ssnit_number": profile.ssnit_number,
                "tin": profile.tin,
                "bank_name": profile.bank_name,
                "bank_account": profile.bank_account,
            }
        )
    return data


def _granted(db: Session, user: User) -> set[str]:
    if user.role == Role.director:
        return set(perm.ALL_PERMISSIONS)
    return permissions_for(db, user.role)


def can_see_pay(db: Session, user: User) -> bool:
    granted = _granted(db, user)
    return perm.HR_MANAGE in granted or perm.PAYROLL_MANAGE in granted


@hr.post("/staff", status_code=201)
def create_staff(
    body: StaffIn,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    if body.role not in STAFF_CREATABLE_ROLES:
        raise ValidationFailed("Staff role must be teacher, accountant, headmaster or director")
    if body.role in (Role.director, Role.headmaster) and user.role != Role.director:
        raise ForbiddenError("Only the director can create director and headmaster accounts")
    temporary = generate_temporary_password()
    account = auth_service.create_user(
        db,
        full_name=body.full_name,
        role=body.role,
        password=temporary,
        phone=body.phone,
        email=body.email,
        must_change_password=True,
        validate_strength=False,
    )
    sequence = next_counter(db, "staff-number")
    data = body.model_dump(exclude={"full_name", "phone", "email", "role"})
    profile = StaffProfile(user_id=account.id, staff_number=f"STF{sequence:04d}", **data)
    db.add(profile)
    audit(db, user, "staff.create", "staff_profile", account.id)
    db.commit()
    db.refresh(profile)
    return {"staff": staff_out(profile, True), "temporary_password": temporary}


@hr.get("/staff")
def list_staff(
    status: StaffStatus | None = StaffStatus.active,
    role: Role | None = None,
    q: str | None = None,
    user: User = Depends(require_permission(perm.HR_READ)),
    db: Session = Depends(get_db),
):
    stmt = select(StaffProfile).join(User, User.id == StaffProfile.user_id).order_by(User.full_name)
    if status:
        stmt = stmt.where(StaffProfile.status == status)
    if role:
        stmt = stmt.where(User.role == role)
    if q:
        stmt = stmt.where(
            User.full_name.ilike(f"%{q}%") | StaffProfile.staff_number.ilike(f"%{q}%")
        )
    include_pay = can_see_pay(db, user)
    return [staff_out(p, include_pay) for p in db.scalars(stmt.limit(500)).unique()]


@hr.get("/staff/{staff_id}")
def read_staff(
    staff_id: int,
    user: User = Depends(require_permission(perm.HR_READ)),
    db: Session = Depends(get_db),
):
    return staff_out(get_or_404(db, StaffProfile, staff_id, "Staff member"), can_see_pay(db, user))


@hr.patch("/staff/{staff_id}")
def update_staff(
    staff_id: int,
    body: StaffPatch,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    profile = get_or_404(db, StaffProfile, staff_id, "Staff member")
    data = body.model_dump(exclude_unset=True)
    for key, value in data.items():
        setattr(profile, key, value)
    if data.get("status") == StaffStatus.terminated:
        profile.user.is_active = False
        auth_service.revoke_all_tokens(db, profile.user_id)
    elif data.get("status") in (StaffStatus.active, StaffStatus.on_leave):
        profile.user.is_active = True
    audit(db, user, "staff.update", "staff_profile", staff_id, {"fields": list(data)})
    db.commit()
    return staff_out(profile, True)


def own_profile(db: Session, user: User) -> StaffProfile:
    profile = db.scalar(select(StaffProfile).where(StaffProfile.user_id == user.id))
    if profile is None:
        raise NotFoundError("You do not have a staff profile")
    return profile


def distance_metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(d_lambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


class ClockIn(BaseModel):
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)
    note: str | None = Field(None, max_length=255)


def check_geofence(db: Session, body: ClockIn) -> None:
    profile = db.get(SchoolProfile, 1)
    if not profile or profile.latitude is None or profile.longitude is None:
        return
    if body.latitude is None or body.longitude is None:
        raise ValidationFailed("Location is required to clock in", code="location_required")
    away = distance_metres(profile.latitude, profile.longitude, body.latitude, body.longitude)
    if away > profile.geofence_radius_m:
        raise ForbiddenError(
            f"You are {int(away)} m from the school. "
            f"Move within {profile.geofence_radius_m} m to clock in",
            code="outside_geofence",
        )


@hr.post("/attendance/clock-in", status_code=201)
def clock_in(
    body: ClockIn,
    user: User = Depends(require_staff),
    db: Session = Depends(get_db),
):
    profile = own_profile(db, user)
    check_geofence(db, body)
    now = utcnow()
    existing = db.scalar(
        select(StaffAttendance).where(
            StaffAttendance.staff_id == profile.id, StaffAttendance.date == now.date()
        )
    )
    if existing is not None:
        raise ConflictError("You have already clocked in today", code="already_clocked_in")
    late = now.time().replace(tzinfo=None) > parse_clock(get_settings().staff_start_time)
    row = StaffAttendance(
        staff_id=profile.id,
        date=now.date(),
        clock_in=now.time().replace(microsecond=0, tzinfo=None),
        is_late=late,
        latitude=body.latitude,
        longitude=body.longitude,
        note=body.note,
    )
    db.add(row)
    db.commit()
    return {"date": row.date, "clock_in": row.clock_in, "is_late": late}


@hr.post("/attendance/clock-out")
def clock_out(
    body: ClockIn,
    user: User = Depends(require_staff),
    db: Session = Depends(get_db),
):
    profile = own_profile(db, user)
    check_geofence(db, body)
    now = utcnow()
    row = db.scalar(
        select(StaffAttendance).where(
            StaffAttendance.staff_id == profile.id, StaffAttendance.date == now.date()
        )
    )
    if row is None:
        raise ConflictError("You have not clocked in today", code="not_clocked_in")
    if row.clock_out is not None:
        raise ConflictError("You have already clocked out today", code="already_clocked_out")
    row.clock_out = now.time().replace(microsecond=0, tzinfo=None)
    db.commit()
    return {"date": row.date, "clock_in": row.clock_in, "clock_out": row.clock_out}


@hr.get("/attendance")
def staff_attendance(
    start: date,
    end: date,
    staff_id: int | None = None,
    user: User = Depends(require_permission(perm.HR_READ)),
    db: Session = Depends(get_db),
):
    if end < start:
        raise ValidationFailed("end must not be before start")
    stmt = (
        select(StaffAttendance, User.full_name)
        .join(StaffProfile, StaffProfile.id == StaffAttendance.staff_id)
        .join(User, User.id == StaffProfile.user_id)
        .where(StaffAttendance.date.between(start, end))
        .order_by(StaffAttendance.date.desc(), User.full_name)
    )
    if staff_id:
        stmt = stmt.where(StaffAttendance.staff_id == staff_id)
    rows = db.execute(stmt.limit(2000)).all()
    return [
        {
            "staff_id": r.staff_id,
            "name": name,
            "date": r.date,
            "clock_in": r.clock_in,
            "clock_out": r.clock_out,
            "is_late": r.is_late,
        }
        for r, name in rows
    ]


@hr.get("/attendance/me")
def my_attendance(
    start: date,
    end: date,
    user: User = Depends(require_staff),
    db: Session = Depends(get_db),
):
    profile = own_profile(db, user)
    rows = db.scalars(
        select(StaffAttendance)
        .where(StaffAttendance.staff_id == profile.id, StaffAttendance.date.between(start, end))
        .order_by(StaffAttendance.date.desc())
    ).all()
    return [
        {"date": r.date, "clock_in": r.clock_in, "clock_out": r.clock_out, "is_late": r.is_late}
        for r in rows
    ]


def weekdays(start: date, end: date) -> int:
    days = 0
    day = start
    while day <= end:
        if day.weekday() < 5:
            days += 1
        day += timedelta(days=1)
    return days


class LeaveIn(BaseModel):
    leave_type: LeaveType
    start_date: date
    end_date: date
    reason: str | None = Field(None, max_length=1000)

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        return self


class LeaveOut(ORMModel):
    id: int
    staff_id: int
    leave_type: LeaveType
    start_date: date
    end_date: date
    days: int
    reason: str | None
    status: LeaveStatus
    decision_note: str | None


def leave_used(db: Session, staff_id: int, year: int, leave_type: LeaveType) -> int:
    return (
        db.scalar(
            select(func.coalesce(func.sum(LeaveRequest.days), 0)).where(
                LeaveRequest.staff_id == staff_id,
                LeaveRequest.leave_type == leave_type,
                LeaveRequest.status.in_([LeaveStatus.approved, LeaveStatus.pending]),
                func.extract("year", LeaveRequest.start_date) == year,
            )
        )
        or 0
    )


@hr.post("/leave", response_model=LeaveOut, status_code=201)
def request_leave(
    body: LeaveIn,
    user: User = Depends(require_staff),
    db: Session = Depends(get_db),
):
    profile = own_profile(db, user)
    days = weekdays(body.start_date, body.end_date)
    if days == 0:
        raise ValidationFailed("The selected dates have no working days")
    if body.start_date.year != body.end_date.year:
        raise ValidationFailed("Split leave that crosses a year end into two requests")
    clash = db.scalar(
        select(LeaveRequest.id).where(
            LeaveRequest.staff_id == profile.id,
            LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
            LeaveRequest.start_date <= body.end_date,
            LeaveRequest.end_date >= body.start_date,
        )
    )
    if clash:
        raise ConflictError(
            "You already have leave covering some of these dates", code="leave_overlap"
        )
    if body.leave_type == LeaveType.annual:
        used = leave_used(db, profile.id, body.start_date.year, LeaveType.annual)
        entitlement = get_settings().annual_leave_days
        if used + days > entitlement:
            raise ConflictError(
                f"Only {max(entitlement - used, 0)} annual leave days remain; you asked for {days}",
                code="insufficient_leave",
            )
    leave = LeaveRequest(staff_id=profile.id, days=days, **body.model_dump())
    db.add(leave)
    db.commit()
    return leave


@hr.get("/leave", response_model=list[LeaveOut])
def list_leave(
    status: LeaveStatus | None = None,
    mine: bool = False,
    user: User = Depends(require_staff),
    db: Session = Depends(get_db),
):
    stmt = select(LeaveRequest).order_by(LeaveRequest.id.desc())
    can_review = can_see_pay(db, user) or perm.HR_READ in _granted(db, user)
    if mine or not can_review:
        stmt = stmt.where(LeaveRequest.staff_id == own_profile(db, user).id)
    if status:
        stmt = stmt.where(LeaveRequest.status == status)
    return db.scalars(stmt.limit(300)).all()


@hr.get("/leave/balance")
def leave_balance(
    year: int | None = None,
    staff_id: int | None = None,
    user: User = Depends(require_staff),
    db: Session = Depends(get_db),
):
    own = own_profile(db, user)
    target = own.id
    if staff_id and staff_id != own.id:
        if perm.HR_READ not in _granted(db, user):
            raise ForbiddenError("You can only view your own leave balance")
        target = staff_id
    year = year or today().year
    used = leave_used(db, target, year, LeaveType.annual)
    entitlement = get_settings().annual_leave_days
    return {
        "staff_id": target,
        "year": year,
        "annual_entitlement": entitlement,
        "annual_used_or_pending": used,
        "annual_remaining": max(entitlement - used, 0),
    }


class DecisionIn(BaseModel):
    approve: bool
    note: str | None = Field(None, max_length=255)


@hr.post("/leave/{leave_id}/decide", response_model=LeaveOut)
def decide_leave(
    leave_id: int,
    body: DecisionIn,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    leave = db.scalar(select(LeaveRequest).where(LeaveRequest.id == leave_id).with_for_update())
    if leave is None:
        raise NotFoundError("Leave request not found")
    if leave.status != LeaveStatus.pending:
        raise ConflictError(f"Leave is already {leave.status.value}", code="already_decided")
    leave.status = LeaveStatus.approved if body.approve else LeaveStatus.rejected
    leave.decided_by = user.id
    leave.decision_note = body.note
    leave.decided_at = utcnow()
    audit(db, user, "leave.decide", "leave_request", leave_id, {"approved": body.approve})
    db.commit()
    return leave


@hr.post("/leave/{leave_id}/cancel", response_model=LeaveOut)
def cancel_leave(leave_id: int, user: User = Depends(require_staff), db: Session = Depends(get_db)):
    leave = get_or_404(db, LeaveRequest, leave_id, "Leave request")
    if leave.staff_id != own_profile(db, user).id:
        raise NotFoundError("Leave request not found")
    if leave.status not in (LeaveStatus.pending, LeaveStatus.approved):
        raise ConflictError("This leave can no longer be cancelled")
    if leave.start_date <= today() and leave.status == LeaveStatus.approved:
        raise ConflictError("Leave that has started cannot be cancelled")
    leave.status = LeaveStatus.cancelled
    db.commit()
    return leave


class AppraisalIn(BaseModel):
    staff_id: int
    term_id: int | None = None
    criteria: dict[str, int] = Field(min_length=1)
    strengths: str | None = None
    improvements: str | None = None
    goals: str | None = None

    @model_validator(mode="after")
    def valid_scores(self):
        for name, score in self.criteria.items():
            if not 1 <= score <= 5:
                raise ValueError(f"Rating for '{name}' must be between 1 and 5")
        return self


@hr.post("/appraisals", status_code=201)
def create_appraisal(
    body: AppraisalIn,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    profile = get_or_404(db, StaffProfile, body.staff_id, "Staff member")
    if profile.user_id == user.id:
        raise ForbiddenError("You cannot appraise yourself")
    if body.term_id:
        get_or_404(db, Term, body.term_id, "Term")
    overall = Decimal(sum(body.criteria.values())) / Decimal(len(body.criteria))
    appraisal = Appraisal(
        staff_id=body.staff_id,
        term_id=body.term_id,
        appraiser_id=user.id,
        criteria=body.criteria,
        overall_rating=overall.quantize(Decimal("0.01")),
        strengths=body.strengths,
        improvements=body.improvements,
        goals=body.goals,
    )
    db.add(appraisal)
    audit(db, user, "appraisal.create", "staff_profile", body.staff_id)
    db.commit()
    return {"id": appraisal.id, "overall_rating": float(appraisal.overall_rating)}


@hr.get("/appraisals")
def list_appraisals(
    staff_id: int,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(Appraisal).where(Appraisal.staff_id == staff_id).order_by(Appraisal.id.desc())
    ).all()
    return [
        {
            "id": a.id,
            "term_id": a.term_id,
            "criteria": a.criteria,
            "overall_rating": float(a.overall_rating),
            "strengths": a.strengths,
            "improvements": a.improvements,
            "goals": a.goals,
            "created_at": a.created_at,
        }
        for a in rows
    ]


class PerformanceLogIn(BaseModel):
    staff_id: int
    log_date: date | None = None
    category: str = Field(min_length=2, max_length=40)
    note: str = Field(min_length=3)


@hr.post("/performance-logs", status_code=201)
def add_performance_log(
    body: PerformanceLogIn,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, StaffProfile, body.staff_id, "Staff member")
    log = PerformanceLog(
        staff_id=body.staff_id,
        log_date=body.log_date or today(),
        category=body.category,
        note=body.note,
        recorded_by=user.id,
    )
    db.add(log)
    db.commit()
    return {"id": log.id}


@hr.get("/performance-logs")
def list_performance_logs(
    staff_id: int,
    _: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(PerformanceLog)
        .where(PerformanceLog.staff_id == staff_id)
        .order_by(PerformanceLog.log_date.desc(), PerformanceLog.id.desc())
    ).all()
    return [
        {"id": r.id, "log_date": r.log_date, "category": r.category, "note": r.note} for r in rows
    ]


class AssignmentIn(BaseModel):
    staff_id: int
    section_id: int
    subject_id: int
    academic_year_id: int | None = None


@hr.post("/assignments", status_code=201)
def assign_teacher(
    body: AssignmentIn,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    staff = get_or_404(db, StaffProfile, body.staff_id, "Staff member")
    if staff.user.role != Role.teacher and staff.user.role not in (Role.headmaster, Role.director):
        raise ValidationFailed("Only teaching staff can be assigned to classes")
    get_or_404(db, ClassSection, body.section_id, "Section")
    get_or_404(db, Subject, body.subject_id, "Subject")
    year_id = body.academic_year_id or db.scalar(
        select(AcademicYear.id).where(AcademicYear.is_current)
    )
    if year_id is None:
        raise ValidationFailed("No current academic year is set")
    if db.scalar(
        select(TeachingAssignment.id).where(
            TeachingAssignment.staff_id == body.staff_id,
            TeachingAssignment.section_id == body.section_id,
            TeachingAssignment.subject_id == body.subject_id,
            TeachingAssignment.academic_year_id == year_id,
        )
    ):
        raise ConflictError("This assignment already exists")
    assignment = TeachingAssignment(
        staff_id=body.staff_id,
        section_id=body.section_id,
        subject_id=body.subject_id,
        academic_year_id=year_id,
    )
    db.add(assignment)
    audit(db, user, "assignment.create", "teaching_assignment")
    db.commit()
    return {"id": assignment.id, "academic_year_id": year_id}


@hr.get("/assignments")
def list_assignments(
    staff_id: int | None = None,
    section_id: int | None = None,
    academic_year_id: int | None = None,
    _: User = Depends(require_permission(perm.HR_READ)),
    db: Session = Depends(get_db),
):
    stmt = select(TeachingAssignment).order_by(TeachingAssignment.id)
    if staff_id:
        stmt = stmt.where(TeachingAssignment.staff_id == staff_id)
    if section_id:
        stmt = stmt.where(TeachingAssignment.section_id == section_id)
    if academic_year_id:
        stmt = stmt.where(TeachingAssignment.academic_year_id == academic_year_id)
    return [
        {
            "id": a.id,
            "staff_id": a.staff_id,
            "section_id": a.section_id,
            "subject_id": a.subject_id,
            "academic_year_id": a.academic_year_id,
        }
        for a in db.scalars(stmt)
    ]


@hr.delete("/assignments/{assignment_id}", status_code=204)
def remove_assignment(
    assignment_id: int,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    assignment = get_or_404(db, TeachingAssignment, assignment_id, "Assignment")
    db.delete(assignment)
    audit(db, user, "assignment.delete", "teaching_assignment", assignment_id)
    db.commit()


class ClassTeacherIn(BaseModel):
    staff_id: int | None


@hr.put("/sections/{section_id}/class-teacher")
def set_class_teacher(
    section_id: int,
    body: ClassTeacherIn,
    user: User = Depends(require_permission(perm.HR_MANAGE)),
    db: Session = Depends(get_db),
):
    section = get_or_404(db, ClassSection, section_id, "Section")
    if body.staff_id:
        get_or_404(db, StaffProfile, body.staff_id, "Staff member")
    section.class_teacher_id = body.staff_id
    audit(db, user, "section.class_teacher", "class_section", section_id, {"staff": body.staff_id})
    db.commit()
    return {"section_id": section_id, "class_teacher_id": body.staff_id}


@hr.get("/workload/{staff_id}")
def workload(
    staff_id: int,
    _: User = Depends(require_permission(perm.HR_READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, StaffProfile, staff_id, "Staff member")
    count = db.scalar(
        select(func.count())
        .select_from(TeachingAssignment)
        .where(TeachingAssignment.staff_id == staff_id)
    )
    sections = db.scalar(
        select(func.count(func.distinct(TeachingAssignment.section_id))).where(
            TeachingAssignment.staff_id == staff_id
        )
    )
    class_teacher_of = list(
        db.scalars(select(ClassSection.id).where(ClassSection.class_teacher_id == staff_id))
    )
    return {
        "staff_id": staff_id,
        "assignments": count,
        "sections": sections,
        "class_teacher_of": class_teacher_of,
    }


@hr.get("/me/payslips")
def my_payslips(user: User = Depends(require_staff), db: Session = Depends(get_db)):
    profile = own_profile(db, user)
    rows = db.execute(
        select(Payslip, PayrollRun)
        .join(PayrollRun, PayrollRun.id == Payslip.run_id)
        .where(
            Payslip.staff_id == profile.id,
            PayrollRun.status.in_([PayrollStatus.approved, PayrollStatus.paid]),
        )
        .order_by(PayrollRun.year.desc(), PayrollRun.month.desc())
    ).all()
    return [
        {
            "payslip_id": p.id,
            "year": r.year,
            "month": r.month,
            "gross": p.gross,
            "net": p.net,
            "status": r.status,
        }
        for p, r in rows
    ]


class RunIn(BaseModel):
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)


class PayslipPatch(BaseModel):
    allowances: Num | None = Field(None, ge=0)
    other_deductions: Num | None = Field(None, ge=0)


def payslip_out(p: Payslip) -> dict:
    return {
        "id": p.id,
        "staff_id": p.staff_id,
        "staff_number": p.staff.staff_number,
        "name": p.staff.user.full_name,
        "basic": p.basic,
        "allowances": p.allowances,
        "gross": p.gross,
        "ssnit_employee": p.ssnit_employee,
        "ssnit_employer": p.ssnit_employer,
        "paye": p.paye,
        "other_deductions": p.other_deductions,
        "net": p.net,
    }


def run_out(run: PayrollRun, include_slips: bool = False) -> dict:
    data = {
        "id": run.id,
        "year": run.year,
        "month": run.month,
        "status": run.status,
        "total_gross": run.total_gross,
        "total_net": run.total_net,
        "paid_on": run.paid_on,
        "staff_count": len(run.payslips),
    }
    if include_slips:
        data["payslips"] = [payslip_out(p) for p in run.payslips]
    return data


@payroll.post("/runs", status_code=201)
def create_run(
    body: RunIn,
    user: User = Depends(require_permission(perm.PAYROLL_MANAGE)),
    db: Session = Depends(get_db),
):
    run = payroll_service.create_run(db, body.year, body.month)
    audit(db, user, "payroll.create", "payroll_run", run.id)
    db.commit()
    return run_out(run, True)


@payroll.get("/runs")
def list_runs(
    _: User = Depends(require_permission(perm.PAYROLL_MANAGE)), db: Session = Depends(get_db)
):
    runs = db.scalars(select(PayrollRun).order_by(PayrollRun.year.desc(), PayrollRun.month.desc()))
    return [run_out(r) for r in runs]


@payroll.get("/runs/{run_id}")
def read_run(
    run_id: int,
    _: User = Depends(require_permission(perm.PAYROLL_MANAGE)),
    db: Session = Depends(get_db),
):
    return run_out(get_or_404(db, PayrollRun, run_id, "Payroll run"), True)


@payroll.patch("/payslips/{payslip_id}")
def patch_payslip(
    payslip_id: int,
    body: PayslipPatch,
    user: User = Depends(require_permission(perm.PAYROLL_MANAGE)),
    db: Session = Depends(get_db),
):
    payslip = db.scalar(select(Payslip).where(Payslip.id == payslip_id))
    if payslip is None:
        raise NotFoundError("Payslip not found")
    run = db.scalar(select(PayrollRun).where(PayrollRun.id == payslip.run_id).with_for_update())
    payroll_service.update_payslip(
        payslip, allowances=body.allowances, other_deductions=body.other_deductions
    )
    audit(db, user, "payslip.update", "payslip", payslip_id)
    db.commit()
    return {"payslip": payslip_out(payslip), "run": run_out(run)}


@payroll.post("/runs/{run_id}/approve")
def approve_run(
    run_id: int,
    user: User = Depends(require_permission(perm.PAYROLL_MANAGE)),
    db: Session = Depends(get_db),
):
    run = db.scalar(select(PayrollRun).where(PayrollRun.id == run_id).with_for_update())
    if run is None:
        raise NotFoundError("Payroll run not found")
    payroll_service.require_status(run, PayrollStatus.draft)
    run.status = PayrollStatus.approved
    run.approved_by = user.id
    audit(db, user, "payroll.approve", "payroll_run", run_id)
    db.commit()
    return run_out(run)


@payroll.post("/runs/{run_id}/pay")
def pay_run(
    run_id: int,
    user: User = Depends(require_permission(perm.PAYROLL_MANAGE)),
    db: Session = Depends(get_db),
):
    run = db.scalar(select(PayrollRun).where(PayrollRun.id == run_id).with_for_update())
    if run is None:
        raise NotFoundError("Payroll run not found")
    entry = payroll_service.mark_paid(db, run, user.id)
    audit(db, user, "payroll.pay", "payroll_run", run_id, {"ledger_entry": entry.id})
    db.commit()
    return run_out(run)


@payroll.delete("/runs/{run_id}", status_code=204)
def delete_draft_run(
    run_id: int,
    user: User = Depends(require_permission(perm.PAYROLL_MANAGE)),
    db: Session = Depends(get_db),
):
    run = db.scalar(select(PayrollRun).where(PayrollRun.id == run_id).with_for_update())
    if run is None:
        raise NotFoundError("Payroll run not found")
    payroll_service.require_status(run, PayrollStatus.draft)
    db.delete(run)
    audit(db, user, "payroll.delete", "payroll_run", run_id)
    db.commit()


@payroll.get("/payslips/{payslip_id}/pdf")
def payslip_file(
    payslip_id: int, user: User = Depends(require_staff), db: Session = Depends(get_db)
):
    payslip = get_or_404(db, Payslip, payslip_id, "Payslip")
    run = db.get(PayrollRun, payslip.run_id)
    own = staff_id_for(db, user)
    manager = perm.PAYROLL_MANAGE in _granted(db, user)
    if not manager:
        if own != payslip.staff_id or run.status == PayrollStatus.draft:
            raise NotFoundError("Payslip not found")
    return Response(
        payslip_pdf(payslip, run, db.get(SchoolProfile, 1)),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="payslip-{run.year}-{run.month:02d}.pdf"'
        },
    )
