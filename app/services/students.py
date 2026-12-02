from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.common import next_counter, today
from app.core.config import get_settings
from app.core.errors import ConflictError, ValidationFailed
from app.core.phone import normalize_phone
from app.core.security import generate_temporary_password
from app.models.core import User
from app.models.enums import (
    PromotionOutcome,
    Role,
    StudentStatus,
)
from app.models.finance import StudentFeeSubscription
from app.models.school import ClassSection, HostelAllocation, SchoolClass
from app.models.students import (
    Guardian,
    PromotionRecord,
    StatusChange,
    Student,
    StudentGuardian,
)
from app.services import auth as auth_service


def generate_index_number(db: Session, admission_year: int | None = None) -> str:
    year = admission_year or today().year
    sequence = next_counter(db, f"student-index-{year}")
    return f"{get_settings().school_code}{year % 100:02d}{sequence:04d}"


@dataclass
class GuardianResult:
    guardian: Guardian
    temporary_password: str | None = None
    login_created: bool = False


@dataclass
class PromotionSummary:
    promoted: int = 0
    graduated: int = 0
    repeated: int = 0
    skipped_already_done: int = 0
    created_sections: list[str] = field(default_factory=list)
    details: list[dict] = field(default_factory=list)


def get_or_create_guardian(
    db: Session,
    *,
    full_name: str,
    phone: str,
    email: str | None = None,
    occupation: str | None = None,
    address: str | None = None,
) -> GuardianResult:
    normalized = normalize_phone(phone)
    guardian = db.scalar(select(Guardian).where(Guardian.phone == normalized))
    if guardian is not None:
        return GuardianResult(guardian)
    guardian = Guardian(
        full_name=full_name.strip(),
        phone=normalized,
        email=email,
        occupation=occupation,
        address=address,
    )
    db.add(guardian)
    db.flush()
    existing_user = db.scalar(select(User).where(User.phone == normalized))
    if existing_user is not None:
        if existing_user.role == Role.parent:
            guardian.user_id = existing_user.id
        return GuardianResult(guardian)
    temporary = generate_temporary_password()
    user = auth_service.create_user(
        db,
        full_name=full_name,
        role=Role.parent,
        password=temporary,
        phone=normalized,
        email=None,
        must_change_password=True,
        validate_strength=False,
    )
    guardian.user_id = user.id
    return GuardianResult(guardian, temporary, True)


def link_guardian(
    db: Session, student: Student, guardian: Guardian, relationship_type: str, is_primary: bool
) -> None:
    link = db.get(StudentGuardian, (student.id, guardian.id))
    if link is None:
        db.add(
            StudentGuardian(
                student_id=student.id,
                guardian_id=guardian.id,
                relationship_type=relationship_type,
                is_primary=is_primary,
            )
        )
    else:
        link.relationship_type = relationship_type
        link.is_primary = is_primary
    db.flush()
    if is_primary:
        others = db.scalars(
            select(StudentGuardian).where(
                StudentGuardian.student_id == student.id, StudentGuardian.guardian_id != guardian.id
            )
        )
        for other in others:
            other.is_primary = False


def create_student_record(
    db: Session, data: dict, guardians: list[dict]
) -> tuple[Student, list[dict]]:
    validate_birth_date(data["date_of_birth"])
    section = db.get(ClassSection, data["section_id"])
    if section is None:
        raise ValidationFailed("Section does not exist")
    ensure_section_has_room(db, section)
    if not any(g.get("is_primary") for g in guardians):
        guardians[0]["is_primary"] = True
    admission_date = data.pop("admission_date", None) or today()
    student = Student(
        index_number=generate_index_number(db, admission_date.year),
        admission_date=admission_date,
        **data,
    )
    db.add(student)
    db.flush()
    credentials = []
    for item in guardians:
        result = get_or_create_guardian(
            db,
            full_name=item["full_name"],
            phone=item["phone"],
            email=item.get("email"),
            occupation=item.get("occupation"),
            address=item.get("address"),
        )
        link_guardian(
            db,
            student,
            result.guardian,
            item.get("relationship", "Parent"),
            item.get("is_primary", False),
        )
        if result.login_created:
            credentials.append(
                {"phone": result.guardian.phone, "temporary_password": result.temporary_password}
            )
    return student, credentials


def section_occupancy(db: Session, section_id: int) -> int:
    return db.scalar(
        select(func.count())
        .select_from(Student)
        .where(Student.section_id == section_id, Student.status == StudentStatus.active)
    )


def ensure_section_has_room(db: Session, section: ClassSection) -> None:
    if section_occupancy(db, section.id) >= section.capacity:
        raise ConflictError(f"{section.full_name} is full", code="section_full")


