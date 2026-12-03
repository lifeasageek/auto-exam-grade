"""Offline end-to-end tests of autograde.pipeline and the CLI.

Everything (course folder, scanned PDF, readings) is invented and built in
tmp_path; readings come from the `import:` reader, so no model is called.
"""

from __future__ import annotations

import io
import json
import textwrap
from pathlib import Path

import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFont
from sqlmodel import Session, select
from typer.testing import CliRunner

from autograde import db as dbm
from autograde.cli import app
from autograde.course import load_course
from autograde.pipeline import ExamExists, run as run_pipeline

COURSE_NAME = "course-z"
SESSION = "2031-03-04"
EXAM_ID = f"{COURSE_NAME}-{SESSION}"

ANSWER_KEY = textwrap.dedent("""\
    # Paper Quiz — Answer Key

    ## 2031-03-04

    ### Alpha Widgets (Conf 2031)

    **Q1.** Alpha caches _____ between
    requests. (one word)

    **Answer:** **widgets** — accept: `widgets`, `widget` (any case)

    **Q2.** Which statement is right?

    - ① Alpha never caches
    - ② Alpha caches per request

    **Answer:** **②** — accept: `2`, `②`

    ### Beta Handlers (Conf 2032)

    **Q1.** Beta's handler runs _____. (one word)

    **Answer:** **asynchronously** — accept: `asynchronously`, `async` (any case)

    ## 2031-03-11

    ### Gamma Sandboxes (Conf 2033)

    **Q1.** Gamma isolates plugins with _____.

    **Answer:** **SFI** — accept: `SFI`, `software fault isolation` (any case)

    **Q2.** Gamma pages are _____ bytes.

    **Answer:** **4096** — accept: `4096`, `4 kB` (any case or spacing)
    """)

# invented students; Bob Lee is absent (no sheet)
STUDENT_LIST = (
    "# Students\n\n"
    "2031-10001\t김민준\n"
    "2031-10002\tAlice Park\n"
    "2031-10003\t이서연\n"
    "2031-10004\tBob Lee\n"
)


def _ans(q: str, text: str, **kw) -> dict:
    return {"question": q, "text": text, "confidence": "high", **kw}


# sheet 0: ID without a hyphen; Q3 hedged ("async (asynchronously?)")
# sheet 1: no ID, name with one jamo wrong (이서인 for 이서연); Q1 answered in Korean
# sheet 2: Q1 blank; Q3 misspelled (near miss)
SHEETS = [
    {"student_id_text": "203110001", "name_text": "김민준", "header_confidence": "high",
     "answers": [_ans("1", "widgets", y_top=0.20, y_bottom=0.25),
                 _ans("2", "②", y_top=0.30, y_bottom=0.35),
                 _ans("3", "async", hedges=["asynchronously?"], y_top=0.40, y_bottom=0.45)]},
    {"student_id_text": "", "name_text": "이서인", "header_confidence": "medium",
     "answers": [_ans("1", "위젯"), _ans("2", "1"), _ans("3", "asynchronously")]},
    {"student_id_text": "2031-10002", "name_text": "Alice Park", "header_confidence": "high",
     "answers": [_ans("1", "", blank=True), _ans("2", "(2)"), _ans("3", "asynchronusly")]},
]

# per sheet: expected (student, [(status, flags, points) for Q1..Q3])
EXPECTED = {
    0: ("2031-10001", [("correct", [], 1.0), ("correct", [], 1.0), ("review", ["hedged"], 1.0)]),
    1: ("2031-10003", [("review", ["other_language"], 0.0), ("wrong", [], 0.0),
                       ("correct", [], 1.0)]),
    2: ("2031-10002", [("wrong", ["blank"], 0.0), ("correct", [], 1.0),
                       ("correct", ["typo"], 1.0)]),  # small typo: full marks
}
EXPECTED_METHOD = {0: "id_exact", 1: "name_only", 2: "id_exact"}
FLIPPED_PAGE = 1  # scanned upside down


# ---------------------------------------------------------------- builders

def write_course(root: Path) -> Path:
    course = root / COURSE_NAME
    course.mkdir()
    (course / "answer-key.md").write_text(ANSWER_KEY, encoding="utf-8")
    (course / "student-list.md").write_text(STUDENT_LIST, encoding="utf-8")
    return course


