"""End-to-end run: PDF -> pages -> readings -> roster match -> grades -> SQLite.

run()    process a PDF for a new exam (replace=True starts over and discards corrections)
rerun()  re-read an exam already in the DB from its PDF (perhaps a better rescan, or with
         late sheets added), carrying manual corrections over where the reading is unchanged

Both write everything in one transaction after reading succeeded, so a failed run
loses nothing, and both ingest into a fresh folder so the page images the current DB
rows point at are never overwritten.
"""

from __future__ import annotations

import errno
import json
import logging
import secrets
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlmodel import Session, select

from . import db as dbm
from .grading import grade_sheet, grade_text
from .grouping import group_pages
from .ingest import ingest_pdf
from .matching import match_students
from .models import (AnswerReading, ExamSpec, GradeResult, MatchResult, QuestionSpec, RosterEntry,
                     SheetImages, SheetReading)
from .recognize import build_reader, read_batch

log = logging.getLogger(__name__)

DEFAULT_READERS = ["claude-code:opus"]

Progress = Callable[[str, int, int], None]  # (phase, done, total); phase: ingest | read | save


class ExamExists(Exception):
    pass


def _answer_for(reading: SheetReading, qid: str) -> AnswerReading | None:
    for a in reading.answers:
        if a.question == qid:
            return a
    return None


def _ws(s: str | None) -> str:
    """strip + collapse whitespace."""
    return " ".join((s or "").split())


def _report(progress: Progress | None, phase: str, done: int, total: int) -> None:
    if progress is None:
        return
    try:
        progress(phase, done, total)
    except Exception:  # a broken progress display must not fail a long run
        log.exception("progress callback failed")


def _run_dir(work_dir: str | Path, exam_id: str) -> Path:
    """A fresh folder per run: work_dir/<exam_id>/<UTC timestamp>-<random>/."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d = Path(work_dir) / exam_id / f"{stamp}-{secrets.token_hex(3)}"
    d.mkdir(parents=True, exist_ok=False)
    return d


def _ingest_and_read(spec: ExamSpec, pdf: str | Path, readers: list[str], work_dir: str | Path,
                     progress: Progress | None, roster: list[RosterEntry] | None = None
                     ) -> tuple[list[SheetImages], list[list[SheetReading]]]:
    """Render the PDF into a fresh folder and read every sheet with every reader.

    A sheet of several pages (spec.pages_per_student > 1) is not paired by scan order:
    every page is read on its own and the pages are grouped into students' sheets by the
    student each names and the questions on it (grouping.group_pages), so pages may come
    in any order.

    Returns (sheets, sheet_readings) with sheet_readings[i] = every reader's reading of sheet i."""
    reader_objs = [build_reader(r) for r in readers]  # a bad reader spec fails before ingest
    work = _run_dir(work_dir, spec.id)
    log.info("ingest %s -> %s", pdf, work)
    by_page = spec.pages_per_student > 1
    sheets = ingest_pdf(pdf, work, pages_per_student=1 if by_page else spec.pages_per_student,
                        on_page=lambda d, t: _report(progress, "ingest", d, t))

    total = len(sheets) * len(reader_objs)
    done = 0
    _report(progress, "read", 0, total)

    def sheet_done(_sheet: SheetImages) -> None:  # read_batch serializes these calls
        nonlocal done
        done += 1
        _report(progress, "read", done, total)

    per_reader: list[list[SheetReading]] = []
    for r in reader_objs:
        log.info("reading %d sheets with %s", len(sheets), r.name)
        per_reader.append(read_batch(r, sheets, spec, on_done=sheet_done))
    readings = [[pr[i] for pr in per_reader] for i in range(len(sheets))]
    if by_page:
        return group_pages(sheets, readings, roster or [], spec)
    return sheets, readings


