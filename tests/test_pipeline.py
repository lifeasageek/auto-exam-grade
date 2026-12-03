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
from autograde import grading
from autograde.pipeline import ExamExists, rerun, run as run_pipeline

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


def write_pdf(path: Path, flip: set[int] = frozenset({FLIPPED_PAGE}), n: int = len(SHEETS)) -> Path:
    doc = pymupdf.open()
    for i in range(n):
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
            # each run renders into its own folder: work/<exam>/<timestamp>-<random>/pages
            run_dir = Path(p["path"]).parent.parent
            assert Path(p["path"]).parent.name == "pages"
            assert run_dir.parent == env["work"] / EXAM_ID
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
        assert len(list((env["work"] / "quiz-yaml-1").glob("*/pages/page-002.png"))) == 1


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


# ------------------------------------------------------------------ rerun (keeps corrections)

# sheet -> student in the fixture run (EXPECTED)
KIM, ALICE, SEO, BOB = "2031-10001", "2031-10002", "2031-10003", "2031-10004"


def first_run(env: dict) -> None:
    res = run_cli(env)
    assert res.exit_code == 0, res.output


def do_rerun(env: dict, readings: Path | None = None, **kw) -> dict:
    return rerun(db_path=env["db"], exam_id=EXAM_ID, work_dir=env["work"],
                 readers=[f"import:{readings or env['readings']}"], **kw)


def answer_of(s: Session, student: str, q: str) -> dbm.Answer:
    sub = next(sub for sub in dbm.submissions_for(s, EXAM_ID) if sub.student_id == student)
    return next(a for a in dbm.answers_for(s, sub.id) if a.question == q)


def sub_of(s: Session, student: str) -> dbm.Submission:
    return next(sub for sub in dbm.submissions_for(s, EXAM_ID) if sub.student_id == student)


def make_corrections(env: dict) -> dict:
    """The kinds of manual corrections the dashboard makes (same DB writes as web/app.py)."""
    with Session(dbm.get_engine(env["db"])) as s:
        spec = s.get(dbm.Exam, EXAM_ID).spec
        # Kim Q3 (hedged, review): accepted as shown
        a = answer_of(s, KIM, "3")
        dbm.record_change(s, exam_id=EXAM_ID, entity="answer", entity_id=a.id, field="accepted",
                          old=False, new=True, note="accepted")
        # Seo Q1 (answered in Korean): full points given by hand
        a = answer_of(s, SEO, "1")
        a.points, a.status, a.points_overridden = 1.0, "correct", True
        dbm.record_change(s, exam_id=EXAM_ID, entity="answer", entity_id=a.id, field="points",
                          old=0.0, new=1.0, note="points set manually")
        s.add(a)
        # Alice Q1 (read as blank): text corrected, then regraded from the corrected text,
        # which also replaces auto_json (as the dashboard's _regrade does)
        a = answer_of(s, ALICE, "1")
        a.final_text, a.text_overridden = "widget", True
        dbm.apply_grade(a, grading.grade_text(spec.questions[0], "widget", spec.near_miss_distance))
        dbm.record_change(s, exam_id=EXAM_ID, entity="answer", entity_id=a.id, field="final_text",
                          old="", new="widget", note="text corrected")
        s.add(a)
        # Kim's sheet marked done
        sub = sub_of(s, KIM)
        sub.reviewed = True
        s.add(sub)
        s.commit()
    return {}


def full_state(db_path: Path) -> dict:
    snap = db_snapshot(db_path)
    with Session(dbm.get_engine(db_path)) as s:
        subs = dbm.submissions_for(s, EXAM_ID)
        snap["detail"] = [(a.id, a.final_text, a.text_overridden, a.points_overridden, a.auto_json)
                          for sub in subs for a in dbm.answers_for(s, sub.id)]
        snap["sub_detail"] = [(sub.id, sub.reviewed, sub.match_json, sub.pages_json) for sub in subs]
        snap["changelog"] = [c.model_dump() for c in s.exec(select(dbm.ChangeLog))]
    return snap


