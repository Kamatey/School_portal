import uuid
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_column
from app.models.enums import AssessmentKind, ExamKind, ExamStatus


class TimetableEntry(Base, TimestampMixin):
    __tablename__ = "timetable_entries"
    __table_args__ = (
        CheckConstraint("end_time > start_time", name="valid_times"),
        CheckConstraint("day_of_week BETWEEN 1 AND 7", name="valid_day"),
        Index("ix_timetable_section_day", "term_id", "section_id", "day_of_week"),
        Index("ix_timetable_teacher_day", "term_id", "teacher_id", "day_of_week"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"))
    section_id: Mapped[int] = mapped_column(ForeignKey("class_sections.id", ondelete="CASCADE"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id", ondelete="RESTRICT"))
    teacher_id: Mapped[int | None] = mapped_column(
        ForeignKey("staff_profiles.id", ondelete="SET NULL")
    )
    day_of_week: Mapped[int] = mapped_column(Integer)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    room: Mapped[str | None] = mapped_column(String(60))


class Exam(Base, TimestampMixin):
    __tablename__ = "exams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[ExamKind] = mapped_column(enum_column(ExamKind))
    class_id: Mapped[int | None] = mapped_column(ForeignKey("school_classes.id"))
    max_score: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("100"))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[ExamStatus] = mapped_column(enum_column(ExamStatus), default=ExamStatus.draft)


class ExamTimetableEntry(Base, TimestampMixin):
    __tablename__ = "exam_timetable_entries"
    __table_args__ = (CheckConstraint("end_time > start_time", name="valid_times"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"), index=True)
    class_id: Mapped[int] = mapped_column(ForeignKey("school_classes.id"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    exam_date: Mapped[date] = mapped_column(Date)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    venue: Mapped[str | None] = mapped_column(String(100))


class ExamScore(Base, TimestampMixin):
    __tablename__ = "exam_scores"
    __table_args__ = (
        UniqueConstraint("exam_id", "student_id", "subject_id"),
        CheckConstraint("score >= 0", name="non_negative"),
        Index("ix_exam_scores_student", "student_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"))
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    score: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    entered_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class Assessment(Base, TimestampMixin):
    __tablename__ = "assessments"
    __table_args__ = (Index("ix_assessments_lookup", "term_id", "section_id", "subject_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    title: Mapped[str] = mapped_column(String(160))
    kind: Mapped[AssessmentKind] = mapped_column(enum_column(AssessmentKind))
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"))
    section_id: Mapped[int] = mapped_column(ForeignKey("class_sections.id", ondelete="CASCADE"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    max_score: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    assessed_on: Mapped[date] = mapped_column(Date)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class AssessmentScore(Base, TimestampMixin):
    __tablename__ = "assessment_scores"
    __table_args__ = (
        UniqueConstraint("assessment_id", "student_id"),
        CheckConstraint("score >= 0", name="non_negative"),
        Index("ix_assessment_scores_student", "student_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    assessment_id: Mapped[int] = mapped_column(ForeignKey("assessments.id", ondelete="CASCADE"))
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    score: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    entered_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class GradeBoundary(Base):
    __tablename__ = "grade_boundaries"
    __table_args__ = (
        UniqueConstraint("scheme", "grade"),
        CheckConstraint("max_score >= min_score", name="valid_range"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    scheme: Mapped[str] = mapped_column(String(10))
    min_score: Mapped[int] = mapped_column(Integer)
    max_score: Mapped[int] = mapped_column(Integer)
    grade: Mapped[str] = mapped_column(String(5))
    remark: Mapped[str] = mapped_column(String(60))


class TermResult(Base, TimestampMixin):
    __tablename__ = "term_results"
    __table_args__ = (
        UniqueConstraint("student_id", "term_id"),
        Index("ix_term_results_section_term", "section_id", "term_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"))
    section_id: Mapped[int] = mapped_column(ForeignKey("class_sections.id"))
    total_score: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    average_score: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    subjects_count: Mapped[int] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer)
    class_size: Mapped[int] = mapped_column(Integer)
    days_present: Mapped[int] = mapped_column(Integer, default=0)
    days_total: Mapped[int] = mapped_column(Integer, default=0)
    class_teacher_remark: Mapped[str | None] = mapped_column(Text)
    headmaster_remark: Mapped[str | None] = mapped_column(Text)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SubjectResult(Base):
    __tablename__ = "subject_results"
    __table_args__ = (UniqueConstraint("term_result_id", "subject_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    term_result_id: Mapped[int] = mapped_column(
        ForeignKey("term_results.id", ondelete="CASCADE"), index=True
    )
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    class_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    exam_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    total: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    grade: Mapped[str | None] = mapped_column(String(5))
    remark: Mapped[str | None] = mapped_column(String(60))
    position: Mapped[int] = mapped_column(Integer)


class ResultPublication(Base):
    __tablename__ = "result_publications"

    term_id: Mapped[int] = mapped_column(
        ForeignKey("terms.id", ondelete="CASCADE"), primary_key=True
    )
    section_id: Mapped[int] = mapped_column(
        ForeignKey("class_sections.id", ondelete="CASCADE"), primary_key=True
    )
    published_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LessonNote(Base, TimestampMixin):
    __tablename__ = "lesson_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    teacher_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    class_id: Mapped[int] = mapped_column(ForeignKey("school_classes.id"))
    week: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str | None] = mapped_column(Text)
    file_path: Mapped[str | None] = mapped_column(String(255))
    original_filename: Mapped[str | None] = mapped_column(String(255))
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class Homework(Base, TimestampMixin):
    __tablename__ = "homework"

    id: Mapped[int] = mapped_column(primary_key=True)
    section_id: Mapped[int] = mapped_column(
        ForeignKey("class_sections.id", ondelete="CASCADE"), index=True
    )
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    term_id: Mapped[int] = mapped_column(ForeignKey("terms.id", ondelete="CASCADE"))
    teacher_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    due_date: Mapped[date] = mapped_column(Date)
    max_score: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("10"))
    file_path: Mapped[str | None] = mapped_column(String(255))
    original_filename: Mapped[str | None] = mapped_column(String(255))


class HomeworkSubmission(Base, TimestampMixin):
    __tablename__ = "homework_submissions"
    __table_args__ = (UniqueConstraint("homework_id", "student_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    homework_id: Mapped[int] = mapped_column(
        ForeignKey("homework.id", ondelete="CASCADE"), index=True
    )
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    text: Mapped[str | None] = mapped_column(Text)
    file_path: Mapped[str | None] = mapped_column(String(255))
    original_filename: Mapped[str | None] = mapped_column(String(255))
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    is_late: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    feedback: Mapped[str | None] = mapped_column(Text)
    marked_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class SyncReceipt(Base):
    __tablename__ = "sync_receipts"

    client_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(20))
    outcome: Mapped[str] = mapped_column(String(20))
    detail: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
