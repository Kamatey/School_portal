from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ForbiddenError, NotFoundError
from app.models.core import User
from app.models.enums import MANAGEMENT_ROLES, Role
from app.models.hr import StaffProfile, TeachingAssignment
from app.models.school import ClassSection
from app.models.students import Guardian, Student, StudentGuardian


def is_management(user: User) -> bool:
    return user.role in MANAGEMENT_ROLES


def staff_id_for(db: Session, user: User) -> int | None:
    return db.scalar(select(StaffProfile.id).where(StaffProfile.user_id == user.id))


def can_teach(db: Session, user: User, section_id: int, subject_id: int | None = None) -> bool:
    if is_management(user):
        return True
    if user.role != Role.teacher:
        return False
    staff_id = staff_id_for(db, user)
    if staff_id is None:
        return False
    if subject_id is not None:
        assigned = db.scalar(
            select(TeachingAssignment.id).where(
                TeachingAssignment.staff_id == staff_id,
                TeachingAssignment.section_id == section_id,
                TeachingAssignment.subject_id == subject_id,
            )
        )
        if assigned:
            return True
    section = db.get(ClassSection, section_id)
    return bool(section and section.class_teacher_id == staff_id)


def assert_can_teach(
    db: Session, user: User, section_id: int, subject_id: int | None = None
) -> None:
    if not can_teach(db, user, section_id, subject_id):
        raise ForbiddenError("You are not assigned to this class or subject")


def can_manage_section(db: Session, user: User, section_id: int) -> bool:
    if is_management(user):
        return True
    if user.role != Role.teacher:
        return False
    staff_id = staff_id_for(db, user)
    if staff_id is None:
        return False
    section = db.get(ClassSection, section_id)
    if section and section.class_teacher_id == staff_id:
        return True
    return bool(
        db.scalar(
            select(TeachingAssignment.id).where(
                TeachingAssignment.staff_id == staff_id,
                TeachingAssignment.section_id == section_id,
            )
        )
    )


def assert_can_manage_section(db: Session, user: User, section_id: int) -> None:
    if not can_manage_section(db, user, section_id):
        raise ForbiddenError("You are not assigned to this class")


def portal_student_ids(db: Session, user: User) -> list[int]:
    if user.role == Role.parent:
        return list(
            db.scalars(
                select(StudentGuardian.student_id)
                .join(Guardian, Guardian.id == StudentGuardian.guardian_id)
                .where(Guardian.user_id == user.id)
            )
        )
    if user.role == Role.student:
        return list(db.scalars(select(Student.id).where(Student.user_id == user.id)))
    return []


def assert_portal_access(db: Session, user: User, student_id: int) -> Student:
    if student_id not in portal_student_ids(db, user):
        raise NotFoundError("Student not found")
    student = db.get(Student, student_id)
    if student is None:
        raise NotFoundError("Student not found")
    return student


def can_view_student(db: Session, user: User, student_id: int) -> bool:
    if user.role in (Role.parent, Role.student):
        return student_id in portal_student_ids(db, user)
    return True
