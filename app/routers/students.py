from datetime import date

from fastapi import APIRouter, Depends, File, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.core import permissions as perm
from app.core.common import ORMModel, Page, PageParams, audit, get_or_404, paginate, today
from app.core.database import get_db
from app.core.deps import current_user, require_permission
from app.core.errors import ConflictError, NotFoundError, ValidationFailed
from app.core.security import generate_temporary_password
from app.core.storage import IMAGE_TYPES, delete_file, file_response, save_upload
from app.models.core import SchoolProfile, User
from app.models.enums import (
    BehaviourType,
    BoardingStatus,
    Gender,
    Role,
    Severity,
    StudentStatus,
)
from app.models.school import AcademicYear, ClassSection, House
from app.models.students import (
    BehaviourLog,
    PromotionRecord,
    StatusChange,
    Student,
    StudentGuardian,
)
from app.services import auth as auth_service
from app.services import students as student_service
from app.services.access import assert_portal_access
from app.services.notifications import queue_sms
from app.services.pdf import id_cards_pdf

router = APIRouter(prefix="/students", tags=["Students"])


class GuardianIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    phone: str
    email: str | None = None
    relationship: str = Field("Parent", max_length=40)
    is_primary: bool = False
    occupation: str | None = None
    address: str | None = None


class GuardianOut(BaseModel):
    id: int
    full_name: str
    phone: str
    email: str | None
    relationship: str
    is_primary: bool
    has_login: bool


class StudentIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    other_names: str | None = None
    gender: Gender
    date_of_birth: date
    section_id: int
    house_id: int | None = None
    boarding_status: BoardingStatus = BoardingStatus.day
    admission_date: date | None = None
    previous_school: str | None = None
    address: str | None = None
    nationality: str | None = "Ghanaian"
    religion: str | None = None
    blood_group: str | None = Field(None, max_length=5)
    allergies: str | None = None
    medical_conditions: str | None = None
    medical_notes: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    guardians: list[GuardianIn] = Field(min_length=1, max_length=4)


class StudentPatch(BaseModel):
    first_name: str | None = Field(None, min_length=1, max_length=100)
    last_name: str | None = Field(None, min_length=1, max_length=100)
    other_names: str | None = None
    gender: Gender | None = None
    date_of_birth: date | None = None
    section_id: int | None = None
    house_id: int | None = None
    boarding_status: BoardingStatus | None = None
    previous_school: str | None = None
    address: str | None = None
    nationality: str | None = None
    religion: str | None = None
    blood_group: str | None = Field(None, max_length=5)
    allergies: str | None = None
    medical_conditions: str | None = None
    medical_notes: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None


class StudentListItem(ORMModel):
    id: int
    index_number: str
    first_name: str
    last_name: str
    other_names: str | None
    gender: Gender
    section_id: int | None
    section_name: str | None = None
    status: StudentStatus
    boarding_status: BoardingStatus
    house_id: int | None
    has_photo: bool = False


class StudentOut(StudentListItem):
    date_of_birth: date
    admission_date: date
    previous_school: str | None
    address: str | None
    nationality: str | None
    religion: str | None
    blood_group: str | None
    allergies: str | None
    medical_conditions: str | None
    medical_notes: str | None
    emergency_contact_name: str | None
    emergency_contact_phone: str | None
    exit_date: date | None
    exit_reason: str | None
    guardians: list[GuardianOut] = []


class GeneratedCredential(BaseModel):
    phone: str
    temporary_password: str


class StudentCreated(BaseModel):
    student: StudentOut
    new_parent_logins: list[GeneratedCredential]


def to_list_item(student: Student) -> dict:
    return {
        "id": student.id,
        "index_number": student.index_number,
        "first_name": student.first_name,
        "last_name": student.last_name,
        "other_names": student.other_names,
        "gender": student.gender,
        "section_id": student.section_id,
        "section_name": student.section.full_name if student.section else None,
        "status": student.status,
        "boarding_status": student.boarding_status,
        "house_id": student.house_id,
        "has_photo": bool(student.photo_path),
    }


