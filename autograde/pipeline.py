"""End-to-end run: PDF -> pages -> readings -> roster match -> grades -> SQLite."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlmodel import Session, select

from . import db as dbm
from .grading import grade_sheet
from .ingest import ingest_pdf
from .matching import match_students
from .models import AnswerReading, ExamSpec, RosterEntry, SheetReading
from .recognize import build_reader, read_batch

log = logging.getLogger(__name__)


class ExamExists(Exception):
    pass


def _answer_for(reading: SheetReading, qid: str) -> AnswerReading | None:
    for a in reading.answers:
        if a.question == qid:
            return a
    return None


def run(*, db_path: str | Path, spec: ExamSpec, roster: list[RosterEntry], pdf: str | Path,
        readers: list[str], work_dir: str | Path, replace: bool = False) -> dict:
    """Process one PDF for one exam and store everything for review.

    Refuses to overwrite an exam already in the DB (it may hold manual
    corrections) unless replace=True.
    """
    engine = dbm.get_engine(db_path)
    with Session(engine) as s:
        existing = s.get(dbm.Exam, spec.id)
        if existing and not replace:
            raise ExamExists(f"exam {spec.id!r} already in {db_path}; pass replace=True to discard it")
    # The old exam (if replacing) is deleted only after reading succeeded, in the
    # same transaction that inserts the new results, so a failed run loses nothing.

    work = Path(work_dir) / spec.id
    log.info("ingest %s -> %s", pdf, work)
    sheets = ingest_pdf(pdf, work, pages_per_student=spec.pages_per_student)

    reader_objs = [build_reader(r) for r in readers]
    per_reader: list[list[SheetReading]] = []
    for r in reader_objs:
        log.info("reading %d sheets with %s", len(sheets), r.name)
        per_reader.append(read_batch(r, sheets, spec))
    # sheet_readings[i] = every reader's reading of sheet i
    sheet_readings = [[pr[i] for pr in per_reader] for i in range(len(sheets))]

    matches = match_students(sheet_readings, roster)

    stats = {"sheets": len(sheets), "matched": 0, "review": 0}
    with Session(engine) as s:
        if s.get(dbm.Exam, spec.id):
            _delete_exam(s, spec.id)
            s.flush()
        s.add(dbm.Exam(id=spec.id, title=spec.title, kind=spec.kind,
                       spec_json=spec.model_dump_json(), pdf_path=str(pdf)))
        for st in roster:
            s.add(dbm.Student(exam_id=spec.id, student_id=st.student_id, name=st.name))
        for sheet, readings, m in zip(sheets, sheet_readings, matches):
            sub = dbm.Submission(
                exam_id=spec.id, sheet_index=sheet.sheet_index,
                pages_json=json.dumps([p.model_dump() for p in sheet.pages]),
                readings_json=json.dumps([r.model_dump() for r in readings], ensure_ascii=False),
                student_id=m.student_id, match_json=m.model_dump_json())
            s.add(sub)
            s.flush()
            stats["matched"] += m.student_id is not None
            grades = grade_sheet(spec, readings)
            for q, g in zip(spec.questions, grades):
                ans_readings = [(r.reader, _answer_for(r, q.id)) for r in readings]
                loc = next((a for _, a in ans_readings if a and a.y_top is not None), None)
                ans = dbm.Answer(
                    submission_id=sub.id, question=q.id,
                    readings_json=json.dumps(
                        [{"reader": name, **(a.model_dump() if a else {"missing": True})}
                         for name, a in ans_readings], ensure_ascii=False),
                    y_top=loc.y_top if loc else None, y_bottom=loc.y_bottom if loc else None,
                    page=loc.page if loc else 0)
                dbm.apply_grade(ans, g)
                stats["review"] += g.status == "review"
                s.add(ans)
        s.commit()
    stats["unmatched"] = stats["sheets"] - stats["matched"]
    return stats


def _delete_exam(s: Session, exam_id: str) -> None:
    for sub in dbm.submissions_for(s, exam_id):
        for a in dbm.answers_for(s, sub.id):
            s.delete(a)
        s.delete(sub)
    for st in s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id)):
        s.delete(st)
    exam = s.get(dbm.Exam, exam_id)
    if exam:
        s.delete(exam)
    dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id,
                      field="replaced", old="", new="", note="exam re-run with replace")
