"""Course folders under input-data/: which scanned PDF belongs to which session, and sync.

Layout, one folder per class and semester::

    input-data/<course>/
        answer-key.md      ## <date> sessions (may be updated)
        student-list.md    roster (may be updated)
        pdf/               any number of scans, each ONE session's sheets; arbitrary names
                           (SCAN0000.PDF); files may be replaced or added later
        pdf/.replaced/     PDFs moved aside by save_upload(replace=True)

PDF -> session, first rule that applies:

1. "assigned"  a human's assign_pdf() (by course + file name; kept when the file is replaced)
2. "filename"  a date in the file name that matches a session (YYYY-MM-DD, YYYY_MM_DD,
               YYYYMMDD, YYMMDD; MM-DD / MMDD only when exactly one session has that
               month and day), or the session name itself ("TBA.pdf", "TBA-2.pdf")
3. "only"      the course has a single session (e.g. one final exam): every readable PDF is its
4. "detected"  a stored detection result for the file's sha256 that was clearly ahead
5. otherwise unassigned ("none"), with detection's suggestion if there is one

Detection reads only the first DETECT_SHEETS sheets with the first reader, using a
synthetic spec (questions "1".."N", N = most questions of any session, type word), so the
reader never sees an answer key; each session is then scored locally by how many of its
questions the readings answer correctly, less a penalty for a question-count mismatch.

sync() brings the DB in line with the folder, per session: answer-key changes (3-way
merge with dashboard key edits, then regrade or re-read), roster changes (Student rows,
re-matching of non-manual sheets), and PDFs (run a new exam, or re-read a changed one
keeping corrections). Several PDFs of one session are combined into one, sorted by name.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pymupdf
from sqlmodel import Session, select

from . import db as dbm
from . import pipeline
from .course import ANSWER_KEY_NAME, STUDENT_LIST_NAME, parse_answer_key, parse_student_list
from .grading import grade_sheet
from .ingest import ingest_pdf
from .matching import match_students
from .models import ExamSpec, QuestionSpec, RosterEntry, SheetReading
from .pipeline import DEFAULT_READERS, _report
from .recognize import build_reader, read_batch
from .regrade import regrade_exam

log = logging.getLogger(__name__)

DEFAULT_ROOT = "input-data"
PDF_DIR = "pdf"
REPLACED_DIR = ".replaced"

DETECT_SHEETS = 2  # sheets read per PDF to detect its session
DETECT_MIN_SCORE = 0.5  # detection maps a PDF only when the best session scores at least this
DETECT_MIN_LEAD = 0.2  # ... and at least this much above the runner-up
EXTRA_PENALTY = 0.5  # weight of answers to questions the session does not have
MISSING_PENALTY = 0.2  # weight of session questions left unanswered (students skip some)

PDF_MAGIC = b"%PDF-"

Progress = Callable[[str, int, int], None]


# ---------------------------------------------------------------- public types

@dataclass
class PdfFile:
    name: str
    path: Path
    sha256: str
    size: int
    mtime: float
    pages: int  # -1: not a readable PDF
    session: str | None = None
    how: str = "none"  # "filename" | "assigned" | "only" | "detected" | "none"
    score: float | None = None  # detection confidence 0..1 when how == "detected"
    suggestion: str | None = None  # unassigned: detection's best guess that was not clear enough
    suggestion_score: float | None = None
    assigned_sha256: str | None = None  # how == "assigned": the file's sha256 when it was assigned


@dataclass
class SessionState:
    session: str
    exam_id: str
    title: str
    kind: str
    n_questions: int
    pdfs: list[PdfFile]
    graded: bool  # exam exists in DB
    pdf_changed: bool  # set of mapped PDFs (by sha256) differs from what the exam was last read from
    key_changed: bool  # this session's section of answer-key.md changed since last sync
    key_edited: bool  # key edited in the dashboard so it differs from answer-key.md
    roster_changed: bool
    sheets: int | None
    needs_check: int | None  # open answers ("needs check" in the dashboard)
    last_synced: str | None  # ISO 8601 UTC
    needs_reread: bool = False  # the exam's questions differ from those its sheets were read for
    unmatched: int | None = None  # sheets without a student
    sources: list[dict] = field(default_factory=list)  # [{"name", "sha256", "size"}] last read


@dataclass
class CourseState:
    course_id: str
    path: Path
    sessions: list[SessionState]  # answer-key order, incl. sessions with no PDF
    unassigned: list[PdfFile]
    roster_size: int
    roster_changed: bool
    errors: list[str]
    pdfs: list[PdfFile] = field(default_factory=list)  # every PDF in pdf/, by name


def as_dict(obj: Any) -> Any:
    """A PdfFile / SessionState / CourseState as JSON-ready dicts (paths as strings)."""
    def conv(v: Any) -> Any:
        if isinstance(v, Path):
            return str(v)
        if isinstance(v, dict):
            return {k: conv(x) for k, x in v.items()}
        if isinstance(v, list):
            return [conv(x) for x in v]
        return v
    return conv(asdict(obj))


# ---------------------------------------------------------------- course folders

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().strftime("%Y%m%dT%H%M%S%fZ")


def _plain_name(name: str, what: str) -> str:
    if (not name or name in (".", "..") or name.startswith(".")
            or any(c in name for c in "/\\\0")):
        raise ValueError(f"invalid {what} {name!r}")
    return name


def _find_file(folder: Path, name: str) -> Path | None:
    try:
        for p in folder.iterdir():
            if p.is_file() and p.name.lower() == name:
                return p
    except OSError:
        pass
    return None


def list_courses(root: str | Path = DEFAULT_ROOT) -> list[str]:
    """Course folders under root (those containing answer-key.md), sorted."""
    root = Path(root)
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir()
                  if p.is_dir() and not p.name.startswith(".") and _find_file(p, ANSWER_KEY_NAME))


def course_dir(root: str | Path, course_id: str) -> Path:
    return Path(root) / _plain_name(course_id, "course")


def exam_id_for(course_id: str, session: str) -> str:
    return f"{course_id}-{session}"


@dataclass
class _Course:
    course_id: str
    path: Path
    specs: dict[str, ExamSpec]
    roster: list[RosterEntry] | None  # None: unreadable
    roster_hash: str
    key_ok: bool
    errors: list[str]


def _load(root: str | Path, course_id: str) -> _Course:
    """Parse a course folder; problems go to .errors, never raised (bad course ids are)."""
    path = course_dir(root, course_id)
    errors: list[str] = []
    specs: dict[str, ExamSpec] = {}
    roster: list[RosterEntry] | None = None
    roster_hash = ""
    key_ok = False
    if not path.is_dir():
        errors.append(f"course folder {path} not found")
        return _Course(course_id, path, specs, roster, roster_hash, key_ok, errors)
    key = _find_file(path, ANSWER_KEY_NAME)
    if key is None:
        errors.append(f"{ANSWER_KEY_NAME} not found in {path}")
    else:
        try:
            specs = parse_answer_key(key.read_text(encoding="utf-8"), course_id)
            key_ok = True
        except (ValueError, OSError, UnicodeDecodeError) as e:
            errors.append(f"{ANSWER_KEY_NAME}: {e}")
    sl = _find_file(path, STUDENT_LIST_NAME)
    if sl is None:
        errors.append(f"{STUDENT_LIST_NAME} not found in {path}")
    else:
        try:
            raw = sl.read_bytes()
            roster_hash = hashlib.sha256(raw).hexdigest()
            entries = parse_student_list(raw.decode("utf-8"))
            if entries:
                roster = entries
            else:
                errors.append(f"{STUDENT_LIST_NAME}: no students found")
        except (ValueError, OSError, UnicodeDecodeError) as e:
            errors.append(f"{STUDENT_LIST_NAME}: {e}")
    return _Course(course_id, path, specs, roster, roster_hash, key_ok, errors)


def _roster_map(entries) -> dict[str, str]:
    """student_id -> name, first occurrence wins (the canonical form for comparisons)."""
    out: dict[str, str] = {}
    for e in entries:
        out.setdefault(e.student_id, e.name)
    return out


# ---------------------------------------------------------------- PDF files

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _page_count(path: Path) -> int:
    try:
        with pymupdf.open(str(path)) as doc:
            return len(doc)
    except Exception:
        return -1


def _file_info(s: Session, path: Path) -> tuple[str, int, float, int]:
    """(sha256, size, mtime, pages), cached in the DB by (path, size, mtime_ns)."""
    st = path.stat()
    key = str(path.resolve())
    row = s.get(dbm.PdfHash, key)
    if row is None or row.size != st.st_size or row.mtime_ns != st.st_mtime_ns:
        sha, pages = _sha256_file(path), _page_count(path)
        if row is None:
            row = dbm.PdfHash(path=key, size=st.st_size, mtime_ns=st.st_mtime_ns, sha256=sha, pages=pages)
        else:
            row.size, row.mtime_ns, row.sha256, row.pages = st.st_size, st.st_mtime_ns, sha, pages
            row.checked_at = _now()
        s.add(row)
    return row.sha256, row.size, st.st_mtime, row.pages


def _pdf_paths(course: Path) -> list[Path]:
    d = course / PDF_DIR
    if not d.is_dir():
        return []
    return sorted((p for p in d.iterdir()
                   if p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".pdf"),
                  key=lambda p: p.name)


def _scan(s: Session, c: _Course) -> list[PdfFile]:
    files = []
    for p in _pdf_paths(c.path):
        try:
            sha, size, mtime, pages = _file_info(s, p)
        except OSError as e:
            c.errors.append(f"{p.name}: {e}")
            continue
        if pages < 0:
            c.errors.append(f"{p.name}: not a readable PDF")
        files.append(PdfFile(name=p.name, path=p, sha256=sha, size=size, mtime=mtime, pages=pages))
    return files


# ---------------------------------------------------------------- PDF -> session

_FULL_SEP_RE = re.compile(r"(?<!\d)(\d{4})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)")
_MD_SEP_RE = re.compile(r"(?<!\d)(\d{1,2})[-_.](\d{1,2})(?!\d)")
_DIGITS_RE = re.compile(r"(?<!\d)\d+(?!\d)")
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _session_date(session: str) -> date | None:
    if not _ISO_RE.fullmatch(session):
        return None
    try:
        return date.fromisoformat(session)
    except ValueError:
        return None


def _safe(session: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", session).strip("._") or "session"


def session_from_filename(name: str, sessions: list[str]) -> str | None:
    """The session a file name points at, or None when there is none or it is ambiguous."""
    stem = Path(name).stem
    for sess in sessions:  # "TBA.pdf", "TBA-2.pdf" (as written by save_upload)
        for cand in dict.fromkeys([sess, _safe(sess)]):
            if re.fullmatch(re.escape(cand) + r"(?:-\d+)?", stem, re.IGNORECASE):
                return sess
    by_date = {d: sess for sess in sessions if (d := _session_date(sess))}
    if not by_date:
        return None

    full: set[date] = set()
    for m in _FULL_SEP_RE.finditer(stem):
        if d := _date(int(m[1]), int(m[2]), int(m[3])):
            full.add(d)
    rest = _FULL_SEP_RE.sub(" ", stem)
    digit_runs = list(_DIGITS_RE.finditer(rest))
    for m in digit_runs:
        t = m.group(0)
        if len(t) == 8:
            d = _date(int(t[:4]), int(t[4:6]), int(t[6:]))
        elif len(t) == 6:
            d = _date(2000 + int(t[:2]), int(t[2:4]), int(t[4:]))
        else:
            continue
        if d:
            full.add(d)
    if full:
        hits = {by_date[d] for d in full if d in by_date}
        return hits.pop() if len(hits) == 1 else None

    # month and day only: MM-DD, or a bare 4-digit MMDD not glued to letters ("SCAN1117" is
    # a scanner counter, not a date)
    mds: set[tuple[int, int]] = set()
    for m in _MD_SEP_RE.finditer(rest):
        if _date(2000, int(m[1]), int(m[2])):
            mds.add((int(m[1]), int(m[2])))
    for m in digit_runs:
        t = m.group(0)
        if len(t) == 4 and not (m.start() > 0 and rest[m.start() - 1].isalpha()):
            if _date(2000, int(t[:2]), int(t[2:])):
                mds.add((int(t[:2]), int(t[2:])))
    hits: set[str] = set()
    for mo, dd in mds:
        cands = [sess for d, sess in by_date.items() if (d.month, d.day) == (mo, dd)]
        if len(cands) > 1:
            return None
        hits.update(cands)
    return hits.pop() if len(hits) == 1 else None


def _map(s: Session, c: _Course, files: list[PdfFile]) -> None:
    assigns = {a.pdf_name: a for a in s.exec(
        select(dbm.PdfAssignment).where(dbm.PdfAssignment.course_id == c.course_id))}
    dets = {d.sha256: d for d in s.exec(
        select(dbm.PdfDetection).where(dbm.PdfDetection.course_id == c.course_id))}
    names = list(c.specs)
    for f in files:
        a = assigns.get(f.name)
        if a is not None:
            if a.session in c.specs:
                f.session, f.how, f.assigned_sha256 = a.session, "assigned", a.sha256 or None
                continue
            c.errors.append(f"{f.name}: assigned to session {a.session!r}, which is not in {ANSWER_KEY_NAME}")
        sess = session_from_filename(f.name, names)
        if sess:
            f.session, f.how = sess, "filename"
            continue
        if len(names) == 1 and f.pages > 0:
            f.session, f.how = names[0], "only"
            continue
        d = dets.get(f.sha256)
        if d is not None and d.session in c.specs:
            if d.auto:
                f.session, f.how, f.score = d.session, "detected", d.score
            else:
                f.suggestion, f.suggestion_score = d.session, d.score


def _files(s: Session, c: _Course) -> list[PdfFile]:
    files = _scan(s, c)
    _map(s, c, files)
    return files


# ---------------------------------------------------------------- per-exam state

def _qdump(questions: list[QuestionSpec]) -> list[dict]:
    return [q.model_dump() for q in questions]


def _sources(mapped: list[PdfFile]) -> list[dict]:
    return [{"name": f.name, "sha256": f.sha256, "size": f.size}
            for f in sorted(mapped, key=lambda f: f.name)]


def _recorded_sources(src: dbm.ExamSource | None) -> list[dict]:
    if src is None:
        return []
    try:
        out = json.loads(src.sources_json or "[]")
    except ValueError:
        return []
    return [x for x in out if isinstance(x, dict) and x.get("sha256")]


def _path_sha(s: Session, p: str | None) -> str | None:
    if not p:
        return None
    path = Path(p)
    try:
        return _file_info(s, path)[0] if path.is_file() else None
    except OSError:
        return None


def _pdf_changed(s: Session, exam: dbm.Exam, src: dbm.ExamSource | None, mapped: list[PdfFile]) -> bool:
    """Mapped PDFs differ from what the exam was last read from. Exams without recorded
    sources (made before sync) compare with the sha256 of their current Exam.pdf_path."""
    if not mapped:
        return False
    want = sorted(f.sha256 for f in mapped)
    have = _recorded_sources(src)
    if have:
        return want != sorted(x["sha256"] for x in have)
    cur = _path_sha(s, exam.pdf_path)
    return cur is None or want != [cur]


def _sub_ids(s: Session, exam_id: str) -> list[int]:
    return list(s.exec(select(dbm.Submission.id).where(dbm.Submission.exam_id == exam_id)))


def _needs_reread(s: Session, exam: dbm.Exam) -> bool:
    """The exam's question ids differ from those its answers were read for."""
    ids = _sub_ids(s, exam.id)
    if not ids:
        return False
    read = set(s.exec(select(dbm.Answer.question).where(dbm.Answer.submission_id.in_(ids)).distinct()))
    return read != {q.id for q in exam.spec.questions}


