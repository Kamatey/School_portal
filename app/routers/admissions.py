from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import ORMModel, Page, PageParams, audit, get_or_404, next_counter, paginate
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import ConflictError, NotFoundError, ValidationFailed
from app.core.phone import normalize_phone
from app.core.ratelimit import public_rate_limit
from app.core.security import utcnow
from app.models.core import User
from app.models.enums import ApplicationStatus, BoardingStatus, Gender
from app.models.school import SchoolClass
from app.models.students import Application
from app.services import students as student_service
from app.services.notifications import queue_sms

staff = APIRouter(prefix="/admissions", tags=["Admissions"])
public = APIRouter(prefix="/public/admissions", tags=["Public website"])

ALLOWED_TRANSITIONS = {
    ApplicationStatus.submitted: {ApplicationStatus.under_review, ApplicationStatus.rejected},
    ApplicationStatus.under_review: {
        ApplicationStatus.interview,
        ApplicationStatus.accepted,
        ApplicationStatus.rejected,
    },
    ApplicationStatus.interview: {ApplicationStatus.accepted, ApplicationStatus.rejected},
    ApplicationStatus.accepted: {ApplicationStatus.rejected},
    ApplicationStatus.rejected: {ApplicationStatus.under_review},
    ApplicationStatus.enrolled: set(),
}


class ApplicationIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    other_names: str | None = Field(None, max_length=100)
    gender: Gender
    date_of_birth: date
    class_applied_id: int
    guardian_name: str = Field(min_length=2, max_length=200)
    guardian_phone: str
    guardian_email: str | None = Field(None, max_length=255)
    address: str | None = Field(None, max_length=1000)
    previous_school: str | None = Field(None, max_length=200)
    medical_notes: str | None = Field(None, max_length=2000)


class ApplicationOut(ORMModel):
    id: int
    tracking_number: str
    first_name: str
    last_name: str
    other_names: str | None
    gender: Gender
    date_of_birth: date
    class_applied_id: int
    guardian_name: str
    guardian_phone: str
    guardian_email: str | None
    address: str | None
    previous_school: str | None
    medical_notes: str | None
    status: ApplicationStatus
    notes: str | None
    student_id: int | None


class TrackingOut(BaseModel):
    tracking_number: str
    applicant: str
    class_applied: str
    status: ApplicationStatus


def _create_application(db: Session, body: ApplicationIn) -> Application:
    student_service.validate_birth_date(body.date_of_birth)
    school_class = db.get(SchoolClass, body.class_applied_id)
    if school_class is None:
        raise ValidationFailed("Class applied for does not exist")
    phone = normalize_phone(body.guardian_phone)
    duplicate = db.scalar(
        select(Application.id).where(
            Application.guardian_phone == phone,
            Application.first_name.ilike(body.first_name.strip()),
            Application.last_name.ilike(body.last_name.strip()),
            Application.date_of_birth == body.date_of_birth,
            Application.status.notin_([ApplicationStatus.rejected]),
        )
    )
    if duplicate:
        raise ConflictError(
            "An application for this child already exists", code="duplicate_application"
        )
    year = utcnow().year
    number = f"APP-{year}-{next_counter(db, f'application-{year}'):05d}"
    data = body.model_dump()
    data["guardian_phone"] = phone
    application = Application(tracking_number=number, **data)
    db.add(application)
    db.flush()
    queue_sms(
        db,
        phone,
        f"Your application for {body.first_name} was received. Tracking number: {number}.",
        category="admission",
    )
    return application


@public.post(
    "", response_model=TrackingOut, status_code=201, dependencies=[Depends(public_rate_limit)]
)
def apply_online(body: ApplicationIn, db: Session = Depends(get_db)):
    application = _create_application(db, body)
    db.commit()
    school_class = db.get(SchoolClass, application.class_applied_id)
    return {
        "tracking_number": application.tracking_number,
        "applicant": f"{application.first_name} {application.last_name}",
        "class_applied": school_class.name,
        "status": application.status,
    }


@public.get("/track", response_model=TrackingOut, dependencies=[Depends(public_rate_limit)])
def track_application(tracking_number: str, phone: str, db: Session = Depends(get_db)):
    try:
        normalized = normalize_phone(phone)
    except ValidationFailed as exc:
        raise NotFoundError("Application not found") from exc
    application = db.scalar(
        select(Application).where(
            Application.tracking_number == tracking_number.strip().upper(),
            Application.guardian_phone == normalized,
        )
    )
    if application is None:
        raise NotFoundError("Application not found")
    school_class = db.get(SchoolClass, application.class_applied_id)
    return {
        "tracking_number": application.tracking_number,
        "applicant": f"{application.first_name} {application.last_name}",
        "class_applied": school_class.name,
        "status": application.status,
    }


