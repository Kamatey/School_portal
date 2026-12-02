from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.permissions import DEFAULT_ROLE_PERMISSIONS
from app.models.academics import GradeBoundary
from app.models.core import RolePermission, SchoolProfile
from app.models.enums import LevelGroup
from app.models.school import House, SchoolClass, Subject

DEFAULT_CLASSES = [
    ("Creche", LevelGroup.creche),
    ("KG1", LevelGroup.kg),
    ("KG2", LevelGroup.kg),
    ("Basic 1", LevelGroup.basic),
    ("Basic 2", LevelGroup.basic),
    ("Basic 3", LevelGroup.basic),
    ("Basic 4", LevelGroup.basic),
    ("Basic 5", LevelGroup.basic),
    ("Basic 6", LevelGroup.basic),
    ("JHS 1", LevelGroup.jhs),
    ("JHS 2", LevelGroup.jhs),
    ("JHS 3", LevelGroup.jhs),
]

DEFAULT_HOUSES = [
    ("Red", "#d32f2f"),
    ("Blue", "#1976d2"),
    ("Green", "#388e3c"),
    ("Yellow", "#fbc02d"),
]

DEFAULT_SUBJECTS = [
    ("English Language", "ENG", True, True, ["basic", "jhs"]),
    ("Mathematics", "MATH", True, True, ["basic", "jhs"]),
    ("Integrated Science", "SCI", True, True, ["basic", "jhs"]),
    ("Social Studies", "SOC", True, True, ["basic", "jhs"]),
    ("Religious and Moral Education", "RME", False, True, ["basic", "jhs"]),
    ("Computing", "ICT", False, True, ["basic", "jhs"]),
    ("French", "FRE", False, True, ["basic", "jhs"]),
    ("Ghanaian Language", "GHL", False, True, ["basic", "jhs"]),
    ("Creative Arts", "ART", False, True, ["basic", "jhs"]),
    ("Career Technology", "CTE", False, True, ["jhs"]),
    ("Physical Education", "PE", False, False, ["creche", "kg", "basic", "jhs"]),
]

DEFAULT_GRADES = [
    (80, 100, "1", "Highly proficient"),
    (70, 79, "2", "Proficient"),
    (65, 69, "3", "Good"),
    (60, 64, "4", "Credit"),
    (55, 59, "5", "Credit"),
    (50, 54, "6", "Pass"),
    (45, 49, "7", "Pass"),
    (40, 44, "8", "Weak pass"),
    (0, 39, "9", "Fail"),
]


def seed_permissions(db: Session) -> int:
    known = set(db.scalars(select(RolePermission.permission).distinct()))
    added = 0
    for role, permissions in DEFAULT_ROLE_PERMISSIONS.items():
        for permission in sorted(permissions):
            if permission in known:
                continue
            db.add(RolePermission(role=role, permission=permission))
            added += 1
    db.flush()
    return added


def seed_grade_scale(db: Session) -> int:
    if db.scalar(select(GradeBoundary.id).limit(1)):
        return 0
    count = 0
    for scheme in ("basic", "jhs"):
        for low, high, grade, remark in DEFAULT_GRADES:
            db.add(
                GradeBoundary(
                    scheme=scheme, min_score=low, max_score=high, grade=grade, remark=remark
                )
            )
            count += 1
    db.flush()
    return count


def seed_school_profile(db: Session, name: str = "My School") -> SchoolProfile:
    profile = db.get(SchoolProfile, 1)
    if profile is None:
        profile = SchoolProfile(id=1, name=name)
        db.add(profile)
        db.flush()
    return profile


def seed_classes(db: Session) -> int:
    existing = {c.name: c for c in db.scalars(select(SchoolClass))}
    created = []
    for index, (name, level) in enumerate(DEFAULT_CLASSES, start=1):
        if name in existing:
            created.append(existing[name])
            continue
        school_class = SchoolClass(name=name, level_group=level, rank=index)
        db.add(school_class)
        created.append(school_class)
    db.flush()
    for current, following in zip(created, created[1:], strict=False):
        if current.next_class_id is None:
            current.next_class_id = following.id
    db.flush()
    return len(created)


def seed_houses(db: Session) -> int:
    existing = set(db.scalars(select(House.name)))
    added = 0
    for name, color in DEFAULT_HOUSES:
        if name not in existing:
            db.add(House(name=name, color=color))
            added += 1
    db.flush()
    return added


def seed_subjects(db: Session) -> int:
    existing = set(db.scalars(select(Subject.code)))
    added = 0
    for name, code, core, bece, levels in DEFAULT_SUBJECTS:
        if code not in existing:
            db.add(Subject(name=name, code=code, is_core=core, is_bece=bece, levels=levels))
            added += 1
    db.flush()
    return added


SEED_LOCK = 7_300_301


def seed_essentials(db: Session) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEED_LOCK})
    seed_permissions(db)
    seed_grade_scale(db)
    seed_school_profile(db)


def seed_school_defaults(db: Session) -> dict[str, int]:
    return {
        "classes": seed_classes(db),
        "houses": seed_houses(db),
        "subjects": seed_subjects(db),
    }
