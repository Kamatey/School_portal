from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import Num, ORMModel, audit, get_or_404, today
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import ConflictError, NotFoundError, ValidationFailed
from app.models.academics import (
    Assessment,
    AssessmentScore,
    Exam,
    ExamScore,
    ResultPublication,
    TermResult,
)
from app.models.core import SchoolProfile, User
from app.models.enums import AssessmentKind, ExamKind, ExamStatus, StudentStatus
from app.models.school import AcademicYear, ClassSection, SchoolClass, Subject, Term
from app.models.students import Student
from app.services import results as result_service
from app.services import scores as score_service
from app.services import sync as sync_service
from app.services.access import assert_can_manage_section, assert_can_teach, is_management
from app.services.pdf import report_card_pdf, transcript_pdf

assessments = APIRouter(prefix="/assessments", tags=["Classwork & tests"])
exams = APIRouter(prefix="/exams", tags=["Examinations"])
results = APIRouter(prefix="/results", tags=["Results & reports"])
bece = APIRouter(prefix="/bece", tags=["BECE mock tracking"])
sync = APIRouter(prefix="/sync", tags=["Offline sync"])


class AssessmentIn(BaseModel):
    title: str = Field(min_length=2, max_length=160)
    kind: AssessmentKind
    section_id: int
    subject_id: int
    term_id: int | None = None
    max_score: Num = Field(gt=0, le=1000)
    assessed_on: date | None = None
    client_id: UUID | None = None


class AssessmentOut(ORMModel):
    id: int
    client_id: UUID | None
    title: str
    kind: AssessmentKind
    section_id: int
    subject_id: int
    term_id: int
    max_score: Num
    assessed_on: date


class ScoreEntry(BaseModel):
    student_id: int
    score: Num = Field(ge=0)


class ScoresIn(BaseModel):
    entries: list[ScoreEntry] = Field(min_length=1, max_length=300)


def current_term_id(db: Session) -> int:
    term_id = db.scalar(select(Term.id).where(Term.is_current))
    if term_id is None:
        raise ValidationFailed("No current term is set")
    return term_id


