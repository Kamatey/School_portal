from datetime import date

from fastapi import APIRouter, Depends, File, UploadFile
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.core.common import ORMModel, audit, get_or_404
from app.core.database import get_db
from app.core.deps import require_director, require_management, require_staff
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationFailed
from app.core.permissions import ALL_PERMISSIONS, LOCKED_PERMISSIONS
from app.core.security import generate_temporary_password, hash_password
from app.core.storage import IMAGE_TYPES, delete_file, file_response, save_upload
from app.models.academics import GradeBoundary
from app.models.core import RolePermission, SchoolProfile, User
from app.models.enums import Gender, LevelGroup, Role
from app.models.school import (
    AcademicYear,
    ClassSection,
    Hostel,
    HostelRoom,
    House,
    SchoolClass,
    Subject,
    Term,
)
from app.models.students import Student
from app.services import auth as auth_service
from app.services import seed

admin = APIRouter(
    prefix="/admin", tags=["Admin & Setup"], dependencies=[Depends(require_management)]
)
setup = APIRouter(prefix="/setup", tags=["Setup (read)"], dependencies=[Depends(require_staff)])


class SchoolProfileIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    motto: str | None = None
    location: str | None = None
    address: str | None = None
    phone: str | None = None
    email: str | None = None
    ges_code: str | None = None
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)
    geofence_radius_m: int = Field(300, ge=20, le=5000)
    class_score_weight: int = Field(30, ge=0, le=100)
    exam_score_weight: int = Field(70, ge=0, le=100)

    @model_validator(mode="after")
    def weights_total_100(self):
        if self.class_score_weight + self.exam_score_weight != 100:
            raise ValueError("class_score_weight and exam_score_weight must add up to 100")
        return self


class SchoolProfileOut(ORMModel):
    name: str
    motto: str | None
    location: str | None
    address: str | None
    phone: str | None
    email: str | None
    ges_code: str | None
    logo_path: str | None
    latitude: float | None
    longitude: float | None
    geofence_radius_m: int
    class_score_weight: int
    exam_score_weight: int


@admin.get("/school-profile", response_model=SchoolProfileOut)
def get_profile(db: Session = Depends(get_db)):
    return seed.seed_school_profile(db)