def _add_sheet(s: Session, spec: ExamSpec, exam_id: str, sheet: SheetImages,
               readings: list[SheetReading], m: MatchResult
               ) -> tuple[dbm.Submission, list[tuple[QuestionSpec, dbm.Answer, GradeResult]]]:
    """Insert one sheet's Submission and auto-graded Answers (flushed, so ids are set)."""
    sub = dbm.Submission(
        exam_id=exam_id, sheet_index=sheet.sheet_index,
        pages_json=json.dumps([p.model_dump() for p in sheet.pages]),
        readings_json=json.dumps([r.model_dump() for r in readings], ensure_ascii=False),
        student_id=m.student_id, match_json=m.model_dump_json())
    s.add(sub)
    s.flush()
    rows = []
    for q, g in zip(spec.questions, grade_sheet(spec, readings)):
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
        s.add(ans)
        rows.append((q, ans, g))
    s.flush()
    return sub, rows


def _delete_submissions(s: Session, exam_id: str, note: str) -> None:
    """Delete an exam's submissions and answers.

    SQLite reuses the rowids of deleted rows, so a brand-new answer can get the id of a
    deleted one and inherit its "accepted" ChangeLog marker. Every deleted answer whose
    latest marker is true therefore gets an accepted=false entry first."""
    accepted = dbm.accepted_answers(s, exam_id)
    for sub in dbm.submissions_for(s, exam_id):
        for a in dbm.answers_for(s, sub.id):
            if accepted.get(a.id):
                dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=a.id,
                                  field="accepted", old=True, new=False, note=note)
            s.delete(a)
        s.delete(sub)
    s.flush()


# ---------------------------------------------------------------- run

def run(*, db_path: str | Path, spec: ExamSpec, roster: list[RosterEntry], pdf: str | Path,
        readers: list[str], work_dir: str | Path, replace: bool = False,
        progress: Progress | None = None) -> dict:
    """Process one PDF for one exam and store everything for review.

    Refuses to overwrite an exam already in the DB (it may hold manual
    corrections) unless replace=True; rerun() keeps them instead.
    """
    engine = dbm.get_engine(db_path)
    with Session(engine) as s:
        existing = s.get(dbm.Exam, spec.id)
        if existing and not replace:
            raise ExamExists(f"exam {spec.id!r} already in {db_path}; pass replace=True to discard it")
    # The old exam (if replacing) is deleted only after reading succeeded, in the
    # same transaction that inserts the new results, so a failed run loses nothing.
    sheets, sheet_readings = _ingest_and_read(spec, pdf, readers, work_dir, progress, roster)
    matches = match_students(sheet_readings, roster)

    stats = {"sheets": len(sheets), "matched": 0, "review": 0}
    _report(progress, "save", 0, len(sheets))
    with Session(engine) as s:
        if s.get(dbm.Exam, spec.id):
            _delete_exam(s, spec.id)
            s.flush()
        s.add(dbm.Exam(id=spec.id, title=spec.title, kind=spec.kind,
                       spec_json=spec.model_dump_json(), pdf_path=str(pdf)))
        for st in roster:
            s.add(dbm.Student(exam_id=spec.id, student_id=st.student_id, name=st.name))
        for k, (sheet, readings, m) in enumerate(zip(sheets, sheet_readings, matches)):
            _report(progress, "save", k, len(sheets))
            _, rows = _add_sheet(s, spec, spec.id, sheet, readings, m)
            stats["matched"] += m.student_id is not None
            stats["review"] += sum(g.status == "review" for _, _, g in rows)
        s.commit()
    _report(progress, "save", len(sheets), len(sheets))
    stats["unmatched"] = stats["sheets"] - stats["matched"]
    return stats


def _delete_exam(s: Session, exam_id: str) -> None:
    _delete_submissions(s, exam_id, "exam re-run with replace")
    for st in s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id)):
        s.delete(st)
    exam = s.get(dbm.Exam, exam_id)
    if exam:
        s.delete(exam)
    dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id,
                      field="replaced", old="", new="", note="exam re-run with replace")


# ---------------------------------------------------------------- rerun

@dataclass
class _OldAnswer:
    """What rerun needs of an answer that is about to be deleted."""
    id: int
    question: str
    reading: str  # the auto reading (primary reader's text) the grade was based on
    final_text: str
    text_overridden: bool
    points: float
    max_points: float
    status: str
    flags_json: str
    points_overridden: bool
    accepted: bool

    @property
    def corrected(self) -> bool:
        return self.text_overridden or self.points_overridden or self.accepted

    def summary(self) -> str:
        parts = [f"read {self.reading!r}"]
        if self.text_overridden:
            parts.append(f"text corrected to {self.final_text!r}")
        if self.points_overridden:
            parts.append(f"points set to {self.points:g}/{self.max_points:g} ({self.status})")
        if self.accepted:
            parts.append(f"accepted at {self.points:g}/{self.max_points:g}")
        return "; ".join(parts)