@assessments.post("", response_model=AssessmentOut, status_code=201)
def create_assessment(
    body: AssessmentIn,
    response: Response,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    if body.client_id:
        existing = db.scalar(select(Assessment).where(Assessment.client_id == body.client_id))
        if existing is not None:
            response.status_code = 200
            return existing
    get_or_404(db, ClassSection, body.section_id, "Section")
    get_or_404(db, Subject, body.subject_id, "Subject")
    assert_can_teach(db, user, body.section_id, body.subject_id)
    term_id = body.term_id or current_term_id(db)
    get_or_404(db, Term, term_id, "Term")
    result_service.ensure_not_published(db, term_id, body.section_id)
    data = body.model_dump()
    data["term_id"] = term_id
    data["assessed_on"] = body.assessed_on or today()
    assessment = Assessment(created_by=user.id, **data)
    db.add(assessment)
    audit(db, user, "assessment.create", "assessment")
    db.commit()
    return assessment


@assessments.get("", response_model=list[AssessmentOut])
def list_assessments(
    section_id: int | None = None,
    subject_id: int | None = None,
    term_id: int | None = None,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    stmt = select(Assessment).order_by(Assessment.assessed_on.desc(), Assessment.id.desc())
    if section_id:
        stmt = stmt.where(Assessment.section_id == section_id)
    if subject_id:
        stmt = stmt.where(Assessment.subject_id == subject_id)
    stmt = stmt.where(Assessment.term_id == (term_id or current_term_id(db)))
    if not is_management(user):
        sections = sync_service.teacher_sections(db, user)
        stmt = stmt.where(Assessment.section_id.in_(sections))
    return db.scalars(stmt.limit(300)).all()


@assessments.get("/{assessment_id}")
def read_assessment(
    assessment_id: int,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    assessment = get_or_404(db, Assessment, assessment_id, "Assessment")
    assert_can_manage_section(db, user, assessment.section_id)
    students = (
        db.scalars(
            select(Student)
            .where(
                Student.section_id == assessment.section_id, Student.status == StudentStatus.active
            )
            .order_by(Student.last_name, Student.first_name)
        )
        .unique()
        .all()
    )
    scores = {
        s.student_id: s
        for s in db.scalars(
            select(AssessmentScore).where(AssessmentScore.assessment_id == assessment_id)
        )
    }
    return {
        "id": assessment.id,
        "title": assessment.title,
        "max_score": assessment.max_score,
        "students": [
            {
                "student_id": s.id,
                "index_number": s.index_number,
                "name": f"{s.first_name} {s.last_name}",
                "score": scores[s.id].score if s.id in scores else None,
            }
            for s in students
        ],
    }


@assessments.put("/{assessment_id}/scores")
def put_assessment_scores(
    assessment_id: int,
    body: ScoresIn,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    assessment = get_or_404(db, Assessment, assessment_id, "Assessment")
    result = score_service.enter_assessment_scores(
        db, user, assessment, [e.model_dump() for e in body.entries]
    )
    audit(db, user, "assessment.scores", "assessment", assessment_id, result)
    db.commit()
    return result


@assessments.delete("/{assessment_id}", status_code=204)
def delete_assessment(
    assessment_id: int,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    assessment = get_or_404(db, Assessment, assessment_id, "Assessment")
    assert_can_teach(db, user, assessment.section_id, assessment.subject_id)
    result_service.ensure_not_published(db, assessment.term_id, assessment.section_id)
    db.delete(assessment)
    audit(db, user, "assessment.delete", "assessment", assessment_id)
    db.commit()


class ExamIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    term_id: int | None = None
    kind: ExamKind
    class_id: int | None = None
    max_score: Num = Field(default=Decimal("100"), gt=0, le=1000)
    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        return self


class ExamOut(ORMModel):
    id: int
    name: str
    term_id: int
    kind: ExamKind
    class_id: int | None
    max_score: Num
    start_date: date | None
    end_date: date | None
    status: ExamStatus


class ExamStatusIn(BaseModel):
    status: ExamStatus


class ExamScoreEntry(BaseModel):
    student_id: int
    subject_id: int
    score: Num = Field(ge=0)


class ExamScoresIn(BaseModel):
    entries: list[ExamScoreEntry] = Field(min_length=1, max_length=500)


@exams.post("", response_model=ExamOut, status_code=201)
def create_exam(
    body: ExamIn,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    term_id = body.term_id or current_term_id(db)
    get_or_404(db, Term, term_id, "Term")
    if body.class_id:
        get_or_404(db, SchoolClass, body.class_id, "Class")
    data = body.model_dump()
    data["term_id"] = term_id
    exam = Exam(**data)
    db.add(exam)
    audit(db, user, "exam.create", "exam", body.name)
    db.commit()
    return exam


@exams.get("", response_model=list[ExamOut])
def list_exams(
    term_id: int | None = None,
    kind: ExamKind | None = None,
    status: ExamStatus | None = None,
    _: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    stmt = select(Exam).order_by(Exam.id.desc())
    if term_id:
        stmt = stmt.where(Exam.term_id == term_id)
    if kind:
        stmt = stmt.where(Exam.kind == kind)
    if status:
        stmt = stmt.where(Exam.status == status)
    return db.scalars(stmt).all()


@exams.post("/{exam_id}/status", response_model=ExamOut)
def set_exam_status(
    exam_id: int,
    body: ExamStatusIn,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    exam = get_or_404(db, Exam, exam_id, "Exam")
    exam.status = body.status
    audit(db, user, "exam.status", "exam", exam_id, {"status": body.status.value})
    db.commit()
    return exam


@exams.put("/{exam_id}/scores")
def put_exam_scores(
    exam_id: int,
    body: ExamScoresIn,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    exam = get_or_404(db, Exam, exam_id, "Exam")
    result = score_service.enter_exam_scores(db, user, exam, [e.model_dump() for e in body.entries])
    audit(db, user, "exam.scores", "exam", exam_id, result)
    db.commit()
    return result


@exams.get("/{exam_id}/scores")
def get_exam_scores(
    exam_id: int,
    section_id: int,
    subject_id: int,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    exam = get_or_404(db, Exam, exam_id, "Exam")
    assert_can_teach(db, user, section_id, subject_id)
    students = (
        db.scalars(
            select(Student)
            .where(Student.section_id == section_id, Student.status == StudentStatus.active)
            .order_by(Student.last_name, Student.first_name)
        )
        .unique()
        .all()
    )
    scores = {
        s.student_id: s.score
        for s in db.scalars(
            select(ExamScore).where(
                ExamScore.exam_id == exam_id, ExamScore.subject_id == subject_id
            )
        )
    }
    return {
        "exam_id": exam_id,
        "max_score": exam.max_score,
        "students": [
            {
                "student_id": s.id,
                "index_number": s.index_number,
                "name": f"{s.first_name} {s.last_name}",
                "score": scores.get(s.id),
            }
            for s in students
        ],
    }


class ComputeIn(BaseModel):
    term_id: int
    section_id: int


@results.post("/compute")
def compute_results(
    body: ComputeIn,
    user: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    assert_can_manage_section(db, user, body.section_id)
    summary = result_service.compute_section_results(db, body.term_id, body.section_id)
    audit(db, user, "results.compute", "class_section", body.section_id, summary)
    db.commit()
    return summary


@results.post("/publish")
def publish_results(
    body: ComputeIn,
    user: User = Depends(require_permission(perm.RESULTS_PUBLISH)),
    db: Session = Depends(get_db),
):
    if not db.scalar(
        select(TermResult.id).where(
            TermResult.term_id == body.term_id, TermResult.section_id == body.section_id
        )
    ):
        raise ConflictError("Compute the results before publishing", code="not_computed")
    if result_service.is_published(db, body.term_id, body.section_id):
        raise ConflictError("Results are already published", code="already_published")
    db.add(
        ResultPublication(term_id=body.term_id, section_id=body.section_id, published_by=user.id)
    )
    audit(db, user, "results.publish", "class_section", body.section_id, {"term": body.term_id})
    db.commit()
    return {"published": True}


@results.post("/unpublish")
def unpublish_results(
    body: ComputeIn,
    user: User = Depends(require_permission(perm.RESULTS_PUBLISH)),
    db: Session = Depends(get_db),
):
    row = db.get(ResultPublication, (body.term_id, body.section_id))
    if row is None:
        raise NotFoundError("These results are not published")
    db.delete(row)
    audit(db, user, "results.unpublish", "class_section", body.section_id, {"term": body.term_id})
    db.commit()
    return {"published": False}


class RemarksIn(BaseModel):
    term_id: int
    student_id: int
    class_teacher_remark: str | None = Field(None, max_length=500)
    headmaster_remark: str | None = Field(None, max_length=500)


@results.put("/remarks")
def set_remarks(
    body: RemarksIn,
    user: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    row = db.scalar(
        select(TermResult).where(
            TermResult.student_id == body.student_id, TermResult.term_id == body.term_id
        )
    )
    if row is None:
        raise NotFoundError("Results have not been generated for this student")
    assert_can_manage_section(db, user, row.section_id)
    result_service.ensure_not_published(db, body.term_id, row.section_id)
    data = body.model_dump(exclude_unset=True)
    if "class_teacher_remark" in data:
        row.class_teacher_remark = data["class_teacher_remark"]
    if "headmaster_remark" in data:
        if not is_management(user):
            raise ValidationFailed(
                "Only the headmaster or director can write the headmaster's remark"
            )
        row.headmaster_remark = data["headmaster_remark"]
    db.commit()
    return {"saved": True}


@results.get("/section")
def section_results(
    term_id: int,
    section_id: int,
    user: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    assert_can_manage_section(db, user, section_id)
    rows = db.execute(
        select(TermResult, Student)
        .join(Student, Student.id == TermResult.student_id)
        .where(TermResult.term_id == term_id, TermResult.section_id == section_id)
        .order_by(TermResult.position, Student.last_name)
    ).all()
    return {
        "published": result_service.is_published(db, term_id, section_id),
        "results": [
            {
                "position": r.position,
                "student_id": s.id,
                "index_number": s.index_number,
                "name": f"{s.first_name} {s.last_name}",
                "total_score": r.total_score,
                "average_score": r.average_score,
                "subjects_count": r.subjects_count,
            }
            for r, s in rows
        ],
    }


@results.get("/report-card/{student_id}")
def report_card(
    student_id: int,
    term_id: int,
    _: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    return result_service.build_report_card(db, student_id, term_id)


@results.get("/report-card/{student_id}/pdf")
def report_card_file(
    student_id: int,
    term_id: int,
    _: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    card = result_service.build_report_card(db, student_id, term_id)
    return Response(
        report_card_pdf(card, db.get(SchoolProfile, 1)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="report-{student_id}-{term_id}.pdf"'},
    )


@results.get("/broadsheet")
def broadsheet(
    term_id: int,
    section_id: int,
    user: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    assert_can_manage_section(db, user, section_id)
    return result_service.build_broadsheet(db, term_id, section_id)


@results.get("/transcript/{student_id}")
def transcript(
    student_id: int,
    _: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    return result_service.build_transcript(db, student_id)


@results.get("/transcript/{student_id}/pdf")
def transcript_file(
    student_id: int,
    _: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    data = result_service.build_transcript(db, student_id)
    return Response(
        transcript_pdf(data, db.get(SchoolProfile, 1)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="transcript-{student_id}.pdf"'},
    )


@bece.get("/mock-analysis")
def bece_analysis(
    academic_year_id: int,
    _: User = Depends(require_permission(perm.RESULTS_READ)),
    db: Session = Depends(get_db),
):
    get_or_404(db, AcademicYear, academic_year_id, "Academic year")
    return result_service.bece_mock_analysis(db, academic_year_id)


class SyncEntry(BaseModel):
    client_id: UUID
    kind: str = Field(pattern="^(assessment|exam)$")
    assessment_id: int | None = None
    assessment_client_id: UUID | None = None
    exam_id: int | None = None
    student_id: int
    subject_id: int | None = None
    score: Num = Field(ge=0)
    client_updated_at: AwareDatetime

    @model_validator(mode="after")
    def target_present(self):
        if self.kind == "assessment" and not (self.assessment_id or self.assessment_client_id):
            raise ValueError("assessment_id or assessment_client_id is required")
        if self.kind == "exam" and not (self.exam_id and self.subject_id):
            raise ValueError("exam_id and subject_id are required")
        return self


class SyncScoresIn(BaseModel):
    device_id: str | None = Field(None, max_length=80)
    entries: list[SyncEntry] = Field(min_length=1, max_length=1000)


@sync.post("/scores")
def push_scores(
    body: SyncScoresIn,
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    ordered = sorted(body.entries, key=lambda e: e.client_updated_at)
    outcomes = [sync_service.apply_score_entry(db, user, e.model_dump()) for e in ordered]
    audit(
        db,
        user,
        "sync.scores",
        "device",
        body.device_id,
        {"entries": len(outcomes), "applied": sum(o["status"] == "applied" for o in outcomes)},
    )
    db.commit()
    summary: dict[str, int] = {}
    for outcome in outcomes:
        summary[outcome["status"]] = summary.get(outcome["status"], 0) + 1
    return {"results": outcomes, "summary": summary}


@sync.get("/bootstrap")
def bootstrap(
    since: datetime | None = Query(None),
    user: User = Depends(require_permission(perm.SCORES_WRITE)),
    db: Session = Depends(get_db),
):
    return sync_service.bootstrap_payload(db, user, since)
