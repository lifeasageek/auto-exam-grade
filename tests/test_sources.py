"""Tests for autograde.sources (course folders, PDF -> session mapping, sync) and
autograde.regrade. Everything is invented and built in tmp_path; readers are faked
(the `import:` reader or a small in-test reader), so no model is called."""

from __future__ import annotations

import json
import shutil
import textwrap
from pathlib import Path

import pymupdf
import pytest
from sqlmodel import Session, select
from typer.testing import CliRunner

from autograde import db as dbm
from autograde import grading
from autograde import pipeline
from autograde.cli import app
from autograde.course import load_course
from autograde.models import SheetReading
from autograde.regrade import regrade_exam, regrade_question
from autograde.sources import (
    as_dict, assign_pdf, course_of, course_state, detect_sessions, exam_id_for, list_courses,
    save_upload, session_from_filename, sync,
)

COURSE = "course-q"
A, B = "2031-03-04", "2031-03-11"
EXAM_A, EXAM_B = f"{COURSE}-{A}", f"{COURSE}-{B}"

KEY = textwrap.dedent("""\
    # Paper Quiz — Answer Key

    ## 2031-03-04

    ### Alpha Widgets (Conf 2031)

    **Q1.** Alpha caches _____ between requests. (one word)

    **Answer:** **widgets** — accept: `widgets`, `widget` (any case)

    **Q2.** Alpha keeps them in a _____.

    **Answer:** **cache** — accept: `cache` (any case)

    ### Beta Handlers (Conf 2032)

    **Q1.** Which statement is right?

    - ① Beta never runs
    - ② Beta runs per request

    **Answer:** **②** — accept: `2`, `②`

    ## 2031-03-11

    ### Gamma Sandboxes (Conf 2033)

    **Q1.** Gamma isolates plugins with _____.

    **Answer:** **SFI** — accept: `SFI`, `software fault isolation` (any case)

    **Q2.** Gamma pages are _____ bytes.

    **Answer:** **4096** — accept: `4096` (any case)

    ## TBA

    ### Delta Tags (Conf 2034)

    **Q1.** Delta marks pointers with _____.

    **Answer:** **tags** — accept: `tags` (any case)
    """)

ROSTER = ("# Students\n\n"
          "2031-10001\t김민준\n"
          "2031-10002\tAlice Park\n"
          "2031-10003\t이서연\n"
          "2031-10004\tBob Lee\n")

KIM, ALICE, SEO, BOB = "2031-10001", "2031-10002", "2031-10003", "2031-10004"


def _ans(q: str, text: str, **kw) -> dict:
    return {"question": q, "text": text, "confidence": "high", **kw}


# session A: sheet 2 has no ID and a name one jamo off (이서인 -> 이서연 by name)
SHEETS_A = [
    {"student_id_text": "203110001", "name_text": "김민준", "header_confidence": "high",
     "answers": [_ans("1", "widgets"), _ans("2", "cache"), _ans("3", "2")]},
    {"student_id_text": "2031-10002", "name_text": "Alice Park", "header_confidence": "high",
     "answers": [_ans("1", "widget"), _ans("2", "cache"), _ans("3", "②")]},
    {"student_id_text": "", "name_text": "이서인", "header_confidence": "medium",
     "answers": [_ans("1", "gadget"), _ans("2", "cash"), _ans("3", "1")]},
]
# session B (Q3 is only used once the key gains a third question)
SHEETS_B = [
    {"student_id_text": "2031-10004", "name_text": "Bob Lee", "header_confidence": "high",
     "answers": [_ans("1", "SFI"), _ans("2", "4096"), _ans("3", "tags")]},
    {"student_id_text": "2031-10002", "name_text": "Alice Park", "header_confidence": "high",
     "answers": [_ans("1", "sfi"), _ans("2", "4097"), _ans("3", "")]},
]


# ---------------------------------------------------------------- builders

