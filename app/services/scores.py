from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, ValidationFailed
from app.models.academics import Assessment, AssessmentScore, Exam, ExamScore
from app.models.core import User
from app.models.enums import ExamStatus, StudentStatus
from app.models.school import ClassSection
from app.models.students import Student
from app.services.access import assert_can_teach
from app.services.results import ensure_not_published, q2


def clean_score(score: Decimal, maximum: Decimal) -> Decimal:
    value = q2(score)
    if value < 0:
        raise ValidationFailed("Score cannot be negative", code="invalid_score")
    if value > maximum:
        raise ValidationFailed(
            f"Score {value} is above the maximum of {maximum}", code="invalid_score"
        )
    return value


def upsert_assessment_score(
    db: Session, assessment: Assessment, student_id: int, score: Decimal, user: User | None
) -> tuple[AssessmentScore, bool]:
    value = clean_score(score, assessment.max_score)
    row = db.scalar(
        select(AssessmentScore).where(
            AssessmentScore.assessment_id == assessment.id, AssessmentScore.student_id == student_id
        )
    )
    created = row is None
    if row is None:
        row = AssessmentScore(assessment_id=assessment.id, student_id=student_id, score=value)
        db.add(row)
    else:
        row.score = value
    row.entered_by = user.id if user else None
    db.flush()
    return row, created


def upsert_exam_score(
    db: Session, exam: Exam, student_id: int, subject_id: int, score: Decimal, user: User | None
) -> tuple[ExamScore, bool]:
    value = clean_score(score, exam.max_score)
    row = db.scalar(
        select(ExamScore).where(
            ExamScore.exam_id == exam.id,
            ExamScore.student_id == student_id,
            ExamScore.subject_id == subject_id,
        )
    )
    created = row is None
    if row is None:
        row = ExamScore(exam_id=exam.id, student_id=student_id, subject_id=subject_id, score=value)
        db.add(row)
    else:
        row.score = value
    row.entered_by = user.id if user else None
    db.flush()
    return row, created


def active_students_in_section(db: Session, section_id: int, student_ids: list[int]) -> set[int]:
    return set(
        db.scalars(
            select(Student.id).where(
                Student.id.in_(student_ids),
                Student.section_id == section_id,
                Student.status == StudentStatus.active,
            )
        )
    )


def enter_assessment_scores(
    db: Session, user: User, assessment: Assessment, entries: list[dict]
) -> dict:
    assert_can_teach(db, user, assessment.section_id, assessment.subject_id)
    ensure_not_published(db, assessment.term_id, assessment.section_id)
    ids = [e["student_id"] for e in entries]
    if len(set(ids)) != len(ids):
        raise ValidationFailed("A student appears more than once")
    valid = active_students_in_section(db, assessment.section_id, ids)
    invalid = set(ids) - valid
    if invalid:
        raise ValidationFailed(
            f"Students not active in this class: {sorted(invalid)}", code="invalid_students"
        )
    created = updated = 0
    for entry in entries:
        _, was_created = upsert_assessment_score(
            db, assessment, entry["student_id"], entry["score"], user
        )
        created += was_created
        updated += not was_created
    return {"created": created, "updated": updated}


def assert_exam_open(exam: Exam) -> None:
    if exam.status != ExamStatus.open:
        raise ConflictError(
            f"Marks can only be entered while the exam is open (currently {exam.status.value})",
            code="exam_not_open",
        )


def check_exam_entry(db: Session, user: User, exam: Exam, student_id: int, subject_id: int) -> int:
    student = db.get(Student, student_id)
    if student is None or student.status != StudentStatus.active or student.section_id is None:
        raise ValidationFailed(f"Student {student_id} is not active", code="invalid_students")
    section = db.get(ClassSection, student.section_id)
    if exam.class_id and section.class_id != exam.class_id:
        raise ValidationFailed(
            f"Student {student_id} is not in the class this exam is for", code="invalid_students"
        )
    assert_can_teach(db, user, section.id, subject_id)
    ensure_not_published(db, exam.term_id, section.id)
    return section.id


def enter_exam_scores(db: Session, user: User, exam: Exam, entries: list[dict]) -> dict:
    assert_exam_open(exam)
    keys = [(e["student_id"], e["subject_id"]) for e in entries]
    if len(set(keys)) != len(keys):
        raise ValidationFailed("A student and subject pair appears more than once")
    created = updated = 0
    for entry in entries:
        check_exam_entry(db, user, exam, entry["student_id"], entry["subject_id"])
        _, was_created = upsert_exam_score(
            db, exam, entry["student_id"], entry["subject_id"], entry["score"], user
        )
        created += was_created
        updated += not was_created
    return {"created": created, "updated": updated}