@dataclass
class _OldSub:
    sheet_index: int
    student_id: str | None
    header: tuple[str, str] | None  # first reader's (student_id_text, name_text), normalized
    match: dict
    reviewed: bool
    answers: dict[str, _OldAnswer] = field(default_factory=dict)  # by question

    @property
    def manual(self) -> bool:
        return self.match.get("method") == "manual" and bool(self.student_id)

    def label(self) -> str:
        return self.student_id or f"unmatched sheet {self.sheet_index + 1}"


def _header_of(reading: dict | SheetReading | None) -> tuple[str, str] | None:
    if reading is None:
        return None
    if isinstance(reading, SheetReading):
        return _ws(reading.student_id_text), _ws(reading.name_text)
    return _ws(reading.get("student_id_text")), _ws(reading.get("name_text"))


def _auto_reading(a: dbm.Answer) -> str:
    """The auto reading an answer's grade was based on: the primary reader's text.

    Answer.auto_json holds it unless the text was corrected (the dashboard then regrades
    from the corrected text and stores that grade as auto_json), so for corrected text
    it comes from the per-reader readings, the way grading.grade_question picks it."""
    auto = json.loads(a.auto_json or "{}")
    if not a.text_overridden and "final_text" in auto:
        return auto["final_text"] or ""
    try:
        readings = json.loads(a.readings_json or "[]")
    except ValueError:
        readings = []
    for r in readings:
        if isinstance(r, dict) and not r.get("missing"):
            return "" if r.get("blank") else (r.get("text") or "")
    return "" if readings else (auto.get("final_text") or "")


def _load_old(s: Session, exam_id: str) -> list[_OldSub]:
    accepted = dbm.accepted_answers(s, exam_id)
    out = []
    for sub in dbm.submissions_for(s, exam_id):
        try:
            readings = json.loads(sub.readings_json or "[]")
        except ValueError:
            readings = []
        try:
            match = json.loads(sub.match_json or "{}") or {}
        except ValueError:
            match = {}
        o = _OldSub(sheet_index=sub.sheet_index, student_id=sub.student_id,
                    header=_header_of(readings[0]) if readings else None,
                    match=match, reviewed=sub.reviewed)
        for a in sorted(dbm.answers_for(s, sub.id), key=lambda a: a.id):
            o.answers.setdefault(a.question, _OldAnswer(
                id=a.id, question=a.question, reading=_auto_reading(a), final_text=a.final_text,
                text_overridden=a.text_overridden, points=a.points, max_points=a.max_points,
                status=a.status, flags_json=a.flags_json, points_overridden=a.points_overridden,
                accepted=bool(accepted.get(a.id))))
        out.append(o)
    return out


def _manual_assignments(sheet_readings: list[list[SheetReading]], old: list[_OldSub],
                        roster_ids: set[str]) -> dict[int, _OldSub]:
    """Sheet position -> old manually assigned submission whose header reads exactly the same.

    Only unambiguous cases: the header occurs on exactly one new sheet, and every old
    manual sheet with that header went to the same student. A student is used once."""
    by_header: dict[tuple[str, str], list[_OldSub]] = {}
    for o in old:
        if o.manual and o.header is not None and o.student_id in roster_ids:
            by_header.setdefault(o.header, []).append(o)
    headers = [_header_of(rs[0]) if rs else None for rs in sheet_readings]
    counts = Counter(h for h in headers if h is not None)
    out: dict[int, _OldSub] = {}
    used: set[str] = set()
    for i, h in enumerate(headers):
        if h is None or counts[h] != 1 or h not in by_header:
            continue
        students = {o.student_id for o in by_header[h]}
        if len(students) != 1:
            continue
        o = by_header[h][0]
        if o.student_id in used:
            continue
        used.add(o.student_id)
        out[i] = o
    return out