def to_detail(db: Session, student: Student) -> dict:
    data = to_list_item(student)
    for field_name in (
        "date_of_birth",
        "admission_date",
        "previous_school",
        "address",
        "nationality",
        "religion",
        "blood_group",
        "allergies",
        "medical_conditions",
        "medical_notes",
        "emergency_contact_name",
        "emergency_contact_phone",
        "exit_date",
        "exit_reason",
    ):
        data[field_name] = getattr(student, field_name)
    links = db.scalars(
        select(StudentGuardian)
        .where(StudentGuardian.student_id == student.id)
        .order_by(StudentGuardian.is_primary.desc(), StudentGuardian.guardian_id)
    ).all()
    data["guardians"] = [
        {
            "id": link.guardian.id,
            "full_name": link.guardian.full_name,
            "phone": link.guardian.phone,
            "email": link.guardian.email,
            "relationship": link.relationship_type,
            "is_primary": link.is_primary,
            "has_login": link.guardian.user_id is not None,
        }
        for link in links
    ]
    return data


def get_student(db: Session, student_id: int) -> Student:
    return get_or_404(db, Student, student_id, "Student")


@router.post("", response_model=StudentCreated, status_code=201)
def create_student(
    body: StudentIn,
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, ClassSection, body.section_id, "Section")
    if body.house_id:
        get_or_404(db, House, body.house_id, "House")
    data = body.model_dump(exclude={"guardians"})
    guardians = [g.model_dump() for g in body.guardians]
    student, credentials = student_service.create_student_record(db, data, guardians)
    audit(db, user, "student.create", "student", student.id, {"index": student.index_number})
    db.commit()
    db.refresh(student)
    return {"student": to_detail(db, student), "new_parent_logins": credentials}


@router.get("", response_model=Page[StudentListItem])
def list_students(
    q: str | None = None,
    section_id: int | None = None,
    class_id: int | None = None,
    status: StudentStatus | None = StudentStatus.active,
    house_id: int | None = None,
    boarding_status: BoardingStatus | None = None,
    gender: Gender | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    stmt = select(Student).order_by(Student.last_name, Student.first_name, Student.id)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Student.first_name.ilike(like),
                Student.last_name.ilike(like),
                Student.other_names.ilike(like),
                Student.index_number.ilike(like),
            )
        )
    if section_id:
        stmt = stmt.where(Student.section_id == section_id)
    if class_id:
        stmt = stmt.where(
            Student.section_id.in_(select(ClassSection.id).where(ClassSection.class_id == class_id))
        )
    if status:
        stmt = stmt.where(Student.status == status)
    if house_id:
        stmt = stmt.where(Student.house_id == house_id)
    if boarding_status:
        stmt = stmt.where(Student.boarding_status == boarding_status)
    if gender:
        stmt = stmt.where(Student.gender == gender)
    rows, total = paginate(db, stmt, params, unique=True)
    return {
        "items": [to_list_item(s) for s in rows],
        "total": total,
        "limit": params.limit,
        "offset": params.offset,
    }


class PromotionIn(BaseModel):
    academic_year_id: int
    exclude_student_ids: list[int] = []
    section_ids: list[int] = []
    dry_run: bool = False