@staff.post("", response_model=ApplicationOut, status_code=201)
def create_application_staff(
    body: ApplicationIn,
    user: User = Depends(require_permission(perm.ADMISSIONS)),
    db: Session = Depends(get_db),
):
    application = _create_application(db, body)
    audit(db, user, "admission.create", "application", application.id)
    db.commit()
    return application


@staff.get("", response_model=Page[ApplicationOut])
def list_applications(
    status: ApplicationStatus | None = None,
    class_id: int | None = None,
    q: str | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.ADMISSIONS)),
    db: Session = Depends(get_db),
):
    stmt = select(Application).order_by(Application.id.desc())
    if status:
        stmt = stmt.where(Application.status == status)
    if class_id:
        stmt = stmt.where(Application.class_applied_id == class_id)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            Application.first_name.ilike(like)
            | Application.last_name.ilike(like)
            | Application.tracking_number.ilike(like)
            | Application.guardian_phone.ilike(like)
        )
    rows, total = paginate(db, stmt, params)
    return {"items": rows, "total": total, "limit": params.limit, "offset": params.offset}


@staff.get("/{application_id}", response_model=ApplicationOut)
def read_application(
    application_id: int,
    _: User = Depends(require_permission(perm.ADMISSIONS)),
    db: Session = Depends(get_db),
):
    return get_or_404(db, Application, application_id, "Application")


class StatusIn(BaseModel):
    status: ApplicationStatus
    notes: str | None = None


@staff.post("/{application_id}/status", response_model=ApplicationOut)
def update_status(
    application_id: int,
    body: StatusIn,
    user: User = Depends(require_permission(perm.ADMISSIONS)),
    db: Session = Depends(get_db),
):
    application = get_or_404(db, Application, application_id, "Application")
    if body.status == ApplicationStatus.enrolled:
        raise ValidationFailed("Use the enroll action to enroll an accepted applicant")
    if body.status not in ALLOWED_TRANSITIONS[application.status]:
        raise ConflictError(
            f"Cannot move an application from {application.status.value} to {body.status.value}",
            code="invalid_transition",
        )
    application.status = body.status
    application.notes = body.notes or application.notes
    application.reviewed_by = user.id
    if body.status in (ApplicationStatus.accepted, ApplicationStatus.rejected):
        outcome = "accepted" if body.status == ApplicationStatus.accepted else "not successful"
        queue_sms(
            db,
            application.guardian_phone,
            f"Admission update for {application.first_name} {application.last_name} "
            f"({application.tracking_number}): {outcome}.",
            category="admission",
        )
    audit(
        db, user, "admission.status", "application", application_id, {"status": body.status.value}
    )
    db.commit()
    return application


class EnrollIn(BaseModel):
    section_id: int
    house_id: int | None = None
    boarding_status: BoardingStatus = BoardingStatus.day
    admission_date: date | None = None


@staff.post("/{application_id}/enroll")
def enroll(
    application_id: int,
    body: EnrollIn,
    user: User = Depends(require_permission(perm.ADMISSIONS, perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    application = db.scalar(
        select(Application).where(Application.id == application_id).with_for_update()
    )
    if application is None:
        raise NotFoundError("Application not found")
    if application.status != ApplicationStatus.accepted:
        raise ConflictError("Only accepted applications can be enrolled", code="not_accepted")
    data = {
        "first_name": application.first_name,
        "last_name": application.last_name,
        "other_names": application.other_names,
        "gender": application.gender,
        "date_of_birth": application.date_of_birth,
        "section_id": body.section_id,
        "house_id": body.house_id,
        "boarding_status": body.boarding_status,
        "admission_date": body.admission_date,
        "previous_school": application.previous_school,
        "address": application.address,
        "medical_notes": application.medical_notes,
    }
    guardians = [
        {
            "full_name": application.guardian_name,
            "phone": application.guardian_phone,
            "email": application.guardian_email,
            "relationship": "Parent",
            "is_primary": True,
        }
    ]
    student, credentials = student_service.create_student_record(db, data, guardians)
    application.status = ApplicationStatus.enrolled
    application.student_id = student.id
    audit(db, user, "admission.enroll", "application", application_id, {"student": student.id})
    db.commit()
    return {
        "student_id": student.id,
        "index_number": student.index_number,
        "new_parent_logins": credentials,
    }