def _match(sheets: list[SheetImages], sheet_readings: list[list[SheetReading]],
           roster: list[RosterEntry], manual: dict[int, _OldSub]) -> list[MatchResult]:
    """Manual assignments first; the matcher distributes the other sheets and students."""
    taken = {o.student_id for o in manual.values()}
    rest = [i for i in range(len(sheets)) if i not in manual]
    auto = match_students([sheet_readings[i] for i in rest],
                          [r for r in roster if r.student_id not in taken])
    out: list[MatchResult | None] = [None] * len(sheets)
    for i, m in zip(rest, auto):
        out[i] = m.model_copy(update={"sheet_index": sheets[i].sheet_index})
    for i, o in manual.items():
        try:
            candidates = [tuple(c) for c in o.match.get("candidates") or []]
            out[i] = MatchResult(sheet_index=sheets[i].sheet_index, student_id=o.student_id,
                                 score=1.0, method="manual", candidates=candidates, flags=[])
        except Exception:
            out[i] = MatchResult(sheet_index=sheets[i].sheet_index, student_id=o.student_id,
                                 score=1.0, method="manual")
    return out  # type: ignore[return-value]


def rerun(*, db_path: str | Path, exam_id: str, readers: list[str], work_dir: str | Path,
          pdf: str | Path | None = None, progress: Progress | None = None) -> dict:
    """Re-read an exam that is already in the DB, keeping manual corrections where they still apply.

    Spec (with dashboard key edits) and roster come from the DB; the PDF is Exam.pdf_path
    unless `pdf` is given (then Exam.pdf_path is set to it). Raises LookupError if the exam
    is not in the DB, FileNotFoundError if the PDF is missing. progress(phase, done, total)
    is called with phase "ingest" (pages), "read" (sheets x readers) and "save" (sheets).

    Corrections are matched by (student, question). A correction (text or points override,
    or an "accepted" marker) is carried over when the new auto reading equals the old one
    (whitespace-normalized); otherwise the answer is reopened: status "review", flag
    "reread_changed", and a ChangeLog "reread" entry describing the old correction. A
    manual student assignment is reused for a new sheet whose header (first reader's
    student id and name) reads exactly as on the old sheet. Submission.reviewed is kept
    for the same student when none of the sheet's answers were reopened.

    Everything is written in one transaction after reading succeeded.

    Returns {"sheets", "matched", "unmatched", "review", "carried", "reopened", "dropped"}:
    review = answers that still need a check (status review, no carried correction);
    carried / reopened / dropped count corrected answers: carried over, not carried because
    the reading changed, and not placed because their student has no sheet in the new run
    (also corrections on old unmatched sheets, or on a student's extra duplicate sheet).
    """
    engine = dbm.get_engine(db_path)
    with Session(engine) as s:
        exam = s.get(dbm.Exam, exam_id)
        if exam is None:
            raise LookupError(f"exam {exam_id!r} not in {db_path}")
        spec = exam.spec
        old_pdf = exam.pdf_path
        roster0 = [RosterEntry(student_id=st.student_id, name=st.name) for st in
                   s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id))]
    pdf_path = Path(pdf) if pdf is not None else (Path(old_pdf) if old_pdf else None)
    if pdf_path is None or not pdf_path.is_file():
        raise FileNotFoundError(errno.ENOENT, f"PDF for exam {exam_id!r} not found",
                                str(pdf_path) if pdf_path else "(no PDF recorded)")

    sheets, sheet_readings = _ingest_and_read(spec, pdf_path, readers, work_dir, progress, roster0)

    n = len(sheets)
    _report(progress, "save", 0, n)
    stats = {"sheets": n, "matched": 0, "unmatched": 0, "review": 0,
             "carried": 0, "reopened": 0, "dropped": 0}
    with Session(engine) as s:
        # take the write lock before reading the current state, so corrections made in
        # the dashboard while the sheets were being read are seen and none slip in now
        s.connection().exec_driver_sql("BEGIN IMMEDIATE")
        exam = s.get(dbm.Exam, exam_id)
        if exam is None:
            raise LookupError(f"exam {exam_id!r} was deleted while re-reading")
        spec = exam.spec  # includes key edits made while reading
        roster = [RosterEntry(student_id=st.student_id, name=st.name) for st in
                  s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id))]
        old = _load_old(s, exam_id)

        manual = _manual_assignments(sheet_readings, old, {r.student_id for r in roster})
        matches = _match(sheets, sheet_readings, roster, manual)
        old_by_student: dict[str, list[_OldSub]] = {}
        for o in old:
            if o.student_id:
                old_by_student.setdefault(o.student_id, []).append(o)

        _delete_submissions(s, exam_id, "exam re-read; answer replaced")
        if pdf is not None:
            exam.pdf_path = str(pdf_path)
            s.add(exam)

        consumed: set[int] = set()  # old answer ids whose correction was carried or reopened
        for k, (sheet, readings, m) in enumerate(zip(sheets, sheet_readings, matches)):
            _report(progress, "save", k, n)
            sub, rows = _add_sheet(s, spec, exam_id, sheet, readings, m)
            stats["matched"] += m.student_id is not None
            prev = None
            if m.student_id:
                cands = old_by_student.get(m.student_id, [])
                if k in manual:
                    prev = manual[k]
                else:
                    header = _header_of(readings[0]) if readings else None
                    prev = next((o for o in cands if o.header == header), cands[0] if cands else None)
            reopened_here = False
            for q, ans, g in rows:
                o = prev.answers.get(q.id) if prev else None
                resolved = False
                if o is not None and o.corrected:
                    consumed.add(o.id)
                    if _ws(o.reading) == _ws(g.final_text):
                        _carry(s, exam_id, spec, q, ans, g, o)
                        stats["carried"] += 1
                        resolved = True
                    else:
                        _reopen(s, exam_id, ans, g, o)
                        stats["reopened"] += 1
                        reopened_here = True
                    s.add(ans)
                stats["review"] += ans.status == "review" and not resolved
            if prev is not None and prev.reviewed and not reopened_here:
                sub.reviewed = True
                s.add(sub)

        dropped = [f"{o.label()} Q{a.question}" for o in old for a in o.answers.values()
                   if a.corrected and a.id not in consumed]
        stats["dropped"] = len(dropped)
        stats["unmatched"] = n - stats["matched"]
        note = (f"re-read {pdf_path.name}: {n} sheets, {stats['matched']} matched, "
                f"{stats['unmatched']} unmatched; corrections: {stats['carried']} carried, "
                f"{stats['reopened']} reopened, {stats['dropped']} dropped")
        if dropped:
            note += " (" + ", ".join(dropped) + ")"
        dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id, field="reread",
                          old=old_pdf, new=str(pdf_path), note=note)
        s.commit()
    _report(progress, "save", n, n)
    return stats