def _student_map(s: Session, exam_id: str) -> dict[str, str]:
    rows = s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id).order_by(dbm.Student.id))
    return _roster_map(rows)


def _settings(spec: ExamSpec) -> tuple[str, int]:
    """The session settings of answer-key.md that are not questions."""
    return spec.title, spec.pages_per_student


def _session_state(s: Session, c: _Course, sess: str, spec: ExamSpec, files: list[PdfFile]) -> SessionState:
    exam_id = exam_id_for(c.course_id, sess)
    exam = s.get(dbm.Exam, exam_id)
    src = s.get(dbm.ExamSource, exam_id)
    mapped = [f for f in files if f.session == sess]
    st = SessionState(session=sess, exam_id=exam_id, title=spec.title, kind=spec.kind,
                      n_questions=len(spec.questions), pdfs=mapped, graded=exam is not None,
                      pdf_changed=False, key_changed=False, key_edited=False, roster_changed=False,
                      sheets=None, needs_check=None, last_synced=None)
    if exam is None:
        return st
    st.title, st.kind = exam.title, exam.kind
    st.sources = _recorded_sources(src)
    st.pdf_changed = _pdf_changed(s, exam, src, mapped)
    base = None
    if src is not None and src.key_json:
        try:
            base = ExamSpec.model_validate_json(src.key_json)
            st.key_changed = (_qdump(base.questions) != _qdump(spec.questions)
                              or _settings(base) != _settings(spec))
        except ValueError:
            st.key_changed = True
    try:
        espec = exam.spec
        # "edited here" = the dashboard key differs from the file as of the last sync, so a
        # pending answer-key.md change shows as key_changed only
        st.key_edited = _qdump(espec.questions) != _qdump((base or spec).questions)
        st.needs_reread = _needs_reread(s, exam)
    except ValueError as e:
        c.errors.append(f"{exam_id}: stored key unreadable: {e}")
    if c.roster is not None:
        st.roster_changed = _student_map(s, exam_id) != _roster_map(c.roster)
    subs = dbm.submissions_for(s, exam_id)
    st.sheets = len(subs)
    st.unmatched = sum(1 for sub in subs if not sub.student_id)
    ids = [sub.id for sub in subs]
    accepted = dbm.accepted_answers(s, exam_id)
    answers = s.exec(select(dbm.Answer).where(dbm.Answer.submission_id.in_(ids))).all() if ids else []
    st.needs_check = sum(1 for a in answers if a.status == "review" and not (
        a.points_overridden or a.text_overridden or accepted.get(a.id)))
    if src is not None and src.last_synced is not None:
        ts = src.last_synced
        st.last_synced = (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).isoformat()
    return st


