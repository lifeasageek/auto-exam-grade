"""Tests for autograde.grouping: pages of 2-page sheets in any scan order."""
from __future__ import annotations

from autograde.grouping import group_pages, merge_readings, page_owner
from autograde.models import (AnswerReading, ExamSpec, PageImage, QuestionSpec, RosterEntry,
                              SheetImages, SheetReading)

SPEC = ExamSpec(id="c-final", title="t", kind="quiz", pages_per_student=2, questions=[
    QuestionSpec(id=i, type="word", answers=["x"]) for i in ("1.1", "1.2", "9.1", "9.2")])
ROSTER = [RosterEntry(student_id=f"2026-1000{k}", name=n) for k, n in enumerate(["김민준", "이서연", "박지호"])]
P1, P2 = ("1.1", "1.2"), ("9.1", "9.2")


def page(i: int) -> SheetImages:
    return SheetImages(sheet_index=i, pages=[PageImage(pdf_page=i, path=f"p{i}.png", rotation=0,
                                                       width=10, height=10)])


def reading(student: int | None, qs: tuple[str, ...], text: str = "a") -> SheetReading:
    """Like recognize.parse_reading: every spec question, placeholders for the ones not on the page."""
    sid, name = (ROSTER[student].student_id, ROSTER[student].name) if student is not None else ("", "")
    answers, warnings = [], []
    for q in SPEC.questions:
        if q.id in qs:
            answers.append(AnswerReading(question=q.id, text=f"{text}{q.id}", confidence="high"))
        else:
            answers.append(AnswerReading(question=q.id, text="", blank=True, confidence="low"))
            warnings.append(f"question {q.id} not found on the sheet")
    return SheetReading(reader="r", student_id_text=sid, name_text=name, answers=answers, warnings=warnings)


def group(scan: list[tuple[int | None, tuple[str, ...]]]):
    pages = [page(i) for i in range(len(scan))]
    readings = [[reading(st, qs)] for st, qs in scan]
    return group_pages(pages, readings, ROSTER, SPEC)


def summary(sheets, readings):
    return [([p.pdf_page for p in sh.pages], rs[0].student_id_text) for sh, rs in zip(sheets, readings)]


def test_in_order():
    out = group([(0, P1), (0, P2), (1, P1), (1, P2)])
    assert summary(*out) == [([0, 1], "2026-10000"), ([2, 3], "2026-10001")]


def test_page_two_first_and_shuffled():
    out = group([(1, P2), (0, P2), (1, P1), (2, P1), (0, P1), (2, P2)])
    assert summary(*out) == [([2, 0], "2026-10001"), ([4, 1], "2026-10000"), ([3, 5], "2026-10002")]


def test_all_first_pages_then_all_second_pages():
    out = group([(0, P1), (1, P1), (2, P1), (0, P2), (1, P2), (2, P2)])
    assert summary(*out) == [([0, 3], "2026-10000"), ([1, 4], "2026-10001"), ([2, 5], "2026-10002")]


def test_page_without_header_joins_its_neighbour():
    out = group([(0, P1), (None, P2), (1, P2), (1, P1)])
    assert summary(*out) == [([0, 1], "2026-10000"), ([3, 2], "2026-10001")]


def test_headerless_page_that_fits_nowhere_stays_alone():
    out = group([(0, P1), (0, P2), (None, P2), (1, P1), (1, P2)])
    assert summary(*out) == [([0, 1], "2026-10000"), ([2], ""), ([3, 4], "2026-10001")]


def test_missing_page_and_duplicate_page():
    out = group([(0, P1), (1, P1), (1, P2), (0, P1)])  # student 0: page 1 twice, no page 2
    assert summary(*out) == [([0], "2026-10000"), ([1, 2], "2026-10001"), ([3], "2026-10000")]


def test_merged_answers_point_at_their_page():
    sheets, readings = group([(0, P2), (0, P1)])
    r = readings[0][0]
    assert [(a.question, a.page, a.confidence) for a in r.answers] == [
        ("1.1", 0, "high"), ("1.2", 0, "high"), ("9.1", 1, "high"), ("9.2", 1, "high")]
    assert r.warnings == []
    assert [p.pdf_page for p in sheets[0].pages] == [1, 0]


def test_owner_needs_a_clear_header():
    assert page_owner([reading(None, P1)], ROSTER) is None
    assert page_owner([reading(2, P1)], ROSTER) == "2026-10002"


def test_merge_keeps_written_answer_over_blank():
    a = SheetReading(reader="r", student_id_text="1", name_text="", answers=[
        AnswerReading(question="9.1", text="", blank=True)])
    b = SheetReading(reader="r", student_id_text="", name_text="", answers=[
        AnswerReading(question="9.1", text="Y")])
    (m,) = merge_readings([[a], [b]])
    assert [(x.text, x.page) for x in m.answers] == [("Y", 1)]


def test_question_on_no_page_keeps_one_placeholder():
    sheets, readings = group([(0, ("1.1",)), (0, P2)])
    r = readings[0][0]
    assert [(a.question, a.blank) for a in r.answers][-1] == ("1.2", True)
    assert r.warnings == ["question 1.2 not found on the sheet"]
