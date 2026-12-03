"""Regrade stored answers against an exam's current key, keeping human overrides.

Same behaviour as the dashboard's `_grade` / `_regrade` / `regrade_question` /
`regrade_exam` (autograde/web/app.py), so sync (answer-key.md changes) and the
dashboard regrade the same way:

* an answer is regraded from the readers' stored readings, or from the corrected
  text when a human edited it;
* db.apply_grade keeps text and points overrides;
* every changed grade field is logged in the ChangeLog with the given note;
* bulk regrades keep STICKY_FLAGS ("reread_changed", set by a re-read, not by the
  grader) and the "review" status they force, unless the points were set by hand.
"""

from __future__ import annotations

import json

from sqlmodel import Session, select

from . import db as dbm
from . import grading
from .db import Answer, Exam
from .models import AnswerReading, ExamSpec, GradeResult, QuestionSpec

# Answer flags set outside the grader (by a re-read). A bulk regrade recomputes flags
# from the readings, so these are carried over and keep the answer in "needs check".
STICKY_FLAGS = ("reread_changed",)
GRADE_FIELDS = ("final_text", "points", "status", "flags_json", "max_points")


def answer_readings(a: Answer) -> list[dict]:
    try:
        rs = json.loads(a.readings_json or "[]")
    except json.JSONDecodeError:
        return []
    return [r for r in rs if isinstance(r, dict)]


def grade_answer(a: Answer, q: QuestionSpec, nmd: int) -> GradeResult:
    """Regrade from the readers' readings, or from the corrected text if a human edited it."""
    if not a.text_overridden:
        rs = []
        for r in answer_readings(a):
            try:
                rs.append(AnswerReading.model_validate({**r, "question": r.get("question") or q.id}))
            except Exception:
                rs = []
                break
        if rs:
            return grading.grade_question(q, rs, nmd)
    return grading.grade_text(q, a.final_text, nmd)


def regrade_answer(s: Session, exam_id: str, a: Answer, q: QuestionSpec, nmd: int, note: str,
                   sticky: bool = False) -> bool:
    """Regrade one answer via db.apply_grade (which keeps human overrides); log what changed.

    sticky=True (bulk regrades) keeps STICKY_FLAGS and their "review" status."""
    before = {f: getattr(a, f) for f in GRADE_FIELDS}
    keep = [f for f in a.flags if f in STICKY_FLAGS] if sticky else []
    dbm.apply_grade(a, grade_answer(a, q, nmd))
    if keep and not a.points_overridden:
        a.flags_json = json.dumps([*a.flags, *(f for f in keep if f not in a.flags)])
        a.status = "review"
    changed = False
    for f in GRADE_FIELDS:
        if getattr(a, f) != before[f]:
            dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=a.id, field=f,
                              old=before[f], new=getattr(a, f), note=note)
            changed = True
    s.add(a)
    return changed


def _exam_id(exam: Exam | str) -> str:
    return exam if isinstance(exam, str) else exam.id


def regrade_question(s: Session, exam: Exam | str, spec: ExamSpec, qid: str, note: str) -> tuple[int, int]:
    """Regrade every answer to one question -> (answers, changed)."""
    exam_id = _exam_id(exam)
    q = next(q for q in spec.questions if q.id == qid)
    sub_ids = [sub.id for sub in dbm.submissions_for(s, exam_id)]
    if not sub_ids:
        return 0, 0
    answers = s.exec(select(Answer).where(Answer.submission_id.in_(sub_ids), Answer.question == qid)).all()
    changed = sum(regrade_answer(s, exam_id, a, q, spec.near_miss_distance, note, sticky=True)
                  for a in answers)
    return len(answers), changed


def regrade_exam(s: Session, exam: Exam | str, note: str = "regrade all") -> tuple[int, int]:
    """Regrade every question from the stored readings against the exam's current key
    (keeps manual scores) -> (answers, changed). Does not commit."""
    if isinstance(exam, str):
        found = s.get(Exam, exam)
        if found is None:
            raise LookupError(f"exam {exam!r} not found")
        exam = found
    spec = exam.spec
    n = changed = 0
    for qid in dict.fromkeys(q.id for q in spec.questions):
        a, c = regrade_question(s, exam, spec, qid, note=note)
        n += a
        changed += c
    return n, changed