def course_state(db_path: str | Path, root: str | Path, course_id: str) -> CourseState:
    """Folder vs DB, without reading any sheet. File problems are reported in .errors."""
    c = _load(root, course_id)
    with Session(dbm.get_engine(db_path)) as s:
        files = _files(s, c)
        sessions = [_session_state(s, c, sess, spec, files) for sess, spec in c.specs.items()]
        s.commit()  # hash cache
    return CourseState(course_id=course_id, path=c.path, sessions=sessions,
                       unassigned=[f for f in files if f.session is None],
                       roster_size=len(_roster_map(c.roster or [])),
                       roster_changed=any(st.roster_changed for st in sessions),
                       errors=c.errors, pdfs=files)


def course_of(db_path: str | Path, exam_id: str, root: str | Path = DEFAULT_ROOT) -> tuple[str, str] | None:
    """(course_id, session) of an exam: from its sync record, else (exams made before sync)
    from the exam id "<course>-<session>" when root/<course>/answer-key.md exists."""
    with Session(dbm.get_engine(db_path)) as s:
        src = s.get(dbm.ExamSource, exam_id)
        if src is not None:
            return src.course_id, src.session
        exam = s.get(dbm.Exam, exam_id)
        session = None
        if exam is not None:
            try:
                session = exam.spec.session
            except ValueError:
                session = None
    if session and exam_id.endswith("-" + session):
        course = exam_id[: -len(session) - 1]
        try:
            if course and _find_file(course_dir(root, course), ANSWER_KEY_NAME):
                return course, session
        except ValueError:
            pass
    for course in sorted(list_courses(root), key=len, reverse=True):
        if exam_id.startswith(course + "-") and len(exam_id) > len(course) + 1:
            return course, exam_id[len(course) + 1:]
    return None


