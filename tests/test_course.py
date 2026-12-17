"""Tests for autograde.course. Snippets are invented; the real course folder
is only read (never copied) and those tests skip when it is absent."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from autograde.course import (
    list_sessions,
    load_answer_key,
    load_course,
    load_student_list,
    parse_answer_key,
    parse_student_list,
)

REAL_COURSE = Path(__file__).resolve().parent.parent / "input-data" / "2026-software-security"

KEY = textwrap.dedent("""\
    # Paper Quiz — Answer Key

    ## 2030-01-01

    ### Alpha (Conf 2030)

    **Q1.** Alpha stores _____ in a
    second line of text. (one word)

    **Answer:** **widgets** — accept: `widgets`, `widget`, `Widgets` (any case)

    **Q2.** Which is right?

    - ① The first choice
    - ② The second choice

    **Answer:** **②** — accept: `2`, `②`

    ### Beta (Conf 2031)

    **Q1.** A process does:

    1. **Alloc** X.
    2. **Free** X.
    3. Uses X.

    - Run A: waits.
    - Run B: does not.

    At which step does it break?
    ① alloc ② free  ③ use ④ never

    **Answer:** **③** — accept: `3`, `③`

    **Q2.** The protocol lacks _____ isolation. (two words)

    **Answer:** **context–tool** — accept: `context-tool`, `context–tool`, `context/tool`, `a, b`, `context` (any case)

    ## TBA

    ### Gamma (Conf 2032)

    **Q1.** Gamma uses _____.

    **Answer:** **SFI** — accept: `SFI`, `LFI`

    **Q2.** Gamma also uses _____.

    **Answer:** **4 kB** — accept: `4 kB`, `4096` (any case or spacing)
    """)


@pytest.fixture(scope="module")
def exams():
    return parse_answer_key(KEY, "course-x")


def test_sessions_and_exam_fields(exams):
    assert list(exams) == ["2030-01-01", "TBA"]
    e = exams["2030-01-01"]
    assert e.id == "course-x-2030-01-01"
    assert e.title == "Paper quiz 2030-01-01"
    assert e.kind == "quiz" and e.session == "2030-01-01"
    assert exams["TBA"].id == "course-x-TBA"


def test_numbering_across_papers(exams):
    qs = exams["2030-01-01"].questions
    assert [q.id for q in qs] == ["1", "2", "3", "4"]
    assert [q.source_label for q in qs] == ["Q1", "Q2", "Q1", "Q2"]
    assert [q.paper for q in qs] == ["Alpha (Conf 2030)"] * 2 + ["Beta (Conf 2031)"] * 2
    assert all(q.points == 1 for q in qs)


def test_multiline_word_question(exams):
    q = exams["2030-01-01"].questions[0]
    assert q.type == "word"
    assert q.prompt == "Alpha stores _____ in a\nsecond line of text. (one word)"
    assert q.answers == ["widgets", "widget", "Widgets"]
    assert q.options == []
    assert q.case_sensitive is False


def test_bullet_options(exams):
    q = exams["2030-01-01"].questions[1]
    assert q.type == "choice"
    assert q.answers == ["2"]
    assert q.options == ["① The first choice", "② The second choice"]
    assert q.prompt == "Which is right?"


def test_inline_options_and_numbered_steps(exams):
    q = exams["2030-01-01"].questions[2]
    assert q.type == "choice" and q.answers == ["3"]
    assert q.options == ["① alloc", "② free", "③ use", "④ never"]
    # numbered steps and non-option bullets stay in the prompt
    assert "1. **Alloc** X." in q.prompt
    assert "3. Uses X." in q.prompt
    assert "- Run A: waits." in q.prompt
    assert q.prompt.endswith("At which step does it break?")
    assert "①" not in q.prompt


def test_accept_list_with_punctuation_and_en_dash(exams):
    q = exams["2030-01-01"].questions[3]
    assert q.type == "word"
    assert q.answers == ["context–tool", "context-tool", "context/tool", "a, b", "context"]
    assert q.case_sensitive is False


def test_case_sensitivity(exams):
    sfi, kb = exams["TBA"].questions
    assert sfi.answers == ["SFI", "LFI"] and sfi.case_sensitive is True  # no marker, uppercase
    assert kb.case_sensitive is False  # "(any case or spacing)"


def test_lowercase_without_marker_is_insensitive():
    key = "## d\n### P\n**Q1.** x\n**Answer:** **stack** — accept: `stack`, `the stack`\n"
    q = parse_answer_key(key, "c")["d"].questions[0]
    assert q.answers == ["stack", "the stack"] and q.case_sensitive is False


def test_question_without_answer_is_an_error():
    with pytest.raises(ValueError, match="no \\*\\*Answer"):
        parse_answer_key("## d\n### P\n**Q1.** x\n\n**Q2.** y\n**Answer:** **a**\n", "c")


def test_load_answer_key_uses_folder_name(tmp_path):
    folder = tmp_path / "my-course"
    folder.mkdir()
    (folder / "answer-key.md").write_text(KEY, encoding="utf-8")
    exams = load_answer_key(folder / "answer-key.md")
    assert exams["TBA"].id == "my-course-TBA"
    assert list_sessions(folder / "answer-key.md") == ["2030-01-01", "TBA"]


PRINTED = textwrap.dedent("""\
    ## final

    Title: Final exam
    Pages per student: 2

    ### 1. True or false (4 pts)

    **Q1.1.** (2 pts) T or F: one.

    **Answer:** **T** — accept: `T`, `True` (any case)

    **Q7.1.a.A.** (1.5 pts) line A?

    **Answer:** **1** — accept: `1`

    **Q16.A0.** A0?

    **Answer:** **0x48** — accept: `0x48`, `72`
    """)


def test_printed_sheet_labels_points_and_settings():
    e = parse_answer_key(PRINTED, "c")["final"]
    assert e.id == "c-final" and e.title == "Final exam" and e.pages_per_student == 2
    assert [q.id for q in e.questions] == ["1.1", "7.1.a.A", "16.A0"]
    assert [q.points for q in e.questions] == [2.0, 1.5, 1.0]
    assert e.questions[0].prompt == "T or F: one."
    assert e.questions[1].source_label == "Q7.1.a.A"


def test_plain_labels_keep_numbering_and_defaults():
    e = parse_answer_key(KEY, "c")["2030-01-01"]
    assert e.title == "Paper quiz 2030-01-01" and e.pages_per_student == 1
    assert all(q.points == 1.0 for q in e.questions)


def test_duplicate_printed_label_is_an_error():
    with pytest.raises(ValueError, match="the same once dots are ignored"):
        parse_answer_key("## f\n**Q1.1.** x\n**Answer:** **a**\n\n**Q1.1.** y\n**Answer:** **b**\n", "c")


def test_printed_labels_that_differ_only_by_dots_are_an_error():
    with pytest.raises(ValueError, match="Q1.1 and Q11.0|Q1.1 and Q11"):
        parse_answer_key("## f\n**Q1.1.** x\n**Answer:** **a**\n\n**Q11.** y\n**Answer:** **b**\n", "c")


def test_points_on_the_line_after_the_label():
    q = parse_answer_key("## f\n**Q1.1.**\n(2 pts) a?\n\n**Answer:** **a**\n", "c")["f"].questions[0]
    assert q.points == 2.0 and q.prompt == "a?"


def test_setting_after_a_question_is_an_error():
    with pytest.raises(ValueError, match="must come before the first question"):
        parse_answer_key("## s\n**Q1.** x\n**Answer:** **a**\n\nTitle: late\n", "c")


def test_exact_marker():
    q = parse_answer_key("## f\n**Q1.** x\n**Answer:** **flag.txt** — accept: `flag.txt` (exact)\n", "c")["f"].questions[0]
    assert q.exact and q.case_sensitive and q.answers == ["flag.txt"]

# ---------------------------------------------------------------- roster

def test_student_list_formats():
    text = textwrap.dedent("""\
        학번\t이름

        202####129\t홍길동
        202####325   김철수
        - 202####180 Kim Min Su
        2026-16180\t이영희
        """)
    roster = parse_student_list(text)
    assert [(r.student_id, r.name) for r in roster] == [
        ("202####129", "홍길동"),
        ("202####325", "김철수"),
        ("202####180", "Kim Min Su"),
        ("2026-16180", "이영희"),
    ]


def test_student_list_markdown_table():
    text = textwrap.dedent("""\
        | No | Student ID | Name |
        |----|------------|------|
        | 1 | 202####129 | 홍길동 |
        | 2 | 202####325 | Lee Su |
        """)
    roster = parse_student_list(text)
    assert [(r.student_id, r.name) for r in roster] == [
        ("202####129", "홍길동"),
        ("202####325", "Lee Su"),
    ]


def test_load_course_case_insensitive_names(tmp_path):
    folder = tmp_path / "c1"
    folder.mkdir()
    (folder / "Answer-Key.MD").write_text(KEY, encoding="utf-8")
    (folder / "STUDENT-LIST.md").write_text("202####129\t홍길동\n", encoding="utf-8")
    exams, roster = load_course(folder)
    assert set(exams) == {"2030-01-01", "TBA"}
    assert roster[0].student_id == "202####129"


# ---------------------------------------------------------------- real data

real = pytest.mark.skipif(not REAL_COURSE.is_dir(), reason="real course folder absent")


@real
def test_real_answer_key():
    exams = load_answer_key(REAL_COURSE / "answer-key.md")
    qs = exams["2026-11-17"].questions
    assert [q.id for q in qs] == ["1", "2", "3", "4"]
    assert [q.type for q in qs] == ["word", "choice", "word", "choice"]
    assert qs[0].answers[0] == "asynchronously"
    assert qs[1].answers == ["2"]
    assert qs[2].answers[0] == "control flow"
    assert qs[3].answers == ["1"]
    assert len(qs[1].options) == 4 and len(qs[3].options) == 4
    for s, exam in exams.items():
        assert len(exam.questions) >= 2, s
        for q in exam.questions:
            assert q.answers and all(a.strip() for a in q.answers), (s, q.id)
            if q.type == "choice":
                assert q.options, (s, q.id)


@real
def test_real_student_list():
    roster = load_student_list(REAL_COURSE / "student-list.md")
    assert roster
    assert all(r.student_id and r.name for r in roster)


@real
def test_real_load_course():
    exams, roster = load_course(REAL_COURSE)
    assert "2026-11-17" in exams and roster