def make_page(header: str, lines: list[str]) -> Image.Image:
    """Upright synthetic sheet: header near the top, left-aligned answers below."""
    w, h = 827, 1169  # A4 at 100 dpi
    img = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=30)
    d.text((int(w * 0.08), int(h * 0.05)), header, fill=(30, 30, 30), font=font)
    y = int(h * 0.13)
    for line in lines:
        d.text((int(w * 0.08), y), line, fill=(30, 30, 30), font=font)
        y += int(h * 0.06)
    return img


ANSWER_WORDS = ["widgets", "(2)", "async", "control flow", "tag"]


def write_pdf(path: Path, flip: set[int] = frozenset({FLIPPED_PAGE})) -> Path:
    doc = pymupdf.open()
    for i in range(len(SHEETS)):
        img = make_page(f"20311000{i + 1}  student {i}", [
            f"{q}. {' '.join(ANSWER_WORDS[(i + k) % len(ANSWER_WORDS)] for k in range(q))}"
            for q in range(1, 4)])
        if i in flip:
            img = img.rotate(180)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=buf.getvalue())
    doc.save(str(path))
    doc.close()
    return path


def write_readings(path: Path, reader: str, sheets: list[dict] = SHEETS,
                   indices: list[int] | None = None) -> Path:
    idx = range(len(sheets)) if indices is None else indices
    data = {"reader": reader,
            "sheets": [{"sheet_index": i, "reading": sheets[i]} for i in idx]}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def ink_balance(path: str) -> float:
    """(top-half ink - bottom-half ink) / total ink of a PNG; > 0 means upright here."""
    with Image.open(path) as im:
        g = np.asarray(im.convert("L")) < 128
    h = g.shape[0]
    top, bottom = int(g[: h // 2].sum()), int(g[h // 2:].sum())
    return (top - bottom) / max(1, top + bottom)


@pytest.fixture
def env(tmp_path: Path) -> dict:
    return {
        "course": write_course(tmp_path),
        "pdf": write_pdf(tmp_path / "scan.pdf"),
        "readings": write_readings(tmp_path / "readings.json", "import-a"),
        "db": tmp_path / "out" / "grades.db",
        "work": tmp_path / "runs",
        "tmp": tmp_path,
    }


runner = CliRunner()


def run_cli(env: dict, *extra: str, readers: list[Path] | None = None):
    args = ["run", "--course", str(env["course"]), "--session", SESSION,
            "--pdf", str(env["pdf"]), "--db", str(env["db"]), "--work", str(env["work"])]
    for r in readers or [env["readings"]]:
        args += ["--reader", f"import:{r}"]
    return runner.invoke(app, [*args, *extra])


def db_snapshot(db_path: Path, exam_id: str = EXAM_ID) -> dict:
    engine = dbm.get_engine(db_path)
    with Session(engine) as s:
        exam = s.get(dbm.Exam, exam_id)
        subs = dbm.submissions_for(s, exam_id)
        return {
            "exam": exam.model_dump() if exam else None,
            "students": sorted((st.student_id, st.name) for st in
                               s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id))),
            "subs": [(sub.id, sub.sheet_index, sub.student_id) for sub in subs],
            "answers": [(a.submission_id, a.question, a.status, a.flags_json, a.points)
                        for sub in subs for a in sorted(dbm.answers_for(s, sub.id),
                                                       key=lambda a: a.question)],
            "changes": [(c.entity, c.field, c.note) for c in s.exec(select(dbm.ChangeLog))],
        }


# ---------------------------------------------------------------- course sanity

def test_course_fixture_parses(env):
    specs, roster = load_course(env["course"])
    assert list(specs) == ["2031-03-04", "2031-03-11"]
    spec = specs[SESSION]
    assert spec.id == EXAM_ID
    assert [(q.id, q.type) for q in spec.questions] == [("1", "word"), ("2", "choice"), ("3", "word")]
    assert spec.questions[1].answers == ["2"]
    assert [r.name for r in roster] == ["김민준", "Alice Park", "이서연", "Bob Lee"]


# ---------------------------------------------------------------- CLI: sessions