def _carry(s: Session, exam_id: str, spec: ExamSpec, q: QuestionSpec, ans: dbm.Answer,
           g: GradeResult, o: _OldAnswer) -> None:
    """Copy a manual correction onto a new answer whose reading is unchanged."""
    ans.text_overridden = o.text_overridden
    ans.points_overridden = o.points_overridden
    if o.text_overridden:
        ans.final_text = o.final_text
    if o.points_overridden:
        ans.points, ans.status, ans.flags_json = o.points, o.status, o.flags_json
    # regrade what is not overridden; corrected text is graded as the dashboard does
    dbm.apply_grade(ans, grade_text(q, o.final_text, spec.near_miss_distance)
                    if o.text_overridden else g)
    if o.accepted:
        dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=ans.id, field="accepted",
                          old=False, new=True, note="re-read: acceptance carried over")
    dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=ans.id, field="carried_over",
                      old="", new=o.summary(),
                      note="re-read kept the reading; previous correction carried over")


def _reopen(s: Session, exam_id: str, ans: dbm.Answer, g: GradeResult, o: _OldAnswer) -> None:
    """The reading changed: drop the old correction and send the answer back to review."""
    flags = ans.flags
    if "reread_changed" not in flags:
        flags.append("reread_changed")
    ans.flags_json = json.dumps(flags)
    ans.status = "review"
    dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=ans.id, field="reread",
                      old=o.summary(), new=g.final_text,
                      note="re-read changed the reading; previous correction not carried over")
