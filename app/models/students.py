from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, enum_column
from app.models.enums import (
    ApplicationStatus,
    AttendanceSource,
    AttendanceStatus,
    BehaviourType,
    BoardingStatus,
    Gender,
    PromotionOutcome,
    Severity,
    StudentStatus,
)
from app.models.school import ClassSection


class Student(Base, TimestampMixin):
    __tablename__ = "students"
    __table_args__ = (Index("ix_students_name", "last_name", "first_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    index_number: Mapped[str] = mapped_column(String(30), unique=True)
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    other_names: Mapped[str | None] = mapped_column(String(100))
    gender: Mapped[Gender] = mapped_column(enum_column(Gender))
    date_of_birth: Mapped[date] = mapped_column(Date)
    photo_path: Mapped[str | None] = mapped_column(String(255))
    section_id: Mapped[int | None] = mapped_column(
        ForeignKey("class_sections.id", ondelete="SET NULL"), index=True
    )
    house_id: Mapped[int | None] = mapped_column(ForeignKey("houses.id", ondelete="SET NULL"))
    status: Mapped[StudentStatus] = mapped_column(
        enum_column(StudentStatus), default=StudentStatus.active, index=True
    )
    boarding_status: Mapped[BoardingStatus] = mapped_column(
        enum_column(BoardingStatus), default=BoardingStatus.day
    )
    admission_date: Mapped[date] = mapped_column(Date)
    previous_school: Mapped[str | None] = mapped_column(String(200))
    address: Mapped[str | None] = mapped_column(Text)
    nationality: Mapped[str | None] = mapped_column(String(60), default="Ghanaian")
    religion: Mapped[str | None] = mapped_column(String(60))
    blood_group: Mapped[str | None] = mapped_column(String(5))
    allergies: Mapped[str | None] = mapped_column(Text)
    medical_conditions: Mapped[str | None] = mapped_column(Text)
    medical_notes: Mapped[str | None] = mapped_column(Text)
    emergency_contact_name: Mapped[str | None] = mapped_column(String(200))
    emergency_contact_phone: Mapped[str | None] = mapped_column(String(20))
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), unique=True
    )
    exit_date: Mapped[date | None] = mapped_column(Date)
    exit_reason: Mapped[str | None] = mapped_column(Text)

    section: Mapped[ClassSection | None] = relationship(lazy="joined", innerjoin=False)
    guardian_links: Mapped[list["StudentGuardian"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )

    @property
    def full_name(self) -> str:
        parts = [self.first_name, self.other_names, self.last_name]
        return " ".join(p for p in parts if p)


class Guardian(Base, TimestampMixin):
    __tablename__ = "guardians"

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(20), unique=True)
    email: Mapped[str | None] = mapped_column(String(255))
    occupation: Mapped[str | None] = mapped_column(String(120))
    address: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), unique=True
    )

    student_links: Mapped[list["StudentGuardian"]] = relationship(
        back_populates="guardian", cascade="all, delete-orphan"
    )


class StudentGuardian(Base):
    __tablename__ = "student_guardians"

    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), primary_key=True
    )
    guardian_id: Mapped[int] = mapped_column(
        ForeignKey("guardians.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    relationship_type: Mapped[str] = mapped_column("relationship", String(40))
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    student: Mapped[Student] = relationship(back_populates="guardian_links")
    guardian: Mapped[Guardian] = relationship(back_populates="student_links", lazy="joined")


class Application(Base, TimestampMixin):
    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(primary_key=True)
    tracking_number: Mapped[str] = mapped_column(String(30), unique=True)
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    other_names: Mapped[str | None] = mapped_column(String(100))
    gender: Mapped[Gender] = mapped_column(enum_column(Gender))
    date_of_birth: Mapped[date] = mapped_column(Date)
    class_applied_id: Mapped[int] = mapped_column(ForeignKey("school_classes.id"))
    guardian_name: Mapped[str] = mapped_column(String(200))
    guardian_phone: Mapped[str] = mapped_column(String(20), index=True)
    guardian_email: Mapped[str | None] = mapped_column(String(255))
    address: Mapped[str | None] = mapped_column(Text)
    previous_school: Mapped[str | None] = mapped_column(String(200))
    medical_notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[ApplicationStatus] = mapped_column(
        enum_column(ApplicationStatus), default=ApplicationStatus.submitted, index=True
    )
    notes: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    student_id: Mapped[int | None] = mapped_column(
        ForeignKey("students.id", ondelete="SET NULL"), unique=True
    )


class PromotionRecord(Base):
    __tablename__ = "promotion_records"
    __table_args__ = (UniqueConstraint("student_id", "academic_year_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    academic_year_id: Mapped[int] = mapped_column(ForeignKey("academic_years.id"))
    from_section_id: Mapped[int | None] = mapped_column(ForeignKey("class_sections.id"))
    to_section_id: Mapped[int | None] = mapped_column(ForeignKey("class_sections.id"))
    outcome: Mapped[PromotionOutcome] = mapped_column(enum_column(PromotionOutcome))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StatusChange(Base):
    __tablename__ = "student_status_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True
    )
    from_status: Mapped[StudentStatus] = mapped_column(enum_column(StudentStatus))
    to_status: Mapped[StudentStatus] = mapped_column(enum_column(StudentStatus))
    reason: Mapped[str | None] = mapped_column(Text)
    destination_school: Mapped[str | None] = mapped_column(String(200))
    effective_date: Mapped[date] = mapped_column(Date)
    recorded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StudentAttendance(Base, TimestampMixin):
    __tablename__ = "student_attendance"
    __table_args__ = (
        UniqueConstraint("student_id", "date"),
        Index("ix_student_attendance_section_date", "section_id", "date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id", ondelete="CASCADE"))
    section_id: Mapped[int] = mapped_column(ForeignKey("class_sections.id"))
    date: Mapped[date] = mapped_column(Date)
    status: Mapped[AttendanceStatus] = mapped_column(enum_column(AttendanceStatus))
    source: Mapped[AttendanceSource] = mapped_column(
        enum_column(AttendanceSource), default=AttendanceSource.manual
    )
    note: Mapped[str | None] = mapped_column(String(255))
    marked_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    absence_notified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class BehaviourLog(Base, TimestampMixin):
    __tablename__ = "behaviour_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True
    )
    incident_date: Mapped[date] = mapped_column(Date)
    kind: Mapped[BehaviourType] = mapped_column(enum_column(BehaviourType))
    category: Mapped[str] = mapped_column(String(80))
    severity: Mapped[Severity] = mapped_column(enum_column(Severity), default=Severity.minor)
    description: Mapped[str] = mapped_column(Text)
    action_taken: Mapped[str | None] = mapped_column(Text)
    parent_notified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    recorded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