# ---------------------------------------------------------------- human assignment

def assign_pdf(db_path: str | Path, root: str | Path, course_id: str, pdf_name: str,
               session: str | None) -> None:
    """Map a PDF (by file name) to a session; None clears the human mapping.

    Raises FileNotFoundError for an unknown file, ValueError for an unknown session."""
    c = _load(root, course_id)
    _plain_name(pdf_name, "PDF name")
    path = c.path / PDF_DIR / pdf_name
    with Session(dbm.get_engine(db_path)) as s:
        row = s.get(dbm.PdfAssignment, (course_id, pdf_name))
        if session is None:
            if row is not None:
                s.delete(row)
                s.commit()
            return
        if not path.is_file():
            raise FileNotFoundError(f"{pdf_name} not found in {path.parent}")
        if not c.key_ok:
            raise ValueError("; ".join(c.errors) or f"{ANSWER_KEY_NAME} unreadable")
        if session not in c.specs:
            raise ValueError(f"session {session!r} not in {ANSWER_KEY_NAME}; one of: {', '.join(c.specs)}")
        sha = _file_info(s, path)[0]
        if row is None:
            row = dbm.PdfAssignment(course_id=course_id, pdf_name=pdf_name, session=session, sha256=sha)
        else:
            row.session, row.sha256, row.assigned_at = session, sha, _now()
        s.add(row)
        s.commit()


# ---------------------------------------------------------------- detection

def detection_spec(specs: dict[str, ExamSpec], course_id: str = "course") -> ExamSpec:
    """What the reader is told during detection: N word questions, no key."""
    n = max((len(sp.questions) for sp in specs.values()), default=0)
    if n == 0:
        raise ValueError(f"no session in {ANSWER_KEY_NAME} has questions")
    pps = max((sp.pages_per_student for sp in specs.values()), default=1)
    return ExamSpec(id=f"{course_id}-session-detect", title="session detection", kind="quiz",
                    pages_per_student=pps,
                    questions=[QuestionSpec(id=str(i), type="word", answers=[]) for i in range(1, n + 1)])