def test_rerun_carries_corrections_when_reading_unchanged(env):
    first_run(env)
    make_corrections(env)

    stats = do_rerun(env)
    assert stats == {"sheets": 3, "matched": 3, "unmatched": 0, "review": 0,
                     "carried": 3, "reopened": 0, "dropped": 0}

    with Session(dbm.get_engine(env["db"])) as s:
        accepted = dbm.accepted_answers(s, EXAM_ID)
        kim3 = answer_of(s, KIM, "3")
        assert accepted.get(kim3.id) is True
        assert (kim3.status, kim3.flags, kim3.points) == ("review", ["hedged"], 1.0)

        seo1 = answer_of(s, SEO, "1")
        assert (seo1.points, seo1.status, seo1.points_overridden) == (1.0, "correct", True)
        assert seo1.flags == ["other_language"]
        assert not accepted.get(seo1.id)

        alice1 = answer_of(s, ALICE, "1")
        assert (alice1.final_text, alice1.text_overridden) == ("widget", True)
        # graded from the corrected text
        assert (alice1.points, alice1.status, alice1.points_overridden) == (1.0, "correct", False)
        assert alice1.auto.final_text == "widget"

        assert sub_of(s, KIM).reviewed is True
        assert sub_of(s, SEO).reviewed is False and sub_of(s, ALICE).reviewed is False

        # uncorrected answers are just the fresh auto-grade
        kim1 = answer_of(s, KIM, "1")
        assert (kim1.status, kim1.text_overridden, kim1.points_overridden) == ("correct", False, False)
        assert not accepted.get(kim1.id)
        assert len(s.exec(select(dbm.Answer)).all()) == 9

        exam_log = s.exec(select(dbm.ChangeLog).where(dbm.ChangeLog.entity == "exam")).all()
        assert [(c.field, c.new) for c in exam_log] == [("reread", str(env["pdf"]))]
        assert "3 carried, 0 reopened, 0 dropped" in exam_log[0].note


def test_rerun_reopens_corrections_when_reading_changed(env):
    first_run(env)
    make_corrections(env)
    sheets = json.loads(json.dumps(SHEETS))
    sheets[0]["answers"][2] = _ans("3", "asynchronously")  # Kim Q3 (accepted) now reads differently
    sheets[1]["answers"][0] = _ans("1", "widgets")  # Seo Q1 (points override) too
    sheets[2]["answers"][0] = _ans("1", "  ", blank=True)  # Alice Q1: still blank (whitespace only)
    changed = write_readings(env["tmp"] / "changed.json", "import-a", sheets)

    stats = do_rerun(env, changed)
    assert stats == {"sheets": 3, "matched": 3, "unmatched": 0, "review": 2,
                     "carried": 1, "reopened": 2, "dropped": 0}

    with Session(dbm.get_engine(env["db"])) as s:
        accepted = dbm.accepted_answers(s, EXAM_ID)
        for student, q in [(KIM, "3"), (SEO, "1")]:
            a = answer_of(s, student, q)
            assert a.status == "review"
            assert "reread_changed" in a.flags
            assert not a.points_overridden and not a.text_overridden
            assert not accepted.get(a.id)  # also: no stale marker on a reused id
            logs = s.exec(select(dbm.ChangeLog).where(
                dbm.ChangeLog.entity == "answer", dbm.ChangeLog.entity_id == str(a.id),
                dbm.ChangeLog.field == "reread")).all()
            assert len(logs) == 1
            assert logs[0].note == "re-read changed the reading; previous correction not carried over"
        seo1 = answer_of(s, SEO, "1")
        assert seo1.points == 1.0  # the fresh auto-grade of "widgets"
        log = s.exec(select(dbm.ChangeLog).where(dbm.ChangeLog.field == "reread",
                                                 dbm.ChangeLog.entity_id == str(seo1.id))).one()
        assert "위젯" in log.old and "points set to 1/1" in log.old and log.new == "widgets"
        kim3_log = s.exec(select(dbm.ChangeLog).where(
            dbm.ChangeLog.field == "reread",
            dbm.ChangeLog.entity_id == str(answer_of(s, KIM, "3").id))).one()
        assert "accepted" in kim3_log.old

        alice1 = answer_of(s, ALICE, "1")
        assert (alice1.final_text, alice1.text_overridden, alice1.status) == ("widget", True, "correct")
        # Kim's sheet had a reopened answer: no longer marked done
        assert sub_of(s, KIM).reviewed is False