@admin.put("/school-profile", response_model=SchoolProfileOut)
def update_profile(
    body: SchoolProfileIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    profile = seed.seed_school_profile(db)
    for key, value in body.model_dump().items():
        setattr(profile, key, value)
    audit(db, user, "school.profile_update", "school_profile", 1)
    db.commit()
    return profile


@admin.post("/school-profile/logo", response_model=SchoolProfileOut)
async def upload_logo(
    file: UploadFile = File(...),
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    path, _ = await save_upload(file, "logo", IMAGE_TYPES)
    profile = seed.seed_school_profile(db)
    old = profile.logo_path
    profile.logo_path = path
    db.commit()
    delete_file(old)
    return profile


class YearIn(BaseModel):
    name: str = Field(pattern=r"^\d{4}/\d{4}$")
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        return self


class YearOut(ORMModel):
    id: int
    name: str
    start_date: date
    end_date: date
    is_current: bool


class TermIn(BaseModel):
    number: int = Field(ge=1, le=3)
    name: str | None = None
    start_date: date
    end_date: date
    next_term_begins: date | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        return self


class TermOut(ORMModel):
    id: int
    academic_year_id: int
    number: int
    name: str
    start_date: date
    end_date: date
    next_term_begins: date | None
    is_current: bool


@admin.post("/academic-years", response_model=YearOut, status_code=201)
def create_year(
    body: YearIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    if db.scalar(select(AcademicYear.id).where(AcademicYear.name == body.name)):
        raise ConflictError("Academic year already exists")
    year = AcademicYear(**body.model_dump())
    db.add(year)
    audit(db, user, "year.create", "academic_year", body.name)
    db.commit()
    return year


@admin.post("/academic-years/{year_id}/set-current", response_model=YearOut)
def set_current_year(
    year_id: int, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    year = get_or_404(db, AcademicYear, year_id, "Academic year")
    db.execute(update(AcademicYear).where(AcademicYear.id != year_id).values(is_current=False))
    db.execute(update(Term).values(is_current=False))
    year.is_current = True
    audit(db, user, "year.set_current", "academic_year", year_id)
    db.commit()
    return year


@admin.post("/academic-years/{year_id}/terms", response_model=TermOut, status_code=201)
def create_term(
    year_id: int,
    body: TermIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    year = get_or_404(db, AcademicYear, year_id, "Academic year")
    if body.start_date < year.start_date or body.end_date > year.end_date:
        raise ValidationFailed("Term dates must fall within the academic year")
    if db.scalar(
        select(Term.id).where(Term.academic_year_id == year_id, Term.number == body.number)
    ):
        raise ConflictError(f"Term {body.number} already exists for this year")
    overlap = db.scalar(
        select(Term.id).where(
            Term.academic_year_id == year_id,
            Term.start_date <= body.end_date,
            Term.end_date >= body.start_date,
        )
    )
    if overlap:
        raise ConflictError("Term dates overlap with another term in this year")
    term = Term(
        academic_year_id=year_id,
        number=body.number,
        name=body.name or f"Term {body.number}",
        start_date=body.start_date,
        end_date=body.end_date,
        next_term_begins=body.next_term_begins,
    )
    db.add(term)
    audit(db, user, "term.create", "term", f"{year.name}-T{body.number}")
    db.commit()
    return term


@admin.put("/terms/{term_id}", response_model=TermOut)
def update_term(
    term_id: int,
    body: TermIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    term = get_or_404(db, Term, term_id, "Term")
    year = db.get(AcademicYear, term.academic_year_id)
    if body.start_date < year.start_date or body.end_date > year.end_date:
        raise ValidationFailed("Term dates must fall within the academic year")
    overlap = db.scalar(
        select(Term.id).where(
            Term.academic_year_id == year.id,
            Term.id != term_id,
            Term.start_date <= body.end_date,
            Term.end_date >= body.start_date,
        )
    )
    if overlap:
        raise ConflictError("Term dates overlap with another term in this year")
    if body.number != term.number and db.scalar(
        select(Term.id).where(Term.academic_year_id == year.id, Term.number == body.number)
    ):
        raise ConflictError(f"Term {body.number} already exists for this year")
    term.number = body.number
    term.name = body.name or f"Term {body.number}"
    term.start_date = body.start_date
    term.end_date = body.end_date
    term.next_term_begins = body.next_term_begins
    audit(db, user, "term.update", "term", term_id)
    db.commit()
    return term


@admin.post("/terms/{term_id}/set-current", response_model=TermOut)
def set_current_term(
    term_id: int, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    term = get_or_404(db, Term, term_id, "Term")
    db.execute(update(Term).where(Term.id != term_id).values(is_current=False))
    db.execute(
        update(AcademicYear)
        .where(AcademicYear.id != term.academic_year_id)
        .values(is_current=False)
    )
    year = db.get(AcademicYear, term.academic_year_id)
    year.is_current = True
    term.is_current = True
    audit(db, user, "term.set_current", "term", term_id)
    db.commit()
    return term


class ClassIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    level_group: LevelGroup
    rank: int = Field(ge=1)
    next_class_id: int | None = None


class ClassOut(ORMModel):
    id: int
    name: str
    level_group: LevelGroup
    rank: int
    next_class_id: int | None


class SectionIn(BaseModel):
    class_id: int
    name: str = Field("A", min_length=1, max_length=20)
    class_teacher_id: int | None = None
    capacity: int = Field(40, ge=1, le=200)


class SectionPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=20)
    class_teacher_id: int | None = None
    capacity: int | None = Field(None, ge=1, le=200)


class SectionOut(ORMModel):
    id: int
    class_id: int
    name: str
    class_teacher_id: int | None
    capacity: int
    full_name: str


@admin.post("/classes/seed-defaults")
def seed_defaults(user: User = Depends(require_management), db: Session = Depends(get_db)):
    result = seed.seed_school_defaults(db)
    audit(db, user, "school.seed_defaults", "school", None, result)
    db.commit()
    return result


@admin.post("/classes", response_model=ClassOut, status_code=201)
def create_class(
    body: ClassIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    if body.next_class_id:
        get_or_404(db, SchoolClass, body.next_class_id, "Next class")
    school_class = SchoolClass(**body.model_dump())
    db.add(school_class)
    audit(db, user, "class.create", "school_class", body.name)
    db.commit()
    return school_class


@admin.put("/classes/{class_id}", response_model=ClassOut)
def update_class(
    class_id: int,
    body: ClassIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    school_class = get_or_404(db, SchoolClass, class_id, "Class")
    if body.next_class_id == class_id:
        raise ValidationFailed("A class cannot be promoted to itself")
    if body.next_class_id:
        get_or_404(db, SchoolClass, body.next_class_id, "Next class")
    for key, value in body.model_dump().items():
        setattr(school_class, key, value)
    audit(db, user, "class.update", "school_class", class_id)
    db.commit()
    return school_class


@admin.post("/sections", response_model=SectionOut, status_code=201)
def create_section(
    body: SectionIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    get_or_404(db, SchoolClass, body.class_id, "Class")
    if db.scalar(
        select(ClassSection.id).where(
            ClassSection.class_id == body.class_id, ClassSection.name == body.name
        )
    ):
        raise ConflictError("This section already exists in the class")
    section = ClassSection(**body.model_dump())
    db.add(section)
    audit(db, user, "section.create", "class_section", body.name)
    db.commit()
    return section


@admin.patch("/sections/{section_id}", response_model=SectionOut)
def update_section(
    section_id: int,
    body: SectionPatch,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    section = get_or_404(db, ClassSection, section_id, "Section")
    data = body.model_dump(exclude_unset=True)
    if data.get("name") and db.scalar(
        select(ClassSection.id).where(
            ClassSection.class_id == section.class_id,
            ClassSection.name == data["name"],
            ClassSection.id != section_id,
        )
    ):
        raise ConflictError("This section name is already used in the class")
    for key, value in data.items():
        setattr(section, key, value)
    audit(db, user, "section.update", "class_section", section_id)
    db.commit()
    return section


@admin.delete("/sections/{section_id}", status_code=204)
def delete_section(
    section_id: int, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    section = get_or_404(db, ClassSection, section_id, "Section")
    if db.scalar(select(func.count()).select_from(Student).where(Student.section_id == section_id)):
        raise ConflictError("Section still has students and cannot be deleted")
    db.delete(section)
    audit(db, user, "section.delete", "class_section", section_id)
    db.commit()


class SubjectIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    code: str = Field(min_length=1, max_length=20)
    is_core: bool = False
    is_bece: bool = False
    levels: list[LevelGroup] = []


class SubjectOut(ORMModel):
    id: int
    name: str
    code: str
    is_core: bool
    is_bece: bool
    levels: list[str]


@admin.post("/subjects", response_model=SubjectOut, status_code=201)
def create_subject(
    body: SubjectIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    data = body.model_dump()
    data["code"] = data["code"].upper()
    data["levels"] = [lv.value for lv in body.levels]
    if db.scalar(
        select(Subject.id).where((Subject.code == data["code"]) | (Subject.name == data["name"]))
    ):
        raise ConflictError("A subject with this name or code already exists")
    subject = Subject(**data)
    db.add(subject)
    audit(db, user, "subject.create", "subject", data["code"])
    db.commit()
    return subject


@admin.put("/subjects/{subject_id}", response_model=SubjectOut)
def update_subject(
    subject_id: int,
    body: SubjectIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    subject = get_or_404(db, Subject, subject_id, "Subject")
    data = body.model_dump()
    data["code"] = data["code"].upper()
    data["levels"] = [lv.value for lv in body.levels]
    clash = db.scalar(
        select(Subject.id).where(
            ((Subject.code == data["code"]) | (Subject.name == data["name"]))
            & (Subject.id != subject_id)
        )
    )
    if clash:
        raise ConflictError("A subject with this name or code already exists")
    for key, value in data.items():
        setattr(subject, key, value)
    audit(db, user, "subject.update", "subject", subject_id)
    db.commit()
    return subject


@admin.delete("/subjects/{subject_id}", status_code=204)
def delete_subject(
    subject_id: int, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    subject = get_or_404(db, Subject, subject_id, "Subject")
    db.delete(subject)
    audit(db, user, "subject.delete", "subject", subject_id)
    db.commit()


class HouseIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    color: str | None = None


class HouseOut(ORMModel):
    id: int
    name: str
    color: str | None


@admin.post("/houses", response_model=HouseOut, status_code=201)
def create_house(
    body: HouseIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    if db.scalar(select(House.id).where(House.name == body.name)):
        raise ConflictError("House already exists")
    house = House(**body.model_dump())
    db.add(house)
    audit(db, user, "house.create", "house", body.name)
    db.commit()
    return house


@admin.put("/houses/{house_id}", response_model=HouseOut)
def update_house(
    house_id: int,
    body: HouseIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    house = get_or_404(db, House, house_id, "House")
    if db.scalar(select(House.id).where(House.name == body.name, House.id != house_id)):
        raise ConflictError("House already exists")
    house.name = body.name
    house.color = body.color
    db.commit()
    return house


@admin.delete("/houses/{house_id}", status_code=204)
def delete_house(
    house_id: int, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    house = get_or_404(db, House, house_id, "House")
    db.delete(house)
    audit(db, user, "house.delete", "house", house_id)
    db.commit()


class HostelIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    gender: Gender | None = None
    warden_id: int | None = None


class RoomIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    beds: int = Field(ge=1, le=60)


class RoomOut(ORMModel):
    id: int
    hostel_id: int
    name: str
    beds: int


class HostelOut(ORMModel):
    id: int
    name: str
    gender: Gender | None
    warden_id: int | None
    rooms: list[RoomOut]


@admin.post("/hostels", response_model=HostelOut, status_code=201)
def create_hostel(
    body: HostelIn, user: User = Depends(require_management), db: Session = Depends(get_db)
):
    if db.scalar(select(Hostel.id).where(Hostel.name == body.name)):
        raise ConflictError("Hostel already exists")
    hostel = Hostel(**body.model_dump())
    db.add(hostel)
    audit(db, user, "hostel.create", "hostel", body.name)
    db.commit()
    return hostel


@admin.post("/hostels/{hostel_id}/rooms", response_model=RoomOut, status_code=201)
def create_room(
    hostel_id: int,
    body: RoomIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    get_or_404(db, Hostel, hostel_id, "Hostel")
    if db.scalar(
        select(HostelRoom.id).where(HostelRoom.hostel_id == hostel_id, HostelRoom.name == body.name)
    ):
        raise ConflictError("Room already exists in this hostel")
    room = HostelRoom(hostel_id=hostel_id, **body.model_dump())
    db.add(room)
    db.commit()
    return room


class GradeIn(BaseModel):
    min_score: int = Field(ge=0, le=100)
    max_score: int = Field(ge=0, le=100)
    grade: str = Field(min_length=1, max_length=5)
    remark: str = Field(min_length=1, max_length=60)

    @model_validator(mode="after")
    def valid_range(self):
        if self.max_score < self.min_score:
            raise ValueError("max_score cannot be below min_score")
        return self


class GradeOut(ORMModel):
    id: int
    scheme: str
    min_score: int
    max_score: int
    grade: str
    remark: str


class GradeScaleIn(BaseModel):
    boundaries: list[GradeIn] = Field(min_length=1)


@admin.put("/grade-scales/{scheme}", response_model=list[GradeOut])
def replace_grade_scale(
    scheme: str,
    body: GradeScaleIn,
    user: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    if scheme not in ("basic", "jhs"):
        raise NotFoundError("Unknown grade scheme")
    ordered = sorted(body.boundaries, key=lambda b: b.min_score)
    if ordered[0].min_score != 0 or ordered[-1].max_score != 100:
        raise ValidationFailed("Grade boundaries must cover 0 to 100")
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if current.min_score != previous.max_score + 1:
            raise ValidationFailed("Grade boundaries must be continuous with no gaps or overlaps")
    if len({b.grade for b in ordered}) != len(ordered):
        raise ValidationFailed("Grade labels must be unique")
    for row in db.scalars(select(GradeBoundary).where(GradeBoundary.scheme == scheme)):
        db.delete(row)
    db.flush()
    rows = [GradeBoundary(scheme=scheme, **b.model_dump()) for b in ordered]
    db.add_all(rows)
    audit(db, user, "grades.replace", "grade_scale", scheme)
    db.commit()
    return rows


class AdminUserOut(ORMModel):
    id: int
    full_name: str
    phone: str | None
    email: str | None
    role: Role
    is_active: bool
    must_change_password: bool


class UserPatch(BaseModel):
    is_active: bool | None = None
    role: Role | None = None
    full_name: str | None = Field(None, min_length=2, max_length=200)


class PasswordResetOut(BaseModel):
    temporary_password: str


class PermissionsIn(BaseModel):
    permissions: list[str]


def _active_directors(db: Session) -> int:
    return db.scalar(
        select(func.count())
        .select_from(User)
        .where(User.role == Role.director, User.is_active.is_(True))
    )


@admin.get("/users", response_model=list[AdminUserOut])
def list_users(
    role: Role | None = None,
    active: bool | None = None,
    q: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = select(User).order_by(User.full_name)
    if role:
        stmt = stmt.where(User.role == role)
    if active is not None:
        stmt = stmt.where(User.is_active == active)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            User.full_name.ilike(like) | User.phone.ilike(like) | User.email.ilike(like)
        )
    return db.scalars(stmt.limit(500)).all()


@admin.patch("/users/{user_id}", response_model=AdminUserOut)
def patch_user(
    user_id: int,
    body: UserPatch,
    actor: User = Depends(require_management),
    db: Session = Depends(get_db),
):
    target = get_or_404(db, User, user_id, "User")
    data = body.model_dump(exclude_unset=True)
    if actor.role != Role.director and (
        target.role == Role.director or data.get("role") in (Role.director, Role.headmaster)
    ):
        raise ForbiddenError("Only the director can manage director and headmaster accounts")
    if target.id == actor.id and (data.get("is_active") is False or "role" in data):
        raise ValidationFailed("You cannot deactivate or change the role of your own account")
    if target.role == Role.director and (
        data.get("is_active") is False or data.get("role", Role.director) != Role.director
    ):
        if _active_directors(db) <= 1:
            raise ConflictError("At least one active director is required")
    for key, value in data.items():
        setattr(target, key, value)
    if data.get("is_active") is False or "role" in data:
        auth_service.revoke_all_tokens(db, target.id)
    audit(db, actor, "user.update", "user", user_id, {k: str(v) for k, v in data.items()})
    db.commit()
    return target


@admin.post("/users/{user_id}/reset-password", response_model=PasswordResetOut)
def reset_password(
    user_id: int, actor: User = Depends(require_management), db: Session = Depends(get_db)
):
    target = get_or_404(db, User, user_id, "User")
    if actor.role != Role.director and target.role in (Role.director, Role.headmaster):
        raise ForbiddenError("Only the director can reset this account")
    temporary = generate_temporary_password()
    target.password_hash = hash_password(temporary)
    target.must_change_password = True
    target.failed_login_attempts = 0
    target.locked_until = None
    auth_service.revoke_all_tokens(db, target.id)
    audit(db, actor, "user.reset_password", "user", user_id)
    db.commit()
    return {"temporary_password": temporary}


@admin.post("/users/{user_id}/unlock", response_model=AdminUserOut)
def unlock_user(
    user_id: int, actor: User = Depends(require_management), db: Session = Depends(get_db)
):
    target = get_or_404(db, User, user_id, "User")
    target.failed_login_attempts = 0
    target.locked_until = None
    audit(db, actor, "user.unlock", "user", user_id)
    db.commit()
    return target


@admin.get("/roles")
def list_roles(db: Session = Depends(get_db)):
    rows = db.execute(select(RolePermission.role, RolePermission.permission)).all()
    grouped: dict[str, list[str]] = {role.value: [] for role in Role}
    for role, permission in rows:
        grouped[role.value].append(permission)
    return {
        "available_permissions": ALL_PERMISSIONS,
        "roles": {role: sorted(perms) for role, perms in grouped.items()},
    }


@admin.put("/roles/{role}/permissions")
def set_role_permissions(
    role: Role,
    body: PermissionsIn,
    actor: User = Depends(require_director),
    db: Session = Depends(get_db),
):
    if role in LOCKED_PERMISSIONS:
        raise ForbiddenError("The director's permissions cannot be changed")
    if role in (Role.parent, Role.student):
        raise ValidationFailed("Parents and students use the portal and have no staff permissions")
    unknown = set(body.permissions) - set(ALL_PERMISSIONS)
    if unknown:
        raise ValidationFailed(f"Unknown permissions: {', '.join(sorted(unknown))}")
    for row in db.scalars(select(RolePermission).where(RolePermission.role == role)):
        db.delete(row)
    db.flush()
    for permission in sorted(set(body.permissions)):
        db.add(RolePermission(role=role, permission=permission))
    audit(
        db, actor, "role.permissions_update", "role", role.value, {"permissions": body.permissions}
    )
    db.commit()
    return {"role": role.value, "permissions": sorted(set(body.permissions))}


class CurrentTermOut(BaseModel):
    academic_year: YearOut | None
    term: TermOut | None


@setup.get("/current", response_model=CurrentTermOut)
def current_term(db: Session = Depends(get_db)):
    year = db.scalar(select(AcademicYear).where(AcademicYear.is_current))
    term = db.scalar(select(Term).where(Term.is_current))
    return {"academic_year": year, "term": term}


@setup.get("/academic-years", response_model=list[YearOut])
def list_years(db: Session = Depends(get_db)):
    return db.scalars(select(AcademicYear).order_by(AcademicYear.start_date.desc())).all()


@setup.get("/terms", response_model=list[TermOut])
def list_terms(academic_year_id: int | None = None, db: Session = Depends(get_db)):
    stmt = select(Term).order_by(Term.start_date)
    if academic_year_id:
        stmt = stmt.where(Term.academic_year_id == academic_year_id)
    return db.scalars(stmt).all()


@setup.get("/classes", response_model=list[ClassOut])
def list_classes(db: Session = Depends(get_db)):
    return db.scalars(select(SchoolClass).order_by(SchoolClass.rank)).all()


@setup.get("/sections", response_model=list[SectionOut])
def list_sections(class_id: int | None = None, db: Session = Depends(get_db)):
    stmt = (
        select(ClassSection)
        .options(selectinload(ClassSection.school_class))
        .join(SchoolClass)
        .order_by(SchoolClass.rank, ClassSection.name)
    )
    if class_id:
        stmt = stmt.where(ClassSection.class_id == class_id)
    return db.scalars(stmt).all()


@setup.get("/subjects", response_model=list[SubjectOut])
def list_subjects(db: Session = Depends(get_db)):
    return db.scalars(select(Subject).order_by(Subject.name)).all()


@setup.get("/houses", response_model=list[HouseOut])
def list_houses(db: Session = Depends(get_db)):
    return db.scalars(select(House).order_by(House.name)).all()


@setup.get("/hostels", response_model=list[HostelOut])
def list_hostels(db: Session = Depends(get_db)):
    return db.scalars(
        select(Hostel).options(selectinload(Hostel.rooms)).order_by(Hostel.name)
    ).all()


@setup.get("/grade-scales", response_model=list[GradeOut])
def list_grades(db: Session = Depends(get_db)):
    return db.scalars(
        select(GradeBoundary).order_by(GradeBoundary.scheme, GradeBoundary.min_score.desc())
    ).all()


public = APIRouter(prefix="/public", tags=["Public website"])


@public.get("/school")
def public_school(db: Session = Depends(get_db)):
    profile = db.get(SchoolProfile, 1)
    if profile is None:
        raise NotFoundError("School profile has not been set up")
    return {
        "name": profile.name,
        "motto": profile.motto,
        "location": profile.location,
        "address": profile.address,
        "phone": profile.phone,
        "email": profile.email,
        "has_logo": bool(profile.logo_path),
    }


@public.get("/school/logo")
def public_logo(db: Session = Depends(get_db)):
    profile = db.get(SchoolProfile, 1)
    if profile is None or not profile.logo_path:
        raise NotFoundError("Logo not uploaded")
    return file_response(profile.logo_path)


@public.get("/classes", response_model=list[ClassOut])
def public_classes(db: Session = Depends(get_db)):
    return db.scalars(select(SchoolClass).order_by(SchoolClass.rank)).all()