def test_sessions_command(env):
    res = runner.invoke(app, ["sessions", "--course", str(env["course"])])
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()
    assert lines == [
        "4 students",
        "2031-03-04: 3 questions  (Alpha Widgets (Conf 2031); Beta Handlers (Conf 2032))",
        "2031-03-11: 2 questions  (Gamma Sandboxes (Conf 2033))",
    ]


# ---------------------------------------------------------------- CLI: run

def test_run_cli_output_and_db(env):
    res = run_cli(env)
    assert res.exit_code == 0, res.output
    assert res.output.splitlines() == [
        f"{EXAM_ID}: 3 sheets, 3 matched, 0 unmatched, 2 answers to review",
        f"review: autograde serve --db {env['db']}",
    ]

    engine = dbm.get_engine(env["db"])
    with Session(engine) as s:
        exam = s.get(dbm.Exam, EXAM_ID)
        assert exam is not None
        assert exam.title == f"Paper quiz {SESSION}" and exam.kind == "quiz"
        assert exam.pdf_path == str(env["pdf"])
        assert exam.spec.session == SESSION and len(exam.spec.questions) == 3

        students = s.exec(select(dbm.Student).where(dbm.Student.exam_id == EXAM_ID)).all()
        assert sorted((st.student_id, st.name) for st in students) == [
            ("2031-10001", "김민준"), ("2031-10002", "Alice Park"),
            ("2031-10003", "이서연"), ("2031-10004", "Bob Lee")]

        subs = dbm.submissions_for(s, EXAM_ID)
        assert [sub.sheet_index for sub in subs] == [0, 1, 2]
        for sub in subs:
            want_student, want_answers = EXPECTED[sub.sheet_index]
            assert sub.student_id == want_student, sub.sheet_index
            m = sub.match
            assert m.student_id == want_student
            assert m.method == EXPECTED_METHOD[sub.sheet_index]
            assert m.flags == []
            readings = sub.readings
            assert [r.reader for r in readings] == ["import-a"]
            assert readings[0].name_text == SHEETS[sub.sheet_index]["name_text"]

            answers = sorted(dbm.answers_for(s, sub.id), key=lambda a: a.question)
            assert [a.question for a in answers] == ["1", "2", "3"]
            for a, (status, flags, points), src in zip(answers, want_answers,
                                                       SHEETS[sub.sheet_index]["answers"]):
                assert (a.status, a.flags, a.points) == (status, flags, points), \
                    (sub.sheet_index, a.question)
                assert a.max_points == 1.0
                assert a.final_text == ("" if src.get("blank") else src["text"])
                assert a.auto.status == status
                per_reader = json.loads(a.readings_json)
                assert [r["reader"] for r in per_reader] == ["import-a"]
                assert per_reader[0]["text"] == src["text"]
                assert (a.y_top, a.y_bottom) == (src.get("y_top"), src.get("y_bottom"))

            # page PNGs exist, are upright, and the flipped scan was turned back
            pages = json.loads(sub.pages_json)
            assert len(pages) == 1
            p = pages[0]
            assert p["pdf_page"] == sub.sheet_index
            assert Path(p["path"]).is_file()
            assert Path(p["path"]).parent == env["work"] / EXAM_ID / "pages"
            assert p["rotation"] == (180 if sub.sheet_index == FLIPPED_PAGE else 0)
            assert p["rotation_confidence"] == "high"
            assert p["height"] > p["width"]
            assert ink_balance(p["path"]) > 0.3, p

        # hedged answer keeps its alternative in the stored reading
        a3 = next(a for a in dbm.answers_for(s, subs[0].id) if a.question == "3")
        assert json.loads(a3.readings_json)[0]["hedges"] == ["asynchronously?"]
        assert a3.auto.auto_correct is True

        assert s.exec(select(dbm.ChangeLog)).all() == []


def test_rerun_without_replace_fails_and_keeps_db(env):
    assert run_cli(env).exit_code == 0
    before = db_snapshot(env["db"])

    res = run_cli(env)
    assert res.exit_code == 1
    assert f"error: exam {EXAM_ID!r} already in" in res.stderr
    assert "sheets" not in res.stdout
    assert db_snapshot(env["db"]) == before


