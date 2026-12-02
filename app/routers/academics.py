from datetime import date, time

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import Num, ORMModel, audit, get_or_404, today
from app.core.database import get_db
from app.core.deps import current_user, require_permission
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationFailed
from app.core.security import utcnow
from app.core.storage import DOCUMENT_TYPES, delete_file, file_response, save_upload
from app.models.academics import (
    Exam,
    ExamTimetableEntry,
    Homework,
    HomeworkSubmission,
    LessonNote,
    TimetableEntry,
)
from app.models.core import User
from app.models.enums import Role, StudentStatus
from app.models.hr import StaffProfile
from app.models.school import ClassSection, SchoolClass, Subject, Term
from app.models.students import Student
from app.services.access import (
    assert_can_manage_section,
    assert_can_teach,
    assert_portal_access,
    is_management,
    portal_student_ids,
    staff_id_for,
)

timetable = APIRouter(prefix="/timetable", tags=["Timetable"])
notes = APIRouter(prefix="/lesson-notes", tags=["Lesson notes"])
homework = APIRouter(prefix="/homework", tags=["Homework"])


class TimetableIn(BaseModel):
    term_id: int
    section_id: int
    subject_id: int
    teacher_id: int | None = None
    day_of_week: int = Field(ge=1, le=7)
    start_time: time
    end_time: time
    room: str | None = Field(None, max_length=60)

    @model_validator(mode="after")
    def valid_times(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class TimetableOut(ORMModel):
    id: int
    term_id: int
    section_id: int
    subject_id: int
    teacher_id: int | None
    day_of_week: int
    start_time: time
    end_time: time
    room: str | None


def _check_timetable_conflicts(
    db: Session, body: TimetableIn, exclude_id: int | None = None
) -> None:
    base = select(TimetableEntry.id).where(
        TimetableEntry.term_id == body.term_id,
        TimetableEntry.day_of_week == body.day_of_week,
        TimetableEntry.start_time < body.end_time,
        TimetableEntry.end_time > body.start_time,
    )
    if exclude_id:
        base = base.where(TimetableEntry.id != exclude_id)
    if db.scalar(base.where(TimetableEntry.section_id == body.section_id)):
        raise ConflictError("This class already has a lesson at that time", code="class_clash")
    if body.teacher_id and db.scalar(base.where(TimetableEntry.teacher_id == body.teacher_id)):
        raise ConflictError("This teacher already has a lesson at that time", code="teacher_clash")


def _validate_timetable_refs(db: Session, body: TimetableIn) -> None:
    get_or_404(db, Term, body.term_id, "Term")
    get_or_404(db, ClassSection, body.section_id, "Section")
    get_or_404(db, Subject, body.subject_id, "Subject")
    if body.teacher_id:
        get_or_404(db, StaffProfile, body.teacher_id, "Teacher")


@timetable.post("", response_model=TimetableOut, status_code=201)
def create_entry(
    body: TimetableIn,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    _validate_timetable_refs(db, body)
    _check_timetable_conflicts(db, body)
    entry = TimetableEntry(**body.model_dump())
    db.add(entry)
    audit(db, user, "timetable.create", "timetable_entry")
    db.commit()
    return entry


@timetable.put("/{entry_id}", response_model=TimetableOut)
def update_entry(
    entry_id: int,
    body: TimetableIn,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    entry = get_or_404(db, TimetableEntry, entry_id, "Timetable entry")
    _validate_timetable_refs(db, body)
    _check_timetable_conflicts(db, body, exclude_id=entry_id)
    for key, value in body.model_dump().items():
        setattr(entry, key, value)
    audit(db, user, "timetable.update", "timetable_entry", entry_id)
    db.commit()
    return entry


@timetable.delete("/{entry_id}", status_code=204)
def delete_entry(
    entry_id: int,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    entry = get_or_404(db, TimetableEntry, entry_id, "Timetable entry")
    db.delete(entry)
    audit(db, user, "timetable.delete", "timetable_entry", entry_id)
    db.commit()


def _resolve_term(db: Session, term_id: int | None) -> int:
    if term_id:
        return term_id
    current = db.scalar(select(Term.id).where(Term.is_current))
    if current is None:
        raise ValidationFailed("No current term is set. Pass term_id")
    return current


def _ordered(db: Session, stmt):
    return db.scalars(
        stmt.order_by(TimetableEntry.day_of_week, TimetableEntry.start_time, TimetableEntry.id)
    ).all()


@timetable.get("/class/{section_id}", response_model=list[TimetableOut])
def class_timetable(
    section_id: int,
    term_id: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if user.role in (Role.parent, Role.student):
        ids = portal_student_ids(db, user)
        allowed = set(
            db.scalars(select(Student.section_id).where(Student.id.in_(ids))) if ids else []
        )
        if section_id not in allowed:
            raise NotFoundError("Class not found")
    term = _resolve_term(db, term_id)
    return _ordered(
        db,
        select(TimetableEntry).where(
            TimetableEntry.section_id == section_id, TimetableEntry.term_id == term
        ),
    )


@timetable.get("/teacher/{staff_id}", response_model=list[TimetableOut])
def teacher_timetable(
    staff_id: int,
    term_id: int | None = None,
    user: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    term = _resolve_term(db, term_id)
    return _ordered(
        db,
        select(TimetableEntry).where(
            TimetableEntry.teacher_id == staff_id, TimetableEntry.term_id == term
        ),
    )


@timetable.get("/me", response_model=list[TimetableOut])
def my_timetable(
    term_id: int | None = None,
    user: User = Depends(require_permission(perm.STUDENTS_READ)),
    db: Session = Depends(get_db),
):
    staff_id = staff_id_for(db, user)
    if staff_id is None:
        raise NotFoundError("You do not have a staff profile")
    term = _resolve_term(db, term_id)
    return _ordered(
        db,
        select(TimetableEntry).where(
            TimetableEntry.teacher_id == staff_id, TimetableEntry.term_id == term
        ),
    )


class ExamTimetableIn(BaseModel):
    class_id: int
    subject_id: int
    exam_date: date
    start_time: time
    end_time: time
    venue: str | None = None

    @model_validator(mode="after")
    def valid_times(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class ExamTimetableOut(ORMModel):
    id: int
    exam_id: int
    class_id: int
    subject_id: int
    exam_date: date
    start_time: time
    end_time: time
    venue: str | None


exam_timetable = APIRouter(prefix="/exams", tags=["Timetable"])


@exam_timetable.post("/{exam_id}/timetable", response_model=ExamTimetableOut, status_code=201)
def add_exam_slot(
    exam_id: int,
    body: ExamTimetableIn,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    exam = get_or_404(db, Exam, exam_id, "Exam")
    get_or_404(db, SchoolClass, body.class_id, "Class")
    get_or_404(db, Subject, body.subject_id, "Subject")
    if exam.class_id and exam.class_id != body.class_id:
        raise ValidationFailed("This exam is not for that class")
    if exam.start_date and body.exam_date < exam.start_date:
        raise ValidationFailed("Exam date is before the exam period starts")
    if exam.end_date and body.exam_date > exam.end_date:
        raise ValidationFailed("Exam date is after the exam period ends")
    clash = db.scalar(
        select(ExamTimetableEntry.id).where(
            ExamTimetableEntry.exam_id == exam_id,
            ExamTimetableEntry.class_id == body.class_id,
            ExamTimetableEntry.exam_date == body.exam_date,
            ExamTimetableEntry.start_time < body.end_time,
            ExamTimetableEntry.end_time > body.start_time,
        )
    )
    if clash:
        raise ConflictError("The class already has a paper at that time", code="class_clash")
    duplicate = db.scalar(
        select(ExamTimetableEntry.id).where(
            ExamTimetableEntry.exam_id == exam_id,
            ExamTimetableEntry.class_id == body.class_id,
            ExamTimetableEntry.subject_id == body.subject_id,
        )
    )
    if duplicate:
        raise ConflictError("This subject is already on the exam timetable for the class")
    entry = ExamTimetableEntry(exam_id=exam_id, **body.model_dump())
    db.add(entry)
    audit(db, user, "exam_timetable.create", "exam", exam_id)
    db.commit()
    return entry


@exam_timetable.get("/{exam_id}/timetable", response_model=list[ExamTimetableOut])
def list_exam_slots(
    exam_id: int,
    class_id: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    get_or_404(db, Exam, exam_id, "Exam")
    stmt = select(ExamTimetableEntry).where(ExamTimetableEntry.exam_id == exam_id)
    if class_id:
        stmt = stmt.where(ExamTimetableEntry.class_id == class_id)
    return db.scalars(
        stmt.order_by(ExamTimetableEntry.exam_date, ExamTimetableEntry.start_time)
    ).all()


@exam_timetable.delete("/{exam_id}/timetable/{entry_id}", status_code=204)
def delete_exam_slot(
    exam_id: int,
    entry_id: int,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    entry = get_or_404(db, ExamTimetableEntry, entry_id, "Exam timetable entry")
    if entry.exam_id != exam_id:
        raise NotFoundError("Exam timetable entry not found")
    db.delete(entry)
    db.commit()


class NoteOut(ORMModel):
    id: int
    teacher_id: int
    term_id: int
    subject_id: int
    class_id: int
    week: int | None
    title: str
    content: str | None
    original_filename: str | None
    has_file: bool = False
    reviewed: bool


def _note_out(note: LessonNote) -> dict:
    return {
        "id": note.id,
        "teacher_id": note.teacher_id,
        "term_id": note.term_id,
        "subject_id": note.subject_id,
        "class_id": note.class_id,
        "week": note.week,
        "title": note.title,
        "content": note.content,
        "original_filename": note.original_filename,
        "has_file": bool(note.file_path),
        "reviewed": note.reviewed,
    }


@notes.post("", response_model=NoteOut, status_code=201)
async def upload_note(
    term_id: int = Form(...),
    subject_id: int = Form(...),
    class_id: int = Form(...),
    title: str = Form(..., min_length=2, max_length=200),
    week: int | None = Form(None, ge=1, le=20),
    content: str | None = Form(None),
    file: UploadFile | None = File(None),
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, Term, term_id, "Term")
    get_or_404(db, Subject, subject_id, "Subject")
    get_or_404(db, SchoolClass, class_id, "Class")
    if not content and file is None:
        raise ValidationFailed("Provide note text or attach a file")
    path = original = None
    if file is not None:
        path, original = await save_upload(file, "lesson-notes", DOCUMENT_TYPES)
    note = LessonNote(
        teacher_id=user.id,
        term_id=term_id,
        subject_id=subject_id,
        class_id=class_id,
        week=week,
        title=title,
        content=content,
        file_path=path,
        original_filename=original,
    )
    db.add(note)
    db.commit()
    return _note_out(note)


@notes.get("", response_model=list[NoteOut])
def list_notes(
    term_id: int | None = None,
    subject_id: int | None = None,
    class_id: int | None = None,
    teacher_id: int | None = None,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    stmt = select(LessonNote).order_by(LessonNote.id.desc())
    if not is_management(user):
        stmt = stmt.where(LessonNote.teacher_id == user.id)
    elif teacher_id:
        stmt = stmt.where(LessonNote.teacher_id == teacher_id)
    if term_id:
        stmt = stmt.where(LessonNote.term_id == term_id)
    if subject_id:
        stmt = stmt.where(LessonNote.subject_id == subject_id)
    if class_id:
        stmt = stmt.where(LessonNote.class_id == class_id)
    return [_note_out(n) for n in db.scalars(stmt.limit(300))]


def _own_or_management_note(db: Session, user: User, note_id: int) -> LessonNote:
    note = get_or_404(db, LessonNote, note_id, "Lesson note")
    if note.teacher_id != user.id and not is_management(user):
        raise NotFoundError("Lesson note not found")
    return note


@notes.get("/{note_id}/file")
def download_note(
    note_id: int,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    note = _own_or_management_note(db, user, note_id)
    return file_response(note.file_path, note.original_filename)


@notes.post("/{note_id}/review", response_model=NoteOut)
def review_note(
    note_id: int,
    user: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    note = get_or_404(db, LessonNote, note_id, "Lesson note")
    note.reviewed = True
    audit(db, user, "lesson_note.review", "lesson_note", note_id)
    db.commit()
    return _note_out(note)


@notes.delete("/{note_id}", status_code=204)
def delete_note(
    note_id: int,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    note = _own_or_management_note(db, user, note_id)
    path = note.file_path
    db.delete(note)
    db.commit()
    delete_file(path)


class HomeworkOut(ORMModel):
    id: int
    section_id: int
    subject_id: int
    term_id: int
    teacher_id: int
    title: str
    description: str | None
    due_date: date
    max_score: Num
    original_filename: str | None
    has_file: bool = False


def homework_out(hw: Homework) -> dict:
    return {
        "id": hw.id,
        "section_id": hw.section_id,
        "subject_id": hw.subject_id,
        "term_id": hw.term_id,
        "teacher_id": hw.teacher_id,
        "title": hw.title,
        "description": hw.description,
        "due_date": hw.due_date,
        "max_score": hw.max_score,
        "original_filename": hw.original_filename,
        "has_file": bool(hw.file_path),
    }


@homework.post("", response_model=HomeworkOut, status_code=201)
async def create_homework(
    section_id: int = Form(...),
    subject_id: int = Form(...),
    title: str = Form(..., min_length=2, max_length=200),
    due_date: date = Form(...),
    description: str | None = Form(None),
    max_score: float = Form(10, gt=0, le=1000),
    term_id: int | None = Form(None),
    file: UploadFile | None = File(None),
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, ClassSection, section_id, "Section")
    get_or_404(db, Subject, subject_id, "Subject")
    assert_can_teach(db, user, section_id, subject_id)
    if due_date < today():
        raise ValidationFailed("Due date cannot be in the past")
    term = _resolve_term(db, term_id)
    path = original = None
    if file is not None:
        path, original = await save_upload(file, "homework", DOCUMENT_TYPES)
    hw = Homework(
        section_id=section_id,
        subject_id=subject_id,
        term_id=term,
        teacher_id=user.id,
        title=title,
        description=description,
        due_date=due_date,
        max_score=max_score,
        file_path=path,
        original_filename=original,
    )
    db.add(hw)
    db.commit()
    return homework_out(hw)


@homework.get("", response_model=list[HomeworkOut])
def list_homework(
    section_id: int | None = None,
    subject_id: int | None = None,
    term_id: int | None = None,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    stmt = select(Homework).order_by(Homework.due_date.desc(), Homework.id.desc())
    if not is_management(user):
        stmt = stmt.where(Homework.teacher_id == user.id)
    if section_id:
        stmt = stmt.where(Homework.section_id == section_id)
    if subject_id:
        stmt = stmt.where(Homework.subject_id == subject_id)
    if term_id:
        stmt = stmt.where(Homework.term_id == term_id)
    return [homework_out(h) for h in db.scalars(stmt.limit(300))]


@homework.get("/{homework_id}/file")
def download_homework_file(
    homework_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    hw = get_or_404(db, Homework, homework_id, "Homework")
    if user.role in (Role.parent, Role.student):
        ids = portal_student_ids(db, user)
        sections = set(db.scalars(select(Student.section_id).where(Student.id.in_(ids))))
        if hw.section_id not in sections:
            raise NotFoundError("Homework not found")
    return file_response(hw.file_path, hw.original_filename)


@homework.delete("/{homework_id}", status_code=204)
def delete_homework(
    homework_id: int,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    hw = get_or_404(db, Homework, homework_id, "Homework")
    if hw.teacher_id != user.id and not is_management(user):
        raise ForbiddenError("Only the teacher who set this homework can delete it")
    db.delete(hw)
    db.commit()


@homework.get("/{homework_id}/submissions")
def list_submissions(
    homework_id: int,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    hw = get_or_404(db, Homework, homework_id, "Homework")
    assert_can_manage_section(db, user, hw.section_id)
    students = (
        db.scalars(
            select(Student)
            .where(Student.section_id == hw.section_id, Student.status == StudentStatus.active)
            .order_by(Student.last_name, Student.first_name)
        )
        .unique()
        .all()
    )
    subs = {
        s.student_id: s
        for s in db.scalars(
            select(HomeworkSubmission).where(HomeworkSubmission.homework_id == homework_id)
        )
    }
    return {
        "homework_id": homework_id,
        "max_score": hw.max_score,
        "students": [
            {
                "student_id": s.id,
                "name": f"{s.first_name} {s.last_name}",
                "submitted": s.id in subs,
                "is_late": subs[s.id].is_late if s.id in subs else None,
                "submitted_at": subs[s.id].submitted_at if s.id in subs else None,
                "text": subs[s.id].text if s.id in subs else None,
                "has_file": bool(subs[s.id].file_path) if s.id in subs else False,
                "score": subs[s.id].score if s.id in subs else None,
                "feedback": subs[s.id].feedback if s.id in subs else None,
            }
            for s in students
        ],
    }


class MarkIn(BaseModel):
    score: Num = Field(ge=0)
    feedback: str | None = None


@homework.put("/{homework_id}/submissions/{student_id}/mark")
def mark_submission(
    homework_id: int,
    student_id: int,
    body: MarkIn,
    user: User = Depends(require_permission(perm.ACADEMICS_WRITE)),
    db: Session = Depends(get_db),
):
    hw = get_or_404(db, Homework, homework_id, "Homework")
    assert_can_teach(db, user, hw.section_id, hw.subject_id)
    sub = db.scalar(
        select(HomeworkSubmission).where(
            HomeworkSubmission.homework_id == homework_id,
            HomeworkSubmission.student_id == student_id,
        )
    )
    if sub is None:
        raise NotFoundError("This student has not submitted the homework")
    if body.score > hw.max_score:
        raise ValidationFailed(f"Score cannot exceed {hw.max_score}")
    sub.score = body.score
    sub.feedback = body.feedback
    sub.marked_by = user.id
    db.commit()
    return {"student_id": student_id, "score": sub.score, "feedback": sub.feedback}


@homework.get("/{homework_id}/submissions/{student_id}/file")
def download_submission(
    homework_id: int,
    student_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    hw = get_or_404(db, Homework, homework_id, "Homework")
    if user.role in (Role.parent, Role.student):
        assert_portal_access(db, user, student_id)
    else:
        assert_can_manage_section(db, user, hw.section_id)
    sub = db.scalar(
        select(HomeworkSubmission).where(
            HomeworkSubmission.homework_id == homework_id,
            HomeworkSubmission.student_id == student_id,
        )
    )
    if sub is None:
        raise NotFoundError("Submission not found")
    return file_response(sub.file_path, sub.original_filename)


async def submit_homework_for(
    db: Session,
    homework_id: int,
    student: Student,
    text: str | None,
    file: UploadFile | None,
) -> HomeworkSubmission:
    hw = get_or_404(db, Homework, homework_id, "Homework")
    if student.section_id != hw.section_id:
        raise NotFoundError("Homework not found")
    if not text and file is None:
        raise ValidationFailed("Provide an answer or attach a file")
    existing = db.scalar(
        select(HomeworkSubmission).where(
            HomeworkSubmission.homework_id == homework_id,
            HomeworkSubmission.student_id == student.id,
        )
    )
    if existing is not None and existing.score is not None:
        raise ConflictError("This homework has already been marked", code="already_marked")
    path = original = None
    if file is not None:
        path, original = await save_upload(file, "submissions", DOCUMENT_TYPES)
    late = today() > hw.due_date
    if existing is None:
        existing = HomeworkSubmission(homework_id=homework_id, student_id=student.id)
        db.add(existing)
    else:
        delete_file(existing.file_path)
    existing.text = text
    existing.file_path = path
    existing.original_filename = original
    existing.is_late = late
    existing.submitted_at = utcnow()
    db.flush()
    return existing
