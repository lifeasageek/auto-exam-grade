"""Command line: list courses and sessions, sync course folders, grade a PDF, start the dashboard."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import typer

app = typer.Typer(add_completion=False, help="Auto-grade handwritten quiz/exam answer sheets.")

DEFAULT_ROOT = Path("input-data")
ROOT_HELP = "folder holding one folder per course (answer-key.md, student-list.md, pdf/)"
COURSE_HELP = "course folder, or a course name under --root"


def _course_path(course: str, root: Path) -> Path:
    """A course given as a folder path, or as a course name under root."""
    p = Path(course)
    if p.is_dir():
        return p
    q = root / course
    if q.is_dir():
        return q
    raise typer.BadParameter(f"course {course!r} is neither a folder nor a course under {root}")


def _load_inputs(course: Optional[Path], session: Optional[str],
                 exam: Optional[Path], roster: Optional[Path]):
    from .config import load_exam, load_roster
    from .course import load_course

    if course:
        specs, students = load_course(course)
        if not session:
            raise typer.BadParameter(f"--session required; one of: {', '.join(specs)}")
        if session not in specs:
            raise typer.BadParameter(f"session {session!r} not in answer key; one of: {', '.join(specs)}")
        spec = specs[session]
        if exam:  # optional overrides (kind, pages_per_student) from a small yaml
            import yaml
            spec = spec.model_copy(update=yaml.safe_load(exam.read_text()) or {})
        if roster:
            students = load_roster(roster)
        return spec, students
    if not (exam and roster):
        raise typer.BadParameter("give --course and --session, or --exam and --roster")
    return load_exam(exam), load_roster(roster)


@app.command()
def sessions(course: str = typer.Option(..., help=COURSE_HELP),
             root: Path = typer.Option(DEFAULT_ROOT, help=ROOT_HELP)):
    """List the quiz sessions in a course answer key."""
    from .course import load_course

    specs, students = load_course(_course_path(course, root))
    typer.echo(f"{len(students)} students")
    for sid, spec in specs.items():
        papers = sorted({q.paper for q in spec.questions if q.paper})
        typer.echo(f"{sid}: {len(spec.questions)} questions  ({'; '.join(papers)})")


@app.command()
def run(
    pdf: Path = typer.Option(..., exists=True, help="scanned answer sheets for ONE quiz/exam"),
    course: Optional[str] = typer.Option(None, help=COURSE_HELP),
    session: Optional[str] = typer.Option(None, help="session in the answer key, e.g. 2026-11-17"),
    exam: Optional[Path] = typer.Option(None, help="exam.yaml (metadata + key), or overrides with --course"),
    roster: Optional[Path] = typer.Option(None, help="roster.csv (student_id,name)"),
    reader: Optional[list[str]] = typer.Option(
        None, help="reader spec, repeatable: claude-code[:model] (uses your Claude subscription via the "
                   "claude CLI) or import:readings.json; default: pipeline.DEFAULT_READERS (claude-code:opus)"),
    db: Path = typer.Option(Path("data/grades.db"), help="SQLite database"),
    work: Path = typer.Option(Path("data/runs"), help="where page images are written"),
    kind: Optional[str] = typer.Option(None, help="override: quiz or exam"),
    replace: bool = typer.Option(False, help="discard an earlier run of this exam, incl. corrections"),
    root: Path = typer.Option(DEFAULT_ROOT, help=ROOT_HELP),
    verbose: bool = typer.Option(False, "-v"),
):
    """Grade one PDF and store results for review."""
    from .pipeline import DEFAULT_READERS, ExamExists, run as run_pipeline

    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(message)s")
    spec, students = _load_inputs(_course_path(course, root) if course else None, session, exam, roster)
    if kind:
        spec = spec.model_copy(update={"kind": kind})
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        stats = run_pipeline(db_path=db, spec=spec, roster=students, pdf=pdf,
                             readers=reader or DEFAULT_READERS, work_dir=work, replace=replace)
    except ExamExists as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(f"{spec.id}: {stats['sheets']} sheets, {stats['matched']} matched, "
               f"{stats['unmatched']} unmatched, {stats['review']} answers to review")
    typer.echo(f"review: autograde serve --db {db}")


READER_HELP = ("reader spec, repeatable: claude-code[:model] or import:readings.json; "
               "default: pipeline.DEFAULT_READERS (claude-code:opus)")


def _flags(st) -> str:
    out = []
    if st.graded:
        out.append(f"{st.sheets} sheets, {st.needs_check} to check")
    for name in ("pdf_changed", "key_changed", "key_edited", "roster_changed", "needs_reread"):
        if getattr(st, name):
            out.append(name.replace("_", " "))
    return "; ".join(out)


@app.command()
def courses(root: Path = typer.Option(DEFAULT_ROOT, help=ROOT_HELP),
            db: Path = typer.Option(Path("data/grades.db"), help="SQLite database")):
    """List the courses under --root with the state of every session (no sheets are read)."""
    from .sources import course_state, list_courses

    names = list_courses(root)
    if not names:
        typer.echo(f"no courses under {root}")
        return
    db.parent.mkdir(parents=True, exist_ok=True)
    for name in names:
        st = course_state(db, root, name)
        typer.echo(f"{name}: {len(st.sessions)} sessions, {st.roster_size} students"
                   + ("  [roster changed]" if st.roster_changed else ""))
        for e in st.errors:
            typer.echo(f"  error: {e}")
        for ss in st.sessions:
            pdfs = ", ".join(f"{p.name} ({p.how})" for p in ss.pdfs) or "no PDF"
            state = "graded" if ss.graded else ("to read" if ss.pdfs else "-")
            flags = _flags(ss)
            typer.echo(f"  {ss.session}: {ss.n_questions} questions, {pdfs}; {state}"
                       + (f"; {flags}" if flags and ss.graded else ""))
        for p in st.unassigned:
            hint = f" (suggested {p.suggestion}, score {p.suggestion_score:.2f})" if p.suggestion else ""
            typer.echo(f"  unassigned: {p.name}, {p.pages} pages{hint}")


@app.command()
def sync(
    root: Path = typer.Option(DEFAULT_ROOT, help=ROOT_HELP),
    course: Optional[list[str]] = typer.Option(None, help="course name under --root, repeatable; default: all"),
    session: Optional[list[str]] = typer.Option(None, help="only these sessions, repeatable"),
    reader: Optional[list[str]] = typer.Option(None, help=READER_HELP),
    db: Path = typer.Option(Path("data/grades.db"), help="SQLite database"),
    work: Path = typer.Option(Path("data/runs"), help="where page images and combined PDFs are written"),
    no_detect: bool = typer.Option(False, "--no-detect", help="do not read unassigned PDFs to guess their session"),
    verbose: bool = typer.Option(False, "-v"),
):
    """Bring the DB in line with course folders: new and changed PDFs, answer-key and roster changes."""
    from .pipeline import DEFAULT_READERS
    from .sources import list_courses, sync as sync_course

    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(message)s")
    names = course or list_courses(root)
    if not names:
        typer.echo(f"no courses under {root}")
        return
    db.parent.mkdir(parents=True, exist_ok=True)
    failed = False

    def progress(phase: str, done: int, total: int) -> None:
        if verbose:
            typer.echo(f"  {phase} {done}/{total}", err=True)

    for name in names:
        rep = sync_course(db, root, name, sessions=session or None, readers=reader or DEFAULT_READERS,
                          work_dir=work, progress=progress, detect=not no_detect)
        typer.echo(f"{name}:")
        for e in rep["errors"]:
            typer.echo(f"  error: {e}")
            failed = True
        for pdf, d in rep["detected"].items():
            typer.echo(f"  detected {pdf}: {d['session'] or 'unclear'} (score {d['score']:.2f})")
        for sess, r in rep["sessions"].items():
            if r["error"]:
                typer.echo(f"  {sess}: error: {r['error']}")
                failed = True
            elif r["actions"]:
                st = r["stats"]
                extra = ", ".join(f"{k} {st[k]}" for k in ("sheets", "matched", "review", "carried",
                                                          "reopened", "dropped", "regrade_changed")
                                  if k in st)
                typer.echo(f"  {sess}: {', '.join(r['actions'])}" + (f" ({extra})" if extra else ""))
    if failed:
        raise typer.Exit(1)


@app.command()
def assign(
    pdf_name: str = typer.Argument(..., help="file name in <course>/pdf/"),
    session: str = typer.Argument(..., help="session in the answer key, or 'none' to clear"),
    course: str = typer.Option(..., help="course name under --root"),
    root: Path = typer.Option(DEFAULT_ROOT, help=ROOT_HELP),
    db: Path = typer.Option(Path("data/grades.db"), help="SQLite database"),
):
    """Map a scanned PDF to a session by hand (beats file-name dates and detection)."""
    from .sources import assign_pdf

    db.parent.mkdir(parents=True, exist_ok=True)
    target = None if session.lower() in ("none", "-") else session
    try:
        assign_pdf(db, root, course, pdf_name, target)
    except (ValueError, FileNotFoundError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(f"{pdf_name}: " + (f"assigned to {target}" if target else "assignment cleared"))


@app.command()
def ingest(pdf: Path = typer.Option(..., exists=True), out: Path = typer.Option(...),
           pages_per_student: int = 1):
    """Only render and rotate pages (useful for inspecting a scan)."""
    from .ingest import ingest_pdf

    for sh in ingest_pdf(pdf, out, pages_per_student=pages_per_student):
        for p in sh.pages:
            typer.echo(f"sheet {sh.sheet_index}: {p.path} rot={p.rotation} ({p.rotation_confidence})")


@app.command()
def serve(db: Path = typer.Option(Path("data/grades.db")), host: str = "127.0.0.1", port: int = 8000,
          input_root: Path = typer.Option(Path("input-data"), "--input", help="folder of course folders")):
    """Start the review dashboard."""
    from .web.app import serve as serve_app

    serve_app(str(db), host, port, input_root=str(input_root))


if __name__ == "__main__":
    app()
