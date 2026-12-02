from datetime import date, timedelta
from decimal import Decimal

from app.core.common import today
from app.core.database import SessionLocal
from app.models.enums import Gender, Role
from app.models.hr import StaffProfile
from app.models.school import AcademicYear, ClassSection, SchoolClass, Subject, Term
from app.services import auth as auth_service
from app.services import seed
from app.services import students as student_service

PASSWORD = "Passw0rd!x"


def make_user(role: Role, phone: str, name: str | None = None, password: str = PASSWORD):
    with SessionLocal() as db:
        user = auth_service.create_user(
            db, full_name=name or role.value.title(), role=role, password=password, phone=phone
        )
        db.commit()
        return user.id


def make_staff(role: Role, phone: str, name: str | None = None, salary: str = "2000"):
    with SessionLocal() as db:
        user = auth_service.create_user(
            db, full_name=name or role.value.title(), role=role, password=PASSWORD, phone=phone
        )
        count = db.query(StaffProfile).count() + 1
        profile = StaffProfile(
            user_id=user.id,
            staff_number=f"STF{count:04d}",
            position=role.value.title(),
            employment_date=date(2020, 1, 1),
            base_salary=Decimal(salary),
            allowances=Decimal("200"),
        )
        db.add(profile)
        db.commit()
        return user.id, profile.id


def login(client, identifier: str, password: str = PASSWORD) -> dict:
    response = client.post("/auth/login", json={"identifier": identifier, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def make_world() -> dict:
    with SessionLocal() as db:
        seed.seed_school_defaults(db)
        year = AcademicYear(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
            is_current=True,
        )
        db.add(year)
        db.flush()
        terms = []
        spans = [
            (1, date(2026, 9, 1), date(2026, 12, 18)),
            (2, date(2027, 1, 10), date(2027, 4, 9)),
            (3, date(2027, 4, 26), date(2027, 7, 30)),
        ]
        for number, start, end in spans:
            term = Term(
                academic_year_id=year.id,
                number=number,
                name=f"Term {number}",
                start_date=start,
                end_date=end,
                is_current=number == 1,
            )
            db.add(term)
            terms.append(term)
        db.flush()
        sections = {}
        for school_class in db.query(SchoolClass).all():
            section = ClassSection(class_id=school_class.id, name="A", capacity=40)
            db.add(section)
            sections[school_class.name] = section
        db.flush()
        subjects = {s.code: s.id for s in db.query(Subject).all()}
        db.commit()
        return {
            "year_id": year.id,
            "term_ids": [t.id for t in terms],
            "term_id": terms[0].id,
            "sections": {name: s.id for name, s in sections.items()},
            "subjects": subjects,
        }


_phone_counter = {"n": 0}


def make_student(
    section_id: int,
    first_name: str = "Kofi",
    last_name: str = "Mensah",
    guardian_phone: str | None = None,
    boarding=None,
    admission_date: date | None = None,
):
    _phone_counter["n"] += 1
    phone = guardian_phone or f"024{_phone_counter['n']:07d}"
    with SessionLocal() as db:
        data = {
            "first_name": first_name,
            "last_name": last_name,
            "gender": Gender.male,
            "date_of_birth": today() - timedelta(days=365 * 10),
            "section_id": section_id,
            "admission_date": admission_date,
        }
        if boarding is not None:
            data["boarding_status"] = boarding
        student, credentials = student_service.create_student_record(
            db,
            data,
            [{"full_name": f"Parent of {first_name}", "phone": phone, "relationship": "Father"}],
        )
        db.commit()
        return student.id, phone, credentials