def validate_birth_date(value: date) -> None:
    today_value = today()
    if value >= today_value:
        raise ValidationFailed("Date of birth must be in the past")
    age = (today_value - value).days / 365.25
    if age > 25:
        raise ValidationFailed("Date of birth is not plausible for a school pupil")


def change_status(
    db: Session,
    student: Student,
    new_status: StudentStatus,
    *,
    reason: str | None,
    destination_school: str | None,
    effective_date: date,
    user: User,
) -> StatusChange:
    if student.status == new_status:
        raise ConflictError(f"Student is already {new_status.value}")
    change = StatusChange(
        student_id=student.id,
        from_status=student.status,
        to_status=new_status,
        reason=reason,
        destination_school=destination_school,
        effective_date=effective_date,
        recorded_by=user.id,
    )
    db.add(change)
    student.status = new_status
    if new_status == StudentStatus.active:
        student.exit_date = None
        student.exit_reason = None
        if student.user_id:
            account = db.get(User, student.user_id)
            if account:
                account.is_active = True
    else:
        student.exit_date = effective_date
        student.exit_reason = reason
        for allocation in db.scalars(
            select(HostelAllocation).where(
                HostelAllocation.student_id == student.id, HostelAllocation.vacated_on.is_(None)
            )
        ):
            allocation.vacated_on = effective_date
        for sub in db.scalars(
            select(StudentFeeSubscription).where(StudentFeeSubscription.student_id == student.id)
        ):
            sub.is_active = False
        if student.user_id:
            account = db.get(User, student.user_id)
            if account:
                account.is_active = False
                auth_service.revoke_all_tokens(db, account.id)
    db.flush()
    return change


def _target_section(
    db: Session, source: ClassSection, next_class: SchoolClass, created: list[str]
) -> ClassSection:
    target = db.scalar(
        select(ClassSection).where(
            ClassSection.class_id == next_class.id, ClassSection.name == source.name
        )
    )
    if target is not None:
        return target
    target = ClassSection(class_id=next_class.id, name=source.name, capacity=source.capacity)
    db.add(target)
    db.flush()
    created.append(f"{next_class.name} {source.name}")
    return target


def run_promotion(
    db: Session,
    academic_year_id: int,
    *,
    exclude_student_ids: set[int] | None = None,
    section_ids: set[int] | None = None,
    dry_run: bool = False,
) -> PromotionSummary:
    exclude = exclude_student_ids or set()
    summary = PromotionSummary()
    stmt = (
        select(Student)
        .join(ClassSection, ClassSection.id == Student.section_id)
        .join(SchoolClass, SchoolClass.id == ClassSection.class_id)
        .where(Student.status == StudentStatus.active)
        .order_by(SchoolClass.rank.desc(), ClassSection.name, Student.last_name, Student.first_name)
    )
    if section_ids:
        stmt = stmt.where(Student.section_id.in_(section_ids))
    students = db.scalars(stmt).unique().all()
    done = set(
        db.scalars(
            select(PromotionRecord.student_id).where(
                PromotionRecord.academic_year_id == academic_year_id
            )
        )
    )
    classes = {c.id: c for c in db.scalars(select(SchoolClass))}
    savepoint = db.begin_nested() if dry_run else None
    try:
        for student in students:
            if student.id in done:
                summary.skipped_already_done += 1
                continue
            source = student.section
            current_class = classes[source.class_id]
            if student.id in exclude:
                outcome = PromotionOutcome.repeated
                target = source
            elif current_class.next_class_id is None:
                outcome = PromotionOutcome.graduated
                target = None
            else:
                outcome = PromotionOutcome.promoted
                target = _target_section(
                    db, source, classes[current_class.next_class_id], summary.created_sections
                )
            db.add(
                PromotionRecord(
                    student_id=student.id,
                    academic_year_id=academic_year_id,
                    from_section_id=source.id,
                    to_section_id=target.id if target else None,
                    outcome=outcome,
                )
            )
            if outcome == PromotionOutcome.promoted:
                student.section_id = target.id
                summary.promoted += 1
            elif outcome == PromotionOutcome.graduated:
                student.status = StudentStatus.alumni
                student.exit_date = today()
                student.exit_reason = "Completed final class"
                summary.graduated += 1
            else:
                summary.repeated += 1
            summary.details.append(
                {
                    "student_id": student.id,
                    "index_number": student.index_number,
                    "name": student.full_name,
                    "from": source.full_name,
                    "to": target.full_name if target else None,
                    "outcome": outcome.value,
                }
            )
        db.flush()
    finally:
        if savepoint is not None:
            savepoint.rollback()
    return summary
