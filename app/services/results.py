from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError, ValidationFailed
from app.models.academics import (
    Assessment,
    AssessmentScore,
    Exam,
    ExamScore,
    GradeBoundary,
    ResultPublication,
    SubjectResult,
    TermResult,
)
from app.models.core import SchoolProfile
from app.models.enums import AttendanceStatus, ExamKind, LevelGroup, StudentStatus
from app.models.school import AcademicYear, ClassSection, SchoolClass, Subject, Term
from app.models.students import Student, StudentAttendance

TWO_PLACES = Decimal("0.01")


def q2(value: Decimal | float) -> Decimal:
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def scheme_for(level_group: LevelGroup) -> str:
    return "jhs" if level_group == LevelGroup.jhs else "basic"


def load_scale(db: Session, scheme: str) -> list[GradeBoundary]:
    return list(
        db.scalars(
            select(GradeBoundary)
            .where(GradeBoundary.scheme == scheme)
            .order_by(GradeBoundary.min_score.desc())
        )
    )


def lookup_grade(scale: list[GradeBoundary], total: Decimal) -> tuple[str | None, str | None]:
    rounded = int(Decimal(total).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    rounded = max(0, min(100, rounded))
    for boundary in scale:
        if boundary.min_score <= rounded <= boundary.max_score:
            return boundary.grade, boundary.remark
    return None, None


def rank_desc(values: dict[int, Decimal]) -> dict[int, int]:
    ranks = {}
    for key, value in values.items():
        ranks[key] = 1 + sum(1 for other in values.values() if other > value)
    return ranks


def is_published(db: Session, term_id: int, section_id: int) -> bool:
    return db.get(ResultPublication, (term_id, section_id)) is not None


def ensure_not_published(db: Session, term_id: int, section_id: int) -> None:
    if is_published(db, term_id, section_id):
        raise ConflictError(
            "Results for this class and term are already published. Unpublish them before editing.",
            code="results_published",
        )


def _attendance_counts(
    db: Session, student_ids: list[int], term: Term
) -> dict[int, tuple[int, int]]:
    rows = db.execute(
        select(StudentAttendance.student_id, StudentAttendance.status, func.count())
        .where(
            StudentAttendance.student_id.in_(student_ids),
            StudentAttendance.date.between(term.start_date, term.end_date),
        )
        .group_by(StudentAttendance.student_id, StudentAttendance.status)
    ).all()
    present: dict[int, int] = defaultdict(int)
    total: dict[int, int] = defaultdict(int)
    for student_id, status, count in rows:
        total[student_id] += count
        if status in (AttendanceStatus.present, AttendanceStatus.late, AttendanceStatus.excused):
            present[student_id] += count
    return {sid: (present[sid], total[sid]) for sid in student_ids}


def compute_section_results(db: Session, term_id: int, section_id: int) -> dict:
    term = db.get(Term, term_id)
    section = db.get(ClassSection, section_id)
    if term is None or section is None:
        raise NotFoundError("Term or section not found")
    ensure_not_published(db, term_id, section_id)
    profile = db.get(SchoolProfile, 1)
    class_weight = Decimal(profile.class_score_weight if profile else 30)
    exam_weight = Decimal(profile.exam_score_weight if profile else 70)
    scale = load_scale(db, scheme_for(section.school_class.level_group))

    students = list(
        db.scalars(
            select(Student).where(
                Student.section_id == section_id, Student.status == StudentStatus.active
            )
        ).unique()
    )
    ids = [s.id for s in students]
    if not ids:
        return {"students_ranked": 0, "subjects": 0}

    class_rows = db.execute(
        select(
            AssessmentScore.student_id,
            Assessment.subject_id,
            func.sum(AssessmentScore.score),
            func.sum(Assessment.max_score),
        )
        .join(Assessment, Assessment.id == AssessmentScore.assessment_id)
        .where(Assessment.term_id == term_id, AssessmentScore.student_id.in_(ids))
        .group_by(AssessmentScore.student_id, Assessment.subject_id)
    ).all()
    exam_rows = db.execute(
        select(
            ExamScore.student_id, ExamScore.subject_id, func.avg(ExamScore.score / Exam.max_score)
        )
        .join(Exam, Exam.id == ExamScore.exam_id)
        .where(
            Exam.term_id == term_id,
            Exam.kind == ExamKind.end_term,
            ExamScore.student_id.in_(ids),
        )
        .group_by(ExamScore.student_id, ExamScore.subject_id)
    ).all()

    parts: dict[tuple[int, int], dict] = defaultdict(dict)
    for student_id, subject_id, scored, maximum in class_rows:
        if maximum and maximum > 0:
            parts[(student_id, subject_id)]["class"] = q2(
                Decimal(scored) / Decimal(maximum) * class_weight
            )
    for student_id, subject_id, ratio in exam_rows:
        if ratio is not None:
            parts[(student_id, subject_id)]["exam"] = q2(Decimal(ratio) * exam_weight)

    existing_remarks = {
        r.student_id: (r.class_teacher_remark, r.headmaster_remark)
        for r in db.scalars(
            select(TermResult).where(TermResult.term_id == term_id, TermResult.student_id.in_(ids))
        )
    }
    db.execute(
        delete(TermResult).where(TermResult.term_id == term_id, TermResult.student_id.in_(ids))
    )
    db.flush()

    by_subject: dict[int, dict[int, Decimal]] = defaultdict(dict)
    for (student_id, subject_id), values in parts.items():
        total = q2(values.get("class", Decimal(0)) + values.get("exam", Decimal(0)))
        by_subject[subject_id][student_id] = total
    subject_ranks = {sid: rank_desc(totals) for sid, totals in by_subject.items()}

    per_student: dict[int, list[tuple[int, dict, Decimal]]] = defaultdict(list)
    for (student_id, subject_id), values in parts.items():
        per_student[student_id].append((subject_id, values, by_subject[subject_id][student_id]))

    totals = {
        sid: q2(sum((t for _, _, t in items), Decimal(0))) for sid, items in per_student.items()
    }
    positions = rank_desc(totals)
    attendance = _attendance_counts(db, ids, term)

    for student_id, items in per_student.items():
        days_present, days_total = attendance.get(student_id, (0, 0))
        remarks = existing_remarks.get(student_id, (None, None))
        result = TermResult(
            student_id=student_id,
            term_id=term_id,
            section_id=section_id,
            total_score=totals[student_id],
            average_score=q2(totals[student_id] / len(items)),
            subjects_count=len(items),
            position=positions[student_id],
            class_size=len(per_student),
            days_present=days_present,
            days_total=days_total,
            class_teacher_remark=remarks[0],
            headmaster_remark=remarks[1],
        )
        db.add(result)
        db.flush()
        for subject_id, values, total in items:
            grade, remark = lookup_grade(scale, total)
            db.add(
                SubjectResult(
                    term_result_id=result.id,
                    student_id=student_id,
                    term_id=term_id,
                    subject_id=subject_id,
                    class_score=values.get("class"),
                    exam_score=values.get("exam"),
                    total=total,
                    grade=grade,
                    remark=remark,
                    position=subject_ranks[subject_id][student_id],
                )
            )
    db.flush()
    return {"students_ranked": len(per_student), "subjects": len(by_subject)}


def _term_context(db: Session, term_id: int) -> tuple[Term, AcademicYear]:
    term = db.get(Term, term_id)
    if term is None:
        raise NotFoundError("Term not found")
    return term, db.get(AcademicYear, term.academic_year_id)


def build_report_card(db: Session, student_id: int, term_id: int) -> dict:
    result = db.scalar(
        select(TermResult).where(TermResult.student_id == student_id, TermResult.term_id == term_id)
    )
    if result is None:
        raise NotFoundError("No results have been generated for this student and term")
    student = db.get(Student, student_id)
    term, year = _term_context(db, term_id)
    section = db.get(ClassSection, result.section_id)
    subjects = db.execute(
        select(SubjectResult, Subject.name)
        .join(Subject, Subject.id == SubjectResult.subject_id)
        .where(SubjectResult.term_result_id == result.id)
        .order_by(Subject.name)
    ).all()
    profile = db.get(SchoolProfile, 1)
    return {
        "school": {
            "name": profile.name if profile else None,
            "motto": profile.motto if profile else None,
        },
        "student": {
            "id": student.id,
            "name": student.full_name,
            "index_number": student.index_number,
        },
        "section": section.full_name,
        "term": term.name,
        "term_id": term.id,
        "academic_year": year.name,
        "total_score": result.total_score,
        "average_score": result.average_score,
        "position": result.position,
        "class_size": result.class_size,
        "days_present": result.days_present,
        "days_total": result.days_total,
        "class_teacher_remark": result.class_teacher_remark,
        "headmaster_remark": result.headmaster_remark,
        "next_term_begins": term.next_term_begins.isoformat() if term.next_term_begins else None,
        "subjects": [
            {
                "subject_id": row.subject_id,
                "subject": name,
                "class_score": row.class_score,
                "exam_score": row.exam_score,
                "total": row.total,
                "grade": row.grade,
                "remark": row.remark,
                "position": row.position,
            }
            for row, name in subjects
        ],
    }


def build_transcript(db: Session, student_id: int) -> dict:
    student = db.get(Student, student_id)
    if student is None:
        raise NotFoundError("Student not found")
    results = db.execute(
        select(TermResult, Term, AcademicYear)
        .join(Term, Term.id == TermResult.term_id)
        .join(AcademicYear, AcademicYear.id == Term.academic_year_id)
        .where(TermResult.student_id == student_id)
        .order_by(Term.start_date)
    ).all()
    terms = []
    for result, term, year in results:
        subjects = db.execute(
            select(SubjectResult, Subject.name)
            .join(Subject, Subject.id == SubjectResult.subject_id)
            .where(SubjectResult.term_result_id == result.id)
            .order_by(Subject.name)
        ).all()
        section = db.get(ClassSection, result.section_id)
        terms.append(
            {
                "academic_year": year.name,
                "term": term.name,
                "section": section.full_name,
                "average_score": result.average_score,
                "position": result.position,
                "class_size": result.class_size,
                "subjects": [
                    {
                        "subject": name,
                        "class_score": row.class_score,
                        "exam_score": row.exam_score,
                        "total": row.total,
                        "grade": row.grade,
                    }
                    for row, name in subjects
                ],
            }
        )
    return {
        "student": {
            "id": student.id,
            "name": student.full_name,
            "index_number": student.index_number,
            "admission_date": student.admission_date.isoformat(),
            "status": student.status.value,
        },
        "terms": terms,
    }


def build_broadsheet(db: Session, term_id: int, section_id: int) -> dict:
    term, year = _term_context(db, term_id)
    section = db.get(ClassSection, section_id)
    if section is None:
        raise NotFoundError("Section not found")
    results = db.execute(
        select(TermResult, Student)
        .join(Student, Student.id == TermResult.student_id)
        .where(TermResult.term_id == term_id, TermResult.section_id == section_id)
        .order_by(TermResult.position, Student.last_name)
    ).all()
    subject_rows = db.execute(
        select(SubjectResult.term_result_id, SubjectResult.subject_id, SubjectResult.total)
        .join(TermResult, TermResult.id == SubjectResult.term_result_id)
        .where(TermResult.term_id == term_id, TermResult.section_id == section_id)
    ).all()
    subject_ids = sorted({row.subject_id for row in subject_rows})
    subjects = {s.id: s for s in db.scalars(select(Subject).where(Subject.id.in_(subject_ids)))}
    ordered = sorted(subject_ids, key=lambda sid: subjects[sid].name)
    scores: dict[int, dict[int, Decimal]] = defaultdict(dict)
    for term_result_id, subject_id, total in subject_rows:
        scores[term_result_id][subject_id] = total
    return {
        "academic_year": year.name,
        "term": term.name,
        "section": section.full_name,
        "subjects": [
            {"id": sid, "name": subjects[sid].name, "code": subjects[sid].code} for sid in ordered
        ],
        "rows": [
            {
                "position": result.position,
                "student_id": student.id,
                "index_number": student.index_number,
                "name": f"{student.last_name} {student.first_name}",
                "scores": [scores[result.id].get(sid) for sid in ordered],
                "total": result.total_score,
                "average": result.average_score,
            }
            for result, student in results
        ],
    }


def bece_grade_number(grade: str | None) -> int | None:
    if grade is None:
        return None
    try:
        return int(grade)
    except ValueError:
        raise ValidationFailed(
            "BECE analysis needs numeric grades (1 to 9) in the JHS grade scale"
        ) from None


def bece_mock_analysis(db: Session, academic_year_id: int) -> dict:
    final_class = db.scalar(
        select(SchoolClass)
        .where(SchoolClass.level_group == LevelGroup.jhs, SchoolClass.next_class_id.is_(None))
        .order_by(SchoolClass.rank.desc())
    )
    if final_class is None:
        raise NotFoundError("No final JHS class is set up")
    scale = load_scale(db, "jhs")
    term_ids = list(db.scalars(select(Term.id).where(Term.academic_year_id == academic_year_id)))
    exams = list(
        db.scalars(
            select(Exam)
            .where(
                Exam.term_id.in_(term_ids),
                Exam.kind == ExamKind.mock,
                (Exam.class_id.is_(None)) | (Exam.class_id == final_class.id),
            )
            .order_by(Exam.start_date.nulls_last(), Exam.id)
        )
    )
    students = list(
        db.scalars(
            select(Student)
            .join(ClassSection, ClassSection.id == Student.section_id)
            .where(ClassSection.class_id == final_class.id, Student.status == StudentStatus.active)
            .order_by(Student.last_name, Student.first_name)
        ).unique()
    )
    subjects = list(
        db.scalars(select(Subject).where(Subject.is_bece.is_(True)).order_by(Subject.name))
    )
    core_ids = {s.id for s in subjects if s.is_core}
    subject_names = {s.id: s.name for s in subjects}
    student_ids = [s.id for s in students]

    trend: dict[int, list] = defaultdict(list)
    exam_output = []
    for exam in exams:
        rows = db.execute(
            select(ExamScore.student_id, ExamScore.subject_id, ExamScore.score).where(
                ExamScore.exam_id == exam.id,
                ExamScore.student_id.in_(student_ids),
                ExamScore.subject_id.in_(list(subject_names)),
            )
        ).all()
        grades: dict[int, dict[int, int]] = defaultdict(dict)
        percentages: dict[int, list[Decimal]] = defaultdict(list)
        credit_passes: dict[int, int] = defaultdict(int)
        for student_id, subject_id, score in rows:
            pct = Decimal(score) / Decimal(exam.max_score) * 100
            grade, _ = lookup_grade(scale, pct)
            number = bece_grade_number(grade)
            grades[student_id][subject_id] = number
            percentages[subject_id].append(pct)
            if number is not None and number <= 6:
                credit_passes[subject_id] += 1

        aggregates: dict[int, int | None] = {}
        for student in students:
            own = grades.get(student.id, {})
            core_grades = [g for sid, g in own.items() if sid in core_ids]
            elective = sorted(g for sid, g in own.items() if sid not in core_ids)
            if len(core_grades) < len(core_ids) or len(elective) < 2 or not core_ids:
                aggregates[student.id] = None
            else:
                aggregates[student.id] = sum(core_grades) + sum(elective[:2])
            if aggregates[student.id] is not None:
                trend[student.id].append({"exam": exam.name, "aggregate": aggregates[student.id]})

        complete = {sid: agg for sid, agg in aggregates.items() if agg is not None}
        ranked = sorted(complete.items(), key=lambda item: item[1])
        rank_map = {}
        for sid, agg in ranked:
            rank_map[sid] = 1 + sum(1 for _, other in ranked if other < agg)

        distribution: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for student_grades in grades.values():
            for subject_id, grade in student_grades.items():
                distribution[subject_id][str(grade)] += 1

        exam_output.append(
            {
                "exam_id": exam.id,
                "exam": exam.name,
                "students": [
                    {
                        "student_id": s.id,
                        "index_number": s.index_number,
                        "name": f"{s.first_name} {s.last_name}",
                        "aggregate": aggregates[s.id],
                        "position": rank_map.get(s.id),
                        "grades": {
                            subject_names[sid]: g for sid, g in grades.get(s.id, {}).items()
                        },
                        "complete": aggregates[s.id] is not None,
                    }
                    for s in students
                ],
                "subject_stats": [
                    {
                        "subject": subject_names[sid],
                        "average_percentage": float(q2(sum(vals) / len(vals))),
                        "credit_pass_rate": float(
                            q2(Decimal(credit_passes[sid]) / len(vals) * 100)
                        ),
                        "grade_distribution": dict(sorted(distribution[sid].items())),
                    }
                    for sid, vals in sorted(
                        percentages.items(), key=lambda kv: subject_names[kv[0]]
                    )
                ],
                "class_average_aggregate": float(q2(sum(complete.values()) / len(complete)))
                if complete
                else None,
                "at_risk": [sid for sid, agg in complete.items() if agg >= 30],
            }
        )
    return {
        "academic_year_id": academic_year_id,
        "class": final_class.name,
        "mock_exams": exam_output,
        "trend": {str(sid): points for sid, points in trend.items()},
    }