def score_session(spec: ExamSpec, readings: list[SheetReading]) -> float:
    """How well readings (of sheets read with the detection spec) fit one session, 0..1:
    per sheet, the fraction of the session's questions answered correctly, less penalties
    for answers to questions the session lacks and for unanswered session questions;
    averaged over the sheets."""
    n = len(spec.questions)
    if n == 0 or not readings:
        return 0.0
    qids = {q.id for q in spec.questions}
    per = []
    for r in readings:
        correct = sum(1 for g in grade_sheet(spec, [r]) if g.auto_correct is True) / n
        written = {a.question for a in r.answers if not a.blank and (a.text or "").strip()}
        extra = len(written - qids) / max(len(written), 1)
        missing = len(qids - written) / n
        per.append(max(0.0, correct - EXTRA_PENALTY * extra - MISSING_PENALTY * missing))
    return round(sum(per) / len(per), 4)


def _read_first_sheets(reader, pdf: Path, spec: ExamSpec) -> list[SheetReading]:
    pps = spec.pages_per_student
    with tempfile.TemporaryDirectory(prefix="autograde-detect-") as tmp:
        small = Path(tmp) / "first.pdf"
        with pymupdf.open(str(pdf)) as src:
            n = min(len(src), DETECT_SHEETS * pps)
            if n == 0:
                raise ValueError("the PDF has no pages")
            with pymupdf.open() as out:
                out.insert_pdf(src, from_page=0, to_page=n - 1)
                out.save(str(small))
        sheets = ingest_pdf(small, tmp, pages_per_student=pps)
        return read_batch(reader, sheets, spec)


def detect_sessions(db_path: str | Path, root: str | Path, course_id: str,
                    pdf_names: list[str] | None = None, *, readers=DEFAULT_READERS,
                    progress: Progress | None = None,
                    errors: list[str] | None = None) -> dict[str, tuple[str | None, float]]:
    """Guess the session of PDFs by reading their first sheets; store the result by sha256.

    pdf_names None = every PDF that is currently unassigned. Returns {name: (session, best
    score)}, session None when no session was clearly ahead (the best guess is then stored
    as a suggestion only). With `errors` given, a PDF that fails is reported there and
    skipped; otherwise the error is raised."""
    c = _load(root, course_id)
    if not c.key_ok:
        raise ValueError("; ".join(c.errors) or f"{ANSWER_KEY_NAME} unreadable")
    spec = detection_spec(c.specs, course_id)
    engine = dbm.get_engine(db_path)
    with Session(engine) as s:
        files = _files(s, c)
        s.commit()
    if pdf_names is None:
        targets = [f for f in files if f.session is None and f.pages > 0]
    else:
        by_name = {f.name: f for f in files}
        missing = [n for n in pdf_names if n not in by_name]
        if missing:
            raise FileNotFoundError(f"not in {c.path / PDF_DIR}: {', '.join(missing)}")
        targets = [by_name[n] for n in pdf_names]
    if not targets:
        return {}
    first = readers[0] if readers else DEFAULT_READERS[0]
    reader = build_reader(first) if isinstance(first, str) else first
    order = {sess: i for i, sess in enumerate(c.specs)}
    out: dict[str, tuple[str | None, float]] = {}
    total = len(targets)
    for k, f in enumerate(targets):
        phase = f"detect {f.name}"
        _report(progress, phase, k, total)
        try:
            readings = _read_first_sheets(reader, f.path, spec)
            if readings and all(any(w.startswith("read failed") for w in r.warnings) for r in readings):
                raise RuntimeError("; ".join(r.warnings[0] for r in readings))
        except Exception as e:
            if errors is None:
                raise
            log.exception("detecting the session of %s failed", f.name)
            errors.append(f"detect {f.name}: {type(e).__name__}: {e}")
            continue
        scores = {sess: score_session(sp, readings) for sess, sp in c.specs.items() if sp.questions}
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], order[kv[0]]))
        best, best_score = ranked[0]
        second, second_score = ranked[1] if len(ranked) > 1 else (None, 0.0)
        auto = best_score >= DETECT_MIN_SCORE and best_score - second_score >= DETECT_MIN_LEAD
        with Session(engine) as s:
            row = s.get(dbm.PdfDetection, (course_id, f.sha256)) or dbm.PdfDetection(
                course_id=course_id, sha256=f.sha256)
            row.pdf_name, row.score = f.name, best_score
            row.session = best if best_score > 0 else None  # nothing fits: no suggestion
            row.runner_up, row.runner_up_score, row.auto = second, second_score, auto
            row.scores_json = json.dumps(scores, ensure_ascii=False)
            row.reader, row.detected_at = getattr(reader, "name", str(first)), _now()
            s.add(row)
            s.commit()
        out[f.name] = (best if auto else None, best_score)
        _report(progress, phase, k + 1, total)
    return out


# ---------------------------------------------------------------- uploads

