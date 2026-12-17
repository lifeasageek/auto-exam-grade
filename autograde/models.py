"""Shared schemas. Every module talks through these types; change them only here.

Flow:
  ExamSpec + roster + PDF
    -> ingest.ingest_pdf()        -> list[SheetImages]      (one per student)
    -> recognize.Reader.read()    -> SheetReading           (per reader, never sees the key)
    -> matching.match_students()  -> MatchResult per sheet  (roster assignment)
    -> grading.grade_sheet()      -> list[GradeResult]
    -> db                         (persisted, reviewed in the dashboard)
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- inputs

QuestionType = Literal["number", "choice", "word"]
# number: numeric answer, compared numerically (tolerance allowed)
# choice: multiple-choice option number, often written circled (①, (2), 2)
# word:   word or short phrase, compared after normalization


class QuestionSpec(BaseModel):
    id: str  # label as printed in the exam: "1", "2", "3a"
    type: QuestionType
    points: float = 1.0
    answers: list[str]  # accepted answers; the first is the canonical one
    tolerance: float = 0.0  # absolute tolerance for type == "number"
    case_sensitive: bool = False
    exact: bool = False  # word: no typo allowance (a near miss goes to review); key "(exact)"
    prompt: str | None = None  # optional question text, for the dashboard only
    options: list[str] = Field(default_factory=list)  # choice options text, e.g. ["① ...", "② ..."]
    paper: str | None = None  # source paper/section title, e.g. "Branch Privilege Injection (USENIX Security 2025)"
    source_label: str | None = None  # label in the answer key, e.g. "Q1" within the paper


class ExamSpec(BaseModel):
    id: str
    title: str
    kind: Literal["quiz", "exam"]
    session: str | None = None  # e.g. "2026-11-17", the date section of a course answer key
    pages_per_student: int = 1
    questions: list[QuestionSpec]
    # a wrong word answer within this edit distance of an accepted answer is
    # flagged "near_miss" for human review instead of silently marked wrong
    near_miss_distance: int = 2


class RosterEntry(BaseModel):
    # canonical form, e.g. "2026-16180". May be partly masked with '#',
    # e.g. "202####180": masked digits match anything, visible digits must agree.
    student_id: str
    name: str  # Korean or English


# ---------------------------------------------------------------- ingest

Rotation = Literal[0, 90, 180, 270]


class PageImage(BaseModel):
    pdf_page: int  # 0-based page index in the source PDF
    path: str  # upright PNG (rotation already applied)
    rotation: Rotation  # clockwise degrees applied to make it upright
    rotation_confidence: Literal["high", "low"] = "high"
    width: int
    height: int
    ink: float | None = None  # fraction of the page that is ink (ingest's measure); None: not measured


class SheetImages(BaseModel):
    sheet_index: int  # 0-based order in the PDF
    pages: list[PageImage]


# ---------------------------------------------------------------- recognition

Confidence = Literal["high", "medium", "low"]


class AnswerReading(BaseModel):
    question: str  # question label as the student wrote it, normalized to QuestionSpec.id ("Q1." -> "1")
    text: str  # final answer exactly as written (crossed-out parts excluded); "" when blank
    blank: bool = False
    crossed_out: list[str] = Field(default_factory=list)  # struck-through attempts
    hedges: list[str] = Field(default_factory=list)  # tentative alternatives, e.g. "(independently?)"
    extra_text: str = ""  # explanation or other writing beyond the answer itself
    confidence: Confidence = "medium"  # self-reported; weak signal, never trusted alone
    # approximate vertical extent on the page, as fractions of page height (0 = top)
    y_top: float | None = None
    y_bottom: float | None = None
    # horizontal extent of the student's writing (fractions of page width, 0 = left edge);
    # None from readers that only give the vertical extent
    x_left: float | None = None
    x_right: float | None = None
    page: int = 0  # index into SheetImages.pages


class SheetReading(BaseModel):
    reader: str  # e.g. "claude:claude-sonnet-5-5", "manual", "import"
    student_id_text: str  # as written, digits and dashes only if possible
    name_text: str
    header_confidence: Confidence = "medium"
    answers: list[AnswerReading]
    other_text: str = ""  # dates, notes etc. not belonging to an answer
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- matching

class MatchResult(BaseModel):
    sheet_index: int
    student_id: str | None  # roster id assigned, None when unmatched
    score: float  # 0..1
    method: Literal["id_exact", "id_fuzzy+name", "name_only", "unmatched", "manual"]
    candidates: list[tuple[str, float]] = Field(default_factory=list)  # (student_id, score) runners-up
    flags: list[str] = Field(default_factory=list)  # e.g. "id_name_conflict", "duplicate", "low_score"


# ---------------------------------------------------------------- grading

GradeStatus = Literal["correct", "wrong", "review"]

# flag vocabulary (strings, so the dashboard can filter on them):
#   reader_disagree  readers produced different normalized answers
#   low_confidence   reader reported low confidence
#   blank            no answer
#   near_miss        wrong but close to an accepted answer (misspelling or misread)
#   hedged           student wrote a tentative alternative "(x?)"
#   crossed_out      student struck out an earlier answer
#   multiple_answers more than one candidate final answer
#   unparseable      number/choice answer could not be parsed
#   missing          question not found on the sheet
#   other_language   wrong answer written in another language than the key (maybe a translation)
#   typo             small spelling error, graded correct with full marks (informational)
#   reread_changed   a re-read of the PDF changed the reading of an answer that had a
#                    manual correction; the correction was not carried over (pipeline.rerun)
FLAGS = [
    "reader_disagree", "low_confidence", "blank", "near_miss", "hedged",
    "crossed_out", "multiple_answers", "unparseable", "missing", "other_language", "typo",
    "reread_changed",
]
# flags that force status "review" even if the auto-grade looks certain
REVIEW_FLAGS = {"reader_disagree", "low_confidence", "near_miss", "hedged", "multiple_answers",
                "unparseable", "other_language", "missing", "reread_changed"}


class GradeResult(BaseModel):
    question: str
    final_text: str  # the answer that was graded (raw)
    normalized: str  # normalized form used for comparison
    auto_correct: bool | None  # None when it could not be decided
    points: float  # points awarded by the auto-grade
    max_points: float
    status: GradeStatus
    flags: list[str] = Field(default_factory=list)
    matched_answer: str | None = None  # which accepted answer matched (or was closest)
