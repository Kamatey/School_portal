from datetime import date

from sqlalchemy import (
    ARRAY,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, enum_column
from app.models.enums import Gender, LevelGroup


class AcademicYear(Base, TimestampMixin):
    __tablename__ = "academic_years"
    __table_args__ = (
        CheckConstraint("end_date > start_date", name="valid_range"),
        Index(
            "uq_academic_years_one_current",
            "is_current",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20), unique=True)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    terms: Mapped[list["Term"]] = relationship(
        back_populates="academic_year", order_by="Term.number"
    )


class Term(Base, TimestampMixin):
    __tablename__ = "terms"
    __table_args__ = (
        UniqueConstraint("academic_year_id", "number"),
        CheckConstraint("end_date > start_date", name="valid_range"),
        CheckConstraint("number BETWEEN 1 AND 3", name="valid_number"),
        Index(
            "uq_terms_one_current", "is_current", unique=True, postgresql_where=text("is_current")
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    academic_year_id: Mapped[int] = mapped_column(
        ForeignKey("academic_years.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(40))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    next_term_begins: Mapped[date | None] = mapped_column(Date)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    academic_year: Mapped[AcademicYear] = relationship(back_populates="terms")


class SchoolClass(Base, TimestampMixin):
    __tablename__ = "school_classes"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)
    level_group: Mapped[LevelGroup] = mapped_column(enum_column(LevelGroup))
    rank: Mapped[int] = mapped_column(Integer, unique=True)
    next_class_id: Mapped[int | None] = mapped_column(
        ForeignKey("school_classes.id", ondelete="SET NULL")
    )

    sections: Mapped[list["ClassSection"]] = relationship(
        back_populates="school_class", order_by="ClassSection.name"
    )


class ClassSection(Base, TimestampMixin):
    __tablename__ = "class_sections"
    __table_args__ = (UniqueConstraint("class_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    class_id: Mapped[int] = mapped_column(
        ForeignKey("school_classes.id", ondelete="RESTRICT"), index=True
    )
    name: Mapped[str] = mapped_column(String(20), default="A")
    class_teacher_id: Mapped[int | None] = mapped_column(
        ForeignKey("staff_profiles.id", ondelete="SET NULL")
    )
    capacity: Mapped[int] = mapped_column(Integer, default=40, server_default="40")

    school_class: Mapped[SchoolClass] = relationship(back_populates="sections", lazy="joined")

    @property
    def full_name(self) -> str:
        return f"{self.school_class.name} {self.name}"


class Subject(Base, TimestampMixin):
    __tablename__ = "subjects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    is_core: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_bece: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    levels: Mapped[list[str]] = mapped_column(
        ARRAY(String(20)), default=list, server_default=text("'{}'")
    )


class House(Base, TimestampMixin):
    __tablename__ = "houses"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    color: Mapped[str | None] = mapped_column(String(30))


class Hostel(Base, TimestampMixin):
    __tablename__ = "hostels"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    gender: Mapped[Gender | None] = mapped_column(enum_column(Gender))
    warden_id: Mapped[int | None] = mapped_column(
        ForeignKey("staff_profiles.id", ondelete="SET NULL")
    )

    rooms: Mapped[list["HostelRoom"]] = relationship(
        back_populates="hostel", order_by="HostelRoom.name"
    )


class HostelRoom(Base, TimestampMixin):
    __tablename__ = "hostel_rooms"
    __table_args__ = (
        UniqueConstraint("hostel_id", "name"),
        CheckConstraint("beds > 0", name="positive_beds"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    hostel_id: Mapped[int] = mapped_column(ForeignKey("hostels.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(40))
    beds: Mapped[int] = mapped_column(Integer)

    hostel: Mapped[Hostel] = relationship(back_populates="rooms")


class HostelAllocation(Base, TimestampMixin):
    __tablename__ = "hostel_allocations"
    __table_args__ = (
        Index(
            "uq_hostel_alloc_bed",
            "room_id",
            "bed_number",
            unique=True,
            postgresql_where=text("vacated_on IS NULL"),
        ),
        Index(
            "uq_hostel_alloc_student",
            "student_id",
            unique=True,
            postgresql_where=text("vacated_on IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True
    )
    room_id: Mapped[int] = mapped_column(ForeignKey("hostel_rooms.id", ondelete="RESTRICT"))
    bed_number: Mapped[int] = mapped_column(Integer)
    academic_year_id: Mapped[int] = mapped_column(ForeignKey("academic_years.id"))
    allocated_on: Mapped[date] = mapped_column(Date)
    vacated_on: Mapped[date | None] = mapped_column(Date)