def save_upload(root: str | Path, course_id: str, src: str | Path, *, session: str | None,
                replace: bool, db_path: str | Path | None = None) -> Path:
    """Copy an uploaded PDF into <course>/pdf/ and return its new path.

    Named <session>.pdf (or <session>-<n>.pdf) when a session is given, so the file name
    maps it; else upload-<UTC stamp>.pdf (unassigned until detected or assigned). With
    replace=True and a session, the session's currently mapped PDFs are first moved to
    pdf/.replaced/<name>.<UTC stamp>. The mapping uses only file names unless db_path is
    given (then human assignments and detections count too). Raises ValueError for a
    non-PDF or an unknown session."""
    src = Path(src)
    with open(src, "rb") as f:
        if f.read(len(PDF_MAGIC)) != PDF_MAGIC:
            raise ValueError("not a PDF file")
    c = _load(root, course_id)
    if not c.path.is_dir():
        raise FileNotFoundError(f"course folder {c.path} not found")
    if session is not None:
        if not c.key_ok:
            raise ValueError("; ".join(c.errors) or f"{ANSWER_KEY_NAME} unreadable")
        if session not in c.specs:
            raise ValueError(f"session {session!r} not in {ANSWER_KEY_NAME}")
    pdf_dir = c.path / PDF_DIR
    pdf_dir.mkdir(parents=True, exist_ok=True)
    stamp = _stamp()

    if replace and session is not None:
        if db_path is not None:
            with Session(dbm.get_engine(db_path)) as s:
                files = _files(s, c)
                s.commit()
        else:
            files = [PdfFile(name=p.name, path=p, sha256="", size=0, mtime=0.0, pages=0,
                             session=session_from_filename(p.name, list(c.specs)))
                     for p in _pdf_paths(c.path)]
        old = [f for f in files if f.session == session]
        if old:
            rdir = pdf_dir / REPLACED_DIR
            rdir.mkdir(exist_ok=True)
            for f in old:
                dest = rdir / f"{f.name}.{stamp}"
                n = 1
                while dest.exists():
                    n += 1
                    dest = rdir / f"{f.name}.{stamp}-{n}"
                f.path.replace(dest)
                log.info("moved %s -> %s", f.path, dest)

    base = _safe(session) if session is not None else f"upload-{stamp}"
    dest = pdf_dir / f"{base}.pdf"
    n = 1
    while dest.exists():
        n += 1
        dest = pdf_dir / f"{base}-{n}.pdf"
    tmp = pdf_dir / f".{dest.name}.{secrets.token_hex(4)}.part"
    try:
        shutil.copyfile(src, tmp)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    if db_path is not None:  # a stale human mapping of a reused name must not apply
        with Session(dbm.get_engine(db_path)) as s:
            row = s.get(dbm.PdfAssignment, (course_id, dest.name))
            if row is not None:
                s.delete(row)
                s.commit()
    return dest


# ---------------------------------------------------------------- sync

def merge_questions(base: list[QuestionSpec], dash: list[QuestionSpec], file: list[QuestionSpec]
                    ) -> list[QuestionSpec]:
    """3-way merge per question id: a question changed in the file (vs base, the file version
    at the last sync) takes the file version; an unchanged one keeps the dashboard's version."""
    b = {q.id: q for q in base}
    d = {q.id: q for q in dash}
    out = []
    for fq in file:
        bq, dq = b.get(fq.id), d.get(fq.id)
        if bq is None or bq.model_dump() != fq.model_dump() or dq is None:
            out.append(fq.model_copy(deep=True))
        else:
            out.append(dq.model_copy(deep=True))
    return out


def _exam_pdf(work_dir: str | Path, exam_id: str, mapped: list[PdfFile]) -> Path:
    """The PDF an exam is read from: an immutable copy of its mapped PDFs (combined in name
    order when there are several) at work_dir/<exam_id>/sources/<hash>.pdf."""
    mapped = sorted(mapped, key=lambda f: f.name)
    key = mapped[0].sha256 if len(mapped) == 1 else hashlib.sha256(
        ",".join(f.sha256 for f in mapped).encode()).hexdigest()
    dest = Path(work_dir) / exam_id / "sources" / f"{key[:24]}.pdf"
    if dest.is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(4)}.part")
    try:
        if len(mapped) == 1:
            shutil.copyfile(mapped[0].path, tmp)
            if _sha256_file(tmp) != mapped[0].sha256:
                raise RuntimeError(f"{mapped[0].name} changed while syncing; sync again")
        else:
            with pymupdf.open() as out:
                for f in mapped:
                    with pymupdf.open(str(f.path)) as doc:
                        out.insert_pdf(doc)
                out.save(str(tmp))
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _sync_roster(s: Session, exam_id: str, roster: list[RosterEntry]) -> dict | None:
    """Make the exam's Student rows equal to the roster and re-match non-manual sheets.
    Returns stats, or None when the roster did not change."""
    want = _roster_map(roster)
    rows = list(s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam_id).order_by(dbm.Student.id)))
    if _roster_map(rows) == want:
        return None
    added, removed, renamed = [], [], []
    seen: set[str] = set()
    for st in rows:
        if st.student_id in want and st.student_id not in seen:
            seen.add(st.student_id)
            if st.name != want[st.student_id]:
                renamed.append(f"{st.student_id} {st.name} -> {want[st.student_id]}")
                st.name = want[st.student_id]
                s.add(st)
        else:
            if st.student_id not in want:
                removed.append(f"{st.student_id} {st.name}")
            s.delete(st)
    for sid, name in want.items():
        if sid not in seen:
            s.add(dbm.Student(exam_id=exam_id, student_id=sid, name=name))
            added.append(f"{sid} {name}")
    s.flush()

    entries = [RosterEntry(student_id=sid, name=name) for sid, name in want.items()]
    fixed, rest, rest_readings = [], [], []
    for sub in dbm.submissions_for(s, exam_id):
        try:
            method = (json.loads(sub.match_json or "{}") or {}).get("method")
        except ValueError:
            method = None
        readings: list[SheetReading] = []
        try:
            readings = sub.readings
        except Exception:
            readings = []
        if (method == "manual" and sub.student_id) or not readings:
            fixed.append(sub)
        else:
            rest.append(sub)
            rest_readings.append(readings)
    taken = {sub.student_id for sub in fixed if sub.student_id}
    results = match_students(rest_readings, [e for e in entries if e.student_id not in taken])
    reassigned = []
    for sub, m in zip(rest, results):
        m = m.model_copy(update={"sheet_index": sub.sheet_index})
        if m.student_id != sub.student_id:
            dbm.record_change(s, exam_id=exam_id, entity="submission", entity_id=sub.id,
                              field="student_id", old=sub.student_id, new=m.student_id,
                              note="student-list.md changed; sheet re-matched")
            reassigned.append(f"sheet {sub.sheet_index + 1}: {sub.student_id or '-'} -> {m.student_id or '-'}")
            sub.student_id = m.student_id
        sub.match_json = m.model_dump_json()
        s.add(sub)
    off_roster = [sub.student_id for sub in fixed if sub.student_id and sub.student_id not in want]
    return {"added": added, "removed": removed, "renamed": renamed, "reassigned": reassigned,
            "manual_off_roster": off_roster}


