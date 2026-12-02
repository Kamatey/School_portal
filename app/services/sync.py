from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError, ValidationFailed
from app.core.security import utcnow
from app.models.academics import (
    Assessment,
    AssessmentScore,
    Exam,
    ExamScore,
    GradeBoundary,
    SyncReceipt,
)
from app.models.core import User
from app.models.enums import ExamStatus, Role, StudentStatus
from app.models.hr import TeachingAssignment
from app.models.school import AcademicYear, ClassSection, Subject, Term
from app.models.students import Student
from app.services import scores as score_service
from app.services.access import assert_can_teach, is_management, staff_id_for
from app.services.results import ensure_not_published


def _record(db: Session, client_id: UUID, user: User, kind: str, outcome: str, detail: str | None):
    db.add(
        SyncReceipt(
            client_id=client_id,
            user_id=user.id,
            kind=kind,
            outcome=outcome,
            detail=(detail or "")[:255],
        )
    )
    db.flush()


def apply_score_entry(db: Session, user: User, entry: dict) -> dict:
    client_id: UUID = entry["client_id"]
    previous = db.get(SyncReceipt, client_id)
    if previous is not None:
        return {
            "client_id": str(client_id),
            "status": previous.outcome,
            "duplicate": True,
            "detail": previous.detail,
        }
    kind = entry["kind"]
    client_time: datetime = entry["client_updated_at"]
    try:
        with db.begin_nested():
            if kind == "assessment":
                assessment = _resolve_assessment(db, entry)
                assert_can_teach(db, user, assessment.section_id, assessment.subject_id)
                ensure_not_published(db, assessment.term_id, assessment.section_id)
                valid = score_service.active_students_in_section(
                    db, assessment.section_id, [entry["student_id"]]
                )
                if entry["student_id"] not in valid:
                    raise ValidationFailed(
                        "Student is not active in this class", code="invalid_students"
                    )
                score_service.clean_score(entry["score"], assessment.max_score)
                existing = db.scalar(
                    select(AssessmentScore).where(
                        AssessmentScore.assessment_id == assessment.id,
                        AssessmentScore.student_id == entry["student_id"],
                    )
                )
                if _is_conflict(existing, client_time, entry["score"]):
                    result = _conflict(client_id, existing.score, existing.updated_at)
                    _record(db, client_id, user, kind, "conflict", "server value is newer")
                    return result
                score_service.upsert_assessment_score(
                    db, assessment, entry["student_id"], entry["score"], user
                )
            else:
                exam = db.get(Exam, entry.get("exam_id") or 0)
                if exam is None:
                    raise NotFoundError("Exam not found")
                score_service.assert_exam_open(exam)
                if entry.get("subject_id") is None:
                    raise ValidationFailed("subject_id is required for exam scores")
                score_service.check_exam_entry(
                    db, user, exam, entry["student_id"], entry["subject_id"]
                )
                score_service.clean_score(entry["score"], exam.max_score)
                existing = db.scalar(
                    select(ExamScore).where(
                        ExamScore.exam_id == exam.id,
                        ExamScore.student_id == entry["student_id"],
                        ExamScore.subject_id == entry["subject_id"],
                    )
                )
                if _is_conflict(existing, client_time, entry["score"]):
                    result = _conflict(client_id, existing.score, existing.updated_at)
                    _record(db, client_id, user, kind, "conflict", "server value is newer")
                    return result
                score_service.upsert_exam_score(
                    db, exam, entry["student_id"], entry["subject_id"], entry["score"], user
                )
            _record(db, client_id, user, kind, "applied", None)
        return {"client_id": str(client_id), "status": "applied", "duplicate": False}
    except AppError as exc:
        with db.begin_nested():
            _record(db, client_id, user, kind, "rejected", f"{exc.code}: {exc.message}")
        return {
            "client_id": str(client_id),
            "status": "rejected",
            "duplicate": False,
            "detail": f"{exc.code}: {exc.message}",
        }


def _is_conflict(existing, client_time: datetime, new_score: Decimal) -> bool:
    if existing is None:
        return False
    return existing.updated_at > client_time and Decimal(existing.score) != Decimal(new_score)


def _conflict(client_id: UUID, server_score: Decimal, server_time: datetime) -> dict:
    return {
        "client_id": str(client_id),
        "status": "conflict",
        "duplicate": False,
        "server_score": float(server_score),
        "server_updated_at": server_time.isoformat(),
    }