def test_rerun_with_replace(env):
    assert run_cli(env).exit_code == 0
    before = db_snapshot(env["db"])
    # a different set of readings: sheet 2's Q3 now spelled right
    sheets = json.loads(json.dumps(SHEETS))
    sheets[2]["answers"][2]["text"] = "asynchronously"
    fixed = write_readings(env["tmp"] / "fixed.json", "import-a", sheets)

    res = run_cli(env, "--replace", readers=[fixed])
    assert res.exit_code == 0, res.output
    assert "3 sheets, 3 matched, 0 unmatched, 2 answers to review" in res.stdout

    after = db_snapshot(env["db"])
    assert after["students"] == before["students"]
    assert [(i, sid) for _, i, sid in after["subs"]] == [(i, sid) for _, i, sid in before["subs"]]
    assert len(after["answers"]) == 9
    # old rows are gone, not duplicated
    with Session(dbm.get_engine(env["db"])) as s:
        assert len(s.exec(select(dbm.Exam)).all()) == 1
        assert len(s.exec(select(dbm.Student)).all()) == 4
        assert len(s.exec(select(dbm.Submission)).all()) == 3
        assert len(s.exec(select(dbm.Answer)).all()) == 9
    last = after["answers"][-1]
    assert last[1:] == ("3", "correct", "[]", 1.0)
    assert after["changes"] == [("exam", "replaced", "exam re-run with replace")]


def test_two_readers_disagree(env):
    sheets = json.loads(json.dumps(SHEETS))
    sheets[0]["answers"][1]["text"] = "3"  # reader B reads sheet 0, Q2 differently
    other = write_readings(env["tmp"] / "readings-b.json", "import-b", sheets)

    res = run_cli(env, readers=[env["readings"], other])
    assert res.exit_code == 0, res.output
    assert "3 sheets, 3 matched, 0 unmatched, 3 answers to review" in res.stdout

    engine = dbm.get_engine(env["db"])
    with Session(engine) as s:
        subs = dbm.submissions_for(s, EXAM_ID)
        assert [r.reader for r in subs[0].readings] == ["import-a", "import-b"]
        by_q = {a.question: a for a in dbm.answers_for(s, subs[0].id)}
        q2 = by_q["2"]
        assert q2.status == "review"
        assert q2.flags == ["reader_disagree"]
        assert q2.final_text == "②"  # first reader is primary
        assert q2.points == 1.0
        assert [(r["reader"], r["text"]) for r in json.loads(q2.readings_json)] == [
            ("import-a", "②"), ("import-b", "3")]
        # everything else agrees and is unchanged
        assert (by_q["1"].status, by_q["1"].flags) == ("correct", [])
        for sub in subs[1:]:
            for a in dbm.answers_for(s, sub.id):
                assert "reader_disagree" not in a.flags


def test_kind_override(env):
    res = run_cli(env, "--kind", "exam")
    assert res.exit_code == 0, res.output
    with Session(dbm.get_engine(env["db"])) as s:
        exam = s.get(dbm.Exam, EXAM_ID)
        assert exam.kind == "exam" and exam.spec.kind == "exam"


def test_unknown_session_is_usage_error(env):
    res = runner.invoke(app, ["run", "--course", str(env["course"]), "--session", "2099-01-01",
                              "--pdf", str(env["pdf"]), "--reader", f"import:{env['readings']}",
                              "--db", str(env["db"]), "--work", str(env["work"])])
    assert res.exit_code == 2
    assert "2031-03-04" in res.output and "2031-03-11" in res.output
    assert not env["db"].exists()


# ---------------------------------------------------------------- CLI: --exam / --roster

EXAM_YAML = textwrap.dedent("""\
    id: quiz-yaml-1
    title: "Quiz from YAML"
    kind: exam
    pages_per_student: 1
    questions:
      - {id: 1, type: word, points: 2, answers: ["widgets", "widget"]}
      - {id: 2, type: choice, points: 1, answers: [2]}
      - {id: 3, type: word, points: 1, answers: ["asynchronously", "async"]}
    """)

ROSTER_CSV = (
    "﻿student_id,name\n"
    "2031-10001,김민준\n"
    "2031-10002,Alice Park\n"
    "2031-10003,이서연\n"
    ",ignored row without id\n"
)