def _src_row(s: Session, c: _Course, sess: str, exam_id: str) -> dbm.ExamSource:
    src = s.get(dbm.ExamSource, exam_id)
    if src is None:
        src = dbm.ExamSource(exam_id=exam_id, course_id=c.course_id, session=sess)
    src.course_id, src.session = c.course_id, sess
    return src


def _sync_session(engine, db_path: str | Path, c: _Course, sess: str, mapped: list[PdfFile],
                  readers: list[str], work_dir: str | Path, progress: Progress | None, r: dict,
                  force_reread: bool = False) -> None:
    exam_id = exam_id_for(c.course_id, sess)
    file_spec = c.specs[sess]
    names = ", ".join(f.name for f in sorted(mapped, key=lambda f: f.name))

    def act(s: Session, action: str, note: str) -> None:
        r["actions"].append(action)
        dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id, field="sync",
                          old="", new=action, note=note)

    def prog(phase: str, done: int, total: int) -> None:
        _report(progress, f"{sess}: {phase}", done, total)

    with Session(engine) as s:
        exists = s.get(dbm.Exam, exam_id) is not None

    # ---- new exam
    if not exists:
        if not mapped:
            return
        if c.roster is None:
            raise ValueError(f"{STUDENT_LIST_NAME} could not be read")
        pdf = _exam_pdf(work_dir, exam_id, mapped)
        stats = pipeline.run(db_path=db_path, spec=file_spec, roster=c.roster, pdf=pdf,
                             readers=list(readers), work_dir=work_dir, progress=prog)
        r["stats"].update(stats)
        with Session(engine) as s:
            src = _src_row(s, c, sess, exam_id)
            src.sources_json = json.dumps(_sources(mapped), ensure_ascii=False)
            src.read_sha = _sha256_file(pdf)
            src.key_json = file_spec.model_dump_json()
            src.roster_hash = c.roster_hash
            src.last_synced = _now()
            s.add(src)
            act(s, "run", f"read {names}: {stats['sheets']} sheets, {stats['matched']} matched, "
                          f"{stats['review']} answers to review")
            s.commit()
        return

    # ---- answer key
    prog("key", 0, 1)
    with Session(engine) as s:
        exam = s.get(dbm.Exam, exam_id)
        src = _src_row(s, c, sess, exam_id)
        if not src.key_json:
            # made before sync: take the current file as the base, so dashboard edits are kept
            src.key_json = file_spec.model_dump_json()
            act(s, "adopt_key", f"{ANSWER_KEY_NAME} section recorded as the merge base; "
                                "the exam's key is unchanged")
        else:
            base = ExamSpec.model_validate_json(src.key_json)
            if _qdump(base.questions) != _qdump(file_spec.questions):
                dash = exam.spec
                merged = merge_questions(base.questions, dash.questions, file_spec.questions)
                src.key_json = file_spec.model_dump_json()
                if _qdump(merged) == _qdump(dash.questions):
                    act(s, "key_synced", f"{ANSWER_KEY_NAME} changed; the exam's key already matched")
                else:
                    d = {q.id: q for q in dash.questions}
                    changed = []
                    for q in merged:
                        old = d.get(q.id)
                        if old is None or old.model_dump() != q.model_dump():
                            changed.append(q.id)
                            dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id,
                                              field=f"q{q.id}",
                                              old=old.model_dump() if old else None, new=q.model_dump(),
                                              note=f"{ANSWER_KEY_NAME} changed")
                    gone = [qid for qid in d if qid not in {q.id for q in merged}]
                    exam.spec_json = dash.model_copy(update={"questions": merged}).model_dump_json()
                    s.add(exam)
                    same_ids = [q.id for q in dash.questions] == [q.id for q in merged]
                    note = f"questions updated from {ANSWER_KEY_NAME}: " + ", ".join(f"Q{x}" for x in changed)
                    if gone:
                        note += "; removed: " + ", ".join(f"Q{x}" for x in gone)
                    if not same_ids:
                        note += f" (now {len(merged)} questions; sheets need a re-read)"
                    act(s, "key_merged", note)
                    r["stats"]["key_questions_changed"] = len(changed)
                    if same_ids:
                        s.flush()
                        n, ch = regrade_exam(s, exam, note=f"regrade after {ANSWER_KEY_NAME} change")
                        r["stats"].update(regraded=n, regrade_changed=ch)
                        act(s, "regraded", f"{ch} of {n} answers changed")
            if _settings(base) != _settings(file_spec):
                old_title, old_pps = _settings(exam.spec)
                exam.title = file_spec.title
                exam.spec_json = exam.spec.model_copy(update={
                    "title": file_spec.title,
                    "pages_per_student": file_spec.pages_per_student}).model_dump_json()
                src.key_json = file_spec.model_dump_json()
                s.add(exam)
                note = []
                if old_title != file_spec.title:
                    note.append(f"title {old_title!r} -> {file_spec.title!r}")
                if old_pps != file_spec.pages_per_student:
                    note.append(f"pages per student {old_pps} -> {file_spec.pages_per_student} "
                                "(re-read the PDF to group its pages again)")
                act(s, "key_settings", f"{ANSWER_KEY_NAME} settings changed: " + "; ".join(note or ["none"]))
        s.add(src)
        s.commit()

    # ---- roster
    if c.roster is not None:
        prog("roster", 0, 1)
        with Session(engine) as s:
            res = _sync_roster(s, exam_id, c.roster)
            src = _src_row(s, c, sess, exam_id)
            src.roster_hash = c.roster_hash
            s.add(src)
            if res is not None:
                parts = [f"{k} {len(v)}" for k, v in res.items() if v]
                details = "; ".join(f"{k}: {', '.join(v)}" for k, v in res.items() if v)
                act(s, "roster", f"{STUDENT_LIST_NAME} changed: {', '.join(parts) or 'reordered'}"
                                 + (f" ({details})" if details else ""))
                r["stats"].update({f"roster_{k}": len(v) for k, v in res.items()})
            s.commit()

    # ---- PDFs
    with Session(engine) as s:
        exam = s.get(dbm.Exam, exam_id)
        src = s.get(dbm.ExamSource, exam_id)
        changed = _pdf_changed(s, exam, src, mapped)
        reread = _needs_reread(s, exam)
        have_sources = bool(_recorded_sources(src))
        old_sha = _path_sha(s, exam.pdf_path)
        s.commit()
    if changed or reread or force_reread:
        # forced with an unchanged folder: read the folder's PDFs (the same bytes as last
        # time) when there are any, else the exam's recorded PDF
        pdf = _exam_pdf(work_dir, exam_id, mapped) if (changed or (force_reread and mapped)) else None
        stats = pipeline.rerun(db_path=db_path, exam_id=exam_id, readers=list(readers),
                               work_dir=work_dir, pdf=pdf, progress=prog)
        r["stats"].update(stats)
        with Session(engine) as s:
            src = _src_row(s, c, sess, exam_id)
            if pdf is not None:
                src.sources_json = json.dumps(_sources(mapped), ensure_ascii=False)
                src.read_sha = _sha256_file(pdf)
            src.last_synced = _now()
            s.add(src)
            why = (f"PDF changed ({names})" if changed else "questions changed in the answer key" if reread
                   else f"re-read requested ({names or 'recorded PDF'})")
            act(s, "rerun", f"{why}: {stats['sheets']} sheets, corrections {stats['carried']} carried, "
                            f"{stats['reopened']} reopened, {stats['dropped']} dropped")
            s.commit()
        return
    with Session(engine) as s:
        src = _src_row(s, c, sess, exam_id)
        if mapped and not have_sources:
            src.sources_json = json.dumps(_sources(mapped), ensure_ascii=False)
            src.read_sha = old_sha or ""
            act(s, "adopt_pdf", f"{names} identical to the PDF the exam was read from; "
                                "sources recorded without re-reading")
        src.last_synced = _now()
        s.add(src)
        s.commit()


