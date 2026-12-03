"""Command line: list sessions, grade a PDF, start the dashboard."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import typer

app = typer.Typer(add_completion=False, help="Auto-grade handwritten quiz/exam answer sheets.")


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
def sessions(course: Path = typer.Option(..., help="course folder with answer-key.md and student-list.md")):
    """List the quiz sessions in a course answer key."""
    from .course import load_course

    specs, students = load_course(course)
    typer.echo(f"{len(students)} students")
    for sid, spec in specs.items():
        papers = sorted({q.paper for q in spec.questions if q.paper})
        typer.echo(f"{sid}: {len(spec.questions)} questions  ({'; '.join(papers)})")


@app.command()
def run(
    pdf: Path = typer.Option(..., exists=True, help="scanned answer sheets for ONE quiz/exam"),
    course: Optional[Path] = typer.Option(None, help="course folder (answer-key.md, student-list.md)"),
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
    verbose: bool = typer.Option(False, "-v"),
):
    """Grade one PDF and store results for review."""
    from .pipeline import DEFAULT_READERS, ExamExists, run as run_pipeline

    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(message)s")
    spec, students = _load_inputs(course, session, exam, roster)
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


@app.command()
def ingest(pdf: Path = typer.Option(..., exists=True), out: Path = typer.Option(...),
           pages_per_student: int = 1):
    """Only render and rotate pages (useful for inspecting a scan)."""
    from .ingest import ingest_pdf

    for sh in ingest_pdf(pdf, out, pages_per_student=pages_per_student):
        for p in sh.pages:
            typer.echo(f"sheet {sh.sheet_index}: {p.path} rot={p.rotation} ({p.rotation_confidence})")


@app.command()
def serve(db: Path = typer.Option(Path("data/grades.db")), host: str = "127.0.0.1", port: int = 8000):
    """Start the review dashboard."""
    from .web.app import serve as serve_app

    serve_app(str(db), host, port)


if __name__ == "__main__":
    app()