def write_pdf(path: Path, n: int, tag: str) -> Path:
    """n pages of invented text; `tag` makes the file content (sha256) distinct."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for i in range(n):
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 80), f"{tag} sheet {i + 1}", fontsize=22)
        for k in range(3):
            page.insert_text((60, 160 + 60 * k), f"{k + 1}. answer line {tag} {i}", fontsize=18)
    doc.save(str(path))
    doc.close()
    return path


def write_readings(path: Path, sheets: list[dict], reader: str = "import-a") -> str:
    data = {"reader": reader, "sheets": [{"sheet_index": i, "reading": r} for i, r in enumerate(sheets)]}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return f"import:{path}"


@pytest.fixture
def env(tmp_path: Path) -> dict:
    root = tmp_path / "input-data"
    course = root / COURSE
    (course / "pdf").mkdir(parents=True)
    (course / "answer-key.md").write_text(KEY, encoding="utf-8")
    (course / "student-list.md").write_text(ROSTER, encoding="utf-8")
    (tmp_path / "out").mkdir()
    return {"root": root, "course": course, "pdf": course / "pdf", "db": tmp_path / "out" / "grades.db",
            "work": tmp_path / "runs", "tmp": tmp_path,
            "ra": write_readings(tmp_path / "ra.json", SHEETS_A),
            "rb": write_readings(tmp_path / "rb.json", SHEETS_B)}


def do_sync(env: dict, reader: str | None = None, **kw) -> dict:
    kw.setdefault("detect", False)
    return sync(env["db"], env["root"], COURSE, readers=[reader or env["ra"]], work_dir=env["work"], **kw)


def state(env: dict, session: str | None = None):
    st = course_state(env["db"], env["root"], COURSE)
    if session is None:
        return st
    return next(x for x in st.sessions if x.session == session)


def db(env: dict) -> Session:
    return Session(dbm.get_engine(env["db"]))


def answer(s: Session, exam_id: str, sheet: int, q: str) -> dbm.Answer:
    sub = next(x for x in dbm.submissions_for(s, exam_id) if x.sheet_index == sheet)
    return next(a for a in dbm.answers_for(s, sub.id) if a.question == q)


def sync_logs(s: Session, exam_id: str) -> list[str]:
    return [c.new for c in s.exec(select(dbm.ChangeLog).where(
        dbm.ChangeLog.exam_id == exam_id, dbm.ChangeLog.field == "sync").order_by(dbm.ChangeLog.id))]


def set_points(env: dict, exam_id: str, sheet: int, q: str, points: float) -> None:
    with db(env) as s:
        a = answer(s, exam_id, sheet, q)
        a.points, a.status, a.points_overridden = points, "correct", True
        dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=a.id, field="points",
                          old=0.0, new=points, note="points set manually")
        s.add(a)
        s.commit()


def dashboard_key_edit(env: dict, exam_id: str, qid: str, answers: list[str]) -> None:
    """What the dashboard's key editor does: change the spec, then regrade that question."""
    with db(env) as s:
        exam = s.get(dbm.Exam, exam_id)
        spec = exam.spec
        q = next(q for q in spec.questions if q.id == qid)
        q.answers = answers
        exam.spec_json = spec.model_dump_json()
        s.add(exam)
        regrade_question(s, exam, spec, qid, note=f"regrade after key change for Q{qid}")
        s.commit()


def edit_key(env: dict, old: str, new: str) -> None:
    p = env["course"] / "answer-key.md"
    text = p.read_text(encoding="utf-8")
    assert old in text
    p.write_text(text.replace(old, new), encoding="utf-8")


# ---------------------------------------------------------------- listing and mapping

def test_list_courses(tmp_path: Path):
    root = tmp_path / "input-data"
    for name in ("zz-course", "aa-course", ".hidden"):
        (root / name).mkdir(parents=True)
        (root / name / "answer-key.md").write_text(KEY, encoding="utf-8")
    (root / "no-key").mkdir()
    (root / "stray.md").write_text("x")
    assert list_courses(root) == ["aa-course", "zz-course"]
    assert list_courses(tmp_path / "missing") == []
    assert exam_id_for("aa-course", "2031-03-04") == "aa-course-2031-03-04"


def test_filename_dates():
    sessions = [A, B, "2031-04-11", "TBA"]
    cases = {
        "2031-03-04.pdf": A, "2031_03_11.PDF": B, "scan_20310304.pdf": A, "310311.pdf": B,
        "quiz 03-04.pdf": A, "0304.pdf": A, "2031-03-04-2.pdf": A, "TBA.pdf": "TBA", "tba-2.PDF": "TBA",
        "SCAN0000.PDF": None, "SCAN0304.PDF": None,  # scanner counter, not a date
        "2031-05-05.pdf": None,  # a date, but no such session
        "03-04 and 03-11.pdf": None,  # two sessions
        "upload-20310101T000000Z.pdf": None,
    }
    for name, want in cases.items():
        assert session_from_filename(name, sessions) == want, name
    # month-day alone is ambiguous when two sessions share it
    assert session_from_filename("0304.pdf", ["2031-03-04", "2032-03-04"]) is None
    assert session_from_filename("2032-03-04.pdf", ["2031-03-04", "2032-03-04"]) == "2032-03-04"