def sync(db_path: str | Path, root: str | Path, course_id: str, *, sessions: list[str] | None = None,
         readers=DEFAULT_READERS, work_dir: str | Path, progress: Progress | None = None,
         detect: bool = True, force_reread: bool = False) -> dict:
    """Bring the DB in line with a course folder; see the module docstring.

    force_reread=True also reads the PDFs of graded target sessions again when nothing
    changed (pipeline.rerun: corrections are carried over unless an answer's reading
    changes). Sessions not graded yet are graded as usual.

    Returns {"course", "sessions": {session: {"actions": [...], "stats": {...}, "error"}},
    "detected": {pdf name: {"session", "score"}}, "errors": [...]}. An error in one session
    is recorded there and does not stop the others."""
    report: dict[str, Any] = {"course": course_id, "sessions": {}, "detected": {}, "errors": []}
    c = _load(root, course_id)
    report["errors"] = c.errors  # shared list: file problems found later land here too
    if not c.key_ok:
        return report
    readers = list(readers)
    engine = dbm.get_engine(db_path)
    if sessions is None:
        targets = list(c.specs)
    else:
        targets = [x for x in sessions if x in c.specs]
        for x in sessions:
            if x not in c.specs:
                c.errors.append(f"session {x!r} not in {ANSWER_KEY_NAME}")

    with Session(engine) as s:
        files = _files(s, c)
        known = set(s.exec(select(dbm.PdfDetection.sha256).where(
            dbm.PdfDetection.course_id == course_id)))
        s.commit()
    if detect:
        todo = [f.name for f in files if f.session is None and f.pages > 0 and f.sha256 not in known]
        if todo:
            try:
                got = detect_sessions(db_path, root, course_id, todo, readers=readers,
                                      progress=progress, errors=c.errors)
                report["detected"] = {n: {"session": sess, "score": sc} for n, (sess, sc) in got.items()}
            except Exception as e:
                log.exception("session detection failed")
                c.errors.append(f"detection: {type(e).__name__}: {e}")
            if report["detected"]:  # map again with the new detections (errors already reported)
                for f in files:
                    f.session, f.how, f.score = None, "none", None
                    f.suggestion = f.suggestion_score = f.assigned_sha256 = None
                with Session(engine) as s:
                    _map(s, replace(c, errors=[]), files)

    for sess in targets:
        r = report["sessions"][sess] = {"actions": [], "stats": {}, "error": None}
        try:
            _sync_session(engine, db_path, c, sess, [f for f in files if f.session == sess],
                          readers, work_dir, progress, r, force_reread=force_reread)
        except Exception as e:
            log.exception("sync of %s %s failed", course_id, sess)
            r["error"] = f"{type(e).__name__}: {e}"
    return report
