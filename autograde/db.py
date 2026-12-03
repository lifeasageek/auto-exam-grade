"""SQLite persistence. The dashboard reads and writes only through this module.

Corrections never overwrite silently: every manual change goes through
`record_change`, which appends a ChangeLog row with the old and new value.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlmodel import Field, Session, SQLModel, create_engine, select

from .models import ExamSpec, GradeResult, MatchResult, SheetReading


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Exam(SQLModel, table=True):
    id: str = Field(primary_key=True)
    title: str
    kind: str
    spec_json: str  # ExamSpec incl. answer key; editable from the dashboard
    pdf_path: str = ""
    created_at: datetime = Field(default_factory=_now)

    @property
    def spec(self) -> ExamSpec:
        return ExamSpec.model_validate_json(self.spec_json)


class Student(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    exam_id: str = Field(index=True, foreign_key="exam.id")
    student_id: str
    name: str


class Submission(SQLModel, table=True):
    """One student's sheet (one or more pages) in one exam."""
    id: int | None = Field(default=None, primary_key=True)
    exam_id: str = Field(index=True, foreign_key="exam.id")
    sheet_index: int
    pages_json: str  # list[PageImage] as JSON
    readings_json: str = "[]"  # list[SheetReading] as JSON, one per reader
    student_id: str | None = None  # assigned roster id (None = unmatched)
    match_json: str = "{}"  # MatchResult as JSON
    reviewed: bool = False  # a human marked the whole sheet done

    @property
    def readings(self) -> list[SheetReading]:
        return [SheetReading.model_validate(r) for r in json.loads(self.readings_json)]

    @property
    def match(self) -> MatchResult | None:
        d = json.loads(self.match_json)
        return MatchResult.model_validate(d) if d else None


class Answer(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    submission_id: int = Field(index=True, foreign_key="submission.id")
    question: str
    readings_json: str = "[]"  # list[{"reader":..., "text":..., ...}] per reader for this question
    auto_json: str = "{}"  # GradeResult from the auto-grader
    # final values (auto unless overridden by a human)
    final_text: str = ""
    points: float = 0.0
    max_points: float = 1.0
    status: str = "review"  # correct | wrong | review
    flags_json: str = "[]"
    text_overridden: bool = False  # human corrected what the student wrote
    points_overridden: bool = False  # human set the score directly
    y_top: float | None = None
    y_bottom: float | None = None
    page: int = 0

    @property
    def flags(self) -> list[str]:
        return json.loads(self.flags_json)

    @property
    def auto(self) -> GradeResult | None:
        d = json.loads(self.auto_json)
        return GradeResult.model_validate(d) if d else None


class ChangeLog(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=_now)
    user: str = "grader"
    exam_id: str = Field(index=True)
    entity: str  # "answer" | "submission" | "exam"
    entity_id: str
    field: str
    old: str = ""
    new: str = ""
    note: str = ""


# ---------------------------------------------------------------- course folders (sources.py)

class PdfHash(SQLModel, table=True):
    """Cache of a scanned PDF's sha256 and page count, valid while (size, mtime_ns) match."""
    path: str = Field(primary_key=True)  # resolved absolute path
    size: int
    mtime_ns: int
    sha256: str
    pages: int = 0  # -1: not a readable PDF
    checked_at: datetime = Field(default_factory=_now)


class PdfAssignment(SQLModel, table=True):
    """A human's PDF -> session mapping, by course and file name (kept when the file is replaced)."""
    course_id: str = Field(primary_key=True)
    pdf_name: str = Field(primary_key=True)
    session: str
    sha256: str = ""  # of the file when it was assigned (for display)
    assigned_at: datetime = Field(default_factory=_now)


class PdfDetection(SQLModel, table=True):
    """Result of reading a PDF's first sheets to guess its session, by file content."""
    course_id: str = Field(primary_key=True)
    sha256: str = Field(primary_key=True)
    pdf_name: str = ""  # name when detected
    session: str | None = None  # best-scoring session
    score: float = 0.0
    runner_up: str | None = None
    runner_up_score: float = 0.0
    auto: bool = False  # clearly ahead: maps the PDF without a human
    scores_json: str = "{}"  # {session: score}
    reader: str = ""
    detected_at: datetime = Field(default_factory=_now)


class ExamSource(SQLModel, table=True):
    """Sync state of an exam that belongs to a course folder session."""
    exam_id: str = Field(primary_key=True)
    course_id: str = Field(index=True)
    session: str
    sources_json: str = "[]"  # [{"name", "sha256", "size"}] of the PDFs last read (sorted by name)
    read_sha: str = ""  # sha256 of the PDF file the exam was last read from (Exam.pdf_path)
    key_json: str = ""  # this session's ExamSpec as parsed from answer-key.md at the last sync
    roster_hash: str = ""  # sha256 of student-list.md at the last sync
    last_synced: datetime | None = None


# ---------------------------------------------------------------- engine

def get_engine(db_path: str | Path):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return engine


def record_change(session: Session, *, exam_id: str, entity: str, entity_id: Any,
                  field: str, old: Any, new: Any, user: str = "grader", note: str = "") -> None:
    def s(v: Any) -> str:
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    session.add(ChangeLog(exam_id=exam_id, entity=entity, entity_id=str(entity_id),
                          field=field, old=s(old), new=s(new), user=user, note=note))


def apply_grade(ans: Answer, g: GradeResult) -> None:
    """Store an auto-grade on an Answer, keeping any human overrides."""
    ans.auto_json = g.model_dump_json()
    ans.max_points = g.max_points
    if not ans.text_overridden:
        ans.final_text = g.final_text
    if not ans.points_overridden:
        ans.points = g.points
        ans.status = g.status
        ans.flags_json = json.dumps(g.flags)


def accepted_answers(session: Session, exam_id: str) -> dict[int, bool]:
    """Latest "accepted" marker per answer id, from the ChangeLog (same rule as the dashboard)."""
    rows = session.exec(select(ChangeLog.entity_id, ChangeLog.new).where(
        ChangeLog.exam_id == exam_id, ChangeLog.entity == "answer", ChangeLog.field == "accepted")
        .order_by(ChangeLog.id)).all()
    out: dict[int, bool] = {}
    for eid, new in rows:
        try:
            out[int(eid)] = new == "true"
        except ValueError:
            pass
    return out


def submissions_for(session: Session, exam_id: str) -> list[Submission]:
    return list(session.exec(select(Submission).where(Submission.exam_id == exam_id)
                             .order_by(Submission.sheet_index)))


def answers_for(session: Session, submission_id: int) -> list[Answer]:
    return list(session.exec(select(Answer).where(Answer.submission_id == submission_id)))