def test_course_state_maps_by_filename(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    write_pdf(env["pdf"] / "SCAN0000.PDF", 2, "x")
    (env["pdf"] / "notes.txt").write_text("not a pdf")
    st = state(env)
    assert st.errors == []
    assert [x.session for x in st.sessions] == [A, B, "TBA"]  # answer-key order, PDFs or not
    a = st.sessions[0]
    assert [(p.name, p.how, p.pages) for p in a.pdfs] == [("2031-03-04.pdf", "filename", 3)]
    assert a.graded is False and a.sheets is None and a.n_questions == 3
    assert [p.name for p in st.unassigned] == ["SCAN0000.PDF"]
    assert st.unassigned[0].how == "none" and st.roster_size == 4
    assert json.dumps(as_dict(st))  # JSON-ready
    # the sha256 is cached by (path, size, mtime_ns)
    with db(env) as s:
        rows = s.exec(select(dbm.PdfHash)).all()
        assert len(rows) == 2


def test_single_session_course_takes_every_pdf(env):
    (env["course"] / "answer-key.md").write_text(
        "## final\n\n**Q1.1.** x\n\n**Answer:** **a** — accept: `a`\n", encoding="utf-8")
    write_pdf(env["pdf"] / "SCAN0000.PDF", 2, "x")
    st = state(env)
    assert st.errors == [] and st.unassigned == []
    assert [(p.name, p.how) for p in st.sessions[0].pdfs] == [("SCAN0000.PDF", "only")]

def test_single_session_course_skips_unreadable_pdf(env):
    (env["course"] / "answer-key.md").write_text(
        "## final\n\n**Q1.1.** x\n\n**Answer:** **a** — accept: `a`\n", encoding="utf-8")
    write_pdf(env["pdf"] / "scan.pdf", 2, "x")
    (env["pdf"] / "broken.pdf").write_bytes(b"%PDF-1.4 garbage")
    st = state(env)
    assert [p.name for p in st.sessions[0].pdfs] == ["scan.pdf"]
    assert [p.name for p in st.unassigned] == ["broken.pdf"]

def test_assignment_beats_filename(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    assign_pdf(env["db"], env["root"], COURSE, "2031-03-04.pdf", B)
    p = state(env).sessions[1].pdfs[0]
    assert (p.name, p.session, p.how) == ("2031-03-04.pdf", B, "assigned")
    assert p.assigned_sha256 == p.sha256
    # a replaced file with the same name keeps its assignment
    write_pdf(env["pdf"] / "2031-03-04.pdf", 2, "a-new")
    p2 = state(env, B).pdfs[0]
    assert p2.how == "assigned" and p2.sha256 != p.sha256 and p2.assigned_sha256 == p.sha256
    # clearing falls back to the file name
    assign_pdf(env["db"], env["root"], COURSE, "2031-03-04.pdf", None)
    assert state(env, A).pdfs[0].how == "filename"
    with pytest.raises(ValueError):
        assign_pdf(env["db"], env["root"], COURSE, "2031-03-04.pdf", "2099-01-01")
    with pytest.raises(FileNotFoundError):
        assign_pdf(env["db"], env["root"], COURSE, "nope.pdf", A)
    with pytest.raises(ValueError):
        assign_pdf(env["db"], env["root"], COURSE, "../answer-key.md", A)


# ---------------------------------------------------------------- detection

class FakeReader:
    """Returns canned readings by sheet index and records the spec it was shown."""
    name = "fake"

    def __init__(self, sheets: list[dict]):
        self.sheets = sheets
        self.specs = []

    def read(self, sheet, spec):
        self.specs.append(spec)
        return SheetReading.model_validate({"reader": self.name, **self.sheets[sheet.sheet_index]})


def test_detection_clear_winner_and_ambiguous(env):
    write_pdf(env["pdf"] / "SCAN0000.PDF", 3, "clear")
    write_pdf(env["pdf"] / "SCAN0001.PDF", 3, "unclear")
    clear = FakeReader(SHEETS_A)
    got = detect_sessions(env["db"], env["root"], COURSE, ["SCAN0000.PDF"], readers=[clear])
    assert got["SCAN0000.PDF"][0] == A and got["SCAN0000.PDF"][1] >= 0.9
    # only the first 2 sheets were read, with a key-free spec of N = 3 word questions
    assert len(clear.specs) == 2
    spec = clear.specs[0]
    assert [(q.id, q.type, q.answers) for q in spec.questions] == [
        ("1", "word", []), ("2", "word", []), ("3", "word", [])]

    # half-fits two sessions, fits none well: left unassigned, best guess kept as a suggestion
    unclear = FakeReader([
        {"student_id_text": "", "name_text": "", "answers": [_ans("1", "widgets"), _ans("2", "xyz")]},
        {"student_id_text": "", "name_text": "", "answers": [_ans("1", "SFI"), _ans("2", "abc")]},
    ])
    phases = []
    got = detect_sessions(env["db"], env["root"], COURSE, None, readers=[unclear],
                          progress=lambda ph, d, t: phases.append((ph, d, t)))
    assert list(got) == ["SCAN0001.PDF"]  # None = the unassigned ones
    assert got["SCAN0001.PDF"][0] is None
    assert ("detect SCAN0001.PDF", 1, 1) in phases

    st = state(env)
    a = st.sessions[0]
    assert [(p.name, p.how) for p in a.pdfs] == [("SCAN0000.PDF", "detected")]
    assert a.pdfs[0].score >= 0.9
    [u] = st.unassigned
    assert u.name == "SCAN0001.PDF" and u.how == "none"
    assert u.suggestion == B and 0 < u.suggestion_score < 0.5
    # detection is stored by content: a renamed copy is still detected
    shutil.copy(env["pdf"] / "SCAN0000.PDF", env["pdf"] / "SCAN0099.PDF")
    assert {p.name for p in state(env, A).pdfs} == {"SCAN0000.PDF", "SCAN0099.PDF"}


def test_sync_detects_unassigned_pdfs_then_runs(env):
    write_pdf(env["pdf"] / "SCAN0000.PDF", 3, "a")
    phases = []
    rep = sync(env["db"], env["root"], COURSE, readers=[env["ra"]], work_dir=env["work"],
               progress=lambda ph, d, t: phases.append(ph))
    assert rep["errors"] == []
    assert rep["detected"]["SCAN0000.PDF"]["session"] == A
    assert rep["sessions"][A]["actions"] == ["run"] and rep["sessions"][A]["error"] is None
    assert rep["sessions"][B] == {"actions": [], "stats": {}, "error": None}
    assert "detect SCAN0000.PDF" in phases and f"{A}: read" in phases and f"{A}: save" in phases
    # the next sync does not detect again (stored by sha256)
    rep2 = sync(env["db"], env["root"], COURSE, readers=["import:/nonexistent.json"], work_dir=env["work"])
    assert rep2["detected"] == {} and rep2["errors"] == []
    assert rep2["sessions"][A]["actions"] == [] and rep2["sessions"][A]["error"] is None


# ---------------------------------------------------------------- sync: PDFs

def test_combine_two_pdfs_for_one_session(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 2, "first")
    write_pdf(env["pdf"] / "late-sheets.pdf", 1, "late")
    assign_pdf(env["db"], env["root"], COURSE, "late-sheets.pdf", A)
    rep = do_sync(env, sessions=[A])
    assert rep["sessions"][A]["actions"] == ["run"], rep
    assert rep["sessions"][A]["stats"]["sheets"] == 3
    with db(env) as s:
        exam = s.get(dbm.Exam, EXAM_A)
        pdf = Path(exam.pdf_path)
        assert pdf.parent == env["work"] / EXAM_A / "sources"
        with pymupdf.open(str(pdf)) as d:
            assert len(d) == 3
            assert "first sheet 1" in d[0].get_text() and "late sheet 1" in d[2].get_text()
        src = s.get(dbm.ExamSource, EXAM_A)
        assert [x["name"] for x in json.loads(src.sources_json)] == ["2031-03-04.pdf", "late-sheets.pdf"]
        assert [sub.student_id for sub in dbm.submissions_for(s, EXAM_A)] == [KIM, ALICE, SEO]
    assert state(env, A).pdf_changed is False


def test_sync_runs_then_rereads_replaced_pdf_keeping_corrections(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    write_pdf(env["pdf"] / "2031-03-11.pdf", 2, "b")
    rep = do_sync(env, sessions=[A])
    assert rep["sessions"][A]["actions"] == ["run"]
    rep = do_sync(env, env["rb"], sessions=[B])
    assert rep["sessions"][B]["actions"] == ["run"]
    st = state(env)
    assert [x.graded for x in st.sessions] == [True, True, False]
    a = st.sessions[0]
    assert (a.sheets, a.pdf_changed, a.key_changed, a.key_edited, a.roster_changed) == (3, False, False, False, False)
    assert a.last_synced and a.sources[0]["name"] == "2031-03-04.pdf"

    set_points(env, EXAM_A, 2, "2", 0.5)  # Seo's "cash": half a point by hand
    # nothing changed: nothing to do
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == []

    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a-rescan")  # replaced by a better scan
    assert state(env, A).pdf_changed is True
    rep = do_sync(env, sessions=[A])
    r = rep["sessions"][A]
    assert r["actions"] == ["rerun"] and r["error"] is None
    assert r["stats"]["carried"] == 1 and r["stats"]["reopened"] == 0
    with db(env) as s:
        a2 = answer(s, EXAM_A, 2, "2")
        assert a2.points_overridden and a2.points == 0.5
        assert sync_logs(s, EXAM_A) == ["run", "rerun"]
        src = s.get(dbm.ExamSource, EXAM_A)
        with pymupdf.open(s.get(dbm.Exam, EXAM_A).pdf_path) as d:
            assert "a-rescan" in d[0].get_text()
    assert state(env, A).pdf_changed is False


def test_force_reread_rereads_unchanged_pdf_keeping_corrections(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    write_pdf(env["pdf"] / "2031-03-11.pdf", 2, "b")
    do_sync(env, sessions=[A])
    set_points(env, EXAM_A, 2, "2", 0.5)  # Seo's "cash": half a point by hand
    set_points(env, EXAM_A, 2, "1", 1.0)  # Seo's "gadget": full marks by hand
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == []  # nothing changed: nothing to do

    # forced: the same PDF is read again; corrections whose reading did not change are kept
    r = do_sync(env, sessions=[A], force_reread=True)["sessions"][A]
    assert r["actions"] == ["rerun"] and r["error"] is None
    assert (r["stats"]["sheets"], r["stats"]["carried"], r["stats"]["reopened"]) == (3, 2, 0)
    with db(env) as s:
        assert answer(s, EXAM_A, 2, "2").points == 0.5 and answer(s, EXAM_A, 2, "1").points == 1.0
        note = s.exec(select(dbm.ChangeLog.note).where(dbm.ChangeLog.exam_id == EXAM_A,
                                                       dbm.ChangeLog.field == "sync",
                                                       dbm.ChangeLog.new == "rerun")).all()[-1]
        assert note.startswith("re-read requested (2031-03-04.pdf)")
        assert json.loads(s.get(dbm.ExamSource, EXAM_A).sources_json)[0]["name"] == "2031-03-04.pdf"
    st = state(env, A)
    assert (st.pdf_changed, st.needs_reread, st.sheets) == (False, False, 3)

    # a reader that now reads Seo's Q1 differently: that correction is reopened, the other kept
    sheets = json.loads(json.dumps(SHEETS_A))
    sheets[2]["answers"][0]["text"] = "gadgets"
    other = write_readings(env["tmp"] / "ra2.json", sheets)
    r = do_sync(env, other, sessions=[A], force_reread=True)["sessions"][A]
    assert r["actions"] == ["rerun"] and (r["stats"]["carried"], r["stats"]["reopened"]) == (1, 1)
    with db(env) as s:
        a1 = answer(s, EXAM_A, 2, "1")
        assert a1.status == "review" and "reread_changed" in a1.flags and not a1.points_overridden
        assert answer(s, EXAM_A, 2, "2").points == 0.5

    # an ungraded session is graded as usual; other sessions are not touched
    rep = do_sync(env, env["rb"], sessions=[B], force_reread=True)
    assert list(rep["sessions"]) == [B] and rep["sessions"][B]["actions"] == ["run"]
    assert do_sync(env, env["rb"], sessions=[B])["sessions"][B]["actions"] == []


def test_force_reread_without_folder_pdf_uses_recorded_pdf(env):
    """An exam whose PDF was removed from pdf/: forcing re-reads the exam's recorded copy."""
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    (env["pdf"] / "2031-03-04.pdf").unlink()
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == []
    r = do_sync(env, sessions=[A], force_reread=True)["sessions"][A]
    assert r["actions"] == ["rerun"] and r["error"] is None and r["stats"]["sheets"] == 3


def test_preexisting_exam_with_identical_pdf_is_adopted(env):
    """An exam made before sync (plain `autograde run`): no sources recorded."""
    old = write_pdf(env["tmp"] / "elsewhere" / "quiz.pdf", 3, "a")
    specs, roster = load_course(env["course"])
    pipeline.run(db_path=env["db"], spec=specs[A], roster=roster, pdf=old, readers=[env["ra"]],
                 work_dir=env["work"])
    assert course_of(env["db"], EXAM_A, root=env["root"]) == (COURSE, A)  # from the exam id
    shutil.copy(old, env["pdf"] / "SCAN0000.PDF")
    assign_pdf(env["db"], env["root"], COURSE, "SCAN0000.PDF", A)
    assert state(env, A).pdf_changed is False

    # a reader that cannot be built: any attempt to read would fail the session
    rep = do_sync(env, "import:/nonexistent.json", sessions=[A])
    r = rep["sessions"][A]
    assert r["error"] is None and r["actions"] == ["adopt_key", "adopt_pdf"]
    with db(env) as s:
        exam = s.get(dbm.Exam, EXAM_A)
        assert exam.pdf_path == str(old)  # not re-read, not moved
        src = s.get(dbm.ExamSource, EXAM_A)
        assert json.loads(src.sources_json)[0]["name"] == "SCAN0000.PDF"
        assert (src.course_id, src.session) == (COURSE, A)
    assert course_of(env["db"], EXAM_A, root=env["root"]) == (COURSE, A)
    assert course_of(env["db"], "unknown-exam", root=env["root"]) is None

    # a different PDF for an adopted exam is a change
    write_pdf(env["pdf"] / "SCAN0000.PDF", 3, "a2")
    assert state(env, A).pdf_changed is True
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == ["rerun"]


def test_preexisting_exam_with_other_pdf_is_reread(env):
    old = write_pdf(env["tmp"] / "elsewhere" / "quiz.pdf", 3, "old")
    specs, roster = load_course(env["course"])
    pipeline.run(db_path=env["db"], spec=specs[A], roster=roster, pdf=old, readers=[env["ra"]],
                 work_dir=env["work"])
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "new")
    assert state(env, A).pdf_changed is True
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == ["adopt_key", "rerun"]


# ---------------------------------------------------------------- sync: answer key

def test_key_change_merges_per_question_and_regrades(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    with db(env) as s:
        assert answer(s, EXAM_A, 2, "1").status != "correct"  # Seo's "gadget" (near miss)
    dashboard_key_edit(env, EXAM_A, "2", ["cache", "cash"])  # dashboard: accept "cash" for Q2
    set_points(env, EXAM_A, 0, "1", 0.5)  # Kim's Q1: manual half point
    st = state(env, A)
    assert (st.key_changed, st.key_edited) == (False, True)

    # the file now accepts "gadget" for Q1 (and still has the old Q2)
    edit_key(env, "accept: `widgets`, `widget` (any case)", "accept: `widgets`, `widget`, `gadget` (any case)")
    st = state(env, A)
    assert (st.key_changed, st.key_edited) == (True, True)

    rep = do_sync(env, sessions=[A])
    r = rep["sessions"][A]
    assert r["actions"] == ["key_merged", "regraded"] and r["error"] is None
    assert r["stats"]["key_questions_changed"] == 1
    with db(env) as s:
        spec = s.get(dbm.Exam, EXAM_A).spec
        assert spec.questions[0].answers == ["widgets", "widget", "gadget"]  # file change applied
        assert spec.questions[1].answers == ["cache", "cash"]  # dashboard edit kept
        assert answer(s, EXAM_A, 2, "1").status == "correct"  # regraded
        assert answer(s, EXAM_A, 2, "2").status == "correct"
        kim = answer(s, EXAM_A, 0, "1")
        assert kim.points_overridden and kim.points == 0.5  # manual score kept
        notes = [c.note for c in s.exec(select(dbm.ChangeLog).where(dbm.ChangeLog.field == "q1"))]
        assert notes == ["answer-key.md changed"]
        assert sync_logs(s, EXAM_A) == ["run", "key_merged", "regraded"]
    st = state(env, A)
    assert (st.key_changed, st.key_edited) == (False, True)  # Q2 still differs from the file

    # a later file change to Q2 wins over the dashboard edit
    edit_key(env, "accept: `cache` (any case)", "accept: `cache`, `caches` (any case)")
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == ["key_merged", "regraded"]
    with db(env) as s:
        assert s.get(dbm.Exam, EXAM_A).spec.questions[1].answers == ["cache", "caches"]
    assert state(env, A).key_edited is False


def test_question_count_change_triggers_reread(env):
    write_pdf(env["pdf"] / "2031-03-11.pdf", 2, "b")
    do_sync(env, env["rb"], sessions=[B])
    set_points(env, EXAM_B, 1, "2", 1.0)  # Alice's "4097" given full marks by hand
    edit_key(env, "**Answer:** **4096** — accept: `4096` (any case)\n",
             "**Answer:** **4096** — accept: `4096` (any case)\n\n"
             "**Q3.** Gamma marks pages with _____.\n\n**Answer:** **tags** — accept: `tags` (any case)\n")
    rep = do_sync(env, env["rb"], sessions=[B])
    r = rep["sessions"][B]
    assert r["actions"] == ["key_merged", "rerun"], r
    assert r["stats"]["carried"] == 1
    with db(env) as s:
        assert [q.id for q in s.get(dbm.Exam, EXAM_B).spec.questions] == ["1", "2", "3"]
        assert answer(s, EXAM_B, 0, "3").status == "correct"
        assert answer(s, EXAM_B, 1, "2").points_overridden
    st = state(env, B)
    assert (st.key_changed, st.needs_reread, st.n_questions) == (False, False, 3)


def test_failed_reread_after_question_change_is_retried(env):
    write_pdf(env["pdf"] / "2031-03-11.pdf", 2, "b")
    do_sync(env, env["rb"], sessions=[B])
    edit_key(env, "**Answer:** **4096** — accept: `4096` (any case)\n",
             "**Answer:** **4096** — accept: `4096` (any case)\n\n"
             "**Q3.** Gamma marks pages with _____.\n\n**Answer:** **tags** — accept: `tags` (any case)\n")
    rep = do_sync(env, "import:/nonexistent.json", sessions=[B])
    assert rep["sessions"][B]["actions"] == ["key_merged"] and rep["sessions"][B]["error"]
    assert state(env, B).needs_reread is True
    rep = do_sync(env, env["rb"], sessions=[B])
    assert rep["sessions"][B]["actions"] == ["rerun"] and rep["sessions"][B]["error"] is None
    assert state(env, B).needs_reread is False


# ---------------------------------------------------------------- sync: roster

def test_roster_change_rematches_non_manual_sheets(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    with db(env) as s:
        subs = dbm.submissions_for(s, EXAM_A)
        assert [x.student_id for x in subs] == [KIM, ALICE, SEO]
        # a human says sheet 0 is Bob's (its header reads Kim)
        sub = subs[0]
        m = json.loads(sub.match_json)
        m.update(student_id=BOB, method="manual", score=1.0)
        sub.student_id, sub.match_json = BOB, json.dumps(m)
        s.add(sub)
        s.commit()
    set_points(env, EXAM_A, 2, "2", 0.5)  # correction on the sheet that will move

    # 이서연 leaves; 이서인 (the name sheet 2 wrote) joins; Alice's name is fixed
    (env["course"] / "student-list.md").write_text(
        "2031-10001\t김민준\n2031-10002\tAlice Park-Kim\n2031-10004\tBob Lee\n2031-10005\t이서인\n",
        encoding="utf-8")
    st = state(env)
    assert st.roster_changed and st.sessions[0].roster_changed and st.roster_size == 4

    r = do_sync(env, sessions=[A])["sessions"][A]
    assert r["actions"] == ["roster"] and r["error"] is None
    assert r["stats"]["roster_reassigned"] == 1 and r["stats"]["roster_added"] == 1
    with db(env) as s:
        subs = dbm.submissions_for(s, EXAM_A)
        assert [x.student_id for x in subs] == [BOB, ALICE, "2031-10005"]  # manual sheet untouched
        assert subs[0].match.method == "manual"
        students = sorted((x.student_id, x.name) for x in
                          s.exec(select(dbm.Student).where(dbm.Student.exam_id == EXAM_A)))
        assert students == [(KIM, "김민준"), (ALICE, "Alice Park-Kim"), (BOB, "Bob Lee"), ("2031-10005", "이서인")]
        logs = s.exec(select(dbm.ChangeLog).where(dbm.ChangeLog.entity == "submission",
                                                  dbm.ChangeLog.field == "student_id")).all()
        assert [(c.old, c.new) for c in logs] == [(SEO, "2031-10005")]
        assert "student-list.md changed" in logs[0].note
        assert answer(s, EXAM_A, 2, "2").points == 0.5  # correction stays with its sheet
    assert state(env).roster_changed is False
    assert do_sync(env, sessions=[A])["sessions"][A]["actions"] == []


# ---------------------------------------------------------------- course_state flags

def test_course_state_flags(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    st = state(env, A)
    assert (st.pdf_changed, st.key_changed, st.key_edited, st.roster_changed) == (False,) * 4
    assert st.needs_check is not None and st.unmatched == 0

    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a2")
    edit_key(env, "accept: `widgets`, `widget` (any case)", "accept: `widgets`, `widget`, `gadget` (any case)")
    dashboard_key_edit(env, EXAM_A, "2", ["cache", "cash"])
    with open(env["course"] / "student-list.md", "a", encoding="utf-8") as f:
        f.write("2031-10009\tNew Student\n")
    st = state(env, A)
    assert (st.pdf_changed, st.key_changed, st.key_edited, st.roster_changed) == (True,) * 4

    r = do_sync(env, sessions=[A])["sessions"][A]
    assert r["actions"] == ["key_merged", "regraded", "roster", "rerun"], r
    st = state(env, A)
    assert (st.pdf_changed, st.key_changed, st.key_edited, st.roster_changed) == (False, False, True, False)


def test_file_key_change_alone_is_not_edited_here(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    edit_key(env, "accept: `widgets`, `widget` (any case)", "accept: `widgets`, `widget`, `gadget` (any case)")
    st = state(env, A)
    assert (st.key_changed, st.key_edited) == (True, False)


def test_key_settings_change_updates_the_exam(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    edit_key(env, "## 2031-03-04\n", "## 2031-03-04\n\nTitle: Quiz one\nPages per student: 2\n")
    assert state(env, A).key_changed
    rep = do_sync(env, sessions=[A])
    assert "key_settings" in rep["sessions"][A]["actions"]
    with db(env) as s:
        exam = s.get(dbm.Exam, EXAM_A)
        assert exam.title == "Quiz one" and exam.spec.pages_per_student == 2
        assert [q.answers for q in exam.spec.questions][0] == ["widgets", "widget"]
    assert not state(env, A).key_changed

# ---------------------------------------------------------------- uploads, errors

def test_save_upload_replace_moves_old_files(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    write_pdf(env["pdf"] / "SCAN0000.PDF", 3, "b")
    new = write_pdf(env["tmp"] / "client-name.pdf", 3, "rescan")
    dest = save_upload(env["root"], COURSE, new, session=A, replace=True)
    assert dest == env["pdf"] / "2031-03-04.pdf"
    assert "rescan" in pymupdf.open(str(dest))[0].get_text()
    moved = list((env["pdf"] / ".replaced").iterdir())
    assert len(moved) == 1 and moved[0].name.startswith("2031-03-04.pdf.")
    assert (env["pdf"] / "SCAN0000.PDF").is_file()  # other sessions' files untouched
    # hidden .replaced/ files are not PDFs of the course
    assert [p.name for p in state(env).pdfs] == ["2031-03-04.pdf", "SCAN0000.PDF"]

    second = save_upload(env["root"], COURSE, new, session=A, replace=False)
    assert second.name == "2031-03-04-2.pdf"
    up = save_upload(env["root"], COURSE, new, session=None, replace=False)
    assert up.name.startswith("upload-") and up.suffix == ".pdf"
    tba = save_upload(env["root"], COURSE, new, session="TBA", replace=False)
    assert state(env, "TBA").pdfs[0].name == tba.name == "TBA.pdf"

    # with the DB, assignments count: SCAN0000 assigned to B is replaced
    assign_pdf(env["db"], env["root"], COURSE, "SCAN0000.PDF", B)
    save_upload(env["root"], COURSE, new, session=B, replace=True, db_path=env["db"])
    assert not (env["pdf"] / "SCAN0000.PDF").exists()
    assert sum(1 for p in (env["pdf"] / ".replaced").iterdir() if p.name.startswith("SCAN0000.PDF.")) == 1

    bad = env["tmp"] / "fake.pdf"
    bad.write_bytes(b"<html>not a pdf</html>")
    with pytest.raises(ValueError):
        save_upload(env["root"], COURSE, bad, session=A, replace=True)
    with pytest.raises(ValueError):
        save_upload(env["root"], COURSE, new, session="2099-01-01", replace=False)
    with pytest.raises(ValueError):
        save_upload(env["root"], "../evil", new, session=None, replace=False)


def test_bad_answer_key_is_reported_not_raised(env):
    (env["course"] / "answer-key.md").write_text("## 2031-03-04\n\n**Q1.** no answer line\n", encoding="utf-8")
    write_pdf(env["pdf"] / "2031-03-04.pdf", 1, "a")
    (env["pdf"] / "broken.pdf").write_bytes(b"%PDF-1.4 garbage")
    st = state(env)
    assert st.sessions == []
    assert any("answer-key.md" in e and "no **Answer:** line" in e for e in st.errors)
    assert any("broken.pdf" in e for e in st.errors)
    rep = do_sync(env)
    assert rep["sessions"] == {} and rep["errors"]


def test_bad_roster_is_reported(env):
    (env["course"] / "student-list.md").write_text("# nobody yet\n", encoding="utf-8")
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    st = state(env)
    assert any("student-list.md" in e for e in st.errors) and len(st.sessions) == 3
    rep = do_sync(env, sessions=[A, "2099-01-01"])
    assert "student-list.md" in rep["sessions"][A]["error"]
    assert any("2099-01-01" in e for e in rep["errors"])


# ---------------------------------------------------------------- regrade module

def test_regrade_exam_keeps_sticky_flag_and_manual_points(env):
    write_pdf(env["pdf"] / "2031-03-04.pdf", 3, "a")
    do_sync(env, sessions=[A])
    with db(env) as s:
        a = answer(s, EXAM_A, 0, "1")  # Kim "widgets": correct
        a.flags_json = json.dumps(["reread_changed"])
        a.status = "review"
        s.add(a)
        s.commit()
    set_points(env, EXAM_A, 2, "1", 0.25)
    with db(env) as s:
        n, changed = regrade_exam(s, EXAM_A, note="regrade all")
        s.commit()
        assert n == 9
        a = answer(s, EXAM_A, 0, "1")
        assert a.status == "review" and "reread_changed" in a.flags
        assert answer(s, EXAM_A, 2, "1").points == 0.25
        with pytest.raises(LookupError):
            regrade_exam(s, "no-such-exam")


# ---------------------------------------------------------------- CLI

runner = CliRunner()


def test_cli_courses_assign_sync_sessions(env):
    write_pdf(env["pdf"] / "SCAN0000.PDF", 3, "a")
    base = ["--root", str(env["root"]), "--db", str(env["db"])]
    res = runner.invoke(app, ["courses", *base])
    assert res.exit_code == 0, res.output
    assert f"{COURSE}: 3 sessions, 4 students" in res.output
    assert "unassigned: SCAN0000.PDF, 3 pages" in res.output

    res = runner.invoke(app, ["assign", "--course", COURSE, "SCAN0000.PDF", A, *base])
    assert res.exit_code == 0, res.output
    assert "assigned to 2031-03-04" in res.output
    res = runner.invoke(app, ["assign", "--course", COURSE, "SCAN0000.PDF", "2099-01-01", *base])
    assert res.exit_code == 1

    res = runner.invoke(app, ["sync", *base, "--course", COURSE, "--session", A, "--reader", env["ra"],
                              "--work", str(env["work"]), "--no-detect"])
    assert res.exit_code == 0, res.output
    assert f"{A}: run (sheets 3, matched 3" in res.output
    res = runner.invoke(app, ["courses", *base])
    assert "SCAN0000.PDF (assigned); graded; 3 sheets" in res.output

    # --course as a name under --root works for the older commands too
    res = runner.invoke(app, ["sessions", "--course", COURSE, "--root", str(env["root"])])
    assert res.exit_code == 0, res.output
    assert res.output.splitlines()[0] == "4 students"
    res = runner.invoke(app, ["sessions", "--course", "nope", "--root", str(env["root"])])
    assert res.exit_code != 0