def test_rerun_drops_corrections_of_missing_sheet(env):
    first_run(env)
    make_corrections(env)
    two = write_pdf(env["tmp"] / "rescan.pdf", n=2)  # Alice's sheet (sheet 2) is gone
    readings = write_readings(env["tmp"] / "two.json", "import-a", indices=[0, 1])

    stats = do_rerun(env, readings, pdf=two)
    assert stats == {"sheets": 2, "matched": 2, "unmatched": 0, "review": 0,
                     "carried": 2, "reopened": 0, "dropped": 1}
    with Session(dbm.get_engine(env["db"])) as s:
        assert s.get(dbm.Exam, EXAM_ID).pdf_path == str(two)
        assert [sub.student_id for sub in dbm.submissions_for(s, EXAM_ID)] == [KIM, SEO]
        note = s.exec(select(dbm.ChangeLog).where(dbm.ChangeLog.entity == "exam")).one().note
        assert f"{ALICE} Q1" in note


def set_manual(env: dict, sheet_index: int, student: str) -> None:
    """Like the dashboard's assign action."""
    with Session(dbm.get_engine(env["db"])) as s:
        sub = next(x for x in dbm.submissions_for(s, EXAM_ID) if x.sheet_index == sheet_index)
        dbm.record_change(s, exam_id=EXAM_ID, entity="submission", entity_id=sub.id,
                          field="student_id", old=sub.student_id, new=student, note="manual assignment")
        sub.student_id = student
        m = json.loads(sub.match_json)
        m.update(student_id=student, method="manual", score=1.0)
        sub.match_json = json.dumps(m)
        s.add(sub)
        s.commit()


def matches(env: dict) -> list[tuple[int, str | None, str]]:
    with Session(dbm.get_engine(env["db"])) as s:
        return [(sub.sheet_index, sub.student_id, sub.match.method)
                for sub in dbm.submissions_for(s, EXAM_ID)]


def test_rerun_keeps_manual_assignment_with_identical_header(env):
    first_run(env)
    set_manual(env, 1, BOB)  # sheet 1 was auto-matched to Seo by name; a human says Bob

    stats = do_rerun(env)
    assert stats["matched"] == 3
    assert matches(env) == [(0, KIM, "id_exact"), (1, BOB, "manual"), (2, ALICE, "id_exact")]

    # the header reads differently now (whitespace aside): back to automatic matching
    sheets = json.loads(json.dumps(SHEETS))
    sheets[1]["name_text"] = "이서연"
    changed = write_readings(env["tmp"] / "changed.json", "import-a", sheets)
    do_rerun(env, changed)
    assert matches(env) == [(0, KIM, "id_exact"), (1, SEO, "name_only"), (2, ALICE, "id_exact")]


def test_rerun_manual_assignment_never_gives_one_student_two_sheets(env):
    first_run(env)
    set_manual(env, 1, KIM)  # Kim also has sheet 0 by exact ID
    sheets = json.loads(json.dumps(SHEETS))
    sheets[1]["name_text"] = "  이서인 "  # whitespace differences do not matter
    readings = write_readings(env["tmp"] / "ws.json", "import-a", sheets)
    do_rerun(env, readings)
    got = matches(env)
    assert (1, KIM, "manual") in got
    students = [sid for _, sid, _ in got if sid]
    assert len(students) == len(set(students))


def test_replace_does_not_leak_accepted_marker_to_new_answer(env):
    first_run(env)
    with Session(dbm.get_engine(env["db"])) as s:
        old_ids = sorted(a.id for a in s.exec(select(dbm.Answer)))
        dbm.record_change(s, exam_id=EXAM_ID, entity="answer", entity_id=old_ids[-1],
                          field="accepted", old=False, new=True, note="accepted")
        s.commit()

    res = run_cli(env, "--replace")
    assert res.exit_code == 0, res.output
    with Session(dbm.get_engine(env["db"])) as s:
        new_ids = sorted(a.id for a in s.exec(select(dbm.Answer)))
        assert set(new_ids) & set(old_ids)  # SQLite reused the ids: the case that used to leak
        accepted = dbm.accepted_answers(s, EXAM_ID)
        assert not any(accepted.get(i) for i in new_ids)


