"""Normalize and grade answers; combine readers into flags. (stub: owned by grading agent)"""
from __future__ import annotations
from .models import AnswerReading, ExamSpec, GradeResult, QuestionSpec, SheetReading


def grade_text(q: QuestionSpec, text: str, near_miss_distance: int = 2) -> GradeResult:
    """Grade one answer string (used for manual text corrections and key edits)."""
    raise NotImplementedError


def grade_question(q: QuestionSpec, readings: list[AnswerReading | None],
                   near_miss_distance: int = 2) -> GradeResult:
    """Grade one question from all readers' readings (None = reader did not find it)."""
    raise NotImplementedError


def grade_sheet(spec: ExamSpec, readings: list[SheetReading]) -> list[GradeResult]:
    """One GradeResult per question in spec order."""
    raise NotImplementedError