def test_exam_and_roster_files(env):
    exam = env["tmp"] / "exam.yaml"
    exam.write_text(EXAM_YAML, encoding="utf-8")
    roster = env["tmp"] / "roster.csv"
    roster.write_text(ROSTER_CSV, encoding="utf-8")

    res = runner.invoke(app, ["run", "--exam", str(exam), "--roster", str(roster),
                              "--pdf", str(env["pdf"]), "--reader", f"import:{env['readings']}",
                              "--db", str(env["db"]), "--work", str(env["work"])])
    assert res.exit_code == 0, res.output
    assert res.stdout.splitlines()[0] == \
        "quiz-yaml-1: 3 sheets, 3 matched, 0 unmatched, 2 answers to review"

    with Session(dbm.get_engine(env["db"])) as s:
        exam_row = s.get(dbm.Exam, "quiz-yaml-1")
        assert (exam_row.title, exam_row.kind) == ("Quiz from YAML", "exam")
        assert [q.answers for q in exam_row.spec.questions] == [
            ["widgets", "widget"], ["2"], ["asynchronously", "async"]]
        students = s.exec(select(dbm.Student).where(dbm.Student.exam_id == "quiz-yaml-1")).all()
        assert sorted(st.student_id for st in students) == ["2031-10001", "2031-10002", "2031-10003"]
        subs = dbm.submissions_for(s, "quiz-yaml-1")
        assert [sub.student_id for sub in subs] == ["2031-10001", "2031-10003", "2031-10002"]
        q1 = next(a for a in dbm.answers_for(s, subs[0].id) if a.question == "1")
        assert (q1.points, q1.max_points, q1.status) == (2.0, 2.0, "correct")
        assert (env["work"] / "quiz-yaml-1" / "pages" / "page-002.png").is_file()


def test_course_with_exam_overrides_and_roster(env):
    overrides = env["tmp"] / "over.yaml"
    overrides.write_text("kind: exam\ntitle: Midterm\n", encoding="utf-8")
    roster = env["tmp"] / "roster.csv"
    roster.write_text(ROSTER_CSV, encoding="utf-8")
    res = run_cli(env, "--exam", str(overrides), "--roster", str(roster))
    assert res.exit_code == 0, res.output
    with Session(dbm.get_engine(env["db"])) as s:
        exam = s.get(dbm.Exam, EXAM_ID)
        assert (exam.kind, exam.title) == ("exam", "Midterm")
        n = len(s.exec(select(dbm.Student).where(dbm.Student.exam_id == EXAM_ID)).all())
        assert n == 3


def test_missing_inputs_is_usage_error(env):
    res = runner.invoke(app, ["run", "--pdf", str(env["pdf"]),
                              "--reader", f"import:{env['readings']}", "--db", str(env["db"])])
    assert res.exit_code == 2
    assert "--course" in res.output


# ---------------------------------------------------------------- pipeline API

def test_pipeline_run_direct(env):
    specs, roster = load_course(env["course"])
    env["db"].parent.mkdir(parents=True)
    stats = run_pipeline(db_path=env["db"], spec=specs[SESSION], roster=roster, pdf=env["pdf"],
                         readers=[f"import:{env['readings']}"], work_dir=env["work"])
    assert stats == {"sheets": 3, "matched": 3, "review": 2, "unmatched": 0}
    with pytest.raises(ExamExists):
        run_pipeline(db_path=env["db"], spec=specs[SESSION], roster=roster, pdf=env["pdf"],
                     readers=[f"import:{env['readings']}"], work_dir=env["work"])


def test_failed_replace_keeps_old_exam(env):
    assert run_cli(env).exit_code == 0
    before = db_snapshot(env["db"])
    # readings for sheets 0 and 1 only: ImportReader raises LookupError on sheet 2
    partial = write_readings(env["tmp"] / "partial.json", "import-a", indices=[0, 1])

    res = run_cli(env, "--replace", readers=[partial])
    assert res.exit_code != 0
    assert isinstance(res.exception, LookupError)
    after = db_snapshot(env["db"])
    assert after["exam"] == before["exam"]
    assert after["subs"] == before["subs"]
    assert after["answers"] == before["answers"]