def test_rerun_leaves_old_images_untouched(env):
    first_run(env)
    with Session(dbm.get_engine(env["db"])) as s:
        old_paths = [p["path"] for sub in dbm.submissions_for(s, EXAM_ID)
                     for p in json.loads(sub.pages_json)]
    old_bytes = {p: Path(p).read_bytes() for p in old_paths}

    do_rerun(env, pdf=write_pdf(env["tmp"] / "rescan.pdf", flip=set()))
    for p, b in old_bytes.items():
        assert Path(p).read_bytes() == b
    with Session(dbm.get_engine(env["db"])) as s:
        new_paths = [p["path"] for sub in dbm.submissions_for(s, EXAM_ID)
                     for p in json.loads(sub.pages_json)]
    assert len(new_paths) == 3 and all(Path(p).is_file() for p in new_paths)
    assert not set(new_paths) & set(old_paths)
    assert len({Path(p).parent.parent for p in new_paths + old_paths}) == 2


def test_rerun_failure_leaves_db_unchanged(env):
    first_run(env)
    make_corrections(env)
    before = full_state(env["db"])
    partial = write_readings(env["tmp"] / "partial.json", "import-a", indices=[0, 1])
    other_pdf = write_pdf(env["tmp"] / "rescan.pdf")
    with pytest.raises(LookupError, match="no reading for sheet_index 2"):
        do_rerun(env, partial, pdf=other_pdf)
    assert full_state(env["db"]) == before


def test_rerun_errors_for_unknown_exam_or_missing_pdf(env):
    first_run(env)
    with pytest.raises(LookupError, match="not in"):
        rerun(db_path=env["db"], exam_id="no-such-exam", readers=[f"import:{env['readings']}"],
              work_dir=env["work"])
    with pytest.raises(FileNotFoundError) as e:
        do_rerun(env, pdf=env["tmp"] / "missing.pdf")
    assert e.value.filename == str(env["tmp"] / "missing.pdf")
    env["pdf"].unlink()  # the recorded PDF is gone too
    with pytest.raises(FileNotFoundError):
        do_rerun(env)


def test_rerun_reports_progress(env):
    first_run(env)
    calls: list[tuple[str, int, int]] = []
    other = write_readings(env["tmp"] / "readings-b.json", "import-b")
    rerun(db_path=env["db"], exam_id=EXAM_ID, work_dir=env["work"],
          readers=[f"import:{env['readings']}", f"import:{other}"],
          progress=lambda phase, done, total: calls.append((phase, done, total)))
    phases = [c[0] for c in calls]
    assert phases == sorted(phases, key=["ingest", "read", "save"].index)  # in phase order
    by = {ph: [(d, t) for p, d, t in calls if p == ph] for ph in ("ingest", "read", "save")}
    assert by["ingest"][0] == (0, 3) and by["ingest"][-1] == (3, 3)
    assert by["read"] == [(i, 6) for i in range(7)]  # 3 sheets x 2 readers, one call per sheet
    assert by["save"][0] == (0, 3) and by["save"][-1] == (3, 3)


def test_rerun_progress_errors_are_ignored(env):
    first_run(env)

    def boom(*_):
        raise RuntimeError("display broke")
    assert do_rerun(env, progress=boom)["sheets"] == 3


def test_rerun_failure_while_saving_rolls_back(env, monkeypatch):
    first_run(env)
    make_corrections(env)
    before = full_state(env["db"])
    import autograde.pipeline as pl

    def broken(*_a, **_k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(pl, "_carry", broken)
    with pytest.raises(RuntimeError, match="disk full"):
        do_rerun(env, pdf=write_pdf(env["tmp"] / "rescan.pdf"))
    assert full_state(env["db"]) == before
    monkeypatch.undo()
    assert do_rerun(env)["carried"] == 3  # and the DB is not left locked