@router.post("/promotion")
def promote_students(
    body: PromotionIn,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    get_or_404(db, AcademicYear, body.academic_year_id, "Academic year")
    summary = student_service.run_promotion(
        db,
        body.academic_year_id,
        exclude_student_ids=set(body.exclude_student_ids),
        section_ids=set(body.section_ids) or None,
        dry_run=body.dry_run,
    )
    if body.dry_run:
        db.rollback()
    else:
        audit(
            db,
            user,
            "students.promotion",
            "academic_year",
            body.academic_year_id,
            {
                "promoted": summary.promoted,
                "graduated": summary.graduated,
                "repeated": summary.repeated,
            },
        )
        db.commit()
    return {
        "dry_run": body.dry_run,
        "promoted": summary.promoted,
        "graduated": summary.graduated,
        "repeated": summary.repeated,
        "skipped_already_done": summary.skipped_already_done,
        "created_sections": summary.created_sections,
        "details": summary.details,
    }


@router.post("/promotion/undo")
def undo_promotion(
    body: PromotionIn,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    records = db.scalars(
        select(PromotionRecord).where(PromotionRecord.academic_year_id == body.academic_year_id)
    ).all()
    if not records:
        raise NotFoundError("No promotion has been run for this academic year")
    reverted = 0
    for record in records:
        student = db.get(Student, record.student_id)
        if student is None:
            continue
        student.section_id = record.from_section_id
        if record.outcome.value == "graduated":
            student.status = StudentStatus.active
            student.exit_date = None
            student.exit_reason = None
        db.delete(record)
        reverted += 1
    audit(
        db, user, "students.promotion_undo", "academic_year", body.academic_year_id, {"n": reverted}
    )
    db.commit()
    return {"reverted": reverted}


@router.get("/{student_id}", response_model=StudentOut)
def read_student(
    student_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    if user.role in (Role.parent, Role.student):
        student = assert_portal_access(db, user, student_id)
    else:
        require_permission(perm.STUDENTS_READ)(user, db)
        student = get_student(db, student_id)
    return to_detail(db, student)


@router.patch("/{student_id}", response_model=StudentOut)
def update_student(
    student_id: int,
    body: StudentPatch,
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    data = body.model_dump(exclude_unset=True)
    if "date_of_birth" in data and data["date_of_birth"]:
        student_service.validate_birth_date(data["date_of_birth"])
    if data.get("section_id") and data["section_id"] != student.section_id:
        section = get_or_404(db, ClassSection, data["section_id"], "Section")
        student_service.ensure_section_has_room(db, section)
    if data.get("house_id"):
        get_or_404(db, House, data["house_id"], "House")
    for key, value in data.items():
        setattr(student, key, value)
    audit(db, user, "student.update", "student", student_id, {"fields": list(data)})
    db.commit()
    db.refresh(student)
    return to_detail(db, student)


class GuardianLinkIn(GuardianIn):
    pass


@router.post("/{student_id}/guardians", response_model=StudentCreated, status_code=201)
def add_guardian(
    student_id: int,
    body: GuardianLinkIn,
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    existing = db.scalar(select(StudentGuardian).where(StudentGuardian.student_id == student_id))
    count = len(
        db.scalars(
            select(StudentGuardian.guardian_id).where(StudentGuardian.student_id == student_id)
        ).all()
    )
    if count >= 4:
        raise ConflictError("A student can have at most 4 guardians")
    result = student_service.get_or_create_guardian(
        db,
        full_name=body.full_name,
        phone=body.phone,
        email=body.email,
        occupation=body.occupation,
        address=body.address,
    )
    student_service.link_guardian(
        db, student, result.guardian, body.relationship, body.is_primary or existing is None
    )
    audit(db, user, "student.add_guardian", "student", student_id)
    db.commit()
    credentials = []
    if result.login_created:
        credentials.append(
            {"phone": result.guardian.phone, "temporary_password": result.temporary_password}
        )
    return {"student": to_detail(db, student), "new_parent_logins": credentials}


@router.delete("/{student_id}/guardians/{guardian_id}", status_code=204)
def remove_guardian(
    student_id: int,
    guardian_id: int,
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    links = db.scalars(
        select(StudentGuardian).where(StudentGuardian.student_id == student_id)
    ).all()
    target = next((link for link in links if link.guardian_id == guardian_id), None)
    if target is None:
        raise NotFoundError("Guardian is not linked to this student")
    if len(links) == 1:
        raise ConflictError("A student must keep at least one guardian")
    db.delete(target)
    if target.is_primary:
        remaining = next(link for link in links if link.guardian_id != guardian_id)
        remaining.is_primary = True
    audit(db, user, "student.remove_guardian", "student", student_id)
    db.commit()


class StatusIn(BaseModel):
    status: StudentStatus
    reason: str | None = None
    destination_school: str | None = None
    effective_date: date | None = None


@router.post("/{student_id}/status", response_model=StudentOut)
def set_status(
    student_id: int,
    body: StatusIn,
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    if body.status == StudentStatus.active and student.section_id is None:
        raise ValidationFailed("Assign the student to a section before reinstating")
    student_service.change_status(
        db,
        student,
        body.status,
        reason=body.reason,
        destination_school=body.destination_school,
        effective_date=body.effective_date or today(),
        user=user,
    )
    audit(db, user, "student.status", "student", student_id, {"status": body.status.value})
    db.commit()
    db.refresh(student)
    return to_detail(db, student)


@router.get("/{student_id}/status-history")
def status_history(
    student_id: int,
    _: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    get_student(db, student_id)
    rows = db.scalars(
        select(StatusChange).where(StatusChange.student_id == student_id).order_by(StatusChange.id)
    ).all()
    return [
        {
            "from": r.from_status,
            "to": r.to_status,
            "reason": r.reason,
            "destination_school": r.destination_school,
            "effective_date": r.effective_date,
        }
        for r in rows
    ]


class StudentLoginIn(BaseModel):
    phone: str | None = None
    email: str | None = None


@router.post("/{student_id}/login", response_model=GeneratedCredential, status_code=201)
def create_student_login(
    student_id: int,
    body: StudentLoginIn,
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    if student.user_id:
        raise ConflictError("This student already has a login")
    temporary = generate_temporary_password()
    account = auth_service.create_user(
        db,
        full_name=student.full_name,
        role=Role.student,
        password=temporary,
        phone=body.phone,
        email=body.email,
        must_change_password=True,
        validate_strength=False,
    )
    student.user_id = account.id
    audit(db, user, "student.create_login", "student", student_id)
    db.commit()
    return {"phone": account.phone or account.email, "temporary_password": temporary}


@router.post("/{student_id}/photo", response_model=StudentListItem)
async def upload_photo(
    student_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_permission(perm.STUDENTS_WRITE)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    path, _ = await save_upload(file, "student-photos", IMAGE_TYPES)
    old = student.photo_path
    student.photo_path = path
    db.commit()
    delete_file(old)
    return to_list_item(student)


@router.get("/{student_id}/photo")
def get_photo(student_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role in (Role.parent, Role.student):
        student = assert_portal_access(db, user, student_id)
    else:
        student = get_student(db, student_id)
    return file_response(student.photo_path)


@router.get("/{student_id}/id-card.pdf")
def id_card(
    student_id: int,
    _: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    profile = db.get(SchoolProfile, 1)
    return Response(
        id_cards_pdf([student], profile),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="id-{student.index_number}.pdf"'},
    )


@router.get("/id-cards/section/{section_id}.pdf")
def section_id_cards(
    section_id: int,
    _: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    section = get_or_404(db, ClassSection, section_id, "Section")
    students = (
        db.scalars(
            select(Student)
            .where(Student.section_id == section_id, Student.status == StudentStatus.active)
            .order_by(Student.last_name, Student.first_name)
            .options(selectinload(Student.guardian_links))
        )
        .unique()
        .all()
    )
    if not students:
        raise NotFoundError("No active students in this section")
    profile = db.get(SchoolProfile, 1)
    return Response(
        id_cards_pdf(students, profile),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="id-cards-{section.id}.pdf"'},
    )


class BehaviourIn(BaseModel):
    incident_date: date | None = None
    kind: BehaviourType
    category: str = Field(min_length=2, max_length=80)
    severity: Severity = Severity.minor
    description: str = Field(min_length=3)
    action_taken: str | None = None
    notify_parent: bool = False


class BehaviourOut(ORMModel):
    id: int
    student_id: int
    incident_date: date
    kind: BehaviourType
    category: str
    severity: Severity
    description: str
    action_taken: str | None
    parent_notified: bool


@router.post("/{student_id}/behaviour", response_model=BehaviourOut, status_code=201)
def log_behaviour(
    student_id: int,
    body: BehaviourIn,
    user: User = Depends(require_permission(perm.BEHAVIOUR_WRITE)),
    db: Session = Depends(get_db),
):
    student = get_student(db, student_id)
    incident_date = body.incident_date or today()
    if incident_date > today():
        raise ValidationFailed("Incident date cannot be in the future")
    log = BehaviourLog(
        student_id=student_id,
        incident_date=incident_date,
        kind=body.kind,
        category=body.category,
        severity=body.severity,
        description=body.description,
        action_taken=body.action_taken,
        recorded_by=user.id,
    )
    db.add(log)
    if body.notify_parent:
        links = db.scalars(
            select(StudentGuardian).where(
                StudentGuardian.student_id == student_id, StudentGuardian.is_primary.is_(True)
            )
        ).all()
        for link in links:
            queue_sms(
                db,
                link.guardian.phone,
                f"School notice: a {body.kind.value} behaviour note ({body.category}) was recorded "
                f"for {student.first_name} on {incident_date:%d %b %Y}. Please contact the school.",
                category="behaviour",
                user_id=link.guardian.user_id,
            )
            log.parent_notified = True
    db.commit()
    return log


@router.get("/{student_id}/behaviour", response_model=list[BehaviourOut])
def list_behaviour(
    student_id: int,
    kind: BehaviourType | None = None,
    _: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    get_student(db, student_id)
    stmt = select(BehaviourLog).where(BehaviourLog.student_id == student_id)
    if kind:
        stmt = stmt.where(BehaviourLog.kind == kind)
    return db.scalars(
        stmt.order_by(BehaviourLog.incident_date.desc(), BehaviourLog.id.desc())
    ).all()


@router.delete("/{student_id}/behaviour/{log_id}", status_code=204)
def delete_behaviour(
    student_id: int,
    log_id: int,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    log = get_or_404(db, BehaviourLog, log_id, "Behaviour record")
    if log.student_id != student_id:
        raise NotFoundError("Behaviour record not found")
    db.delete(log)
    audit(db, user, "behaviour.delete", "behaviour_log", log_id)
    db.commit()