def _resolve_assessment(db: Session, entry: dict) -> Assessment:
    assessment = None
    if entry.get("assessment_id"):
        assessment = db.get(Assessment, entry["assessment_id"])
    elif entry.get("assessment_client_id"):
        assessment = db.scalar(
            select(Assessment).where(Assessment.client_id == entry["assessment_client_id"])
        )
    if assessment is None:
        raise NotFoundError("Assessment not found")
    return assessment


def teacher_sections(db: Session, user: User) -> list[int]:
    if is_management(user):
        return list(db.scalars(select(ClassSection.id)))
    if user.role != Role.teacher:
        return []
    staff_id = staff_id_for(db, user)
    if staff_id is None:
        return []
    assigned = set(
        db.scalars(
            select(TeachingAssignment.section_id).where(TeachingAssignment.staff_id == staff_id)
        )
    )
    class_teacher = set(
        db.scalars(select(ClassSection.id).where(ClassSection.class_teacher_id == staff_id))
    )
    return sorted(assigned | class_teacher)


def bootstrap_payload(db: Session, user: User, since: datetime | None) -> dict:
    now = utcnow()
    section_ids = teacher_sections(db, user)
    term = db.scalar(select(Term).where(Term.is_current))
    year = db.scalar(select(AcademicYear).where(AcademicYear.is_current))
    sections = list(db.scalars(select(ClassSection).where(ClassSection.id.in_(section_ids))))
    student_stmt = select(Student).where(
        Student.section_id.in_(section_ids), Student.status == StudentStatus.active
    )
    if since:
        student_stmt = student_stmt.where(Student.updated_at > since)
    students = list(db.scalars(student_stmt).unique())
    assessments_stmt = select(Assessment).where(Assessment.section_id.in_(section_ids))
    if term:
        assessments_stmt = assessments_stmt.where(Assessment.term_id == term.id)
    if since:
        assessments_stmt = assessments_stmt.where(Assessment.updated_at > since)
    assessments = list(db.scalars(assessments_stmt))
    assessment_ids = [a.id for a in assessments]
    scores_stmt = select(AssessmentScore).where(AssessmentScore.assessment_id.in_(assessment_ids))
    if since:
        scores_stmt = scores_stmt.where(AssessmentScore.updated_at > since)
    scores = list(db.scalars(scores_stmt)) if assessment_ids else []
    exams_stmt = select(Exam).where(Exam.status == ExamStatus.open)
    if term:
        exams_stmt = exams_stmt.where(Exam.term_id == term.id)
    exams = list(db.scalars(exams_stmt))
    return {
        "server_time": now.isoformat(),
        "full_refresh": since is None,
        "academic_year": {"id": year.id, "name": year.name} if year else None,
        "term": {"id": term.id, "name": term.name} if term else None,
        "sections": [{"id": s.id, "name": s.full_name, "class_id": s.class_id} for s in sections],
        "subjects": [
            {"id": s.id, "name": s.name, "code": s.code} for s in db.scalars(select(Subject))
        ],
        "students": [
            {
                "id": s.id,
                "index_number": s.index_number,
                "first_name": s.first_name,
                "last_name": s.last_name,
                "section_id": s.section_id,
            }
            for s in students
        ],
        "assessments": [
            {
                "id": a.id,
                "client_id": str(a.client_id) if a.client_id else None,
                "title": a.title,
                "kind": a.kind.value,
                "section_id": a.section_id,
                "subject_id": a.subject_id,
                "term_id": a.term_id,
                "max_score": float(a.max_score),
                "assessed_on": a.assessed_on.isoformat(),
            }
            for a in assessments
        ],
        "scores": [
            {
                "assessment_id": s.assessment_id,
                "student_id": s.student_id,
                "score": float(s.score),
                "updated_at": s.updated_at.isoformat(),
            }
            for s in scores
        ],
        "open_exams": [
            {"id": e.id, "name": e.name, "kind": e.kind.value, "max_score": float(e.max_score)}
            for e in exams
        ],
        "grade_scales": [
            {
                "scheme": g.scheme,
                "min_score": g.min_score,
                "max_score": g.max_score,
                "grade": g.grade,
                "remark": g.remark,
            }
            for g in db.scalars(select(GradeBoundary))
        ],
    }
